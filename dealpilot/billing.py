"""Деньги и график: всё, что считает код, а не модель.

Здесь строится график платежей, формируются чеки 54-ФЗ и считается сумма,
которую можно вернуть. Модель получает готовые цифры и не может их изменить.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .db import Row, Store, parse
from .models import Course, Plan, SchoolConfig
from .money import amount, fmt

MSK = timezone(timedelta(hours=3), "МСК")

INSTALLMENT_STATUS_RU = {
    "planned": "запланирован",
    "due": "ожидает оплаты",
    "awaiting_approval": "ждёт подтверждения владельца",
    "charging": "списывается",
    "needs_action": "банк просит подтвердить оплату",
    "failed": "списание не прошло",
    "overdue": "просрочен",
    "paid": "оплачен",
    "cancelled": "отменён",
    "refunded": "возвращён",
}

ENROLLMENT_STATUS_RU = {
    "draft": "оформляется, ждём первую оплату",
    "active": "учится",
    "paused": "доступ приостановлен из-за просрочки",
    "completed": "курс оплачен полностью",
    "cancelled": "отменено",
}


def local(dt: datetime | str | None) -> str:
    value = parse(dt) if isinstance(dt, str) else dt
    if value is None:
        return "—"
    return value.astimezone(MSK).strftime("%d.%m.%Y")


def build_schedule(course: Course, plan: Plan, start: datetime) -> list[tuple[int, int, int, datetime]]:
    """График: (сумма, модуль с, модуль по, срок). Цена одинакова при любом способе оплаты."""
    if plan == "full" or course.module_count == 1:
        return [(course.total_kopecks, 1, course.module_count, start)]
    if not course.allow_modules_plan:
        raise ValueError("Этот курс оплачивается только целиком")
    return [
        (course.module_kopecks, k, k, start + timedelta(days=course.interval_days * (k - 1)))
        for k in range(1, course.module_count + 1)
    ]


def installment_title(course: Course, inst: Row) -> str:
    a, b = inst["module_from"], inst["module_to"]
    if a == 1 and b == course.module_count and course.module_count > 1:
        return f"Курс «{course.title}» целиком, модулей: {course.module_count}"
    if a == b:
        return f"Курс «{course.title}», модуль {a}: {course.modules[a - 1].title}"
    return f"Курс «{course.title}», модули {a}–{b}"


def lc(text: str) -> str:
    """Название с маленькой буквы — для середины предложения."""
    return text[:1].lower() + text[1:]


def payment_description(course: Course, inst: Row) -> str:
    """Описание платежа ≤ 128 символов — его видит плательщик."""
    return installment_title(course, inst)[:128]


def customer(student: Row) -> dict[str, str]:
    if student.get("email"):
        return {"email": student["email"]}
    if student.get("phone"):
        return {"phone": student["phone"]}
    raise ValueError("Для чека нужен email или телефон студента")


def receipt(cfg: SchoolConfig, student: Row, lines: list[tuple[str, int]]) -> dict[str, Any]:
    """Чек 54-ФЗ. Сумма позиций обязана совпадать с суммой операции."""
    items = [
        {
            "description": description[:128],
            "amount": amount(kopecks),
            "vat_code": cfg.receipt.vat_code,
            "quantity": 1,
            "measure": "piece",
            "payment_subject": cfg.receipt.payment_subject,
            "payment_mode": cfg.receipt.payment_mode,
        }
        for description, kopecks in lines
    ]
    return {
        "customer": customer(student),
        "items": items,
        "internet": True,
        "tax_system_code": cfg.receipt.tax_system_code,
    }


def module_start(enrollment: Row, course: Course, module_no: int) -> datetime | None:
    started = parse(enrollment.get("started_at"))
    if started is None:
        return None
    return started + timedelta(days=course.interval_days * (module_no - 1))


def refund_options(store: Store, cfg: SchoolConfig, enrollment: Row) -> list[dict[str, Any]]:
    """Сколько можно вернуть по каждому успешному платежу записи.

    Правила школы: в течение full_refund_days после оплаты платёж
    возвращается целиком, позже — только за модули, которые ещё не начались.
    Уже сделанные возвраты вычитаются.
    """
    course = cfg.course(enrollment["course_id"])
    if course is None:
        return []
    now = store.now()
    options: list[dict[str, Any]] = []
    for pay in store.payments_of_enrollment(enrollment["id"]):
        if pay["status"] != "succeeded" or pay["installment_id"] is None:
            continue
        remaining = pay["amount"] - pay["refunded"]
        if remaining <= 0:
            continue
        inst = store.installment(pay["installment_id"])
        if inst is None:
            continue
        paid_at = parse(inst.get("paid_at")) or parse(pay["created_at"])
        assert paid_at is not None
        if now - paid_at <= timedelta(days=cfg.rules.full_refund_days):
            max_refund = remaining
            reason = f"прошло меньше {cfg.rules.full_refund_days} дней с оплаты — возвращается целиком"
            modules = list(range(inst["module_from"], inst["module_to"] + 1))
        else:
            modules = [
                k
                for k in range(inst["module_from"], inst["module_to"] + 1)
                if (start := module_start(enrollment, course, k)) is not None and start > now
            ]
            max_refund = min(remaining, course.module_kopecks * len(modules))
            reason = (
                "возвращаются только модули, которые ещё не начались: "
                + (", ".join(map(str, modules)) if modules else "таких нет")
            )
        options.append(
            {
                "payment_id": pay["id"],
                "paid": fmt(pay["amount"]),
                "already_refunded": fmt(pay["refunded"]),
                "max_refund": amount(max_refund),
                "max_refund_text": fmt(max_refund),
                "modules": modules,
                "rule": reason,
            }
        )
    return options


def student_snapshot(store: Store, cfg: SchoolConfig, student: Row) -> dict[str, Any]:
    """Что агент знает о студенте на текущий момент. Строится кодом из базы."""
    enrollments = []
    for e in store.enrollments_of_student(student["id"]):
        if e["status"] == "cancelled":
            continue
        course = cfg.course(e["course_id"])
        if course is None:
            continue
        schedule = []
        for inst in store.installments(e["id"]):
            schedule.append(
                {
                    "платёж": inst["seq"],
                    "за что": installment_title(course, inst),
                    "сумма": fmt(inst["amount"]),
                    "срок": local(inst["deferred_until"] or inst["due_at"]),
                    "статус": INSTALLMENT_STATUS_RU.get(inst["status"], inst["status"]),
                }
            )
        enrollments.append(
            {
                "курс": course.title,
                "способ оплаты": "целиком" if e["plan"] == "full" else "по модулям",
                "статус": ENROLLMENT_STATUS_RU.get(e["status"], e["status"]),
                "открыто модулей": f"{e['opened_modules']} из {course.module_count}",
                "карта для автосписаний": "сохранена" if e["payment_method_id"] else "нет",
                "согласие на автосписания": "есть" if e["autopay_consent_at"] else "нет",
                "график": schedule,
            }
        )
    return {
        "имя": student.get("name") or "",
        "email для чеков": student.get("email") or "не указан",
        "телефон для чеков": student.get("phone") or "не указан",
        "записи на курсы": enrollments,
    }
