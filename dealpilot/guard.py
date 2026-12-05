"""Слой правил между моделью и MCP ЮKassa.

Модель вызывает инструменты MCP сама, но каждый вызов сначала проходит
здесь. Слой правил:
  * пропускает только инструменты, разрешённые роли;
  * сверяет сумму с графиком платежей и подставляет чек 54-ФЗ из настроек школы;
  * не даёт студенту увидеть чужие платежи;
  * не создаёт второй платёж, если по этому же взносу уже есть живая ссылка;
  * превращает операции, которые двигают деньги без участия плательщика
    (возврат), в заявку на подтверждение владельцу.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal

from . import billing
from .db import Row, Store, parse
from .models import SchoolConfig
from .money import amount, fmt, from_amount

Role = Literal["student", "owner"]

ROLE_TOOLS: dict[str, set[str]] = {
    "student": {"create_payment", "get_payment", "create_invoice", "get_invoice", "create_refund"},
    "owner": {
        "get_payment", "get_payments", "get_refund", "get_refunds", "get_receipts", "get_invoice",
        "create_refund",
    },
}

# По этим взносам студент может заплатить по ссылке или по счёту.
PAYABLE = ("due", "failed", "needs_action", "overdue")
LINK_REUSE_WINDOW = timedelta(minutes=50)
MAX_INVOICE_DAYS = 30


@dataclass
class Ctx:
    role: Role
    school_id: int
    cfg: SchoolConfig
    tg_id: int
    student: Row | None = None


@dataclass
class Verdict:
    action: Literal["allow", "block", "approve", "reuse"]
    args: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


def block(reason: str) -> Verdict:
    return Verdict("block", reason=reason)


class Guard:
    def __init__(self, store: Store) -> None:
        self.store = store

    def check(self, ctx: Ctx, tool: str, args: dict[str, Any]) -> Verdict:
        if tool not in ROLE_TOOLS.get(ctx.role, set()):
            return block(f"Инструмент {tool} недоступен для роли {ctx.role}")
        handler = getattr(self, f"_check_{tool}", None)
        if handler is None:
            return Verdict("allow", args=dict(args))
        return handler(ctx, dict(args))

    # --- поиск взноса, за который платит студент -------------------------

    def _target_installment(self, ctx: Ctx) -> tuple[Row, Row] | None:
        assert ctx.student is not None
        for enrollment in self.store.enrollments_of_student(ctx.student["id"]):
            if enrollment["status"] == "cancelled":
                continue
            for inst in self.store.installments(enrollment["id"]):
                if inst["status"] in PAYABLE:
                    return enrollment, inst
        return None

    def _reuse_link(self, inst: Row) -> Verdict | None:
        if inst["status"] == "needs_action" and inst.get("action_url"):
            return Verdict(
                "reuse",
                reason="Банк ждёт подтверждения уже созданного списания — отправляем ту же ссылку",
                meta={"result": {"status": "pending", "confirmation_url": inst["action_url"],
                                 "note": "ссылка на подтверждение уже созданного платежа"}},
            )
        existing = self.store.open_payment_for_installment(inst["id"])
        if existing and existing.get("confirmation_url"):
            created = parse(existing["created_at"])
            if created and self.store.now() - created < LINK_REUSE_WINDOW:
                return Verdict(
                    "reuse",
                    reason="По этому взносу уже есть действующая ссылка — новый платёж не создаём",
                    meta={"result": {"id": existing["id"], "status": existing["status"],
                                     "amount": amount(existing["amount"]),
                                     "confirmation_url": existing["confirmation_url"],
                                     "note": "это ранее созданная ссылка, она ещё действует"}},
                )
        return None

    # --- платёж по ссылке -------------------------------------------------

    def _check_create_payment(self, ctx: Ctx, args: dict[str, Any]) -> Verdict:
        if args.get("payment_method_id"):
            return block("Автосписание с сохранённой карты агент не проводит — только по подтверждению владельца")
        target = self._target_installment(ctx)
        if target is None:
            return block("У студента нет взноса к оплате. Сначала оформи запись: start_enrollment")
        enrollment, inst = target
        course = ctx.cfg.course(enrollment["course_id"])
        if course is None:
            return block("Курс не найден в каталоге школы")
        try:
            asked = from_amount(args.get("amount"))
        except ValueError as exc:
            return block(f"Некорректная сумма: {exc}")
        if asked != inst["amount"]:
            return block(
                f"Сумма {fmt(asked)} не совпадает с графиком: к оплате {fmt(inst['amount'])} "
                f"({billing.installment_title(course, inst)})"
            )
        reuse = self._reuse_link(inst)
        if reuse:
            return reuse
        try:
            receipt = billing.receipt(ctx.cfg, ctx.student or {}, [(billing.installment_title(course, inst), inst["amount"])])
        except ValueError as exc:
            return block(f"{exc}. Спроси у студента и вызови save_contact")
        has_future = any(
            i["seq"] > inst["seq"] and i["status"] in ("planned", "due")
            for i in self.store.installments(enrollment["id"])
        )
        save = (
            "required"
            if enrollment["autopay_consent_at"] and not enrollment["payment_method_id"] and has_future
            else "none"
        )
        final = {
            "amount": amount(inst["amount"]),
            "description": billing.payment_description(course, inst),
            "receipt": receipt,
        }
        if save != "none":
            final["save_payment_method"] = save
        return Verdict(
            "allow",
            args=final,
            reason=f"Сумма сверена с графиком, чек сформирован, сохранение карты: {save}",
            meta={"kind": "link", "installment_id": inst["id"], "enrollment_id": enrollment["id"],
                  "amount": inst["amount"]},
        )

    # --- счёт со сроком оплаты -------------------------------------------

    def _check_create_invoice(self, ctx: Ctx, args: dict[str, Any]) -> Verdict:
        target = self._target_installment(ctx)
        if target is None:
            return block("У студента нет взноса к оплате")
        enrollment, inst = target
        course = ctx.cfg.course(enrollment["course_id"])
        if course is None:
            return block("Курс не найден в каталоге школы")
        try:
            asked = from_amount(args.get("amount"))
        except ValueError as exc:
            return block(f"Некорректная сумма: {exc}")
        if asked != inst["amount"]:
            return block(f"Сумма {fmt(asked)} не совпадает с графиком: к оплате {fmt(inst['amount'])}")
        now = self.store.now()
        base = parse(inst["deferred_until"]) or parse(inst["due_at"]) or now
        latest = min(max(base, now) + timedelta(days=ctx.cfg.rules.grace_days), now + timedelta(days=MAX_INVOICE_DAYS))
        expires = parse(str(args.get("expires_at") or "")) if args.get("expires_at") else latest
        if expires is None or expires <= now:
            return block("Срок оплаты счёта должен быть в будущем")
        if expires > latest:
            return block(f"Срок счёта не может быть позже {billing.local(latest)} (правила школы)")
        title = billing.installment_title(course, inst)
        try:
            receipt = billing.receipt(ctx.cfg, ctx.student or {}, [(title, inst["amount"])])
        except ValueError as exc:
            return block(f"{exc}. Спроси у студента и вызови save_contact")
        final = {
            "amount": amount(inst["amount"]),
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "description": billing.payment_description(course, inst),
            "cart": [{"description": title[:128], "price": amount(inst["amount"]), "quantity": 1}],
            "receipt": receipt,
        }
        return Verdict(
            "allow", args=final, reason="Счёт сверен с графиком и правилами срока",
            meta={"kind": "invoice", "installment_id": inst["id"], "enrollment_id": enrollment["id"],
                  "amount": inst["amount"]},
        )

    # --- чтение -----------------------------------------------------------

    def _own_payment(self, ctx: Ctx, payment_id: str) -> Row | None:
        pay = self.store.payment(payment_id)
        if pay is None or pay["school_id"] != ctx.school_id:
            return None
        if ctx.role == "owner":
            return pay
        enrollment = self.store.enrollment(pay["enrollment_id"]) if pay["enrollment_id"] else None
        if enrollment and ctx.student and enrollment["student_id"] == ctx.student["id"]:
            return pay
        return None

    def _check_get_payment(self, ctx: Ctx, args: dict[str, Any]) -> Verdict:
        if ctx.role == "student" and self._own_payment(ctx, str(args.get("id", ""))) is None:
            return block("Можно смотреть только свои платежи")
        return Verdict("allow", args={"id": args.get("id")})

    def _check_get_invoice(self, ctx: Ctx, args: dict[str, Any]) -> Verdict:
        if ctx.role == "student" and self._own_payment(ctx, str(args.get("id", ""))) is None:
            return block("Можно смотреть только свои счета")
        return Verdict("allow", args={"id": args.get("id")})

    # --- возврат: только через подтверждение владельца -------------------

    def _check_create_refund(self, ctx: Ctx, args: dict[str, Any]) -> Verdict:
        payment_id = str(args.get("payment_id", ""))
        pay = self._own_payment(ctx, payment_id)
        if pay is None:
            return block("Платёж не найден среди платежей этого студента/школы")
        enrollment = self.store.enrollment(pay["enrollment_id"]) if pay["enrollment_id"] else None
        if enrollment is None:
            return block("Платёж не привязан к записи на курс")
        try:
            asked = from_amount(args.get("amount"))
        except ValueError as exc:
            return block(f"Некорректная сумма: {exc}")
        if asked <= 0:
            return block("Сумма возврата должна быть больше нуля")
        option = next(
            (o for o in billing.refund_options(self.store, ctx.cfg, enrollment) if o["payment_id"] == payment_id),
            None,
        )
        if option is None:
            return block("По этому платежу возврат по правилам школы невозможен")
        limit = from_amount(option["max_refund"])
        if asked > limit:
            return block(f"По правилам школы можно вернуть не больше {option['max_refund_text']}: {option['rule']}")
        description = str(args.get("description") or "Возврат за обучение")[:250]
        student = self.store.student(enrollment["student_id"])
        return Verdict(
            "approve",
            args={"payment_id": payment_id, "amount": amount(asked), "description": description},
            reason=f"Возврат {fmt(asked)} в пределах правил ({option['rule']}) — нужно подтверждение владельца",
            meta={
                "kind": "refund",
                "payment_id": payment_id,
                "amount": asked,
                "description": description,
                "enrollment_id": enrollment["id"],
                "student_id": enrollment["student_id"],
                "student_name": (student or {}).get("name") or "",
                "cancel_rest": ctx.role == "student",
                "rule": option["rule"],
            },
        )
