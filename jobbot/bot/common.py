"""Общие части бота: проверка доступа, показ экранов, тексты помощи."""
from __future__ import annotations

import contextlib
import logging
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message, TelegramObject

from ..config import Settings
from ..db import Database, User, now
from ..service import VacancyService
from . import keyboards as kb

log = logging.getLogger(__name__)

MAX_WORDS_PER_LIST = 100
ASSETS = Path(__file__).resolve().parent.parent / "assets"
WELCOME, NEWYEAR = "welcome.jpg", "newyear.jpg"

# Эти кнопки не мешают, если бот ждёт от человека текст: отметки под вакансией, ответ на «Ответили?», язык резюме.
# Любая другая открывает новый экран — значит, писать передумали (см. UserMiddleware)
KEEP_WAITING = ("v:", "f:", "noop", "cv:as:")

# Кнопка «n:…» просит открыть экран новым сообщением, а не вместо текущего (под вакансиями и отчётами)
_as_new: ContextVar[bool] = ContextVar("as_new", default=False)


class UserMiddleware(BaseMiddleware):
    """Добавляет в обработчики `me` — запись пользователя из базы (или None, если он без доступа).
    Админ регистрируется автоматически, код ему не нужен."""

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        db: Database = data["db"]
        settings: Settings = data["settings"]
        service: VacancyService = data["service"]
        tg_user = data.get("event_from_user")
        me: User | None = None
        if tg_user:
            me = await db.get_user(tg_user.id)
            if tg_user.id == settings.admin_id:
                if me is None:
                    await db.add_user(tg_user.id, tg_user.full_name)
                    me = await db.get_user(tg_user.id)
                if (tg_user.username or "") != service.admin_username:
                    service.admin_username = tg_user.username or ""
                    await db.kv_set("admin_username", service.admin_username)
            if me and me.blocked:                    # раньше блокировал бота, а теперь вернулся
                await db.update_user(me.id, blocked=False, paused=False)
                me.blocked = me.paused = False
            if me and now() - me.last_seen > 3600:
                await db.update_user(me.id, last_seen=now())
        data["me"] = me
        token = None
        if isinstance(event, CallbackQuery) and (event.data or "").startswith("n:"):
            event = event.model_copy(update={"data": event.data[2:]})
            token = _as_new.set(True)
        if isinstance(event, CallbackQuery) and data.get("raw_state") and \
                not (event.data or "").startswith(KEEP_WAITING):
            # Иначе следующее обычное сообщение молча попало бы, например, в «Обо мне»
            await data["state"].set_state(None)
            data["raw_state"] = None
        try:
            return await handler(event, data)
        finally:
            if token:
                _as_new.reset(token)


class Registered(Filter):
    def __init__(self, value: bool = True):
        self.value = value

    async def __call__(self, event: TelegramObject, me: User | None = None) -> bool:
        return (me is not None) == self.value


class Expired(Filter):
    """Доступ закончился (срок задаёт админ)."""

    async def __call__(self, event: TelegramObject, service: VacancyService, me: User | None = None) -> bool:
        return me is not None and not service.has_access(me)


class IsAdmin(Filter):
    async def __call__(self, event: TelegramObject, settings: Settings, event_from_user=None) -> bool:
        return event_from_user is not None and event_from_user.id == settings.admin_id


# ---------- показ экранов ----------
async def show(event: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None,
               toast: str | None = None) -> Message | None:
    """Показывает экран: по нажатию кнопки — на месте старого, по сообщению — новым сообщением."""
    if isinstance(event, Message):
        return await event.answer(text, reply_markup=markup)
    with contextlib.suppress(TelegramBadRequest):       # нажатие старше 15 минут — отвечать уже поздно
        await event.answer(toast)
    old = event.message
    if old is None:
        return await event.bot.send_message(event.from_user.id, text, reply_markup=markup)
    if isinstance(old, Message) and old.text and not _as_new.get():
        try:
            edited = await old.edit_text(text, reply_markup=markup)
            return edited if isinstance(edited, Message) else old
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():        # нажали ту же кнопку ещё раз
                return old
            log.info("Не вышло обновить экран (%s) — отправляю новым сообщением", e)
    return await old.answer(text, reply_markup=markup)


