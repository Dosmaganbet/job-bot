"""«🔎 Вакансии»: список и карточки с листанием, кнопки под вакансией, отклики и подготовка к интервью."""
from __future__ import annotations

import logging
import time
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..ai import AIUnavailable
from ..db import Database, StoredMessage, User, now
from ..filters import EXCLUDE, clean_words
from ..formatting import find_contact
from ..service import FEED_DAYS, FeedItem, VacancyService, plural
from ..theme import EFFECT_FIRE, EFFECT_PARTY, day_word
from . import keyboards as kb
from .common import Registered, answer_effect, replace, set_buttons, show, typing

log = logging.getLogger(__name__)

router = Router(name="feed")
router.message.filter(Registered(True))
router.callback_query.filter(Registered(True))

PER_PAGE = 8
TABS = (("new", "🆕 Новые"), ("top", "🏆 Лучшие"), ("date", "🕒 Свежие"))
TITLES = {"new": "🆕 Новые вакансии", "top": "🏆 Лучшие вакансии", "date": "🕒 Свежие вакансии",
          "saved": "⭐️ Избранное", "pack": "📬 Подборка"}
MODES = set(TITLES)
GONE = "Этой вакансии уже нет в базе: старые удаляются через 30 дней."
AI_BUSY = "AI сейчас перегружен 😕 Попробуйте через пару минут."
AI_OFF_TEXT = "AI в этом боте не подключён, поэтому эта кнопка недоступна."
AI_PER_DAY = 20
_ai_used: dict[int, tuple[str, int]] = {}


class About(StatesGroup):
    waiting = State()     # человек пишет о себе


ABOUT_ASK = ("🙋 <b>Пара слов о вас</b>\n\nНужно один раз, чтобы отклики были про вас: учёба, навыки, опыт, языки. "
             "Только правда — я ничего не придумываю.\n\nНапример:\n<i>«3 курс, кибербезопасность. Знаю Linux, сети, "
             "основы Python, работал со Splunk на занятиях. Русский, казахский, английский B1»</i>")


# ---------- список ----------
def tab_rows(mode: str, counts: dict[str, int]) -> list:
    tabs = [kb.btn(label + (f" {counts[m]}" if m == "new" and counts[m] else ""),
                   f"b:l:{m}:0", kb.BLUE if m == mode else None) for m, label in TABS if counts[m]]
    return tabs if len(tabs) > 1 else []


async def empty_view(service: VacancyService, me: User, mode: str) -> tuple[str, InlineKeyboardMarkup]:
    """Пусто — объясняем почему и сразу даём кнопку, что сделать."""
    if mode == "saved":
        return ("⭐️ <b>Избранное</b>\n\nПока пусто. Нажмите ⭐️ под вакансией — она будет здесь, даже когда "
                "остальные удалятся через 30 дней.",
                kb.markup([[kb.btn("👀 Смотреть вакансии", "b:l:auto:0", kb.BLUE)], [kb.HOME]]))
    flt = await service.db.get_filter(me.id)
    if flt.is_empty():
        return ("🔎 <b>Вакансии</b>\n\nСкажите, кем хотите работать, — и здесь появятся вакансии. Это три коротких вопроса.",
                kb.markup([[kb.btn("🚀 Настроить поиск", "w:start", kb.BLUE)], [kb.HOME]]))
    n = len(await service.matching(flt))
    rows = [[kb.btn("🎯 Изменить поиск", "s:home", kb.BLUE)],
            [kb.btn("🔄 Проверить снова", "b:l:fresh:0"), kb.HOME]]
    if n:
        why = [x for x in ("AI посчитал их неподходящими" if me.profile else "",
                           "зарплата ниже вашей" if me.min_salary else "", "вы их скрыли") if x]
        text = (f"По словам нашлось <b>{n} {plural(n)}</b>, но до вас они не дошли: {' или '.join(why)}.\n\n"
                "Хотите видеть больше — «🎚 Точность» → «Больше вакансий».")
        rows.insert(0, [kb.btn("🎚 Точность", "s:fit")] if service.ai_on else [])
    else:
        text = (f"За {FEED_DAYS} {day_word(FEED_DAYS)} ничего не подошло. Как только появится — сразу пришлю.\n\n"
                "Чтобы находилось больше, добавьте профессию, город или «Удалённо».")
    return "🔎 <b>Вакансии</b>\n\n" + text, kb.markup(rows)


