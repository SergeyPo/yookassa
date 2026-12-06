"""Касса: исполнение платёжных операций через MCP ЮKassa.

Сюда приходят вызовы инструментов от агента (через слой правил),
подтверждённые владельцем списания и возвраты, а также проверка статусов
платежей. Каждое действие пишется в журнал решений.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, Protocol

from . import billing
from .config import TokenBox
from .db import Row, Store
from .guard import Ctx, Guard, Verdict
from .mcp_gateway import McpError, McpGateway
from .models import SchoolConfig
from .money import amount, fmt, from_amount
from .sandbox import SandboxGateway, is_sandbox_id

log = logging.getLogger(__name__)


class Notifier(Protocol):
    async def to_owner(self, school_id: int, text: str, approval_id: int | None = None) -> None: ...

    async def to_student(
        self, student_id: int, text: str, url: str | None = None, url_label: str = "Оплатить"
    ) -> None: ...


# Событие для агента студента: (школа, студент, описание события, ссылка для кнопки)
EventHook = Callable[[int, int, str, str | None], Awaitable[None]]


def short(value: str | None, n: int = 8) -> str:
    return (value or "")[:n]


class PaymentDesk:
    def __init__(self, store: Store, mcp_url: str, tokens: TokenBox) -> None:
        self.store = store
        self.guard = Guard(store)
        self.mcp_url = mcp_url
        self.tokens = tokens
        self.notifier: Notifier | None = None
        self.on_student_event: EventHook | None = None
        self._gateways: dict[int, Any] = {}
        self.bot_username = ""  # для ссылок «оплаты» в тестовом режиме
        self._configs: dict[int, tuple[str, SchoolConfig]] = {}

    # --- школа ------------------------------------------------------------

    def config(self, school_id: int) -> SchoolConfig:
        school = self.store.school(school_id)
        if school is None:
            raise KeyError(f"Школа {school_id} не найдена")
        cached = self._configs.get(school_id)
        if cached and cached[0] == school["config_json"]:
            return cached[1]
        cfg = SchoolConfig.model_validate_json(school["config_json"])
        self._configs[school_id] = (school["config_json"], cfg)
        return cfg

    def is_sandbox(self, school_id: int) -> bool:
        school = self.store.school(school_id)
        return bool(school) and not school["mcp_token_enc"]

    def gateway(self, school_id: int):
        """MCP ЮKassa школы, а если токена ещё нет — тестовый режим без денег."""
        if school_id not in self._gateways:
            school = self.store.school(school_id)
            if school is None:
                raise KeyError(f"Школа {school_id} не найдена")
            if school["mcp_token_enc"]:
                self._gateways[school_id] = McpGateway(self.mcp_url, self.tokens.open(school["mcp_token_enc"]))
            else:
                # тестовая «оплата» открывается в том боте, где студент: своём боте школы или общем
                username = school.get("bot_username") or self.bot_username
                self._gateways[school_id] = SandboxGateway(self.store, school_id, username)
        return self._gateways[school_id]

    def attach_token(self, school_id: int, token: str) -> None:
        """Перевод школы из тестового режима в рабочий: старые тестовые платежи больше не опрашиваем."""
        self.store.set_school_token(school_id, self.tokens.seal(token))
        self._gateways.pop(school_id, None)
        for pay in self.store.unprocessed_payments():
            if pay["school_id"] == school_id and is_sandbox_id(pay["id"]):
                self.store.mark_payment_processed(pay["id"])

    def forget_gateway(self, school_id: int) -> None:
        self._gateways.pop(school_id, None)

    def gateway_for_token(self, token: str) -> McpGateway:
        return McpGateway(self.mcp_url, token)

    # --- вызов от агента --------------------------------------------------

    async def execute(self, ctx: Ctx, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """Вызов инструмента MCP от имени агента: правила → MCP → учёт → журнал."""
        student_id = ctx.student["id"] if ctx.student else None
        verdict = self.guard.check(ctx, tool, args)
        self.store.log(
            "guard", f"guard_{verdict.action}",
            f"{tool}: {verdict.reason or 'разрешено'}",
            ctx.school_id, student_id, {"asked": args, "sent": verdict.args},
        )
        if verdict.action == "block":
            return {"error": verdict.reason}
        if verdict.action == "reuse":
            return verdict.meta["result"]
        if verdict.action == "approve":
            return await self._request_refund_approval(ctx, verdict)
        try:
            result = await self.gateway(ctx.school_id).call(tool, verdict.args)
        except McpError as exc:
            self.store.log("mcp", "mcp_error", f"{tool}: {exc}", ctx.school_id, student_id)
            return {"error": f"ЮKassa вернула ошибку: {exc}"}
        self._record(ctx.school_id, tool, verdict, result)
        self.store.log("mcp", "mcp_result", self._brief(tool, result), ctx.school_id, student_id, result)
        return result

    def _record(self, school_id: int, tool: str, verdict: Verdict, result: dict[str, Any]) -> None:
        meta = verdict.meta
        if tool == "create_payment" and result.get("id"):
            self.store.save_payment(
                result["id"], school_id, meta.get("kind", "link"), meta.get("amount", 0),
                result.get("status", "pending"), meta.get("enrollment_id"), meta.get("installment_id"),
                result.get("confirmation_url"), result.get("payment_method_id"),
            )
        elif tool == "create_invoice" and result.get("id"):
            self.store.save_payment(
                result["id"], school_id, "invoice", meta.get("amount", 0), result.get("status", "pending"),
                meta.get("enrollment_id"), meta.get("installment_id"), result.get("url"),
            )
        elif tool == "get_payment" and result.get("id") and self.store.payment(result["id"]):
            self.store.update_payment_status(result["id"], result.get("status", ""), result.get("payment_method_id"))

    @staticmethod
    def _brief(tool: str, result: dict[str, Any]) -> str:
        if "items" in result:
            return f"{tool}: получено записей — {len(result['items'])}"
        parts = [tool]
        if result.get("id"):
            parts.append(f"id {short(result['id'])}…")
        if result.get("amount"):
            try:
                parts.append(fmt(from_amount(result["amount"])))
            except ValueError:
                pass
        if result.get("status"):
            parts.append(f"статус {result['status']}")
        return ", ".join(parts)

    # --- проверка статусов (вызывает планировщик) -------------------------

    async def sync_open_payments(self) -> None:
        """Опрашивает незавершённые платежи и доводит бизнес-логику до конца."""
        for pay in self.store.unprocessed_payments():
            try:
                await self._sync_payment(pay)
            except McpError as exc:
                log.warning("Не удалось проверить платёж %s: %s", pay["id"], exc)

    async def _sync_payment(self, pay: Row) -> None:
        gateway = self.gateway(pay["school_id"])
        if pay["kind"] == "invoice":
            data = await gateway.call("get_invoice", {"id": pay["id"]})
            status = data.get("status", pay["status"])
            details = data.get("payment_details") or {}
            if status != pay["status"]:
                self.store.update_payment_status(pay["id"], status, None)
            if details.get("status") == "succeeded" or status == "succeeded":
                await self.on_payment_succeeded(pay, None, paid_via=details.get("id"))
            elif status in ("canceled", "expired"):
                self.store.mark_payment_processed(pay["id"])
                self.store.log("system", "invoice_closed", f"Счёт {short(pay['id'])}… не оплачен: {status}",
                               pay["school_id"])
            return
        data = await gateway.call("get_payment", {"id": pay["id"]})
        status = data.get("status", pay["status"])
        if status != pay["status"]:
            self.store.update_payment_status(pay["id"], status, data.get("payment_method_id"))
        if status == "succeeded":
            await self.on_payment_succeeded(pay, data.get("payment_method_id"))
        elif status == "canceled":
            self.store.mark_payment_processed(pay["id"])
            if pay["kind"] == "autopay":
                await self._autopay_failed(pay)
            else:
                self.store.log("system", "link_canceled",
                               f"Платёж по ссылке {short(pay['id'])}… не завершён (canceled)", pay["school_id"])

    async def on_payment_succeeded(self, pay: Row, payment_method_id: str | None, paid_via: str | None = None) -> None:
        """Оплата прошла: закрыть взнос, открыть модули, сохранить карту, сообщить студенту."""
        if not self.store.mark_payment_processed(pay["id"]):
            return  # уже обработан — повторный вызов ничего не делает
        inst = self.store.installment(pay["installment_id"])
        if inst is None:
            return
        enrollment = self.store.enrollment(inst["enrollment_id"])
        assert enrollment is not None
        cfg = self.config(pay["school_id"])
        course = cfg.course(enrollment["course_id"])
        assert course is not None
        now = self.store.now()
        self.store.update_installment(inst["id"], status="paid", paid_at=now, action_url=None)
        fields: dict[str, Any] = {}
        installments = self.store.installments(enrollment["id"])
        if enrollment["started_at"] is None:
            fields["started_at"] = now
            for other in installments:
                if other["seq"] > inst["seq"] and other["status"] == "planned":
                    due = now + timedelta(days=course.interval_days * (other["module_from"] - 1))
                    self.store.update_installment(other["id"], due_at=due)
        if payment_method_id and enrollment["autopay_consent_at"] and not enrollment["payment_method_id"]:
            fields["payment_method_id"] = payment_method_id
        fields["opened_modules"] = max(enrollment["opened_modules"], inst["module_to"])
        installments = self.store.installments(enrollment["id"])
        left = [i for i in installments if i["status"] not in ("paid", "cancelled", "refunded")]
        fields["status"] = "active" if left else "completed"
        self.store.update_enrollment(enrollment["id"], **fields)
        self.store.log(
            "system", "paid",
            f"Оплата {fmt(pay['amount'])} получена ({pay['kind']}), открыты модули до {fields['opened_modules']}",
            pay["school_id"], enrollment["student_id"], {"payment_id": pay["id"], "paid_via": paid_via},
        )
        lines = [f"Оплата {fmt(pay['amount'])} получена ✅"]
        for k in range(inst["module_from"], inst["module_to"] + 1):
            module = course.modules[k - 1]
            link = f": {module.access_url}" if module.access_url else ""
            lines.append(f"Открыт модуль {k} «{module.title}»{link}")
        if left:
            nxt = left[0]
            card = (fields.get("payment_method_id") or enrollment["payment_method_id"])
            how = "спишем с сохранённой карты, предупредим за день" if card else "пришлю ссылку на оплату"
            lines.append(f"Следующий платёж — {fmt(nxt['amount'])} {billing.local(nxt['due_at'])}, {how}.")
        else:
            lines.append("Курс оплачен полностью. Хорошей учёбы!")
        if self.notifier:
            await self.notifier.to_student(enrollment["student_id"], "\n".join(lines))

    # --- автосписания по подтверждению владельца -------------------------

    async def run_autopay(self, school_id: int, installment_id: int) -> dict[str, Any]:
        """Одно подтверждённое автосписание. Повторный вызов не спишет второй раз."""
        if not self.store.transition_installment(installment_id, ["awaiting_approval"], "charging"):
            return {"installment_id": installment_id, "skipped": "статус уже изменился"}
        inst = self.store.installment(installment_id)
        assert inst is not None
        enrollment = self.store.enrollment(inst["enrollment_id"])
        assert enrollment is not None
        student = self.store.student(enrollment["student_id"])
        cfg = self.config(school_id)
        course = cfg.course(enrollment["course_id"])
        if not (enrollment["payment_method_id"] and enrollment["autopay_consent_at"] and course and student):
            self.store.update_installment(installment_id, status="due")
            return {"installment_id": installment_id, "skipped": "нет сохранённой карты или согласия"}
        title = billing.installment_title(course, inst)
        args = {
            "amount": amount(inst["amount"]),
            "description": billing.payment_description(course, inst),
            "payment_method_id": enrollment["payment_method_id"],
            "receipt": billing.receipt(cfg, student, [(title, inst["amount"])]),
        }
        self.store.log("system", "autopay_call", f"Автосписание {fmt(inst['amount'])}: {title}",
                       school_id, student["id"])
        try:
            result = await self.gateway(school_id).call("create_payment", args)
        except McpError as exc:
            self.store.update_installment(installment_id, status="failed")
            self.store.log("mcp", "mcp_error", f"Автосписание не создано: {exc}", school_id, student["id"])
            await self._emit(school_id, student["id"],
                             f"Автосписание {fmt(inst['amount'])} за {billing.lc(title)} не удалось провести из-за сбоя "
                             "связи с ЮKassa. Предложи студенту оплатить по ссылке.", None)
            return {"installment_id": installment_id, "error": str(exc)}
        status = result.get("status", "")
        self.store.log("mcp", "mcp_result", self._brief("create_payment", result), school_id, student["id"], result)
        self.store.save_payment(
            result["id"], school_id, "autopay", inst["amount"], status, enrollment["id"], installment_id,
            result.get("confirmation_url"), result.get("payment_method_id"),
        )
        pay = self.store.payment(result["id"])
        assert pay is not None
        if status == "succeeded":
            await self.on_payment_succeeded(pay, None)
        elif status == "canceled":
            self.store.mark_payment_processed(pay["id"])
            await self._autopay_failed(pay)
        elif result.get("confirmation_url"):
            self.store.update_installment(installment_id, status="needs_action", action_url=result["confirmation_url"])
            await self._emit(
                school_id, student["id"],
                f"Автосписание {fmt(inst['amount'])} за {billing.lc(title)} создано, но банк студента просит подтвердить "
                "операцию (3-D Secure). Объясни это студенту коротко и попроси подтвердить по кнопке. "
                "Новый платёж создавать не нужно.",
                result["confirmation_url"],
            )
        return {"installment_id": installment_id, "payment_id": result.get("id"), "status": status}

    async def _autopay_failed(self, pay: Row) -> None:
        inst = self.store.installment(pay["installment_id"])
        if inst is None:
            return
        self.store.transition_installment(inst["id"], ["charging", "needs_action", "awaiting_approval"], "failed")
        enrollment = self.store.enrollment(inst["enrollment_id"])
        assert enrollment is not None
        cfg = self.config(pay["school_id"])
        course = cfg.course(enrollment["course_id"])
        title = billing.installment_title(course, inst) if course else "курс"
        self.store.log("system", "autopay_failed", f"Автосписание {fmt(pay['amount'])} отклонено банком",
                       pay["school_id"], enrollment["student_id"], {"payment_id": pay["id"]})
        grace_until = billing.local(
            (billing.parse(inst["deferred_until"]) or billing.parse(inst["due_at"]) or self.store.now())
            + timedelta(days=cfg.rules.grace_days)
        )
        await self._emit(
            pay["school_id"], enrollment["student_id"],
            f"Автосписание {fmt(pay['amount'])} за {billing.lc(title)} не прошло: банк отклонил операцию, причину "
            f"ЮKassa не сообщает. Льготный срок — до {grace_until}, потом доступ к следующему модулю "
            "приостанавливается. Реши, как помочь студенту: сообщи о неудаче без обвинений и предложи "
            "оплатить по ссылке (create_payment) или, если ему нужно время, перенести платёж (defer_payment).",
            None,
        )

    async def _emit(self, school_id: int, student_id: int, event: str, url: str | None) -> None:
        self.store.log("system", "event", event, school_id, student_id)
        if self.on_student_event:
            await self.on_student_event(school_id, student_id, event, url)

    # --- подтверждения владельца -----------------------------------------

    async def request_autopay_approval(self, school_id: int, installment_ids: list[int]) -> int | None:
        """Собирает плановые списания дня в одну заявку владельцу."""
        cfg = self.config(school_id)
        lines, total, ids = [], 0, []
        for inst_id in installment_ids:
            if not self.store.transition_installment(inst_id, ["planned", "due"], "awaiting_approval"):
                continue
            inst = self.store.installment(inst_id)
            enrollment = self.store.enrollment(inst["enrollment_id"]) if inst else None
            student = self.store.student(enrollment["student_id"]) if enrollment else None
            course = cfg.course(enrollment["course_id"]) if enrollment else None
            if not (inst and enrollment and student and course):
                continue
            ids.append(inst_id)
            total += inst["amount"]
            lines.append(
                f"• {student.get('name') or 'студент'} — {billing.installment_title(course, inst)} — "
                f"{fmt(inst['amount'])}"
            )
        if not ids:
            return None
        summary = (
            f"Плановые автосписания по графику: {len(ids)} на {fmt(total)}\n" + "\n".join(lines) +
            "\n\nУ всех студентов есть согласие на автосписание и сохранённая карта, "
            "о списании они предупреждены заранее."
        )
        approval_id = self.store.create_approval(
            school_id, "autopay_batch", {"installments": ids}, summary,
            timedelta(hours=cfg.rules.approval_ttl_hours),
        )
        self.store.log("agent", "approval_requested", f"Заявка №{approval_id}: автосписаний {len(ids)} на {fmt(total)}",
                       school_id)
        if self.notifier:
            await self.notifier.to_owner(school_id, summary, approval_id)
        return approval_id

    async def _request_refund_approval(self, ctx: Ctx, verdict: Verdict) -> dict[str, Any]:
        meta = verdict.meta
        summary = (
            f"Возврат {fmt(meta['amount'])} — {meta['student_name'] or 'студент'}\n"
            f"Платёж {short(meta['payment_id'])}…\n"
            f"Правило: {meta['rule']}\n"
            f"Основание: {meta['description']}"
            + ("\nПосле возврата будущие платежи по курсу отменяются." if meta["cancel_rest"] else "")
        )
        approval_id = self.store.create_approval(
            ctx.school_id, "refund", meta, summary, timedelta(hours=ctx.cfg.rules.approval_ttl_hours)
        )
        self.store.log("agent", "approval_requested", f"Заявка №{approval_id}: возврат {fmt(meta['amount'])}",
                       ctx.school_id, meta["student_id"])
        if self.notifier:
            await self.notifier.to_owner(ctx.school_id, summary, approval_id)
        return {
            "status": "sent_for_approval",
            "approval_id": approval_id,
            "amount": amount(meta["amount"]),
            "message": "Заявка на возврат передана владельцу школы. Деньги вернутся после его подтверждения.",
        }

    async def decide(self, approval_id: int, approve: bool, by_tg_id: int) -> str:
        approval = self.store.approval(approval_id)
        if approval is None:
            return "Заявка не найдена"
        school = self.store.school(approval["school_id"])
        if school is None or school["owner_tg_id"] != by_tg_id:
            return "Подтверждать может только владелец школы"
        if not self.store.decide_approval(approval_id, "approved" if approve else "rejected"):
            return f"Заявка №{approval_id} уже обработана"
        self.store.log("owner", "approval_" + ("approved" if approve else "rejected"),
                       f"Владелец {'подтвердил' if approve else 'отклонил'} заявку №{approval_id}",
                       approval["school_id"], approval["payload"].get("student_id"))
        payload = approval["payload"]
        if approval["kind"] == "autopay_batch":
            if not approve:
                for inst_id in payload["installments"]:
                    self.store.transition_installment(inst_id, ["awaiting_approval"], "due")
                self.store.finish_approval(approval_id, "rejected", {})
                return "Списания отменены. Студенты остаются в графике, ссылку на оплату можно отправить вручную."
            results = [await self.run_autopay(approval["school_id"], i) for i in payload["installments"]]
            self.store.finish_approval(approval_id, "executed", {"results": results})
            ok = sum(1 for r in results if r.get("status") == "succeeded")
            return f"Готово: списано {ok} из {len(results)}. Остальные агент ведёт сам — подробности в журнале."
        if approval["kind"] == "refund":
            if not approve:
                self.store.finish_approval(approval_id, "rejected", {})
                await self._emit(approval["school_id"], payload["student_id"],
                                 "Владелец школы отклонил заявку на возврат. Сообщи студенту вежливо и предложи "
                                 "связаться с куратором.", None)
                return "Возврат отклонён, студенту сообщим."
            result = await self.run_refund(approval["school_id"], payload)
            self.store.finish_approval(approval_id, "executed" if "error" not in result else "failed", result)
            if "error" in result:
                return f"Возврат не выполнен: {result['error']}"
            return f"Возврат {fmt(payload['amount'])} выполнен, статус {result.get('status')}."
        return "Неизвестный тип заявки"

    async def run_refund(self, school_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        enrollment = self.store.enrollment(payload["enrollment_id"])
        student = self.store.student(payload["student_id"])
        cfg = self.config(school_id)
        course = cfg.course(enrollment["course_id"]) if enrollment else None
        if not (enrollment and student and course):
            return {"error": "запись на курс не найдена"}
        option = next(
            (o for o in billing.refund_options(self.store, cfg, enrollment) if o["payment_id"] == payload["payment_id"]),
            None,
        )
        if option is None or from_amount(option["max_refund"]) < payload["amount"]:
            return {"error": "сумма больше доступной к возврату (возможно, возврат уже был)"}
        args = {
            "payment_id": payload["payment_id"],
            "amount": amount(payload["amount"]),
            "description": payload["description"],
            "receipt": billing.receipt(cfg, student, [(f"Возврат: курс «{course.title}»", payload["amount"])]),
        }
        try:
            result = await self.gateway(school_id).call("create_refund", args)
        except McpError as exc:
            self.store.log("mcp", "mcp_error", f"Возврат не создан: {exc}", school_id, student["id"])
            return {"error": str(exc)}
        self.store.log("mcp", "mcp_result", self._brief("create_refund", result), school_id, student["id"], result)
        if result.get("id"):
            self.store.add_refund(result["id"], payload["payment_id"], payload["amount"], result.get("status", ""))
        if payload.get("cancel_rest"):
            for inst in self.store.installments(enrollment["id"]):
                if inst["status"] in ("planned", "due", "awaiting_approval", "failed", "overdue", "needs_action"):
                    self.store.update_installment(inst["id"], status="cancelled")
            self.store.update_enrollment(enrollment["id"], status="cancelled")
        if self.notifier:
            await self.notifier.to_student(
                student["id"],
                f"Возврат {fmt(payload['amount'])} оформлен ✅ Деньги вернутся на карту, с которой была оплата; "
                "обычно это занимает до нескольких рабочих дней. Чек возврата придёт на почту.",
            )
        return {"refund_id": result.get("id"), "status": result.get("status")}

    async def expire_approvals(self) -> None:
        now = self.store.now()
        for approval in self.store.pending_approvals():
            expires = billing.parse(approval["expires_at"])
            if expires and expires < now and self.store.decide_approval(approval["id"], "expired"):
                payload = json.loads(approval["payload_json"])
                for inst_id in payload.get("installments", []):
                    self.store.transition_installment(inst_id, ["awaiting_approval"], "due")
                self.store.log("system", "approval_expired", f"Заявка №{approval['id']} истекла без решения",
                               approval["school_id"])
