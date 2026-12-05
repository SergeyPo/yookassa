"""Цикл агента: модель решает, какой инструмент вызвать, код исполняет и проверяет."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from openai import APIError, AsyncOpenAI

from . import billing, prompts
from .db import Store
from .guard import Ctx
from .tools import ToolBox, tool_result_text

log = logging.getLogger(__name__)

MAX_STEPS = 8
FALLBACK = "Извините, сейчас не получается ответить. Попробуйте, пожалуйста, через минуту."


@dataclass
class Reply:
    text: str
    urls: list[str] = field(default_factory=list)


class Agent:
    def __init__(self, store: Store, toolbox: ToolBox, base_url: str, api_key: str, model: str) -> None:
        self.store = store
        self.toolbox = toolbox
        self.model = model
        self.llm = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=90, max_retries=2)

    # --- точки входа --------------------------------------------------------

    async def reply(self, ctx: Ctx, text: str) -> Reply:
        """Ответ на сообщение студента или владельца."""
        self.store.add_message(ctx.school_id, ctx.tg_id, "user", text)
        result = await self._run(ctx, text)
        self.store.add_message(ctx.school_id, ctx.tg_id, "assistant", result.text)
        return result

    async def handle_event(self, ctx: Ctx, event: str) -> Reply:
        """Системное событие (отказ списания, наступил срок): агент сам решает, что сделать."""
        note = f"[Событие системы, это не сообщение студента] {event}"
        self.store.add_message(ctx.school_id, ctx.tg_id, "user", note)
        result = await self._run(ctx, note)
        self.store.add_message(ctx.school_id, ctx.tg_id, "assistant", result.text)
        return result

    async def summarize_case(self, ctx: Ctx) -> str:
        """Сводка по студенту для куратора — из журнала, переписки и состояния."""
        assert ctx.student is not None
        journal = list(reversed(self.store.journal(ctx.school_id, limit=25, student_id=ctx.student["id"])))
        chat = self.store.recent_messages(ctx.school_id, ctx.tg_id, limit=12)
        data = {
            "состояние": billing.student_snapshot(self.store, ctx.cfg, ctx.student),
            "журнал": [f"{billing.local(r['ts'])} {r['actor']}: {r['text']}" for r in journal],
            "переписка": [f"{m['role']}: {m['content'][:300]}" for m in chat],
        }
        try:
            resp = await self.llm.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": prompts.curator_summary_system()},
                    {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
                ],
                max_tokens=400,
            )
            return (resp.choices[0].message.content or "").strip() or "Сводка недоступна"
        except APIError as exc:
            log.warning("LLM summarize: %s", exc)
            return "Сводку составить не удалось, подробности — в журнале."

    # --- цикл ---------------------------------------------------------------

    def _system(self, ctx: Ctx) -> str:
        now = self.store.now()
        if ctx.role == "owner":
            return prompts.owner_system(ctx.cfg, now)
        assert ctx.student is not None
        ctx.student = self.store.student(ctx.student["id"])
        return prompts.student_system(ctx.cfg, billing.student_snapshot(self.store, ctx.cfg, ctx.student), now)

    async def _run(self, ctx: Ctx, last_user_text: str) -> Reply:
        history = self.store.recent_messages(ctx.school_id, ctx.tg_id, limit=16)
        messages: list[dict[str, Any]] = [{"role": "system", "content": self._system(ctx)}]
        messages += [{"role": m["role"], "content": m["content"]} for m in history]
        if not history or history[-1]["content"] != last_user_text:
            messages.append({"role": "user", "content": last_user_text})
        try:
            tools = await self.toolbox.specs(ctx)
        except Exception as exc:  # noqa: BLE001 — без инструментов агент работать не может
            log.error("Не удалось получить инструменты: %s", exc)
            return Reply(FALLBACK)
        student_id = ctx.student["id"] if ctx.student else None
        urls: list[str] = []
        empty_retry = False
        for _ in range(MAX_STEPS):
            try:
                resp = await self.llm.chat.completions.create(
                    model=self.model, messages=messages, tools=tools, max_tokens=1500
                )
            except APIError as exc:
                log.warning("LLM error: %s", exc)
                self.store.log("agent", "llm_error", str(exc)[:300], ctx.school_id, student_id)
                return Reply(FALLBACK, urls)
            msg = resp.choices[0].message
            calls = msg.tool_calls or []
            if not calls:
                text = (msg.content or "").strip()
                if not text:
                    reason = resp.choices[0].finish_reason
                    self.store.log("agent", "llm_empty", f"Пустой ответ модели (finish_reason={reason})",
                                   ctx.school_id, student_id)
                    if reason == "length" or (_ < MAX_STEPS - 1 and not empty_retry):
                        empty_retry = True
                        messages.append({"role": "user", "content": "Ответь пользователю по существу, коротко."})
                        continue
                return Reply(text or FALLBACK, urls)
            if msg.content:
                self.store.log("agent", "thought", msg.content.strip()[:500], ctx.school_id, student_id)
            messages.append({
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {"id": c.id, "type": "function",
                     "function": {"name": c.function.name, "arguments": c.function.arguments or "{}"}}
                    for c in calls
                ],
            })
            for call in calls:
                name = call.function.name
                try:
                    args = json.loads(call.function.arguments or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("аргументы должны быть объектом")
                except ValueError as exc:
                    result: dict[str, Any] = {"error": f"Не удалось разобрать аргументы: {exc}"}
                else:
                    self.store.log("agent", "tool_call", f"Агент вызывает {name}", ctx.school_id, student_id, args)
                    result = await self.toolbox.call(ctx, name, args)
                for key in ("confirmation_url", "url"):
                    if isinstance(result.get(key), str) and result[key] not in urls:
                        urls.append(result[key])
                messages.append({"role": "tool", "tool_call_id": call.id, "content": tool_result_text(result)})
        self.store.log("agent", "llm_error", "Превышено число шагов", ctx.school_id, student_id)
        return Reply(FALLBACK, urls)
