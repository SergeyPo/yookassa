from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

from dealpilot.config import TokenBox
from dealpilot.db import Store
from dealpilot.desk import PaymentDesk
from dealpilot.guard import Ctx
from dealpilot.models import SchoolConfig

ROOT = Path(__file__).resolve().parent.parent


class FakeGateway:
    """Подменяет MCP ЮKassa: запоминает вызовы и отвечает по сценарию."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.payment_status: dict[str, str] = {}
        self.autopay_status = "succeeded"
        self._ids = itertools.count(1)

    async def list_tools(self, refresh: bool = False) -> list[dict[str, Any]]:
        names = ["create_payment", "get_payment", "get_payments", "create_invoice", "get_invoice",
                 "create_refund", "get_refunds", "get_refund", "get_receipts"]
        return [{"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}} for n in names]

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, args))
        if name == "create_payment":
            pid = f"{next(self._ids):036d}"
            if args.get("payment_method_id"):
                status = self.autopay_status
                result = {"id": pid, "status": status, "amount": args["amount"]}
                if status == "pending":
                    result["confirmation_url"] = "https://3ds.example/confirm"
                return result
            self.payment_status[pid] = "pending"
            return {"id": pid, "status": "pending", "amount": args["amount"],
                    "confirmation_url": f"https://pay.example/{pid}"}
        if name == "get_payment":
            pid = args["id"]
            status = self.payment_status.get(pid, "pending")
            out = {"id": pid, "status": status}
            if status == "succeeded":
                out["payment_method_id"] = pid
            return out
        if name == "create_refund":
            return {"id": f"r{next(self._ids):035d}", "status": "succeeded", "amount": args["amount"],
                    "payment_id": args["payment_id"]}
        return {"items": []}


class RecordingNotifier:
    def __init__(self) -> None:
        self.owner: list[tuple[int, str, int | None]] = []
        self.student: list[tuple[int, str, str | None]] = []

    async def to_owner(self, school_id: int, text: str, approval_id: int | None = None) -> None:
        self.owner.append((school_id, text, approval_id))

    async def to_student(self, student_id: int, text: str, url: str | None = None, url_label: str = "Оплатить") -> None:
        self.student.append((student_id, text, url))


@pytest.fixture
def cfg() -> SchoolConfig:
    return SchoolConfig.model_validate_json((ROOT / "schools" / "demo.json").read_text(encoding="utf-8"))


@pytest.fixture
def env(cfg: SchoolConfig):
    store = Store(":memory:")
    tokens = TokenBox(Fernet.generate_key())
    school_id = store.create_school(cfg.name, 777, tokens.seal("token"), cfg.model_dump_json())
    desk = PaymentDesk(store, "https://mcp.invalid", tokens)
    gateway = FakeGateway()
    desk._gateways[school_id] = gateway  # noqa: SLF001
    desk.notifier = RecordingNotifier()
    events: list[str] = []

    async def on_event(school: int, student: int, event: str, url: str | None) -> None:
        events.append(event)

    desk.on_student_event = on_event
    student = store.ensure_student(school_id, 1001, "Иван")
    store.set_student_contact(student["id"], "ivan@example.com", None)
    student = store.student(student["id"])

    class Env:
        pass

    e = Env()
    e.store, e.desk, e.gateway, e.school_id, e.cfg, e.events = store, desk, gateway, school_id, cfg, events
    e.student = student
    e.ctx = lambda role="student": Ctx(role, school_id, cfg, 1001 if role == "student" else 777,
                                       store.student(student["id"]) if role == "student" else None)
    return e
