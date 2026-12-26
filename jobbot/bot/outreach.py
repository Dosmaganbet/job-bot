"""«🚀 Отклики» и «📎 Моё резюме» — только для владельца (ADMIN_ID).

Фильтр OWNER стоит и на всём разделе, и в каждом обработчике: чужое нажатие сюда не попадает, даже если человек
подделает кнопку. Вся логика — в jobbot/outreach.py, здесь только экраны."""
from __future__ import annotations

import contextlib
import logging
import re
import time
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, Message

from ..ai import AIUnavailable
from ..cv import CV_NAME, LANGS, MAX_BYTES, BadPdf
from ..db import Application, Database, User
from ..formatting import Contact, find_contact
from ..outreach import (
    AUTO_SCORES,
    CONTACT_DAYS,
    DELAYS,
    LIMIT_DEFAULT,
    LIMIT_MAX,
    LIMITED,
    MAIL_MAX,
    PACK_SCORE,
    SENDABLE,
    UNSURE,
    WINDOWS,
    Found,
    NoText,
    Outreach,
    contact_label,
)
from ..reply import TEXT_LIMIT, shorten, utf16
from ..service import VacancyService, plural
from . import keyboards as kb
from .common import IsAdmin, replace, show, typing
from .feed import AI_BUSY, AI_PER_DAY, GONE, ai_allowed

log = logging.getLogger(__name__)

OWNER = IsAdmin()
router = Router(name="outreach")
router.message.filter(OWNER)
router.callback_query.filter(OWNER)

TEXT = F.text & ~F.text.in_(kb.MENU_TEXTS) & ~F.text.startswith("/")
HOURS = (9, 11, 13, 15, 17, 18, 19, 21)
MAIL_LIMITS = (0, 3, 5, 10, 15, MAIL_MAX)
DELAY_LABELS = {0: "⚡️ Сразу", 5: "⏱ Через 5 минут", 30: "🕰 Через 30 минут"}
DELAY_SHORT = {0: "сразу", 5: "5 мин", 30: "30 мин"}
STOPPED = "Отклики остановлены. Сначала нажмите «▶️ Снова включить»."
# пароль приложения Google: 16 букв, обычно четырьмя группами
APP_PASSWORD = re.compile(r"\s*[a-z]{4}(?:\s?[a-z]{4}){3}\s*", re.I)
FLAGS = {"ru": "🇷🇺", "en": "🇬🇧"}
OLD = "Этот отклик уже обработан."
BACK = kb.btn("‹ Отклики", "otk:home")


class Edit(StatesGroup):
    waiting = State()        # владелец пишет свой текст отклика


class Cv(StatesGroup):
    waiting = State()        # ждём PDF, язык уже выбран
    lang = State()           # PDF прислали, ждём язык


def app_id(call: CallbackQuery) -> int:
    part = call.data.split(":")[2]
    return int(part) if part.isdigit() else 0


async def mine(call: CallbackQuery, db: Database) -> Application | None:
    """Отклик из кнопки — только если он принадлежит нажавшему."""
    a = await db.get_application(app_id(call))
    return a if a and a.user_id == call.from_user.id else None


# ---------- главный экран раздела ----------
async def home_view(o: Outreach) -> tuple[str, object]:
    me = await o.user()
    opt = o.opt
    ready, queue, hand = len(await o.drafts()), len(await o.queue()), len(await o.hand())
    lines = [f"{o.service.theme_for(me).garland}🚀 <b>Отклики от моего имени</b>", ""]
    if opt.stop:
        lines += [f"⛔️ <b>Остановлено:</b> {escape(opt.stop)}. Ничего не отправляю.", ""]
    mail_too = " и на вашу же почту" if o.mail_on else ""
    lines.append(f"🧪 <b>Тестовый режим:</b> отклики приходят вам в «Избранное»{mail_too}, работодатели ничего не получают"
                 if opt.test else "✅ <b>Отправляю работодателям</b> по-настоящему")
    lines += o.account_lines()
    lines.append(o.mail_line())
    gaps = o.missing(me)
    lines += [f"❗️ {text}" for text, _ in gaps]
    start, end = o.window
    today = f"Telegram {await o.used_today()} из {opt.limit}" + (
        f", почта {await o.used_today('email')} из {opt.mail_limit}" if o.mail_on else "")
    lines += ["", f"📨 Сегодня отправлено: {today}" + (f" · в очереди {queue}" if queue else ""),
              f"🕕 Отправляю с {start}:00 до {end}:00, пачка в {opt.hour:02d}:00",
              "🤖 Автомат: " + (f"включён, отправляет {DELAYS[opt.delay]}, оценка от {opt.auto_score}" if opt.auto else "выключен")]
    if me and me.paused:
        lines.append("⏸ Поиск на паузе: новые вакансии не ищу, поэтому и новых откликов нет. Включить можно в «🏠 Меню»")
    total = ready + queue
    rows = [[kb.btn(*b, kb.BLUE)] for _, b in gaps if b]
    if opt.stop:
        rows.append([kb.btn("▶️ Снова включить", "otk:resume", kb.GREEN)])
    mail = kb.btn("✉️ Отправить пробное письмо себе", "otk:mail:test") if o.mailer.ready else \
        kb.btn("✉️ Как подключить почту", "otk:mail")
    rows += [[kb.btn("📬 Готовые отклики" + (f" · {total}" if total else ""), "otk:pack", None if gaps else kb.BLUE)],
             [kb.btn(f"📇 Откликнуться самому · {hand}", "otk:hand")] if hand else [],
             [kb.btn("🧪 Тест: включён" if opt.test else "🧪 Тест: выключен", "otk:mode"),
              kb.btn(f"🤖 Автомат: {DELAY_SHORT[opt.delay] if opt.auto else 'выкл'}", "otk:auto", kb.GREEN if opt.auto else None)],
             [kb.btn(f"🕕 Часы: {start}–{end}", "otk:hour"),
              kb.btn(f"🔢 Лимиты: {opt.limit} и {opt.mail_limit}" if o.mailer.ready else f"🔢 Лимит: {opt.limit}", "otk:lim")],
             [kb.btn("❓ Почему нет откликов", "otk:why")],
             [mail],
             [kb.btn("📎 Моё резюме", "cv:home")] if o.cv.any() else [],      # нет файла — кнопка «Загрузить» уже сверху
             [o.stop_button()],
             [kb.btn("‹ Настройки", "go:settings"), kb.HOME]]
    return "\n".join(lines), kb.markup(rows)


