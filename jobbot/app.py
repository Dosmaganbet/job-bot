"""Сборка приложения: бот + читатель + очередь отправки + фоновые задачи."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, LinkPreviewOptions

from .ai import SmartAI, build_llm
from .bot import admin, user
from .bot.common import UserMiddleware
from .bot.keyboards import link_button, main_menu
from .config import Settings
from .db import Database, now
from .feeds import feeds_loop, seed_feeds
from .maintenance import Liveness, backup_loop, healthcheck_loop
from .reader import Reader, UnavailableReader
from .sender import Outgoing, Sender
from .service import VacancyService

log = logging.getLogger(__name__)

HEARTBEAT_EVERY = 60
CLEANUP_EVERY = 6 * 3600


def build_dispatcher(**deps) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage(), **deps)
    dp.message.outer_middleware(UserMiddleware())
    dp.callback_query.outer_middleware(UserMiddleware())
    # Порядок важен: сначала админ, потом вход по коду, потом обычные пользователи
    routers = (admin.router, user.gate, user.router)
    for r in routers:
        r._parent_router = None  # позволяет собрать диспетчер повторно (нужно для автотестов)
    dp.include_routers(*routers)
    return dp


async def heartbeat(db: Database, started_at: int, live: Liveness | None = None) -> None:
    while True:
        try:
            await db.heartbeat(started_at)
            if live:
                live.touch()
        except Exception:
            log.exception("Не удалось записать отметку «онлайн»")
        await asyncio.sleep(HEARTBEAT_EVERY)


async def cleanup(db: Database, days: int) -> None:
    while True:
        try:
            n = await db.cleanup(days)
            if n:
                log.info("Удалено старых сообщений из базы: %s", n)
        except Exception:
            log.exception("Ошибка при очистке базы")
        await asyncio.sleep(CLEANUP_EVERY)


async def morning_tick(db: Database, service: VacancyService, settings: Settings) -> None:
    """Раз в минуту: (1) после тихих часов — отложенные вакансии; (2) в DIGEST_HOUR — топ-5 за сутки;
    (3) днём — «Ответили?» по откликам; (4) в воскресенье вечером — итоги недели."""
    day, hour = service.local_day(), service.local_hour()
    if not service.is_quiet_now() and await db.kv_get("flush_day") != day:
        await db.kv_set("flush_day", day)
        n = await service.flush_pending()
        if n:
            log.info("Утренняя пачка: отправлено %s вакансий", n)
    if hour >= settings.digest_hour and await db.kv_get("digest_day") != day:
        await db.kv_set("digest_day", day)
        for u in (await db.active_users()).values():
            if u.digest and u.profile:
                await service.send_digest(u.id)
    await service.send_followups()
    weekday = time.gmtime(service.clock() + service.tz_offset * 3600).tm_wday
    if weekday == 6 and hour >= settings.weekly_hour and await db.kv_get("weekly_day") != day:
        await db.kv_set("weekly_day", day)
        for u in (await db.active_users()).values():
            if u.weekly:
                with contextlib.suppress(Exception):
                    await service.send_weekly(u.id)


WHATS_NEW_KEY = "whats_new_v3"
WHATS_NEW = ("🆕 <b>Что нового в боте</b>\n\n"
             "<b>Под каждой вакансией:</b>\n"
             "🎤 <b>Интервью</b> — подготовка к собеседованию: 5 вероятных вопросов и ответы на простом английском\n"
             "🇬🇧 <b>English</b> — черновик отклика на английском\n"
             "✅ <b>Откликнулся</b> — через 6 дней спрошу «Ответили?» и посчитаю воронку в «✅ Мои отклики»\n\n"
             "<b>Сам по себе:</b>\n"
             "🖼 читаю вакансии-картинки · 🌐 вакансии с сайтов удалённой работы\n"
             "🌙 ночью не бужу — утром всё пачкой · 🏆 топ-5 за сутки в 09:00\n"
             "📊 итоги недели по воскресеньям: что чаще просят, медиана зарплат\n"
             "🧩 «Чего мне не хватает» — сравню «О себе» с вакансиями (в «🧠 Мой профиль»)\n\n"
             "💰 Фильтр «зарплата не ниже» и всё остальное — в «⚙️ Настройки».")


async def announce_whats_new(db: Database, sender: Sender, settings: Settings) -> None:
    """Один раз после обновления рассказывает всем, что появилось нового."""
    if await db.kv_get(WHATS_NEW_KEY):
        return
    await db.kv_set(WHATS_NEW_KEY, "1")
    for u in (await db.active_users()).values():
        sender.put(Outgoing(u.id, WHATS_NEW, markup=main_menu(False, u.id == settings.admin_id)))


async def morning_loop(db: Database, service: VacancyService, settings: Settings) -> None:
    while True:
        try:
            await morning_tick(db, service, settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка утренней рассылки")
        await asyncio.sleep(60)


async def set_commands(bot: Bot, admin_id: int) -> None:
    base = [BotCommand(command="start", description="Начать / меню"),
            BotCommand(command="profile", description="Мой профиль"),
            BotCommand(command="settings", description="Настройки"),
            BotCommand(command="help", description="Помощь")]
    await bot.set_my_commands(base, scope=BotCommandScopeDefault())
    if admin_id:
        with contextlib.suppress(Exception):  # если админ ещё не писал боту — не страшно
            await bot.set_my_commands(base + [
                BotCommand(command="admin", description="Админка"),
                BotCommand(command="groups", description="Группы-источники"),
                BotCommand(command="mygroups", description="Выбрать из моих групп"),
                BotCommand(command="addgroup", description="Добавить группу по ссылке"),
                BotCommand(command="suggest", description="Новые группы с вакансиями"),
                BotCommand(command="feeds", description="Сайты с вакансиями"),
                BotCommand(command="invite", description="Создать приглашение"),
                BotCommand(command="users", description="Пользователи"),
                BotCommand(command="stats", description="Статистика"),
                BotCommand(command="backup", description="Копия базы"),
            ], scope=BotCommandScopeChat(chat_id=admin_id))


async def run(settings: Settings) -> None:
    db = Database(settings.db_path)
    await db.connect()
    bot = Bot(settings.bot_token, default=DefaultBotProperties(
        parse_mode=ParseMode.HTML, link_preview=LinkPreviewOptions(is_disabled=True)))

    async def send(item: Outgoing) -> None:
        markup = item.markup or (link_button("🔗 Открыть оригинал", item.link) if item.link else None)
        await bot.send_message(item.chat_id, item.text, reply_markup=markup)

    async def on_blocked(uid: int) -> None:
        await db.set_paused(uid, True)

    sender = Sender(send, on_blocked)
    problems: dict[str, float] = {}

    def ai_problem(text: str) -> None:   # не чаще раза в 6 часов на одну проблему
        import time
        if time.monotonic() - problems.get(text, -1e9) > 6 * 3600:
            problems[text] = time.monotonic()
            service.notify_admin(text)

    ai = SmartAI(build_llm(settings, on_problem=ai_problem)) if settings.ai_configured else None
    service = VacancyService(db, sender, settings.admin_id, settings.lookback_days, settings.max_backlog,
                             ai=ai, ai_min_score=settings.ai_min_score, tz_offset=settings.tz_offset,
                             quiet_start=settings.quiet_start, quiet_end=settings.quiet_end)
    service.ocr_daily_limit = settings.ocr_daily_limit
    if ai:
        log.info("AI включён: %s", ", ".join(p.name for p in ai.llm.providers))
    else:
        log.info("AI выключен (нет GROQ_API_KEY / GEMINI_API_KEY) — фильтр только по словам")
    try:
        reader = Reader(settings, db, service)
    except sqlite3.DatabaseError:
        status = "файл сессии повреждён — нужен повторный вход (login.bat)"
        log.error("Файл сессии читателя %s.session повреждён. Войдите заново: login.bat "
                  "(на сервере: sudo docker compose run --rm bot python login.py)", settings.session_path.name)
        reader = UnavailableReader(status)
        service.notify_admin("Файл сессии читателя повреждён, вакансии из групп не читаются. "
                             "Войдите заново: login.bat (на сервере: sudo docker compose run --rm bot python login.py)")
    dp = build_dispatcher(db=db, settings=settings, service=service, reader=reader, sender=sender)

    delay = 5
    while True:
        try:
            me = await bot.get_me()
            break
        except TelegramUnauthorizedError:
            log.error("Неверный BOT_TOKEN в файле .env. Проверьте токен у @BotFather.")
            await bot.session.close()
            await db.close()
            return
        except TelegramNetworkError as e:
            log.warning("Нет связи с Telegram (%s). Повтор через %s с", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)
    log.info("Бот @%s запущен", me.username)
    try:
        await set_commands(bot, settings.admin_id)
    except TelegramNetworkError:
        log.warning("Не удалось обновить список команд бота — не страшно")

    live = Liveness()
    tasks = [
        asyncio.create_task(sender.run(), name="sender"),
        asyncio.create_task(reader.run(), name="reader"),
        asyncio.create_task(heartbeat(db, now(), live), name="heartbeat"),
        asyncio.create_task(cleanup(db, settings.retention_days), name="cleanup"),
        asyncio.create_task(backup_loop(bot, settings, db), name="backup"),
        asyncio.create_task(healthcheck_loop(settings.healthcheck_url, live.alive), name="healthcheck"),
        asyncio.create_task(admin.auto_groups_loop(db, reader), name="auto-groups"),
        asyncio.create_task(morning_loop(db, service, settings), name="morning"),
        asyncio.create_task(feeds_loop(db, service, settings), name="feeds"),
    ]
    with contextlib.suppress(Exception):
        await seed_feeds(db)
    sender.put(Outgoing(settings.admin_id, "✅ Бот запущен"))
    try:
        await announce_whats_new(db, sender, settings)
    except Exception:
        log.exception("Не удалось разослать «Что нового»")
    try:
        while True:
            try:
                await dp.start_polling(bot, handle_signals=False, close_bot_session=False)
                break  # остановлен штатно
            except asyncio.CancelledError:
                raise
            except TelegramUnauthorizedError:
                log.error("Telegram отклонил BOT_TOKEN — бот остановлен.")
                break
            except Exception:
                log.exception("Сбой бота, перезапуск через 10 с")
                await asyncio.sleep(10)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await reader.stop()
        await bot.session.close()
        await db.close()
        log.info("Бот остановлен")
