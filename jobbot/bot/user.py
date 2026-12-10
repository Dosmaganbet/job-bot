"""Обработчики для обычных пользователей: вход по коду, настройка фильтров, меню."""
from __future__ import annotations

import contextlib

import time
from html import escape

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..ai import AIUnavailable
from ..config import Settings
from ..db import Database, User, now
from ..salary import fmt_kzt, parse_amount
from ..filters import EXCLUDE, INCLUDE, KINDS, REQUIRED, clean_words, UserFilter
from ..service import VacancyService
from . import keyboards as kb
from .common import HELP, MAX_WORDS_PER_LIST, Registered, format_filter

# ---------- вход по коду приглашения (для тех, у кого ещё нет доступа) ----------
gate = Router(name="gate")
gate.message.filter(Registered(False))
gate.callback_query.filter(Registered(False))

router = Router(name="user")
router.message.filter(Registered(True))
router.callback_query.filter(Registered(True))


class Setup(StatesGroup):
    include = State()
    exclude = State()
    required = State()


class AddWords(StatesGroup):
    waiting = State()


class ProfileSetup(StatesGroup):
    waiting = State()     # человек описывает, кого ищет
    confirm = State()     # AI предложил слова, ждём «Всё верно»


class About(StatesGroup):
    waiting = State()


class SalaryInput(StatesGroup):
    waiting = State()


PROFILE_ASK = ("<b>Опишите обычными словами, какую работу ищете</b> — я сам подберу слова для поиска, "
               "а AI будет отсеивать то, что вам не подходит.\n\n"
               "Пример: <i>Студент 3 курса, кибербезопасность. Ищу стажировку или junior SOC/pentest "
               "в Астане или удалённо. Опыта работы нет, знаю Linux и немного Python.</i>")
ABOUT_ASK = ("<b>Коротко о себе</b> — это нужно для черновиков откликов (один раз, потом можно изменить "
             "в «🧠 Мой профиль»).\nУчёба, навыки, опыт, языки, город. Пишите только правду — я ничего не "
             "буду придумывать.\n\nПример: <i>Досхан, 3 курс AITU, кибербезопасность. Знаю Linux, сети, "
             "основы Python, работал с Kali и Splunk на занятиях. Русский, казахский, английский B1.</i>")
DRAFTS_PER_DAY = 20
_drafts: dict[int, tuple[str, int]] = {}
_full_notified = -1e9

ASK = {
    INCLUDE: ("<b>Шаг 1 из 3. Что искать?</b>\nНапишите слова через запятую. Вакансия подойдёт, "
              "если в ней есть хотя бы одно из них.\n\nПример: <code>SOC, pentest, кибербезопасность, аналитик*</code>"),
    EXCLUDE: ("<b>Шаг 2 из 3. Что исключить?</b>\nЕсли в вакансии есть хоть одно из этих слов, я её не пришлю.\n\n"
              "Пример: <code>senior, lead, руководитель</code>"),
    REQUIRED: ("<b>Шаг 3 из 3. Что обязательно?</b>\nГород или формат работы — в вакансии должно быть хотя бы "
               "одно из этих слов. Если не важно — нажмите «Пропустить».\n\nПример: <code>Астана*, удаленно, remote</code>"),
}
# Текст, который можно принять как слова: не кнопка меню и не команда
WORDS = F.text & ~F.text.in_(kb.MENU_TEXTS) & ~F.text.startswith("/")
SKIP = kb.inline([[("Пропустить ➡️", "setup:skip")]])


async def begin_setup(message: Message, state: FSMContext, service: VacancyService) -> None:
    """Первая настройка: с AI — описание обычными словами, без AI — три шага со словами."""
    if service.ai_on:
        await state.set_state(ProfileSetup.waiting)
        await message.answer(PROFILE_ASK, reply_markup=kb.inline([[("⌨️ Лучше настрою словами сам", "setup:manual")]]))
    else:
        await state.set_state(Setup.include)
        await message.answer(ASK[INCLUDE])


async def try_code(message: Message, code: str, db: Database, state: FSMContext, settings: Settings,
                   service: VacancyService) -> None:
    if not await db.use_invite(code, message.from_user.id, message.from_user.full_name):
        await message.answer("Код не подошёл 😕 Проверьте его или попросите новый у администратора.")
        return
    await message.answer("✅ Доступ открыт! Давайте настроим, какие вакансии вам присылать.")
    await begin_setup(message, state, service)


