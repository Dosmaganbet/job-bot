"""Сборка приложения: бот + читатель + очередь отправки + фоновые задачи."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, LinkPreviewOptions

from .bot import admin, user
from .bot.common import UserMiddleware
from .bot.keyboards import link_button
from .config import Settings
from .db import Database, now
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


async def heartbeat(db: Database, started_at: int) -> None:
    while True:
        try:
            await db.heartbeat(started_at)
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


async def set_commands(bot: Bot, admin_id: int) -> None:
    base = [BotCommand(command="start", description="Начать / меню"),
            BotCommand(command="help", description="Помощь")]
    await bot.set_my_commands(base, scope=BotCommandScopeDefault())
    if admin_id:
        with contextlib.suppress(Exception):  # если админ ещё не писал боту — не страшно
            await bot.set_my_commands(base + [
                BotCommand(command="admin", description="Админка"),
                BotCommand(command="groups", description="Группы-источники"),
                BotCommand(command="mygroups", description="Выбрать из моих групп"),
                BotCommand(command="addgroup", description="Добавить группу по ссылке"),
                BotCommand(command="invite", description="Создать приглашение"),
                BotCommand(command="users", description="Пользователи"),
                BotCommand(command="stats", description="Статистика"),
            ], scope=BotCommandScopeChat(chat_id=admin_id))


async def run(settings: Settings) -> None:
    db = Database(settings.db_path)
    await db.connect()
    bot = Bot(settings.bot_token, default=DefaultBotProperties(
        parse_mode=ParseMode.HTML, link_preview=LinkPreviewOptions(is_disabled=True)))

    async def send(item: Outgoing) -> None:
        markup = link_button("🔗 Открыть оригинал", item.link) if item.link else None
        await bot.send_message(item.chat_id, item.text, reply_markup=markup)

    async def on_blocked(uid: int) -> None:
        await db.set_paused(uid, True)

    sender = Sender(send, on_blocked)
    service = VacancyService(db, sender, settings.admin_id, settings.lookback_days, settings.max_backlog)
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

    tasks = [
        asyncio.create_task(sender.run(), name="sender"),
        asyncio.create_task(reader.run(), name="reader"),
        asyncio.create_task(heartbeat(db, now()), name="heartbeat"),
        asyncio.create_task(cleanup(db, settings.retention_days), name="cleanup"),
    ]
    sender.put(Outgoing(settings.admin_id, "✅ Бот запущен"))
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
