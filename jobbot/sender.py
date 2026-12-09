"""Очередь отправки сообщений с учётом лимитов Bot API.

Telegram разрешает боту примерно 30 сообщений в секунду всего и не больше
одного сообщения в секунду в один чат. Очередь держит запас по обоим лимитам,
а при ошибке «слишком часто» (RetryAfter) ждёт, сколько сказал Telegram.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)

log = logging.getLogger(__name__)

GLOBAL_INTERVAL = 0.05   # не чаще 20 сообщений в секунду суммарно
PER_CHAT_INTERVAL = 1.1  # не чаще 1 сообщения в секунду одному человеку
MAX_ATTEMPTS = 5


@dataclass
class Outgoing:
    chat_id: int
    text: str
    link: str | None = None
    on_fail: Callable[[], Awaitable[None]] | None = None   # вызвать, если отправить не удалось
    on_sent: Callable[[], Awaitable[None]] | None = None
    markup: Any = None            # кнопки под сообщением (если нет — только «Открыть оригинал»)


SendFunc = Callable[[Outgoing], Awaitable[None]]


class Sender:
    def __init__(self, send: SendFunc, on_blocked: Callable[[int], Awaitable[None]] | None = None,
                 global_interval: float = GLOBAL_INTERVAL, per_chat_interval: float = PER_CHAT_INTERVAL):
        self._send = send
        self._on_blocked = on_blocked
        self._queue: asyncio.Queue[Outgoing] = asyncio.Queue()
        self._last_global = 0.0
        self._last_chat: dict[int, float] = {}
        self.global_interval = global_interval
        self.per_chat_interval = per_chat_interval

    def put(self, item: Outgoing) -> None:
        self._queue.put_nowait(item)

    def pending(self) -> int:
        return self._queue.qsize()

    async def join(self) -> None:
        await self._queue.join()

    async def _wait_turn(self, chat_id: int) -> None:
        t = time.monotonic()
        wait = max(self._last_global + self.global_interval - t,
                   self._last_chat.get(chat_id, 0) + self.per_chat_interval - t)
        if wait > 0:
            await asyncio.sleep(wait)
        t = time.monotonic()
        self._last_global = t
        self._last_chat[chat_id] = t
        if len(self._last_chat) > 10_000:
            self._last_chat.clear()

    async def _deliver(self, item: Outgoing) -> bool:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            await self._wait_turn(item.chat_id)
            try:
                await self._send(item)
                return True
            except TelegramRetryAfter as e:
                log.warning("Telegram просит подождать %s с перед следующей отправкой", e.retry_after)
                await asyncio.sleep(e.retry_after + 1)
            except TelegramForbiddenError:
                log.info("Пользователь %s заблокировал бота — ставлю на паузу", item.chat_id)
                if self._on_blocked:
                    await self._on_blocked(item.chat_id)
                return False
            except TelegramBadRequest as e:
                if "chat not found" in str(e).lower():
                    log.error("Не могу написать пользователю %s: он ещё ни разу не нажал Start в боте "
                              "(или ADMIN_ID в .env указан неверно)", item.chat_id)
                else:
                    log.error("Telegram отклонил сообщение для %s: %s", item.chat_id, e)
                return False
            except (TelegramNetworkError, TelegramServerError, OSError) as e:
                log.warning("Ошибка сети при отправке (попытка %s): %s", attempt, e)
                await asyncio.sleep(min(60, 3 * attempt))
        return False

    async def run(self) -> None:
        """Бесконечный цикл отправки. Запускается как фоновая задача."""
        while True:
            item = await self._queue.get()
            try:
                ok = await self._deliver(item)
                cb = item.on_sent if ok else item.on_fail
                if cb:
                    await cb()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Непредвиденная ошибка при отправке")
            finally:
                self._queue.task_done()