async def open_register(message: Message, db: Database, state: FSMContext, settings: Settings,
                        service: VacancyService) -> None:
    """Открытый режим (ACCESS_MODE=open): любой может пользоваться ботом без кода."""
    if await db.count_users() >= settings.max_users:
        await message.answer("😕 Сейчас мест нет: бот достиг лимита пользователей. Попробуйте позже.")
        global _full_notified
        if time.monotonic() - _full_notified > 3600:
            _full_notified = time.monotonic()
            service.notify_admin(f"Достигнут лимит пользователей ({settings.max_users}). "
                                 "Увеличьте MAX_USERS в .env, если нужно больше.")
        return
    await db.add_user(message.from_user.id, message.from_user.full_name)
    await message.answer("👋 Здравствуйте! Я присылаю вакансии из Telegram-групп сразу, как они выходят, "
                         "и только те, что подходят именно вам.")
    await begin_setup(message, state, service)


@gate.message(CommandStart(deep_link=True))
async def gate_start_with_code(message: Message, command: CommandObject, db: Database,
                               state: FSMContext, settings: Settings, service: VacancyService) -> None:
    if settings.access_mode == "open":
        return await open_register(message, db, state, settings, service)
    await try_code(message, command.args or "", db, state, settings, service)


@gate.message(CommandStart())
async def gate_start(message: Message, db: Database, state: FSMContext, settings: Settings,
                     service: VacancyService) -> None:
    if settings.access_mode == "open":
        return await open_register(message, db, state, settings, service)
    await message.answer("👋 Здравствуйте! Это закрытый бот с вакансиями.\n"
                         "Чтобы начать, отправьте <b>код приглашения</b>, который дал вам администратор.")


@gate.message(F.text.regexp(r"^\s*[0-9A-Fa-f]{8}\s*$"))
async def gate_code(message: Message, db: Database, state: FSMContext, settings: Settings,
                    service: VacancyService) -> None:
    if settings.access_mode == "open":
        return await open_register(message, db, state, settings, service)
    await try_code(message, message.text, db, state, settings, service)


@gate.message()
async def gate_other(message: Message, settings: Settings) -> None:
    if settings.access_mode == "open":
        return await message.answer("Нажмите /start, чтобы начать 🙂")
    await message.answer("Извините, бот доступен только по приглашению. "
                         "Отправьте код приглашения (8 символов), который дал вам администратор.")


@gate.callback_query()
async def gate_callback(call: CallbackQuery) -> None:
    await call.answer("Сначала отправьте код приглашения", show_alert=True)


# ---------- первичная настройка ----------
async def show_menu(message: Message, me: User, settings: Settings, text: str) -> None:
    await message.answer(text, reply_markup=kb.main_menu(me.paused, me.id == settings.admin_id))


async def save_step(message: Message, kind: str, text: str, db: Database, me: User) -> None:
    good, bad = clean_words(text)
    have = len([w for w in await db.list_words(me.id) if w["kind"] == kind])
    good = good[:max(0, MAX_WORDS_PER_LIST - have)]
    added = await db.add_words(me.id, kind, good)
    reply = f"Добавлено слов: {added}"
    if bad:
        reply += "\nНе понял: " + ", ".join(escape(b) for b in bad)
    await message.answer(reply)


async def next_step(message: Message, kind: str, state: FSMContext, db: Database, me: User,
                    settings: Settings, service: VacancyService) -> None:
    order = [INCLUDE, EXCLUDE, REQUIRED]
    if kind != REQUIRED:
        nxt = order[order.index(kind) + 1]
        await state.set_state(getattr(Setup, nxt))
        await message.answer(ASK[nxt], reply_markup=SKIP)
        return
    await state.clear()
    flt = await db.get_filter(me.id)
    me = await db.get_user(me.id)
    await show_menu(message, me, settings, "🎉 Готово! Ваш фильтр:\n\n" + format_filter(flt) +
                    "\n\nНовые подходящие вакансии буду присылать сразу. Меню — внизу.")
    days = service.lookback_days
    await message.answer(f"Показать, что уже нашлось за последние {days} дн.?",
                         reply_markup=kb.inline([[("🔎 Показать", "recent")]]))


@router.message(Setup.include, WORDS)
async def setup_include(message: Message, state: FSMContext, db: Database, me: User,
                        settings: Settings, service: VacancyService) -> None:
    await save_step(message, INCLUDE, message.text, db, me)
    if not (await db.get_filter(me.id)).include:
        await message.answer("Нужно хотя бы одно слово для поиска. Попробуйте ещё раз.")
        return
    await next_step(message, INCLUDE, state, db, me, settings, service)


@router.message(Setup.exclude, WORDS)
async def setup_exclude(message: Message, state: FSMContext, db: Database, me: User,
                        settings: Settings, service: VacancyService) -> None:
    await save_step(message, EXCLUDE, message.text, db, me)
    await next_step(message, EXCLUDE, state, db, me, settings, service)


@router.message(Setup.required, WORDS)
async def setup_required(message: Message, state: FSMContext, db: Database, me: User,
                         settings: Settings, service: VacancyService) -> None:
    await save_step(message, REQUIRED, message.text, db, me)
    await next_step(message, REQUIRED, state, db, me, settings, service)