@router.callback_query(OWNER, F.data == "otk:home")
async def home_open(call: CallbackQuery, state: FSMContext, outreach: Outreach) -> None:
    await state.clear()
    await show(call, *await home_view(outreach))


# ---------- остановить и включить ----------
@router.callback_query(OWNER, F.data == "otk:why")
async def why_open(call: CallbackQuery, outreach: Outreach) -> None:
    text, _ = await outreach.why()
    await show(call, f"❓ <b>Почему нет откликов</b>\n\n{text}",
               kb.markup([[kb.btn("🤖 Изменить оценку", "otk:auto")], [kb.btn("📇 Откликнуться самому", "otk:hand")],
                          [outreach.stop_button()], [BACK]]))


@router.callback_query(OWNER, F.data == "otk:stop")
async def stop_all(call: CallbackQuery, state: FSMContext, outreach: Outreach) -> None:
    n = await outreach.stop()                       # сначала останавливаем, потом рисуем
    await state.clear()
    back = f" {n} {plural(n, 'отклик вернулся', 'отклика вернулись', 'откликов вернулись')} в черновики." if n else ""
    await show(call, *await home_view(outreach), "⛔️ Остановил. Ничего не отправляю." + back)


@router.callback_query(OWNER, F.data == "otk:resume")
async def resume_ask(call: CallbackQuery, outreach: Outreach) -> None:
    limited = outreach.opt.stop == LIMITED
    text = (f"▶️ <b>Включить отклики снова?</b>\n\nПочему остановлено: {escape(outreach.opt.stop or 'уже работает')}.\n\n" +
            ("⚠️ Сначала спросите @SpamBot, снято ли ограничение. Если нет, аккаунт могут ограничить надолго.\n\n"
             if limited else "") + "Сразу ничего не уйдёт: отклики лежат в черновиках, автомат выключен.")
    await show(call, text, kb.markup([[kb.btn("▶️ Да, включить", "otk:resume:ok", kb.GREEN)],
                                      [kb.url_btn("Открыть @SpamBot", "https://t.me/SpamBot")] if limited else [],
                                      [outreach.stop_button()], [BACK]]))


@router.callback_query(OWNER, F.data == "otk:resume:ok")
async def resume(call: CallbackQuery, outreach: Outreach) -> None:
    await outreach.set(stop="")
    await show(call, *await home_view(outreach), "▶️ Отклики снова включены")


# ---------- режимы ----------
@router.callback_query(OWNER, F.data == "otk:mode")
async def mode_open(call: CallbackQuery, outreach: Outreach) -> None:
    if outreach.opt.test:
        where = ": из Telegram — в «Избранное», письма — на вашу же почту. В каждом есть пометка, кому он ушёл бы. " \
            if outreach.mail_on else " в «Избранное» с пометкой, кому они ушли бы. "
        text = (f"🧪 <b>Тестовый режим включён</b>\n\nОтклики приходят вам{where}"
                "Паузы, лимит и часы работают как настоящие.\n\nПосмотрите несколько откликов: верны ли факты, открывается ли "
                "файл. Когда всё нравится, включите настоящую отправку.\n\n⚠️ После этого отклики с вашим резюме будут "
                "получать живые люди. Отозвать отправленное я не смогу.\n\n" + "\n".join(outreach.account_lines()))
        rows = [[kb.btn("✅ Включить настоящую отправку", "otk:mode:r", kb.GREEN)]]
    else:
        text = ("✅ <b>Настоящая отправка включена</b>\n\nОтклики получают работодатели. В тестовом режиме они снова будут "
                "приходить только вам, в том числе те, что уже в очереди.")
        rows = [[kb.btn("🧪 Вернуть тестовый режим", "otk:mode:t", kb.BLUE)]]
    await show(call, text, kb.markup(rows + [[outreach.stop_button()], [BACK]]))


@router.callback_query(OWNER, F.data.in_({"otk:mode:r", "otk:mode:t"}))
async def mode_set(call: CallbackQuery, outreach: Outreach) -> None:
    test = call.data.endswith(":t")
    await outreach.set(test=test)
    log.warning("Отклики: %s", "тестовый режим" if test else "владелец включил настоящую отправку")
    await show(call, *await home_view(outreach), "🧪 Тестовый режим включён" if test else "✅ Теперь отклики уходят работодателям")


@router.callback_query(OWNER, F.data.in_({"otk:auto", "otk:auto:on"}))
async def auto_open(call: CallbackQuery, outreach: Outreach) -> None:
    await show(call, *auto_view(outreach))


