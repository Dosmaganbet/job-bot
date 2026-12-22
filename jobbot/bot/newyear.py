"""🎄 Новогодний режим: подарок дня, предсказание, итоги года, цель и поздравление 1 января."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from html import escape
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, Message

from ..db import Database, User
from ..formatting import clean_title
from ..sender import Outgoing
from ..service import VacancyService, plural
from ..theme import EFFECT_PARTY, days_left, next_year, pick
from . import keyboards as kb
from .common import ASSETS, NEWYEAR, Registered, answer_effect, show
from .user import set_theme

router = Router(name="newyear")
router.message.filter(Registered(True))
router.callback_query.filter(Registered(True))


class Goal(StatesGroup):
    waiting = State()


PREDICTIONS = (
    "Рекрутер ответит быстрее, чем вы успеете налить чай.",
    "Вас ждёт собеседование, после которого захочется позвонить и рассказать.",
    "Тестовое задание окажется короче, чем вы боялись, а оффер — приятнее.",
    "Один смелый отклик изменит больше, чем десять осторожных.",
    "Скоро вас спросят: «Когда сможете выйти?»",
    "Знакомый случайно подскажет место, о котором не писали нигде.",
    "Навык, который вы давно откладывали, окажется тем самым плюсом в резюме.",
    "Вам назовут зарплату выше, чем вы собирались попросить. Не удивляйтесь вслух.",
    "Отказ, который придёт в этом году, освободит место для лучшего предложения.",
    "В новом году понедельники станут подозрительно приятными.",
    "Вас позовут туда, куда вы стеснялись откликнуться. Откликнитесь.",
    "Начальник, который ценит людей, уже ищет именно вас.",
    "На собеседовании зададут вопрос, ответ на который вы повторите сегодня вечером.",
    "Письмо, которое вы ждёте, придёт, как только вы перестанете обновлять почту.",
    "Ваш опыт, который казался мелочью, окажется решающим.",
    "Скоро понадобится новая рамка — для первого большого результата.",
    "Коллеги в новой команде будут звать на обед, а не на срочный созвон.",
    "Вас попросят рассказать о себе — и вы сделаете это блестяще.",
    "Удача любит тех, кто откликается в первый час.",
    "В этом году вы будете отказывать компаниям, а не они вам.",
    "Английский внезапно пригодится. И окажется лучше, чем вы думали.",
    "Проект, сделанный «для себя», заметит нужный человек.",
    "К весне вы будете советовать другим, как искать работу.",
    "Год начнётся с хороших новостей. Держите телефон рядом.",
)
TIPS = (
    "Откликайтесь в первые два часа: первых кандидатов читают внимательнее.",
    "Первая строка отклика решает всё. Начните с навыка из вакансии, а не с «Здравствуйте, меня заинтересовала…».",
    "Замените «ответственный и коммуникабельный» на один факт с цифрой.",
    "Нет опыта — покажите учебный проект: ссылка сильнее слов.",
    "Перед собеседованием откройте сайт компании и придумайте два вопроса. Так делает один из десяти.",
    "Не ответили неделю? Вежливо напишите ещё раз — это нормально и часто работает.",
    "Называя зарплату, говорите сумму и замолкайте. Пауза — тоже аргумент.",
    "Подходите на 60–70% требований — откликайтесь. Список в вакансии почти всегда с запасом.",
    "Резюме в одну страницу читают до конца, в три — почти никогда.",
    "Скажите знакомым, что ищете работу: через них приходит заметная часть предложений.",
    "Запишите свой рассказ о себе на диктофон и послушайте. Минуты достаточно, чтобы стало лучше.",
    "Поставьте себе норму: два отклика в день. За месяц это шестьдесят шансов.",
    "Проверьте фото и ник в Telegram: работодатель увидит их раньше резюме.",
    "После собеседования напишите короткое «спасибо». Мелочь, а запоминают.",
)
GOALS = ("Найти работу мечты", "Получить первый оффер", "Зарабатывать больше", "Сменить профессию")


# ---------- главный новогодний экран ----------
def home_view(me: User, service: VacancyService) -> tuple[str, object]:
    theme = service.theme_for(me)
    year = next_year(service.today())
    n = days_left(service.today())
    lines = [f"{theme.garland}🎄 <b>Новый год</b>", "", theme.countdown() or f"🎆 Впереди {year} год!"]
    if n:
        full = 31 - min(31, n)                          # полоска декабря: сколько прошло до праздника
        lines.append("❄️" * round(full / 31 * 10) + "▫️" * (10 - round(full / 31 * 10)))
    lines += ["", "🎁 Каждый день здесь новый подарок и новое предсказание."]
    if me.goal:
        lines += ["", f"🌟 Ваша цель на {year}: <b>{escape(me.goal)}</b>"]
    ended = year - 1
    return "\n".join(lines), kb.markup([
        [kb.btn("🎁 Подарок дня", "ny:gift", kb.RED), kb.btn("🔮 Предсказание", "ny:fate", kb.BLUE)],
        [kb.btn(f"📊 Мои итоги {ended}", "ny:year"), kb.btn(f"🌟 Цель на {year}", "ny:goal")],
        [kb.btn("🚫 Выключить режим", "ny:off"), kb.HOME],
    ])


@router.callback_query(F.data == "ny:home")
async def ny_home(call: CallbackQuery, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    await show(call, *home_view(me, service))


@router.callback_query(F.data.in_({"ny:off", "ny:on"}))
async def ny_switch(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    await set_theme(call, db, me, service, call.data == "ny:on")


BACK = kb.btn("‹ Новый год", "ny:home")


# ---------- подарок и предсказание ----------
@router.callback_query(F.data == "ny:gift")
async def ny_gift(call: CallbackQuery, me: User, service: VacancyService) -> None:
    """Каждый день: совет и одна из лучших вакансий недели, на которую человек ещё не откликался."""
    today = service.today()
    tip = pick(TIPS, me.id, today, "tip")
    best = [m for m, score, _ in await service.week_top(me.id, 10)
            if score >= 7 and not await service.db.is_applied(me.id, m.chat_id, m.message_id)][:5]
    text = f"🎁 <b>Подарок на {today:%d.%m}</b>\n\n💡 {tip}"
    rows = [[BACK]]
    if best:
        m = pick(tuple(best), me.id, today, "gift")
        text += f"\n\nИ вакансия, на которую стоит откликнуться:\n<b>{escape(await service.title_of(m))}</b>"
        rows.insert(0, [kb.btn("🎁 Открыть вакансию", f"ny:v:{m.chat_id}:{m.message_id}", kb.GREEN)])
    else:
        text += "\n\nЗавтра будет новый подарок."
    await show(call, text, kb.markup(rows), "🎁")


@router.callback_query(F.data.startswith("ny:v:"))
async def ny_vacancy(call: CallbackQuery, me: User, service: VacancyService) -> None:
    _, _, chat_id, message_id = call.data.split(":")
    m = await service.db.get_message(int(chat_id), int(message_id))
    if m is None:
        return await call.answer("Этой вакансии уже нет", show_alert=True)
    text, markup, _ = await service.card(me, m)
    await call.answer()
    await call.message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "ny:fate")
async def ny_fate(call: CallbackQuery, me: User, service: VacancyService, bot: Bot) -> None:
    fate = pick(PREDICTIONS, me.id, service.today(), "fate")
    year = next_year(service.today())
    share = share_url(await bot_link(bot), f"🔮 Моё предсказание на {year} год: {fate}")
    await show(call, f"🔮 <b>Предсказание</b>\n\n<blockquote>{fate}</blockquote>\n\nНовое — завтра.",
               kb.markup([[kb.url_btn("💌 Поделиться", share)], [BACK]]), "🔮")


async def bot_link(bot: Bot) -> str:
    return f"https://t.me/{(await bot.me()).username}"


def share_url(link: str, text: str) -> str:
    return f"https://t.me/share/url?url={quote(link)}&text={quote(text)}"


# ---------- итоги года ----------
async def year_view(me: User, db: Database, service: VacancyService, link: str) -> tuple[str, object]:
    today = service.today()
    year = next_year(today) - 1
    start = int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp()) - service.tz_offset * 3600
    joined = datetime.fromtimestamp(me.joined_at + service.tz_offset * 3600, tz=timezone.utc).date()
    end = date(year, 12, 31) if today.year > year else today
    days = (end - max(joined, date(year, 1, 1)) + timedelta(days=1)).days
    f = await db.funnel(me.id, start)
    talks, offers = f.get("interview", 0) + f.get("offer", 0), f.get("offer", 0)
    st = await service.week_stats(me.id, 30)
    lines = [f"{service.theme_for(me).garland}📊 <b>Ваш {year} год</b>", ""]
    if days > 0:
        lines.append(f"📅 Вместе {days} {plural(days, 'день', 'дня', 'дней')}")
    lines.append(f"📨 Вакансий за последний месяц: <b>{st['total']}</b>" +
                 (f", из них отличных — {st['good']}" if st["good"] else ""))
    lines.append(f"✅ Откликов за год: <b>{f['total']}</b>")
    if talks:
        lines.append(f"🎤 Собеседований: <b>{talks}</b>")
    if offers:
        lines.append(f"🎉 Офферов: <b>{offers}</b>")
    if st["skills"]:
        lines.append("🛠 Навык месяца: <b>" + escape(st["skills"][0][0]) + "</b>")
    applied = await db.list_applied(me.id, 1)
    if applied:
        lines.append(f"📌 Последний отклик: {escape(clean_title(await service.title_of(applied[0][0]), 60))}")
    lines.append("")
    if offers:
        lines.append("Вы сделали это. Год точно удался! 🏆")
    elif talks:
        lines.append("Вас уже зовут на собеседования — до оффера один шаг.")
    elif f["total"]:
        lines.append("Начало положено: каждый отклик приближает к ответу «Вы нам подходите».")
    else:
        lines.append("Откликов пока не было. Первый можно сделать прямо сейчас — это лучший подарок себе.")
    count = f"{f['total']} {plural(f['total'], 'отклик', 'отклика', 'откликов')}"
    talked = f", {talks} {plural(talks, 'собеседование', 'собеседования', 'собеседований')}" if talks else ""
    share = share_url(link, f"📊 Мои итоги {year}: {count}{talked}{', оффер 🎉' if offers else ''}. Ищу работу с ботом:")
    rows = [[kb.url_btn("💌 Поделиться итогами", share)] if f["total"] else
            [kb.btn("👀 Смотреть вакансии", "b:l:auto:0", kb.BLUE)], [BACK]]
    return "\n".join(lines), kb.markup(rows)


@router.callback_query(F.data == "ny:year")
async def ny_year(call: CallbackQuery, me: User, db: Database, service: VacancyService, bot: Bot) -> None:
    await show(call, *await year_view(me, db, service, await bot_link(bot)))


# ---------- цель ----------
@router.callback_query(F.data == "ny:goal")
async def goal_open(call: CallbackQuery, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.set_state(Goal.waiting)
    year = next_year(service.today())
    rows = [[kb.btn(g, f"ny:g:{i}")] for i, g in enumerate(GOALS)]
    if me.goal:
        rows.append([kb.btn("🗑 Убрать цель", "ny:g:x")])
    await show(call, f"🌟 <b>Цель на {year} год</b>\n\nВыберите или напишите свою. Она будет на главном экране, "
                     "а 1 января я о ней напомню.", kb.markup(rows + [[BACK]]))


@router.callback_query(F.data.startswith("ny:g:"))
async def goal_pick(call: CallbackQuery, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    await state.clear()
    i = call.data.split(":")[2]
    me.goal = GOALS[int(i)] if i.isdigit() and int(i) < len(GOALS) else ""
    await db.update_user(me.id, goal=me.goal)
    await show(call, *home_view(me, service), "🌟 Пусть сбудется!" if me.goal else "Убрал")


@router.message(Goal.waiting, F.text & ~F.text.in_(kb.MENU_TEXTS) & ~F.text.startswith("/"))
async def goal_text(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    await state.clear()
    me.goal = " ".join(message.text.split())[:120]
    await db.update_user(me.id, goal=me.goal)
    await answer_effect(message, "🌟 Записал. Пусть сбудется!", EFFECT_PARTY)
    text, markup = home_view(me, service)
    await message.answer(text, reply_markup=markup)


# ---------- поздравление ----------
GREETING_HOURS = range(10, 22)


async def greet_new_year(db: Database, service: VacancyService) -> int:
    """1 января днём, один раз: поздравление всем, у кого включён новогодний режим."""
    today = service.today()
    if (today.month, today.day) != (1, 1) or service.local_hour() not in GREETING_HOURS:
        return 0
    key = f"ny_greeting:{today.year}"
    if await db.kv_get(key):
        return 0
    await db.kv_set(key, str(int(time.time())))
    n = 0
    for u in (await db.active_users()).values():
        if not service.theme_for(u).ny:
            continue
        name = escape(u.name.split()[0]) if u.name.split() else ""
        goal = f"\n\n🌟 Ваша цель на {today.year}: <b>{escape(u.goal)}</b>. Я помогу." if u.goal else \
            "\n\nПусть работа будет такой, чтобы понедельники радовали. А я продолжу искать."
        service.sender.put(Outgoing(u.id, f"🎆 <b>{name + ', с' if name else 'С'} Новым {today.year} годом!</b>{goal}",
                                    photo=FSInputFile(ASSETS / NEWYEAR), effect=EFFECT_PARTY,
                                    markup=kb.markup([[kb.btn("🎁 Первый подарок года", "n:ny:gift", kb.RED)],
                                                      [kb.btn("📊 Итоги прошлого года", "n:ny:year")]])))
        n += 1
    return n