@router.callback_query(F.data == "setup:skip")
async def setup_skip(call: CallbackQuery, state: FSMContext, db: Database, me: User,
                     settings: Settings, service: VacancyService) -> None:
    current = await state.get_state()
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    if current == Setup.exclude.state:
        await next_step(call.message, EXCLUDE, state, db, me, settings, service)
    elif current == Setup.required.state:
        await next_step(call.message, REQUIRED, state, db, me, settings, service)


# ---------- меню ----------
@router.message(CommandStart())
@router.message(Command("menu"))
async def start(message: Message, state: FSMContext, me: User, db: Database, settings: Settings,
                service: VacancyService) -> None:
    await state.clear()
    if not (await db.get_filter(me.id)).include:
        await message.answer("Давайте настроим, какие вакансии вам присылать.")
        await begin_setup(message, state, service)
        return
    await show_menu(message, me, settings, "Меню — внизу 👇")


@router.message(Command("help"))
@router.message(F.text == kb.BTN_HELP)
async def help_(message: Message, state: FSMContext, me: User, settings: Settings) -> None:
    await state.clear()
    await show_menu(message, me, settings, HELP)


@router.message(F.text == kb.BTN_FILTERS)
async def my_filters(message: Message, state: FSMContext, me: User, db: Database) -> None:
    await state.clear()
    status = "⏸ на паузе" if me.paused else "▶️ активен"
    await message.answer(f"<b>Ваш фильтр</b> ({status})\n\n" + format_filter(await db.get_filter(me.id)))


