"""Цикл агента: модель решает, какой инструмент вызвать, код исполняет и проверяет."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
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

# Что видит пользователь, пока агент вызывает инструмент.
TOOL_STATUS = {
    "save_contact": "Сохраняю контакт для чека",
    "start_enrollment": "Оформляю запись и график платежей",
    "create_payment": "Создаю платёж в ЮKassa",
    "get_payment": "Проверяю платёж в ЮKassa",
    "create_invoice": "Выставляю счёт в ЮKassa",
    "get_invoice": "Проверяю счёт в ЮKassa",
    "create_refund": "Готовлю заявку на возврат",
    "refund_info": "Считаю возврат по правилам школы",
    "defer_payment": "Переношу платёж",
    "escalate_to_human": "Передаю вопрос куратору",
    "get_payments": "Смотрю платежи в ЮKassa",
    "get_refunds": "Смотрю возвраты в ЮKassa",
    "get_refund": "Смотрю возврат в ЮKassa",
    "get_receipts": "Проверяю чеки",
    "school_overview": "Собираю сводку по школе",
    "recent_journal": "Смотрю журнал решений",
}

# Колбэк для «живого» сообщения: текущий текст для показа пользователю.
Progress = Callable[[str], Awaitable[None]]


@dataclass
class Reply:
    text: str
    urls: list[str] = field(default_factory=list)
    # Запись, оформленная в этом ответе и ещё не выставленная к оплате: бот покажет карточку заказа.
    enrollment_id: int | None = None


class Agent:
    def __init__(
        self, store: Store, toolbox: ToolBox, base_url: str, api_key: str, model: str,
        reasoning_effort: str | None = None, smart_model: str | None = None,
    ) -> None:
        """model — быстрая модель для диалога со студентом;
        smart_model — сильная модель для владельца, сводок куратору и разбора прайса школы."""
        self.store = store
        self.toolbox = toolbox
        self.fast_model = model
        self.smart_model = smart_model or model
        self.fast_extra = {"reasoning_effort": reasoning_effort} if reasoning_effort else None
        self.llm = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=90, max_retries=2)

    # --- точки входа --------------------------------------------------------

    async def reply(self, ctx: Ctx, text: str, progress: Progress | None = None) -> Reply:
        """Ответ на сообщение студента или владельца."""
        self.store.add_message(ctx.school_id, ctx.tg_id, "user", text)
        result = await self._run(ctx, text, progress)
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
                model=self.smart_model,
                extra_body=self._extra_for(self.smart_model),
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

    def _model_for(self, ctx: Ctx) -> str:
        return self.smart_model if ctx.role == "owner" else self.fast_model

    def _extra_for(self, model: str) -> dict[str, Any] | None:
        return self.fast_extra if model == self.fast_model else None

    async def _complete(
        self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], progress: Progress | None
    ) -> tuple[str, list[dict[str, str]], str | None]:
        """Один шаг модели в потоковом режиме: (текст, вызовы инструментов, finish_reason)."""
        stream = await self.llm.chat.completions.create(
            model=model, messages=messages, tools=tools, max_tokens=1500, stream=True,
            extra_body=self._extra_for(model),
        )
        text: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        finish: str | None = None
        async for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            if delta.content:
                text.append(delta.content)
                if progress and not calls:
                    await progress("".join(text))
            for tc in delta.tool_calls or []:
                slot = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function and tc.function.name:
                    slot["name"] = tc.function.name
                if tc.function and tc.function.arguments:
                    slot["arguments"] += tc.function.arguments
            if choice.finish_reason:
                finish = choice.finish_reason
        return "".join(text).strip(), [calls[i] for i in sorted(calls)], finish

    async def _run(self, ctx: Ctx, last_user_text: str, progress: Progress | None = None) -> Reply:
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
        model = self._model_for(ctx)
        urls: list[str] = []
        order: int | None = None
        empty_retry = False
        for step in range(MAX_STEPS):
            try:
                text, calls, finish = await self._complete(model, messages, tools, progress)
            except APIError as exc:
                log.warning("LLM error: %s", exc)
                self.store.log("agent", "llm_error", str(exc)[:300], ctx.school_id, student_id)
                return Reply(FALLBACK, urls)
            if not calls:
                if not text:
                    self.store.log("agent", "llm_empty", f"Пустой ответ модели (finish_reason={finish})",
                                   ctx.school_id, student_id)
                    if finish == "length" or (step < MAX_STEPS - 1 and not empty_retry):
                        empty_retry = True
                        messages.append({"role": "user", "content": "Ответь пользователю по существу, коротко."})
                        continue
                return Reply(text or FALLBACK, urls, None if urls else order)
            if text:
                self.store.log("agent", "thought", text[:500], ctx.school_id, student_id)
            messages.append({
                "role": "assistant",
                "content": text,
                "tool_calls": [
                    {"id": c["id"], "type": "function",
                     "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                    for c in calls
                ],
            })
            for call in calls:
                name = call["name"]
                if progress:
                    await progress(f"⏳ {TOOL_STATUS.get(name, 'Работаю')}…")
                try:
                    args = json.loads(call["arguments"] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("аргументы должны быть объектом")
                except ValueError as exc:
                    result: dict[str, Any] = {"error": f"Не удалось разобрать аргументы: {exc}"}
                else:
                    self.store.log("agent", "tool_call", f"Агент вызывает {name}", ctx.school_id, student_id, args)
                    result = await self.toolbox.call(ctx, name, args)
                if name == "start_enrollment" and isinstance(result.get("enrollment_id"), int):
                    order = result["enrollment_id"]
                for key in ("confirmation_url", "url"):
                    if isinstance(result.get(key), str) and result[key] not in urls:
                        urls.append(result[key])
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_result_text(result)})
        self.store.log("agent", "llm_error", "Превышено число шагов", ctx.school_id, student_id)
        return Reply(FALLBACK, urls)
