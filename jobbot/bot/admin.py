"""Команды администратора (только для ADMIN_ID)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime
from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..db import Database, now
from ..feeds import RECOMMENDED, FeedError, check_feed
from ..maintenance import send_backup
from ..reader import ChatInfo, Reader, ReaderError
from ..sender import Sender
from ..service import VacancyService
from . import keyboards as kb
from .common import IsAdmin

log = logging.getLogger(__name__)

router = Router(name="admin")
router.message.filter(IsAdmin())
router.callback_query.filter(IsAdmin())

PAGE = 10
_groups_cache: list[ChatInfo] = []   # список «моих групп» для листания страниц
_tasks: set[asyncio.Task] = set()


class AddSource(StatesGroup):
    waiting = State()


class AddFeed(StatesGroup):
    waiting = State()


def fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")


# ---------- меню ----------
@router.message(Command("admin"))
@router.message(F.text.in_({kb.BTN_ADMIN, kb.OLD_ADMIN}))
async def admin_menu(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "<b>Админка</b>\nКоманды: /groups, /mygroups, /addgroup &lt;ссылка&gt;, /delgroup &lt;ID&gt;, "
        "/suggest (новые группы), /feeds (сайты), /invite, /users, /deluser &lt;ID&gt;, /stats, /backup",
        reply_markup=kb.admin_menu())


# ---------- группы-источники ----------
async def _sync_now(reader: Reader) -> None:
    try:
        await reader.sync_all(backlog=True)
    except Exception:
        log.exception("Не удалось подтянуть вакансии после добавления группы")
        reader.alert("sync-after-add", "Не удалось сразу подтянуть вакансии новой группы — "
                                       "попробую ещё раз при плановой проверке (раз в 5 минут).")


async def add_source(reader: Reader, db: Database, info: ChatInfo) -> str:
    created = await db.add_source(info.chat_id, info.title, info.username)
    await reader.reload_sources()
    # сразу подтянуть вакансии новой группы за последние дни
    task = asyncio.create_task(_sync_now(reader))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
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
        task = asyncio.create_task(_sync_now(reader))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    return len(new)


async def auto_groups_loop(db: Database, reader: Reader) -> None:
    """Если включено «Авто», раз в 30 минут добавляет в источники новые группы аккаунта-читателя."""
    await asyncio.sleep(90)
    while True:
        try:
            if await db.kv_get(AUTO_KEY) == "1" and reader.available:
                n = await add_many(reader, db, await reader.my_groups())
                if n:
                    log.info("Авто: добавлено новых групп-источников: %s", n)
        except Exception:
            log.exception("Авто-добавление групп не удалось, попробую позже")
        await asyncio.sleep(AUTO_EVERY)


async def sources_text(db: Database) -> tuple[str, object]:
    sources = await db.list_sources()
    if not sources:
        return "Групп-источников пока нет. Добавьте: «➕ Добавить группу» или /mygroups", None
    lines = ["<b>Группы-источники</b> (нажмите ❌, чтобы удалить):"]
    for s in sources:
        name = f"@{s.username}" if s.username else f"ID {s.chat_id}"
        warn = f"\n   ⚠️ {escape(s.last_error)}" if s.last_error else ""
        lines.append(f"• {escape(s.title)} ({name}){warn}")
    buttons = [[(f"❌ {s.title}"[:60], f"srcdel:{s.chat_id}")] for s in sources[:90]]
    return "\n".join(lines), kb.inline(buttons)


@router.message(Command("groups"))
async def cmd_groups(message: Message, db: Database) -> None:
    text, markup = await sources_text(db)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "adm:sources")
async def cb_sources(call: CallbackQuery, db: Database) -> None:
    await call.answer()
    text, markup = await sources_text(db)
    await call.message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("srcdel:"))
async def cb_del_source(call: CallbackQuery, db: Database, reader: Reader) -> None:
    await db.delete_source(int(call.data.split(":", 1)[1]))
    await reader.reload_sources()
    await call.answer("Группа удалена")
    text, markup = await sources_text(db)
    await call.message.edit_text(text, reply_markup=markup)


@router.message(Command("delgroup"))
async def cmd_delgroup(message: Message, command: CommandObject, db: Database, reader: Reader) -> None:
    try:
        chat_id = int((command.args or "").strip())
    except ValueError:
        return await message.answer("Пример: /delgroup -1001234567890 (ID видно в /groups)")
    ok = await db.delete_source(chat_id)
    await reader.reload_sources()
    await message.answer("Группа удалена" if ok else "Такой группы нет в списке")


async def do_add_link(message: Message, link: str, db: Database, reader: Reader) -> None:
    try:
        info = await reader.resolve(link)
    except ReaderError as e:
        return await message.answer(f"❌ {escape(str(e))}")
    await message.answer(await add_source(reader, db, info))


@router.message(Command("addgroup"))
async def cmd_addgroup(message: Message, command: CommandObject, state: FSMContext,
                       db: Database, reader: Reader) -> None:
    if command.args:
        return await do_add_link(message, command.args, db, reader)
    await state.set_state(AddSource.waiting)
    await message.answer("Пришлите ссылку на группу или @username.\n"
                         "Примеры: <code>@jobs_kz</code>, <code>https://t.me/jobs_kz</code>, "
                         "<code>https://t.me/+AbCdEf123</code>\n"
                         "Ваш аккаунт должен уже состоять в этой группе — сам бот никуда не вступает.")


@router.callback_query(F.data == "adm:addsrc")
async def cb_addsrc(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(AddSource.waiting)
    await call.message.answer("Пришлите ссылку на группу или @username "
                              "(ваш аккаунт должен уже состоять в группе).")


@router.message(AddSource.waiting, F.text & ~F.text.in_(kb.MENU_TEXTS))
async def addsrc_text(message: Message, state: FSMContext, db: Database, reader: Reader) -> None:
    await state.clear()
    await do_add_link(message, message.text, db, reader)


async def mygroups_page(page: int, db: Database) -> tuple[str, object]:
    added = {s.chat_id for s in await db.list_sources()}
    total = len(_groups_cache)
    pages = max(1, (total + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    chunk = _groups_cache[page * PAGE:(page + 1) * PAGE]
    rows = [[((("✅ " if g.chat_id in added else "➕ ") + g.title)[:60], f"mg:t:{g.chat_id}:{page}")]
            for g in chunk]
    nav = []
    if page > 0:
        nav.append(("⬅️", f"mgp:{page - 1}"))
    if page < pages - 1:
        nav.append(("➡️", f"mgp:{page + 1}"))
    if nav:
        rows.append(nav)
    auto = await db.kv_get(AUTO_KEY) == "1"
    rows.append([("✅ Добавить все", f"mg:all:{page}"),
                 (("🔄 Авто: ВКЛ" if auto else "🔄 Авто: выкл"), f"mg:auto:{page}")])
    text = (f"<b>Ваши группы и каналы</b> (стр. {page + 1}/{pages}, всего {total}).\n"
            "➕ — добавить в источники, ✅ — уже добавлена (нажмите, чтобы убрать).\n"
            "«Добавить все» — читать все группы сразу. «Авто» — ещё и сам добавлять группы, "
            "в которые аккаунт вступит потом (проверка раз в 30 минут).")
    return text, kb.inline(rows)


@router.callback_query(F.data.startswith("mg:all:"))
async def cb_add_all(call: CallbackQuery, db: Database, reader: Reader) -> None:
    page = int(call.data.split(":")[2])
    if not _groups_cache:
        return await call.answer("Список устарел, откройте его заново", show_alert=True)
    n = await add_many(reader, db, _groups_cache)
    await call.answer(f"Добавлено групп: {n}. Подтягиваю вакансии…" if n else "Все группы уже добавлены")
    text, markup = await mygroups_page(page, db)
    await call.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data.startswith("mg:auto:"))
async def cb_auto(call: CallbackQuery, db: Database, reader: Reader) -> None:
    page = int(call.data.split(":")[2])
    on = await db.kv_get(AUTO_KEY) != "1"
    await db.kv_set(AUTO_KEY, "1" if on else "0")
    n = await add_many(reader, db, _groups_cache) if on and _groups_cache else 0
    await call.answer(("Авто включено: читаю все группы аккаунта и новые тоже"
                       + (f", добавлено сейчас: {n}" if n else "")) if on else "Авто выключено")
    text, markup = await mygroups_page(page, db)
    await call.message.edit_text(text, reply_markup=markup)


@router.message(Command("mygroups"))
async def cmd_mygroups(message: Message, db: Database, reader: Reader) -> None:
    try:
        _groups_cache[:] = await reader.my_groups()
    except ReaderError as e:
        return await message.answer(f"❌ {escape(str(e))}")
    if not _groups_cache:
        return await message.answer("Ваш аккаунт не состоит ни в одной группе.")
    text, markup = await mygroups_page(0, db)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "adm:mygroups:0")
async def cb_mygroups(call: CallbackQuery, db: Database, reader: Reader) -> None:
    try:
        _groups_cache[:] = await reader.my_groups()
    except ReaderError as e:
        return await call.answer(str(e), show_alert=True)
    await call.answer()
    if not _groups_cache:
        return await call.message.answer("Ваш аккаунт не состоит ни в одной группе.")
    text, markup = await mygroups_page(0, db)
    await call.message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("mgp:"))
async def cb_mygroups_page(call: CallbackQuery, db: Database) -> None:
    await call.answer()
    text, markup = await mygroups_page(int(call.data.split(":")[1]), db)
    await call.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data.startswith("mg:t:"))
async def cb_toggle_group(call: CallbackQuery, db: Database, reader: Reader) -> None:
    _, _, chat_id, page = call.data.split(":")
    chat_id = int(chat_id)
    if await db.get_source(chat_id):
        await db.delete_source(chat_id)
        await reader.reload_sources()
        await call.answer("Убрана из источников")
    else:
        info = next((g for g in _groups_cache if g.chat_id == chat_id), None)
        if not info:
            return await call.answer("Список устарел, откройте его заново", show_alert=True)
        await add_source(reader, db, info)
        await call.answer("Добавлена! Подтягиваю вакансии…")
    text, markup = await mygroups_page(int(page), db)
    await call.message.edit_text(text, reply_markup=markup)


# ---------- приглашения и пользователи ----------
async def invite_text(db: Database, bot: Bot) -> str:
    code = await db.create_invite()
    me = await bot.me()
    return (f"🎟 Код приглашения: <code>{code}</code>\n"
            f"Или ссылка для друга: https://t.me/{me.username}?start={code}\n"
            "Код одноразовый.")


@router.message(Command("invite"))
async def cmd_invite(message: Message, db: Database, bot: Bot) -> None:
    await message.answer(await invite_text(db, bot))


@router.callback_query(F.data == "adm:invite")
async def cb_invite(call: CallbackQuery, db: Database, bot: Bot) -> None:
    await call.answer()
    await call.message.answer(await invite_text(db, bot))


async def users_text(db: Database, admin_id: int) -> tuple[str, object]:
    users = await db.list_users()
    lines = [f"<b>Пользователи</b> ({len(users)}):"]
    buttons = []
    for u in users:
        mark = " ⏸" if u.paused else ""
        lines.append(f"• {escape(u.name)} — <code>{u.id}</code>, с {fmt_time(u.joined_at)}{mark}")
        if u.id != admin_id:
            buttons.append([(f"🗑 {u.name}"[:60], f"udel:{u.id}")])
    return "\n".join(lines), kb.inline(buttons[:90]) if buttons else None


@router.message(Command("users"))
async def cmd_users(message: Message, db: Database, settings) -> None:
    text, markup = await users_text(db, settings.admin_id)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "adm:users")
async def cb_users(call: CallbackQuery, db: Database, settings) -> None:
    await call.answer()
    text, markup = await users_text(db, settings.admin_id)
    await call.message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("udel:"))
async def cb_user_del(call: CallbackQuery) -> None:
    uid = call.data.split(":")[1]
    await call.answer()
    await call.message.answer(f"Удалить пользователя <code>{uid}</code>? Он потеряет доступ и все фильтры.",
                              reply_markup=kb.inline([[("Да, удалить", f"udelok:{uid}"), ("Отмена", "noop")]]))


@router.callback_query(F.data.startswith("udelok:"))
async def cb_user_del_ok(call: CallbackQuery, db: Database, settings) -> None:
    uid = int(call.data.split(":")[1])
    if uid == settings.admin_id:
        return await call.answer("Себя удалить нельзя", show_alert=True)
    ok = await db.delete_user(uid)
    await call.answer("Удалён" if ok else "Уже удалён")
    await call.message.edit_text(f"Пользователь <code>{uid}</code> удалён." if ok else "Пользователя уже нет.")


@router.callback_query(F.data == "noop")
async def cb_noop(call: CallbackQuery) -> None:
    await call.answer("Отменено")
    await call.message.delete()


@router.message(Command("deluser"))
async def cmd_deluser(message: Message, command: CommandObject, db: Database, settings) -> None:
    try:
        uid = int((command.args or "").strip())
    except ValueError:
        return await message.answer("Пример: /deluser 123456789 (ID видно в /users)")
    if uid == settings.admin_id:
        return await message.answer("Себя удалить нельзя")
    await message.answer("Удалён" if await db.delete_user(uid) else "Такого пользователя нет")


# ---------- статистика ----------
async def stats_text(db: Database, reader: Reader, sender: Sender, service: VacancyService,
                     settings) -> str:
    c = await db.counters()
    users = await db.list_users()
    sources = await db.list_sources()
    ai = escape(service.ai.status()) if service.ai_on else "выключен (нет ключей GROQ_API_KEY / GEMINI_API_KEY)"
    last_backup = int(await db.kv_get("last_backup", "0") or 0)
    lines = [
        "<b>Статистика</b>",
        f"Прочитано сообщений из групп: {c.get('messages_read', 0)}",
        f"Отправлено вакансий: {c.get('vacancies_sent', 0)}",
        f"Почти одинаковых вакансий склеено: {c.get('dup_fuzzy', 0)}",
        f"Пользователей: {len(users)} (на паузе: {sum(u.paused for u in users)}, "
        f"с AI-профилем: {sum(bool(u.profile) for u in users)})",
        f"Доступ: {'открытый, лимит ' + str(settings.max_users) if settings.access_mode == 'open' else 'по приглашениям'}",
        f"Групп-источников: {len(sources)} (с ошибками: {sum(bool(s.last_error) for s in sources)})",
        f"Читатель: {escape(reader.status)}",
        f"В очереди на отправку: {sender.pending()}",
        "",
        f"<b>AI:</b> {ai}",
        f"Запросов к AI: {c.get('ai_calls', 0)}, неудачных: {c.get('ai_failed', 0)}, "
        f"отсеяно неподходящих: {c.get('ai_filtered', 0)}, помечено «мошенничество»: {c.get('scam_flagged', 0)}, "
        f"нажатий «Не то»: {c.get('dislikes', 0)}, распознано картинок: {c.get('ocr_done', 0)}, "
        f"отложено на утро (тихие часы): {c.get('quiet_held', 0)}, отсеяно по зарплате: {c.get('salary_filtered', 0)}",
        f"Подготовок к собеседованию: {c.get('preps', 0)}, советов по резюме: {c.get('resume_tips', 0)}, "
        f"вопросов «Ответили?»: {c.get('followups_sent', 0)}",
        f"Вакансий с сайтов: {c.get('feed_items', 0)} (пропущено «только США/Европа»: "
        f"{c.get('feed_region_skipped', 0)})",
        f"Последняя копия базы: {fmt_time(last_backup) if last_backup else 'ещё не было'}",
        "",
        "<b>Когда бот был онлайн</b> (последние запуски):",
    ]
    for r in await db.uptime_sessions():
        lines.append(f"• {fmt_time(r['started_at'])} — {fmt_time(r['last_seen'])}")
    return "\n".join(lines)


@router.message(Command("stats"))
async def cmd_stats(message: Message, db: Database, reader: Reader, sender: Sender,
                    service: VacancyService, settings) -> None:
    await message.answer(await stats_text(db, reader, sender, service, settings))


@router.callback_query(F.data == "adm:stats")
async def cb_stats(call: CallbackQuery, db: Database, reader: Reader, sender: Sender,
                   service: VacancyService, settings) -> None:
    await call.answer()
    await call.message.answer(await stats_text(db, reader, sender, service, settings))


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
                "и откуда их пересылают, — загляните через пару дней.", None)
    lines = ["🧭 <b>Новые группы с вакансиями</b>",
             "Нашёл по ссылкам и пересылкам в ваших группах. «➕» — аккаунт-читатель вступит в группу "
             "и бот начнёт её читать; «✖️» — больше не предлагать.", ""]
    buttons = []
    for i, c in enumerate(rows, 1):
        members = f" · {c['members']:,} участн.".replace(",", " ") if c["members"] else ""
        lines.append(f"{i}. <a href=\"https://t.me/{c['username']}\">{escape(c['title'] or c['username'])}</a> — "
                     f"{KINDS_RU.get(c['kind'], c['kind'])}{members}\n"
                     f"    ссылок: {c['mentions']}, пересылок: {c['forwards']}")
        buttons.append([(f"➕ {i}. {(c['title'] or c['username'])[:28]}", f"cand:j:{c['username']}"),
                        ("✖️", f"cand:h:{c['username']}")])
    return "\n".join(lines), kb.inline(buttons)


@router.message(Command("suggest"))
async def cmd_suggest(message: Message, db: Database, reader: Reader) -> None:
    try:
        text, markup = await suggest_view(db, reader)
    except ReaderError as e:
        return await message.answer(f"❌ {escape(str(e))}")
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data == "adm:suggest")
async def cb_suggest(call: CallbackQuery, db: Database, reader: Reader) -> None:
    await call.answer("Проверяю группы…")
    try:
        text, markup = await suggest_view(db, reader)
    except ReaderError as e:
        return await call.message.answer(f"❌ {escape(str(e))}")
    await call.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("cand:"))
async def cb_candidate(call: CallbackQuery, db: Database, reader: Reader) -> None:
    _, act, username = call.data.split(":", 2)
    if act == "h":
        await db.update_candidate(username, status="hidden")
        await call.answer("Больше не предложу")
    else:
        try:
            info = await reader.join(username)
        except ReaderError as e:
            return await call.answer(str(e)[:190], show_alert=True)
        await db.update_candidate(username, status="added")
        await call.answer("✅ Вступил и добавил")
        await call.message.answer(await add_source(reader, db, info))
    try:
        text, markup = await suggest_view(db, reader)
        await call.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception:
        pass


# ---------- 🌐 сайты (RSS) ----------
async def feeds_view(db: Database) -> tuple[str, object]:
    feeds = await db.list_feeds()
    lines = ["🌐 <b>Сайты с вакансиями</b> (RSS-ленты)",
             "Бот читает их раз в полчаса. Подходят только удалённые вакансии, доступные из Казахстана "
             "(«только США» и т.п. пропускаются). hh.kz подключить нельзя: он закрыл доступ без регистрации.", ""]
    buttons = []
    if not feeds:
        lines.append("Пока ни одного сайта.")
    for f in feeds:
        status = (f"⚠️ {escape(f['last_error'])}" if f["last_error"]
                  else f"✅ проверено {fmt_time(f['last_ok'])}" if f["last_ok"] else "⏳ ещё не проверялся")
        lines.append(f"• <b>{escape(f['title'] or f['url'])}</b> — новых вакансий: {f['items']}\n   {status}")
        buttons.append([(f"🗑 {(f['title'] or f['url'])[:35]}", f"fd:del:{f['id']}")])
    buttons.append([("⭐ Рекомендованные", "fd:rec"), ("➕ Своя RSS-ссылка", "fd:add")])
    return "\n".join(lines), kb.inline(buttons)


@router.message(Command("feeds"))
async def cmd_feeds(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    text, markup = await feeds_view(db)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data == "adm:feeds")
async def cb_feeds(call: CallbackQuery, db: Database) -> None:
    await call.answer()
    text, markup = await feeds_view(db)
    await call.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("fd:del:"))
async def cb_feed_del(call: CallbackQuery, db: Database) -> None:
    await db.delete_feed(int(call.data.split(":")[2]))
    await call.answer("Сайт убран")
    text, markup = await feeds_view(db)
    with contextlib.suppress(Exception):
        await call.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data == "fd:rec")
async def cb_feed_rec(call: CallbackQuery, db: Database) -> None:
    have = {f["url"] for f in await db.list_feeds()}
    rows = [[(f"➕ {name}", f"fd:r:{i}")] for i, (name, url) in enumerate(RECOMMENDED) if url not in have]
    await call.answer()
    if not rows:
        return await call.message.answer("Все рекомендованные сайты уже подключены 👍")
    await call.message.answer("⭐ <b>Рекомендованные ленты</b> (удалённая работа в IT, на английском):",
                              reply_markup=kb.inline(rows))


@router.callback_query(F.data.startswith("fd:r:"))
async def cb_feed_add_rec(call: CallbackQuery, db: Database) -> None:
    name, url = RECOMMENDED[int(call.data.split(":")[2])]
    ok = await db.add_feed(url, name)
    await call.answer("✅ Подключено — первые вакансии в течение получаса" if ok else "Уже подключено")
    with contextlib.suppress(Exception):
        await call.message.delete()


@router.callback_query(F.data == "fd:add")
async def cb_feed_add(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(AddFeed.waiting)
    await call.message.answer("Пришлите ссылку на RSS или Atom-ленту с вакансиями (обычно заканчивается на "
                              "<code>.rss</code>, <code>/feed</code> или <code>.xml</code>).")


@router.message(AddFeed.waiting, F.text & ~F.text.in_(kb.MENU_TEXTS))
async def feed_add_text(message: Message, state: FSMContext, db: Database) -> None:
    url = message.text.strip()
    if not url.startswith(("http://", "https://")):
        return await message.answer("Нужна ссылка, которая начинается с https://")
    await message.answer("Проверяю ленту…")
    try:
        title, n = await check_feed(url)
    except FeedError as e:
        return await message.answer(f"❌ Не получилось: {escape(str(e))}. Пришлите другую ссылку или /admin.")
    await state.clear()
    ok = await db.add_feed(url, title)
    await message.answer(f"✅ Подключил «{escape(title)}» (в ленте сейчас {n} записей)." if ok
                         else "Эта лента уже подключена.")


# ---------- резервная копия ----------
@router.message(Command("backup"))
async def cmd_backup(message: Message, bot: Bot, db: Database, settings) -> None:
    if not await send_backup(bot, settings, db):
        await message.answer("❌ Не удалось сделать копию базы, подробности в логах.")


@router.callback_query(F.data == "adm:backup")
async def cb_backup(call: CallbackQuery, bot: Bot, db: Database, settings) -> None:
    await call.answer("Готовлю копию…")
    if not await send_backup(bot, settings, db):
        await call.message.answer("❌ Не удалось сделать копию базы, подробности в логах.")
