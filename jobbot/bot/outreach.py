"""«🚀 Отклики» и «📎 Моё резюме» — только для владельца (ADMIN_ID).

Фильтр OWNER стоит и на всём разделе, и в каждом обработчике: чужое нажатие сюда не попадает, даже если человек
подделает кнопку. Вся логика — в jobbot/outreach.py, здесь только экраны."""
from __future__ import annotations

import logging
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
from ..formatting import Contact
from ..outreach import (
    AUTO_LIMIT,
    AUTO_SCORE,
    CONTACT_DAYS,
    LIMIT_DEFAULT,
    LIMIT_MAX,
    LIMITED,
    PACK_SCORE,
    SEND_FROM,
    SEND_TO,
    UNSURE,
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
    lines.append("🧪 <b>Тестовый режим:</b> отклики приходят вам в «Избранное», работодатели ничего не получают" if opt.test
                 else "✅ <b>Отправляю работодателям</b> по-настоящему")
    lines += o.account_lines()
    gaps = o.missing(me)
    lines += [f"❗️ {text}" for text, _ in gaps]
    lines += ["", f"📨 Сегодня отправлено: {await o.used_today()} из {opt.limit}" + (f" · в очереди {queue}" if queue else ""),
              f"📬 Пачка: каждый день в {opt.hour:02d}:00, оценка от {PACK_SCORE}",
              f"🤖 Автомат: {'включён' if opt.auto else 'выключен'}"]
    total = ready + queue
    rows = [[kb.btn(*b, kb.BLUE)] for _, b in gaps if b]
    if opt.stop:
        rows.append([kb.btn("▶️ Снова включить", "otk:resume", kb.GREEN)])
    rows += [[kb.btn("📬 Готовые отклики" + (f" · {total}" if total else ""), "otk:pack", None if gaps else kb.BLUE)],
             [kb.btn(f"📇 Откликнуться самому · {hand}", "otk:hand")] if hand else [],
             [kb.btn("🧪 Тест: включён" if opt.test else "🧪 Тест: выключен", "otk:mode"),
              kb.btn("🤖 Автомат: вкл" if opt.auto else "🤖 Автомат: выкл", "otk:auto", kb.GREEN if opt.auto else None)],
             [kb.btn(f"🕕 Пачка в {opt.hour:02d}:00", "otk:hour"), kb.btn(f"🔢 До {opt.limit} в день", "otk:lim")],
             [kb.btn("📎 Моё резюме", "cv:home")] if o.cv.any() else [],      # нет файла — кнопка «Загрузить» уже сверху
             [o.stop_button()],
             [kb.btn("‹ Настройки", "go:settings"), kb.HOME]]
    return "\n".join(lines), kb.markup(rows)


@router.callback_query(OWNER, F.data == "otk:home")
async def home_open(call: CallbackQuery, state: FSMContext, outreach: Outreach) -> None:
    await state.clear()
    await show(call, *await home_view(outreach))


# ---------- остановить и включить ----------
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
        text = ("🧪 <b>Тестовый режим включён</b>\n\nОтклики приходят вам в «Избранное» с пометкой, кому они ушли бы. "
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


@router.callback_query(OWNER, F.data == "otk:auto")
async def auto_open(call: CallbackQuery, outreach: Outreach) -> None:
    if outreach.opt.auto:
        text = (f"🤖 <b>Автомат включён</b>\n\nБеру вакансии с оценкой {AUTO_SCORE}–10, не больше {AUTO_LIMIT} в день. "
                "За 30 минут до отправки присылаю текст: не нажмёте «Отмена» — отклик уйдёт.")
        rows = [[kb.btn("⏸ Выключить автомат", "otk:auto:off", kb.BLUE)]]
    else:
        text = (f"🤖 <b>Автомат: отклики без вашего нажатия</b>\n\nБерёт только оценку {AUTO_SCORE}–10 без признаков "
                f"мошенничества, не больше {AUTO_LIMIT} в день. За 30 минут до отправки пришлёт вам текст с кнопкой «Отмена».\n\n"
                "⚠️ <b>Чем рискуете</b>\n"
                "• Не увидите сообщение за 30 минут — отклик уйдёт с той ошибкой, которую мог сделать AI.\n"
                "• Ваше резюме с личными данными получит незнакомый человек. Мошенников отсеиваю, но не всех.\n"
                "• На сообщения незнакомым могут пожаловаться, и Telegram ограничит ваш аккаунт.\n\n"
                "Спокойнее — пачка: вы нажимаете «Отправить все» сами.")
        rows = [[kb.btn("🤖 Понимаю риски, включить", "otk:auto:on", kb.RED)]]
    await show(call, text, kb.markup(rows + [[outreach.stop_button()], [BACK]]))


@router.callback_query(OWNER, F.data.in_({"otk:auto:on", "otk:auto:off"}))
async def auto_set(call: CallbackQuery, outreach: Outreach) -> None:
    on = call.data.endswith(":on")
    if on and outreach.opt.stop:
        return await call.answer("Отклики остановлены. Сначала нажмите «▶️ Снова включить».", show_alert=True)
    if on and (gaps := outreach.missing(await outreach.user())):
        return await call.answer(f"Пока нельзя. {gaps[0][0]}."[:200], show_alert=True)
    await outreach.set(auto=on)
    toast = "🤖 Автомат включён"
    if not on:
        n = 0
        for a in await outreach.queue():            # то, что автомат уже собрался отправить, тоже не уйдёт
            if a.mode == "auto":
                n += await outreach.db.move_application(a.id, "approved", status="draft", send_at=0)
        toast = "Автомат выключен" + (f", {n} из очереди — в черновиках" if n else "")
    await show(call, *await home_view(outreach), toast)


# ---------- время и лимит ----------
@router.callback_query(OWNER, F.data == "otk:hour")
async def hour_open(call: CallbackQuery, outreach: Outreach) -> None:
    now = outreach.opt.hour
    buttons = [kb.btn(f"{kb.mark(h == now)}{h:02d}:00", f"otk:hour:{h}", kb.GREEN if h == now else None) for h in HOURS]
    await show(call, "🕕 <b>Во сколько присылать пачку?</b>\n\nОтправляю работодателям только с "
                     f"{SEND_FROM}:00 до {SEND_TO}:00. Одобрите позже — отклики уйдут утром.",
               kb.markup(kb.grid(buttons, 4) + [[outreach.stop_button()], [BACK]]))


@router.callback_query(OWNER, F.data.startswith("otk:hour:"))
async def hour_set(call: CallbackQuery, outreach: Outreach) -> None:
    hour = app_id(call)
    if hour not in HOURS:
        return await call.answer()
    await outreach.set_hour(hour)
    await show(call, *await home_view(outreach), "Сохранил")


@router.callback_query(OWNER, F.data == "otk:lim")
async def limit_open(call: CallbackQuery, outreach: Outreach) -> None:
    now = outreach.opt.limit
    buttons = [kb.btn(f"{kb.mark(n == now)}{n}", f"otk:lim:{n}", kb.GREEN if n == now else None)
               for n in range(1, LIMIT_MAX + 1)]
    await show(call, "🔢 <b>Сколько откликов в день?</b>\n\nЭто общий лимит: пачка, автомат и кнопка под вакансией вместе. "
                     f"Спокойное число — до {LIMIT_DEFAULT}. Чем больше сообщений незнакомым людям, тем выше риск, что "
                     "Telegram ограничит аккаунт.", kb.markup(kb.grid(buttons, 5) + [[outreach.stop_button()], [BACK]]))


@router.callback_query(OWNER, F.data.startswith("otk:lim:"))
async def limit_set(call: CallbackQuery, outreach: Outreach) -> None:
    n = app_id(call)
    if not 1 <= n <= LIMIT_MAX:
        return await call.answer()
    await outreach.set(limit=n)
    await show(call, *await home_view(outreach), "Сохранил")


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
        return await call.answer("Отклики остановлены. Сначала нажмите «▶️ Снова включить».", show_alert=True)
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
        text = ("🔎 <b>Пока ничего не нашёл</b>\n\nНужны вакансии с оценкой от "
                f"{PACK_SCORE}, не старше 3 дней, с контактом в тексте." if done else f"🔎 {AI_BUSY}")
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
    toast = f"🚀 В очереди: {ok}. {await outreach.eta()}"
    await show(call, *await outreach.pack_view(), toast[:200])


# ---------- один отклик ----------
STATUS = {"approved": "⏳ <b>В очереди на отправку</b>", "sending": "📤 <b>Отправляется прямо сейчас</b>",
          "sent": "✅ <b>Отправлен</b>", "error": "⚠️ <b>Не отправлен</b>", "cancelled": "❌ <b>Отменён</b>",
          "draft": "🚀 <b>Отклик готов</b>"}


async def one_view(o: Outreach, a: Application) -> tuple[str, object]:
    direct = a.kind == "telegram"
    unsure = a.status == "sending" and a.note == UNSURE
    head = "❓ <b>Не знаю, ушёл ли отклик</b>" if unsure else STATUS[a.status]
    if a.status == "sent" and a.test:
        head = "🧪 <b>Тест: лежит у вас в «Избранном»</b>"
    lines = [head, f"<i>{escape(a.title)}</i>", "", f"✉️ Кому: {escape(contact_label(a))}", o.cv_line(a.lang)]
    if a.note and not unsure:
        lines.append(f"❗️ {escape(a.note[:1].upper() + a.note[1:])}")
    own = not direct or a.status == "error"         # откликается владелец: текст копируется нажатием
    if a.text:
        lines += ["", f"<code>{escape(a.text)}</code>" if own else f"<blockquote>{escape(a.text)}</blockquote>"]
    file = kb.btn("📎 Открыть файл", f"otk:file:{a.id}")
    if own:
        rows = [[kb.contact_button(Contact(a.kind, a.contact, contact_label(a)))], [file]]
        if a.status == "draft":
            lines += ["", "Нажмите на текст, чтобы скопировать, и приложите файл резюме."]
            rows.append([kb.btn("✅ Я откликнулся", f"otk:done:{a.id}", kb.GREEN), kb.btn("❌ Убрать", f"otk:del:{a.id}")])
    elif a.status == "draft":
        if o.opt.test:
            lines += ["", "🧪 <i>Тестовый режим: уйдёт вам в «Избранное».</i>"]
        rows = [[o.send_button("🚀 Отправить", f"otk:go:{a.id}")],
                [kb.btn("✏️ Изменить", f"otk:edit:{a.id}"), kb.btn("🔁 Другой вариант", f"otk:re:{a.id}")],
                [file, kb.btn("❌ Убрать", f"otk:del:{a.id}")]]
    elif a.status == "approved":
        lines += ["", await o.eta() if a.send_at <= o.now() else f"🤖 Автомат отправит в {o.clock_text(a.send_at)}."]
        rows = [[kb.btn("❌ Не отправлять", f"otk:no:{a.id}", kb.RED)] +
                ([kb.btn("🚀 Отправить сейчас", f"otk:now:{a.id}", kb.GREEN)] if a.send_at > o.now() else []), [file]]
    elif unsure:
        rows = [[kb.url_btn("💬 Открыть чат", f"https://t.me/{a.contact}")] if not a.test else [],
                [kb.btn("✅ Да, ушёл", f"otk:yes:{a.id}", kb.GREEN)],
                [kb.btn("🔁 Нет, отправить", f"otk:again:{a.id}"), kb.btn("❌ Нет, и не надо", f"otk:lost:{a.id}")]]
    else:
        rows = []
    back = kb.btn("‹ Готовые отклики", "otk:pack") if direct else kb.btn("‹ К списку", "otk:hand")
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
    await show(call, *await (outreach.pack_view() if a.kind == "telegram" else outreach.hand_view()), "Убрал")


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
        return await call.answer("Отклики остановлены. Сначала нажмите «▶️ Снова включить».", show_alert=True)
    waiting = ("approved", "draft") if a and a.mode == "auto" else "approved"
    if a is None or not await db.move_application(a.id, waiting, status="approved", send_at=outreach.now()):
        return await call.answer(OLD, show_alert=True)
    await show(call, *await one_view(outreach, await db.get_application(a.id)), "🚀 Не жду 30 минут")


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
    """Почта, телефон, сайт: владелец откликнулся сам."""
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
            return await call.answer("Отклики остановлены. Сначала нажмите «▶️ Снова включить».", show_alert=True)
        # sent_at не обнуляем: владелец мог ошибиться, поэтому в дневной лимит эта попытка всё равно входит
        await db.move_application(a.id, "sending", status="approved", note="", tries=0, send_at=outreach.now())
        toast = "🔁 Поставил в очередь ещё раз"
    else:
        await db.move_application(a.id, "sending", status="cancelled", note="не ушёл")
        toast = f"Хорошо. На всякий случай {CONTACT_DAYS} дней этому человеку не пишу" if a.maybe_at else "Хорошо, не отправляю"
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


async def write(call: CallbackQuery, outreach: Outreach, me: User, m, again: bool = False) -> tuple[str, str] | None:
    """Текст от AI; не вышло — объясняем и возвращаем None."""
    await typing(call.message)
    try:
        return await outreach.write(me, m, again)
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
    got = await write(call, outreach, me, m, again=True)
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
    got = outreach.contact_of(m, info)
    why = ""
    if outreach.opt.stop:
        why = "Отклики остановлены. Включить снова: «🏠 Меню» → «🚀 Отклики»."
    elif not got or got[0] != "telegram":
        why = "В тексте вакансии нет @имени работодателя, поэтому сам написать не могу. Откликнитесь вручную."
    elif info.scam:
        why = "Похоже на мошенничество, поэтому резюме не отправляю. Если уверены в вакансии, напишите сами."
    elif await db.is_applied(me.id, chat_id, message_id):
        why = "На эту вакансию вы уже откликнулись."
    elif await outreach.was_contacted(got[1], 0, outreach.opt.test):
        why = f"@{got[1]} уже получал ваш отклик за последние {CONTACT_DAYS} дней."
    if why:
        return await call.answer(why[:200], show_alert=True)
    if await show_gaps(call, outreach, me):
        return
    if not ai_allowed(me.id):
        return await call.answer(f"На сегодня хватит: {AI_PER_DAY} запросов к AI в день.", show_alert=True)
    await call.answer("✍️ Пишу отклик…")
    if bad := await outreach.person_problem(got[1]):
        await call.message.answer(f"😕 Сам написать не могу: @{escape(got[1])} — {escape(bad)}.")
        return
    if outreach.opt.stop:                           # остановили или Telegram ограничил аккаунт
        return
    made = await write(call, outreach, me, m)
    if not made:
        return
    score = info.scores.get(me.id, (None, ""))[0]
    a = await db.add_application(m, me.id, title=await service.title_of(m), kind="telegram", contact=got[1], text=made[0],
                                 lang=made[1], score=score, mode="card", test=int(outreach.opt.test))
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
