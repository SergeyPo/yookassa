"""Диалог с агентом без Telegram — для проверки на реальных LLM и MCP ЮKassa.

  uv run scripts/agent_cli.py --reset "Хочу научиться программировать" "Давайте по модулям"
  uv run scripts/agent_cli.py --sync          # проверить оплату и довести логику
  uv run scripts/agent_cli.py --owner "Кто сейчас учится и сколько собрали?"
  uv run scripts/agent_cli.py --time 30       # перемотать часы и прогнать планировщик
  uv run scripts/agent_cli.py --approve       # подтвердить все ожидающие заявки

База отдельная: data/cli.db. Студент — tg 1001, владелец — tg 777.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "cli")
os.environ["DB_PATH"] = str(ROOT / "data" / "cli.db")

from dealpilot.__main__ import seed_demo_school  # noqa: E402
from dealpilot.agent import Agent  # noqa: E402
from dealpilot.config import TokenBox, load_settings  # noqa: E402
from dealpilot.db import Store  # noqa: E402
from dealpilot.desk import PaymentDesk  # noqa: E402
from dealpilot.guard import Ctx  # noqa: E402
from dealpilot.scheduler import Scheduler  # noqa: E402
from dealpilot.tools import ToolBox  # noqa: E402

STUDENT_TG, OWNER_TG = 1001, 777


class PrintNotifier:
    async def to_owner(self, school_id: int, text: str, approval_id: int | None = None) -> None:
        tag = f" [заявка №{approval_id}]" if approval_id else ""
        print(f"\n📨 ВЛАДЕЛЬЦУ{tag}:\n{text}\n")

    async def to_student(self, student_id: int, text: str, url: str | None = None, url_label: str = "Оплатить") -> None:
        print(f"\n📨 СТУДЕНТУ:\n{text}" + (f"\n[{url_label}] {url}" if url else "") + "\n")


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("messages", nargs="*")
    p.add_argument("--reset", action="store_true", help="начать с чистой базы")
    p.add_argument("--owner", action="store_true", help="писать от имени владельца")
    p.add_argument("--sync", action="store_true", help="тик планировщика")
    p.add_argument("--time", type=int, default=0, help="перемотать часы на N дней и запустить планировщик")
    p.add_argument("--approve", action="store_true", help="подтвердить все заявки")
    p.add_argument("--journal", type=int, default=0, help="показать N последних записей журнала")
    a = p.parse_args()

    db_path = Path(os.environ["DB_PATH"])
    if a.reset and db_path.exists():
        for suffix in ("", "-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
    settings = load_settings()
    store = Store(settings.db_path)
    tokens = TokenBox(settings.secret_key)
    object.__setattr__(settings, "owner_tg_id", OWNER_TG)
    seed_demo_school(settings, store, tokens)
    school = store.schools()[0]
    desk = PaymentDesk(store, settings.mcp_url, tokens)
    desk.notifier = PrintNotifier()
    agent = Agent(store, ToolBox(store, desk), settings.llm_base_url, settings.llm_api_key, settings.llm_model,
                  settings.llm_reasoning_effort, settings.llm_model_smart)
    cfg = desk.config(school["id"])
    student = store.ensure_student(school["id"], STUDENT_TG, "Тестовый студент")

    async def on_event(school_id: int, student_id: int, event: str, url: str | None) -> None:
        s = store.student(student_id)
        reply = await agent.handle_event(Ctx("student", school_id, cfg, s["tg_id"], s), event)
        print(f"\n🤖 АГЕНТ (событие): {reply.text}" + "".join(f"\n[кнопка] {u}" for u in ([url] if url else []) + reply.urls))

    desk.on_student_event = on_event

    async def summarize(school_id: int, student_id: int) -> str:
        s = store.student(student_id)
        return await agent.summarize_case(Ctx("student", school_id, cfg, s["tg_id"], s))

    scheduler = Scheduler(store, desk, 1, summarize)
    last_journal = store.journal(school["id"], limit=1)
    since = last_journal[0]["id"] if last_journal else 0

    if a.time:
        now = store.shift_clock(timedelta(days=a.time))
        print(f"⏩ Часы системы: {now:%d.%m.%Y %H:%M} UTC")
    if a.time or a.sync:
        await scheduler.tick()
    if a.approve:
        for appr in store.pending_approvals(school["id"]):
            print(f"✅ Заявка №{appr['id']}: {await desk.decide(appr['id'], True, OWNER_TG)}")
    for text in a.messages:
        ctx = (Ctx("owner", school["id"], cfg, OWNER_TG) if a.owner
               else Ctx("student", school["id"], cfg, STUDENT_TG, store.student(student["id"])))
        print(f"\n👤 {'ВЛАДЕЛЕЦ' if a.owner else 'СТУДЕНТ'}: {text}")
        statuses: list[str] = []

        async def progress(shown: str, statuses: list[str] = statuses) -> None:
            if shown.startswith("⏳") and shown not in statuses:
                statuses.append(shown)
                print(f"   {shown}")

        t0 = asyncio.get_running_loop().time()
        reply = await agent.reply(ctx, text, progress)
        print(f"   ⏱ {asyncio.get_running_loop().time() - t0:.1f} с")
        print(f"🤖 АГЕНТ: {reply.text}" + "".join(f"\n[кнопка] {u}" for u in reply.urls))

    rows = store.journal(school["id"], limit=a.journal or 200, after_id=0 if a.journal else since)
    if rows:
        print("\n— журнал —")
        for r in reversed(rows):
            print(f"{r['ts'][5:16]} [{r['actor']}] {r['kind']}: {r['text'][:160]}")


if __name__ == "__main__":
    asyncio.run(main())