def auto_view(o: Outreach) -> tuple[str, object]:
    """Автомат: когда отправлять и с какой оценки. Включается выбором времени, готового ответа «по умолчанию» нет."""
    opt = o.opt
    start, end = o.window
    limits = f"Telegram {opt.limit}" + (f", почта {opt.mail_limit}" if o.mail_on else "")
    if opt.auto:
        how = ("Вышла вакансия — отправляю отклик и присылаю вам отчёт." if not opt.delay else
               "Сначала присылаю текст вам. Нажмёте «Отмена» — не уйдёт.")
        text = (f"🤖 <b>Автомат включён</b>\n\n<b>Когда отправлять:</b> {DELAYS[opt.delay]}. {how}\n"
                f"<b>С какой оценки:</b> от {opt.auto_score}.\n"
                f"<b>Часы:</b> с {start}:00 до {end}:00. Вакансии, которые вышли ночью, уходят утром, лучшие — первыми.\n"
                f"<b>Сколько:</b> до дневного лимита ({limits}).\n\nМожно выбрать другое время или оценку:")
    else:
        text = ("🤖 <b>Автомат: отклики без вашего нажатия</b>\n\nВышла подходящая вакансия — AI сразу проверяет её, пишет короткое "
                f"письмо, прикладывает резюме и отправляет в Telegram или на почту. Берёт оценку от {opt.auto_score} без признаков "
                f"мошенничества, с {start}:00 до {end}:00, до дневного лимита ({limits}).\n\n"
                "⚡️ <b>Сразу</b> — отклик уходит через минуту-две, вы получаете отчёт. Отменить нельзя.\n"
                "⏱ <b>Через 5 или 30 минут</b> — сначала пришлю текст вам. Не нажмёте «Отмена» — уйдёт сам.\n\n"
                "⚠️ <b>Чем рискуете</b>\n"
                "• Отклик уйдёт с той ошибкой, которую мог сделать AI, если вы её не заметите.\n"
                "• Ваше резюме с личными данными получит незнакомый человек. Мошенников отсеиваю, но не всех.\n"
                "• На сообщения незнакомым могут пожаловаться, и Telegram ограничит ваш аккаунт.\n\n"
                "Согласны — выберите, когда отправлять, и автомат включится:")
    delays = [kb.btn(f"{kb.mark(opt.auto and d == opt.delay)}{DELAY_LABELS[d]}", f"otk:auto:{d}",
                     kb.GREEN if opt.auto and d == opt.delay else None) for d in DELAYS]
    scores = [kb.btn(f"{kb.mark(n == opt.auto_score)}Оценка от {n}", f"otk:score:{n}",
                     kb.GREEN if n == opt.auto_score else None) for n in AUTO_SCORES]
    return text, kb.markup([[b] for b in delays] + [
        scores, [kb.btn("⏸ Выключить автомат", "otk:auto:off", kb.BLUE)] if opt.auto else [], [o.stop_button()], [BACK]])


@router.callback_query(OWNER, F.data.in_({f"otk:auto:{d}" for d in DELAYS} | {"otk:auto:off"}))
async def auto_set(call: CallbackQuery, me: User, outreach: Outreach) -> None:
    what = call.data.split(":")[2]
    if what == "off":
        await outreach.set(auto=False)
        n = 0
        for a in await outreach.queue():            # то, что автомат уже собрался отправить, тоже не уйдёт
            if a.mode == "auto":
                n += await outreach.db.move_application(a.id, "approved", status="draft", send_at=0)
        toast = "Автомат выключен" + (f", {n} из очереди — в черновиках" if n else "")
        return await show(call, *await home_view(outreach), toast)
    if outreach.opt.stop:
        return await call.answer(STOPPED, show_alert=True)
    if gaps := outreach.missing(me):
        return await call.answer(f"Пока нельзя. {gaps[0][0]}."[:200], show_alert=True)
    if not me.profile:
        return await call.answer("Сначала опишите в «🎯 Мой поиск», какую работу ищете: без этого AI не ставит вакансиям оценку.",
                                 show_alert=True)
    await outreach.set(auto=True, delay=int(what))
    outreach.notice()                               # подходящее могло выйти раньше: смотрим не откладывая
    test = " Пока включён тест, всё приходит вам." if outreach.opt.test else ""
    await show(call, *await home_view(outreach), f"🤖 Автомат включён, отправляю {DELAYS[int(what)]}.{test}")


@router.callback_query(OWNER, F.data.in_({f"otk:score:{n}" for n in AUTO_SCORES}))
async def score_set(call: CallbackQuery, outreach: Outreach) -> None:
    await outreach.set(auto_score=app_id(call))
    outreach.notice()
    await show(call, *auto_view(outreach), "Сохранил")


# ---------- почта ----------
def mail_view(o: Outreach) -> tuple[str, object]:
    if o.mailer.ready:
        text = (f"✉️ <b>Отклики на почту</b>\n\n{o.mail_line()}\n\nЕсли в вакансии есть почта, отправляю письмо с вашего адреса и "
                "прикладываю резюме. Есть и почта, и Telegram — пишу только на почту. Входящие письма я не читаю.")
        first = kb.btn("✉️ Отправить пробное письмо себе", "otk:mail:test", kb.BLUE)
    else:
        problem = f"❗️ {escape(o.mailer.problem[:1].upper() + o.mailer.problem[1:])}.\n\n" if o.mailer.problem else ""
        text = ("✉️ <b>Как подключить почту</b>\n\n" + problem +
                "Нужен пароль приложения Google: 16 букв вместо вашего обычного пароля. Я через него только отправляю письма.\n\n"
                "1. Включите двухэтапную проверку, без неё Google пароль не даст: https://myaccount.google.com/signinoptions/twosv\n"
                "2. Откройте https://myaccount.google.com/apppasswords, впишите название <code>job-bot</code> и нажмите «Создать». "
                "Скопируйте 16 букв.\n"
                "3. На ноутбуке откройте <code>D:\\job-bot\\.env</code> в Блокноте и допишите в конец две строки, со своим адресом и "
                "своими буквами:\n<code>GMAIL_ADDRESS=ivan@gmail.com\nGMAIL_APP_PASSWORD=abcd efgh ijkl mnop</code>\n"
                "4. Сохраните файл и дважды щёлкните <code>update-server.bat</code>.\n"
                "5. Через минуту я напишу, что почта подключена.\n\n"
                "🔒 С этими буквами можно войти в вашу почту. Никому их не отправляйте, и мне сюда тоже. Отменить их можно в любой "
                "момент на той же странице.")
        first = kb.url_btn("🔗 Открыть пароли приложений", "https://myaccount.google.com/apppasswords")
    return text, kb.markup([[first], [o.stop_button()], [BACK]])


@router.callback_query(OWNER, F.data == "otk:mail")
async def mail_open(call: CallbackQuery, state: FSMContext, outreach: Outreach) -> None:
    await state.clear()
    await show(call, *mail_view(outreach))


