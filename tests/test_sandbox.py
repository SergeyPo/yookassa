from __future__ import annotations

from datetime import timedelta

from dealpilot.guard import Ctx
from dealpilot.sandbox import SandboxGateway
from dealpilot.scheduler import Scheduler
from dealpilot.tools import ToolBox


async def summarize(school_id: int, student_id: int) -> str:
    return "сводка"


async def test_school_without_token_works_in_sandbox(env):
    env.desk.bot_username = "TestBot"
    school_id = env.store.create_school("Тестовая", 888, "", env.cfg.model_dump_json())
    assert env.desk.is_sandbox(school_id)
    gateway = env.desk.gateway(school_id)
    assert isinstance(gateway, SandboxGateway)
    assert {t["name"] for t in await gateway.list_tools()} >= {"create_payment", "create_refund", "get_receipts"}

    student = env.store.ensure_student(school_id, 3003, "Ольга")
    env.store.set_student_contact(student["id"], "olga@example.com", None)
    ctx = Ctx("student", school_id, env.cfg, 3003, env.store.student(student["id"]))
    started = await ToolBox(env.store, env.desk).call(
        ctx, "start_enrollment", {"course_id": "python-basic", "plan": "modules", "autopay_consent": True})
    link = await env.desk.execute(ctx, "create_payment", {"amount": started["to_pay_now"]})
    assert link["confirmation_url"].startswith("https://t.me/TestBot?start=x")

    assert gateway.mark_paid(link["id"])
    scheduler = Scheduler(env.store, env.desk, 1, summarize)
    await scheduler.tick()
    enrollment = env.store.enrollments_of_student(student["id"])[0]
    assert enrollment["status"] == "active" and enrollment["payment_method_id"] == link["id"]

    env.store.shift_clock(timedelta(days=30, hours=1))
    await scheduler.tick()
    approval = env.store.pending_approvals(school_id)[0]
    await env.desk.decide(approval["id"], True, by_tg_id=888)
    assert env.store.enrollments_of_student(student["id"])[0]["opened_modules"] == 2

    receipts = await gateway.call("get_receipts", {})
    assert len(receipts["items"]) == 2


def test_attach_token_switches_to_real_gateway(env):
    school_id = env.store.create_school("Тестовая", 888, "", env.cfg.model_dump_json())
    assert isinstance(env.desk.gateway(school_id), SandboxGateway)
    env.desk.attach_token(school_id, "real-token")
    assert not env.desk.is_sandbox(school_id)
    assert not isinstance(env.desk.gateway(school_id), SandboxGateway)
