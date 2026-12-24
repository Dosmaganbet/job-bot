"""«🛠 Управление ботом» — только для админа (ADMIN_ID): группы, сайты, люди, приглашения, аренда, рассылка."""
from __future__ import annotations

import asyncio
import logging
import time
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..config import Settings
from ..db import Database, User, now
from ..feeds import RECOMMENDED, FeedError, check_feed
from ..maintenance import send_backup
from ..reader import ChatInfo, Reader, ReaderError
from ..sender import Outgoing, Sender
from ..service import VacancyService, plural
from ..theme import AUTO, OFF, ON, day_word
from . import keyboards as kb
from .common import IsAdmin, show
from .newyear import bot_link, share_url
from .search import summary_lines

log = logging.getLogger(__name__)

router = Router(name="admin")
router.message.filter(IsAdmin())
router.callback_query.filter(IsAdmin())

PAGE = 10
_groups_cache: list[ChatInfo] = []   # список «моих групп» для листания страниц
_tasks: set[asyncio.Task] = set()
TEXT = F.text & ~F.text.in_(kb.MENU_TEXTS) & ~F.text.startswith("/")
HOME = kb.btn("‹ Управление", "adm:home")


class AddSource(StatesGroup):
    waiting = State()


class AddFeed(StatesGroup):
    waiting = State()


class Cast(StatesGroup):
    waiting = State()


class Price(StatesGroup):
    waiting = State()


def fmt_time(ts: int, tz: int = 5) -> str:
    return time.strftime("%d.%m %H:%M", time.gmtime(ts + tz * 3600))


def fmt_day(ts: int, tz: int = 5) -> str:
    return time.strftime("%d.%m.%Y", time.gmtime(ts + tz * 3600))


