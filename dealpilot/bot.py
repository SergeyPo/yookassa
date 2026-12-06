"""Telegram-боты: общий бот платформы и свои боты школ.

Общий бот: студент приходит по ссылке школы (t.me/<бот>?start=s<id>), владелец
подключает и ведёт школу, карточки подтверждения приходят ему с кнопками.
Свой бот школы (/bot): тот же агент под именем школы — студент видит только её
курсы. Все боты работают в одном процессе на общей базе, кассе и планировщике.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import timedelta

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.chat_action import ChatActionSender

from . import billing
from .agent import Agent, Reply
from .config import Settings
from .db import Row, Store
from .desk import PaymentDesk
from .guard import Ctx
from .money import fmt, from_amount
from .onboarding import Onboarding, Prompt
from .scheduler import Scheduler
from .widgets import Widgets, extract, program_text

log = logging.getLogger(__name__)

TG_LIMIT = 4000
PARTIAL_WIDGET_RE = re.compile(r"(?:⟦|\[\[)[^⟧\]]*$")


def pay_keyboard(urls: list[str], label: str = "Оплатить") -> InlineKeyboardMarkup | None:
    if not urls:
        return None
    rows = [[InlineKeyboardButton(text=label if i == 0 else f"{label} ({i + 1})", url=u)] for i, u in enumerate(urls)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def approval_keyboard(approval_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"ap:{approval_id}:y"),
        InlineKeyboardButton(text="✖️ Отклонить", callback_data=f"ap:{approval_id}:n"),
    ]])


class LiveMessage:
    """Одно сообщение, которое обновляется по мере работы агента: статус инструмента, затем ответ."""

    MIN_INTERVAL = 0.8

    def __init__(self, bot: Bot, chat_id: int) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message: Message | None = None
        self.shown = ""
        self.last = 0.0

    async def update(self, text: str) -> None:
        text = PARTIAL_WIDGET_RE.sub("", extract(text)[0]).strip()[:TG_LIMIT]
        if not text or text == self.shown:
            return
        if self.message is not None and time.monotonic() - self.last < self.MIN_INTERVAL:
            return
        await self._show(text)

    async def finish(self, text: str, markup: InlineKeyboardMarkup | None, parse_mode: str | None = None) -> None:
        await self._show(text.strip()[:TG_LIMIT] or "…", markup, final=True, parse_mode=parse_mode)

    async def _show(
        self, text: str, markup: InlineKeyboardMarkup | None = None, final: bool = False,
        parse_mode: str | None = None,
    ) -> None:
        try:
            if self.message is None:
                self.message = await self.bot.send_message(self.chat_id, text, reply_markup=markup,
                                                           parse_mode=parse_mode)
            elif text != self.shown or (final and (markup is not None or parse_mode)):
                await self.message.edit_text(text, reply_markup=markup, parse_mode=parse_mode)
            self.shown = text
            self.last = time.monotonic()
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc):
                log.warning("Не удалось обновить сообщение: %s", exc)
        except TelegramAPIError as exc:
            log.warning("Не удалось отправить сообщение: %s", exc)


BOT_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")


class TelegramNotifier:
    def __init__(self, bot: Bot, store: Store) -> None:
        self.bot = bot
        self.store = store
        self.bots: dict[int, Bot] = {}  # свои боты школ: id бота → Bot

    async def _send(self, chat_id: int, text: str, markup: InlineKeyboardMarkup | None = None,
                    bot: Bot | None = None) -> None:
        try:
            await (bot or self.bot).send_message(chat_id, text[:TG_LIMIT], reply_markup=markup)
        except TelegramAPIError as exc:
            log.warning("Не удалось отправить сообщение %s: %s", chat_id, exc)

    async def to_owner(self, school_id: int, text: str, approval_id: int | None = None) -> None:
        school = self.store.school(school_id)
        if not school or not school["owner_tg_id"]:
            log.warning("У школы %s нет владельца — сообщение не отправлено", school_id)
            return
        markup = approval_keyboard(approval_id) if approval_id else None
        prefix = f"🧾 Заявка №{approval_id} на подтверждение\n\n" if approval_id else ""
        await self._send(school["owner_tg_id"], prefix + text, markup)

    async def to_student(self, student_id: int, text: str, url: str | None = None, url_label: str = "Оплатить") -> None:
        student = self.store.student(student_id)
        if student:
            bot = self.bots.get(student.get("bot_id") or 0)  # пишем туда, где студент общается
            await self._send(student["tg_id"], text, pay_keyboard([url] if url else [], url_label), bot)


class App:
    def __init__(
        self, settings: Settings, store: Store, desk: PaymentDesk, agent: Agent, bot: Bot, onboarding: Onboarding,
        fixed_school_id: int | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.desk = desk
        self.agent = agent
        self.bot = bot
        self.onboarding = onboarding
        self.widgets = Widgets(store, desk)
        self.web = None  # JournalWeb, если задан PUBLIC_HOST
        self.scheduler: Scheduler | None = None
        self.bot_username = ""
        # свой бот школы: студенты видят только эту школу, управление — в общем боте
        self.fixed_school_id = fixed_school_id
        self.master: App | None = None
        self.children: dict[int, tuple[App, asyncio.Task]] = {}  # школа → (приложение бота, опрос)

    # --- контексты ---------------------------------------------------------

    def student_ctx(self, school_id: int, student: Row) -> Ctx:
        return Ctx("student", school_id, self.desk.config(school_id), student["tg_id"], student)

    def owner_ctx(self, school: Row) -> Ctx:
        return Ctx("owner", school["id"], self.desk.config(school["id"]), school["owner_tg_id"])

    def school_link(self, school_id: int) -> str:
        school = self.store.school(school_id)
        if school and school.get("bot_username"):
            return f"https://t.me/{school['bot_username']}"
        main = self.master.bot_username if self.master else self.bot_username
        return f"https://t.me/{main}?start=s{school_id}"

    def bind_student(self, tg_id: int, name: str | None, school_id: int) -> Row:
        """Студент пишет этой школе через этого бота: запоминаем, куда слать напоминания."""
        student = self.store.ensure_student(school_id, tg_id, name)
        if self.fixed_school_id:
            self.store.set_student_bot(student["id"], self.bot.id)
        else:
            self.store.set_user(tg_id, name, "student", school_id)
            self.store.set_student_bot(student["id"], 0)
        return student

    # --- события от кассы и планировщика ----------------------------------

    async def deliver(self, ctx: Ctx, live: LiveMessage, reply: Reply, pay_label: str = "Оплатить") -> None:
        """Финальный ответ: текст без меток + кнопки оплаты или виджет + карточка заказа."""
        text, widget = extract(reply.text)
        if self.desk.is_sandbox(ctx.school_id) and pay_label == "Оплатить":
            pay_label = "Оплатить (тест, без денег)"
        extra, markup = None, pay_keyboard(reply.urls, pay_label)
        if markup is None and widget and ctx.role == "student":
            extra, markup = self.widgets.build(ctx, widget)
        if isinstance(markup, ReplyKeyboardMarkup):
            await live.finish(text, None)
            await self._send(ctx.tg_id, "Нажмите кнопку ниже или напишите email.", markup)
        elif extra:
            await live.finish(f"{html.escape(text)}\n\n{extra}", markup, parse_mode="HTML")
        else:
            await live.finish(text, markup)
        if reply.enrollment_id and ctx.role == "student":
            card = self.widgets.order_card(ctx, reply.enrollment_id)
            if card:
                await self._send(ctx.tg_id, card[0], card[1])

    async def _send(self, chat_id: int, text: str, markup=None, parse_mode: str | None = None) -> None:
        try:
            await self.bot.send_message(chat_id, text[:TG_LIMIT], reply_markup=markup, parse_mode=parse_mode)
        except TelegramAPIError as exc:
            log.warning("Не удалось отправить сообщение: %s", exc)

    async def run_agent(self, ctx: Ctx, chat_id: int, text: str) -> None:
        live = LiveMessage(self.bot, chat_id)
        async with ChatActionSender.typing(bot=self.bot, chat_id=chat_id):
            reply = await self.agent.reply(ctx, text, live.update)
        await self.deliver(ctx, live, reply)

    async def student_event(self, school_id: int, student_id: int, event: str, url: str | None) -> None:
        student = self.store.student(student_id)
        if student is None:
            return
        if student.get("bot_id") and not self.fixed_school_id:
            child = next((a for a, _ in self.children.values() if a.bot.id == student["bot_id"]), None)
            if child:
                await child.student_event(school_id, student_id, event, url)
                return
        ctx = self.student_ctx(school_id, student)
        reply = await self.agent.handle_event(ctx, event)
        if url:
            reply.urls = [url] + [u for u in reply.urls if u != url]
        await self.deliver(ctx, LiveMessage(self.bot, student["tg_id"]), reply,
                           "Подтвердить оплату" if url else "Оплатить")

    async def summarize(self, school_id: int, student_id: int) -> str:
        student = self.store.student(student_id)
        if student is None:
            return ""
        return await self.agent.summarize_case(self.student_ctx(school_id, student))

    # --- маршрутизация ------------------------------------------------------

    def owned_school(self, tg_id: int) -> Row | None:
        schools = self.store.schools_of_owner(tg_id)
        if not schools:
            return None
        user = self.store.user(tg_id)
        current = next((sc for sc in schools if user and sc["id"] == user["school_id"]), None)
        return current or schools[0]

    def router(self) -> Router:
        r = Router()
        fixed = self.fixed_school_id

        if fixed:
            @r.message(Command(commands=["claim", "owner", "student", "link", "journal", "weblog", "time", "tick",
                                         "new", "edit", "token", "use", "bot", "cancel", "menu"]))
            async def owner_elsewhere(message: Message) -> None:
                main = self.master.bot_username if self.master else ""
                await message.answer(f"Это бот для студентов школы. Управление школой — в @{main}.")

        @r.message(CommandStart())
        async def start(message: Message, command: CommandObject) -> None:
            tg = message.from_user
            assert tg is not None
            arg = (command.args or "").strip()
            program = re.fullmatch(r"p(\d+)_([a-z0-9-]+)", arg)
            if program and (not fixed or int(program.group(1)) == fixed):
                await self.show_program(message, int(program.group(1)), program.group(2))
                return
            if re.fullmatch(r"xi?[0-9a-f]{24}", arg):
                await self.sandbox_page(message, arg)
                return
            if fixed:
                school = self.store.school(fixed)
                if school:
                    await self.greet_student(tg.id, tg.full_name, school)
                return
            match = re.fullmatch(r"s(\d+)", arg)
            school = self.store.school(int(match.group(1))) if match else None
            if school is None:
                own = self.owned_school(tg.id)
                if own and not arg:
                    self.store.set_user(tg.id, tg.full_name, "owner", own["id"])
                    await message.answer(self.owner_help(own), reply_markup=self.owner_menu(tg.id, own))
                    return
                await self.landing(message.chat.id, tg.id)
                return
            await self.greet_student(tg.id, tg.full_name, school)

        @r.message(Command("claim"))
        async def claim(message: Message) -> None:
            tg = message.from_user
            assert tg is not None
            if not self.settings.demo_mode:
                return
            for school in self.store.schools():
                if self.store.set_school_owner(school["id"], tg.id):
                    self.store.set_user(tg.id, tg.full_name, "owner", school["id"])
                    await message.answer("Вы стали владельцем демо-школы.\n\n" + self.owner_help(self.store.school(school["id"])))
                    return
            await message.answer("Свободных демо-школ нет.")

        @r.message(Command("owner"))
        async def owner_mode(message: Message) -> None:
            assert message.from_user is not None
            own = self.owned_school(message.from_user.id)
            if not own:
                await message.answer("Вы не владелец школы.")
                return
            self.store.set_user(message.from_user.id, message.from_user.full_name, "owner", own["id"])
            await message.answer("Режим владельца.\n\n" + self.owner_help(own),
                                 reply_markup=self.owner_menu(message.from_user.id, own))

        @r.message(Command("student"))
        async def student_mode(message: Message) -> None:
            tg = message.from_user
            assert tg is not None
            own = self.owned_school(tg.id)
            if not own:
                await message.answer("Эта команда — для владельца, чтобы проверить бота глазами студента.")
                return
            self.store.ensure_student(own["id"], tg.id, tg.full_name)
            self.store.set_user(tg.id, tg.full_name, "student", own["id"])
            await message.answer("Режим студента вашей школы. Напишите, например: «Хочу научиться программировать». "
                                 "Вернуться: /owner")

        @r.message(Command("reset"))
        async def reset(message: Message) -> None:
            tg = message.from_user
            assert tg is not None
            user = self.store.user(tg.id)
            school_id = fixed or (user["school_id"] if user else None)
            if school_id:
                self.store.clear_messages(school_id, tg.id)
            await message.answer("Историю диалога очистил.")

        @r.message(Command("link"))
        async def link(message: Message) -> None:
            assert message.from_user is not None
            own = self.owned_school(message.from_user.id)
            if own:
                await message.answer(f"Ссылка для студентов:\n{self.school_link(own['id'])}")

        @r.message(Command("journal"))
        async def journal(message: Message) -> None:
            assert message.from_user is not None
            own = self.owned_school(message.from_user.id)
            if not own:
                return
            rows = list(reversed(self.store.journal(own["id"], limit=15)))
            text = "\n".join(f"{r['ts'][11:16]} [{r['actor']}] {r['text']}" for r in rows) or "Журнал пуст"
            await message.answer("Журнал решений (UTC):\n" + text[-TG_LIMIT + 30:])

        @r.message(Command("weblog"))
        async def weblog(message: Message) -> None:
            assert message.from_user is not None
            own = self.owned_school(message.from_user.id)
            if not own:
                return
            if self.web is None or not self.settings.public_host:
                await message.answer("Веб-журнал не включён (нужен PUBLIC_HOST в .env).")
                return
            await message.answer("Журнал решений в реальном времени (ссылка секретная, не публикуйте):\n"
                                 + self.web.link(self.settings.public_host, own["id"]))

        @r.message(Command("time"))
        async def time_travel(message: Message, command: CommandObject) -> None:
            assert message.from_user is not None
            own = self.owned_school(message.from_user.id)
            if not (own and self.settings.demo_mode):
                return
            m = re.fullmatch(r"\+?(\d{1,3})d", (command.args or "").strip())
            if not m:
                await message.answer("Формат: /time +29d — перемотать часы системы вперёд (демо).")
                return
            now = self.store.shift_clock(timedelta(days=int(m.group(1))))
            self.store.log("owner", "clock", f"Демо: часы перемотаны на +{m.group(1)} дн.", own["id"])
            await message.answer(f"⏩ Часы системы: {billing.local(now)}. Запускаю планировщик…")
            if self.scheduler:
                await self.scheduler.tick()
            await message.answer("Планировщик отработал.")

        @r.message(Command("tick"))
        async def tick(message: Message) -> None:
            assert message.from_user is not None
            if self.owned_school(message.from_user.id) and self.scheduler:
                await self.scheduler.tick()
                await message.answer("Планировщик отработал.")

        @r.message(Command("new"))
        async def new_school(message: Message) -> None:
            assert message.from_user is not None
            await self.begin_onboarding(message.from_user.id)

        @r.message(Command("edit"))
        async def edit_school(message: Message) -> None:
            assert message.from_user is not None
            own = self.owned_school(message.from_user.id)
            if not own:
                await message.answer("Редактировать можно свою школу. Подключить: /new")
                return
            await self.send_prompt(message.chat.id, self.onboarding.start_edit(message.from_user.id, own["id"]))

        @r.message(Command("token"))
        async def attach_token(message: Message) -> None:
            assert message.from_user is not None
            own = self.owned_school(message.from_user.id)
            if not own:
                await message.answer("Сначала подключите школу: /new")
                return
            await message.answer(self.onboarding.start_attach(message.from_user.id, own["id"]))

        @r.callback_query(F.data.startswith("sbx:"))
        async def sandbox_pay(callback: CallbackQuery) -> None:
            tg = callback.from_user
            _, action, object_id = (callback.data or "sbx:no:").split(":")
            pay = self.store.payment(object_id)
            enrollment = self.store.enrollment(pay["enrollment_id"]) if pay and pay["enrollment_id"] else None
            student = self.store.student(enrollment["student_id"]) if enrollment else None
            if not (pay and student and student["tg_id"] == tg.id and self.desk.is_sandbox(pay["school_id"])):
                await callback.answer("Платёж не найден")
                return
            await callback.answer()
            gateway = self.desk.gateway(pay["school_id"])
            done = gateway.mark_paid(object_id) if action == "pay" else gateway.mark_canceled(object_id)
            if isinstance(callback.message, Message):
                note = ("✓ Оплачено (тест)" if action == "pay" else "✖️ Отменено") if done else "Уже обработан"
                try:
                    await callback.message.edit_text(f"{callback.message.text}\n\n{note}", reply_markup=None)
                except TelegramAPIError:
                    pass
            if done and self.scheduler:
                await self.scheduler.tick()  # агент сразу увидит оплату и откроет модуль

        @r.message(Command("bot"))
        async def school_bot(message: Message, command: CommandObject) -> None:
            tg = message.from_user
            assert tg is not None
            own = self.owned_school(tg.id)
            if not own:
                await message.answer("Свой бот подключается к вашей школе. Сначала подключите школу: /new")
                return
            arg = (command.args or "").strip()
            if not arg:
                current = f"Сейчас у школы свой бот: @{own['bot_username']}\nОтключить: /bot off\n\n" \
                    if own.get("bot_username") else ""
                await message.answer(
                    f"{current}Свой бот школы — тот же агент, но под вашим именем и аватаркой: студент видит "
                    "только вашу школу, а оплата, чеки и подтверждения работают как здесь.\n\n"
                    "1. Откройте @BotFather → /newbot, задайте имя и username.\n"
                    "2. Скопируйте токен и пришлите сюда так: /bot 123456:ABC…\n"
                    "Сообщение с токеном я сразу удалю, токен хранится зашифрованным. Управление школой "
                    "остаётся здесь.")
                return
            if arg.lower() == "off":
                await self.stop_school_bot(own["id"])
                self.store.set_school_bot(own["id"], "", "")
                self.desk.forget_gateway(own["id"])
                self.store.log("owner", "school_bot", "Свой бот школы отключён", own["id"])
                await message.answer("Свой бот отключён. Ссылка для студентов снова ведёт в общий бот:\n"
                                     + self.school_link(own["id"]))
                return
            try:
                await message.delete()  # токен бота не должен оставаться в переписке
            except TelegramAPIError:
                pass
            token = arg.split()[0]
            if not BOT_TOKEN_RE.fullmatch(token):
                await self.bot.send_message(tg.id, "Это не похоже на токен бота. Он выглядит так: "
                                                   "123456789:AA… — пришлите /bot и токен целиком.")
                return
            if token == self.settings.telegram_token:
                await self.bot.send_message(tg.id, "Это токен общего бота DealPilot, нужен токен вашего бота.")
                return
            async with ChatActionSender.typing(bot=self.bot, chat_id=tg.id):
                answer = await self.attach_school_bot(own["id"], token)
            await self.bot.send_message(tg.id, answer)

        @r.message(Command("cancel"))
        async def cancel(message: Message) -> None:
            assert message.from_user is not None
            self.onboarding.cancel(message.from_user.id)
            await message.answer("Отменено.")

        @r.message(Command("use"))
        async def use_school(message: Message, command: CommandObject) -> None:
            tg = message.from_user
            assert tg is not None
            schools = self.store.schools_of_owner(tg.id)
            arg = (command.args or "").strip()
            target = next((sc for sc in schools if arg.isdigit() and sc["id"] == int(arg)), None)
            if target is None:
                listing = "\n".join(f"/use {sc['id']} — {sc['name']}" for sc in schools) or "У вас нет школ. /new — подключить"
                await message.answer("Ваши школы:\n" + listing)
                return
            self.store.set_user(tg.id, tg.full_name, "owner", target["id"])
            await message.answer("Переключился.\n\n" + self.owner_help(target))

        @r.callback_query(F.data.startswith("ob:"))
        async def onboarding_buttons(callback: CallbackQuery) -> None:
            tg = callback.from_user
            await callback.answer()
            if isinstance(callback.message, Message):
                await callback.message.edit_reply_markup(reply_markup=None)
            if callback.data == "ob:cancel":
                self.onboarding.cancel(tg.id)
                await self.bot.send_message(tg.id, "Отменено.")
                return
            if callback.data == "ob:resume":
                prompt = self.onboarding.resume(tg.id)
                await self.send_prompt(tg.id, prompt or self.onboarding.start(tg.id))
                return
            if callback.data == "ob:restart":
                await self.send_prompt(tg.id, self.onboarding.start(tg.id))
                return
            if callback.data == "ob:token":
                text = self.onboarding.ask_token(tg.id)
                await self.bot.send_message(tg.id, text or "Нечего подключать — начните заново: /new")
                return
            if callback.data == "ob:sandbox":
                school_id = self.onboarding.launch_sandbox(tg.id, tg.full_name)
                if school_id is None:
                    await self.bot.send_message(tg.id, "Нечего запускать — начните заново: /new")
                    return
                await self.bot.send_message(
                    tg.id, "🧪 Школа запущена в тестовом режиме: агент работает по-настоящему, оплата имитируется "
                    "кнопкой, денег нет. Откройте ссылку для студентов или нажмите /student и пройдите покупку. "
                    "Когда всё устроит — /token, чтобы подключить ЮKassa.\n\n" + self.owner_help(self.store.school(school_id)))
                return
            prompt = self.onboarding.approve_draft(tg.id)
            await self.send_prompt(tg.id, prompt or Prompt("Нечего сохранять — начните заново: /new"))

        @r.callback_query(F.data.startswith("obq:"))
        async def onboarding_answer_button(callback: CallbackQuery) -> None:
            tg = callback.from_user
            await callback.answer()
            _, index, choice = (callback.data or "obq:0:0").split(":")
            state = self.onboarding.state(tg.id)
            if not state or state.get("step") != f"q{index}":
                return  # кнопка от старого вопроса
            value = self.onboarding.button_value(int(index), choice)
            if isinstance(callback.message, Message) and value != "@back":
                label = next((b.text for row in (callback.message.reply_markup.inline_keyboard
                                                 if callback.message.reply_markup else [])
                              for b in row if b.callback_data == callback.data), "")
                try:
                    await callback.message.edit_text(f"{callback.message.text}\n\n✓ {label}"[:TG_LIMIT],
                                                     reply_markup=None)
                except TelegramAPIError:
                    pass
            contact = f"Telegram @{tg.username}" if tg.username else (tg.full_name or "")
            prompt = self.onboarding.answer(tg.id, value, contact)
            if prompt:
                await self.send_prompt(tg.id, prompt)

        @r.callback_query(F.data.startswith("land:"))
        async def landing_buttons(callback: CallbackQuery) -> None:
            tg = callback.from_user
            await callback.answer()
            if callback.data == "land:new":
                await self.begin_onboarding(tg.id)
                return
            if callback.data == "land:menu":
                await self.landing(tg.id, tg.id)
                return
            if callback.data == "land:owner":
                own = self.owned_school(tg.id)
                if own:
                    self.store.set_user(tg.id, tg.full_name, "owner", own["id"])
                    await self.bot.send_message(tg.id, self.owner_help(own), reply_markup=self.owner_menu(tg.id, own))
                return
            school_id = int(callback.data.split(":")[2]) if callback.data.startswith("land:school:") else \
                self.demo_school_id()
            school = self.store.school(school_id) if school_id else None
            if school is None:
                await self.bot.send_message(tg.id, "Демо-школа сейчас недоступна.")
                return
            await self.greet_student(tg.id, tg.full_name, school)

        @r.message(Command("help"))
        async def help_cmd(message: Message) -> None:
            assert message.from_user is not None
            own = None if fixed else self.owned_school(message.from_user.id)
            if own:
                await message.answer(self.owner_help(own), reply_markup=self.owner_menu(message.from_user.id, own))
            else:
                await self.landing(message.chat.id, message.from_user.id)

        @r.message(Command("menu"))
        async def menu_cmd(message: Message) -> None:
            assert message.from_user is not None
            await self.landing(message.chat.id, message.from_user.id)

        @r.callback_query(F.data.startswith("c:"))
        async def choice_button(callback: CallbackQuery) -> None:
            tg = callback.from_user
            data = (callback.data or "c:0")[2:]
            choice = self.store.choice(int(data)) if data.isdigit() else None
            if choice is None or choice["tg_id"] != tg.id:
                await callback.answer("Кнопка устарела")
                return
            school_id = choice["school_id"]
            if choice["action"] == "program":
                await callback.answer()
                course = self.desk.config(school_id).course(choice["payload"].get("course_id", ""))
                if course:
                    await self._send(tg.id, program_text(course))
                return
            await callback.answer()
            if isinstance(callback.message, Message):
                try:
                    await callback.message.edit_text(
                        f"{callback.message.text}\n\n✓ {choice['label']}"[:TG_LIMIT], reply_markup=None
                    )
                except TelegramAPIError:
                    pass
            student = self.bind_student(tg.id, tg.full_name, school_id)
            ctx = self.student_ctx(school_id, student)
            if choice["action"] == "confirm":
                live = LiveMessage(self.bot, tg.id)
                await live.update("⏳ Создаю платёж в ЮKassa…")
                result = await self.widgets.confirm(ctx, int(choice["payload"]["enrollment_id"]))
                url = result.get("confirmation_url")
                if url:
                    try:
                        sum_text = " " + fmt(from_amount(result["amount"]))
                    except (KeyError, ValueError):
                        sum_text = ""
                    label = "Оплатить (тест, без денег)" if self.desk.is_sandbox(school_id) else "Оплатить"
                    await live.finish(f"Ссылка на оплату{sum_text} готова. Доступ откроется сразу после оплаты.",
                                      pay_keyboard([url], label))
                else:
                    await live.finish(result.get("error") or "Не получилось создать платёж, попробуйте ещё раз.", None)
                return
            await self.run_agent(ctx, tg.id, choice["payload"].get("say") or choice["label"])

        @r.message(F.contact)
        async def contact(message: Message) -> None:
            tg = message.from_user
            assert tg is not None and message.contact is not None
            user = self.store.user(tg.id)
            school_id = fixed or (user["school_id"] if user else None)
            if not school_id or message.contact.user_id != tg.id:
                await message.answer("Пришлите, пожалуйста, свой номер — кнопкой ниже или текстом.")
                return
            student = self.bind_student(tg.id, tg.full_name, school_id)
            await self.run_agent(self.student_ctx(school_id, student), message.chat.id,
                                 f"Мой телефон для чека: {message.contact.phone_number}")

        @r.callback_query(F.data.startswith("ap:"))
        async def approval(callback: CallbackQuery) -> None:
            _, approval_id, choice = (callback.data or "ap:0:n").split(":")
            await callback.answer("Выполняю…")
            if isinstance(callback.message, Message):
                await callback.message.edit_reply_markup(reply_markup=None)
            result = await self.desk.decide(int(approval_id), choice == "y", callback.from_user.id)
            if isinstance(callback.message, Message):
                verdict = "✅ Подтверждено" if choice == "y" else "✖️ Отклонено"
                await callback.message.edit_text(f"{callback.message.text}\n\n{verdict}. {result}"[:TG_LIMIT])

        @r.message(F.document)
        async def document(message: Message) -> None:
            tg = message.from_user
            assert tg is not None and message.document is not None
            state = None if fixed else self.onboarding.state(tg.id)
            if not state or state.get("step") not in ("q0", "q1"):
                await message.answer("Файлы я читаю при подключении школы (/new): прайс, программа, оферта. "
                                     "А здесь просто напишите вопрос текстом.")
                return
            doc = message.document
            if (doc.file_size or 0) > 5_000_000:
                await message.answer("Файл больше 5 МБ. Пришлите файл поменьше или ссылку на сайт.")
                return
            data = await self.bot.download(doc)
            contact = f"Telegram @{tg.username}" if tg.username else (tg.full_name or "")
            prompt = self.onboarding.accept_document(tg.id, doc.file_name or "файл", data.read() if data else b"",
                                                     contact)
            if prompt:
                await self.send_prompt(message.chat.id, prompt)

        @r.message(F.text)
        async def text(message: Message) -> None:
            tg = message.from_user
            assert tg is not None and message.text is not None
            if fixed:
                student = self.bind_student(tg.id, tg.full_name, fixed)
                await self.run_agent(self.student_ctx(fixed, student), message.chat.id, message.text)
                return
            onboarding = self.onboarding.state(tg.id)
            if onboarding:
                await self.onboarding_step(message, onboarding["step"])
                return
            user = self.store.user(tg.id)
            if user is None or not user["school_id"]:
                own = self.owned_school(tg.id)
                if own:
                    self.store.set_user(tg.id, tg.full_name, "owner", own["id"])
                    user = self.store.user(tg.id)
                else:
                    await self.landing(message.chat.id, tg.id)
                    return
            assert user is not None
            if user["mode"] == "owner":
                own = self.owned_school(tg.id)
                if not own:
                    await message.answer("Вы не владелец школы.")
                    return
                ctx = self.owner_ctx(own)
            else:
                student = self.store.ensure_student(user["school_id"], tg.id, tg.full_name)
                ctx = self.student_ctx(user["school_id"], student)
            await self.run_agent(ctx, message.chat.id, message.text)

        return r

    async def sandbox_page(self, message: Message, object_id: str) -> None:
        pay = self.store.payment(object_id)
        if pay is None or not self.desk.is_sandbox(pay["school_id"]):
            await message.answer("Платёж не найден.")
            return
        await message.answer(
            f"🧪 Тестовая оплата {fmt(pay['amount'])} — денег не списываем.\n"
            "Так школа проверяет сценарий до подключения ЮKassa. В рабочем режиме здесь откроется страница "
            "оплаты ЮKassa с картой, СБП и другими способами.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Оплатить (тест)", callback_data=f"sbx:pay:{object_id}")],
                [InlineKeyboardButton(text="✖️ Отказаться", callback_data=f"sbx:no:{object_id}")],
            ]),
        )

    def demo_school_id(self) -> int | None:
        value = self.store.get_setting("demo_school_id")
        return int(value) if value else None

    async def landing(self, chat_id: int, tg_id: int) -> None:
        """Экран без ссылки школы: платформа, демо, подключение. Никого не записываем в школу молча."""
        if self.fixed_school_id:
            school = self.store.school(self.fixed_school_id)
            if school:
                await self.greet_student(tg_id, None, school)
            return
        rows = []
        demo = self.demo_school_id()
        if demo and self.store.school(demo):
            rows.append([InlineKeyboardButton(text="🎓 Посмотреть демо-школу", callback_data="land:demo")])
        where = self.onboarding.unfinished(tg_id)
        if where:
            rows.append([InlineKeyboardButton(text=f"▶️ Продолжить подключение школы ({where})",
                                              callback_data="ob:resume")])
        else:
            rows.append([InlineKeyboardButton(text="🏫 Подключить свою школу", callback_data="land:new")])
        own = self.owned_school(tg_id)
        if own:
            rows.append([InlineKeyboardButton(text=f"🛠 Управлять школой «{own['name']}»"[:60],
                                              callback_data="land:owner")])
        user = self.store.user(tg_id)
        if user and user["school_id"] and user["school_id"] != demo and not (own and own["id"] == user["school_id"]):
            school = self.store.school(user["school_id"])
            if school:
                rows.append([InlineKeyboardButton(text=f"↩️ Вернуться в «{school['name']}»"[:60],
                                                  callback_data=f"land:school:{school['id']}")])
        await self._send(
            chat_id,
            "DealPilot — ИИ-агент, который продаёт курсы в чате и сам ведёт оплату по модулям через ЮKassa: "
            "платежи с чеком, автосписания по графику, возвраты по правилам школы.\n\n"
            "Вы студент? Откройте ссылку, которую дала ваша школа.\n"
            "Владелец школы? Подключите её за пару минут — сначала каталог, MCP-токен ЮKassa в конце.",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def greet_student(self, tg_id: int, name: str | None, school: Row) -> None:
        self.bind_student(tg_id, name, school["id"])
        cfg = self.desk.config(school["id"])
        block, markup = self.widgets.courses(cfg, tg_id, school["id"])
        await self._send(
            tg_id,
            f"Здравствуйте! Я ИИ-менеджер школы «{html.escape(cfg.name)}». Расскажу о курсах, помогу "
            f"выбрать, оформить и оплатить — целиком или по модулям.\n\n{block}\n\n"
            "Выберите курс кнопкой или просто напишите, чему хотите научиться.",
            markup, parse_mode="HTML",
        )

    async def show_program(self, message: Message, school_id: int, course_id: str) -> None:
        tg = message.from_user
        assert tg is not None
        school = self.store.school(school_id)
        course = self.desk.config(school_id).course(course_id) if school else None
        if course is None:
            await message.answer("Курс не найден.")
            return
        user = self.store.user(tg.id)
        if self.fixed_school_id or not (user and user["mode"] == "owner"):
            self.bind_student(tg.id, tg.full_name, school_id)
        await message.answer(program_text(course),
                             reply_markup=self.widgets.choose_course_keyboard(tg.id, school_id, course))

    async def send_prompt(self, chat_id: int, prompt: Prompt) -> None:
        """Шаг анкеты: текст с кнопками; если ответы собраны — строим каталог с живым статусом."""
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in prompt.buttons
        ]) if prompt.buttons else None
        if not prompt.build:
            await self._send(chat_id, prompt.text, markup)
            return
        live = LiveMessage(self.bot, chat_id)
        await live.update(prompt.text)
        started = time.monotonic()
        async with ChatActionSender.typing(bot=self.bot, chat_id=chat_id):
            job = asyncio.create_task(self.onboarding.build_draft(chat_id))
            while not job.done():
                await asyncio.wait({job}, timeout=5)
                if not job.done():  # живой счётчик: видно, что работа идёт, а не бот завис
                    seconds = int(time.monotonic() - started)
                    await live.update(f"{prompt.text}\n\n🧠 Модель раскладывает курсы на модули и правила… {seconds} с")
            result = job.result()
        await self.finish_prompt(live, result)

    async def finish_prompt(self, live: LiveMessage, prompt: Prompt) -> None:
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in prompt.buttons
        ]) if prompt.buttons else None
        await live.finish(prompt.text, markup)

    async def begin_onboarding(self, tg_id: int) -> None:
        where = self.onboarding.unfinished(tg_id)
        if where:
            await self._send(tg_id, f"У вас есть незаконченное подключение школы ({where}). Продолжим?",
                             InlineKeyboardMarkup(inline_keyboard=[
                                 [InlineKeyboardButton(text="▶️ Продолжить", callback_data="ob:resume")],
                                 [InlineKeyboardButton(text="↺ Начать заново", callback_data="ob:restart")],
                             ]))
            return
        await self.send_prompt(tg_id, self.onboarding.start(tg_id))

    async def onboarding_step(self, message: Message, step: str) -> None:
        tg = message.from_user
        assert tg is not None and message.text is not None
        if step.startswith("q"):
            contact = f"Telegram @{tg.username}" if tg.username else (tg.full_name or "")
            prompt = self.onboarding.answer(tg.id, message.text, contact)
            if prompt:
                await self.send_prompt(message.chat.id, prompt)
            return
        if step == "building":
            await message.answer("⏳ Ещё собираю каталог, подождите несколько секунд.")
            return
        if step == "launch":
            prompt = self.onboarding.resume(tg.id)
            if prompt:
                await self.send_prompt(message.chat.id, prompt)
            return
        if step == "token":
            try:
                await message.delete()  # токен не должен оставаться в переписке
            except TelegramAPIError:
                pass
            attach = (self.onboarding.state(tg.id) or {}).get("mode") == "attach"
            async with ChatActionSender.typing(bot=self.bot, chat_id=message.chat.id):
                answer, school_id = await self.onboarding.accept_token(tg.id, message.text, tg.full_name)
            if school_id is None:
                await self.bot.send_message(message.chat.id, answer)
                return
            head = "" if attach else "\n\n🎉 Школа подключена, агент уже принимает студентов."
            await self.bot.send_message(
                message.chat.id, f"{answer}{head}\n\n" + self.owner_help(self.store.school(school_id)))
            return
        live = LiveMessage(self.bot, message.chat.id)
        await live.update("⏳ Применяю изменения к каталогу…")
        async with ChatActionSender.typing(bot=self.bot, chat_id=message.chat.id):
            prompt = await self.onboarding.accept_correction(tg.id, message.text)
        await self.finish_prompt(live, prompt)

    # --- свои боты школ -------------------------------------------------------

    async def attach_school_bot(self, school_id: int, token: str) -> str:
        """Проверяет токен в Telegram, сохраняет зашифрованным и сразу запускает бота школы."""
        probe = build_bot(token)
        try:
            me = await probe.get_me()
        except TelegramAPIError:
            return "Telegram не принял токен. Проверьте его в @BotFather и пришлите ещё раз: /bot ТОКЕН"
        finally:
            await probe.session.close()
        other = self.store.school_by_bot(me.username or "")
        if other and other["id"] != school_id:
            return "Этот бот уже подключён к другой школе."
        self.store.set_school_bot(school_id, self.onboarding.tokens.seal(token), me.username or "")
        self.desk.forget_gateway(school_id)
        await self.stop_school_bot(school_id)
        try:
            await self.start_school_bot(school_id)
        except TelegramAPIError as exc:
            log.warning("Не удалось запустить бота школы %s: %s", school_id, exc)
            return "Токен верный, но бот не запустился. Попробуйте ещё раз через минуту."
        self.store.log("owner", "school_bot", f"Подключён свой бот школы @{me.username}", school_id)
        return (f"✅ Бот @{me.username} работает: тот же агент, оплата и чеки, но только ваша школа.\n\n"
                f"Ссылка для студентов теперь: https://t.me/{me.username}\n"
                "Студенты, которые уже пишут в общий бот, продолжат там — их напоминания не потеряются.")

    async def start_school_bot(self, school_id: int) -> None:
        school = self.store.school(school_id)
        if not school or not school.get("bot_token_enc"):
            return
        bot = build_bot(self.onboarding.tokens.open(school["bot_token_enc"]))
        me = await bot.get_me()
        child = App(self.settings, self.store, self.desk, self.agent, bot, self.onboarding, fixed_school_id=school_id)
        child.master = self
        child.scheduler = self.scheduler
        child.bot_username = me.username or ""
        child.widgets.bot_username = child.bot_username
        cfg = self.desk.config(school_id)
        try:
            await bot.set_my_commands([
                BotCommand(command="start", description="Курсы школы"),
                BotCommand(command="reset", description="Начать разговор заново"),
            ])
            await bot.set_my_short_description(
                f"ИИ-менеджер школы «{cfg.name}»: подберёт курс и оформит оплату целиком или по модулям"[:120])
        except TelegramAPIError as exc:
            log.info("Не удалось обновить описание бота школы %s: %s", school_id, exc)
        dp = Dispatcher()
        dp.include_router(child.router())
        task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
        self.children[school_id] = (child, task)
        if isinstance(self.desk.notifier, TelegramNotifier):
            self.desk.notifier.bots[bot.id] = bot
        log.info("Бот школы %s @%s запущен", school_id, child.bot_username)

    async def stop_school_bot(self, school_id: int) -> None:
        entry = self.children.pop(school_id, None)
        if entry is None:
            return
        child, task = entry
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — останавливаем в любом случае
            pass
        if isinstance(self.desk.notifier, TelegramNotifier):
            self.desk.notifier.bots.pop(child.bot.id, None)
        await child.bot.session.close()

    def owner_menu(self, tg_id: int, school: Row) -> InlineKeyboardMarkup:
        """Кнопки под справкой владельца: выйти в главное меню, посмотреть демо, продолжить подключение."""
        rows = []
        demo = self.demo_school_id()
        if demo and demo != school["id"] and self.store.school(demo):
            rows.append([InlineKeyboardButton(text="🎓 Демо-школа глазами студента", callback_data="land:demo")])
        where = self.onboarding.unfinished(tg_id)
        if where:
            rows.append([InlineKeyboardButton(text=f"▶️ Продолжить подключение ({where})", callback_data="ob:resume")])
        rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="land:menu")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def owner_help(self, school: Row | None) -> str:
        if school is None:
            return ""
        mode = ("🧪 Тестовый режим: оплата имитируется, денег нет. Подключить ЮKassa — /token.\n"
                if not school["mcp_token_enc"] else "Режим: рабочий, платежи через MCP ЮKassa.\n")
        if school.get("bot_username"):
            mode += f"Свой бот школы: @{school['bot_username']}\n"
        return (
            f"Школа «{school['name']}».\n{mode}"
            f"Ссылка для студентов: {self.school_link(school['id'])}\n\n"
            "Пишите вопросы обычным текстом: «кто не оплатил?», «сколько собрали за неделю?», «какие чеки не прошли?».\n"
            "Команды: /journal — журнал решений агента, /student — посмотреть глазами студента, "
            "/owner — вернуться, /time +29d — перемотать часы (демо), /link — ссылка для студентов, "
            "/edit — изменить курсы, цены и правила, /weblog — журнал решений в браузере, "
            "/bot — свой бот школы под вашим именем, "
            "/new — подключить ещё одну школу, /use — переключиться между школами."
        )


def build_bot(token: str) -> Bot:
    return Bot(token, default=DefaultBotProperties(parse_mode=None, link_preview_is_disabled=True))


async def run_bot(app: App, scheduler: Scheduler) -> None:
    app.scheduler = scheduler
    me = await app.bot.get_me()
    app.bot_username = me.username or ""
    app.widgets.bot_username = app.bot_username
    app.desk.bot_username = app.bot_username
    await app.bot.set_my_commands([
        BotCommand(command="start", description="Начать: демо-школа или подключение своей"),
        BotCommand(command="new", description="Подключить свою школу"),
        BotCommand(command="owner", description="Режим владельца школы"),
        BotCommand(command="edit", description="Изменить курсы, цены и правила школы"),
        BotCommand(command="token", description="Подключить MCP-токен ЮKassa"),
        BotCommand(command="bot", description="Свой бот школы под её именем"),
        BotCommand(command="student", description="Посмотреть бота глазами студента"),
        BotCommand(command="help", description="Что умеет бот"),
        BotCommand(command="menu", description="Главное меню: демо-школа, свои школы"),
    ])
    dp = Dispatcher()
    dp.include_router(app.router())
    log.info("Бот @%s запущен", app.bot_username)
    for school in app.store.schools():
        if school.get("bot_token_enc"):
            try:
                await app.start_school_bot(school["id"])
            except Exception as exc:  # noqa: BLE001 — сбой одного бота школы не должен ронять платформу
                log.warning("Бот школы %s не запустился: %s", school["id"], exc)
    task = asyncio.create_task(scheduler.run_forever())
    try:
        await dp.start_polling(app.bot)
    finally:
        task.cancel()
        for school_id in list(app.children):
            await app.stop_school_bot(school_id)

