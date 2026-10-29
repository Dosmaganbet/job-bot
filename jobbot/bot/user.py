"""Обработчики для обычных пользователей: вход по коду, настройка фильтров, меню."""
from __future__ import annotations

from html import escape

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..config import Settings
from ..db import Database, User
from ..filters import EXCLUDE, INCLUDE, KINDS, REQUIRED, clean_words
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


async def try_code(message: Message, code: str, db: Database, state: FSMContext, settings: Settings) -> None:
    if not await db.use_invite(code, message.from_user.id, message.from_user.full_name):
        await message.answer("Код не подошёл 😕 Проверьте его или попросите новый у администратора.")
        return
    await message.answer("✅ Доступ открыт! Давайте настроим, какие вакансии вам присылать.")
    await state.set_state(Setup.include)
    await message.answer(ASK[INCLUDE])


@gate.message(CommandStart(deep_link=True))
async def gate_start_with_code(message: Message, command: CommandObject, db: Database,
                               state: FSMContext, settings: Settings) -> None:
    await try_code(message, command.args or "", db, state, settings)


@gate.message(CommandStart())
async def gate_start(message: Message) -> None:
    await message.answer("👋 Здравствуйте! Это закрытый бот с вакансиями.\n"
                         "Чтобы начать, отправьте <b>код приглашения</b>, который дал вам администратор.")


@gate.message(F.text.regexp(r"^\s*[0-9A-Fa-f]{8}\s*$"))
async def gate_code(message: Message, db: Database, state: FSMContext, settings: Settings) -> None:
    await try_code(message, message.text, db, state, settings)


@gate.message()
async def gate_other(message: Message) -> None:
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
async def start(message: Message, state: FSMContext, me: User, db: Database, settings: Settings) -> None:
    await state.clear()
    if not (await db.get_filter(me.id)).include:
        await state.set_state(Setup.include)
        await message.answer("Давайте настроим фильтр.\n\n" + ASK[INCLUDE])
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


@router.message(F.text)
async def unknown(message: Message, me: User, settings: Settings) -> None:
    await show_menu(message, me, settings, "Не понял 🙂 Выберите действие в меню внизу или нажмите «❓ Помощь».")
