"""Подключение новой школы в диалоге: токен → описание и прайс → проверка → готово.

Владелец не пишет конфиг: присылает MCP-токен ЮKassa и описание школы своими
словами. Сильная модель собирает из текста каталог и правила, код проверяет
их схемой, а владелец подтверждает кнопкой.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from openai import APIError, AsyncOpenAI
from pydantic import ValidationError

from .config import TokenBox
from .db import Store
from .desk import PaymentDesk
from .mcp_gateway import McpError
from .models import SchoolConfig
from .money import fmt

log = logging.getLogger(__name__)

TAX_SYSTEMS = {1: "ОСН", 2: "УСН «доходы»", 3: "УСН «доходы минус расходы»", 4: "ЕНВД", 5: "ЕСХН", 6: "патент"}
VAT_CODES = {1: "без НДС", 2: "0%", 3: "10%", 4: "20%", 5: "10/110", 6: "20/120", 7: "5%", 8: "7%",
             9: "5/105", 10: "7/107", 11: "22%", 12: "22/122"}

CONFIG_TOOL = {
    "type": "function",
    "function": {
        "name": "save_school_config",
        "description": "Сохранить каталог и правила школы, собранные из описания владельца.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "about": {"type": "string", "description": "1–2 предложения о школе"},
                "curator": {"type": "string", "description": "Кто отвечает на сложные вопросы, контакт"},
                "faq": {"type": "string", "description": "Важные условия: доступ, сертификат, возвраты и т. п."},
                "courses": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "латиница, цифры и дефисы, например python-basic"},
                            "title": {"type": "string"},
                            "summary": {"type": "string"},
                            "program_url": {"type": "string",
                                            "description": "Ссылка на программу курса, если владелец её дал"},
                            "modules": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {"title": {"type": "string"}, "lessons": {"type": "integer"}},
                                    "required": ["title"],
                                },
                            },
                            "module_price": {"type": "number", "description": "Цена одного модуля в рублях"},
                            "interval_days": {"type": "integer", "description": "Сколько дней длится модуль"},
                            "allow_modules_plan": {"type": "boolean"},
                        },
                        "required": ["id", "title", "modules", "module_price"],
                    },
                },
                "rules": {
                    "type": "object",
                    "properties": {
                        "remind_days_before": {"type": "integer"},
                        "grace_days": {"type": "integer"},
                        "max_deferral_days": {"type": "integer"},
                        "full_refund_days": {"type": "integer"},
                    },
                },
                "receipt": {
                    "type": "object",
                    "properties": {
                        "vat_code": {"type": "integer", "description": "1 — без НДС, 4 — 20%, 11 — 22%"},
                        "tax_system_code": {"type": "integer",
                                            "description": "1 ОСН, 2 УСН доходы, 3 УСН доходы-расходы, 6 патент"},
                    },
                },
                "assumptions": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Что ты допустил сам, потому что в описании этого не было",
                },
            },
            "required": ["name", "courses", "assumptions"],
        },
    },
}

PARSE_SYSTEM = """Ты помогаешь владельцу онлайн-школы подключить ИИ-агента, который продаёт курсы и принимает оплату через ЮKassa.
Из описания владельца составь каталог и правила и обязательно вызови инструмент save_school_config — без текстового ответа.