@router.callback_query(OWNER, F.data == "otk:mail:test")
async def mail_test(call: CallbackQuery, outreach: Outreach) -> None:
    """«Отправить пробное письмо себе»: сразу видно, работает ли почта и как выглядит письмо."""
    if not outreach.mailer.ready:
        return await show(call, *mail_view(outreach))
    if outreach.probing:
        return await call.answer("Уже отправляю, подождите немного.")
    outreach.probing = True
    try:
        await call.answer("✉️ Отправляю пробное письмо…")
        text = await outreach.probe()
    finally:
        outreach.probing = False
    await call.message.answer(text, reply_markup=kb.markup([[outreach.stop_button()], [BACK]]))


async def is_app_password(message: Message, state: FSMContext, outreach: Outreach) -> bool:
    """Владелец прислал пароль приложения в чат. Почта и так работает или бот ждёт другой ответ — это просто слова."""
    text = message.text or ""
    if re.search(r"GMAIL_APP_PASSWORD\s*=\s*\S", text, re.I):
        return True
    needed = not outreach.mailer.ready or outreach.opt.mail_stop == "password"
    return needed and APP_PASSWORD.fullmatch(text) is not None and await state.get_state() is None


@router.message(OWNER, F.text, is_app_password)
async def password_in_chat(message: Message) -> None:
    """Удаляем, чтобы пароль не остался в переписке. Иначе он ушёл бы в AI: любой текст бот считает описанием поиска."""
    with contextlib.suppress(TelegramAPIError):
        await message.delete()
    await message.answer("🔒 Похоже, это пароль приложения Google. Я удалил сообщение и нигде его не сохранил.\n\nВпишите его в файл "
                         "<code>D:\\job-bot\\.env</code> на ноутбуке, в строку <code>GMAIL_APP_PASSWORD=</code>.",
                         reply_markup=kb.markup([[kb.btn("✉️ Как подключить почту", "otk:mail")]]))


# ---------- время и лимиты ----------
@router.callback_query(OWNER, F.data == "otk:hour")
async def hour_open(call: CallbackQuery, outreach: Outreach) -> None:
    await show(call, *hour_view(outreach))


def hour_view(o: Outreach) -> tuple[str, object]:
    now = o.opt.hour
    windows = [kb.btn(f"{kb.mark(key == o.opt.hours)}Отправлять {a}:00–{b}:00", f"otk:win:{key}",
                      kb.GREEN if key == o.opt.hours else None) for key, (a, b) in WINDOWS.items()]
    buttons = [kb.btn(f"{kb.mark(h == now)}{h:02d}:00", f"otk:hour:{h}", kb.GREEN if h == now else None) for h in HOURS]
    return ("🕕 <b>Часы</b>\n\n<b>Часы отправки.</b> Работодателям пишу только в это время, по Астане. Вакансии, которые вышли ночью, "
            "уходят утром, лучшие — первыми.\n\n<b>Когда присылать вам пачку.</b> Это готовые отклики, которые ждут кнопки «Отправить "
            f"все». Сейчас — в {now:02d}:00.",
            kb.markup([[b] for b in windows] + kb.grid(buttons, 4) + [[o.stop_button()], [BACK]]))


@router.callback_query(OWNER, F.data.in_({f"otk:win:{key}" for key in WINDOWS}))
async def window_set(call: CallbackQuery, outreach: Outreach) -> None:
    await outreach.set(hours=call.data.split(":")[2])
    outreach.notice()
    await show(call, *hour_view(outreach), "Сохранил")


@router.callback_query(OWNER, F.data.startswith("otk:hour:"))
async def hour_set(call: CallbackQuery, outreach: Outreach) -> None:
    hour = app_id(call)
    if hour not in HOURS:
        return await call.answer()
    await outreach.set_hour(hour)
    await show(call, *hour_view(outreach), "Сохранил")


@router.callback_query(OWNER, F.data == "otk:lim")
async def limit_open(call: CallbackQuery, outreach: Outreach) -> None:
    await show(call, *limit_view(outreach))


def limit_view(o: Outreach) -> tuple[str, object]:
    tg, mail = o.opt.limit, o.opt.mail_limit
    chats = [kb.btn(f"{kb.mark(n == tg)}{n}", f"otk:lim:{n}", kb.GREEN if n == tg else None) for n in range(1, LIMIT_MAX + 1)]
    mails = [kb.btn(f"{kb.mark(n == mail)}✉️ {n or 'выкл'}", f"otk:mlim:{n}", kb.GREEN if n == mail else None) for n in MAIL_LIMITS]
    text = ("🔢 <b>Сколько откликов в день?</b>\n\nЛимит общий для пачки, автомата и кнопки под вакансией.\n\n"
            f"💬 <b>Telegram: {tg}.</b> Спокойное число — до {LIMIT_DEFAULT}. Чем больше сообщений незнакомым людям, тем выше риск, что "
            "Telegram ограничит аккаунт.")
    if o.mailer.ready:
        text += (f"\n✉️ <b>Почта: {mail or 'выключена'}.</b> Лимит отдельный, можно до {MAIL_MAX}.\n\n"
                 "Числа без значка — Telegram, с ✉️ — почта.")
    return text, kb.markup(kb.grid(chats, 5) + (kb.grid(mails, 3) if o.mailer.ready else []) + [[o.stop_button()], [BACK]])


@router.callback_query(OWNER, F.data.startswith("otk:lim:"))
async def limit_set(call: CallbackQuery, outreach: Outreach) -> None:
    n = app_id(call)
    if not 1 <= n <= LIMIT_MAX:
        return await call.answer()
    await outreach.set(limit=n)
    outreach.notice()
    await show(call, *limit_view(outreach), "Сохранил")


@router.callback_query(OWNER, F.data.in_({f"otk:mlim:{n}" for n in MAIL_LIMITS}))
async def mail_limit_set(call: CallbackQuery, outreach: Outreach) -> None:
    await outreach.set(mail_limit=app_id(call))
    outreach.notice()
    await show(call, *limit_view(outreach), "Сохранил")


# ---------- списки ----------
@router.callback_query(OWNER, F.data == "otk:pack")
async def pack_open(call: CallbackQuery, state: FSMContext, outreach: Outreach) -> None:
    await state.clear()
    await outreach.drop_stale()
    await show(call, *await outreach.pack_view())


