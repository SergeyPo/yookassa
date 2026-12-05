"""Кнопки в диалоге студента.

Модель решает, КОГДА показать кнопки: ставит в конце ответа метку вроде
⟦plan:python-basic⟧. Код решает, ЧТО на них: названия и суммы берутся из
каталога школы, поэтому модель не может ошибиться в цене на кнопке.
"""

from __future__ import annotations

import html
import re
from typing import Any

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from . import billing
from .db import Store
from .desk import PaymentDesk
from .guard import Ctx
from .models import Course, SchoolConfig
from .money import amount, fmt

WIDGET_RE = re.compile(r"(?:⟦|\[\[)\s*([a-z]+)(?:\s*:\s*([a-z0-9-]+))?\s*(?:⟧|\]\])")
KNOWN = {"courses", "plan", "autopay", "contact", "yesno"}

Markup = InlineKeyboardMarkup | ReplyKeyboardMarkup


def extract(text: str) -> tuple[str, tuple[str, str | None] | None]:
    """Убирает метки виджетов из текста и возвращает последнюю известную."""
    widget = None
    for name, arg in WIDGET_RE.findall(text):
        if name in KNOWN:
            widget = (name, arg or None)
    clean = WIDGET_RE.sub("", text).strip()
    return clean, widget


def program_text(course: Course) -> str:
    lines = [f"Программа курса «{course.title}»", course.summary, ""]
    for i, m in enumerate(course.modules, start=1):
        lessons = f" — {m.lessons} уроков" if m.lessons else ""
        lines.append(f"{i}. {m.title}{lessons}")
    lines += ["", f"Модуль длится {course.interval_days} дн. Цена: {fmt(course.total_kopecks)}"
              + (f" или {course.module_count} × {fmt(course.module_kopecks)} по модулям"
                 if course.allow_modules_plan and course.module_count > 1 else "")]
    return "\n".join(line for line in lines if line is not None)


