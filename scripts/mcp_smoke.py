"""Ручная проверка MCP-сервера ЮKassa (версия для хакатона).

Запуск:  uv run scripts/mcp_smoke.py <команда> [аргументы]

Команды:
  tools                          список инструментов и их схем
  pay AMOUNT [--save]            платёж с чеком; --save — сохранить способ оплаты
  get PAYMENT_ID                 статус платежа
  autopay METHOD_ID AMOUNT       автоплатёж по сохранённому способу оплаты
  invoice AMOUNT                 счёт с корзиной и чеком, срок — сутки
  invoice-get INVOICE_ID         статус счёта
  refund PAYMENT_ID AMOUNT       возврат (полный или частичный) с чеком
  refunds PAYMENT_ID             возвраты платежа
  receipts PAYMENT_ID            чеки платежа
  receipts-refund REFUND_ID      чеки возврата

Каждый ответ сохраняется в docs/mcp/samples/. Токен в файлы не попадает.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "docs" / "mcp" / "samples"
DEFAULT_URL = "https://mcp.yookassa.ru/hackathon"
ITEM_NAME = "Модуль 1 курса «Python с нуля»"


def money(value: str) -> dict[str, str]:
    amount = Decimal(value).quantize(Decimal("0.01"))
    if amount <= 0:
        raise SystemExit("Сумма должна быть больше нуля")
    return {"value": str(amount), "currency": "RUB"}


def receipt(value: str, description: str = ITEM_NAME) -> dict[str, Any]:
    """Чек на одну услугу: без НДС, ОСН, предоплата модуля."""
    return {
        "customer": {"email": os.getenv("TEST_BUYER_EMAIL", "buyer@example.com")},
        "items": [
            {
                "description": description,
                "amount": money(value),
                "vat_code": 1,
                "quantity": 1,
                "measure": "piece",
                "payment_subject": "service",
                "payment_mode": "full_prepayment",
            }
        ],
        "internet": True,
        "tax_system_code": 1,
    }


def build_call(args: argparse.Namespace) -> tuple[str | None, dict[str, Any] | None]:
    """Возвращает (инструмент, аргументы); (None, None) — запрос списка инструментов."""
    match args.cmd:
        case "tools":
            return None, None
        case "pay":
            params: dict[str, Any] = {
                "amount": money(args.amount),
                "description": ITEM_NAME,
                "receipt": receipt(args.amount),
            }
            if args.save:
                params["save_payment_method"] = "required"
            return "create_payment", params
        case "get":
            return "get_payment", {"id": args.payment_id}
        case "autopay":
            return "create_payment", {
                "amount": money(args.amount),
                "description": "Модуль 2 курса «Python с нуля» (автоплатёж)",
                "payment_method_id": args.method_id,
                "receipt": receipt(args.amount, "Модуль 2 курса «Python с нуля»"),
            }
        case "invoice":
            expires = datetime.now(timezone.utc) + timedelta(days=1)
            return "create_invoice", {
                "amount": money(args.amount),
                "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "description": "Оплата модуля курса",
                "cart": [{"description": ITEM_NAME, "price": money(args.amount), "quantity": 1}],
                "receipt": receipt(args.amount),
            }
        case "invoice-get":
            return "get_invoice", {"id": args.invoice_id}
        case "refund":
            return "create_refund", {
                "payment_id": args.payment_id,
                "amount": money(args.amount),
                "description": "Частичный возврат за неначатый модуль",
                "receipt": receipt(args.amount),
            }
        case "refunds":
            return "get_refunds_list", {"payment_id": args.payment_id}
        case "receipts":
            return "get_receipts", {"payment_id": args.payment_id}
        case "receipts-refund":
            return "get_receipts", {"refund_id": args.refund_id}
    raise SystemExit(f"Неизвестная команда: {args.cmd}")


def save(label: str, payload: Any) -> Path:
    SAMPLES.mkdir(parents=True, exist_ok=True)
    path = SAMPLES / f"{datetime.now():%Y%m%d-%H%M%S}-{label}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


async def run(tool: str | None, arguments: dict[str, Any] | None, label: str) -> None:
    load_dotenv(ROOT / ".env")
    token = os.getenv("YOOKASSA_MCP_TOKEN")
    if not token:
        raise SystemExit("Заполните YOOKASSA_MCP_TOKEN в .env")
    url = os.getenv("YOOKASSA_MCP_URL") or DEFAULT_URL

    http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http, streamable_http_client(url, http_client=http) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            if tool is None:
                listed = await session.list_tools()
                payload: Any = [t.model_dump(mode="json", exclude_none=True) for t in listed.tools]
                for t in listed.tools:
                    schema = t.input_schema or {}
                    required = ", ".join(schema.get("required", [])) or "—"
                    print(f"{t.name:<18} обязательные: {required}")
            else:
                result = await session.call_tool(tool, arguments)
                dumped = result.model_dump(mode="json", exclude_none=True)
                payload = {"tool": tool, "arguments": arguments, "result": dumped}
                if dumped.get("is_error"):
                    print("ОШИБКА инструмента:", file=sys.stderr)
                print(json.dumps(dumped, ensure_ascii=False, indent=2))
    print(f"\nСохранено: {save(label, payload).relative_to(ROOT)}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Проверка MCP ЮKassa")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tools")
    p = sub.add_parser("pay")
    p.add_argument("amount")
    p.add_argument("--save", action="store_true")
    sub.add_parser("get").add_argument("payment_id")
    p = sub.add_parser("autopay")
    p.add_argument("method_id")
    p.add_argument("amount")
    sub.add_parser("invoice").add_argument("amount")
    sub.add_parser("invoice-get").add_argument("invoice_id")
    p = sub.add_parser("refund")
    p.add_argument("payment_id")
    p.add_argument("amount")
    sub.add_parser("refunds").add_argument("payment_id")
    sub.add_parser("receipts").add_argument("payment_id")
    sub.add_parser("receipts-refund").add_argument("refund_id")
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    tool, arguments = build_call(args)
    asyncio.run(run(tool, arguments, args.cmd))


if __name__ == "__main__":
    main()