@router.callback_query(OWNER, F.data == "otk:hand")
async def hand_open(call: CallbackQuery, state: FSMContext, outreach: Outreach) -> None:
    await state.clear()
    await show(call, *await outreach.hand_view())


async def show_gaps(call: CallbackQuery, outreach: Outreach, me: User) -> bool:
    """Нет «Обо мне», резюме или AI: говорим, что сделать. True — продолжать нельзя."""
    gaps = outreach.missing(me)
    if gaps:
        await call.answer()
        await call.message.answer("🚀 <b>Чтобы откликаться, сначала нужно:</b>\n\n" + "\n".join(f"• {t}" for t, _ in gaps),
                                  reply_markup=kb.markup([[kb.btn(*b, kb.BLUE)] for _, b in gaps if b] + [[outreach.stop_button()], [BACK]]))
    return bool(gaps)


@router.callback_query(OWNER, F.data == "otk:find")
async def find_now(call: CallbackQuery, me: User, outreach: Outreach) -> None:
    if outreach.opt.stop:
        return await call.answer(STOPPED, show_alert=True)
    if await show_gaps(call, outreach, me):
        return
    wait = await show(call, "🔎 <b>Подбираю вакансии и пишу отклики…</b>\n\nОбычно одна-две минуты.",
                      kb.markup([[outreach.stop_button()]]))
    _, hand, done = await outreach.build_pack()
    if await outreach.drafts():
        text, markup = await outreach.pack_view()
    elif hand:
        text, markup = await outreach.hand_view()
    else:
        auto = f" Вакансии с оценкой от {outreach.opt.auto_score} автомат отправляет сам." if outreach.auto_on() else ""
        text = ("🔎 <b>Пока ничего не нашёл</b>\n\nНужны вакансии с оценкой от "
                f"{PACK_SCORE}, не старше 3 дней, с контактом в тексте.{auto}" if done else f"🔎 {AI_BUSY}")
        markup = kb.markup([[kb.btn("🎯 Мой поиск", "s:home")], [outreach.stop_button()], [BACK]])
    await replace(wait, text, markup)


@router.callback_query(OWNER, F.data.startswith("otk:all:"))
async def send_all(call: CallbackQuery, outreach: Outreach) -> None:
    items = await outreach.shown()
    stamp, mode = [*call.data.split(":")[2:], "", ""][:2]
    if mode != outreach.mode or stamp != outreach.stamp(items):       # кнопка старая: вслепую не отправляем
        what = "Режим" if mode != outreach.mode else "Список"
        return await show(call, *await outreach.pack_view(), f"{what} изменился. Проверьте и нажмите ещё раз.")
    ok, bad = 0, ""
    for a in items:
        why = await outreach.approve(a)
        ok, bad = ok + (not why), why or bad
    if not ok:
        return await call.answer((bad or "Отправлять нечего.")[:200], show_alert=True)
    kinds = [kind for kind in SENDABLE if any(a.kind == kind for a in items)]
    toast = f"🚀 В очереди: {ok}. {await outreach.eta(kinds[0])}"
    await show(call, *await outreach.pack_view(), toast[:200])


# ---------- один отклик ----------
STATUS = {"approved": "⏳ <b>В очереди на отправку</b>", "sending": "📤 <b>Отправляется прямо сейчас</b>",
          "sent": "✅ <b>Отправлен</b>", "error": "⚠️ <b>Не отправлен</b>", "cancelled": "❌ <b>Отменён</b>",
          "draft": "🚀 <b>Отклик готов</b>"}


async def one_view(o: Outreach, a: Application) -> tuple[str, object]:
    direct, mail = o.direct(a), a.kind == "email"
    unsure = a.status == "sending" and a.note == UNSURE
    head = "❓ <b>Не знаю, ушёл ли отклик</b>" if unsure else STATUS[a.status]
    if a.status == "sent" and a.test:
        head = f"🧪 <b>Тест: {o.test_place(a)}</b>"
    lines = [head, f"<i>{escape(a.title)}</i>", "", f"✉️ Кому: {escape(contact_label(a))}"]
    if mail and a.subject:
        lines.append(f"Тема: {escape(a.subject)}")
    lines.append(o.cv_line(a.lang))
    if a.manual:
        lines.append(f"✋ {escape(a.manual[:1].upper() + a.manual[1:])}")
    if a.note and not unsure:
        lines.append(f"❗️ {escape(a.note[:1].upper() + a.note[1:])}")
    own = a.status == "error" or a.status == "draft" and not direct      # откликается владелец: текст копируется нажатием
    if a.text:
        lines += ["", f"<code>{escape(a.text)}</code>" if own else f"<blockquote>{escape(a.text)}</blockquote>"]
    file = kb.btn("📎 Открыть файл", f"otk:file:{a.id}")
    if own:
        contact = find_contact(a.contact) if a.kind == "picture" else Contact(a.kind, a.contact, contact_label(a))
        rows = [[b] if (b := kb.contact_button(contact)) else [], [file]]
        if a.status == "draft":
            lines += ["", "Нажмите на текст, чтобы скопировать, и приложите файл резюме."]
            rows.append([kb.btn("✅ Я откликнулся", f"otk:done:{a.id}", kb.GREEN), kb.btn("❌ Убрать", f"otk:del:{a.id}")])
    elif a.status == "draft":
        if o.opt.test:
            lines += ["", f"🧪 <i>Тестовый режим: {'уйдёт на вашу же почту' if mail else 'уйдёт вам в «Избранное»'}.</i>"]
        rows = [[o.send_button("🚀 Отправить", f"otk:go:{a.id}")],
                [kb.btn("✏️ Изменить", f"otk:edit:{a.id}"), kb.btn("🔁 Другой вариант", f"otk:re:{a.id}")],
                [file, kb.btn("❌ Убрать", f"otk:del:{a.id}")]]
    elif a.status == "approved":
        lines += ["", await o.eta(a.kind) if a.send_at <= o.now() else f"🤖 Автомат отправит в {o.clock_text(a.send_at)}."]
        rows = [[kb.btn("❌ Не отправлять", f"otk:no:{a.id}", kb.RED)] +
                ([kb.btn("🚀 Отправить сейчас", f"otk:now:{a.id}", kb.GREEN)] if a.send_at > o.now() else []), [file]]
    elif unsure:
        rows = [o.look_button(a), [kb.btn("✅ Да, ушёл", f"otk:yes:{a.id}", kb.GREEN)],
                [kb.btn("🔁 Нет, отправить", f"otk:again:{a.id}"), kb.btn("❌ Нет, и не надо", f"otk:lost:{a.id}")]]
    else:
        rows = []
    back = kb.btn("‹ К списку", "otk:hand") if a.status == "draft" and not direct else kb.btn("‹ Готовые отклики", "otk:pack")
    return "\n".join(lines), kb.markup(rows + [[o.stop_button()], [back]])


