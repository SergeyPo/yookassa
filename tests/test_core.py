from __future__ import annotations

from datetime import timedelta

import pytest

from dealpilot.money import amount, fmt, from_amount, to_kopecks, to_value
from dealpilot.scheduler import Scheduler
from dealpilot.tools import ToolBox


def receipt_total(receipt: dict) -> int:
    return sum(from_amount(i["amount"]) * i["quantity"] for i in receipt["items"])


async def summarize(school_id: int, student_id: int) -> str:
    return "сводка"


async def enroll(env, plan: str = "modules", consent: bool = True) -> dict:
    box = ToolBox(env.store, env.desk)
    return await box.call(env.ctx(), "start_enrollment",
                          {"course_id": "python-basic", "plan": plan, "autopay_consent": consent})


async def pay_first(env) -> str:
    """Оформить запись, создать ссылку и «оплатить» её в фейковой ЮKassa."""
    started = await enroll(env)
    result = await env.desk.execute(env.ctx(), "create_payment", {"amount": started["to_pay_now"]})
    env.gateway.payment_status[result["id"]] = "succeeded"
    await env.desk.sync_open_payments()
    return result["id"]


def test_money_roundtrip():
    assert to_kopecks("4900") == 490000
    assert to_kopecks("49,9") == 4990
    assert to_value(490000) == "4900.00"
    assert amount(4990) == {"value": "49.90", "currency": "RUB"}
    assert fmt(490000) == "4 900 ₽"
    with pytest.raises(ValueError):
        from_amount({"value": "10.00", "currency": "USD"})


async def test_payment_amount_must_match_schedule(env):
    started = await enroll(env)
    assert started["to_pay_now"] == {"value": "4900.00", "currency": "RUB"}
    wrong = await env.desk.execute(env.ctx(), "create_payment", {"amount": {"value": "1.00", "currency": "RUB"}})
    assert "error" in wrong and not env.gateway.calls


async def test_receipt_and_card_saving_are_added_by_code(env):
    started = await enroll(env, consent=True)
    result = await env.desk.execute(env.ctx(), "create_payment", {"amount": started["to_pay_now"]})
    assert result["confirmation_url"]
    name, args = env.gateway.calls[-1]
    assert name == "create_payment"
    assert args["save_payment_method"] == "required"
    assert receipt_total(args["receipt"]) == from_amount(args["amount"])
    assert args["receipt"]["customer"] == {"email": "ivan@example.com"}


async def test_no_card_saving_without_consent(env):
    started = await enroll(env, consent=False)
    await env.desk.execute(env.ctx(), "create_payment", {"amount": started["to_pay_now"]})
    assert "save_payment_method" not in env.gateway.calls[-1][1]


async def test_model_cannot_charge_saved_card(env):
    await pay_first(env)
    result = await env.desk.execute(env.ctx(), "create_payment",
                                    {"amount": {"value": "4900.00", "currency": "RUB"}, "payment_method_id": "x"})
    assert "error" in result


async def test_existing_link_is_reused(env):
    started = await enroll(env)
    first = await env.desk.execute(env.ctx(), "create_payment", {"amount": started["to_pay_now"]})
    second = await env.desk.execute(env.ctx(), "create_payment", {"amount": started["to_pay_now"]})
    assert second["confirmation_url"] == first["confirmation_url"]
    assert len([c for c in env.gateway.calls if c[0] == "create_payment"]) == 1


async def test_success_opens_module_and_saves_card(env):
    payment_id = await pay_first(env)
    enrollment = env.store.enrollments_of_student(env.student["id"])[0]
    assert enrollment["status"] == "active"
    assert enrollment["opened_modules"] == 1
    assert enrollment["payment_method_id"] == payment_id
    notices = len(env.desk.notifier.student)
    await env.desk.sync_open_payments()  # повторная проверка ничего не дублирует
    assert len(env.desk.notifier.student) == notices


