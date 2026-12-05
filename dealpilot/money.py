"""Денежные суммы.

Внутри системы суммы хранятся целым числом копеек, чтобы не было ошибок
округления. В MCP ЮKassa сумма передаётся строкой вида «1234.00».
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

CURRENCY = "RUB"


def to_kopecks(value: str | int | float | Decimal) -> int:
    """Рубли (строкой или числом) → копейки."""
    try:
        rub = Decimal(str(value).replace(",", ".").replace(" ", ""))
    except InvalidOperation as exc:
        raise ValueError(f"Некорректная сумма: {value!r}") from exc
    if not rub.is_finite():
        raise ValueError(f"Некорректная сумма: {value!r}")
    return int((rub * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_value(kopecks: int) -> str:
    """Копейки → строка для MCP: 490000 → «4900.00»."""
    sign = "-" if kopecks < 0 else ""
    k = abs(kopecks)
    return f"{sign}{k // 100}.{k % 100:02d}"


def amount(kopecks: int) -> dict[str, str]:
    """Объект суммы для MCP ЮKassa."""
    return {"value": to_value(kopecks), "currency": CURRENCY}


def from_amount(obj: Any) -> int:
    """Объект суммы из MCP → копейки. Принимает только рубли."""
    if not isinstance(obj, dict) or "value" not in obj:
        raise ValueError("Сумма должна быть объектом с полями value и currency")
    currency = obj.get("currency", CURRENCY)
    if currency != CURRENCY:
        raise ValueError(f"Поддерживаются только рубли, получено: {currency}")
    return to_kopecks(obj["value"])


def fmt(kopecks: int) -> str:
    """Человекочитаемая сумма: 490000 → «4 900 ₽», 4990 → «49,90 ₽»."""
    rub, kop = divmod(abs(kopecks), 100)
    sign = "−" if kopecks < 0 else ""
    rub_str = f"{rub:,}".replace(",", " ")
    if kop:
        return f"{sign}{rub_str},{kop:02d} ₽"
    return f"{sign}{rub_str} ₽"