async def list_view(service: VacancyService, me: User, mode: str, page: int,
                    fresh: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    feed = await service.feed(me.id, "date" if mode == "auto" else mode, fresh)
    counts = {m: len(feed.view(m)) for m, _ in TABS}
    if mode == "auto":
        mode = "new" if counts["new"] else "top" if any(i.score is not None for i in feed.items) else "date"
    items = feed.view(mode)
    if not items:
        if mode in ("new", "top") and counts["date"]:
            return await list_view(service, me, "date", 0)
        return await empty_view(service, me, mode)
    theme = service.theme_for(me)
    pages = (len(items) + PER_PAGE - 1) // PER_PAGE
    page = max(0, min(page, pages - 1))
    chunk = items[page * PER_PAGE:(page + 1) * PER_PAGE]
    lines = [f"{theme.garland}<b>{TITLES[mode]}</b> · {len(items)}", ""]
    for n, it in enumerate(chunk, page * PER_PAGE + 1):
        marks = "✅ " if await service.db.is_applied(me.id, it.chat_id, it.message_id) else ""
        if mode != "saved" and await service.db.is_saved(me.id, it.chat_id, it.message_id):
            marks += "⭐️ "
        points = f"{theme.score_icon}{it.score} · " if it.score is not None else ""
        lines += [f"{n}. {marks}{points}{it.brief.short(it.link)}", ""]
    lines += ["👇 Нажмите номер, чтобы открыть вакансию"]
    numbers = [kb.btn(str(n), f"b:o:{mode}:{n - 1}")
               for n in range(page * PER_PAGE + 1, page * PER_PAGE + len(chunk) + 1)]
    per_row = len(numbers) if len(numbers) <= 5 else (len(numbers) + 1) // 2
    rows = kb.grid(numbers, per_row) + [kb.pager(page, pages, f"b:l:{mode}:")]
    if mode in counts:
        rows.append(tab_rows(mode, counts))
        rows.append([kb.btn("🔄 Обновить", "b:l:fresh:0"), kb.HOME])
    else:
        rows.append([kb.btn("🔎 Все вакансии", "b:l:auto:0"), kb.HOME])
    await service.mark_seen(me.id, chunk)
    return "\n".join(lines), kb.markup(rows)


async def open_list(event: Message | CallbackQuery, me: User, service: VacancyService, mode: str = "auto",
                    page: int = 0) -> None:
    # «Обновить» или открыли список заново, а с прошлого раза пришло новое. При листании список не меняем
    fresh = mode == "fresh" or mode == "auto" and service.feed_outdated(me.id)
    mode = "auto" if mode not in MODES else mode
    if mode not in ("saved", "pack") and service.ai_on and me.profile and (fresh or not service.feed_ready(me.id)):
        wait = await show(event, "🔎 <b>Подбираю вакансии…</b>\n\nAI читает каждую и сравнивает с вашим запросом. "
                                 "Обычно меньше минуты.")
        text, markup = await list_view(service, me, mode, page, fresh)
        return await replace(wait, text, markup)
    text, markup = await list_view(service, me, mode, page, fresh)
    await show(event, text, markup)


@router.message(Command("jobs"))
@router.message(F.text.in_(kb.FEED_TEXTS))
async def feed_text(message: Message, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    await open_list(message, me, service)


@router.message(F.text == kb.OLD_SAVED)
async def saved_text(message: Message, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    await open_list(message, me, service, "saved")


@router.callback_query(F.data.startswith("b:l:"))
async def feed_list(call: CallbackQuery, me: User, service: VacancyService) -> None:
    _, _, mode, page = call.data.split(":")
    await open_list(call, me, service, mode, int(page))


# ---------- карточка из списка ----------
async def open_card(call: CallbackQuery, me: User, service: VacancyService, mode: str, i: int,
                    toast: str | None = None) -> None:
    items = (await service.feed(me.id, mode)).view(mode)
    m = None
    if items:
        i %= len(items)
        m = await service.db.get_message(items[i].chat_id, items[i].message_id)
    if m is None:
        text, markup = await list_view(service, me, mode if items else "auto", 0, fresh=bool(items))
        return await show(call, text, markup, toast or "Список обновился")
    n = len(items)
    nav = [kb.btn("‹", f"b:o:{mode}:{(i - 1) % n}"), kb.btn(f"☰ {i + 1} из {n}", f"b:l:{mode}:{i // PER_PAGE}"),
           kb.btn("›", f"b:o:{mode}:{(i + 1) % n}")] if n > 1 else [kb.btn("‹ К списку", f"b:l:{mode}:0")]
    await service.mark_seen(me.id, [items[i]])
    text, markup, _ = await service.card(me, m, nav=nav)
    await show(call, text, markup, toast)


@router.callback_query(F.data.startswith("b:o:"))
async def feed_open(call: CallbackQuery, me: User, service: VacancyService) -> None:
    _, _, mode, i = call.data.split(":")
    await open_card(call, me, service, mode if mode in MODES else "date", int(i))


# ---------- кнопки под вакансией ----------
def buttons_of(call: CallbackQuery) -> list[list]:
    markup = call.message.reply_markup if isinstance(call.message, Message) else None
    return [list(row) for row in markup.inline_keyboard] if markup else []


def nav_of(call: CallbackQuery) -> tuple[str, int] | None:
    """Если карточка открыта из списка — (вид списка, номер), иначе None."""
    for row in buttons_of(call):
        for b in row:
            data = b.callback_data or ""
            if data.startswith("b:l:") and len(row) == 3:
                _, _, mode, _ = data.split(":")
                nxt = int(row[2].callback_data.rsplit(":", 1)[1])
                total = int(b.text.rsplit(" ", 1)[1])
                return mode, (nxt - 1) % total
            if data.startswith("b:l:") and b.text.startswith("‹ К списку"):
                return data.split(":")[2], 0
    return None


async def swap_button(call: CallbackQuery, starts: tuple[str, ...], new) -> None:
    """Перекрашивает одну кнопку, остальные оставляет как были."""
    rows = [[new if (b.callback_data or "").startswith(starts) else b for b in row] for row in buttons_of(call)]
    if rows:
        await set_buttons(call, kb.markup(rows))


def title_words(title: str, include: list[str]) -> list[str]:
    """Слова из названия, которые можно одним нажатием добавить в «Не показывать»."""
    words = [w for w in clean_words(",".join(title.split()))[0] if len(w) > 3 and w not in include]
    return words[:3]


REASON_NEXT = {"city": ("📍 Изменить города", "n:s:where"), "pay": ("💰 Указать зарплату", "n:s:pay"),
               "exp": ("🎓 Указать опыт", "n:s:level"), "job": ("🎯 Изменить поиск", "n:s:home")}


@router.callback_query(F.data.startswith("v:"))
async def vacancy_action(call: CallbackQuery, state: FSMContext, db: Database, me: User,
                         service: VacancyService) -> None:
    try:
        _, act, chat_id, message_id = call.data.split(":")
        ref = (int(chat_id), int(message_id))
    except ValueError:
        return await call.answer()
    key = f"{chat_id}:{message_id}"
    m = await db.get_message(*ref)
    if m is None:
        return await call.answer(GONE, show_alert=True)

    if act == "a":
        on = await db.toggle_applied(me.id, *ref)
        await call.answer("✅ Записал! Через 6 дней спрошу, ответили ли" if on else "Отметка снята")
        return await swap_button(call, ("v:a:",), kb.apply_button(key, on))
    if act in ("s", "u"):
        on = act == "s"
        await (db.save_vacancy if on else db.unsave_vacancy)(me.id, *ref)
        service.forget_saved(me.id)
        await call.answer("⭐️ В избранном" if on else "Убрал из избранного")
        return await swap_button(call, ("v:s:", "v:u:"), kb.save_button(key, on))
    if act == "n":
        return await dislike(call, db, me, service, m, key)
    if act == "b":
        await db.remove_dislike(me.id, m.text_hash)
        service.forget_feed(me.id)
        text, markup, _ = await service.card(me, m)
        return await show(call, text, markup, "Вернул")
    if act.startswith("r") and act[1:] in kb.DISLIKE_REASONS:
        await db.set_dislike_reason(me.id, m.text_hash, kb.DISLIKE_REASONS[act[1:]][1])
        rows = [[kb.btn(*REASON_NEXT[act[1:]])], [kb.btn("↩️ Вернуть вакансию", f"v:b:{key}")]]
        return await show(call, f"👌 Учту: {kb.DISLIKE_REASONS[act[1:]][1]}.\n<s>{escape(await service.title_of(m))}</s>",
                          kb.markup(rows), "Спасибо, учусь на ваших ответах")
    if act.startswith("x") and act[1:].isdigit():
        words = title_words(await service.title_of(m), (await db.get_filter(me.id)).include)
        if int(act[1:]) >= len(words):
            return await call.answer()
        word = words[int(act[1:])]
        await db.add_words(me.id, EXCLUDE, [word])
        await service.refresh_profile(me.id)
        return await show(call, f"🚫 Больше не покажу вакансии со словом «{escape(word)}».",
                          kb.markup([[kb.btn("🚫 Весь список", "n:s:hide")]]), "Готово")
    if act in ("d", "e", "p"):
        return await ai_help(call, state, me, service, m, key, act)
    await call.answer()


async def dislike(call: CallbackQuery, db: Database, me: User, service: VacancyService, m: StoredMessage,
                  key: str) -> None:
    title = await service.title_of(m)
    await db.add_dislike(me.id, m.text_hash, title)
    await db.incr("dislikes")
    if place := nav_of(call):                       # листаем список: скрыли — сразу следующая
        mode, i = place
        service.hide(me.id, m.text_hash)
        if mode == "saved":
            await db.unsave_vacancy(me.id, m.chat_id, m.message_id)
        return await open_card(call, me, service, mode, i, "👎 Скрыл")
    smart = service.ai_on and bool(me.profile)
    words = [] if smart else title_words(title, (await db.get_filter(me.id)).include)
    ask = "Что не так? Подскажите — буду точнее." if smart or not words else "Не показывать вакансии с этим словом?"
    await show(call, f"👎 <s>{escape(title)}</s>\n\n{ask}", kb.dislike_kb(key, words), "Скрыл")


# ---------- AI: отклик и интервью ----------
def ai_allowed(uid: int) -> bool:
    """Не больше AI_PER_DAY запросов в день на человека — чтобы хватало всем."""
    day = time.strftime("%Y-%m-%d")
    d, n = _ai_used.get(uid, (day, 0))
    n = n if d == day else 0
    if n >= AI_PER_DAY:
        return False
    _ai_used[uid] = (day, n + 1)
    return True


async def ai_help(call: CallbackQuery, state: FSMContext, me: User, service: VacancyService, m: StoredMessage,
                  key: str, act: str) -> None:
    if not service.ai_on:
        return await call.answer(AI_OFF_TEXT, show_alert=True)
    if not me.about:
        await state.set_state(About.waiting)
        await state.update_data(ref=key, act=act)
        await call.answer()
        await call.message.answer(ABOUT_ASK)
        return
    if not ai_allowed(me.id):
        return await call.answer(f"На сегодня хватит: {AI_PER_DAY} запросов к AI в день. Завтра продолжим.",
                                 show_alert=True)
    if act == "p":
        await call.answer("🎤 Готовлю вопросы…")
        return await make_prep(call.message, me, m, service)
    # «Другой вариант» и смена языка — на месте прежнего черновика
    again = any((b.callback_data or "").startswith(("v:d:", "v:e:")) for row in buttons_of(call) for b in row) \
        and not any((b.callback_data or "").startswith("v:n:") for row in buttons_of(call) for b in row)
    await call.answer("✍️ Пишу…")
    await make_draft(call.message, me, m, service, "en" if act == "e" else "auto", again)


async def make_draft(message: Message, me: User, m: StoredMessage, service: VacancyService, lang: str = "auto",
                     again: bool = False) -> None:
    await typing(message)
    try:
        text = await service.ai.draft_reply(m.text, me.about, me.name, lang=lang, again=again)
    except AIUnavailable:
        await message.answer(AI_BUSY)
        return
    info = await service.cached_info(m)
    contact = find_contact(info.contact if info else "")
    where = "" if contact or not (info and info.contact) else f"\n\n✉️ Куда писать: {escape(info.contact)}"
    head = "🇬🇧 <b>Отклик на английском</b>" if lang == "en" else "✍️ <b>Ваш отклик</b>"
    title = escape(await service.title_of(m))

    async def send(in_button: str) -> None:
        """in_button — текст отклика внутри кнопки «Написать»: он сразу окажется в чате."""
        hint = {"telegram": "Кнопка «✉️ Написать» откроет чат" + (", текст уже будет там." if in_button else "."),
                "email": "Нажмите на почту — адрес скопируется."}.get(contact.kind if contact else "", "")
        out = (f"{head}\n<i>{title}</i>\n\n<code>{escape(text)}</code>{where}\n\n"
               f"Нажмите на текст, чтобы скопировать, и проверьте факты. {hint}")
        markup = kb.draft_kb(f"{m.chat_id}:{m.message_id}", lang, contact, in_button)
        if again:
            await replace(message, out, markup)
        else:
            await message.answer(out, reply_markup=markup)

    try:
        await send(text)
    except TelegramBadRequest as e:                # весь текст отклика уходит в ссылку кнопки, она бывает слишком длинной
        if "button" not in str(e).lower():
            raise
        log.info("Telegram не принял длинную ссылку в кнопке (%s) — отправляю без текста в ней", e)
        await send("")


def cut(text: str, limit: int = 4000) -> str:
    """Обрезает по целым строкам, чтобы не порвать разметку."""
    if len(text) <= limit:
        return text
    lines, size = [], 0
    for line in text.split("\n"):
        size += len(line) + 1
        if size > limit:
            break
        lines.append(line)
    return "\n".join(lines) + "\n…"


def render_prep(title: str, d: dict) -> str:
    lines = ["🎤 <b>Подготовка к собеседованию</b>", f"<i>{escape(title)}</i>", ""]
    for i, q in enumerate(d["questions"], 1):
        lines.append(f"<b>{i}. {escape(q['q'])}</b>")
        if q.get("ru"):
            lines.append(f"<i>{escape(q['ru'])}</i>")
        if q.get("a"):
            lines.append(f"<blockquote expandable>{escape(q['a']).replace(chr(10), ' ')}</blockquote>")
        if q.get("tip"):
            lines.append(f"💡 {escape(q['tip'])}")
        lines.append("")
    if d.get("ask"):
        lines.append("❓ <b>Что спросить у них:</b>")
        lines += [f"• {escape(x)}" for x in d["ask"]] + [""]
    if d.get("review"):
        lines += ["📚 <b>Повторить:</b> " + "; ".join(escape(x) for x in d["review"]), ""]
    lines.append("<i>Нажмите на ответ, чтобы раскрыть. Проговорите вслух 2–3 раза и поменяйте под себя; "
                 "[в скобках] — вставьте своё.</i>")
    return cut("\n".join(lines))


async def make_prep(message: Message, me: User, m: StoredMessage, service: VacancyService) -> None:
    await typing(message)
    try:
        d = await service.ai.interview_prep(m.text, me.about)
    except (AIUnavailable, ValueError):
        await message.answer(AI_BUSY)
        return
    await service.db.incr("preps")
    await message.answer(render_prep(await service.title_of(m), d))


async def save_about(message: Message, text: str, state: FSMContext, db: Database, me: User,
                     service: VacancyService) -> None:
    """«О себе» сохранили — и сразу делаем то, ради чего спрашивали."""
    data = await state.get_data()
    if len(text) < 15:
        await message.answer("Чуть подробнее: учёба, навыки или опыт — одного-двух предложений хватит.")
        return
    await state.clear()
    await db.set_about(me.id, text[:1500])
    me = await db.get_user(me.id)
    m = None
    if ref := data.get("ref"):
        m = await db.get_message(*(int(x) for x in ref.split(":")))
    if m is None or not service.ai_on:
        await message.answer("✅ Сохранил. Теперь отклики будут про вас.",
                             reply_markup=kb.markup([[kb.btn("👀 Смотреть вакансии", "b:l:auto:0", kb.BLUE)],
                                                     [kb.btn("🙋 Обо мне", "go:about"), kb.HOME]]))
        return
    await message.answer("✅ Сохранил. " + ("Готовлю вопросы…" if data.get("act") == "p" else "Пишу отклик…"))
    if data.get("act") == "p":
        await make_prep(message, me, m, service)
    else:
        await make_draft(message, me, m, service, "en" if data.get("act") == "e" else "auto")


@router.message(About.waiting, F.text & ~F.text.in_(kb.MENU_TEXTS) & ~F.text.startswith("/"))
async def about_text(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    await save_about(message, message.text.strip(), state, db, me, service)


# ---------- «✅ Мои отклики» и «Ответили?» ----------
@router.message(Command("applied"))
@router.message(F.text.in_(kb.APPLIED_TEXTS))
async def applied_text(message: Message, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    text, markup = await service.applied_view(me.id)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "go:applied")
async def applied_open(call: CallbackQuery, me: User, service: VacancyService) -> None:
    text, markup = await service.applied_view(me.id)
    await show(call, text, markup)


@router.callback_query(F.data == "ap:review")
async def applied_review(call: CallbackQuery, me: User, service: VacancyService) -> None:
    n = await service.review_applied(me.id)
    await call.answer(f"Спрашиваю про {n} {plural(n, 'отклик', 'отклика', 'откликов')} 👇" if n
                      else "Все отклики уже с итогом 👍")


FOLLOWUP_REPLIES = {
    "i": ("interview", "🎤 Поздравляю, это уже успех! Подготовьтесь: дам вероятные вопросы и ответы. "
                       "Через неделю спрошу, как прошло."),
    "o": ("offer", "🎉 Оффер! Поздравляю, вы это заслужили."),
    "r": ("rejected", "Отказы бывают у всех, это часть поиска. Идём дальше 💪"),
    "s": ("silent", "Многие компании просто не отвечают — дело не в вас. Идём дальше."),
}


@router.callback_query(F.data.startswith("f:"))
async def followup_answer(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    try:
        _, code, chat_id, message_id = call.data.split(":")
        ref = (int(chat_id), int(message_id))
    except ValueError:
        return await call.answer()
    if not await db.is_applied(me.id, *ref):
        await call.answer("Отметка «Откликнулся» уже снята", show_alert=True)
        return await set_buttons(call, None)
    t = now()
    if code in ("l", "w"):
        days = 3 if code == "l" else 5
        await db.snooze(me.id, *ref, t + days * 86400)
        reply = f"⏰ Хорошо, спрошу через {days} {day_word(days)}."
    elif code in FOLLOWUP_REPLIES:
        stage, reply = FOLLOWUP_REPLIES[code]
        await db.set_stage(me.id, *ref, stage, t + 7 * 86400 if stage == "interview" else 0)
        await db.incr(f"stage_{stage}")
    else:
        return await call.answer()
    await call.answer("Записал ✅")
    markup = kb.markup([[kb.btn("🎤 Подготовиться", f"v:p:{chat_id}:{message_id}", kb.BLUE)]]) \
        if code == "i" and service.ai_on else None
    if isinstance(call.message, Message):
        await replace(call.message, f"{call.message.html_text}\n\n<b>{escape(reply)}</b>", markup)
        if code == "o":
            await answer_effect(call.message, "🎉🎉🎉", EFFECT_PARTY)
        elif code == "i":
            await answer_effect(call.message, "🔥 Так держать!", EFFECT_FIRE)


# ---------- советы по резюме ----------
@router.callback_query(F.data == "wk:top")
async def week_top(call: CallbackQuery, me: User, service: VacancyService) -> None:
    """Кнопка из старых отчётов «Итоги недели»."""
    await open_list(call, me, service, "top")


def render_tips(d: dict, skills: list[tuple[str, int]], total: int) -> str:
    lines = ["🧩 <b>Чего не хватает в «Обо мне»</b>",
             f"<i>Сравнил с {total} {plural(total, 'вакансией', 'вакансиями', 'вакансиями')} за месяц</i>", ""]
    if skills:
        lines.append("🛠 Чаще всего просят: " + ", ".join(f"{escape(n)} · {c}" for n, c in skills[:8]))
    if d.get("have"):
        lines.append("✅ У вас уже есть: " + ", ".join(escape(x) for x in d["have"]))
    if d.get("missing"):
        lines += ["", "📌 <b>Стоит подтянуть:</b>"]
        for x in d["missing"]:
            cnt = f" — просят в {x['count']}" if x.get("count") else ""
            lines.append(f"• <b>{escape(x['skill'])}</b>{cnt}" + (f"\n   {escape(x['how'])}" if x.get("how") else ""))
    if d.get("tips"):
        lines += ["", "💡 <b>Советы:</b>"] + [f"• {escape(x)}" for x in d["tips"]]
    if d.get("about_fix"):
        lines += ["", "✍️ <b>Можно написать так</b> (нажмите — скопируется):",
                  f"<code>{escape(d['about_fix']).replace(chr(10), ' ')}</code>"]
    return cut("\n".join(lines))


@router.callback_query(F.data == "cv:tips")
async def resume_tips(call: CallbackQuery, state: FSMContext, me: User, service: VacancyService) -> None:
    if not service.ai_on:
        return await call.answer(AI_OFF_TEXT, show_alert=True)
    if not me.about:
        await state.clear()                     # не писать отклик, о котором просили когда-то раньше
        await state.set_state(About.waiting)
        await call.answer("Сначала расскажите о себе")
        await call.message.answer(ABOUT_ASK)
        return
    st = await service.week_stats(me.id, 30)
    if st["total"] < 5 or not st["skills"]:
        return await call.answer("Пока мало данных: нужно хотя бы 5 присланных вакансий. Загляните через несколько "
                                 "дней.", show_alert=True)
    if not ai_allowed(me.id):
        return await call.answer(f"На сегодня хватит: {AI_PER_DAY} запросов к AI в день.", show_alert=True)
    await call.answer("🧩 Сравниваю с вакансиями…")
    await typing(call.message)
    try:
        d = await service.ai.resume_tips(me.about, me.profile, st["skills"], st["total"], st["samples"])
    except (AIUnavailable, ValueError):
        await call.message.answer(AI_BUSY)
        return
    await service.db.incr("resume_tips")
    markup = kb.markup([[kb.btn("✏️ Обновить «Обо мне»", "about:edit")]]) if d.get("about_fix") else None
    await call.message.answer(render_tips(d, st["skills"], st["total"]), reply_markup=markup)


__all__ = ["About", "ABOUT_ASK", "FeedItem", "open_list", "router", "save_about"]