def paged(items: list, page: int, size: int = PAGE) -> tuple[list, int, int]:
    pages = max(1, (len(items) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    return items[page * size:(page + 1) * size], page, pages


# ---------- главный экран ----------
async def home_view(db: Database, reader: Reader, service: VacancyService) -> tuple[str, object]:
    users = await db.list_users()
    sources = await db.list_sources()
    feeds = await db.list_feeds()
    broken = sum(bool(s.last_error) for s in sources) + sum(bool(f["last_error"]) for f in feeds)
    problems = []
    if not reader.available:
        problems.append(f"❗️ Группы не читаются: {escape(reader.status)}")
    if not sources:
        problems.append("❗️ Нет ни одной группы — добавьте в «📡 Группы»")
    if broken:
        problems.append(f"⚠️ С ошибками: {broken} (см. «📡 Группы» и «🌐 Сайты»)")
    if service.ai_on and not service.ai.available():
        problems.append("⚠️ AI на паузе (лимит) — пока подбираю по словам")
    blocked = sum(u.blocked for u in users)
    ends = sum(1 for u in users if u.access_until and u.id != service.admin_id and not service.has_access(u))
    people = f"👥 Людей: <b>{len(users)}</b> · ищут: {len(await db.active_users())}"
    people += f" · доступ закончился: {ends}" if ends else ""
    people += f" · заблокировали бота: {blocked}" if blocked else ""
    backup = int(await db.kv_get("last_backup", "0") or 0)
    day = await db.sent_total(now() - 86400)
    lines = ["🛠 <b>Управление ботом</b>", "", *(problems or ["🟢 Всё работает"]), "", people,
             f"📡 Групп: {len(sources)} · 🌐 сайтов: {len(feeds)}",
             f"📨 Разослал за сутки: {day} {plural(day)}",
             f"🧠 AI: {'подключён' if service.ai_on else 'не подключён'}",
             f"💾 Копия базы: {fmt_time(backup, service.tz_offset) if backup else 'ещё не было'}"]
    fresh = await db.count_candidates()
    return "\n".join(lines), kb.markup([
        [kb.btn("📡 Группы", "adm:src:0"), kb.btn("🌐 Сайты", "adm:feeds")],
        [kb.btn("👥 Люди", "adm:u:0"), kb.btn("🎟 Пригласить", "adm:invite")],
        [kb.btn("💳 Аренда", "adm:rent"), kb.btn("📣 Рассылка", "adm:cast")],
        [kb.btn(f"🧭 Новые группы · {fresh}" if fresh else "🧭 Новые группы", "adm:suggest"),
         kb.btn("🎄 Новый год", "adm:ny")],
        [kb.btn("📊 Статистика", "adm:stats"), kb.btn("💾 Копия базы", "adm:backup")],
        [kb.HOME],
    ])


@router.message(Command("admin"))
@router.message(F.text.in_({kb.OLD_ADMIN, kb.OLD_ADMIN2}))
async def admin_menu(message: Message, state: FSMContext, db: Database, reader: Reader,
                     service: VacancyService) -> None:
    await state.clear()
    await show(message, *await home_view(db, reader, service))


@router.callback_query(F.data == "adm:home")
async def cb_home(call: CallbackQuery, state: FSMContext, db: Database, reader: Reader,
                  service: VacancyService) -> None:
    await state.clear()
    await show(call, *await home_view(db, reader, service))


# ---------- группы-источники ----------
async def _sync_now(reader: Reader) -> None:
    try:
        await reader.sync_all(backlog=True)
    except Exception:
        log.exception("Не удалось подтянуть вакансии после добавления группы")
        reader.alert("sync-after-add", "Не удалось сразу подтянуть вакансии новой группы — "
                                       "попробую ещё раз при плановой проверке (раз в 5 минут).")


def _start_sync(reader: Reader) -> None:
    task = asyncio.create_task(_sync_now(reader))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def add_source(reader: Reader, db: Database, info: ChatInfo) -> str:
    created = await db.add_source(info.chat_id, info.title, info.username)
    await reader.reload_sources()
    _start_sync(reader)          # сразу подтянуть вакансии новой группы за последние дни
    return (f"✅ Группа «{escape(info.title)}» добавлена. Подтягиваю вакансии за последние дни…"
            if created else f"Группа «{escape(info.title)}» уже в списке.")


AUTO_KEY = "auto_groups"          # «читать все группы аккаунта, включая новые»
AUTO_EVERY = 30 * 60               # как часто искать новые группы


async def add_many(reader: Reader, db: Database, groups: list[ChatInfo]) -> int:
    """Добавляет сразу много групп: одна перезагрузка читателя и одна подтяжка вакансий."""
    added = {s.chat_id for s in await db.list_sources()}
    new = [g for g in groups if g.chat_id not in added]
    for g in new:
        await db.add_source(g.chat_id, g.title, g.username)
    if new:
        await reader.reload_sources()
        _start_sync(reader)
    return len(new)


async def auto_add(db: Database, reader: Reader) -> int:
    """«Авто»: новые группы аккаунта-читателя. Те, что админ убрал сам, не возвращаем."""
    if await db.kv_get(AUTO_KEY) != "1" or not reader.available:
        return 0
    removed = await db.removed_sources()
    return await add_many(reader, db, [g for g in await reader.my_groups() if g.chat_id not in removed])


async def auto_groups_loop(db: Database, reader: Reader) -> None:
    """Если включено «Авто», раз в 30 минут добавляет в источники новые группы аккаунта-читателя."""
    await asyncio.sleep(90)
    while True:
        try:
            n = await auto_add(db, reader)
            if n:
                log.info("Авто: добавлено новых групп-источников: %s", n)
        except Exception:
            log.exception("Авто-добавление групп не удалось, попробую позже")
        await asyncio.sleep(AUTO_EVERY)


async def sources_view(db: Database, page: int = 0) -> tuple[str, object]:
    sources = await db.list_sources()
    add = [[kb.btn("➕ Выбрать из моих групп", "adm:mygroups:0", kb.BLUE)],
           [kb.btn("🔗 По ссылке", "adm:addsrc"), kb.btn("🧭 Найти новые", "adm:suggest")], [HOME]]
    if not sources:
        return ("📡 <b>Группы</b>\n\nПока ни одной. Отсюда бот берёт вакансии: выберите группы, в которых состоит "
                "ваш аккаунт.", kb.markup(add))
    sources.sort(key=lambda s: (not s.last_error, s.title.lower()))      # с ошибками — первыми
    chunk, page, pages = paged(sources, page)
    broken = sum(bool(s.last_error) for s in sources)
    text = (f"📡 <b>Группы</b> · {len(sources)}\n\n" +
            (f"⚠️ С ошибками: {broken} — нажмите, чтобы узнать почему.\n" if broken else "Все читаются без ошибок.\n") +
            "Нажмите на группу, чтобы открыть или убрать.")
    rows = [[kb.btn(f"{'⚠️ ' if s.last_error else ''}{s.title}"[:50], f"adm:s:{s.chat_id}:{page}")] for s in chunk]
    return text, kb.markup(rows + [kb.pager(page, pages, "adm:src:")] + add)


@router.message(Command("groups"))
async def cmd_groups(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    await show(message, *await sources_view(db))


@router.callback_query(F.data.startswith("adm:src:"))
async def cb_sources(call: CallbackQuery, state: FSMContext, db: Database) -> None:
    await state.clear()
    await show(call, *await sources_view(db, int(call.data.split(":")[2])))


@router.callback_query(F.data.startswith("adm:s:"))
async def cb_source(call: CallbackQuery, db: Database) -> None:
    _, _, chat_id, page = call.data.split(":")
    s = await db.get_source(int(chat_id))
    if s is None:
        return await show(call, *await sources_view(db, int(page)))
    text = f"📡 <b>{escape(s.title)}</b>\n\n" + (f"@{s.username}\n" if s.username else "Закрытая группа\n") + \
           f"ID: <code>{s.chat_id}</code>\nВакансий за неделю: {await db.count_messages(s.chat_id, now() - 7 * 86400)}"
    if s.last_error:
        text += f"\n\n⚠️ {escape(s.last_error)}"
    await show(call, text, kb.markup([
        [kb.url_btn("🔗 Открыть", f"https://t.me/{s.username}")] if s.username else [],
        [kb.btn("🗑 Убрать из бота", f"adm:sd:{s.chat_id}:{page}", kb.RED)], [kb.btn("‹ Группы", f"adm:src:{page}")]]))


@router.callback_query(F.data.startswith("adm:sd:"))
async def cb_del_source_ask(call: CallbackQuery, db: Database) -> None:
    _, _, chat_id, page = call.data.split(":")
    s = await db.get_source(int(chat_id))
    if s is None:
        return await show(call, *await sources_view(db, int(page)))
    await show(call, f"🗑 Убрать группу <b>{escape(s.title)}</b>?\n\nНовые вакансии из неё приходить не будут. Из самой "
                     "группы аккаунт не выйдет, и вернуть её можно в любой момент: «➕ Выбрать из моих групп».",
               kb.markup([[kb.btn("Да, убрать", f"srcdel:{chat_id}:{page}", kb.RED),
                           kb.btn("Отмена", f"adm:s:{chat_id}:{page}")]]))


@router.callback_query(F.data.startswith("srcdel:"))
async def cb_del_source(call: CallbackQuery, db: Database, reader: Reader) -> None:
    parts = call.data.split(":")
    await db.delete_source(int(parts[1]))
    await reader.reload_sources()
    text, markup = await sources_view(db, int(parts[2]) if len(parts) > 2 else 0)
    await show(call, text, markup, "Убрал")


@router.message(Command("delgroup"))
async def cmd_delgroup(message: Message, command: CommandObject, db: Database, reader: Reader) -> None:
    try:
        chat_id = int((command.args or "").strip())
    except ValueError:
        await message.answer("Пример: /delgroup -1001234567890 (ID видно в /groups)")
        return
    ok = await db.delete_source(chat_id)
    await reader.reload_sources()
    await message.answer("Группа удалена" if ok else "Такой группы нет в списке")


async def do_add_link(message: Message, link: str, db: Database, reader: Reader) -> None:
    back = kb.markup([[kb.btn("‹ Группы", "adm:src:0")]])
    try:
        info = await reader.resolve(link)
    except ReaderError as e:
        await message.answer(f"❌ {escape(str(e))}", reply_markup=back)
        return
    await message.answer(await add_source(reader, db, info), reply_markup=back)


ADD_LINK = ("🔗 <b>Добавить группу по ссылке</b>\n\nПришлите ссылку или @username:\n<code>@jobs_kz</code>\n"
            "<code>https://t.me/jobs_kz</code>\n<code>https://t.me/+AbCdEf123</code>\n\n"
            "Ваш аккаунт должен уже состоять в группе: сам бот никуда не вступает.")


@router.message(Command("addgroup"))
async def cmd_addgroup(message: Message, command: CommandObject, state: FSMContext, db: Database,
                       reader: Reader) -> None:
    if command.args:
        return await do_add_link(message, command.args, db, reader)
    await state.set_state(AddSource.waiting)
    await message.answer(ADD_LINK)


@router.callback_query(F.data == "adm:addsrc")
async def cb_addsrc(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddSource.waiting)
    await show(call, ADD_LINK, kb.markup([[kb.btn("‹ Группы", "adm:src:0")]]))


@router.message(AddSource.waiting, TEXT)
async def addsrc_text(message: Message, state: FSMContext, db: Database, reader: Reader) -> None:
    await state.clear()
    await do_add_link(message, message.text, db, reader)


async def mygroups_view(page: int, db: Database) -> tuple[str, object]:
    if not _groups_cache:
        return "Ваш аккаунт не состоит ни в одной группе.", kb.markup([[kb.btn("‹ Группы", "adm:src:0")]])
    added = {s.chat_id for s in await db.list_sources()}
    chunk, page, pages = paged(_groups_cache, page)
    rows = [[kb.btn((("✅ " if g.chat_id in added else "➕ ") + g.title)[:50], f"mg:t:{g.chat_id}:{page}",
                    kb.GREEN if g.chat_id in added else None)] for g in chunk]
    auto = await db.kv_get(AUTO_KEY) == "1"
    have = sum(g.chat_id in added for g in _groups_cache)
    text = (f"➕ <b>Группы вашего аккаунта</b>\n\nЧитаю {have} из {len(_groups_cache)}. Нажмите, чтобы добавить или "
            "убрать.\n\n🔄 <b>Авто</b> — читать все группы и сразу подключать новые, в которые вступит аккаунт.")
    return text, kb.markup(rows + [
        kb.pager(page, pages, "mgp:"),
        [kb.btn("✅ Добавить все", f"mg:all:{page}"),
         kb.btn("🔄 Авто: включено" if auto else "🔄 Авто: выключено", f"mg:auto:{page}", kb.GREEN if auto else None)],
        [kb.btn("‹ Группы", "adm:src:0")]])


@router.message(Command("mygroups"))
async def cmd_mygroups(message: Message, db: Database, reader: Reader) -> None:
    try:
        _groups_cache[:] = await reader.my_groups()
    except ReaderError as e:
        await message.answer(f"❌ {escape(str(e))}")
        return
    await show(message, *await mygroups_view(0, db))


@router.callback_query(F.data == "adm:mygroups:0")
async def cb_mygroups(call: CallbackQuery, db: Database, reader: Reader) -> None:
    try:
        _groups_cache[:] = await reader.my_groups()
    except ReaderError as e:
        return await call.answer(str(e)[:190], show_alert=True)
    await show(call, *await mygroups_view(0, db))


async def _need_groups(reader: Reader) -> None:
    """После перезапуска бота список групп пуст — загружаем снова, чтобы старые кнопки работали."""
    if not _groups_cache:
        try:
            _groups_cache[:] = await reader.my_groups()
        except ReaderError as e:
            log.info("Список групп не загрузился: %s", e)


@router.callback_query(F.data.startswith("mgp:"))
async def cb_mygroups_page(call: CallbackQuery, db: Database, reader: Reader) -> None:
    await _need_groups(reader)
    await show(call, *await mygroups_view(int(call.data.split(":")[1]), db))


@router.callback_query(F.data.startswith("mg:all:"))
async def cb_add_all(call: CallbackQuery, db: Database, reader: Reader) -> None:
    await _need_groups(reader)
    n = await add_many(reader, db, _groups_cache)
    text, markup = await mygroups_view(int(call.data.split(":")[2]), db)
    await show(call, text, markup, f"Добавил: {n}. Подтягиваю вакансии…" if n else "Все группы уже добавлены")


@router.callback_query(F.data.startswith("mg:auto:"))
async def cb_auto(call: CallbackQuery, db: Database, reader: Reader) -> None:
    await _need_groups(reader)
    on = await db.kv_get(AUTO_KEY) != "1"
    await db.kv_set(AUTO_KEY, "1" if on else "0")
    n = await add_many(reader, db, _groups_cache) if on else 0
    text, markup = await mygroups_view(int(call.data.split(":")[2]), db)
    await show(call, text, markup, ("Включил" + (f", добавил групп: {n}" if n else "")) if on else "Выключил")


@router.callback_query(F.data.startswith("mg:t:"))
async def cb_toggle_group(call: CallbackQuery, db: Database, reader: Reader) -> None:
    _, _, chat_id, page = call.data.split(":")
    chat_id = int(chat_id)
    await _need_groups(reader)
    if await db.get_source(chat_id):
        await db.delete_source(chat_id)
        await reader.reload_sources()
        toast = "Убрал"
    else:
        info = next((g for g in _groups_cache if g.chat_id == chat_id), None)
        if not info:
            return await call.answer("Список устарел, откройте его заново", show_alert=True)
        await add_source(reader, db, info)
        toast = "Добавил! Подтягиваю вакансии…"
    text, markup = await mygroups_view(int(page), db)
    await show(call, text, markup, toast)


# ---------- приглашения ----------
TERMS = ((7, "7 дней"), (30, "30 дней"), (90, "90 дней"), (0, "♾ Без срока"))


async def invite_view(db: Database, bot: Bot, days: int) -> tuple[str, object]:
    code = await db.create_invite(days)
    link = f"{await bot_link(bot)}?start={code}"
    term = f"на {days} {day_word(days)}" if days else "без срока"
    share = share_url(link, "Бот сам находит вакансии под вас и присылает в Telegram. Ваше приглашение:")
    return (f"🎟 <b>Приглашение {term}</b>\n\n{link}\n\nКод: <code>{code}</code>\n\n"
            "Одноразовое: сработает у одного человека. Тем, у кого доступ уже есть, продлит его.",
            kb.markup([[kb.url_btn("💌 Отправить", share, kb.BLUE)], [kb.btn("🎟 Ещё одно", "adm:invite"), HOME]]))


@router.message(Command("invite"))
async def cmd_invite(message: Message, command: CommandObject, db: Database, bot: Bot) -> None:
    days = int(command.args) if (command.args or "").strip().isdigit() else 0
    await show(message, *await invite_view(db, bot, min(days, 3650)))


@router.callback_query(F.data == "adm:invite")
async def cb_invite(call: CallbackQuery, db: Database) -> None:
    unused = len(await db.list_invites())
    text = "🎟 <b>Пригласить человека</b>\n\nНа какой срок открыть доступ?"
    if unused:
        text += f"\n\nНеиспользованных приглашений: {unused}"
    await show(call, text, kb.markup(kb.grid([kb.btn(name, f"adm:inv:{d}") for d, name in TERMS]) + [[HOME]]))


@router.callback_query(F.data.startswith("adm:inv:"))
async def cb_invite_new(call: CallbackQuery, db: Database, bot: Bot) -> None:
    await show(call, *await invite_view(db, bot, int(call.data.split(":")[2])))


# ---------- люди ----------
def user_icon(u: User, service: VacancyService) -> str:
    if u.id == service.admin_id:
        return "👑"
    if u.blocked:
        return "🚫"
    if not service.has_access(u):
        return "🔒"
    return "⏸" if u.paused else "🟢"


async def users_view(db: Database, service: VacancyService, page: int = 0) -> tuple[str, object]:
    users = sorted(await db.list_users(), key=lambda u: -max(u.last_seen, u.joined_at))
    chunk, page, pages = paged(users, page)
    text = (f"👥 <b>Люди</b> · {len(users)}\n\n🟢 ищет · ⏸ пауза · 🔒 доступ закончился · 🚫 заблокировал бота\n\n"
            "Нажмите на человека: срок доступа, поиск, удаление.")
    rows = [[kb.btn(f"{user_icon(u, service)} {u.name or u.id}"[:50], f"adm:uc:{u.id}:{page}")] for u in chunk]
    return text, kb.markup(rows + [kb.pager(page, pages, "adm:u:"), [kb.btn("🎟 Пригласить", "adm:invite"), HOME]])


@router.message(Command("users"))
async def cmd_users(message: Message, db: Database, service: VacancyService) -> None:
    await show(message, *await users_view(db, service))


@router.callback_query(F.data.startswith("adm:u:"))
async def cb_users(call: CallbackQuery, db: Database, service: VacancyService) -> None:
    await show(call, *await users_view(db, service, int(call.data.split(":")[2])))


async def user_view(db: Database, service: VacancyService, uid: int, page: int) -> tuple[str, object] | None:
    u = await db.get_user(uid)
    if u is None:
        return None
    tz = service.tz_offset
    f = await db.funnel(uid)
    lines = [f"{user_icon(u, service)} <b>{escape(u.name) or uid}</b>", f"ID: <code>{uid}</code>", "",
             f"📅 С нами с {fmt_day(u.joined_at, tz)}" +
             (f", заходил {fmt_time(u.last_seen, tz)}" if u.last_seen else ""),
             f"📨 Получил за месяц: {await db.count_sent(uid, now() - 30 * 86400)} · ✅ откликов: {f['total']}", ""]
    flt = await db.get_filter(uid)
    lines += summary_lines(u, flt) if not flt.is_empty() else ["Поиск ещё не настроен"]
    rows = []
    if uid != service.admin_id:
        lines += ["", f"🎟 Доступ: до {fmt_day(u.access_until, tz)}" if u.access_until else "🎟 Доступ: без срока"]
        plus = "+" if u.access_until else ""
        rows.append([kb.btn(f"{plus}{d} {day_word(d)}", f"adm:ud:{uid}:{d}:{page}") for d, _ in TERMS if d])
        if u.access_until:
            rows.append([kb.btn("♾ Без срока", f"adm:ud:{uid}:0:{page}")])
        else:
            lines.append("<i>Чтобы ограничить срок, выберите число дней.</i>")
        pay = await db.last_payment(uid)
        if pay:
            lines.append(f"💳 Последняя оплата: {pay['stars']} ⭐️, {fmt_day(pay['paid_at'], tz)}")
            rows.append([kb.btn(f"💸 Вернуть {pay['stars']} ⭐️", f"adm:rf:{uid}:{page}")])
        rows.append([kb.btn("🗑 Удалить", f"udel:{uid}:{page}", kb.RED)])
    return "\n".join(lines), kb.markup(rows + [[kb.btn("‹ Люди", f"adm:u:{page}")]])


async def show_user(call: CallbackQuery, db: Database, service: VacancyService, uid: int, page: int,
                    toast: str | None = None) -> None:
    view = await user_view(db, service, uid, page) or await users_view(db, service, page)
    await show(call, *view, toast)


@router.callback_query(F.data.startswith("adm:uc:"))
async def cb_user(call: CallbackQuery, db: Database, service: VacancyService) -> None:
    _, _, uid, page = call.data.split(":")
    await show_user(call, db, service, int(uid), int(page))


@router.callback_query(F.data.startswith("adm:ud:"))
async def cb_user_days(call: CallbackQuery, db: Database, service: VacancyService) -> None:
    _, _, uid, days, page = call.data.split(":")
    uid, days = int(uid), int(days)
    u = await db.get_user(uid)
    if u is None:
        return await show_user(call, db, service, uid, int(page), "Человека уже нет")
    if not days:
        await db.update_user(uid, access_until=0, access_warned=0)
    elif u.access_until:
        await db.extend_access(uid, days)
    else:
        await db.update_user(uid, access_until=now() + days * 86400, access_warned=0)
    await show_user(call, db, service, uid, int(page), "Сохранил")


@router.callback_query(F.data.startswith("adm:rf:"))
async def cb_refund_ask(call: CallbackQuery, db: Database) -> None:
    _, _, uid, page = call.data.split(":")
    pay = await db.last_payment(int(uid))
    if not pay:
        return await call.answer("Возвращать нечего", show_alert=True)
    await show(call, f"💸 Вернуть <b>{pay['stars']} ⭐️</b>?\n\nЗвёзды вернутся человеку, а его доступ сократится на "
                     f"{pay['days']} {day_word(pay['days'])}.",
               kb.markup([[kb.btn("Да, вернуть", f"adm:rfok:{uid}:{page}", kb.RED),
                           kb.btn("Отмена", f"adm:uc:{uid}:{page}")]]))


@router.callback_query(F.data.startswith("adm:rfok:"))
async def cb_refund(call: CallbackQuery, bot: Bot, db: Database, service: VacancyService) -> None:
    _, _, uid, page = call.data.split(":")
    uid = int(uid)
    pay = await db.last_payment(uid)
    if not pay:
        return await show_user(call, db, service, uid, int(page), "Уже возвращено")
    try:
        await bot.refund_star_payment(user_id=uid, telegram_payment_charge_id=pay["charge_id"])
    except TelegramBadRequest as e:
        return await call.answer(f"Telegram не вернул звёзды: {e.message}"[:190], show_alert=True)
    await db.mark_refunded(pay["charge_id"])
    u = await db.get_user(uid)
    if u and u.access_until:
        await db.update_user(uid, access_until=max(1, u.access_until - pay["days"] * 86400))
    await show_user(call, db, service, uid, int(page), "Вернул")


@router.callback_query(F.data.startswith("udel:"))
async def cb_user_del(call: CallbackQuery, db: Database) -> None:
    parts = call.data.split(":")
    uid, page = int(parts[1]), parts[2] if len(parts) > 2 else "0"
    u = await db.get_user(uid)
    await show(call, f"🗑 Удалить <b>{escape(u.name) if u else uid}</b>?\n\nПропадут доступ, поиск, избранное и отклики. "
                     "Вернуть их будет нельзя.",
               kb.markup([[kb.btn("Да, удалить", f"udelok:{uid}:{page}", kb.RED),
                           kb.btn("Отмена", f"adm:uc:{uid}:{page}")]]))


@router.callback_query(F.data.startswith("udelok:"))
async def cb_user_del_ok(call: CallbackQuery, db: Database, service: VacancyService) -> None:
    parts = call.data.split(":")
    uid, page = int(parts[1]), int(parts[2]) if len(parts) > 2 else 0
    if uid == service.admin_id:
        return await call.answer("Себя удалить нельзя", show_alert=True)
    ok = await db.delete_user(uid)
    service.forget_feed(uid)
    text, markup = await users_view(db, service, page)
    await show(call, text, markup, "Удалил" if ok else "Уже удалён")


@router.message(Command("deluser"))
async def cmd_deluser(message: Message, command: CommandObject, db: Database, service: VacancyService) -> None:
    try:
        uid = int((command.args or "").strip())
    except ValueError:
        await message.answer("Пример: /deluser 123456789 (ID видно в /users)")
        return
    if uid == service.admin_id:
        await message.answer("Себя удалить нельзя")
        return
    await message.answer("Удалён" if await db.delete_user(uid) else "Такого пользователя нет")


# ---------- рассылка ----------
def cast_targets(users: list[User], admin_id: int) -> list[int]:
    return [u.id for u in users if not u.blocked and u.id != admin_id]


@router.callback_query(F.data == "adm:cast")
async def cb_cast(call: CallbackQuery, state: FSMContext, db: Database, service: VacancyService) -> None:
    n = len(cast_targets(await db.list_users(), service.admin_id))
    await state.set_state(Cast.waiting)
    await show(call, f"📣 <b>Рассылка</b>\n\nНапишите сообщение — его получат {n} {plural(n, 'человек', 'человека', 'человек')}. "
                     "Жирный текст и ссылки сохранятся. Сначала покажу, как оно будет выглядеть.",
               kb.markup([[HOME]]))


@router.message(Cast.waiting, TEXT)
async def cast_preview(message: Message, state: FSMContext, db: Database, service: VacancyService) -> None:
    n = len(cast_targets(await db.list_users(), service.admin_id))
    await state.set_state(None)
    await state.update_data(cast=message.html_text)
    await message.answer(message.html_text)
    await message.answer("👆 Так увидят люди. Отправить?" if n else "Кроме вас, в боте пока никого нет.",
                         reply_markup=kb.markup([[kb.btn(f"📣 Отправить · {n}", "adm:castok", kb.GREEN)] if n else [],
                                                 [kb.btn("✏️ Переписать", "adm:cast"), HOME]]))


@router.callback_query(F.data == "adm:castok")
async def cast_send(call: CallbackQuery, state: FSMContext, db: Database, service: VacancyService) -> None:
    text = (await state.get_data()).get("cast")
    await state.clear()
    if not text:
        return await call.answer("Рассылка уже отправлена или устарела", show_alert=True)
    ids = cast_targets(await db.list_users(), service.admin_id)
    for uid in ids:
        service.sender.put(Outgoing(uid, text))
    await show(call, f"📣 Отправляю: {len(ids)}. Обычно это меньше минуты.", kb.markup([[HOME]]), "Поехали!")


# ---------- аренда: срок и оплата ----------
TRIALS = (0, 3, 7, 14)
PRICES = (0, 100, 250, 500)


async def rent_view(db: Database, service: VacancyService, settings: Settings) -> tuple[str, object]:
    paid, stars = await db.payment_totals()
    opened = settings.access_mode == "open"
    text = ("💳 <b>Аренда</b>\n\n"
            "<b>По приглашениям.</b> Человек платит вам как удобно, вы даёте ссылку на 30 дней из «🎟 Пригласить». "
            "За два дня до конца бот сам напомнит продлить.\n\n"
            "<b>Звёздами Telegram.</b> Когда срок подходит к концу, человек продлевает сам, прямо в боте.\n\n"
            f"🚪 Вход: {'открытый, до ' + str(settings.max_users) + ' человек' if opened else 'только по приглашениям'}\n"
            f"🎁 Пробный период: {f'{service.trial_days} ' + day_word(service.trial_days) if service.trial_days else 'нет, доступ без срока'}"
            f"{'' if opened else ' (действует при открытом входе)'}\n"
            f"⭐️ Цена 30 дней: {f'{service.stars_price} звёзд' if service.stars_price else 'оплата в боте выключена'}")
    if paid:
        text += f"\n📈 Оплат: {paid} на {stars} ⭐️"
    return text, kb.markup([
        [kb.btn(kb.mark(v == service.trial_days) + (f"🎁 {v} дн." if v else "🎁 Нет"), f"adm:tr:{v}",
                kb.GREEN if v == service.trial_days else None) for v in TRIALS],
        [kb.btn(kb.mark(v == service.stars_price) + (f"⭐️ {v}" if v else "⭐️ Выкл"), f"adm:pr:{v}",
                kb.GREEN if v == service.stars_price else None) for v in PRICES],
        [kb.btn("✏️ Своя цена", "adm:prown")], [kb.btn("🎟 Пригласить", "adm:invite"), HOME]])


@router.callback_query(F.data == "adm:rent")
async def cb_rent(call: CallbackQuery, state: FSMContext, db: Database, service: VacancyService,
                  settings: Settings) -> None:
    await state.clear()
    await show(call, *await rent_view(db, service, settings))


@router.callback_query(F.data.startswith(("adm:tr:", "adm:pr:")))
async def cb_rent_set(call: CallbackQuery, db: Database, service: VacancyService, settings: Settings) -> None:
    _, what, value = call.data.split(":")
    await service.set_option("trial_days" if what == "tr" else "stars_price", int(value))
    text, markup = await rent_view(db, service, settings)
    await show(call, text, markup, "Сохранил")


@router.callback_query(F.data == "adm:prown")
async def cb_price(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Price.waiting)
    await show(call, "⭐️ Напишите цену 30 дней в звёздах — число от 1 до 10000.",
               kb.markup([[kb.btn("‹ Аренда", "adm:rent")]]))


@router.message(Price.waiting, TEXT)
async def price_text(message: Message, state: FSMContext, db: Database, service: VacancyService,
                     settings: Settings) -> None:
    value = message.text.strip()
    if not value.isdecimal() or not 1 <= int(value) <= 10000:
        await message.answer("Нужно число от 1 до 10000.")
        return
    await state.clear()
    await service.set_option("stars_price", int(value))
    await show(message, *await rent_view(db, service, settings))


# ---------- новогодний режим для всех ----------
NY_RULES = ((AUTO, "🗓 Сам: с 10 декабря по 14 января"), (ON, "🎄 Включён всегда"), (OFF, "🚫 Выключен"))


@router.callback_query(F.data.startswith("adm:ny"))
async def cb_ny(call: CallbackQuery, service: VacancyService) -> None:
    toast = None
    if call.data.startswith("adm:ny:") and (rule := call.data.split(":")[2]) in (AUTO, ON, OFF):
        await service.set_option("theme_default", rule)
        toast = "Сохранил"
    rows = [[kb.btn(kb.mark(v == service.theme_default) + label, f"adm:ny:{v}",
                    kb.GREEN if v == service.theme_default else None)] for v, label in NY_RULES]
    await show(call, "🎄 <b>Новогодний режим для всех</b>\n\nГирлянды, предсказания, подарки дня, итоги года и "
                     "поздравление 1 января.\n\nКаждый может включить или выключить его для себя в «⚙️ Настройки» — "
                     "личный выбор важнее этого правила.", kb.markup(rows + [[HOME]]), toast)


# ---------- статистика ----------
async def stats_text(db: Database, reader: Reader, sender: Sender, service: VacancyService, settings) -> str:
    c = await db.counters()
    users = await db.list_users()
    sources = await db.list_sources()
    tz = service.tz_offset
    ai = escape(service.ai.status()) if service.ai_on else "выключен (нет ключей GROQ_API_KEY / GEMINI_API_KEY)"
    backup = int(await db.kv_get("last_backup", "0") or 0)
    lines = [
        "📊 <b>Статистика за всё время</b>", "",
        f"📥 Прочитано сообщений: {c.get('messages_read', 0)}",
        f"📨 Отправлено вакансий: {c.get('vacancies_sent', 0)}",
        f"♻️ Повторов склеено: {c.get('dup_fuzzy', 0)}",
        f"🌐 С сайтов: {c.get('feed_items', 0)} (не для Казахстана: {c.get('feed_region_skipped', 0)})",
        f"⚠️ Помечено мошеннических: {c.get('scam_flagged', 0)}",
        f"🙅 Отсеяно: AI — {c.get('ai_filtered', 0)}, по зарплате — {c.get('salary_filtered', 0)}, "
        f"👎 — {c.get('dislikes', 0)}",
        "", "👥 <b>Люди</b>",
        f"Всего: {len(users)}, на паузе: {sum(u.paused for u in users)}, с AI-подбором: {sum(bool(u.profile) for u in users)}",
        f"Вход: {'открытый, лимит ' + str(settings.max_users) if settings.access_mode == 'open' else 'по приглашениям'}",
        f"Собеседований: {c.get('stage_interview', 0)}, офферов: {c.get('stage_offer', 0)}",
        "", "🧠 <b>AI</b>", ai,
        f"Запросов: {c.get('ai_calls', 0)}, неудачных: {c.get('ai_failed', 0)}, картинок прочитано: {c.get('ocr_done', 0)}",
        f"Подготовок к интервью: {c.get('preps', 0)}, советов по резюме: {c.get('resume_tips', 0)}",
        "", "⚙️ <b>Работа</b>",
        f"Групп: {len(sources)} (с ошибками: {sum(bool(s.last_error) for s in sources)})",
        f"Читатель: {escape(reader.status)}",
        f"В очереди на отправку: {sender.pending()}",
        f"Копия базы: {fmt_time(backup, tz) if backup else 'ещё не было'}",
        "", "🕒 <b>Последние запуски</b>",
    ]
    for r in await db.uptime_sessions(5):
        lines.append(f"• {fmt_time(r['started_at'], tz)} — {fmt_time(r['last_seen'], tz)}")
    return "\n".join(lines)


@router.message(Command("stats"))
async def cmd_stats(message: Message, db: Database, reader: Reader, sender: Sender, service: VacancyService,
                    settings) -> None:
    await message.answer(await stats_text(db, reader, sender, service, settings))


@router.callback_query(F.data == "adm:stats")
async def cb_stats(call: CallbackQuery, db: Database, reader: Reader, sender: Sender, service: VacancyService,
                   settings) -> None:
    await show(call, await stats_text(db, reader, sender, service, settings),
               kb.markup([[kb.btn("🔄 Обновить", "adm:stats"), HOME]]))


# ---------- 🧭 новые группы: найдены по ссылкам и пересылкам ----------
KINDS_RU = {"channel": "канал", "group": "группа"}
SUGGEST_LIMIT = 6


async def suggest_view(db: Database, reader: Reader) -> tuple[str, object]:
    """Проверяет лучших кандидатов через Telegram (канал/группа/человек) и показывает только группы."""
    checked = 0
    for _ in range(3):                                       # люди и боты отсеиваются — доберём ещё
        fresh = [c for c in await db.list_candidates(SUGGEST_LIMIT * 2) if not c["checked_at"]]
        if not fresh or checked >= SUGGEST_LIMIT * 2:
            break
        for c in fresh[:SUGGEST_LIMIT]:
            info = await reader.describe(c["username"])
            checked += 1
            status = "new" if info["kind"] in ("channel", "group") else "skip"
            await db.update_candidate(c["username"], status=status, kind=info["kind"], title=info["title"][:80],
                                      members=info["members"], checked_at=now())
    rows = [c for c in await db.list_candidates(SUGGEST_LIMIT) if c["kind"] in ("channel", "group")]
    if not rows:
        return ("🧭 <b>Новые группы</b>\n\nПока ничего нового. Я запоминаю, на какие группы ссылаются вакансии "
                "и откуда их пересылают, — загляните через пару дней.", kb.markup([[HOME]]))
    lines = ["🧭 <b>Новые группы с вакансиями</b>", "",
             "Нашёл по ссылкам и пересылкам. ➕ — аккаунт-читатель вступит в группу и бот начнёт её читать, "
             "✖️ — больше не предлагать.", ""]
    buttons = []
    for i, c in enumerate(rows, 1):
        members = f" · {c['members']:,} участн.".replace(",", " ") if c["members"] else ""
        lines.append(f"{i}. <a href=\"https://t.me/{c['username']}\">{escape(c['title'] or c['username'])}</a> — "
                     f"{KINDS_RU.get(c['kind'], c['kind'])}{members}\n"
                     f"      <i>ссылок: {c['mentions']}, пересылок: {c['forwards']}</i>")
        buttons.append([kb.btn(f"➕ {i}. {(c['title'] or c['username'])[:28]}", f"cand:j:{c['username']}"),
                        kb.btn("✖️", f"cand:h:{c['username']}")])
    return "\n".join(lines), kb.markup(buttons + [[HOME]])


@router.message(Command("suggest"))
async def cmd_suggest(message: Message, db: Database, reader: Reader) -> None:
    try:
        text, markup = await suggest_view(db, reader)
    except ReaderError as e:
        await message.answer(f"❌ {escape(str(e))}")
        return
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "adm:suggest")
async def cb_suggest(call: CallbackQuery, db: Database, reader: Reader) -> None:
    try:
        text, markup = await suggest_view(db, reader)
    except ReaderError as e:
        return await call.answer(str(e)[:190], show_alert=True)
    await show(call, text, markup)


@router.callback_query(F.data.startswith("cand:"))
async def cb_candidate(call: CallbackQuery, db: Database, reader: Reader) -> None:
    _, act, username = call.data.split(":", 2)
    if act == "h":
        await db.update_candidate(username, status="hidden")
        toast = "Больше не предложу"
    else:
        try:
            info = await reader.join(username)
        except ReaderError as e:
            return await call.answer(str(e)[:190], show_alert=True)
        await db.update_candidate(username, status="added")
        await add_source(reader, db, info)
        toast = "✅ Вступил, добавил и подтягиваю вакансии"
    try:
        text, markup = await suggest_view(db, reader)
    except ReaderError as e:
        log.info("Список новых групп не обновился: %s", e)
        return await call.answer(toast)
    await show(call, text, markup, toast)


# ---------- 🌐 сайты (RSS) ----------
async def feeds_view(db: Database, tz: int = 5) -> tuple[str, object]:
    feeds = await db.list_feeds()
    lines = ["🌐 <b>Сайты с вакансиями</b>", "",
             "Проверяю раз в полчаса и беру только удалённые вакансии, доступные из Казахстана. "
             "hh.kz подключить нельзя: он закрыл доступ без регистрации.", ""]
    rows = []
    if not feeds:
        lines.append("Пока ни одного сайта.")
    for f in feeds[:30]:
        status = (f"⚠️ {escape(f['last_error'][:80])}" if f["last_error"]
                  else f"проверен {fmt_time(f['last_ok'], tz)}" if f["last_ok"] else "ещё не проверялся")
        lines.append(f"• <b>{escape((f['title'] or f['url'])[:60])}</b> — вакансий: {f['items']}\n      <i>{status}</i>")
        rows.append([kb.btn(f"🗑 {(f['title'] or f['url'])[:35]}", f"fd:ask:{f['id']}")])
    rows.append([kb.btn("⭐️ Рекомендованные", "fd:rec", kb.BLUE), kb.btn("➕ Своя ссылка", "fd:add")])
    return "\n".join(lines), kb.markup(rows + [[HOME]])


@router.message(Command("feeds"))
async def cmd_feeds(message: Message, state: FSMContext, db: Database, service: VacancyService) -> None:
    await state.clear()
    await show(message, *await feeds_view(db, service.tz_offset))


@router.callback_query(F.data == "adm:feeds")
async def cb_feeds(call: CallbackQuery, state: FSMContext, db: Database, service: VacancyService) -> None:
    await state.clear()
    await show(call, *await feeds_view(db, service.tz_offset))


@router.callback_query(F.data.startswith("fd:ask:"))
async def cb_feed_del_ask(call: CallbackQuery, db: Database, service: VacancyService) -> None:
    feed = await db.get_feed(int(call.data.split(":")[2]))
    if feed is None:
        return await show(call, *await feeds_view(db, service.tz_offset))
    await show(call, f"🗑 Убрать сайт <b>{escape(feed['title'] or feed['url'])}</b>?\n\nЕго вакансии пропадут из списка. "
                     "Избранное и отклики останутся.",
               kb.markup([[kb.btn("Да, убрать", f"fd:del:{feed['id']}", kb.RED), kb.btn("Отмена", "adm:feeds")]]))


@router.callback_query(F.data.startswith("fd:del:"))
async def cb_feed_del(call: CallbackQuery, db: Database, service: VacancyService) -> None:
    await db.delete_feed(int(call.data.split(":")[2]))
    text, markup = await feeds_view(db, service.tz_offset)
    await show(call, text, markup, "Убрал")


async def recommended_view(db: Database) -> tuple[str, object]:
    have = {f["url"] for f in await db.list_feeds()}
    rows = [[kb.btn(f"➕ {name}", f"fd:r:{i}")] for i, (name, url) in enumerate(RECOMMENDED) if url not in have]
    text = ("⭐️ <b>Рекомендованные сайты</b>\n\nУдалённая работа в IT, на английском. Нажмите, чтобы подключить."
            if rows else "⭐️ Все рекомендованные сайты уже подключены 👍")
    return text, kb.markup(rows + [[kb.btn("‹ Сайты", "adm:feeds")]])


@router.callback_query(F.data == "fd:rec")
async def cb_feed_rec(call: CallbackQuery, db: Database) -> None:
    await show(call, *await recommended_view(db))


@router.callback_query(F.data.startswith("fd:r:"))
async def cb_feed_add_rec(call: CallbackQuery, db: Database) -> None:
    i = int(call.data.split(":")[2])
    if i >= len(RECOMMENDED):
        return await call.answer("Список обновился, откройте его заново", show_alert=True)
    name, url = RECOMMENDED[i]
    ok = await db.add_feed(url, name)
    text, markup = await recommended_view(db)
    await show(call, text, markup, "✅ Подключил — первые вакансии в течение получаса" if ok else "Уже подключён")


@router.callback_query(F.data == "fd:add")
async def cb_feed_add(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddFeed.waiting)
    await show(call, "➕ <b>Своя ссылка</b>\n\nПришлите ссылку на RSS или Atom-ленту с вакансиями. Обычно она "
                     "заканчивается на <code>.rss</code>, <code>/feed</code> или <code>.xml</code>.",
               kb.markup([[kb.btn("‹ Сайты", "adm:feeds")]]))


@router.message(AddFeed.waiting, TEXT)
async def feed_add_text(message: Message, state: FSMContext, db: Database) -> None:
    url = message.text.strip()
    back = kb.markup([[kb.btn("‹ Сайты", "adm:feeds")]])
    if not url.startswith(("http://", "https://")):
        await message.answer("Нужна ссылка, которая начинается с https://", reply_markup=back)
        return
    await message.answer("Проверяю ленту…")
    try:
        title, n = await check_feed(url)
    except FeedError as e:
        await message.answer(f"❌ Не получилось: {escape(str(e))}. Пришлите другую ссылку.", reply_markup=back)
        return
    await state.clear()
    ok = await db.add_feed(url, title)
    await message.answer(f"✅ Подключил «{escape(title)}», записей сейчас: {n}." if ok
                         else "Эта лента уже подключена.", reply_markup=back)


# ---------- резервная копия ----------
BACKUP_FAILED = "❌ Не удалось сделать копию базы, подробности в логах."


@router.message(Command("backup"))
async def cmd_backup(message: Message, bot: Bot, db: Database, settings) -> None:
    if not await send_backup(bot, settings, db):
        await message.answer(BACKUP_FAILED)


@router.callback_query(F.data == "adm:backup")
async def cb_backup(call: CallbackQuery, bot: Bot, db: Database, settings) -> None:
    await call.answer("Готовлю копию…")
    if not await send_backup(bot, settings, db):
        await call.message.answer(BACKUP_FAILED)


# ---------- кнопки прошлых версий ----------
@router.callback_query(F.data.in_({"adm:sources", "adm:users"}))
async def cb_old(call: CallbackQuery, db: Database, service: VacancyService) -> None:
    await show(call, *(await sources_view(db) if call.data == "adm:sources" else await users_view(db, service)))
