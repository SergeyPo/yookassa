"""Тестовый режим школы без ЮKassa.

Владелец может запустить школу до того, как подключит магазин: агент работает
так же, но вместо MCP ЮKassa отвечает эта имитация. Денег нет — «оплата»
проходит кнопкой в боте. Схемы инструментов — снимок tools/list реального
сервера, поэтому агент видит те же инструменты, что и в рабочем режиме.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from .db import Store, iso
from .mcp_gateway import McpError

SNAPSHOT = Path(__file__).with_name("mcp_tools_snapshot.json")
PREFIX = "sbx:"


def is_sandbox_id(object_id: str) -> bool:
    return object_id.startswith("x")


class SandboxGateway:
    def __init__(self, store: Store, school_id: int, bot_username: str) -> None:
        self.store = store
        self.school_id = school_id
        self.bot_username = bot_username

    # --- хранение -----------------------------------------------------------

    def _get(self, object_id: str) -> dict[str, Any] | None:
        raw = self.store.get_setting(PREFIX + object_id)
        return json.loads(raw) if raw else None

    def _put(self, obj: dict[str, Any]) -> None:
        self.store.set_setting(PREFIX + obj["id"], json.dumps(obj, ensure_ascii=False))

    def _all(self, kind: str) -> list[dict[str, Any]]:
        rows = [json.loads(v) for v in self.store.settings_with_prefix(PREFIX)]
        return sorted((r for r in rows if r.get("school_id") == self.school_id and r.get("kind") == kind),
                      key=lambda r: r["created_at"], reverse=True)

    def _link(self, object_id: str) -> str:
        return f"https://t.me/{self.bot_username}?start={object_id}"

    def mark_paid(self, object_id: str) -> bool:
        obj = self._get(object_id)
        if not obj or obj["status"] != "pending":
            return False
        obj["status"] = "succeeded"
        if obj.get("save"):
            obj["payment_method_id"] = obj["id"]
        self._put(obj)
        return True

    def mark_canceled(self, object_id: str) -> bool:
        obj = self._get(object_id)
        if not obj or obj["status"] != "pending":
            return False
        obj["status"] = "canceled"
        self._put(obj)
        return True

    # --- интерфейс шлюза MCP ------------------------------------------------

    async def list_tools(self, refresh: bool = False) -> list[dict[str, Any]]:
        tools = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        return [{"name": t["name"], "description": t.get("description", ""),
                 "input_schema": t.get("input_schema") or {"type": "object", "properties": {}}} for t in tools]

    @staticmethod
    def _public(obj: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in obj.items() if k in (
            "id", "status", "amount", "description", "payment_method_id", "created_at", "payment_id",
            "expires_at")}
        if obj["status"] == "pending" and obj.get("url"):
            out["confirmation_url" if obj["kind"] == "payment" else "url"] = obj["url"]
        out["test"] = True
        return out

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        now = iso(self.store.now())
        if name in ("create_payment", "create_invoice"):
            kind = "payment" if name == "create_payment" else "invoice"
            object_id = ("x" if kind == "payment" else "xi") + uuid.uuid4().hex[:24]
            autopay = bool(args.get("payment_method_id"))
            obj = {
                "id": object_id, "kind": kind, "school_id": self.school_id, "created_at": now,
                "status": "succeeded" if autopay else "pending", "amount": args["amount"],
                "description": args.get("description", ""), "save": args.get("save_payment_method") == "required",
                "url": None if autopay else self._link(object_id),
            }
            if autopay:
                obj["payment_method_id"] = args["payment_method_id"]
            if kind == "invoice":
                obj["expires_at"] = args.get("expires_at")
            self._put(obj)
            return self._public(obj)
        if name in ("get_payment", "get_invoice", "get_refund"):
            obj = self._get(str(args.get("id", "")))
            if obj is None:
                raise McpError("Объект не найден (тестовый режим)")
            out = self._public(obj)
            if obj["kind"] == "invoice" and obj["status"] == "succeeded":
                out["payment_details"] = {"id": obj["id"], "status": "succeeded"}
            return out
        if name == "create_refund":
            pay = self._get(str(args.get("payment_id", "")))
            if pay is None or pay["status"] != "succeeded":
                raise McpError("Платёж не найден или не оплачен (тестовый режим)")
            refund = {"id": "xr" + uuid.uuid4().hex[:24], "kind": "refund", "school_id": self.school_id,
                      "created_at": now, "status": "succeeded", "amount": args["amount"],
                      "payment_id": pay["id"], "description": args.get("description", "")}
            self._put(refund)
            return self._public(refund)
        if name in ("get_payments", "get_refunds"):
            kind = "payment" if name == "get_payments" else "refund"
            items = [self._public(o) for o in self._all(kind)
                     if (not args.get("status") or o["status"] == args["status"])
                     and (not args.get("payment_id") or o.get("payment_id") == args["payment_id"])]
            return {"items": items[: int(args.get("limit") or 10)]}
        if name == "get_receipts":
            target = args.get("payment_id") or args.get("refund_id")
            objs = [o for o in self._all("payment") + self._all("refund")
                    if o["status"] == "succeeded" and (not target or o["id"] == target)]
            return {"items": [{"id": "rt-" + o["id"], "type": "refund" if o["kind"] == "refund" else "payment",
                               "status": "succeeded", "payment_id" if o["kind"] == "payment" else "refund_id": o["id"],
                               "test": True} for o in objs][: int(args.get("limit") or 10)]}
        raise McpError(f"Инструмент {name} недоступен в тестовом режиме")
