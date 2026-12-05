"""Планировщик: ведёт график платежей без участия человека.

Раз в несколько секунд:
  * проверяет статусы незавершённых платежей и доводит их до конца;
  * напоминает студентам о скором списании;
  * в дату платежа собирает автосписания в одну заявку владельцу, а тем,
    у кого карты нет, агент сам отправляет ссылку;
  * после льготного срока приостанавливает доступ к следующему модулю и
    отправляет куратору сводку, составленную агентом.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from . import billing
from .db import Row, Store, parse
from .desk import PaymentDesk
from .money import fmt

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, store: Store, desk: PaymentDesk, interval: int, summarize) -> None:
        self.store = store
        self.desk = desk
        self.interval = interval
        self.summarize = summarize  # async (school_id, student_id) -> str
        self._lock = asyncio.Lock()

    async def run_forever(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 — планировщик не должен падать
                log.exception("Ошибка тика планировщика")
            await asyncio.sleep(self.interval)

    async def tick(self) -> None:
        async with self._lock:
            await self.desk.sync_open_payments()
            await self.desk.expire_approvals()
            for school in self.store.schools():
                await self._school_tick(school)

    @staticmethod
    def _effective_due(inst: Row):
        return parse(inst["deferred_until"]) or parse(inst["due_at"])

    async def _school_tick(self, school: Row) -> None:
        cfg = self.desk.config(school["id"])
        now = self.store.now()
        notifier = self.desk.notifier
        batch: list[int] = []

        for inst in self.store.installments_by_status(["planned"]):
            if inst["school_id"] != school["id"] or inst["enrollment_status"] != "active":
                continue
            due = self._effective_due(inst)
            if due is None:
                continue
            course = cfg.course(inst["course_id"])
            title = billing.installment_title(course, inst) if course else "курс"
            card = bool(inst["payment_method_id"] and inst["autopay_consent_at"])
            remind_from = due - timedelta(days=cfg.rules.remind_days_before)
            if not inst["reminded_at"] and remind_from <= now < due:
                self.store.update_installment(inst["id"], reminded_at=now)
                how = (
                    "спишем с сохранённой карты. Если нужно перенести или отключить автосписание — просто напишите мне."
                    if card else "пришлю ссылку на оплату."
                )
                self.store.log("system", "reminder", f"Напоминание о платеже {fmt(inst['amount'])}",
                               school["id"], inst["student_id"])
                if notifier:
                    await notifier.to_student(
                        inst["student_id"],
                        f"Напоминаю: {billing.local(due)} — платёж {fmt(inst['amount'])} за {billing.lc(title)}, {how}",
                    )
            if now >= due:
                if card:
                    batch.append(inst["id"])
                elif self.store.transition_installment(inst["id"], ["planned"], "due"):
                    await self.desk._emit(  # noqa: SLF001 — событие для агента студента
                        school["id"], inst["student_id"],
                        f"Наступил срок платежа {fmt(inst['amount'])} за {billing.lc(title)}. Карта для автосписаний не "
                        "сохранена. Отправь студенту ссылку на оплату (create_payment) и коротко напомни, что "
                        "откроет оплата.",
                        None,
                    )

        if batch:
            await self.desk.request_autopay_approval(school["id"], batch)

        await self._nudge_abandoned(school, cfg, now)

        for inst in self.store.installments_by_status(["due", "failed", "needs_action"]):
            if inst["school_id"] != school["id"] or inst["enrollment_status"] not in ("active",):
                continue
            if inst["seq"] == 1:
                continue  # первый платёж ещё не оформленной записи — это незавершённая покупка, не просрочка
            due = parse(inst["due_at"])
            if due is None:
                continue
            deadline = parse(inst["deferred_until"]) or due + timedelta(days=cfg.rules.grace_days)
            if now <= deadline:
                continue
            if not self.store.transition_installment(inst["id"], ["due", "failed", "needs_action"], "overdue"):
                continue
            self.store.update_enrollment(inst["enrollment_id"], status="paused")
            self.store.log("system", "overdue", f"Платёж {fmt(inst['amount'])} просрочен, доступ приостановлен",
                           school["id"], inst["student_id"])
            await self.desk._emit(  # noqa: SLF001
                school["id"], inst["student_id"],
                f"Льготный срок по платежу {fmt(inst['amount'])} истёк, доступ к следующему модулю приостановлен "
                "до оплаты. Сообщи студенту спокойно и без давления, предложи оплатить по ссылке (create_payment); "
                "куратор уже в курсе.",
                None,
            )
            summary = await self.summarize(school["id"], inst["student_id"])
            student = self.store.student(inst["student_id"]) or {}
            if notifier:
                await notifier.to_owner(
                    school["id"],
                    f"⚠️ Просрочка: {student.get('name') or 'студент'}, {fmt(inst['amount'])}. "
                    f"Доступ к следующему модулю приостановлен.\n\nСводка для куратора:\n{summary}",
                )

    async def _nudge_abandoned(self, school: Row, cfg, now) -> None:
        """Студент оформил запись, получил ссылку, но не оплатил — агент один раз мягко напоминает."""
        for inst in self.store.installments_by_status(["due"]):
            if inst["school_id"] != school["id"] or inst["enrollment_status"] != "draft" or inst["seq"] != 1:
                continue
            if inst["reminded_at"]:
                continue
            created = parse(inst["due_at"])
            if created is None or now - created < timedelta(hours=cfg.rules.abandoned_after_hours):
                continue
            self.store.update_installment(inst["id"], reminded_at=now)
            course = cfg.course(inst["course_id"])
            await self.desk._emit(  # noqa: SLF001
                school["id"], inst["student_id"],
                f"Студент оформил запись на «{course.title if course else inst['course_id']}», но так и не оплатил "
                f"первый платёж {fmt(inst['amount'])}. Один раз мягко напомни, спроси, не возникло ли сложностей "
                "с оплатой или вопросов по курсу. Если студент готов — создай ссылку (create_payment). Не дави.",
                None,
            )