@router.callback_query(OWNER, F.data.startswith("otk:see:"))
async def one_open(call: CallbackQuery, state: FSMContext, db: Database, outreach: Outreach) -> None:
    await state.clear()
    a = await mine(call, db)
    if a is None:
        return await call.answer(OLD, show_alert=True)
    await show(call, *await one_view(outreach, a))


@router.callback_query(OWNER, F.data.startswith("otk:go:"))
async def one_send(call: CallbackQuery, db: Database, outreach: Outreach) -> None:
    a = await mine(call, db)
    if a is None or a.status != "draft":
        return await call.answer(OLD, show_alert=True)
    if call.data.split(":")[3:] != [outreach.mode]:
        return await show(call, *await one_view(outreach, a), "Режим изменился. Проверьте и нажмите ещё раз.")
    why = await outreach.approve(a)
    if why:
        return await call.answer(why[:200], show_alert=True)
    await show(call, *await one_view(outreach, await db.get_application(a.id)), "🚀 Поставил в очередь")


@router.callback_query(OWNER, F.data.startswith("otk:del:"))
async def one_drop(call: CallbackQuery, db: Database, outreach: Outreach) -> None:
    a = await mine(call, db)
    if a is None or not await db.move_application(a.id, "draft", status="cancelled", note="вы убрали"):
        return await call.answer(OLD, show_alert=True)
    await show(call, *await (outreach.pack_view() if outreach.direct(a) else outreach.hand_view()), "Убрал")


@router.callback_query(OWNER, F.data.startswith("otk:no:"))
async def one_cancel(call: CallbackQuery, db: Database, outreach: Outreach) -> None:
    """«Отмена»: сработает, только если отправка ещё не началась."""
    a = await mine(call, db)
    if a is None:
        return await call.answer(OLD, show_alert=True)
    # draft — «Отмену» автомата нажали раньше, чем бот записал, что предупреждение дошло
    waiting = ("approved", "draft") if a.mode == "auto" else "approved"
    if not await db.move_application(a.id, waiting, status="cancelled", note="вы отменили", send_at=0):
        late = a.status in ("sending", "sent")
        return await call.answer("Не успел отменить: отклик уже ушёл." if late else OLD, show_alert=True)
    await show(call, *await one_view(outreach, await db.get_application(a.id)), "❌ Отменил, не отправлю")


@router.callback_query(OWNER, F.data.startswith("otk:now:"))
async def one_now(call: CallbackQuery, db: Database, outreach: Outreach) -> None:
    a = await mine(call, db)
    if outreach.opt.stop:
        return await call.answer(STOPPED, show_alert=True)
    waiting = ("approved", "draft") if a and a.mode == "auto" and outreach.direct(a) else "approved"
    if a is None or not await db.move_application(a.id, waiting, status="approved", send_at=outreach.now()):
        return await call.answer(OLD, show_alert=True)
    await show(call, *await one_view(outreach, await db.get_application(a.id)), "🚀 Отправляю, не жду")


@router.callback_query(OWNER, F.data.startswith("otk:file:"))
async def one_file(call: CallbackQuery, db: Database, outreach: Outreach) -> None:
    """Тот самый файл, который получит работодатель."""
    a = await mine(call, db)
    lang = outreach.cv.pick(a.lang)[0] if a else ""
    if not lang:
        return await call.answer("Резюме ещё не загружено.", show_alert=True)
    await call.answer()
    await call.message.answer_document(FSInputFile(outreach.cv.path(lang), filename=CV_NAME))


@router.callback_query(OWNER, F.data.startswith("otk:done:"))
async def one_done(call: CallbackQuery, db: Database, outreach: Outreach) -> None:
    """Сюда бот сам не пишет: владелец откликнулся сам."""
    a = await mine(call, db)
    if a is None or not await db.move_application(a.id, "draft", status="cancelled", note="вы откликнулись сами"):
        return await call.answer(OLD, show_alert=True)
    await db.mark_applied(a.user_id, a.chat_id, a.message_id)
    await show(call, *await outreach.hand_view(), "✅ Записал! Через 6 дней спрошу, ответили ли")


# ---------- «не знаю, ушёл ли» ----------
@router.callback_query(OWNER, F.data.regexp(r"^otk:(yes|again|lost):\d+$"))
async def unsure_answer(call: CallbackQuery, db: Database, outreach: Outreach) -> None:
    a = await mine(call, db)
    if a is None or a.status != "sending" or a.note != UNSURE:
        return await call.answer(OLD, show_alert=True)
    what = call.data.split(":")[1]
    if what == "yes":
        await outreach.sent(a.id)
        toast = "Записал: отправлен"
    elif what == "again":
        if outreach.opt.stop:
            return await call.answer(STOPPED, show_alert=True)
        # sent_at не обнуляем: владелец мог ошибиться, поэтому в дневной лимит эта попытка всё равно входит
        await db.move_application(a.id, "sending", status="approved", note="", tries=0, send_at=outreach.now())
        toast = "🔁 Поставил в очередь ещё раз"
    else:
        await db.move_application(a.id, "sending", status="cancelled", note="не ушёл")
        toast = f"Хорошо. На всякий случай {CONTACT_DAYS} дней сюда не пишу" if a.maybe_at else "Хорошо, не отправляю"
    await show(call, *await one_view(outreach, await db.get_application(a.id)), toast)