async def test_autopay_needs_owner_and_runs_once(env):
    await pay_first(env)
    scheduler = Scheduler(env.store, env.desk, 1, summarize)
    env.store.shift_clock(timedelta(days=30, hours=1))
    await scheduler.tick()
    approvals = env.store.pending_approvals(env.school_id)
    assert len(approvals) == 1
    assert not [c for c in env.gateway.calls if c[1].get("payment_method_id")]  # без владельца не списываем

    stranger = await env.desk.decide(approvals[0]["id"], True, by_tg_id=1001)
    assert "только владелец" in stranger
    await env.desk.decide(approvals[0]["id"], True, by_tg_id=777)
    again = await env.desk.decide(approvals[0]["id"], True, by_tg_id=777)
    assert "уже обработана" in again
    autopays = [c for c in env.gateway.calls if c[1].get("payment_method_id")]
    assert len(autopays) == 1
    assert receipt_total(autopays[0][1]["receipt"]) == 490000
    enrollment = env.store.enrollments_of_student(env.student["id"])[0]
    assert enrollment["opened_modules"] == 2


async def test_failed_autopay_goes_to_agent(env):
    await pay_first(env)
    env.gateway.autopay_status = "canceled"
    scheduler = Scheduler(env.store, env.desk, 1, summarize)
    env.store.shift_clock(timedelta(days=30, hours=1))
    await scheduler.tick()
    approval = env.store.pending_approvals(env.school_id)[0]
    await env.desk.decide(approval["id"], True, by_tg_id=777)
    inst = env.store.installments(env.store.enrollments_of_student(env.student["id"])[0]["id"])[1]
    assert inst["status"] == "failed"
    assert any("не прошло" in e for e in env.events)

    env.store.shift_clock(timedelta(days=4))
    await scheduler.tick()
    enrollment = env.store.enrollments_of_student(env.student["id"])[0]
    assert enrollment["status"] == "paused"
    assert any("Просрочка" in text for _, text, _ in env.desk.notifier.owner)


async def test_refund_limited_by_rules_and_needs_owner(env):
    payment_id = await pay_first(env)
    too_much = await env.desk.execute(env.ctx(), "create_refund",
                                      {"payment_id": payment_id, "amount": {"value": "5000.00", "currency": "RUB"}})
    assert "error" in too_much
    requested = await env.desk.execute(env.ctx(), "create_refund",
                                       {"payment_id": payment_id, "amount": {"value": "4900.00", "currency": "RUB"}})
    assert requested["status"] == "sent_for_approval"
    assert not [c for c in env.gateway.calls if c[0] == "create_refund"]
    await env.desk.decide(requested["approval_id"], True, by_tg_id=777)
    refunds = [c for c in env.gateway.calls if c[0] == "create_refund"]
    assert len(refunds) == 1
    assert receipt_total(refunds[0][1]["receipt"]) == 490000
    enrollment = env.store.enrollments_of_student(env.student["id"])[0]
    assert enrollment["status"] == "cancelled"
    second = await env.desk.execute(env.ctx(), "create_refund",
                                    {"payment_id": payment_id, "amount": {"value": "1.00", "currency": "RUB"}})
    assert "error" in second


async def test_student_sees_only_own_payments(env):
    payment_id = await pay_first(env)
    other = env.store.ensure_student(env.school_id, 2002, "Пётр")
    from dealpilot.guard import Ctx
    ctx = Ctx("student", env.school_id, env.cfg, 2002, other)
    result = await env.desk.execute(ctx, "get_payment", {"id": payment_id})
    assert "error" in result


async def test_owner_cannot_be_offered_unknown_tools(env):
    result = await env.desk.execute(env.ctx("owner"), "create_payment", {"amount": amount(100)})
    assert "error" in result


async def test_abandoned_payment_nudged_once(env):
    started = await enroll(env)
    await env.desk.execute(env.ctx(), "create_payment", {"amount": started["to_pay_now"]})
    scheduler = Scheduler(env.store, env.desk, 1, summarize)
    await scheduler.tick()
    assert not any("не оплатил" in e for e in env.events)
    env.store.shift_clock(timedelta(hours=25))
    await scheduler.tick()
    await scheduler.tick()
    assert sum("не оплатил" in e for e in env.events) == 1
