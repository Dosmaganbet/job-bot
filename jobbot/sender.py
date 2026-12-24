"""Очередь отправки сообщений с учётом лимитов Bot API.

Telegram разрешает боту примерно 30 сообщений в секунду всего и не больше одного сообщения в секунду
в один чат. У каждого человека своя очередь: если одному нужно отправить 50 вакансий, остальные
получают свои сразу и не ждут. На «слишком часто» (RetryAfter) ждём, сколько сказал Telegram.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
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
MAX_ATTEMPTS = 8         # около трёх минут без связи — потом вакансия вернётся в «не отправлено»


@dataclass
class Outgoing:
    chat_id: int
    text: str
    link: str | None = None
    on_fail: Callable[[], Awaitable[None]] | None = None   # вызвать, если отправить не удалось
    on_sent: Callable[[], Awaitable[None]] | None = None
    markup: Any = None            # кнопки под сообщением (если нет — только «Открыть оригинал»)
    photo: Any = None             # картинка: тогда text — подпись к ней
    effect: str | None = None     # эффект на весь экран (конфетти)
    attempts: int = 0


SendFunc = Callable[[Outgoing], Awaitable[None]]


class Sender:
    def __init__(self, send: SendFunc, on_blocked: Callable[[int], Awaitable[None]] | None = None,
                 global_interval: float = GLOBAL_INTERVAL, per_chat_interval: float = PER_CHAT_INTERVAL):
        self._send = send
        self._on_blocked = on_blocked
        self._queues: dict[int, deque[Outgoing]] = {}
        self._ready_at: dict[int, float] = {}      # когда этому человеку снова можно писать
        self._last_global = 0.0
        self._busy = False
        self._wake = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self.global_interval = global_interval
        self.per_chat_interval = per_chat_interval

    def put(self, item: Outgoing) -> None:
        self._queues.setdefault(item.chat_id, deque()).append(item)
        self._idle.clear()
        self._wake.set()

    def pending(self) -> int:
        return sum(len(q) for q in self._queues.values())

    async def join(self) -> None:
        await self._idle.wait()

    # ---------- кому отправлять следующим ----------
    def _next_chat(self) -> tuple[int | None, float]:
        """(чат, сколько секунд подождать). Первым — тот, кому можно писать раньше всех."""
        if not self._queues:
            return None, 0.0
        chat = min(self._queues, key=lambda c: self._ready_at.get(c, 0.0))
        t = time.monotonic()
        return chat, max(self._ready_at.get(chat, 0.0), self._last_global + self.global_interval) - t

    async def _take(self) -> Outgoing:
        while True:
            chat, wait = self._next_chat()
            if chat is not None and wait <= 0:
                q = self._queues[chat]
                item = q.popleft()
                if not q:
                    del self._queues[chat]
                return item
            self._wake.clear()                      # пока ждём, может прийти сообщение другому человеку
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), wait if chat is not None else None)

    def _retry(self, item: Outgoing, delay: float) -> None:
        """Вернуть сообщение в начало очереди этого человека и попробовать позже."""
        self._queues.setdefault(item.chat_id, deque()).appendleft(item)
        self._ready_at[item.chat_id] = time.monotonic() + delay

    async def _deliver(self, item: Outgoing) -> bool | None:
        """True — отправлено, False — не удалось совсем, None — попробуем ещё раз позже."""
        item.attempts += 1
        self._last_global = time.monotonic()
        self._ready_at[item.chat_id] = self._last_global + self.per_chat_interval
        if len(self._ready_at) > 10_000:
            self._ready_at = {c: t for c, t in self._ready_at.items() if t > self._last_global}
        try:
            await self._send(item)
            return True
        except TelegramRetryAfter as e:
            log.warning("Telegram просит подождать %s с перед следующей отправкой", e.retry_after)
            self._retry(item, e.retry_after + (1 if e.retry_after else 0))
            return None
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
            log.warning("Ошибка сети при отправке (попытка %s): %s", item.attempts, e)
            if item.attempts >= MAX_ATTEMPTS:
                return False
            self._retry(item, min(60, 5 * item.attempts))
            return None

    @staticmethod
    async def _finish(item: Outgoing, ok: bool) -> None:
        cb = item.on_sent if ok else item.on_fail
        if cb:
            await cb()

    async def run(self) -> None:
        """Бесконечный цикл отправки. Запускается как фоновая задача."""
        while True:
            item = await self._take()
            ok: bool | None = False
            try:
                try:
                    ok = await self._deliver(item)
                except Exception:                   # такой ошибки не ждали: считаем, что не дошло
                    log.exception("Непредвиденная ошибка при отправке")
                if ok is not None:
                    await self._finish(item, ok)
            except asyncio.CancelledError:
                if ok is False:                     # отправка прервана на середине: пусть придёт в другой раз
                    self._queues.setdefault(item.chat_id, deque()).appendleft(item)
                raise
            except Exception:
                log.exception("Не удалось записать итог отправки")
            if not self._queues:
                self._idle.set()

    async def give_back(self) -> int:
        """При остановке бота: неотправленное помечается как «не отправлено», чтобы не потеряться."""
        n = 0
        for q in self._queues.values():
            for item in q:
                if item.on_fail:
                    with contextlib.suppress(Exception):
                        await item.on_fail()
                        n += 1
        self._queues.clear()
        self._idle.set()
        return n