# ---------- изменить текст ----------
@router.callback_query(OWNER, F.data.startswith("otk:edit:"))
async def edit_ask(call: CallbackQuery, state: FSMContext, db: Database) -> None:
    a = await mine(call, db)
    if a is None or a.status != "draft":
        return await call.answer(OLD, show_alert=True)
    await state.set_state(Edit.waiting)
    await state.update_data(app=a.id)
    await call.answer()
    await call.message.answer(f"✏️ <b>Пришлите новый текст целиком</b>, до {TEXT_LIMIT} знаков. Нажмите на прежний, чтобы "
                              f"скопировать:\n\n<code>{escape(a.text)}</code>",
                              reply_markup=kb.markup([[Outreach.stop_button()], [kb.btn("‹ Не менять", f"otk:see:{a.id}")]]))


@router.message(OWNER, Edit.waiting, TEXT)
async def edit_text(message: Message, state: FSMContext, db: Database, outreach: Outreach) -> None:
    a = await db.get_application(int((await state.get_data()).get("app") or 0))
    text = message.text.strip()
    if len(text) < 20:
        return await message.answer("Слишком коротко 🙂 Напишите хотя бы пару предложений.")
    await state.clear()
    if a is None or a.user_id != message.from_user.id or \
            not await db.move_application(a.id, "draft", text=shorten(text)):
        return await message.answer(OLD)
    if utf16(text) > TEXT_LIMIT:
        await message.answer(f"✂️ Текст не помещался в подпись к файлу ({utf16(text)} из {TEXT_LIMIT}), сократил по целым "
                             "предложениям. Проверьте 👇")
    text, markup = await one_view(outreach, await db.get_application(a.id))
    await message.answer(text, reply_markup=markup)


async def ask_ai(call: CallbackQuery, job):
    """Текст от AI (job — что именно сделать); не вышло — объясняем и возвращаем None."""
    await typing(call.message)
    try:
        return await job
    except NoText as e:
        await call.message.answer(f"😕 AI написал текст, который нельзя отправлять ({escape(str(e))}). Попробуйте ещё раз или "
                                  "напишите свой.")
    except AIUnavailable:
        await call.message.answer(AI_BUSY)
    return None


@router.callback_query(OWNER, F.data.startswith("otk:re:"))
async def rewrite(call: CallbackQuery, db: Database, me: User, outreach: Outreach) -> None:
    a = await mine(call, db)
    m = await db.get_message(a.chat_id, a.message_id) if a and a.status == "draft" else None
    if m is None:
        return await call.answer(OLD, show_alert=True)
    if await show_gaps(call, outreach, me):
        return
    if not ai_allowed(me.id):
        return await call.answer(f"На сегодня хватит: {AI_PER_DAY} запросов к AI в день.", show_alert=True)
    got = await ask_ai(call, outreach.write(me, m, a.title, again=True))
    if got:
        await db.move_application(a.id, "draft", text=got[0], lang=got[1])
    await show(call, *await one_view(outreach, await db.get_application(a.id)), "Другой вариант" if got else None)


# ---------- кнопка «🚀 Откликнуться» под вакансией ----------
@router.callback_query(OWNER, F.data.startswith("otk:new:"))
async def card_apply(call: CallbackQuery, db: Database, me: User, service: VacancyService, outreach: Outreach) -> None:
    try:
        chat_id, message_id = (int(x) for x in call.data.split(":")[2:])
    except ValueError:
        return await call.answer()
    m = await db.get_message(chat_id, message_id)
    if m is None:
        return await call.answer(GONE, show_alert=True)
    for a in await db.applications(me.id, "draft", "approved", "sending"):       # уже готовили — покажем
        if a.text_hash == m.text_hash or (a.chat_id, a.message_id) == (chat_id, message_id):
            await call.answer()
            text, markup = await one_view(outreach, a)
            await call.message.answer(text, reply_markup=markup)
            return
    info = await service.cached_info(m, me)
    to = outreach.contact_of(m, info)
    why = ""
    if outreach.opt.stop:
        why = "Отклики остановлены. Включить снова: «🏠 Меню» → «🚀 Отклики»."
    elif to is None or to.kind not in SENDABLE:
        why = "В тексте вакансии нет @имени или почты работодателя, поэтому сам написать не могу. Откликнитесь вручную."
    elif info.scam:
        why = "Похоже на мошенничество, поэтому резюме не отправляю. Если уверены в вакансии, напишите сами."
    elif await db.is_applied(me.id, chat_id, message_id):
        why = "На эту вакансию вы уже откликнулись."
    elif await outreach.was_contacted(to.contact, 0, outreach.opt.test):
        why = f"{contact_label(to)} уже получал ваш отклик за последние {CONTACT_DAYS} дней."
    if why:
        return await call.answer(why[:200], show_alert=True)
    if await show_gaps(call, outreach, me):
        return
    if not ai_allowed(me.id):
        return await call.answer(f"На сегодня хватит: {AI_PER_DAY} запросов к AI в день.", show_alert=True)
    await call.answer("✍️ Пишу отклик…")
    if to.kind == "telegram" and (bad := await outreach.person_problem(to.contact)):
        if outreach.by_hand(Found(m, to.kind, to.contact, None, ""), bad) is None:
            await call.message.answer(f"😕 Сам написать не могу: @{escape(to.contact)} — {escape(bad)}.")
            return
    else:
        bad = ""
    if outreach.opt.stop:                           # остановили или Telegram ограничил аккаунт
        return
    score = info.scores.get(me.id, (None, ""))[0]
    found = Found(m, to.kind, to.contact, score, await service.title_of(m), to.manual)
    found = outreach.by_hand(found, bad) or found   # контакт — бот: текст готовлю, отправит владелец
    a = await ask_ai(call, outreach.draft(me, found, "card"))
    if a:                                           # None — нажали кнопку дважды, отклик уже показан
        text, markup = await one_view(outreach, a)
        await call.message.answer(text, reply_markup=markup)