Правила:
- Курс состоит из модулей; модуль — блок из нескольких уроков, оплачивается перед началом. Если модули не названы, назови их по смыслу («Модуль 1» и т. п.).
- module_price — цена одного модуля в рублях. Если дана только цена курса и число модулей — раздели поровну. Если курс нельзя покупать частями или он из одного блока — allow_modules_plan=false.
- interval_days — длительность модуля в днях (по умолчанию 30).
- Правила по умолчанию, если владелец не указал: напоминание за 1 день, льготный срок 3 дня, перенос до 7 дней, полный возврат в течение 14 дней.
- Чеки: если система налогообложения и НДС не указаны — УСН «доходы» (2) и без НДС (1).
- Если в описании есть ссылки на программы курсов — укажи их в program_url. Ссылки не придумывай.
- Ничего не выдумывай о содержании курсов. Всё, что ты допустил сам, перечисли в assumptions.
- Если описание дополняется исправлениями владельца — примени их к предыдущей версии и верни полный каталог заново."""


def vat_text(code: int) -> str:
    rate = VAT_CODES.get(code, f"код {code}")
    return rate if code == 1 else f"НДС {rate}"


def config_summary(cfg: SchoolConfig, assumptions: list[str]) -> str:
    lines = [f"Школа «{cfg.name}»", "", "Курсы:"]
    for c in cfg.courses:
        plan = "целиком или по модулям" if c.allow_modules_plan and c.module_count > 1 else "только целиком"
        lessons = sum(m.lessons or 0 for m in c.modules)
        lessons_text = f", уроков: {lessons}" if lessons else ""
        lines.append(
            f"• «{c.title}» — модулей: {c.module_count} по {fmt(c.module_kopecks)} = {fmt(c.total_kopecks)}"
            f"{lessons_text}; модуль {c.interval_days} дн.; оплата {plan}"
        )
    r = cfg.rules
    lines += [
        "",
        f"Правила: напоминание за {r.remind_days_before} дн., льготный срок {r.grace_days} дн., "
        f"перенос до {r.max_deferral_days} дн., полный возврат в течение {r.full_refund_days} дн.",
        f"Чеки: {TAX_SYSTEMS.get(cfg.receipt.tax_system_code, cfg.receipt.tax_system_code)}, "
        f"{vat_text(cfg.receipt.vat_code)}, услуга, полный расчёт.",
    ]
    if cfg.curator:
        lines.append(f"Куратор: {cfg.curator}")
    if assumptions:
        lines += ["", "Я допустил (проверьте):"] + [f"– {a}" for a in assumptions]
    return "\n".join(lines)


class Onboarding:
    def __init__(self, store: Store, desk: PaymentDesk, tokens: TokenBox, llm: AsyncOpenAI, model: str) -> None:
        self.store = store
        self.desk = desk
        self.tokens = tokens
        self.llm = llm
        self.model = model

    # --- состояние ----------------------------------------------------------

    def state(self, tg_id: int) -> dict[str, Any] | None:
        raw = self.store.get_setting(f"onboard:{tg_id}")
        return json.loads(raw) if raw else None

    def _save(self, tg_id: int, state: dict[str, Any] | None) -> None:
        if state is None:
            self.store.set_setting(f"onboard:{tg_id}", "")
        else:
            self.store.set_setting(f"onboard:{tg_id}", json.dumps(state, ensure_ascii=False))

    def start(self, tg_id: int) -> str:
        self._save(tg_id, {"step": "catalog"})
        return (
            "Подключим вашу школу за пару минут. Сначала соберём каталог — это можно попробовать без "
            "всяких ключей. В конце понадобится MCP-токен магазина ЮKassa: тестовый (на хакатоне его выдаёт "
            "@yookassa_hack_dev_bot) или настоящий — без него агент не сможет принимать оплату.\n\n"
            "Шаг 1 из 3. Опишите школу своими словами или вставьте текст с сайта: название, курсы, из чего "
            "состоят, цены, можно ли платить по модулям, условия возврата, кто куратор, система "
            "налогообложения.\n\nОтменить: /cancel"
        )

    def cancel(self, tg_id: int) -> None:
        self._save(tg_id, None)

    # --- шаги ---------------------------------------------------------------

    async def accept_description(self, tg_id: int, text: str) -> tuple[str, bool]:
        """Шаг 1–2: описание или исправления. Возвращает (сообщение, нужны ли кнопки подтверждения)."""
        state = self.state(tg_id) or {}
        previous = state.get("draft")
        cfg, assumptions, error = await self._parse(text, previous)
        if cfg is None:
            return f"Не получилось собрать каталог: {error}\nОпишите курсы и цены чуть подробнее.", False
        state.update({"step": "confirm", "draft": json.loads(cfg.model_dump_json()), "assumptions": assumptions})
        self._save(tg_id, state)
        return (
            "Шаг 2 из 3. Проверьте, как я понял:\n\n" + config_summary(cfg, assumptions) +
            "\n\nЕсли что-то не так — просто напишите, что исправить."
        ), True

    def approve_draft(self, tg_id: int) -> str | None:
        """Каталог подтверждён — просим токен."""
        state = self.state(tg_id)
        if not state or state.get("step") != "confirm":
            return None
        state["step"] = "token"
        self._save(tg_id, state)
        return (
            "Каталог готов ✅\n\n"
            "Шаг 3 из 3. Пришлите MCP-токен магазина ЮKassa — тестовый или настоящий.\n"
            "• Хакатон: токен выдаёт @yookassa_hack_dev_bot.\n"
            "• Свой магазин: личный кабинет → Интеграция → Доступы к магазину → Токены для MCP-сервера.\n"
            "Сообщение с токеном я сразу удалю из чата, токен хранится зашифрованным."
        )

    async def accept_token(self, tg_id: int, token: str, owner_name: str | None) -> tuple[str, int | None]:
        """Шаг 3: проверяет токен в ЮKassa и создаёт школу. Возвращает (сообщение, id школы)."""
        state = self.state(tg_id)
        if not state or state.get("step") != "token" or "draft" not in state:
            return "Сначала соберём каталог: /new", None
        token = token.strip()
        if len(token) < 20 or " " in token:
            return "Это не похоже на MCP-токен. Пришлите токен целиком одним сообщением.", None
        try:
            tools = await self.desk.gateway_for_token(token).list_tools()
        except McpError:
            return "ЮKassa не приняла токен. Проверьте, что это токен для MCP-сервера, и пришлите ещё раз.", None
        missing = {"create_payment", "get_payment"} - {t["name"] for t in tools}
        if missing:
            return f"Токен работает, но не хватает инструментов: {', '.join(sorted(missing))}.", None
        cfg = SchoolConfig.model_validate(state["draft"])
        school_id = self.store.create_school(cfg.name, tg_id, self.tokens.seal(token), cfg.model_dump_json())
        self.store.log("owner", "school_created",
                       f"Подключена школа «{cfg.name}» через диалог, инструментов MCP: {len(tools)}", school_id)
        self.store.set_user(tg_id, owner_name, "owner", school_id)
        self._save(tg_id, None)
        return f"✅ Токен работает: ЮKassa открыла агенту {len(tools)} инструментов.", school_id

    # --- разбор описания сильной моделью ----------------------------------

    async def _parse(
        self, text: str, previous: dict[str, Any] | None
    ) -> tuple[SchoolConfig | None, list[str], str]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": PARSE_SYSTEM}]
        if previous:
            messages.append({"role": "user", "content": "Текущая версия каталога:\n" +
                             json.dumps(previous, ensure_ascii=False)})
            messages.append({"role": "user", "content": f"Исправления владельца: {text}"})
        else:
            messages.append({"role": "user", "content": text})
        error = "модель не ответила"
        for _ in range(2):
            try:
                resp = await self.llm.chat.completions.create(
                    model=self.model, messages=messages, tools=[CONFIG_TOOL], max_tokens=4000,
                )
            except APIError as exc:
                log.warning("Разбор прайса: %s", exc)
                return None, [], "сервис модели недоступен, попробуйте через минуту"
            calls = resp.choices[0].message.tool_calls or []
            if not calls:
                error = "модель не вернула каталог"
                messages.append({"role": "user", "content": "Вызови save_school_config."})
                continue
            raw = calls[0].function.arguments or "{}"
            try:
                data = json.loads(raw)
                assumptions = [str(a) for a in data.pop("assumptions", [])][:10]
                return SchoolConfig.model_validate(data), assumptions, ""
            except (ValueError, ValidationError) as exc:
                error = str(exc)[:500]
                messages.append({"role": "assistant", "content": "", "tool_calls": [
                    {"id": calls[0].id, "type": "function",
                     "function": {"name": "save_school_config", "arguments": raw}}]})
                messages.append({"role": "tool", "tool_call_id": calls[0].id,
                                 "content": f"Ошибка проверки: {error}. Исправь и вызови снова."})
        return None, [], error
