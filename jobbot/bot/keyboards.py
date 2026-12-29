"""Кнопки и тексты кнопок."""
from __future__ import annotations

from urllib.parse import quote

from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from .. import presets as P
from ..db import User
from ..filters import EXCLUDE, INCLUDE, REQUIRED
from ..formatting import Contact
from ..salary import fmt_kzt
from ..theme import OFF, ON, PLAIN, Theme

# ---------- нижнее меню: всего четыре кнопки, остальное — в «🏠 Меню» ----------
BTN_FEED, NY_FEED = "🔎 Вакансии", "🎁 Вакансии"
BTN_SEARCH, NY_SEARCH = "🎯 Мой поиск", "✨ Мой поиск"
BTN_APPLIED, NY_APPLIED = "✅ Мои отклики", "⛄️ Мои отклики"
BTN_MENU, NY_MENU = "🏠 Меню", "🎄 Меню"

# Кнопки прошлых версий: у кого меню внизу ещё не обновилось, они тоже работают
OLD_RECENT = "🔎 Что нашлось за последние дни"
OLD_FILTERS = "📋 Мои фильтры"
OLD_ADD = "➕ Добавить слова"
OLD_DEL = "➖ Удалить слова"
OLD_PAUSE = "⏸ Пауза"
OLD_RESUME = "▶️ Возобновить"
OLD_HELP = "❓ Помощь"
OLD_ADMIN = "🛠 Админ"
OLD_ADMIN2 = "⚙️ Админ"
OLD_PROFILE = "🧠 Мой профиль"
OLD_SAVED = "⭐ Сохранённые"
OLD_NOTIFY = "⚙️ Настройки"
OLD_NOTIFY2 = "🔔 Уведомления"

FEED_TEXTS = {BTN_FEED, NY_FEED, OLD_RECENT}
SEARCH_TEXTS = {BTN_SEARCH, NY_SEARCH, OLD_FILTERS}
APPLIED_TEXTS = {BTN_APPLIED, NY_APPLIED}
HOME_TEXTS = {BTN_MENU, NY_MENU}
MENU_TEXTS = (FEED_TEXTS | SEARCH_TEXTS | APPLIED_TEXTS | HOME_TEXTS |
              {OLD_ADD, OLD_DEL, OLD_PAUSE, OLD_RESUME, OLD_HELP, OLD_ADMIN, OLD_ADMIN2, OLD_PROFILE, OLD_SAVED,
               OLD_NOTIFY, OLD_NOTIFY2})

KIND_NAMES = {INCLUDE: "🔍 Искать", EXCLUDE: "🚫 Не показывать", REQUIRED: "📌 Обязательно"}

BLUE, GREEN, RED = "primary", "success", "danger"     # цвета кнопок


def menu_version(theme: Theme) -> str:
    """Меняется, когда меняются кнопки внизу, — тогда бот присылает их заново."""
    return "4ny" if theme.ny else "4"


def main_menu(theme: Theme = PLAIN) -> ReplyKeyboardMarkup:
    texts = ((NY_FEED, NY_SEARCH, NY_APPLIED, NY_MENU) if theme.ny else (BTN_FEED, BTN_SEARCH, BTN_APPLIED, BTN_MENU))
    a, b, c, d = (KeyboardButton(text=t) for t in texts)
    return ReplyKeyboardMarkup(keyboard=[[a, b], [c, d]], resize_keyboard=True, is_persistent=True,
                               input_field_placeholder="Напишите, какую работу ищете")


def btn(text: str, data: str, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data, style=style)


def url_btn(text: str, url: str, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, url=url, style=style)


