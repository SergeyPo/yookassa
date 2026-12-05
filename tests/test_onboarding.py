from __future__ import annotations

from cryptography.fernet import Fernet

from dealpilot.config import TokenBox
from dealpilot.onboarding import Onboarding

from .conftest import FakeGateway


async def test_catalog_first_token_last(env):
    ob = Onboarding(env.store, env.desk, TokenBox(Fernet.generate_key()), llm=None, model="smart")

    async def fake_parse(text, previous):
        return env.cfg, ["цены взяты из описания"], ""

    ob._parse = fake_parse  # noqa: SLF001 — без обращения к модели
    env.desk.gateway_for_token = lambda token: FakeGateway()
    schools_before = len(env.store.schools())

    assert "токен" in ob.start(555).lower()
    assert ob.state(555)["step"] == "catalog"
    text, confirm = await ob.accept_description(555, "Школа программирования, курс Python…")
    assert confirm and "Шаг 2 из 3" in text

    early, school_id = await ob.accept_token(555, "x" * 40, "Владелец")
    assert school_id is None  # токен принимаем только после подтверждения каталога

    assert "Шаг 3 из 3" in ob.approve_draft(555)
    bad, school_id = await ob.accept_token(555, "короткий", "Владелец")
    assert school_id is None
    done, school_id = await ob.accept_token(555, "t" * 40, "Владелец")
    assert school_id is not None and "9 инструментов" in done
    assert len(env.store.schools()) == schools_before + 1
    assert env.store.school(school_id)["owner_tg_id"] == 555
    assert ob.state(555) is None