# ---------- «📎 Моё резюме» ----------
def cv_view(o: Outreach) -> tuple[str, object]:
    lines, rows = ["📎 <b>Моё резюме</b>", ""], []
    for lang, name in LANGS.items():
        title = f"{FLAGS[lang]} {name[:1].upper()}{name[1:]}"
        if o.cv.has(lang):
            st = o.cv.path(lang).stat()
            day = time.strftime("%d.%m.%Y", time.gmtime(st.st_mtime + o.service.tz_offset * 3600))
            lines.append(f"{title}: ✅ загружено {day}, {max(1, st.st_size // 1024)} КБ")
            rows.append([kb.btn(f"{FLAGS[lang]} Посмотреть", f"cv:see:{lang}"), kb.btn("🔁 Заменить", f"cv:up:{lang}"),
                         kb.btn("🗑 Удалить", f"cv:del:{lang}")])
        else:
            lines.append(f"{title}: пока нет")
            rows.append([kb.btn(f"{FLAGS[lang]} Загрузить {name}", f"cv:up:{lang}", kb.BLUE)])
    lines += ["", "К английским вакансиям прикладываю английское резюме, к остальным — русское. Если нужного нет, возьму "
                  "другое и предупрежу.", "", f"Работодатель увидит файл <b>{CV_NAME}</b>. Хранится только на вашем сервере."]
    return "\n".join(lines), kb.markup(rows + [[kb.btn("🚀 Отклики", "otk:home"), kb.btn("‹ Настройки", "go:settings")]])


@router.callback_query(OWNER, F.data == "cv:home")
async def cv_open(call: CallbackQuery, state: FSMContext, outreach: Outreach) -> None:
    await state.clear()
    await show(call, *cv_view(outreach))


@router.callback_query(OWNER, F.data.in_({f"cv:{act}:{lang}" for act in ("up", "see", "del", "delok") for lang in LANGS}))
async def cv_action(call: CallbackQuery, state: FSMContext, outreach: Outreach) -> None:
    _, act, lang = call.data.split(":")
    await state.clear()
    if act == "up":
        await state.set_state(Cv.waiting)
        await state.update_data(lang=lang)
        return await show(call, f"📎 <b>Пришлите {LANGS[lang]} резюме</b>\n\nОдин файл PDF до 10 МБ. Прикрепите его скрепкой как "
                                "«Файл».", kb.markup([[kb.btn("‹ Отмена", "cv:home")]]))
    if not outreach.cv.has(lang):
        return await show(call, *cv_view(outreach), "Этого файла уже нет")
    if act == "see":
        await call.answer()
        await call.message.answer_document(FSInputFile(outreach.cv.path(lang), filename=CV_NAME))
        return
    if act == "del":
        return await show(call, f"🗑 <b>Удалить {LANGS[lang]} резюме?</b>\n\nФайл сотрётся с сервера.",
                          kb.markup([[kb.btn("🗑 Да, удалить", f"cv:delok:{lang}", kb.RED)], [kb.btn("‹ Нет", "cv:home")]]))
    outreach.cv.delete(lang)
    await show(call, *cv_view(outreach), "Удалил")


async def save_cv(message: Message, state: FSMContext, outreach: Outreach, lang: str, file, size: int) -> None:
    again = kb.markup([[kb.btn("‹ Моё резюме", "cv:home")]])
    if size > MAX_BYTES:
        await message.answer("Файл больше 10 МБ. Сохраните резюме в меньшем размере и пришлите снова.", reply_markup=again)
        return
    try:
        data = (await message.bot.download(file)).read()
        outreach.cv.save(lang, data)
    except BadPdf as e:
        await message.answer(f"😕 {escape(str(e))}", reply_markup=again)
        return
    except (TelegramAPIError, OSError) as e:
        log.warning("Резюме не сохранилось: %s", type(e).__name__)
        await message.answer("😕 Не получилось сохранить файл. Пришлите его ещё раз.", reply_markup=again)
        return
    await state.clear()
    text, markup = cv_view(outreach)
    await message.answer(f"✅ Сохранил {LANGS[lang]} резюме.\n\n{text}", reply_markup=markup)


@router.message(OWNER, Cv.waiting, F.document)
async def cv_file(message: Message, state: FSMContext, outreach: Outreach) -> None:
    lang = (await state.get_data()).get("lang") or "ru"
    await save_cv(message, state, outreach, lang, message.document, message.document.file_size or 0)


@router.message(OWNER, Cv.waiting, F.photo | TEXT)
async def cv_not_file(message: Message) -> None:
    await message.answer("Жду файл PDF 🙂 Прикрепите его скрепкой как «Файл».",
                         reply_markup=kb.markup([[kb.btn("‹ Отмена", "cv:home")]]))


@router.message(OWNER, F.document.mime_type == "application/pdf")
async def cv_guess(message: Message, state: FSMContext) -> None:
    """PDF прислали без кнопки «Загрузить»: спросим, на каком он языке."""
    await state.set_state(Cv.lang)
    await state.update_data(file=message.document.file_id, size=message.document.file_size or 0)
    await message.answer("📎 Это ваше резюме? На каком оно языке?", reply_markup=kb.markup([
        [kb.btn(f"{FLAGS[lang]} {name[:1].upper()}{name[1:]}", f"cv:as:{lang}") for lang, name in LANGS.items()],
        [kb.btn("‹ Это не резюме", "cv:home")]]))


@router.callback_query(OWNER, F.data.in_({f"cv:as:{lang}" for lang in LANGS}))
async def cv_guess_lang(call: CallbackQuery, state: FSMContext, outreach: Outreach) -> None:
    data = await state.get_data()
    if await state.get_state() != Cv.lang.state or not data.get("file"):
        return await call.answer("Пришлите файл ещё раз.", show_alert=True)
    await call.answer()
    await save_cv(call.message, state, outreach, call.data.split(":")[2], data["file"], data["size"])


__all__ = ["router"]
