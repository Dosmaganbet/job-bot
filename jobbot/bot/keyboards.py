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
BTN_ADMIN = "🛠 Админ"
BTN_PROFILE = "🧠 Мой профиль"
BTN_SAVED = "⭐ Сохранённые"
BTN_APPLIED = "✅ Мои отклики"
BTN_NOTIFY = "⚙️ Настройки"
OLD_NOTIFY = "🔔 Уведомления"          # старые названия кнопок — у кого меню ещё не обновилось
OLD_ADMIN = "⚙️ Админ"
MENU_TEXTS = {BTN_FILTERS, BTN_ADD, BTN_DEL, BTN_PAUSE, BTN_RESUME, BTN_RECENT, BTN_HELP, BTN_ADMIN,
              BTN_PROFILE, BTN_SAVED, BTN_APPLIED, BTN_NOTIFY, OLD_NOTIFY, OLD_ADMIN}

KIND_NAMES = {
    INCLUDE: "🔍 Искать",
    EXCLUDE: "🚫 Исключить",
    REQUIRED: "📍 Обязательно",
}


def main_menu(paused: bool, is_admin: bool) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_RECENT)],
        [KeyboardButton(text=BTN_PROFILE), KeyboardButton(text=BTN_FILTERS)],
        [KeyboardButton(text=BTN_ADD), KeyboardButton(text=BTN_DEL)],
        [KeyboardButton(text=BTN_SAVED), KeyboardButton(text=BTN_APPLIED)],
        [KeyboardButton(text=BTN_NOTIFY), KeyboardButton(text=BTN_RESUME if paused else BTN_PAUSE)],
        [KeyboardButton(text=BTN_HELP)],
    ]
    if is_admin:
        rows[-1].append(KeyboardButton(text=BTN_ADMIN))
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def inline(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    """inline([[("Текст", "callback_data"), ...], ...])"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])


def link_button(text: str, url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, url=url)]])


def vacancy_kb(link: str | None, chat_id: int, message_id: int, draft: bool = False,
               saved: bool = False, applied: bool = False) -> InlineKeyboardMarkup:
    """Кнопки под вакансией: открыть, черновики отклика, «откликнулся», сохранить, «не то»."""
    ref = f"{chat_id}:{message_id}"
    rows: list[list[InlineKeyboardButton]] = []
    if link:
        rows.append([InlineKeyboardButton(text="🔗 Открыть оригинал", url=link)])
    if draft:
        rows.append([InlineKeyboardButton(text="✍️ Отклик", callback_data=f"v:d:{ref}"),
                     InlineKeyboardButton(text="🇬🇧 English", callback_data=f"v:e:{ref}"),
                     InlineKeyboardButton(text="🎤 Интервью", callback_data=f"v:p:{ref}")])
    second = [InlineKeyboardButton(text="✅ Откликнулся ✔️" if applied else "✅ Откликнулся",
                                   callback_data=f"v:a:{ref}")]
    if saved:
        second.append(InlineKeyboardButton(text="🗑 Убрать", callback_data=f"v:u:{ref}"))
    else:
        second.append(InlineKeyboardButton(text="⭐ Сохранить", callback_data=f"v:s:{ref}"))
        second.append(InlineKeyboardButton(text="👎 Не то", callback_data=f"v:n:{ref}"))
    rows.append(second)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_kb(user, q_from: int, q_to: int, d_hour: int, w_hour: int) -> InlineKeyboardMarkup:
    """⚙️ Настройки: что включено — с галочкой. user — db.User."""
    def mark(on: bool) -> str:
        return "✅" if on else "⬜️"
    from ..salary import fmt_kzt
    money = fmt_kzt(user.min_salary) if user.min_salary else "не задана"
    return inline([
        [(f"{mark(user.quiet)} Тихие часы {q_from:02d}:00–{q_to:02d}:00", "nt:quiet")],
        [(f"{mark(user.digest)} Утренний топ-5 в {d_hour:02d}:00", "nt:digest")],
        [(f"{mark(user.weekly)} Итоги недели (вс, {w_hour:02d}:00)", "nt:weekly")],
        [(f"{mark(user.remind)} Спрашивать «Ответили?» об откликах", "nt:remind")],
        [(f"💰 Зарплата не ниже: {money}", "nt:salary")],
    ])


def followup_kb(chat_id: int, message_id: int, stage: str) -> InlineKeyboardMarkup:
    """Под вопросом «Ответили?» / «Как прошло собеседование?»."""
    ref = f"{chat_id}:{message_id}"
    if stage == "interview":
        return inline([
            [("🎉 Оффер!", f"f:o:{ref}"), ("❌ Отказ", f"f:r:{ref}")],
            [("⏳ Ещё жду ответа", f"f:w:{ref}")],
        ])
    return inline([
        [("🎤 Позвали на собеседование", f"f:i:{ref}")],
        [("❌ Отказ", f"f:r:{ref}"), ("🤷 Не ответили", f"f:s:{ref}")],
        [("⏰ Спросить через 3 дня", f"f:l:{ref}")],
    ])


def weekly_kb(tips: bool, top: bool) -> InlineKeyboardMarkup | None:
    rows = []
    if top:
        rows.append([("🏆 Лучшие за неделю", "wk:top")])
    if tips:
        rows.append([("🧩 Чего мне не хватает? (советы по резюме)", "cv:tips")])
    return inline(rows) if rows else None


def choose_kind() -> InlineKeyboardMarkup:
    return inline([[(KIND_NAMES[k], f"addkind:{k}")] for k in (INCLUDE, EXCLUDE, REQUIRED)])


def admin_menu() -> InlineKeyboardMarkup:
    return inline([
        [("📚 Группы-источники", "adm:sources"), ("➕ Добавить группу", "adm:addsrc")],
        [("👥 Выбрать из моих групп", "adm:mygroups:0")],
        [("🎟 Создать приглашение", "adm:invite"), ("🙋 Пользователи", "adm:users")],
        [("🧭 Новые группы", "adm:suggest"), ("🌐 Сайты", "adm:feeds")],
        [("📊 Статистика", "adm:stats"), ("💾 Копия базы", "adm:backup")],
    ])
