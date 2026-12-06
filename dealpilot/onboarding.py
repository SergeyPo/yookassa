"""Подключение новой школы в диалоге: токен → описание и прайс → проверка → готово.

Владелец не пишет конфиг: присылает MCP-токен ЮKassa и описание школы своими
словами. Сильная модель собирает из текста каталог и правила, код проверяет
их схемой, а владелец подтверждает кнопкой.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from openai import APIError, AsyncOpenAI
from pydantic import ValidationError

from .config import TokenBox
from .db import Store, iso, parse
from .desk import PaymentDesk
from .mcp_gateway import McpError
from .models import SchoolConfig
from .money import fmt
from .sitefetch import find_urls, site_text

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
- Ничего не выдумывай о содержании курсов. Всё, что ты допустил сам, перечисли в assumptions — коротко, до 5 пунктов, только то, что владельцу стоит проверить (не перечисляй то, что совпало с умолчаниями).
- Если описание дополняется исправлениями владельца — примени их к предыдущей версии и верни полный каталог заново.
- Если дан текст сайта или документа школы — курсы, цены, длительность, число модулей или месяцев и условия возврата бери оттуда. Цена за месяц — это цена модуля длиной 30 дней. program_url бери только из адресов страниц и ссылок, которые есть в тексте. Отзывы, таймеры акций и маркетинговые обещания не переноси. Скидки «только сегодня» не учитывай, бери обычную цену и упомяни это в assumptions.
- Ответы владельца на вопросы анкеты важнее текста сайта.
- Курсы без цены (бесплатные, «цена по запросу») в каталог не включай — перечисли их в assumptions.
- Не больше 8 курсов. Если ссылка ведёт на страницу одного курса — он обязательно первый; остальные бери, только если у них есть цена. Остальные курсы с сайта упомяни одной строкой в assumptions. FAQ и описания пиши коротко."""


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


STATE_TTL = timedelta(hours=48)

# Анкета подключения: короткие вопросы с пояснением и быстрыми ответами кнопками.
QUESTIONS: list[dict[str, Any]] = [
    {
        "key": "name",
        "title": "Название школы",
        "text": "Как называется школа и чему вы учите? Одной-двумя фразами.\n\n"
                "Например: «Школа «Код с нуля» — программирование для взрослых новичков».",
        "buttons": [],
    },
    {
        "key": "courses",
        "title": "Курсы и цены",
        "text": "Какие у вас курсы? Для каждого: название, из скольких модулей или месяцев состоит, сколько "
                "уроков, цена и можно ли платить по частям. Если есть страница с программой — добавьте ссылку.\n\n"
                "Например: «Python с нуля — 4 модуля по месяцу, 28 уроков, 19 600 ₽, можно по модулям. "
                "Git за выходные — 5 уроков, 1 990 ₽, только целиком».",
        "buttons": [],
    },
    {
        "key": "refund",
        "title": "Возврат",
        "text": "Какие условия возврата? Можно своими словами или выбрать стандартные.",
        "buttons": [("Стандартные: 14 дней полностью, потом за неначатые модули",
                     "полный возврат в течение 14 дней после оплаты, позже — только за модули, которые ещё не начались")],
    },
    {
        "key": "curator",
        "title": "Куратор",
        "text": "Кому агент будет передавать сложные вопросы и жалобы? Напишите имя и контакт: Telegram "
                "@username или телефон. Это можете быть вы.",
        "buttons": [("Это я", "@me")],
    },
    {
        "key": "tax",
        "title": "Налоги для чеков",
        "text": "Какая у школы система налогообложения? Она нужна для чеков 54-ФЗ. Если не уверены — "
                "уточните у бухгалтера, потом можно поменять через /edit.",
        "buttons": [("УСН «доходы»", "УСН «доходы», без НДС"),
                    ("УСН «доходы − расходы»", "УСН «доходы минус расходы», без НДС"),
                    ("Патент", "патент, без НДС"),
                    ("ОСН", "общая система налогообложения, НДС 22%")],
    },
]


