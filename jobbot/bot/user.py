"""Вход по коду, главный экран, «Обо мне», настройки, помощь, голосовые и обычный текст."""
from __future__ import annotations

import logging
import time
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .. import presets as P
from ..ai import AIUnavailable
from ..config import Settings
from ..db import Database, User
from ..service import VacancyService, plural
from ..theme import EFFECT_PARTY, OFF, ON
from . import keyboards as kb
from .common import (
    HELP,
    HELP_MORE,
    NEWYEAR,
    WELCOME,
    Registered,
    answer_picture,
    refresh_menu,
    show,
    typing,
)
from .feed import ABOUT_ASK, About, open_list, save_about
from .search import Search, begin_setup, propose, search_view, shown_cities

log = logging.getLogger(__name__)

# ---------- вход (для тех, у кого ещё нет доступа) ----------
gate = Router(name="gate")
gate.message.filter(Registered(False))
gate.callback_query.filter(Registered(False))

router = Router(name="user")
router.message.filter(Registered(True))
router.callback_query.filter(Registered(True))

CODE = r"^\s*[0-9A-Fa-f]{8}\s*$"
VOICE_SECONDS = 120
_full_notified = -1e9

INTRO = ("👋 <b>Нахожу работу за вас</b>\n\nКруглосуточно читаю десятки Telegram-групп и сайтов с вакансиями и "
         "присылаю только то, что подходит вам: без повторов, спама и мошенников.")


async def greet_new(message: Message, state: FSMContext, service: VacancyService) -> None:
    await answer_picture(message, NEWYEAR if service.theme_for(None).ny else WELCOME,
                         INTRO + "\n\n✅ Доступ открыт. Осталось сказать, что вы ищете, — это три коротких вопроса 👇")
    await begin_setup(message, state, service)


async def try_code(message: Message, code: str, db: Database, state: FSMContext, service: VacancyService) -> None:
    if await db.use_invite(code, message.from_user.id, message.from_user.full_name):
        await greet_new(message, state, service)
    else:
        await message.answer("Код не подошёл 😕 Возможно, им уже воспользовались. Проверьте его или попросите новый.",
                             reply_markup=admin_link(service))


def admin_link(service: VacancyService):
    if not service.admin_username:
        return None
    return kb.link_button("💬 Попросить код", f"https://t.me/{service.admin_username}")


async def open_register(message: Message, db: Database, state: FSMContext, settings: Settings,
                        service: VacancyService) -> None:
    """Открытый режим (ACCESS_MODE=open): любой может пользоваться ботом без кода."""
    global _full_notified
    if await db.count_users() >= settings.max_users:
        await message.answer("😕 Сейчас все места заняты. Попробуйте позже.")
        if time.monotonic() - _full_notified > 3600:
            _full_notified = time.monotonic()
            service.notify_admin(f"Достигнут лимит пользователей ({settings.max_users}). "
                                 "Увеличьте MAX_USERS в .env, если нужно больше.")
        return
    await db.add_user(message.from_user.id, message.from_user.full_name, trial_days=service.trial_days)
    await greet_new(message, state, service)


@gate.message(CommandStart(deep_link=True))
async def gate_start_with_code(message: Message, command: CommandObject, db: Database, state: FSMContext,
                               settings: Settings, service: VacancyService) -> None:
    if settings.access_mode == "open" and not await db.invite_exists(command.args or ""):
        return await open_register(message, db, state, settings, service)
    await try_code(message, command.args or "", db, state, service)


@gate.message(CommandStart())
async def gate_start(message: Message, db: Database, state: FSMContext, settings: Settings,
                     service: VacancyService) -> None:
    if settings.access_mode == "open":
        return await open_register(message, db, state, settings, service)
    await answer_picture(message, NEWYEAR if service.theme_for(None).ny else WELCOME,
                         INTRO + "\n\n🎟 Вход по приглашению: отправьте <b>код</b> — 8 букв и цифр.",
                         admin_link(service))


@gate.message(F.text.regexp(CODE))
async def gate_code(message: Message, db: Database, state: FSMContext, settings: Settings,
                    service: VacancyService) -> None:
    if settings.access_mode == "open" and not await db.invite_exists(message.text):
        return await open_register(message, db, state, settings, service)
    await try_code(message, message.text, db, state, service)


