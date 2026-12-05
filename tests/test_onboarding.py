from __future__ import annotations

from datetime import timedelta

from cryptography.fernet import Fernet

from dealpilot.config import TokenBox
from dealpilot.onboarding import QUESTIONS, Onboarding

from .conftest import FakeGateway


def make(env) -> Onboarding:
    ob = Onboarding(env.store, env.desk, TokenBox(Fernet.generate_key()), llm=None, model="smart")
    seen: list[str] = []

    async def fake_parse(text, previous):
        seen.append(text)
        return env.cfg, ["цены взяты из ответов"], ""

    ob._parse = fake_parse  # noqa: SLF001 — без обращения к модели
    ob.seen = seen
    env.desk.gateway_for_token = lambda token: FakeGateway()
    return ob


async def test_questions_then_catalog_then_token(env):
    ob = make(env)
    first = ob.start(555)
    assert "Вопрос 1 из 5" in first.text and "MCP-токен" in first.text
    ob.answer(555, "Школа «Код с нуля»")
    ob.answer(555, "Python с нуля — 4 модуля, 19 600 ₽")
    ob.answer(555, ob.button_value(2, "0"))  # стандартный возврат кнопкой
    ob.answer(555, "@me", "Telegram @owner")
    last = ob.answer(555, ob.button_value(4, "0"))
    assert last.build
    confirm = await ob.build_draft(555)
    assert "Проверьте" in confirm.text
    assert "Telegram @owner" in ob.seen[0] and "14 дней" in ob.seen[0]

    early, school_id = await ob.accept_token(555, "x" * 40, "Владелец")
    assert school_id is None  # токен — только после подтверждения каталога
    launch = ob.approve_draft(555)
    assert "Тестовый режим" in launch.text
    assert "MCP-токен" in ob.ask_token(555)
    done, school_id = await ob.accept_token(555, "t" * 40, "Владелец")
    assert school_id is not None and env.store.school(school_id)["owner_tg_id"] == 555
    assert ob.state(555) is None


def test_back_button_and_resume(env):
    ob = make(env)
    ob.start(555)
    ob.answer(555, "Школа")
    assert "Вопрос 1" in ob.answer(555, "@back").text
    assert ob.unfinished(555) == f"вопрос 1 из {len(QUESTIONS)}"
    assert "Вопрос 1" in ob.resume(555).text


def test_progress_expires_after_48_hours(env):
    ob = make(env)
    ob.start(555)
    ob.answer(555, "Школа")
    env.store.shift_clock(timedelta(hours=47))
    assert ob.unfinished(555)
    env.store.shift_clock(timedelta(hours=49))
    assert ob.unfinished(555) is None


async def test_edit_saves_new_config_for_owner(env):
    ob = make(env)
    prompt = ob.start_edit(777, env.school_id)
    assert "Что изменить" in prompt.text
    await ob.accept_correction(777, "Python подорожал")
    assert "сохранены" in ob.approve_draft(777).text
    assert ob.state(777) is None


async def test_launch_without_token(env):
    ob = make(env)
    ob.start(556)
    for answer in ["Школа", "Курс", "возврат 14 дней", "@me", "УСН"]:
        last = ob.answer(556, answer)
    await ob.build_draft(556)
    ob.approve_draft(556)
    school_id = ob.launch_sandbox(556, "Владелец")
    assert school_id and env.desk.is_sandbox(school_id)
    assert "MCP-токен" in ob.start_attach(556, school_id)
    msg, attached = await ob.accept_token(556, "t" * 40, "Владелец")
    assert attached == school_id and not env.desk.is_sandbox(school_id)


def test_legacy_state_without_timestamp_is_dropped(env):
    ob = make(env)
    env.store.set_setting("onboard:557", '{"step": "token"}')
    assert ob.state(557) is None and ob.unfinished(557) is None
