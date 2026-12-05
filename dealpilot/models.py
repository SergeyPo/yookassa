"""Каталог и правила школы.

Владелец задаёт их один раз при подключении. Деньги и график агент берёт
только отсюда: модель не может придумать цену или срок.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .money import to_kopecks


class Module(BaseModel):
    """Модуль — блок курса из нескольких уроков. Оплачивается целиком перед началом."""

    title: str = Field(min_length=1, max_length=100)
    lessons: int | None = Field(default=None, ge=1, le=100, description="Сколько уроков в модуле")
    access_url: str | None = None


class Course(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,40}$")
    title: str = Field(min_length=1, max_length=80)
    summary: str = ""
    program_url: str | None = Field(default=None, description="Страница с программой курса, если есть")
    modules: list[Module] = Field(min_length=1, max_length=24)
    module_price: Decimal = Field(gt=0, description="Цена одного модуля в рублях")
    interval_days: int = Field(default=30, ge=1, le=120, description="Дней между модулями")
    allow_modules_plan: bool = True

    @property
    def module_kopecks(self) -> int:
        return to_kopecks(self.module_price)

    @property
    def total_kopecks(self) -> int:
        return self.module_kopecks * len(self.modules)

    @property
    def module_count(self) -> int:
        return len(self.modules)


class Rules(BaseModel):
    """Правила школы, которые проверяет код, а не модель."""

    remind_days_before: int = Field(default=1, ge=0, le=7)
    grace_days: int = Field(default=3, ge=0, le=30, description="Льготный срок после даты платежа")
    max_deferral_days: int = Field(default=7, ge=0, le=30, description="Отсрочка без владельца")
    full_refund_days: int = Field(
        default=14, ge=0, le=60, description="Сколько дней после оплаты платёж возвращается целиком"
    )
    approval_ttl_hours: int = Field(default=24, ge=1, le=168)
    abandoned_after_hours: int = Field(
        default=24, ge=1, le=168, description="Через сколько часов напомнить о незавершённой первой оплате"
    )


class ReceiptSettings(BaseModel):
    """Реквизиты чека 54-ФЗ. Их выбирает владелец, а не модель."""

    vat_code: int = Field(default=1, ge=1, le=12)
    tax_system_code: int = Field(default=2, ge=1, le=6)
    payment_subject: str = "service"
    payment_mode: Literal["full_payment", "full_prepayment"] = "full_payment"


class SchoolConfig(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    about: str = ""
    curator: str = Field(default="", description="Кому эскалировать: имя или контакт куратора")
    faq: str = ""
    courses: list[Course] = Field(min_length=1, max_length=30)
    rules: Rules = Rules()
    receipt: ReceiptSettings = ReceiptSettings()

    @field_validator("courses")
    @classmethod
    def unique_ids(cls, courses: list[Course]) -> list[Course]:
        ids = [c.id for c in courses]
        if len(ids) != len(set(ids)):
            raise ValueError("Идентификаторы курсов должны быть уникальными")
        return courses

    @model_validator(mode="after")
    def check_deferral(self) -> SchoolConfig:
        if self.rules.max_deferral_days > 30:
            raise ValueError("Отсрочка не может превышать 30 дней — это срок жизни счёта ЮKassa")
        return self

    def course(self, course_id: str) -> Course | None:
        return next((c for c in self.courses if c.id == course_id), None)


Plan = Literal["full", "modules"]