@dataclass
class Prompt:
    """Что показать владельцу: текст, кнопки (подпись, callback_data) и нужен ли разбор каталога."""

    text: str
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)
    build: bool = False


class Onboarding:
    def __init__(self, store: Store, desk: PaymentDesk, tokens: TokenBox, llm: AsyncOpenAI, model: str,
                 fallback_model: str | None = None) -> None:
        self.store = store
        self.desk = desk
        self.tokens = tokens
        self.llm = llm
        self.model = model
        self.fallback_model = fallback_model or model  # вторая попытка — другой моделью

    # --- состояние: хранится 48 часов, чтобы можно было вернуться ----------

    def state(self, tg_id: int) -> dict[str, Any] | None:
        raw = self.store.get_setting(f"onboard:{tg_id}")
        if not raw:
            return None
        state = json.loads(raw)
        updated = parse(state.get("updated_at"))
        # без отметки времени — подключение по старой схеме: считаем устаревшим
        if updated is None or self.store.now() - updated > STATE_TTL:
            self._save(tg_id, None)
            return None
        return state

    def _save(self, tg_id: int, state: dict[str, Any] | None) -> None:
        if state is None:
            self.store.set_setting(f"onboard:{tg_id}", "")
            return
        state["updated_at"] = iso(self.store.now())
        self.store.set_setting(f"onboard:{tg_id}", json.dumps(state, ensure_ascii=False))

    def cancel(self, tg_id: int) -> None:
        self._save(tg_id, None)

    def unfinished(self, tg_id: int) -> str | None:
        """Описание незаконченного подключения для кнопки «Продолжить»."""
        state = self.state(tg_id)
        if not state or state.get("mode") == "edit":
            return None
        step = state.get("step", "")
        if step.startswith("q"):
            return f"вопрос {int(step[1:]) + 1} из {len(QUESTIONS)}"
        if state.get("mode") == "attach":
            return None
        return {"confirm": "проверка каталога", "launch": "запуск", "token": "ввод MCP-токена"}.get(step)

    # --- анкета -------------------------------------------------------------

    def start(self, tg_id: int) -> Prompt:
        self._save(tg_id, {"step": "q0", "answers": {}})
        intro = (
            f"Подключим вашу школу: {len(QUESTIONS)} коротких вопросов, потом я соберу каталог, вы проверите, "
            "и в конце понадобится MCP-токен магазина ЮKassa — тестовый (на хакатоне его выдаёт "
            "@yookassa_hack_dev_bot) или настоящий. Попробовать можно без токена.\n"
            "Ответы сохраняются на 48 часов — можно прерваться и вернуться. Отменить: /cancel\n\n"
            "⚡️ Быстрее всего — пришлите ссылку на сайт или лендинг школы либо файл с прайсом (PDF, DOCX, TXT): "
            "я сам соберу курсы, цены и условия, вам останется проверить.\n\n"
        )
        prompt = self.question(0)
        prompt.text = intro + prompt.text
        return prompt

    def resume(self, tg_id: int) -> Prompt | None:
        state = self.state(tg_id)
        if not state:
            return None
        step = state.get("step", "")
        if step.startswith("q"):
            return self.question(int(step[1:]))
        if step == "confirm" and state.get("draft"):
            cfg = SchoolConfig.model_validate(state["draft"])
            return self.confirm_prompt(cfg, state.get("assumptions", []), state.get("mode") == "edit")
        if step == "launch":
            state["step"] = "confirm"
            self._save(tg_id, state)
            return self.approve_draft(tg_id)
        if step == "token":
            return Prompt(self.token_text())
        return None

    @staticmethod
    def question(index: int) -> Prompt:
        q = QUESTIONS[index]
        rows = [[(label, f"obq:{index}:{i}")] for i, (label, _) in enumerate(q["buttons"])]
        if index > 0:
            rows.append([("← Назад", f"obq:{index}:back")])
        return Prompt(f"Вопрос {index + 1} из {len(QUESTIONS)}. {q['title']}\n\n{q['text']}", rows)

    def answer(self, tg_id: int, text: str, owner_contact: str = "") -> Prompt | None:
        """Ответ на текущий вопрос анкеты (текстом или кнопкой). None — анкета сейчас не на вопросе."""
        state = self.state(tg_id)
        if not state or not str(state.get("step", "")).startswith("q"):
            return None
        index = int(state["step"][1:])
        if text == "@back":
            state["step"] = f"q{max(0, index - 1)}"
            self._save(tg_id, state)
            return self.question(max(0, index - 1))
        if text == "@me":
            text = f"владелец школы, {owner_contact}" if owner_contact else "владелец школы"
        text = text.strip()
        if not text:
            return self.question(index)
        state.setdefault("answers", {})[QUESTIONS[index]["key"]] = text[:3000]
        urls = find_urls(text) if index <= 1 else []
        if urls:
            sources = state.setdefault("sources", [])
            sources += [u for u in urls if u not in sources]
            if index == 0 and len(text.split()) <= len(urls) + 3:
                return self._quick_build(tg_id, state, owner_contact, "⏳ Читаю сайт и собираю каталог…")
        if state.pop("redo_courses", False) and index == 1:
            # после неудачной сборки переспросили только курсы — остальные ответы уже есть
            if state.get("quick"):
                return self._quick_build(tg_id, state, owner_contact, "⏳ Собираю каталог…")
            state["step"] = "building"
            self._save(tg_id, state)
            return Prompt("⏳ Собираю каталог…", build=True)
        if index + 1 < len(QUESTIONS):
            state["step"] = f"q{index + 1}"
            self._save(tg_id, state)
            return self.question(index + 1)
        state["step"] = "building"
        self._save(tg_id, state)
        return Prompt("⏳ Собираю каталог из ваших ответов…", build=True)

    def _quick_build(self, tg_id: int, state: dict[str, Any], owner_contact: str, status: str) -> Prompt:
        """Каталог по сайту или файлу: остальные вопросы пропускаем, владелец проверит итог."""
        answers = state.setdefault("answers", {})
        if find_urls(answers.get("name", "")):
            answers.pop("name")  # в «названии» была только ссылка — название возьмём с сайта
        owner = f"владелец школы, {owner_contact}" if owner_contact else "владелец школы"
        answers.setdefault("curator", f"контакт куратора с сайта, а если его там нет — {owner}")
        state["quick"] = True
        state["step"] = "building"
        self._save(tg_id, state)
        return Prompt(status, build=True)

    def accept_document(self, tg_id: int, filename: str, data: bytes, owner_contact: str = "") -> Prompt | None:
        """Файл с прайсом или программой на первых вопросах анкеты. None — анкета не на вопросе."""
        state = self.state(tg_id)
        if not state or state.get("step") not in ("q0", "q1"):
            return None
        text = document_text(filename, data)
        if not text.strip():
            return Prompt("Не получилось достать текст из файла. Подойдут PDF с текстом, DOCX, TXT или "
                          "ссылка на сайт. Можно и просто ответить на вопрос текстом.")
        state["document"] = {"name": filename[:100], "text": text[:20000]}
        return self._quick_build(tg_id, state, owner_contact, f"⏳ Читаю «{filename[:60]}» и собираю каталог…")

    async def _sources_text(self, urls: list[str]) -> tuple[str, list[str]]:
        """Тексты сайтов по ссылкам владельца и список того, что прочитать не удалось."""
        blocks, problems = [], []
        for url in urls[:3]:
            text, error = await site_text(url)
            if text:
                blocks.append(f"Текст сайта школы ({url}):\n{text}")
            else:
                problems.append(f"{url}: {error}")
        return "\n\n".join(blocks), problems

    def button_value(self, index: int, choice: str) -> str:
        if choice == "back":
            return "@back"
        return QUESTIONS[index]["buttons"][int(choice)][1]

    async def build_draft(self, tg_id: int) -> Prompt:
        """Все ответы собраны: сильная модель строит каталог, код проверяет схемой."""
        state = self.state(tg_id) or {}
        answers = state.get("answers", {})
        text = "Ответы владельца:\n" + "\n".join(
            f"{q['title']}: {answers.get(q['key'], 'не указано')}" for q in QUESTIONS)
        site, problems = await self._sources_text(state.get("sources", []))
        if site:
            text += "\n\n" + site
        doc = state.get("document")
        if doc:
            text += f"\n\nТекст документа школы «{doc['name']}»:\n{doc['text']}"
        if state.get("quick") and not site and not doc and not answers.get("courses"):
            state.update({"step": "q1", "sources": [], "redo_courses": True})
            self._save(tg_id, state)
            prompt = self.question(1)
            prompt.text = (f"Не получилось прочитать сайт — {'; '.join(problems) or 'нет текста'}. "
                           "Так бывает со сложными сайтами.\n\nОпишите курсы и цены текстом, можно добавить "
                           "название школы. Остальное возьму стандартным — проверите в конце.\n\n" + prompt.text)
            return prompt
        cfg, assumptions, error = await self._parse(text, None)
        if cfg is None:
            state.update({"step": "q1", "redo_courses": True})
            self._save(tg_id, state)
            prompt = self.question(1)
            prompt.text = f"Не получилось собрать каталог: {error}\nОпишите курсы чуть подробнее.\n\n" + prompt.text
            return prompt
        if problems:
            assumptions = [f"не открылась ссылка {p}" for p in problems] + assumptions
        state.update({"step": "confirm", "draft": json.loads(cfg.model_dump_json()), "assumptions": assumptions})
        self._save(tg_id, state)
        return self.confirm_prompt(cfg, assumptions, edit=False)

    @staticmethod
    def confirm_prompt(cfg: SchoolConfig, assumptions: list[str], edit: bool) -> Prompt:
        head = "Проверьте изменения:" if edit else "Проверьте, как я понял:"
        ok = "✅ Сохранить" if edit else "✅ Всё верно — дальше"
        return Prompt(
            f"{head}\n\n{config_summary(cfg, assumptions)}\n\nЕсли что-то не так — просто напишите, что исправить.",
            [[(ok, "ob:ok")], [("✖️ Отмена", "ob:cancel")]],
        )

    async def accept_correction(self, tg_id: int, text: str) -> Prompt:
        """Исправления текстом к собранному каталогу (и при подключении, и при /edit)."""
        state = self.state(tg_id) or {}
        site, problems = await self._sources_text(find_urls(text))
        if site:
            text += "\n\nОбнови каталог по тексту сайта:\n" + site
        cfg, assumptions, error = await self._parse(text, state.get("draft"))
        if problems:
            assumptions = [f"не открылась ссылка {p}" for p in problems] + assumptions
        if cfg is None:
            return Prompt(f"Не получилось применить изменения: {error}\nСформулируйте, пожалуйста, иначе.")
        state.update({"step": "confirm", "draft": json.loads(cfg.model_dump_json()), "assumptions": assumptions})
        self._save(tg_id, state)
        return self.confirm_prompt(cfg, assumptions, edit=state.get("mode") == "edit")

    # --- токен и создание школы ---------------------------------------------

    @staticmethod
    def token_text() -> str:
        return (
            "Каталог готов ✅\n\n"
            "Последний шаг. Пришлите MCP-токен магазина ЮKassa — тестовый или настоящий.\n"
            "• Хакатон: токен выдаёт @yookassa_hack_dev_bot.\n"
            "• Свой магазин: личный кабинет → Интеграция → Доступы к магазину → Токены для MCP-сервера.\n"
            "Сообщение с токеном я сразу удалю из чата, токен хранится зашифрованным."
        )

    def approve_draft(self, tg_id: int) -> Prompt | None:
        """Каталог подтверждён. При /edit — сохраняем; при подключении — выбор: тест или токен."""
        state = self.state(tg_id)
        if not state or state.get("step") != "confirm":
            return None
        if state.get("mode") == "edit":
            cfg = SchoolConfig.model_validate(state["draft"])
            school = self.store.school(state["school_id"])
            if school is None or school["owner_tg_id"] != tg_id:
                self._save(tg_id, None)
                return Prompt("Школа не найдена.")
            self.store.update_school_config(school["id"], cfg.name, cfg.model_dump_json())
            self.store.log("owner", "school_edited", "Владелец изменил каталог и правила", school["id"])
            self._save(tg_id, None)
            return Prompt("✅ Изменения сохранены. Новые цены и правила действуют для новых записей; у уже "
                          "оформленных студентов график и суммы не меняются.")
        state["step"] = "launch"
        self._save(tg_id, state)
        return Prompt(
            "Каталог готов ✅\n\nКак запустить школу?\n"
            "• Тестовый режим — без ЮKassa и без денег: агент работает по-настоящему, а оплата имитируется "
            "кнопкой. Удобно проверить всё глазами студента. Подключить ЮKassa можно потом командой /token.\n"
            "• Рабочий режим — сразу с MCP-токеном магазина ЮKassa (тестовым или настоящим).",
            [[("🧪 Запустить в тестовом режиме", "ob:sandbox")], [("🔑 Ввести MCP-токен", "ob:token")]],
        )

    def ask_token(self, tg_id: int) -> str | None:
        state = self.state(tg_id)
        if not state or state.get("step") not in ("launch", "token"):
            return None
        state["step"] = "token"
        self._save(tg_id, state)
        return self.token_text()

    def launch_sandbox(self, tg_id: int, owner_name: str | None) -> int | None:
        """Создать школу без токена: тестовый режим, платежи имитируются."""
        state = self.state(tg_id)
        if not state or state.get("step") not in ("launch", "token") or "draft" not in state:
            return None
        cfg = SchoolConfig.model_validate(state["draft"])
        school_id = self.store.create_school(cfg.name, tg_id, "", cfg.model_dump_json())
        self.store.log("owner", "school_created", f"Школа «{cfg.name}» запущена в тестовом режиме", school_id)
        self.store.set_user(tg_id, owner_name, "owner", school_id)
        self._save(tg_id, None)
        return school_id

    def start_attach(self, tg_id: int, school_id: int) -> str:
        """/token: подключить ЮKassa к школе в тестовом режиме (или заменить токен)."""
        self._save(tg_id, {"mode": "attach", "school_id": school_id, "step": "token"})
        return self.token_text().replace("Каталог готов ✅\n\nПоследний шаг. ", "")

    async def accept_token(self, tg_id: int, token: str, owner_name: str | None) -> tuple[str, int | None]:
        """Проверяет токен в ЮKassa и создаёт школу. Возвращает (сообщение, id школы)."""
        state = self.state(tg_id)
        attach = bool(state and state.get("mode") == "attach")
        if not state or state.get("step") != "token" or ("draft" not in state and not attach):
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
        if attach:
            school = self.store.school(state["school_id"])
            if school is None or school["owner_tg_id"] != tg_id:
                self._save(tg_id, None)
                return "Школа не найдена.", None
            self.desk.attach_token(school["id"], token)
            self.store.log("owner", "token_attached", f"Подключён MCP-токен ЮKassa, инструментов: {len(tools)}",
                           school["id"])
            self._save(tg_id, None)
            return (f"✅ Токен работает: ЮKassa открыла агенту {len(tools)} инструментов. Школа переведена в "
                    "рабочий режим — дальше платежи идут через ЮKassa."), school["id"]
        cfg = SchoolConfig.model_validate(state["draft"])
        school_id = self.store.create_school(cfg.name, tg_id, self.tokens.seal(token), cfg.model_dump_json())
        self.store.log("owner", "school_created",
                       f"Подключена школа «{cfg.name}» через диалог, инструментов MCP: {len(tools)}", school_id)
        self.store.set_user(tg_id, owner_name, "owner", school_id)
        self._save(tg_id, None)
        return f"✅ Токен работает: ЮKassa открыла агенту {len(tools)} инструментов.", school_id

    # --- редактирование после запуска ---------------------------------------

    def start_edit(self, tg_id: int, school_id: int) -> Prompt:
        school = self.store.school(school_id)
        assert school is not None
        cfg = SchoolConfig.model_validate_json(school["config_json"])
        self._save(tg_id, {"mode": "edit", "school_id": school_id, "step": "confirm",
                           "draft": json.loads(cfg.model_dump_json()), "assumptions": []})
        return Prompt(
            "Сейчас в школе так:\n\n" + config_summary(cfg, []) +
            "\n\nЧто изменить? Напишите своими словами, например: «Python подорожал до 5 500 ₽ за модуль», "
            "«добавь курс SQL за 9 900 ₽, 2 модуля», «возврат 30 дней», «куратор — Анна, @anna» "
            "или «обнови цены по сайту https://…».\n"
            "Отменить: /cancel"
        )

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
        for attempt in range(2):
            try:
                resp = await self.llm.chat.completions.create(
                    model=self.model if attempt == 0 else self.fallback_model, messages=messages, tools=[CONFIG_TOOL], max_tokens=10000,
                )
            except APIError as exc:
                log.warning("Разбор прайса: %s", exc)
                return None, [], "сервис модели недоступен, попробуйте через минуту"
            calls = resp.choices[0].message.tool_calls or []
            if not calls:
                log.info("Разбор прайса без вызова инструмента, finish_reason=%s", resp.choices[0].finish_reason)
                error = "модель не вернула каталог"
                messages.append({"role": "user", "content": "Вызови save_school_config."})
                continue
            raw = calls[0].function.arguments or "{}"
            try:
                data = json.loads(raw)
                assumptions = [str(a) for a in data.pop("assumptions", [])][:10]
                skipped = drop_unpriced(data)
                if skipped:
                    assumptions.insert(0, "без цены, поэтому пропустил: " + ", ".join(skipped[:6])
                                       + " — напишите цену, если продаёте их")
                if not data.get("courses"):
                    return None, [], "не нашёл курсов с ценой"
                return SchoolConfig.model_validate(data), assumptions, ""
            except (ValueError, ValidationError) as exc:
                log.info("Каталог не прошёл проверку: %s", exc)
                error = "каталог не прошёл проверку"
                messages.append({"role": "assistant", "content": "", "tool_calls": [
                    {"id": calls[0].id, "type": "function",
                     "function": {"name": "save_school_config", "arguments": raw}}]})
                messages.append({"role": "tool", "tool_call_id": calls[0].id,
                                 "content": f"Ошибка проверки: {error}. Исправь и вызови снова."})
        return None, [], error