class Widgets:
    def __init__(self, store: Store, desk: PaymentDesk) -> None:
        self.store = store
        self.desk = desk
        self.bot_username = ""  # нужен для ссылок «Программа» на страницу курса внутри бота

    def program_link(self, school_id: int, course: Course) -> str | None:
        """Своя страница программы школы или deep link в бота, который пришлёт программу текстом."""
        if course.program_url:
            return course.program_url
        if self.bot_username:
            return f"https://t.me/{self.bot_username}?start=p{school_id}_{course.id}"
        return None

    def _btn(self, tg_id: int, school_id: int, label: str, action: str, **payload: Any) -> InlineKeyboardButton:
        choice_id = self.store.add_choice(tg_id, school_id, label, action, payload)
        return InlineKeyboardButton(text=label, callback_data=f"c:{choice_id}")

    def _say(self, tg_id: int, school_id: int, label: str, say: str) -> InlineKeyboardButton:
        return self._btn(tg_id, school_id, label, "say", say=say)

    def build(self, ctx: Ctx, widget: tuple[str, str | None]) -> tuple[str | None, Markup | None]:
        """(HTML-блок, который добавить к тексту, клавиатура)."""
        name, arg = widget
        if name == "courses":
            return self.courses(ctx.cfg, ctx.tg_id, ctx.school_id)
        return None, self._keyboard(ctx, name, arg)

    def _keyboard(self, ctx: Ctx, name: str, arg: str | None) -> Markup | None:
        cfg, tg, sid = ctx.cfg, ctx.tg_id, ctx.school_id
        if name == "plan":
            course = cfg.course(arg or "")
            if course is None:
                return None
            row = [self._say(tg, sid, f"Сразу — {fmt(course.total_kopecks)}",
                             f"Оплачу курс «{course.title}» сразу целиком ({fmt(course.total_kopecks)})")]
            if course.allow_modules_plan and course.module_count > 1:
                row.append(self._say(tg, sid, f"По модулям — {course.module_count} × {fmt(course.module_kopecks)}",
                                     f"Хочу платить за курс «{course.title}» по модулям "
                                     f"({course.module_count} × {fmt(course.module_kopecks)})"))
            return InlineKeyboardMarkup(inline_keyboard=[[b] for b in row])
        if name == "autopay":
            return InlineKeyboardMarkup(inline_keyboard=[
                [self._say(tg, sid, "Да, списывать автоматически",
                           "Да, согласен на автосписание следующих модулей с сохранённой карты")],
                [self._say(tg, sid, "Нет, буду платить по ссылке",
                           "Нет, без автосписаний — перед каждым модулем буду платить по ссылке")],
            ])
        if name == "yesno":
            return InlineKeyboardMarkup(inline_keyboard=[[
                self._say(tg, sid, "Да", "Да"), self._say(tg, sid, "Нет", "Нет"),
            ]])
        if name == "contact":
            return ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text="📱 Отправить телефон для чека", request_contact=True)]],
                resize_keyboard=True, one_time_keyboard=True,
                input_field_placeholder="или напишите email",
            )
        return None

    def courses(self, cfg: SchoolConfig, tg_id: int, school_id: int) -> tuple[str, InlineKeyboardMarkup]:
        """Список курсов в тексте (цена, описание, ссылка «Программа») и кнопки выбора на всю ширину."""
        lines, rows = [], []
        for c in cfg.courses:
            link = self.program_link(school_id, c)
            program = f' · <a href="{html.escape(link, quote=True)}">Программа</a>' if link else ""
            lines.append(f"• <b>{html.escape(c.title)}</b> — {fmt(c.total_kopecks)}{program}")
            if c.summary:
                lines.append(f"   {html.escape(c.summary)}")
            rows.append([self._say(tg_id, school_id, c.title, f"Интересует курс «{c.title}»")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    def choose_course_keyboard(self, tg_id: int, school_id: int, course: Course) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[[
            self._say(tg_id, school_id, "Выбрать этот курс", f"Интересует курс «{course.title}»")
        ]])

    # --- карточка заказа ----------------------------------------------------

    def order_card(self, ctx: Ctx, enrollment_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
        enrollment = self.store.enrollment(enrollment_id)
        student = self.store.student(enrollment["student_id"]) if enrollment else None
        course = ctx.cfg.course(enrollment["course_id"]) if enrollment else None
        if not (enrollment and student and course) or enrollment["status"] != "draft":
            return None
        installments = self.store.installments(enrollment_id)
        first, rest = installments[0], installments[1:]
        lines = [
            "🧾 Ваш заказ",
            f"Курс: «{course.title}»",
            f"Оплата: {'целиком' if enrollment['plan'] == 'full' else 'по модулям'}",
            f"Сейчас: {fmt(first['amount'])} — {billing.lc(billing.installment_title(course, first))}",
        ]
        if rest:
            how = "автосписание с сохранённой карты, предупредим за день" if enrollment["autopay_consent_at"] \
                else "по ссылке, пришлём перед каждым модулем"
            lines.append(f"Дальше: {len(rest)} × {fmt(rest[0]['amount'])}, раз в {course.interval_days} дн. — {how}")
        contact = student.get("email") or student.get("phone") or "—"
        lines.append(f"Чек придёт: {contact}")
        tg, sid = ctx.tg_id, ctx.school_id
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [self._btn(tg, sid, "✅ Подтвердить и оплатить", "confirm", enrollment_id=enrollment_id)],
            [self._say(tg, sid, "✏️ Изменить", "Хочу изменить заказ")],
        ])
        return "\n".join(lines), markup

    async def confirm(self, ctx: Ctx, enrollment_id: int) -> dict[str, Any]:
        """Студент нажал «Подтвердить и оплатить»: платёж создаётся через тот же слой правил и MCP."""
        assert ctx.student is not None
        enrollment = self.store.enrollment(enrollment_id)
        if enrollment is None or enrollment["student_id"] != ctx.student["id"]:
            return {"error": "Заказ не найден"}
        if enrollment["status"] != "draft":
            return {"error": "Этот заказ уже оплачен или отменён"}
        first = next((i for i in self.store.installments(enrollment_id) if i["seq"] == 1), None)
        if first is None:
            return {"error": "Заказ не найден"}
        self.store.log("student", "confirmed", f"Студент подтвердил заказ кнопкой: {fmt(first['amount'])}",
                       ctx.school_id, ctx.student["id"])
        return await self.desk.execute(ctx, "create_payment", {"amount": amount(first["amount"])})
