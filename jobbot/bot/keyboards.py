"""Кнопки и тексты кнопок."""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

from ..filters import EXCLUDE, INCLUDE, REQUIRED

BTN_FILTERS = "📋 Мои фильтры"
BTN_ADD = "➕ Добавить слова"
BTN_DEL = "➖ Удалить слова"
BTN_PAUSE = "⏸ Пауза"
BTN_RESUME = "▶️ Возобновить"
BTN_RECENT = "🔎 Что нашлось за последние дни"
BTN_HELP = "❓ Помощь"
BTN_ADMIN = "⚙️ Админ"
MENU_TEXTS = {BTN_FILTERS, BTN_ADD, BTN_DEL, BTN_PAUSE, BTN_RESUME, BTN_RECENT, BTN_HELP, BTN_ADMIN}

KIND_NAMES = {
    INCLUDE: "🔍 Искать",
    EXCLUDE: "🚫 Исключить",
    REQUIRED: "📍 Обязательно",
}


def main_menu(paused: bool, is_admin: bool) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_FILTERS), KeyboardButton(text=BTN_ADD)],
        [KeyboardButton(text=BTN_DEL), KeyboardButton(text=BTN_RESUME if paused else BTN_PAUSE)],
        [KeyboardButton(text=BTN_RECENT), KeyboardButton(text=BTN_HELP)],
    ]
    if is_admin:
        rows.append([KeyboardButton(text=BTN_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def inline(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    """inline([[("Текст", "callback_data"), ...], ...])"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])


def link_button(text: str, url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, url=url)]])


def choose_kind() -> InlineKeyboardMarkup:
    return inline([[(KIND_NAMES[k], f"addkind:{k}")] for k in (INCLUDE, EXCLUDE, REQUIRED)])


def admin_menu() -> InlineKeyboardMarkup:
    return inline([
        [("📚 Группы-источники", "adm:sources"), ("➕ Добавить группу", "adm:addsrc")],
        [("👥 Выбрать из моих групп", "adm:mygroups:0")],
        [("🎟 Создать приглашение", "adm:invite"), ("🙋 Пользователи", "adm:users")],
        [("📊 Статистика", "adm:stats")],
    ])
