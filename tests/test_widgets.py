from __future__ import annotations

from dealpilot.guard import Ctx
from dealpilot.tools import ToolBox
from dealpilot.widgets import Widgets, extract


def labels(markup) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


def test_markers_are_stripped():
    assert extract("Как платить? ⟦plan:python-basic⟧") == ("Как платить?", ("plan", "python-basic"))
    assert extract("Текст [[yesno]]") == ("Текст", ("yesno", None))
    assert extract("Текст ⟦unknown⟧") == ("Текст", None)


def test_plan_buttons_use_catalog_prices(env):
    w = Widgets(env.store, env.desk)
    plan = labels(w.build(env.ctx(), ("plan", "python-basic")))
    assert plan == ["Сразу — 19 600 ₽", "По модулям — 4 × 4 900 ₽"]
    only_full = labels(w.build(env.ctx(), ("plan", "git-weekend")))
    assert only_full == ["Сразу — 1 990 ₽"]
    assert w.build(env.ctx(), ("plan", "no-such-course")) is None


async def test_order_card_and_confirm_create_payment_once(env):
    box = ToolBox(env.store, env.desk)
    started = await box.call(env.ctx(), "start_enrollment",
                             {"course_id": "python-basic", "plan": "modules", "autopay_consent": True})
    w = Widgets(env.store, env.desk)
    text, markup = w.order_card(env.ctx(), started["enrollment_id"])
    assert "4 900 ₽" in text and "автосписание" in text
    assert "Подтвердить и оплатить" in labels(markup)[0]

    first = await w.confirm(env.ctx(), started["enrollment_id"])
    second = await w.confirm(env.ctx(), started["enrollment_id"])
    assert first["confirmation_url"] == second["confirmation_url"]
    creates = [c for c in env.gateway.calls if c[0] == "create_payment"]
    assert len(creates) == 1 and creates[0][1]["amount"] == started["to_pay_now"]


async def test_other_student_cannot_confirm(env):
    box = ToolBox(env.store, env.desk)
    started = await box.call(env.ctx(), "start_enrollment",
                             {"course_id": "git-weekend", "plan": "full", "autopay_consent": False})
    other = env.store.ensure_student(env.school_id, 2002, "Пётр")
    result = await Widgets(env.store, env.desk).confirm(
        Ctx("student", env.school_id, env.cfg, 2002, other), started["enrollment_id"]
    )
    assert "error" in result and not env.gateway.calls
