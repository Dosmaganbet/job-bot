"""Общие части бота: проверка доступа и тексты."""
from __future__ import annotations

from html import escape
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.filters import Filter
from aiogram.types import TelegramObject

from ..config import Settings
from ..db import Database, User
from ..filters import EXCLUDE, INCLUDE, KINDS, REQUIRED, UserFilter
from .keyboards import KIND_NAMES

MAX_WORDS_PER_LIST = 100


class UserMiddleware(BaseMiddleware):
    """Добавляет в обработчики `me` — запись пользователя из базы (или None, если он без доступа).
    Админ регистрируется автоматически, код ему не нужен."""

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        db: Database = data["db"]
        settings: Settings = data["settings"]
        tg_user = data.get("event_from_user")
        me: User | None = None
        if tg_user:
            me = await db.get_user(tg_user.id)
            if me is None and tg_user.id == settings.admin_id:
                await db.add_user(tg_user.id, tg_user.full_name)
                me = await db.get_user(tg_user.id)
        data["me"] = me
        return await handler(event, data)


class Registered(Filter):
    def __init__(self, value: bool = True):
        self.value = value

    async def __call__(self, event: TelegramObject, me: User | None = None) -> bool:
        return (me is not None) == self.value


class IsAdmin(Filter):
    async def __call__(self, event: TelegramObject, settings: Settings, event_from_user=None) -> bool:
        return event_from_user is not None and event_from_user.id == settings.admin_id


HELP = """<b>Как работает бот</b>
Я читаю группы с вакансиями и сразу присылаю только то, что подходит вам.

<b>🧠 Мой профиль</b> (если в боте включён AI)
Опишите обычными словами, кого ищете, — я сам подберу слова, а AI будет проверять каждую вакансию:
ставить оценку 0–10, писать суть одной строкой и предупреждать о мошенничестве.
«О себе» нужно для кнопки «✍️ Отклик»: AI напишет черновик сообщения работодателю.

<b>Три списка слов</b>
🔍 <b>Искать</b> — вакансия подходит, если есть хотя бы одно из этих слов.
🚫 <b>Исключить</b> — если есть хоть одно из этих слов, вакансия не присылается.
📍 <b>Обязательно</b> — необязательный список: если он заполнен, в вакансии должно быть хотя бы одно из этих слов (город, формат работы).

<b>Как писать слова</b>
• Через запятую: <code>SOC, pentest, кибербезопасность</code>
• Формы слова я понимаю сам: <code>стажировка</code> найдёт «стажировки», <code>Астана</code> — «Астанада», <code>developer</code> — «developers».
• Слово ищется целиком: <code>soc</code> не найдётся внутри «social».
• Звёздочка — любое продолжение: <code>аналитик*</code> найдёт и «аналитиками».
• В кавычках — ровно так, как написано: <code>"java"</code>
• Можно фразы: <code>информационная безопасность</code>
• Большие/маленькие буквы не важны, ё = е. Казахские слова тоже работают.

<b>Кнопки под вакансией</b>
🔗 Открыть оригинал · ✍️ Отклик — черновик ответа · 🇬🇧 English — то же на английском
🎤 Интервью — подготовка к собеседованию: 5 вероятных вопросов и короткие ответы на простом английском
✅ Откликнулся — отметка «я уже написал»; через 6 дней спрошу, ответили ли
⭐ Сохранить · 👎 Не то — так я учусь, что вам не подходит

<b>Меню</b>
🔎 Что нашлось — подходящие вакансии за последние дни, которые вы ещё не видели
⭐ Сохранённые — вакансии, которые вы сохранили
✅ Мои отклики — куда вы откликнулись, что ответили, и воронка: отклики → ответы → собеседования
⚙️ Настройки — тихие часы ночью, утренний топ-5, итоги недели (вс), «Ответили?», зарплата не ниже X ₸
🧠 Мой профиль → 🧩 Советы по резюме — чего не хватает в «О себе» по сравнению с вакансиями
⏸ Пауза — временно не присылать вакансии

Вакансии-картинки (баннеры) я тоже читаю: текст с картинки распознаёт AI.
Кроме Telegram-групп читаю сайты удалённой работы (🌐 в заголовке) — только вакансии, доступные из Казахстана.
Одна и та же вакансия из разных групп приходит один раз, даже если её чуть-чуть переписали.
Кнопка «Открыть оригинал» в закрытых группах сработает, только если вы сами участник этой группы. Текст вакансии виден всегда."""


def format_filter(flt: UserFilter) -> str:
    lines = []
    for kind in KINDS:
        words = getattr(flt, kind)
        shown = ", ".join(f"<code>{escape(w)}</code>" for w in words) if words else "—"
        lines.append(f"{KIND_NAMES[kind]}: {shown}")
    if not flt.include:
        lines.append("\n❗ Список «Искать» пуст — пока я ничего не буду присылать.")
    return "\n".join(lines)


__all__ = ["UserMiddleware", "Registered", "IsAdmin", "HELP", "format_filter",
           "INCLUDE", "EXCLUDE", "REQUIRED", "MAX_WORDS_PER_LIST"]