async def replace(message: Message | None, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Меняет уже отправленное ботом сообщение; не вышло — присылает новое."""
    if not isinstance(message, Message):
        return
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            await message.answer(text, reply_markup=markup)


async def set_buttons(call: CallbackQuery, markup: InlineKeyboardMarkup | None) -> None:
    """Меняет только кнопки под сообщением."""
    if isinstance(call.message, Message):
        with contextlib.suppress(TelegramBadRequest):
            await call.message.edit_reply_markup(reply_markup=markup)


async def answer_effect(message: Message, text: str, effect: str, markup=None) -> None:
    """Сообщение с эффектом на весь экран. Не поддерживается — просто сообщение."""
    try:
        await message.answer(text, reply_markup=markup, message_effect_id=effect)
    except TelegramBadRequest:
        await message.answer(text, reply_markup=markup)


_file_ids: dict[str, str] = {}


async def answer_picture(message: Message, name: str, caption: str, markup=None) -> None:
    """Картинка с подписью. После первой отправки берём её у Telegram, а не загружаем заново."""
    try:
        sent = await message.answer_photo(_file_ids.get(name) or FSInputFile(ASSETS / name), caption=caption,
                                          reply_markup=markup)
        if isinstance(sent, Message) and sent.photo:
            _file_ids[name] = sent.photo[-1].file_id
    except (TelegramBadRequest, OSError) as e:
        log.warning("Картинка %s не отправилась: %s", name, e)
        _file_ids.pop(name, None)
        await message.answer(caption, reply_markup=markup)


async def typing(message: Message) -> None:
    """Показывает «печатает…», пока AI думает."""
    with contextlib.suppress(Exception):
        await message.bot.send_chat_action(message.chat.id, "typing")


async def refresh_menu(message: Message, me: User, service: VacancyService, db: Database, text: str,
                       effect: str | None = None) -> None:
    """Присылает новые кнопки внизу экрана (и запоминает, какие стоят у человека)."""
    theme = service.theme_for(me)
    version = kb.menu_version(theme)
    await db.update_user(me.id, menu_ver=version)
    me.menu_ver = version
    if effect:
        await answer_effect(message, text, effect, kb.main_menu(theme))
    else:
        await message.answer(text, reply_markup=kb.main_menu(theme))


# ---------- помощь ----------
HELP = """❓ <b>Как пользоваться</b>

<b>1. Скажите, что ищете.</b> Напишите мне обычным сообщением, например:
<i>«Студент, ищу стажировку SOC в Астане или удалённо, от 200к»</i>
Или нажмите «🎯 Мой поиск» и выберите профессию и город кнопками.

<b>2. Получайте вакансии.</b> Я читаю десятки групп и сайтов, убираю повторы и мошенников и присылаю только ваше. Весь список за неделю — «🔎 Вакансии».

<b>3. Откликайтесь.</b> Под вакансией:
✉️ <b>Написать</b> — сразу открывает чат с работодателем
✍️ <b>Составить отклик</b> — AI напишет сообщение о вас
🎤 <b>Интервью</b> — вероятные вопросы и ответы
✅ <b>Откликнулся</b> — запомню и спрошу, ответили ли
⭐️ — в избранное, 👎 — скрыть и больше не присылать похожее"""

HELP_MORE = {
    "few": ("Почему мало вакансий", """📭 <b>Почему мало вакансий</b>

• <b>Узкий поиск.</b> Добавьте соседнюю профессию: «🎯 Мой поиск» → «💼 Кем».
• <b>Один город.</b> Включите ещё «Удалённо»: «📍 Где».
• <b>Высокая зарплата.</b> Вакансии с суммой ниже вашей не приходят. Где сумма не указана — приходят.
• <b>Строгий отбор.</b> «🎯 Мой поиск» → «🔧 Точнее» → «🎚 Точность» → «Больше вакансий».

В «🎯 Мой поиск» всегда видно, сколько вакансий подходит за неделю: меняйте и сразу смотрите на число."""),
    "bad": ("Приходит лишнее", """🎯 <b>Приходит лишнее</b>

• Нажимайте 👎 и причину: я учусь на ваших ответах.
• «🎯 Мой поиск» → «🔧 Точнее» → «🚫 Не показывать»: курьеры, продажи, вахта — одним нажатием.
• Там же «🎚 Точность» → «Только точные».
• Опишите словами, что именно не подходит: <i>«ищу SOC, продажи и техподдержку не предлагать»</i>."""),
    "words": ("Как работают слова", """🔧 <b>Слова вручную</b>

Обычно они не нужны: слова подбираются сами. Но можно точнее:

🔍 <b>Искать</b> — в вакансии есть хотя бы одно из этих слов
🚫 <b>Не показывать</b> — есть хоть одно, и вакансия скрыта
📌 <b>Обязательно</b> — без одного из этих слов вакансия не придёт

• Пишите через запятую: <code>soc, pentest, аналитик</code>
• Формы слова понимаю сам: «стажировка» найдёт и «стажировки»
• <code>аналитик*</code> — любое окончание, <code>"java"</code> — ровно так
• Можно фразы: <code>информационная безопасность</code>"""),
    "scam": ("Как не попасть на мошенников", """⚠️ <b>Как не попасть на мошенников</b>

Подозрительные вакансии я помечаю, но решать всегда вам. Насторожитесь, если:

• обещают много денег без опыта и «работу в телефоне»
• просят оплатить обучение, форму или «страховку»
• просят данные карты, код из SMS или фото удостоверения до собеседования
• предлагают принимать деньги на свою карту — это «дроп», за такое есть уголовная ответственность

Настоящий работодатель никогда не берёт деньги с кандидата."""),
}