@gate.message()
async def gate_other(message: Message, settings: Settings, service: VacancyService) -> None:
    if settings.access_mode == "open":
        await message.answer("Нажмите /start, чтобы начать 🙂")
        return
    await message.answer("🎟 Бот работает по приглашениям. Отправьте код — 8 букв и цифр.",
                         reply_markup=admin_link(service))


@gate.callback_query()
async def gate_callback(call: CallbackQuery) -> None:
    await call.answer("Сначала нажмите /start", show_alert=True)


# ---------- главный экран ----------
async def home_view(me: User, db: Database, settings: Settings, service: VacancyService) -> tuple[str, object]:
    theme = service.theme_for(me)
    flt = await db.get_filter(me.id)
    fresh = await service.count_new(me)
    jobs = [j.name for j in P.selected_jobs(flt.include)] or [w.strip('*"') for w in flt.include[:3]]
    cities = P.city_names(shown_cities(flt)) or "где угодно"
    lines = [f"{theme.garland}👋 <b>{escape(me.name.split()[0] if me.name.split() else 'Здравствуйте')}</b>"]
    if theme.countdown():
        lines.append(theme.countdown())
    lines.append("")
    if me.paused:
        lines.append("⏸ <b>Поиск на паузе</b> — вакансии не присылаю")
    else:
        lines.append("🟢 <b>Поиск включён</b>")
    lines.append(f"🎯 {escape(', '.join(jobs[:3]))}{'…' if len(jobs) > 3 else ''} · {cities}")
    lines.append(f"📬 Новых вакансий: <b>{fresh}</b>" if fresh else "📬 Новых вакансий пока нет")
    f = await db.funnel(me.id)
    if f["total"]:
        talks = f.get("interview", 0) + f.get("offer", 0)
        lines.append(f"✅ Откликов: {f['total']}" +
                     (f" · 🎤 {talks} {plural(talks, 'собеседование', 'собеседования', 'собеседований')}" if talks else ""))
    if theme.ny and me.goal:
        lines.append(f"🌟 Цель: {escape(me.goal)}")
    if me.access_until and me.id != settings.admin_id:
        until = time.strftime("%d.%m.%Y", time.gmtime(me.access_until + service.tz_offset * 3600))
        lines.append(f"🎟 Доступ до {until}")
    lines += ["", "<i>Хотите изменить поиск? Просто напишите, какую работу ищете.</i>"]
    markup = kb.home_kb(me, me.id == settings.admin_id, theme, fresh)
    if me.access_until and me.id != settings.admin_id:
        markup.inline_keyboard.append([kb.btn("🎟 Продлить доступ", "pay:home")])
    return "\n".join(lines), markup


async def open_home(event: Message | CallbackQuery, state: FSMContext, me: User, db: Database, settings: Settings,
                    service: VacancyService) -> None:
    await state.clear()
    if (await db.get_filter(me.id)).is_empty():
        return await begin_setup(event, state, service)
    if isinstance(event, Message) and me.menu_ver != kb.menu_version(service.theme_for(me)):
        await refresh_menu(event, me, service, db, "🎄 Включаю новогоднее настроение!" if service.theme_for(me).ny
                           else "Обновил кнопки внизу 👇")
    text, markup = await home_view(me, db, settings, service)
    await show(event, text, markup)


@router.message(CommandStart())
@router.message(Command("menu"))
@router.message(F.text.in_(kb.HOME_TEXTS))
async def home_text(message: Message, state: FSMContext, me: User, db: Database, settings: Settings,
                    service: VacancyService) -> None:
    await open_home(message, state, me, db, settings, service)


@router.callback_query(F.data == "go:home")
async def home_open(call: CallbackQuery, state: FSMContext, me: User, db: Database, settings: Settings,
                    service: VacancyService) -> None:
    await open_home(call, state, me, db, settings, service)


@router.callback_query(F.data == "noop")
async def noop(call: CallbackQuery) -> None:
    await call.answer()


# ---------- пауза ----------
async def toggle_pause(db: Database, me: User) -> str:
    me.paused = not me.paused
    await db.set_paused(me.id, me.paused)
    return "⏸ Пауза. Вакансии не присылаю" if me.paused else "▶️ Поиск снова включён"


