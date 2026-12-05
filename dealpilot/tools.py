"""Инструменты агента.

Два вида инструментов:
  * инструменты MCP ЮKassa — их схемы берутся из tools/list реального сервера,
    из них убираются поля, которые заполняет код (чек, субаккаунт, сохранённая карта);
  * инструменты школы — записи на курс, контакты, перенос, возвраты, сводки.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import timedelta
from typing import Any

from . import billing
from .db import Store, parse
from .desk import PaymentDesk
from .guard import ROLE_TOOLS, Ctx
from .money import amount, fmt

# Поля MCP-схем, которые модель не заполняет: их подставляет слой правил.
HIDDEN_FIELDS = {
    "create_payment": ["receipt", "gateway_id", "payment_method_id", "save_payment_method"],
    "create_invoice": ["receipt", "gateway_id", "cart"],
    "create_refund": ["receipt"],
}
EXTRA_HINTS = {
    "create_payment": " Чек 54-ФЗ и сохранение карты для автосписаний добавляет система по правилам школы. "
                      "Сумма должна совпадать с графиком (to_pay_now из start_enrollment или из состояния студента).",
    "create_invoice": " Счёт со сроком оплаты. Состав корзины и чек подставляет система.",
    "create_refund": " Возврат не выполняется сразу: система проверит сумму по правилам школы и отправит "
                     "заявку владельцу на подтверждение.",
}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _fn(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


STUDENT_TOOLS = [
    _fn("save_contact", "Сохранить email или телефон студента для отправки чеков.",
        {"email": {"type": "string"}, "phone": {"type": "string", "description": "Формат 79001234567"}}, []),
    _fn("start_enrollment",
        "Оформить запись на курс и построить график платежей. Возвращает сумму к оплате сейчас.",
        {
            "course_id": {"type": "string"},
            "plan": {"type": "string", "enum": ["full", "modules"],
                     "description": "full — курс целиком, modules — оплата перед каждым модулем"},
            "autopay_consent": {"type": "boolean",
                                "description": "true только если студент явно согласился на автосписания "
                                               "следующих модулей с карты"},
            "email": {"type": "string", "description": "Email для чека, если студент его только что назвал"},
            "phone": {"type": "string", "description": "Телефон для чека, если студент его только что назвал"},
        },
        ["course_id", "plan", "autopay_consent"]),
    _fn("defer_payment", "Перенести ближайший неоплаченный платёж на несколько дней (в пределах правил школы).",
        {"days": {"type": "integer", "minimum": 1}, "reason": {"type": "string"}}, ["days", "reason"]),
    _fn("refund_info", "Рассчитать, сколько и по каким платежам можно вернуть по правилам школы.", {}, []),
    _fn("escalate_to_human", "Передать вопрос куратору/владельцу: жалоба, спорная ситуация, просьба вне правил.",
        {"summary": {"type": "string", "description": "Суть вопроса и что уже сделано"}}, ["summary"]),
]

OWNER_TOOLS = [
    _fn("school_overview", "Сводка по школе из базы: студенты, записи, графики, просрочки, заявки.", {}, []),
    _fn("recent_journal", "Последние решения агента и операции из журнала.",
        {"limit": {"type": "integer", "minimum": 1, "maximum": 50}}, []),
]


class ToolBox:
    def __init__(self, store: Store, desk: PaymentDesk) -> None:
        self.store = store
        self.desk = desk

    # --- описание инструментов для модели ---------------------------------

    async def specs(self, ctx: Ctx) -> list[dict[str, Any]]:
        allowed = ROLE_TOOLS[ctx.role]
        mcp_tools = await self.desk.gateway(ctx.school_id).list_tools()
        specs = []
        for tool in mcp_tools:
            if tool["name"] not in allowed:
                continue
            schema = copy.deepcopy(tool["input_schema"])
            schema.pop("$schema", None)
            props = schema.get("properties", {})
            for hidden in HIDDEN_FIELDS.get(tool["name"], []):
                props.pop(hidden, None)
            schema["required"] = [r for r in schema.get("required", []) if r in props]
            specs.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": (tool["description"] + EXTRA_HINTS.get(tool["name"], "")).strip(),
                    "parameters": schema,
                },
            })
        specs.extend(STUDENT_TOOLS if ctx.role == "student" else OWNER_TOOLS)
        return specs

    # --- исполнение -------------------------------------------------------

    async def call(self, ctx: Ctx, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name in ROLE_TOOLS[ctx.role]:
            return await self.desk.execute(ctx, name, args)
        handler = getattr(self, f"_{ctx.role}_{name}", None)
        if handler is None:
            return {"error": f"Неизвестный инструмент {name}"}
        try:
            return await handler(ctx, **args)
        except TypeError as exc:
            return {"error": f"Неверные аргументы для {name}: {exc}"}

    def _log(self, ctx: Ctx, kind: str, text: str, data: Any = None) -> None:
        self.store.log("agent", kind, text, ctx.school_id, ctx.student["id"] if ctx.student else None, data)

    def _fresh_student(self, ctx: Ctx) -> None:
        assert ctx.student is not None
        ctx.student = self.store.student(ctx.student["id"])

    # --- инструменты студента ---------------------------------------------

    async def _student_save_contact(self, ctx: Ctx, email: str | None = None, phone: str | None = None) -> dict[str, Any]:
        email = (email or "").strip() or None
        phone = re.sub(r"\D", "", phone or "") or None
        if email and not EMAIL_RE.match(email):
            return {"error": "Похоже, email с ошибкой"}
        if phone and not (10 <= len(phone) <= 15):
            return {"error": "Телефон нужен в международном формате, например 79001234567"}
        if not email and not phone:
            return {"error": "Нужен email или телефон"}
        assert ctx.student is not None
        self.store.set_student_contact(ctx.student["id"], email, phone)
        self._fresh_student(ctx)
        self._log(ctx, "contact_saved", "Сохранён контакт для чеков")
        return {"ok": True}

    async def _student_start_enrollment(
        self, ctx: Ctx, course_id: str, plan: str, autopay_consent: bool = False,
        email: str | None = None, phone: str | None = None,
    ) -> dict[str, Any]:
        assert ctx.student is not None
        if email or phone:
            saved = await self._student_save_contact(ctx, email=email, phone=phone)
            if "error" in saved:
                return saved
        self._fresh_student(ctx)
        course = ctx.cfg.course(course_id)
        if course is None:
            return {"error": f"Нет курса {course_id}. Доступные: {', '.join(c.id for c in ctx.cfg.courses)}"}
        if plan not in ("full", "modules"):
            return {"error": "plan должен быть full или modules"}
        if plan == "modules" and (not course.allow_modules_plan or course.module_count == 1):
            return {"error": "Этот курс оплачивается только целиком"}
        if not (ctx.student.get("email") or ctx.student.get("phone")):
            return {"error": "Сначала нужен email или телефон для чека: спроси и вызови save_contact"}
        for e in self.store.enrollments_of_student(ctx.student["id"]):
            if e["course_id"] == course_id and e["status"] in ("active", "paused", "completed"):
                return {"error": "Студент уже записан на этот курс"}
        self.store.cancel_draft_enrollments(ctx.student["id"])
        consent = bool(autopay_consent) and plan == "modules"
        schedule = billing.build_schedule(course, plan, self.store.now())  # type: ignore[arg-type]
        enrollment_id = self.store.create_enrollment(
            ctx.school_id, ctx.student["id"], course.id, plan, consent, schedule
        )
        installments = self.store.installments(enrollment_id)
        first = installments[0]
        self._log(
            ctx, "enrollment_created",
            f"Запись на «{course.title}», {'целиком' if plan == 'full' else 'по модулям'}, "
            f"к оплате сейчас {fmt(first['amount'])}; согласие на автосписания: {'да' if consent else 'нет'}",
        )
        return {
            "enrollment_id": enrollment_id,
            "to_pay_now": amount(first["amount"]),
            "to_pay_now_text": fmt(first["amount"]),
            "description": billing.payment_description(course, first),
            "schedule": [
                {"платёж": i["seq"], "за что": billing.installment_title(course, i), "сумма": fmt(i["amount"]),
                 "срок": "сейчас" if i["seq"] == 1 else f"примерно через {course.interval_days * (i['seq'] - 1)} дн."}
                for i in installments
            ],
            "autopay": (
                "согласие получено: карта сохранится при первой оплате, следующие модули спишем после "
                "предупреждения" if consent else "без автосписаний: перед каждым модулем пришлём ссылку"
            ),
            "next_step": (
                "Не вызывай create_payment: система сама покажет студенту карточку заказа с кнопкой "
                "«Подтвердить и оплатить». Коротко попроси проверить данные и нажать кнопку. Если студент "
                "подтвердит текстом — тогда вызови create_payment с amount = to_pay_now."
            ),
        }

    async def _student_defer_payment(self, ctx: Ctx, days: int, reason: str = "") -> dict[str, Any]:
        assert ctx.student is not None
        limit = ctx.cfg.rules.max_deferral_days
        if days < 1:
            return {"error": "Нужно минимум 1 день"}
        if days > limit:
            return {"error": f"Без владельца можно перенести максимум на {limit} дн. Предложи меньший срок "
                             "или вызови escalate_to_human"}
        for e in self.store.enrollments_of_student(ctx.student["id"]):
            if e["status"] not in ("active", "paused"):
                continue
            for inst in self.store.installments(e["id"]):
                if inst["status"] not in ("planned", "due", "failed", "overdue", "needs_action"):
                    continue
                if inst["deferred_until"]:
                    return {"error": "Этот платёж уже переносили. Следующий перенос — только через куратора "
                                     "(escalate_to_human)"}
                now = self.store.now()
                base = max(parse(inst["due_at"]) or now, now)
                new_date = base + timedelta(days=days)
                status = "planned" if inst["status"] == "planned" else "due"
                self.store.update_installment(inst["id"], deferred_until=new_date, status=status, reminded_at=None)
                self._log(ctx, "deferred", f"Платёж {fmt(inst['amount'])} перенесён до {billing.local(new_date)}: {reason}")
                return {"ok": True, "new_date": billing.local(new_date), "amount": fmt(inst["amount"])}
        return {"error": "Нет платежа, который можно перенести"}

    async def _student_refund_info(self, ctx: Ctx, **_: Any) -> dict[str, Any]:
        assert ctx.student is not None
        options = []
        for e in self.store.enrollments_of_student(ctx.student["id"]):
            if e["status"] in ("draft", "cancelled"):
                continue
            course = ctx.cfg.course(e["course_id"])
            for o in billing.refund_options(self.store, ctx.cfg, e):
                options.append({"курс": course.title if course else e["course_id"], **o})
        self._log(ctx, "refund_info", f"Расчёт возврата: вариантов {len(options)}")
        if not options:
            return {"result": "Оплаченных платежей, по которым возможен возврат, нет"}
        return {"options": options, "how": "Для возврата вызови create_refund с payment_id и суммой ≤ max_refund"}

    async def _student_escalate_to_human(self, ctx: Ctx, summary: str) -> dict[str, Any]:
        assert ctx.student is not None
        name = ctx.student.get("name") or "студент"
        self._log(ctx, "escalated", f"Передано человеку: {summary}")
        if self.desk.notifier:
            await self.desk.notifier.to_owner(
                ctx.school_id, f"🙋 Нужен человек — {name} (Telegram id {ctx.student['tg_id']}).\n{summary}"
            )
        return {"ok": True, "message": f"Передано: {ctx.cfg.curator or 'куратору школы'}"}

    # --- инструменты владельца --------------------------------------------

    async def _owner_school_overview(self, ctx: Ctx, **_: Any) -> dict[str, Any]:
        students = {s["id"]: s for s in self.store.students_of_school(ctx.school_id)}
        rows, paid_total, refunded_total = [], 0, 0
        for e in self.store.enrollments_of_school(ctx.school_id):
            if e["status"] == "cancelled" and not self.store.payments_of_enrollment(e["id"]):
                continue
            course = ctx.cfg.course(e["course_id"])
            pays = self.store.payments_of_enrollment(e["id"])
            paid = sum(p["amount"] for p in pays if p["status"] == "succeeded")
            refunded = sum(p["refunded"] for p in pays)
            paid_total += paid
            refunded_total += refunded
            pending = [i for i in self.store.installments(e["id"]) if i["status"] not in ("paid", "cancelled")]
            nxt = pending[0] if pending else None
            rows.append({
                "студент": (students.get(e["student_id"]) or {}).get("name") or e["student_id"],
                "курс": course.title if course else e["course_id"],
                "план": "целиком" if e["plan"] == "full" else "по модулям",
                "статус": billing.ENROLLMENT_STATUS_RU.get(e["status"], e["status"]),
                "открыто модулей": e["opened_modules"],
                "оплачено": fmt(paid),
                "возвращено": fmt(refunded),
                "ближайший платёж": (
                    f"{fmt(nxt['amount'])}, {billing.local(nxt['deferred_until'] or nxt['due_at'])}, "
                    f"{billing.INSTALLMENT_STATUS_RU.get(nxt['status'], nxt['status'])}" if nxt else "нет"
                ),
                "карта": "сохранена" if e["payment_method_id"] else "нет",
            })
        self._log(ctx, "overview", f"Сводка по школе: записей {len(rows)}")
        return {
            "сегодня": billing.local(self.store.now()),
            "записей": len(rows),
            "получено всего": fmt(paid_total),
            "возвращено всего": fmt(refunded_total),
            "заявок ждут решения": len(self.store.pending_approvals(ctx.school_id)),
            "студенты": rows,
        }

    async def _owner_recent_journal(self, ctx: Ctx, limit: int = 20, **_: Any) -> dict[str, Any]:
        rows = self.store.journal(ctx.school_id, limit=max(1, min(limit, 50)))
        return {"journal": [
            {"время": billing.local(r["ts"]), "кто": r["actor"], "что": r["text"]} for r in reversed(rows)
        ]}


def tool_result_text(result: dict[str, Any], limit: int = 6000) -> str:
    text = json.dumps(result, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…(обрезано)"