@router.message(F.text == kb.BTN_ADD)
async def add_words(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("В какой список добавить слова?", reply_markup=kb.choose_kind())


@router.callback_query(F.data.startswith("addkind:"))
async def add_kind(call: CallbackQuery, state: FSMContext) -> None:
    kind = call.data.split(":", 1)[1]
    if kind not in KINDS:
        return await call.answer()
    await state.set_state(AddWords.waiting)
    await state.update_data(kind=kind)
    await call.message.edit_text(f"{kb.KIND_NAMES[kind]}: напишите слова через запятую.\n"
                                 "Звёздочка в конце — поиск по началу слова: <code>аналитик*</code>")
    await call.answer()


@router.message(AddWords.waiting, WORDS)
async def add_words_text(message: Message, state: FSMContext, db: Database, me: User) -> None:
    kind = (await state.get_data()).get("kind", INCLUDE)
    await state.clear()
    await save_step(message, kind, message.text, db, me)
    await message.answer(format_filter(await db.get_filter(me.id)))


def delete_keyboard(rows) -> object:
    buttons = [[(f"❌ {kb.KIND_NAMES[r['kind']].split()[0]} {r['word']}"[:60], f"delw:{r['id']}")]
               for r in rows[:90]]
    return kb.inline(buttons) if buttons else None


@router.message(F.text == kb.BTN_DEL)
async def del_words(message: Message, state: FSMContext, db: Database, me: User) -> None:
    await state.clear()
    rows = await db.list_words(me.id)
    if not rows:
        return await message.answer("У вас пока нет слов.")
    await message.answer("Нажмите на слово, чтобы удалить его:", reply_markup=delete_keyboard(rows))


@router.callback_query(F.data.startswith("delw:"))
async def del_word(call: CallbackQuery, db: Database, me: User) -> None:
    await db.delete_word(me.id, int(call.data.split(":")[1]))
    rows = await db.list_words(me.id)
    await call.answer("Удалено")
    if rows:
        await call.message.edit_reply_markup(reply_markup=delete_keyboard(rows))
    else:
        await call.message.edit_text("Все слова удалены. Добавьте новые через «➕ Добавить слова».")


@router.message(F.text.in_({kb.BTN_PAUSE, kb.BTN_RESUME}))
async def toggle_pause(message: Message, state: FSMContext, db: Database, me: User, settings: Settings) -> None:
    await state.clear()
    paused = not me.paused
    await db.set_paused(me.id, paused)
    me = await db.get_user(me.id)
    text = ("⏸ Пауза включена. Вакансии не присылаю, пока не нажмёте «Возобновить»." if paused
            else "▶️ Снова присылаю вакансии. Пропущенное можно посмотреть кнопкой «🔎 Что нашлось».")
    await show_menu(message, me, settings, text)


async def send_recent(message: Message, me: User, db: Database, service: VacancyService) -> None:
    if not (await db.get_filter(me.id)).include:
        return await message.answer("Сначала добавьте слова для поиска: «➕ Добавить слова».")
    days = service.lookback_days
    if service.ai_on and me.profile:
        await message.answer("🔎 Ищу и проверяю вакансии через AI, это может занять до минуты…")
    n = await service.recent_for_user(me.id, days)
    if n:
        await message.answer(f"Нашёл {n} подходящих вакансий за последние {days} дн., присылаю 👇")
    else:
        await message.answer(f"За последние {days} дн. новых подходящих вакансий нет "
                             "(или вы их уже получили). Как только появятся — пришлю.")


@router.message(F.text == kb.BTN_RECENT)
async def recent(message: Message, state: FSMContext, me: User, db: Database, service: VacancyService) -> None:
    await state.clear()
    await send_recent(message, me, db, service)


@router.callback_query(F.data == "recent")
async def recent_cb(call: CallbackQuery, me: User, db: Database, service: VacancyService) -> None:
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await send_recent(call.message, me, db, service)


@router.message(F.text.lower().strip(" !.").in_({"да", "ага", "показать", "покажи", "yes"}))
async def recent_yes(message: Message, state: FSMContext, me: User, db: Database, service: VacancyService) -> None:
    await state.clear()
    await send_recent(message, me, db, service)


# ---------- профиль для AI («кого ищу» обычными словами) ----------
def words_preview(lists: dict[str, list[str]]) -> str:
    return format_filter(UserFilter(lists.get(INCLUDE, []), lists.get(EXCLUDE, []), lists.get(REQUIRED, [])))


@router.callback_query(F.data == "setup:manual")
async def setup_manual(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await state.set_state(Setup.include)
    await call.message.answer(ASK[INCLUDE])


@router.message(ProfileSetup.waiting, WORDS)
async def profile_text(message: Message, state: FSMContext, service: VacancyService) -> None:
    text = message.text.strip()
    if len(text) < 15:
        return await message.answer("Напишите чуть подробнее: кем хотите работать, какой у вас опыт, "
                                    "город или удалённо. Одного-двух предложений хватит.")
    if not service.ai_on:
        await state.set_state(Setup.include)
        return await message.answer("AI в этом боте не включён, поэтому настроим словами.\n\n" + ASK[INCLUDE])
    await typing(message)
    try:
        res = await service.ai.make_filter(text)
    except AIUnavailable:
        await state.set_state(Setup.include)
        return await message.answer("AI сейчас перегружен 😕 Давайте настроим словами, а описание "
                                    "можно добавить позже в «🧠 Мой профиль».\n\n" + ASK[INCLUDE])
    lists = {}
    for kind in KINDS:
        good, _ = clean_words(", ".join(res[kind]))
        lists[kind] = good[:MAX_WORDS_PER_LIST]
    if not lists[INCLUDE]:
        return await message.answer("Не получилось подобрать слова. Опишите, пожалуйста, по-другому: "
                                    "какая профессия или должность вам нужна?")
    await state.set_state(ProfileSetup.confirm)
    await state.update_data(profile=res["profile"], lists=lists)
    await message.answer(
        f"<b>Я понял так:</b>\n<i>{escape(res['profile'])}</i>\n\n"
        f"<b>Слова для поиска:</b>\n{words_preview(lists)}\n\n"
        "Сначала я ищу вакансии по этим словам, потом AI проверяет, что вакансия правда вам подходит.",
        reply_markup=kb.inline([[("✅ Всё верно", "prof:ok")],
                                [("✏️ Описать иначе", "prof:again"), ("⌨️ Слова сам", "setup:manual")],
                                [("🧠 Сохранить профиль, слова не менять", "prof:only")]]))


@router.callback_query(F.data.in_({"prof:ok", "prof:only"}))
async def profile_ok(call: CallbackQuery, state: FSMContext, db: Database, me: User, settings: Settings,
                     service: VacancyService) -> None:
    data = await state.get_data()
    if "profile" not in data:
        return await call.answer("Это предложение устарело. Откройте «🧠 Мой профиль» ещё раз.", show_alert=True)
    await state.clear()
    await call.answer("Сохранено")
    await call.message.edit_reply_markup(reply_markup=None)
    await db.set_profile(me.id, data["profile"])
    if call.data == "prof:ok" or not (await db.get_filter(me.id)).include:
        await db.replace_words(me.id, data["lists"])
    me = await db.get_user(me.id)
    await show_menu(call.message, me, settings, "🎉 Готово! Новые подходящие вакансии буду присылать сразу.\n"
                                                "Под каждой вакансией есть кнопки: ✍️ черновик отклика, "
                                                "⭐ сохранить, 👎 не то (так я учусь).")
    await call.message.answer(f"Показать, что уже нашлось за последние {service.lookback_days} дн.?",
                              reply_markup=kb.inline([[("🔎 Показать", "recent")]]))


@router.callback_query(F.data.in_({"prof:again", "prof:edit"}))
async def profile_again(call: CallbackQuery, state: FSMContext, service: VacancyService) -> None:
    await call.answer()
    if not service.ai_on:
        return await call.message.answer("AI в этом боте не включён администратором, поэтому поиск работает "
                                          "только по словам: «➕ Добавить слова».")
    await state.set_state(ProfileSetup.waiting)
    await call.message.answer(PROFILE_ASK)


@router.callback_query(F.data == "prof:clear")
async def profile_clear(call: CallbackQuery, db: Database, me: User) -> None:
    await db.set_profile(me.id, "")
    await call.answer("AI-проверка выключена")
    await call.message.edit_text("🧹 Профиль очищен: теперь присылаю всё, что подходит по словам. "
                                 "Включить снова — «🧠 Мой профиль» → «✏️ Кого ищу».")


@router.message(F.text == kb.BTN_PROFILE)
@router.message(Command("profile"))
async def profile_menu(message: Message, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    if service.ai_on:
        ai = ("✅ AI проверяет каждую вакансию по вашему профилю" if me.profile
              else "⚪️ AI-проверка выключена: опишите, кого ищете, — и я начну отсеивать лишнее")
    else:
        ai = "⚪️ AI в этом боте не включён, поиск только по словам"
    text = (f"<b>🧠 Мой профиль</b>\n\n<b>Кого ищу:</b> {escape(me.profile) or '— не задано'}\n"
            f"<b>О себе</b> (для откликов): {escape(me.about) or '— не заполнено'}\n\n{ai}")
    rows = [[("✏️ Кого ищу", "prof:edit"), ("🙋 О себе", "about:edit")]]
    if service.ai_on:
        rows.append([("🧩 Советы по резюме: чего не хватает", "cv:tips")])
    if me.profile:
        rows.append([("🧹 Выключить AI-проверку", "prof:clear")])
    await message.answer(text, reply_markup=kb.inline(rows))


@router.callback_query(F.data == "about:edit")
async def about_edit(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(About.waiting)
    await call.message.answer(ABOUT_ASK)


@router.message(About.waiting, WORDS)
async def about_text(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    text = message.text.strip()
    if len(text) < 15:
        return await message.answer("Напишите чуть подробнее: учёба, навыки, опыт — хотя бы одно-два предложения.")
    data = await state.get_data()
    await state.clear()
    await db.set_about(me.id, text[:1500])
    await message.answer("✅ Сохранил. Теперь кнопка «✍️ Отклик» под вакансиями пишет черновик о вас.")
    if ref := data.get("draft"):
        chat_id, message_id = (int(x) for x in ref.split(":"))
        m = await db.get_message(chat_id, message_id)
        if m:
            me = await db.get_user(me.id)
            if data.get("lang") == "prep":
                await make_prep(message, me, m, service)
            else:
                await make_draft(message, me, m, service, db, data.get("lang", "auto"))


# ---------- кнопки под вакансией ----------
def _draft_allowed(uid: int) -> bool:
    day = time.strftime("%Y-%m-%d")
    d, n = _drafts.get(uid, (day, 0))
    if d != day:
        n = 0
    if n >= DRAFTS_PER_DAY:
        return False
    _drafts[uid] = (day, n + 1)
    return True


async def typing(message: Message) -> None:
    """Показывает «печатает…», пока AI думает."""
    try:
        await message.bot.send_chat_action(message.chat.id, "typing")
    except Exception:
        pass


async def make_draft(message: Message, me: User, m, service: VacancyService, db: Database,
                     lang: str = "auto") -> None:
    await typing(message)
    try:
        text = await service.ai.draft_reply(m.text, me.about, me.name, lang=lang)
    except AIUnavailable:
        return await message.answer("AI сейчас перегружен 😕 Попробуйте через пару минут.")
    cached = await db.get_ai(m.text_hash) or {}
    where = f"\n\n✉️ Куда отправить: {escape(str(cached['contact']))}" if cached.get("contact") else ""
    head = "🇬🇧 <b>Отклик на английском</b>" if lang == "en" else "✍️ <b>Черновик отклика</b>"
    await message.answer(f"{head} — проверьте и поправьте под себя:\n\n<code>{escape(text)}</code>{where}\n\n"
                         "<i>Нажмите на текст — он скопируется. Отправили? Жмите «✅ Откликнулся» под вакансией.</i>")


def render_prep(title: str, d: dict) -> str:
    lines = [f"🎤 <b>Подготовка к собеседованию</b>\n{escape(title)}", ""]
    for i, q in enumerate(d["questions"], 1):
        lines.append(f"<b>{i}. {escape(q['q'])}</b>")
        if q.get("ru"):
            lines.append(f"<i>{escape(q['ru'])}</i>")
        if q.get("a"):
            lines.append(f"💬 <code>{escape(q['a'])}</code>")
        if q.get("tip"):
            lines.append(f"💡 {escape(q['tip'])}")
        lines.append("")
    if d.get("ask"):
        lines.append("❓ <b>Что спросить у работодателя:</b>")
        lines += [f"• {escape(x)}" for x in d["ask"]]
        lines.append("")
    if d.get("review"):
        lines.append("📚 <b>Что повторить:</b> " + "; ".join(escape(x) for x in d["review"]))
    lines.append("\n<i>Ответы — заготовки: проговорите их вслух 2–3 раза и поменяйте под себя. "
                 "[В скобках] — то, что нужно вставить своё.</i>")
    text = "\n".join(lines)
    return text if len(text) < 4000 else text[:3990] + "…"


async def make_prep(message: Message, me: User, m, service: VacancyService) -> None:
    await typing(message)
    try:
        d = await service.ai.interview_prep(m.text, me.about)
    except (AIUnavailable, ValueError):
        return await message.answer("AI сейчас перегружен 😕 Попробуйте через пару минут.")
    await service.db.incr("preps")
    await message.answer(render_prep(await service.title_of(m), d))


@router.callback_query(F.data.startswith("v:"))
async def vacancy_action(call: CallbackQuery, state: FSMContext, db: Database, me: User,
                         service: VacancyService) -> None:
    try:
        _, act, chat_id, message_id = call.data.split(":")
        chat_id, message_id = int(chat_id), int(message_id)
    except ValueError:
        return await call.answer()
    if act == "a":
        if await db.get_message(chat_id, message_id) is None:
            return await call.answer("Эта вакансия уже удалена из базы (старше 30 дней).", show_alert=True)
        on = await db.toggle_applied(me.id, chat_id, message_id)
        await call.answer("✅ Отмечено! Через 6 дней спрошу, ответили ли. Список — в «✅ Мои отклики»"
                          if on else "Отметка снята")
        markup = call.message.reply_markup if call.message else None
        if markup:   # перекрашиваем кнопку, остальные оставляем как были
            for row in markup.inline_keyboard:
                for b in row:
                    if b.callback_data == call.data:
                        b.text = "✅ Откликнулся ✔️" if on else "✅ Откликнулся"
            with contextlib.suppress(Exception):
                await call.message.edit_reply_markup(reply_markup=markup)
        return
    if act == "u":
        await db.unsave_vacancy(me.id, chat_id, message_id)
        await call.answer("Убрано из сохранённых")
        return await call.message.edit_reply_markup(reply_markup=None)
    m = await db.get_message(chat_id, message_id)
    if m is None:
        return await call.answer("Эта вакансия уже удалена из базы (старше 30 дней).", show_alert=True)
    if act == "s":
        ok = await db.save_vacancy(me.id, chat_id, message_id)
        return await call.answer("⭐ Сохранено. Список — в «⭐ Сохранённые»" if ok else "Уже в сохранённых")
    if act == "n":
        await db.add_dislike(me.id, m.text_hash, await service.title_of(m))
        await db.incr("dislikes")
        if me.profile and service.ai_on:
            return await call.answer("👌 Понял, такие буду присылать реже")
        return await call.answer("👌 Понял. Чтобы такие не приходили: добавьте слово в «🚫 Исключить» или "
                                 "опишите себя в «🧠 Мой профиль» — AI начнёт отсеивать лишнее.", show_alert=True)
    if act in ("d", "e", "p"):
        lang = {"e": "en", "p": "prep"}.get(act, "auto")
        if not service.ai_on:
            return await call.answer("AI в этом боте не включён администратором", show_alert=True)
        if not me.about:
            await state.set_state(About.waiting)
            await state.update_data(draft=f"{chat_id}:{message_id}", lang=lang)
            await call.answer()
            return await call.message.answer(ABOUT_ASK)
        if not _draft_allowed(me.id):
            return await call.answer(f"На сегодня лимит черновиков ({DRAFTS_PER_DAY}) исчерпан", show_alert=True)
        if act == "p":
            await call.answer("🎤 Готовлю вопросы…")
            return await make_prep(call.message, me, m, service)
        await call.answer("✍️ Пишу черновик…")
        return await make_draft(call.message, me, m, service, db, lang)
    await call.answer()


@router.message(F.text == kb.BTN_SAVED)
async def saved_list(message: Message, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    n = await service.send_saved(me.id)
    if not n:
        return await message.answer("Пока пусто. Нажимайте «⭐ Сохранить» под вакансиями — они будут здесь "
                                    "(и не удалятся через 30 дней).")
    await message.answer(f"⭐ Ваши сохранённые вакансии (последние {n}) 👇")


@router.message(F.text == kb.BTN_APPLIED)
async def applied_list(message: Message, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    if not await service.send_applied(me.id):
        await message.answer("Пока пусто. Откликнулись на вакансию — нажмите под ней «✅ Откликнулся». "
                             "Так видно, куда вы уже писали и когда, и вы не напишете дважды.")


def settings_text(me: User, settings: Settings) -> str:
    salary = fmt_kzt(me.min_salary) if me.min_salary else "не задана"
    return ("⚙️ <b>Настройки</b>\n\n"
            f"🌙 <b>Тихие часы</b> {settings.quiet_start:02d}:00–{settings.quiet_end:02d}:00 — ночью не бужу, "
            "утром присылаю всё одной пачкой.\n"
            f"🏆 <b>Утренний топ-5</b> в {settings.digest_hour:02d}:00 — лучшее за сутки по оценке AI "
            "(нужен «🧠 Мой профиль»).\n"
            f"📊 <b>Итоги недели</b> в воскресенье, {settings.weekly_hour:02d}:00 — сколько вакансий и откликов, "
            "какие навыки просят чаще всего, средняя зарплата.\n"
            "⏰ <b>«Ответили?»</b> — через 6 дней после «✅ Откликнулся» спрошу, чем закончилось.\n"
            f"💰 <b>Зарплата не ниже:</b> {salary} — вакансии с меньшей зарплатой не присылаю "
            "(где зарплата не указана — присылаю).\n\nНажмите, чтобы включить или выключить:")


def settings_markup(me: User, settings: Settings):
    return kb.settings_kb(me, settings.quiet_start, settings.quiet_end, settings.digest_hour, settings.weekly_hour)


@router.message(F.text.in_({kb.BTN_NOTIFY, kb.OLD_NOTIFY}))
@router.message(Command("settings"))
async def settings_menu(message: Message, state: FSMContext, me: User, settings: Settings) -> None:
    await state.clear()
    await message.answer(settings_text(me, settings), reply_markup=settings_markup(me, settings))


@router.callback_query(F.data.in_({"nt:quiet", "nt:digest", "nt:weekly", "nt:remind"}))
async def settings_toggle(call: CallbackQuery, db: Database, me: User, settings: Settings) -> None:
    flag = call.data.split(":")[1]
    value = not getattr(me, flag)
    await db.set_flag(me.id, flag, value)
    setattr(me, flag, value)
    await call.answer("Включено ✅" if value else "Выключено")
    with contextlib.suppress(Exception):
        await call.message.edit_reply_markup(reply_markup=settings_markup(me, settings))


@router.callback_query(F.data == "nt:salary")
async def salary_ask(call: CallbackQuery, state: FSMContext, me: User) -> None:
    await call.answer()
    await state.set_state(SalaryInput.waiting)
    now_txt = f"Сейчас: {fmt_kzt(me.min_salary)}.\n" if me.min_salary else ""
    await call.message.answer(f"💰 {now_txt}Напишите минимальную зарплату в тенге в месяц, например "
                              "<code>250000</code> или <code>250к</code>.\n"
                              "Вакансии с зарплатой ниже не будут приходить, а где зарплата не указана — "
                              "будут. Доллары и рубли я пересчитываю в тенге примерно.\n\n"
                              "<code>0</code> — убрать ограничение.")


@router.message(SalaryInput.waiting, WORDS)
async def salary_set(message: Message, state: FSMContext, db: Database, me: User, settings: Settings) -> None:
    amount = parse_amount(message.text)
    if amount is None:
        return await message.answer("Не понял сумму 🙂 Напишите числом, например <code>300000</code> или "
                                    "<code>300к</code>. <code>0</code> — убрать ограничение.")
    await state.clear()
    await db.set_min_salary(me.id, amount)
    me.min_salary = amount
    await message.answer(f"✅ Зарплата не ниже {fmt_kzt(amount)}" if amount else "✅ Ограничение по зарплате убрано",
                         reply_markup=settings_markup(me, settings))


# ---------- «Ответили?» по откликам ----------
FOLLOWUP_REPLIES = {
    "i": ("interview", "🎤 Поздравляю, вас позвали на собеседование! Нажмите «🎤 Интервью» под вакансией (или кнопку ниже) — "
                       "дам вероятные вопросы и ответы. Через неделю спрошу, как прошло."),
    "o": ("offer", "🎉 Оффер! Поздравляю, это результат вашей работы."),
    "r": ("rejected", "Отказ — это нормальная часть поиска, у всех их много. Двигаемся дальше 💪"),
    "s": ("silent", "Понял. Многие компании просто не отвечают — это не про вас. Пишите дальше."),
}


@router.callback_query(F.data.startswith("f:"))
async def followup_answer(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    try:
        _, code, chat_id, message_id = call.data.split(":")
        chat_id, message_id = int(chat_id), int(message_id)
    except ValueError:
        return await call.answer()
    if not await db.is_applied(me.id, chat_id, message_id):
        await call.answer("Отметка «Откликнулся» уже снята", show_alert=True)
        with contextlib.suppress(Exception):
            await call.message.edit_reply_markup(reply_markup=None)
        return
    t = now()
    if code in ("l", "w"):
        days = 3 if code == "l" else 5
        await db.snooze(me.id, chat_id, message_id, t + days * 86400)
        reply = f"⏰ Хорошо, спрошу через {days} дня." if days < 5 else f"⏳ Хорошо, спрошу через {days} дней."
    elif code in FOLLOWUP_REPLIES:
        stage, reply = FOLLOWUP_REPLIES[code]
        await db.set_stage(me.id, chat_id, message_id, stage, t + 7 * 86400 if stage == "interview" else 0)
        await db.incr(f"stage_{stage}")
    else:
        return await call.answer()
    await call.answer("Записал ✅")
    markup = None
    if code == "i" and service.ai_on:
        markup = kb.inline([[("🎤 Подготовиться к собеседованию", f"v:p:{chat_id}:{message_id}")]])
    with contextlib.suppress(Exception):
        await call.message.edit_text(f"{call.message.html_text}\n\n<b>{escape(reply)}</b>", reply_markup=markup)


@router.callback_query(F.data == "ap:review")
async def applied_review(call: CallbackQuery, me: User, service: VacancyService) -> None:
    n = await service.review_applied(me.id)
    await call.answer(f"Задаю вопросы по {n} откликам 👇" if n else "Все отклики уже с итогом 👍")


# ---------- недельный отчёт и советы по резюме ----------
@router.callback_query(F.data == "wk:top")
async def week_top(call: CallbackQuery, me: User, service: VacancyService) -> None:
    top = await service.week_top(me.id)
    if not top:
        return await call.answer("За неделю оценённых вакансий нет", show_alert=True)
    await call.answer()
    lines = ["🏆 <b>Лучшие вакансии недели</b>", ""]
    for i, (m, score, reason) in enumerate(top, 1):
        title = escape(await service.title_of(m))
        link = await service._link(m)
        name = f'<a href="{link}">{title}</a>' if link else title
        applied = " · ✅ вы откликнулись" if await service.db.is_applied(me.id, m.chat_id, m.message_id) else ""
        lines.append(f"{i}. 🎯 {score}/10 — {name}{applied}")
        if reason:
            lines.append(f"    <i>{escape(reason[:150])}</i>")
    await call.message.answer("\n".join(lines))


def render_tips(d: dict, skills: list[tuple[str, int]], total: int) -> str:
    lines = ["🧩 <b>Чего не хватает в «О себе»</b>", f"<i>По {total} подходящим вам вакансиям за 30 дней</i>", ""]
    if skills:
        lines.append("🛠 Чаще всего просят: " + ", ".join(f"{escape(n)} · {c}" for n, c in skills[:8]))
    if d.get("have"):
        lines.append("✅ У вас уже есть: " + ", ".join(escape(x) for x in d["have"]))
    if d.get("missing"):
        lines += ["", "📌 <b>Чего не хватает (по частоте):</b>"]
        for x in d["missing"]:
            cnt = f" — в {x['count']} вак." if x.get("count") else ""
            lines.append(f"• <b>{escape(x['skill'])}</b>{cnt}" + (f"\n   {escape(x['how'])}" if x.get("how") else ""))
    if d.get("tips"):
        lines += ["", "💡 <b>Советы:</b>"] + [f"• {escape(x)}" for x in d["tips"]]
    if d.get("about_fix"):
        lines += ["", "✍️ <b>«О себе» можно написать так</b> (только ваши факты, нажмите — скопируется):",
                  f"<code>{escape(d['about_fix'])}</code>",
                  "Если согласны — «🧠 Мой профиль» → «🙋 О себе» и вставьте."]
    text = "\n".join(lines)
    return text if len(text) < 4000 else text[:3990] + "…"


@router.callback_query(F.data == "cv:tips")
async def resume_tips(call: CallbackQuery, me: User, service: VacancyService) -> None:
    if not service.ai_on:
        return await call.answer("AI в этом боте не включён", show_alert=True)
    if not me.about:
        return await call.answer("Сначала заполните «🙋 О себе» в «🧠 Мой профиль» — сравнивать будет не с чем.",
                                 show_alert=True)
    st = await service.week_stats(me.id, 30)
    if st["total"] < 5 or not st["skills"]:
        return await call.answer("Пока мало данных: нужно хотя бы 5 присланных вакансий за месяц. "
                                 "Загляните через несколько дней.", show_alert=True)
    if not _draft_allowed(me.id):
        return await call.answer(f"На сегодня лимит запросов к AI ({DRAFTS_PER_DAY}) исчерпан", show_alert=True)
    await call.answer("🧩 Сравниваю с вакансиями…")
    await typing(call.message)
    try:
        d = await service.ai.resume_tips(me.about, me.profile, st["skills"], st["total"], st["samples"])
    except (AIUnavailable, ValueError):
        return await call.message.answer("AI сейчас перегружен 😕 Попробуйте через пару минут.")
    await service.db.incr("resume_tips")
    await call.message.answer(render_tips(d, st["skills"], st["total"]))


@router.message(F.text)
async def unknown(message: Message, me: User, settings: Settings) -> None:
    await show_menu(message, me, settings, "Не понял 🙂 Выберите действие в меню внизу или нажмите «❓ Помощь».")