@router.callback_query(F.data == "go:pause")
async def pause_button(call: CallbackQuery, me: User, db: Database, settings: Settings,
                       service: VacancyService) -> None:
    toast = await toggle_pause(db, me)
    text, markup = await home_view(me, db, settings, service)
    await show(call, text, markup, toast)


@router.message(F.text.in_({kb.OLD_PAUSE, kb.OLD_RESUME}))
async def pause_text(message: Message, state: FSMContext, me: User, db: Database, settings: Settings,
                     service: VacancyService) -> None:
    await message.answer(await toggle_pause(db, me))
    await open_home(message, state, me, db, settings, service)


# ---------- помощь ----------
def help_kb(service: VacancyService):
    rows = [[kb.btn(title, f"hp:{key}")] for key, (title, _) in HELP_MORE.items()]
    if service.admin_username:
        rows.append([kb.url_btn("💬 Написать админу", f"https://t.me/{service.admin_username}")])
    return kb.markup(rows + [[kb.HOME]])


@router.message(Command("help"))
@router.message(F.text == kb.OLD_HELP)
async def help_text(message: Message, state: FSMContext, service: VacancyService) -> None:
    await state.clear()
    await message.answer(HELP, reply_markup=help_kb(service))


@router.callback_query(F.data == "go:help")
async def help_open(call: CallbackQuery, service: VacancyService) -> None:
    await show(call, HELP, help_kb(service))


@router.callback_query(F.data.startswith("hp:"))
async def help_more(call: CallbackQuery) -> None:
    item = HELP_MORE.get(call.data.split(":")[1])
    if item is None:
        return await call.answer()
    await show(call, item[1], kb.markup([[kb.btn("🎯 Мой поиск", "s:home"), kb.btn("‹ Помощь", "go:help")]]))


# ---------- обо мне ----------
def about_view(me: User, service: VacancyService) -> tuple[str, object]:
    about = f"<blockquote>{escape(me.about)}</blockquote>" if me.about else "Пока пусто."
    text = (f"🙋 <b>Обо мне</b>\n\n{about}\n\n"
            "По этому тексту AI пишет отклики от вашего имени и готовит к собеседованию. Работодатели его не видят.")
    rows = [[kb.btn("✏️ Изменить" if me.about else "✏️ Заполнить", "about:edit", kb.BLUE)]]
    if service.ai_on and me.about:
        rows.append([kb.btn("🧩 Чего мне не хватает?", "cv:tips")])
    return text, kb.markup(rows + [[kb.HOME]])


