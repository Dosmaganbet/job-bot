"""Главная логика: принять сообщение из группы -> найти, кому оно подходит -> поставить в очередь."""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from html import escape

from .db import Database, StoredMessage, now
from .filters import UserFilter, match
from .formatting import render_vacancy
from .sender import Outgoing, Sender
from .textutil import dedup_key, tokenize

log = logging.getLogger(__name__)

BACKLOG_HEADER_MIN = 3   # с какого количества писать «Найдено N вакансий за время простоя»
RECENT_LIMIT = 30        # сколько вакансий максимум показывать по кнопке «Что нашлось»


@dataclass
class Incoming:
    chat_id: int
    message_id: int
    date: int
    text: str


class VacancyService:
    def __init__(self, db: Database, sender: Sender, admin_id: int,
                 lookback_days: int = 3, max_backlog: int = 50):
        self.db = db
        self.sender = sender
        self.admin_id = admin_id
        self.lookback_days = lookback_days
        self.max_backlog = max_backlog

    # ---------- приём сообщений ----------
    async def ingest(self, inc: Incoming) -> StoredMessage | None:
        """Сохраняет сообщение. Возвращает его, если оно новое или текст изменился."""
        text = (inc.text or "").strip()
        if not text or not tokenize(text):
            return None
        m = StoredMessage(inc.chat_id, inc.message_id, inc.date, text, dedup_key(text))
        state = await self.db.save_message(m)
        await self.db.update_source_progress(inc.chat_id, inc.message_id)
        if state == "new":
            await self.db.incr("messages_read")
        return None if state == "same" else m

    # ---------- подбор ----------
    async def find_matches(self, msgs: list[StoredMessage],
                           filters: dict[int, UserFilter] | None = None) -> dict[int, list[StoredMessage]]:
        """Для каждого пользователя — подходящие ему и ещё не отправленные вакансии (без повторов)."""
        if filters is None:
            filters = await self.db.active_filters()
        result: dict[int, list[StoredMessage]] = defaultdict(list)
        tokens_cache = {id(m): tokenize(m.text) for m in msgs}
        for uid, flt in filters.items():
            seen_hashes = set()
            for m in msgs:
                if m.text_hash in seen_hashes:
                    continue
                if not match(m.text, flt, tokens_cache[id(m)]).matched:
                    continue
                if await self.db.was_sent(uid, m):
                    continue
                seen_hashes.add(m.text_hash)
                result[uid].append(m)
        return dict(result)

    # ---------- отправка ----------
    async def _enqueue(self, uid: int, m: StoredMessage, flt: UserFilter) -> bool:
        if not await self.db.reserve_sent(uid, m):
            return False
        source = await self.db.get_source(m.chat_id)
        text, link = render_vacancy(m, source, flt)

        async def on_sent():
            await self.db.incr("vacancies_sent")

        async def on_fail():
            await self.db.unreserve_sent(uid, m.text_hash)

        self.sender.put(Outgoing(uid, text, link, on_fail=on_fail, on_sent=on_sent))
        return True

    async def deliver(self, msgs: list[StoredMessage], backlog: bool = False) -> int:
        """Разослать вакансии всем, кому они подходят. backlog=True — после простоя."""
        if not msgs:
            return 0
        filters = await self.db.active_filters()
        matches = await self.find_matches(msgs, filters)
        total = 0
        for uid, items in matches.items():
            flt = filters[uid]
            if backlog:
                items = items[-self.max_backlog:]   # самые свежие
                if len(items) >= BACKLOG_HEADER_MIN:
                    self.sender.put(Outgoing(uid, f"🗂 Найдено {len(items)} вакансий за время простоя. Присылаю…"))
            for m in items:
                if await self._enqueue(uid, m, flt):
                    total += 1
        return total

    async def recent_for_user(self, uid: int, days: int | None = None) -> int:
        """Кнопка «Что нашлось за последние дни»: присылает ещё не отправленные подходящие вакансии."""
        days = days or self.lookback_days
        msgs = await self.db.recent_messages(now() - days * 86400)
        flt = await self.db.get_filter(uid)
        items = (await self.find_matches(msgs, {uid: flt})).get(uid, [])[-RECENT_LIMIT:]
        for m in items:
            await self._enqueue(uid, m, flt)
        return len(items)

    def notify_admin(self, text: str) -> None:
        if self.admin_id:
            self.sender.put(Outgoing(self.admin_id, f"⚠️ {escape(text)}"))
