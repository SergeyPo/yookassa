"""Запуск: uv run python -m dealpilot"""

from __future__ import annotations

import asyncio
import logging

from .agent import Agent
from .bot import App, TelegramNotifier, build_bot, run_bot
from .config import Settings, TokenBox, load_settings
from .db import Store
from .desk import PaymentDesk
from .models import SchoolConfig
from .onboarding import Onboarding
from .scheduler import Scheduler
from .tools import ToolBox
from .web import JournalWeb

log = logging.getLogger("dealpilot")


def seed_demo_school(settings: Settings, store: Store, tokens: TokenBox) -> None:
    """Демо-школа из schools/demo.json с токеном из .env.

    Если её ещё нет — создаёт. Если есть — обновляет каталог и правила из файла,
    чтобы правки demo.json применялись перезапуском.
    """
    cfg = SchoolConfig.model_validate_json(settings.demo_school_file.read_text(encoding="utf-8"))
    demo_id = store.get_setting("demo_school_id")
    if demo_id and store.school(int(demo_id)):
        store.update_school_config(int(demo_id), cfg.name, cfg.model_dump_json())
        return
    if store.schools() or not settings.bootstrap_mcp_token:
        return
    school_id = store.create_school(
        cfg.name, settings.owner_tg_id or 0, tokens.seal(settings.bootstrap_mcp_token), cfg.model_dump_json()
    )
    store.set_setting("demo_school_id", str(school_id))
    store.log("system", "school_created", f"Создана демо-школа «{cfg.name}»", school_id)
    log.info("Создана демо-школа %s (id=%s)%s", cfg.name, school_id,
             "" if settings.owner_tg_id else " — владельца назначьте командой /claim")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load_settings()
    store = Store(settings.db_path)
    tokens = TokenBox(settings.secret_key)
    seed_demo_school(settings, store, tokens)

    desk = PaymentDesk(store, settings.mcp_url, tokens)
    agent = Agent(store, ToolBox(store, desk), settings.llm_base_url, settings.llm_api_key, settings.llm_model,
                  settings.llm_reasoning_effort, settings.llm_model_smart)
    bot = build_bot(settings.telegram_token)
    desk.notifier = TelegramNotifier(bot, store)
    onboarding = Onboarding(store, desk, tokens, agent.llm, agent.smart_model, agent.fast_model)
    app = App(settings, store, desk, agent, bot, onboarding)
    desk.on_student_event = app.student_event
    if settings.public_host:
        app.web = JournalWeb(store, settings.journal_port)
        await app.web.start()
    scheduler = Scheduler(store, desk, settings.tick_seconds, app.summarize)
    await run_bot(app, scheduler)


if __name__ == "__main__":
    asyncio.run(main())