@router.callback_query(F.data == "go:about")
async def about_open(call: CallbackQuery, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    await show(call, *about_view(me, service))


@router.message(F.text == kb.OLD_PROFILE)
@router.message(Command("profile"))
async def about_command(message: Message, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    await show(message, *about_view(me, service))


@router.callback_query(F.data == "about:edit")
async def about_edit(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(About.waiting)
    await show(call, ABOUT_ASK, kb.markup([[kb.btn("‹ Отмена", "go:about")]]))


# ---------- настройки ----------
def settings_view(me: User, settings: Settings, service: VacancyService) -> tuple[str, object]:
    theme = service.theme_for(me)
    text = (f"{theme.garland}⚙️ <b>Настройки</b>\n\n"
            f"🔔 <b>Присылать</b> — {kb.DELIVERY.get(me.delivery, kb.DELIVERY['now'])[1]}\n"
            "🌙 <b>Не беспокоить</b> — ночные вакансии придут утром одним списком\n\n"
            "Всё уже настроено, менять не обязательно.")
    owner = me.id == settings.admin_id
    if owner:
        text += "\n🚀 <b>Отклики</b> — пишу работодателям от вашего имени и прикладываю резюме"
    return text, kb.settings_kb(me, service.quiet_hours(me), theme, owner)


def reports_view(me: User, settings: Settings, service: VacancyService) -> tuple[str, object]:
    text = ("📊 <b>Отчёты и оформление</b>\n\n"
            f"🏆 <b>Утренний топ-5</b> — лучшее за сутки в {settings.digest_hour:02d}:00"
            f"{' (нужен AI)' if not service.ai_on else ' (входит в подборку)' if me.delivery != 'now' else ''}\n"
            f"📊 <b>Итоги недели</b> — по воскресеньям в {settings.weekly_hour:02d}:00\n"
            "⏰ <b>Спрашивать об ответе</b> — через 6 дней после отклика")
    return text, kb.reports_kb(me, service.theme_for(me))


@router.callback_query(F.data == "nt:more")
async def reports_open(call: CallbackQuery, me: User, settings: Settings, service: VacancyService) -> None:
    await show(call, *reports_view(me, settings, service))


@router.message(F.text.in_({kb.OLD_NOTIFY, kb.OLD_NOTIFY2}))
@router.message(Command("settings"))
async def settings_text(message: Message, state: FSMContext, me: User, settings: Settings,
                        service: VacancyService) -> None:
    await state.clear()
    await show(message, *settings_view(me, settings, service))


@router.callback_query(F.data == "go:settings")
async def settings_open(call: CallbackQuery, me: User, settings: Settings, service: VacancyService) -> None:
    await show(call, *settings_view(me, settings, service))


@router.callback_query(F.data.in_({"nt:digest", "nt:weekly", "nt:remind"}))
async def settings_toggle(call: CallbackQuery, db: Database, me: User, settings: Settings,
                          service: VacancyService) -> None:
    flag = call.data.split(":")[1]
    value = not getattr(me, flag)
    await db.set_flag(me.id, flag, value)
    setattr(me, flag, value)
    await show(call, *reports_view(me, settings, service), "Включил" if value else "Выключил")


@router.callback_query(F.data == "nt:when")
async def delivery_open(call: CallbackQuery, me: User) -> None:
    await show(call, "🔔 <b>Как присылать вакансии?</b>\n\nСразу — чтобы откликнуться первым. Подборкой — чтобы "
                     "телефон не отвлекал: всё придёт одним списком.", kb.delivery_kb(me.delivery))


@router.callback_query(F.data.startswith("nt:w:"))
async def delivery_set(call: CallbackQuery, db: Database, me: User, settings: Settings,
                       service: VacancyService) -> None:
    value = call.data.split(":")[2]
    if value not in kb.DELIVERY:
        return await call.answer()
    me.delivery = value
    await db.update_user(me.id, delivery=value)
    if slot := service.slot(me):                # сегодняшнее время уже прошло — начнём со следующего
        await db.kv_set(f"slot:{me.id}", slot)
    await show(call, *settings_view(me, settings, service), "Сохранил")


@router.callback_query(F.data == "nt:night")
async def night_open(call: CallbackQuery, me: User, service: VacancyService) -> None:
    await show(call, "🌙 <b>Когда не беспокоить?</b>\n\nВакансии, которые выйдут в это время, придут утром одним "
                     "списком.", kb.night_kb(me.quiet, service.quiet_hours(me)))


@router.callback_query(F.data.startswith("nt:q:"))
async def night_set(call: CallbackQuery, db: Database, me: User, settings: Settings,
                    service: VacancyService) -> None:
    value = call.data[len("nt:q:"):]
    if value == "off":
        me.quiet = False
    else:
        me.q_from, me.q_to = (int(x) % 24 for x in value.split(":"))
        me.quiet = True
    await db.update_user(me.id, quiet=me.quiet, q_from=me.q_from, q_to=me.q_to)
    await show(call, *settings_view(me, settings, service), "Сохранил")


async def set_theme(call: CallbackQuery, db: Database, me: User, service: VacancyService, on: bool) -> None:
    """Новогодний режим для себя: меняет оформление и кнопки внизу."""
    me.theme = ON if on else OFF
    await db.update_user(me.id, theme=me.theme)
    await call.answer("🎄 С наступающим!" if on else "Новогодний режим выключен")
    if on:
        await answer_picture(call.message, NEWYEAR, "🎄 <b>Новогодний режим включён!</b>\n\nГирлянды, предсказания, "
                                                    "подарок дня и итоги года — в «🎄 Меню» → «🎄 Новый год».")
        await refresh_menu(call.message, me, service, db, "Кнопки внизу тоже нарядились 👇", EFFECT_PARTY)
    else:
        await refresh_menu(call.message, me, service, db, "Вернул обычное оформление. Включить снова — «⚙️ Настройки».")


@router.callback_query(F.data == "nt:theme")
async def theme_toggle(call: CallbackQuery, db: Database, me: User, settings: Settings,
                       service: VacancyService) -> None:
    await set_theme(call, db, me, service, not service.theme_for(me).ny)
    text, markup = reports_view(me, settings, service)
    await call.message.answer(text, reply_markup=markup)


# ---------- голосовые, фото и обычный текст ----------
@router.message(F.voice | F.audio)
async def voice(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    """Голосовое сообщение превращаем в текст и дальше понимаем так же, как написанное."""
    sound = message.voice or message.audio
    if not (service.ai_on and service.ai.has_voice()):
        await message.answer("Голосовые пока не понимаю 🙂 Напишите, пожалуйста, текстом.")
        return
    if (sound.duration or 0) > VOICE_SECONDS:
        await message.answer("Слишком длинно 🙂 Уложитесь, пожалуйста, в две минуты.")
        return
    await typing(message)
    try:
        data = await message.bot.download(sound)
        text = (await service.ai.transcribe(data.read())).strip()
    except (AIUnavailable, TelegramAPIError, OSError) as e:
        log.info("Голосовое не распознано: %s", e)
        text = ""
    if not text:
        await message.answer("Не расслышал 😕 Попробуйте ещё раз или напишите текстом.")
        return
    await message.answer(f"🎙 <i>{escape(text[:1000])}</i>")
    await understand_text(message, text[:1500], state, db, me, service)


async def understand_text(message: Message, text: str, state: FSMContext, db: Database, me: User,
                          service: VacancyService) -> None:
    if await state.get_state() == About.waiting.state:
        return await save_about(message, text, state, db, me, service)
    if await propose(message, state, db, me, service, text):
        return
    if await state.get_state() == Search.text.state:
        await message.answer("Не понял, какая профессия нужна 🙂 Назовите её, например «бухгалтер».",
                             reply_markup=kb.markup([[kb.btn("🎛 Выбрать кнопками", "w:start", kb.BLUE)]]))
        return
    await message.answer("Не понял 🙂 Напишите, какую работу ищете, например «бухгалтер в Астане», "
                         "или выберите кнопками.",
                         reply_markup=kb.markup([[kb.btn("🎛 Выбрать кнопками", "w:start", kb.BLUE)],
                                                 [kb.btn("🎯 Мой поиск", "s:home"), kb.HOME]]))


SHOW_WORDS = {"да", "ага", "показать", "покажи", "yes", "вакансии", "вакансия", "работа"}
HELLO_WORDS = {"привет", "здравствуйте", "салем", "сәлем", "hi", "hello", "спасибо", "рахмет", "меню"}


@router.message(F.text.lower().strip(" !.").in_(SHOW_WORDS))
async def show_words(message: Message, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    await open_list(message, me, service)


@router.message(F.text.lower().strip(" !.").in_(HELLO_WORDS))
async def hello_words(message: Message, state: FSMContext, me: User, db: Database, settings: Settings,
                      service: VacancyService) -> None:
    await open_home(message, state, me, db, settings, service)


@router.message(F.text & ~F.text.startswith("/"))
async def any_text(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    """Любой текст — это описание поиска: ничего открывать не нужно."""
    await understand_text(message, message.text.strip()[:1500], state, db, me, service)


@router.message()
async def anything(message: Message, state: FSMContext, me: User, db: Database, service: VacancyService) -> None:
    if message.text or message.photo or message.document or message.sticker or message.video:
        await message.answer("Такое я не понимаю 🙂 Напишите текстом, какую работу ищете, или откройте меню.",
                             reply_markup=kb.markup([[kb.btn("🎯 Мой поиск", "s:home"), kb.HOME]]))


@router.callback_query()
async def old_button(call: CallbackQuery, state: FSMContext, me: User, db: Database,
                     service: VacancyService) -> None:
    """Кнопки из сообщений прошлых версий: вместо тишины — нужный экран."""
    data = call.data or ""
    if data == "recent":
        return await open_list(call, me, service)
    if data.startswith(("setup:", "prof:", "addkind", "delw:", "nt:salary")):
        text, markup = await search_view(db, me.id, service)
        return await show(call, text, markup, "Эта кнопка обновилась")
    await call.answer("Эта кнопка из старого сообщения. Откройте «🏠 Меню» внизу.", show_alert=True)