def markup(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def inline(rows: list[list[tuple[str, str] | InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    """inline([[("Текст", "callback_data"), ...], ...])"""
    return markup([[x if isinstance(x, InlineKeyboardButton) else btn(*x) for x in row] for row in rows])


def grid(buttons: list[InlineKeyboardButton], width: int = 2) -> list[list[InlineKeyboardButton]]:
    return [buttons[i:i + width] for i in range(0, len(buttons), width)]


def pager(page: int, pages: int, prefix: str) -> list[InlineKeyboardButton]:
    """‹ 2 из 5 › — листание; prefix + номер страницы."""
    if pages <= 1:
        return []
    return [btn("‹", f"{prefix}{(page - 1) % pages}"), btn(f"{page + 1} из {pages}", "noop"),
            btn("›", f"{prefix}{(page + 1) % pages}")]


HOME = btn("‹ Меню", "go:home")


def link_button(text: str, url: str) -> InlineKeyboardMarkup:
    return markup([[url_btn(text, url)]])


def without_links(old) -> InlineKeyboardMarkup | None:
    """Те же кнопки, но без ссылок (если Telegram не принял адрес)."""
    if not isinstance(old, InlineKeyboardMarkup):
        return old
    return markup([[b for b in row if not b.url] for row in old.inline_keyboard])


def mark(on: bool) -> str:
    return "✅ " if on else ""


# ---------- главный экран ----------
def home_kb(user: User, is_admin: bool, theme: Theme, fresh: int) -> InlineKeyboardMarkup:
    rows = [[btn(f"👀 Смотреть вакансии · {fresh}" if fresh else "👀 Смотреть вакансии", "b:l:auto:0", BLUE)],
            [btn("🎯 Мой поиск", "s:home"), btn("⭐️ Избранное", "b:l:saved:0")],
            [btn("🙋 Обо мне", "go:about"), btn("⚙️ Настройки", "go:settings")],
            [btn("▶️ Включить поиск", "go:pause", GREEN) if user.paused else btn("⏸ Пауза", "go:pause"),
             btn("❓ Помощь", "go:help")]]            # «Мои отклики» всегда есть внизу
    if theme.ny:
        rows.append([btn("🎄 Новый год", "ny:home")])
    if is_admin:
        rows.append([btn("🚀 Отклики", "otk:home"), btn("🛠 Управление ботом", "adm:home")])
    return markup(rows)


# ---------- карточка вакансии ----------
def contact_button(c: Contact | None, draft: str = "") -> InlineKeyboardButton | None:
    """Кнопка «написать работодателю». draft — готовый текст отклика: он сразу подставится в чат."""
    if c is None:
        return None
    if c.kind == "telegram":
        url = f"https://t.me/{c.value}" + (f"?text={quote(draft)}" if draft else "")
        return url_btn(f"✉️ Написать {c.label}"[:40], url, GREEN)
    if c.kind == "link":
        return url_btn("📝 Откликнуться на сайте", c.value, GREEN)
    return InlineKeyboardButton(text=f"📋 {c.label}"[:40], copy_text=CopyTextButton(text=c.value[:256]))


def apply_button(ref: str, applied: bool) -> InlineKeyboardButton:
    return btn("✅ Вы откликнулись" if applied else "✅ Откликнулся", f"v:a:{ref}", GREEN if applied else None)


def save_button(ref: str, saved: bool) -> InlineKeyboardButton:
    return btn("⭐️ Сохранено", f"v:u:{ref}", BLUE) if saved else btn("⭐️", f"v:s:{ref}")


def vacancy_kb(link: str | None, chat_id: int, message_id: int, draft: bool = False, saved: bool = False,
               applied: bool = False, contact: Contact | None = None,
               nav: list[InlineKeyboardButton] | None = None, send: bool = False) -> InlineKeyboardMarkup:
    """Кнопки под вакансией: написать, открыть, AI-помощь, отметки; nav — листание списка.
    send — «🚀 Откликнуться» (бот напишет сам), только у владельца."""
    ref = f"{chat_id}:{message_id}"
    top = [b for b in (contact_button(contact),
                       url_btn("🔗 Оригинал", link) if link and not (contact and contact.value == link) else None) if b]
    rows = [[btn("🚀 Откликнуться", f"otk:new:{ref}", BLUE)] if send else [], top]
    if draft:
        rows.append([btn("✍️ Составить отклик", f"v:d:{ref}"), btn("🎤 Интервью", f"v:p:{ref}")])
    rows.append([apply_button(ref, applied), save_button(ref, saved), btn("👎", f"v:n:{ref}")])
    if nav:
        rows.append(nav)
    return markup(rows)


DISLIKE_REASONS = {"job": ("💼 Не та работа", "не та работа"), "city": ("📍 Не тот город", "не тот город"),
                   "pay": ("💰 Мало платят", "мало платят"), "exp": ("🎓 Нужен опыт", "требуют слишком много опыта")}


def dislike_kb(ref: str, words: list[str]) -> InlineKeyboardMarkup:
    """После «👎»: что не так. words — слова из названия, которые можно сразу исключить (если нет AI)."""
    rows = [[btn(label, f"v:r{key}:{ref}") for key, (label, _) in pair]
            for pair in (list(DISLIKE_REASONS.items())[:2], list(DISLIKE_REASONS.items())[2:])]
    if words:
        rows = [[btn(f"🚫 {w}", f"v:x{i}:{ref}") for i, w in enumerate(words)]]
    rows.append([btn("↩️ Вернуть вакансию", f"v:b:{ref}")])
    return markup(rows)


def draft_kb(ref: str, lang: str, contact: Contact | None, text: str) -> InlineKeyboardMarkup:
    """Под черновиком отклика: отправить, другой вариант, другой язык."""
    other = btn("🌐 Как в вакансии", f"v:d:{ref}") if lang == "en" else btn("🇬🇧 На английском", f"v:e:{ref}")
    return markup([[b] if (b := contact_button(contact, text)) else [],
                   [btn("🔁 Другой вариант", f"v:{'e' if lang == 'en' else 'd'}:{ref}"), other],
                   [btn("✅ Отправил, отметить", f"v:a:{ref}")]])


# ---------- выбор кнопками (первая настройка и «Мой поиск») ----------
def jobs_rows(selected: list[str], page: int, prefix: str) -> list[list[InlineKeyboardButton]]:
    """Список профессий. prefix: «w» — первая настройка, «s» — «Мой поиск»."""
    pages = (len(P.JOBS) + P.JOBS_PER_PAGE - 1) // P.JOBS_PER_PAGE
    page %= pages
    chunk = P.JOBS[page * P.JOBS_PER_PAGE:(page + 1) * P.JOBS_PER_PAGE]
    rows = grid([btn(f"✅ {j.name}" if j.id in selected else j.label, f"{prefix}:j:{j.id}:{page}",
                     GREEN if j.id in selected else None) for j in chunk])
    other = "Другие профессии ›" if page == 0 else "‹ Назад к первым"
    return rows + [[btn(other, f"{prefix}:jp:{(page + 1) % pages}")]]


CITY_SHORT = 6


def cities_rows(selected: list[str], full: bool, prefix: str) -> list[list[InlineKeyboardButton]]:
    def city(c) -> InlineKeyboardButton:
        on = c.id in selected
        return btn(f"{mark(on)}{c.name}", f"{prefix}:c:{c.id}:{int(full)}", GREEN if on else None)
    remote_on = P.REMOTE in selected
    rows = [[btn(("✅ " if remote_on else "🌍 ") + "Удалённо", f"{prefix}:c:{P.REMOTE}:{int(full)}",
                 GREEN if remote_on else None),
             btn(("✅ " if not selected else "🇰🇿 ") + "Где угодно", f"{prefix}:c:any:{int(full)}",
                 GREEN if not selected else None)]]
    rows += grid([city(c) for c in (P.PICK_CITIES if full else P.PICK_CITIES[:CITY_SHORT])])
    rows.append([btn("Меньше городов ‹" if full else "Другие города ›", f"{prefix}:cp:{int(not full)}")])
    return rows


def levels_rows(selected: str, prefix: str) -> list[list[InlineKeyboardButton]]:
    rows = [[btn(f"{mark(lv.id == selected)}{lv.label}", f"{prefix}:l:{lv.id}",
                 GREEN if lv.id == selected else None)] for lv in P.LEVELS]
    return rows + [[btn(f"{mark(not selected and prefix == 's')}Не важно", f"{prefix}:l:any")]]


def salary_rows(selected: int | None, prefix: str) -> list[list[InlineKeyboardButton]]:
    def b(v: int) -> InlineKeyboardButton:
        on = v == selected
        return btn(mark(on) + (f"от {fmt_kzt(v)}" if v else "Не важно"), f"{prefix}:m:{v}", GREEN if on else None)
    return grid([b(v) for v in P.SALARIES]) + [[btn("✏️ Своя сумма", f"{prefix}:m:own")]]


# ---------- «Мой поиск» ----------
def search_kb(ai_on: bool) -> InlineKeyboardMarkup:
    text = "✨ Описать словами или голосом" if ai_on else "✨ Описать одним сообщением"
    return markup([
        [btn(text, "s:text", BLUE)],
        [btn("💼 Кем", "s:jobs"), btn("📍 Где", "s:where")],
        [btn("🎓 Опыт", "s:level"), btn("💰 Зарплата", "s:pay")],
        [btn("🔧 Точнее: лишнее, точность, слова", "s:more")],
        [btn("👀 Что находится", "b:l:auto:0"), HOME],
    ])


def more_kb(ai_on: bool, words: int) -> InlineKeyboardMarkup:
    """Тонкая настройка: большинству не нужна, поэтому убрана с главного экрана поиска."""
    return markup([[btn("🚫 Не показывать", "s:hide")], [btn("🎚 Точность", "s:fit")] if ai_on else [],
                   [btn(f"🔤 Все слова · {words}", "s:words")], [btn("‹ Мой поиск", "s:home")]])


FITS = (("🌊 Больше вакансий", 3), ("⚖️ Обычная", 0), ("🎯 Только точные", 7), ("🔤 Без AI, по словам", -1))
BACK_SEARCH = btn("‹ Готово", "s:home", BLUE)


def fit_kb(selected: int) -> InlineKeyboardMarkup:
    return markup([[btn(f"{mark(v == selected)}{label}", f"s:f:{v}", GREEN if v == selected else None)]
                   for label, v in FITS] + [[BACK_SEARCH]])


def hides_kb(exclude: list[str]) -> InlineKeyboardMarkup:
    buttons = []
    for h in P.HIDES:
        on = P.hide_selected(h, exclude)
        buttons.append(btn(f"🚫 {h.label.split(' ', 1)[1]}" if on else h.label, f"s:x:{h.id}", RED if on else None))
    return markup(grid(buttons) + [[btn("✏️ Своё слово", f"s:add:{EXCLUDE}")], [BACK_SEARCH]])


def words_kb() -> InlineKeyboardMarkup:
    rows = [[btn(f"➕ {KIND_NAMES[k].split(' ', 1)[1]}", f"s:add:{k}"), btn("➖ Убрать", f"s:del:{k}:0")]
            for k in (INCLUDE, EXCLUDE, REQUIRED)]
    return markup(rows + [[BACK_SEARCH]])


# ---------- настройки ----------
DELIVERY = {"now": ("⚡️ Сразу", "сразу, как выходят"), "twice": ("🗞 Два раза в день", "в 10:00 и 18:00"),
            "daily": ("🌅 Раз в день", "в 9:00 утра")}
QUIET_CHOICES = ((22, 7), (22, 8), (23, 7), (23, 8), (23, 9), (0, 8), (0, 9), (1, 10))


def settings_kb(user: User, quiet: tuple[int, int], theme: Theme, owner: bool = False) -> InlineKeyboardMarkup:
    night = f"{quiet[0]:02d}:00–{quiet[1]:02d}:00" if user.quiet else "выкл"
    return markup([
        [btn(f"🔔 Присылать: {DELIVERY.get(user.delivery, DELIVERY['now'])[0].split(' ', 1)[1].lower()}", "nt:when")],
        [btn(f"🌙 Не беспокоить: {night}", "nt:night")],
        [btn("📊 Отчёты и оформление", "nt:more")],
        [btn("🚀 Отклики", "otk:home"), btn("📎 Моё резюме", "cv:home")] if owner else [],
        [HOME],
    ])


def reports_kb(user: User, theme: Theme) -> InlineKeyboardMarkup:
    def flag(text: str, name: str) -> list[InlineKeyboardButton]:
        return [btn(("✅ " if getattr(user, name) else "▫️ ") + text, f"nt:{name}")]
    return markup([flag("Утренний топ-5", "digest"), flag("Итоги недели", "weekly"), flag("Спрашивать об ответе", "remind"),
                   [btn(f"🎄 Новогодний режим: {'включён' if theme.ny else 'выключен'}", "nt:theme", GREEN if theme.ny else None)],
                   [btn("‹ Настройки", "go:settings")]])


def delivery_kb(selected: str) -> InlineKeyboardMarkup:
    return markup([[btn(f"{mark(k == selected)}{label} — {about}", f"nt:w:{k}", GREEN if k == selected else None)]
                   for k, (label, about) in DELIVERY.items()] + [[btn("‹ Настройки", "go:settings")]])


def night_kb(on: bool, quiet: tuple[int, int]) -> InlineKeyboardMarkup:
    buttons = [btn(f"{mark(on and q == quiet)}{q[0]:02d}:00–{q[1]:02d}:00", f"nt:q:{q[0]}:{q[1]}",
                   GREEN if on and q == quiet else None) for q in QUIET_CHOICES]
    return markup(grid(buttons) + [[btn(f"{mark(not on)}Присылать и ночью", "nt:q:off", GREEN if not on else None)],
                                   [btn("‹ Настройки", "go:settings")]])


def followup_kb(chat_id: int, message_id: int, stage: str) -> InlineKeyboardMarkup:
    """Под вопросом «Ответили?» / «Как прошло собеседование?»."""
    ref = f"{chat_id}:{message_id}"
    if stage == "interview":
        return inline([
            [btn("🎉 Оффер!", f"f:o:{ref}", GREEN), ("❌ Отказ", f"f:r:{ref}")],
            [("⏳ Ещё жду ответа", f"f:w:{ref}")],
        ])
    return inline([
        [btn("🎤 Позвали на собеседование", f"f:i:{ref}", GREEN)],
        [("❌ Отказ", f"f:r:{ref}"), ("🤷 Не ответили", f"f:s:{ref}")],
        [("⏰ Спросить через 3 дня", f"f:l:{ref}")],
    ])


def weekly_kb(tips: bool, top: bool) -> InlineKeyboardMarkup | None:
    rows = []
    if top:
        rows.append([("🏆 Лучшие за неделю", "n:b:l:top:0")])
    if tips:
        rows.append([("🧩 Чего мне не хватает?", "cv:tips")])
    return inline(rows) if rows else None


# ---------- новогодний режим ----------
def theme_rows(choice: str, prefix: str) -> list[list[InlineKeyboardButton]]:
    return [[btn(f"{mark(choice == v)}{label}", f"{prefix}{v}", GREEN if choice == v else None)
             for label, v in (("🎄 Включить", ON), ("🚫 Выключить", OFF))]]