def document_text(filename: str, data: bytes) -> str:
    """Текст из файла владельца: PDF (текстовый слой), DOCX, TXT/CSV/MD."""
    name = filename.lower()
    try:
        if name.endswith(".pdf"):
            import io

            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            return "\n".join((page.extract_text() or "") for page in reader.pages[:30])
        if name.endswith(".docx"):
            import io
            import re
            import zipfile

            with zipfile.ZipFile(io.BytesIO(data)) as z:
                xml = z.read("word/document.xml").decode("utf-8", errors="replace")
            xml = re.sub(r"</w:p>", "\n", xml)
            return re.sub(r"<[^>]+>", "", xml)
        if name.endswith((".txt", ".md", ".csv")):
            return data.decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001 — битый файл = просто нет текста
        log.info("Не удалось прочитать файл %s: %s", filename, exc)
    return ""


def drop_unpriced(data: dict[str, Any]) -> list[str]:
    """Убирает курсы без цены или без модулей: их нельзя продать, а проверка схемы отвергла бы весь каталог."""
    kept, skipped = [], []
    for course in data.get("courses") or []:
        try:
            ok = float(str(course.get("module_price", 0)).replace(" ", "").replace(",", ".")) > 0
        except ValueError:
            ok = False
        if ok and course.get("modules"):
            kept.append(course)
        else:
            skipped.append(str(course.get("title") or course.get("id") or "курс"))
    data["courses"] = kept
    return skipped
