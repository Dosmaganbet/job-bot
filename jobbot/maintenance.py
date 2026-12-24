"""Надёжность 24/7: «пульс» для внешней проверки и резервная копия базы админу в Telegram."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from aiogram import Bot
from aiogram.types import FSInputFile

from .config import Settings
from .db import Database, now

log = logging.getLogger(__name__)

PING_EVERY = 300          # «пульс» раз в 5 минут
BACKUP_CHECK_EVERY = 3600


def make_backup(db_path: Path, dest: Path) -> Path:
    """Целая копия базы, даже если бот в это время в неё пишет (встроенный механизм SQLite)."""
    src = sqlite3.connect(str(db_path))
    try:
        out = sqlite3.connect(str(dest))
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    return dest


async def send_backup(bot: Bot, settings: Settings, db: Database) -> bool:
    """Отправляет админу копию базы (пользователи, их слова, профили, группы-источники)."""
    if not settings.admin_id:
        return False
    stamp = datetime.now().strftime("%Y-%m-%d")
    src = Path(db.path)
    dest = src.parent / f"backup-{stamp}.db"
    try:
        await asyncio.to_thread(make_backup, src, dest)
        await bot.send_document(
            settings.admin_id, FSInputFile(dest, filename=f"job-bot-backup-{stamp}.db"),
            caption="💾 Резервная копия базы бота: пользователи, слова, профили, группы.\n"
                    "Храните её у себя. Как восстановить — README, раздел «Резервная копия».\n"
                    "Файла входа в Telegram (сессии) здесь нет — он никуда не отправляется.")
        await db.kv_set("last_backup", str(now()))
        log.info("Резервная копия базы отправлена админу")
        return True
    except Exception:
        log.exception("Не удалось сделать или отправить резервную копию базы")
        return False
    finally:
        dest.unlink(missing_ok=True)


async def backup_loop(bot: Bot, settings: Settings, db: Database) -> None:
    if settings.backup_days <= 0:
        return
    await asyncio.sleep(120)   # не мешаем запуску
    while True:
        try:
            last = int(await db.kv_get("last_backup", "0") or 0)
            if now() - last >= settings.backup_days * 86400:
                await send_backup(bot, settings, db)
        except Exception:
            log.exception("Ошибка в задаче резервного копирования")
        await asyncio.sleep(BACKUP_CHECK_EVERY)


async def ping(url: str) -> bool:
    import aiohttp
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.get(url) as r:
                return r.status < 400
    except Exception as e:
        log.debug("Пульс не отправлен: %s", e)
        return False


async def healthcheck_loop(url: str, alive: Callable[[], bool], pinger=ping) -> None:
    """Раз в 5 минут «стучится» на адрес проверки. Если стук прекратится (сервер выключен,
    бот завис), внешний сервис сам напишет вам на почту или в Telegram."""
    if not url:
        return
    fails = 0
    while True:
        if alive():
            ok = await pinger(url)
            fails = 0 if ok else fails + 1
            if fails == 3:
                log.warning("Не получается отправить «пульс» на HEALTHCHECK_URL уже 15 минут")
        await asyncio.sleep(PING_EVERY)


class Liveness:
    """Бот считается живым, если каждая важная часть (база, опрос Telegram) отмечалась за последние 15 минут."""

    def __init__(self, *parts: str):
        self.seen = dict.fromkeys(parts, time.monotonic())

    def touch(self, part: str) -> None:
        self.seen[part] = time.monotonic()

    def alive(self) -> bool:
        return all(time.monotonic() - t < 15 * 60 for t in self.seen.values())
