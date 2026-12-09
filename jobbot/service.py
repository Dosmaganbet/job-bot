"""Главная логика: принять сообщение из группы -> найти, кому оно подходит -> (AI) -> поставить в очередь.

Как выбирается, кому отправить вакансию:
1. Слова пользователя («Искать / Исключить / Обязательно») — быстрый бесплатный фильтр.
2. Если у человека есть профиль («кого ищу» обычными словами) и AI доступен, AI ставит оценку 0–10
   и отсеивает то, что не подходит, а также сообщения, которые не являются вакансиями.
3. Если AI недоступен (нет ключей, лимит, сбой) — вакансия всё равно приходит по словам.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from html import escape

from .ai import AIUnavailable, Analysis, ProfileCtx, SmartAI
from .bot.keyboards import vacancy_kb
from .db import Database, StoredMessage, User, now
from .filters import UserFilter, match
from .formatting import render_vacancy
from .sender import Outgoing, Sender
from .textutil import Fingerprint, dedup_key, fingerprint, near_duplicate, tokenize

log = logging.getLogger(__name__)

BACKLOG_HEADER_MIN = 3   # с какого количества писать «Найдено N вакансий за время простоя»
RECENT_LIMIT = 30        # сколько вакансий максимум показывать по кнопке «Что нашлось»
BACKLOG_AI_BUDGET = 80   # сколько AI-запросов можно потратить на подтягивание пропущенного за раз
RECENT_AI_BUDGET = 10    # ... и на разбор новых вакансий по кнопке «Что нашлось»
BATCH_SIZE = 10          # сколько вакансий оценивать одним запросом для одного человека
BATCH_CALLS = 6          # ... и сколько таких запросов максимум за раз
PROFILES_PER_CALL = 12   # сколько профилей проверять одним запросом к AI
DUP_WINDOW = 7 * 86400   # почти одинаковые вакансии ищем среди сообщений за 7 дней


@dataclass
class Incoming:
    chat_id: int
    message_id: int
    date: int
    text: str


class DupIndex:
    """Помнит отпечатки недавних вакансий, чтобы не присылать одну и ту же вакансию,
    переписанную чуть-чуть (другой контакт, эмодзи, лишняя строка)."""

    def __init__(self):
        self.items: dict[tuple[int, int], tuple[str, Fingerprint, int]] = {}
        self.loaded = False
        self._adds = 0

    def find(self, fp: Fingerprint, key: str, chat_id: int, message_id: int) -> str:
        if not fp:
            return key
        for ref, (h, other, _) in self.items.items():
            if ref == (chat_id, message_id):
                continue
            if h == key:
                return key
            if near_duplicate(fp, other):
                return h
        return key

    def add(self, chat_id: int, message_id: int, h: str, fp: Fingerprint, date: int) -> None:
        if not fp:
            self.items.pop((chat_id, message_id), None)
            return
        self.items[(chat_id, message_id)] = (h, fp, date)
        self._adds += 1
        if self._adds % 500 == 0:
            cutoff = now() - DUP_WINDOW
            for ref in [r for r, (_, _, d) in self.items.items() if d < cutoff]:
                del self.items[ref]


class VacancyService:
    def __init__(self, db: Database, sender: Sender, admin_id: int,
                 lookback_days: int = 3, max_backlog: int = 50,
                 ai: SmartAI | None = None, ai_min_score: int = 5):
        self.db = db
        self.sender = sender
        self.admin_id = admin_id
        self.lookback_days = lookback_days
        self.max_backlog = max_backlog
        self.ai = ai
        self.ai_min_score = ai_min_score
        self.dups = DupIndex()
        self._index_lock = asyncio.Lock()

    @property
    def ai_on(self) -> bool:
        return bool(self.ai and self.ai.configured)

    # ---------- приём сообщений ----------
    async def _ensure_index(self) -> None:
        if self.dups.loaded:
            return
        async with self._index_lock:
            if self.dups.loaded:
                return
            for m in await self.db.recent_messages(now() - DUP_WINDOW):
                self.dups.add(m.chat_id, m.message_id, m.text_hash, fingerprint(m.text), m.date)
            self.dups.loaded = True

    async def ingest(self, inc: Incoming) -> StoredMessage | None:
        """Сохраняет сообщение. Возвращает его, если оно новое или текст изменился."""
        text = (inc.text or "").strip()
        if not text or not tokenize(text):
            return None
        await self._ensure_index()
        key = dedup_key(text)
        fp = fingerprint(text)
        canon = self.dups.find(fp, key, inc.chat_id, inc.message_id)
        m = StoredMessage(inc.chat_id, inc.message_id, inc.date, text, canon)
        state = await self.db.save_message(m)
        await self.db.update_source_progress(inc.chat_id, inc.message_id)
        if state == "new":
            await self.db.incr("messages_read")
            if canon != key:
                await self.db.incr("dup_fuzzy")
        if state != "same":
            self.dups.add(inc.chat_id, inc.message_id, canon, fp, inc.date)
        return None if state == "same" else m

    # ---------- подбор по словам ----------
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

    # ---------- AI ----------
    async def ai_info(self, m: StoredMessage, profiled: dict[int, User], allow_call: bool = True) -> Analysis | None:
        """Разбор вакансии и оценки для людей с профилем. Берётся из кэша; AI спрашиваем только о новом."""
        cached = await self.db.get_ai(m.text_hash)
        info = Analysis.from_cache(cached) if cached else None
        scores = await self.db.get_scores(m.text_hash, profiled)
        missing = [uid for uid in profiled if uid not in scores]
        if self.ai_on and allow_call and (info is None or missing) and self.ai.available():
            chunks = [missing[i:i + PROFILES_PER_CALL] for i in range(0, len(missing), PROFILES_PER_CALL)] or [[]]
            for chunk in chunks:
                ctx = {uid: ProfileCtx(profiled[uid].profile, await self.db.recent_dislikes(uid)) for uid in chunk}
                try:
                    a = await self.ai.analyze(m.text, ctx)
                except AIUnavailable as e:
                    log.info("AI недоступен, работаю по словам: %s", e)
                    await self.db.incr("ai_failed")
                    break
                await self.db.incr("ai_calls")
                if info is None:
                    info = a
                    await self.db.put_ai(m.text_hash, a.to_cache())
                    if a.scam:
                        await self.db.incr("scam_flagged")
                for uid, (sc, why) in a.scores.items():
                    await self.db.put_score(uid, m.text_hash, profiled[uid].profile_ver, sc, why)
                    scores[uid] = (sc, why)
        if info is None and scores:
            info = Analysis()          # разбор не удался, но оценка есть — всё равно покажем 🎯
        if info is not None:
            info.scores = scores
        return info

    def passes_ai(self, user: User | None, info: Analysis | None) -> bool:
        """Отсекает только тех, у кого есть профиль. Нет оценки (AI не ответил) — пропускаем по словам."""
        if not user or not user.profile or info is None:
            return True
        if not info.is_vacancy:
            return False
        sc = info.scores.get(user.id)
        return sc is None or sc[0] >= self.ai_min_score

    async def _ai_for(self, matches: dict[int, list[StoredMessage]], users: dict[int, User],
                      budget: int | None) -> dict[str, Analysis | None]:
        if not self.ai_on:
            return {}
        need: dict[str, tuple[StoredMessage, set[int]]] = {}
        for uid, items in matches.items():
            for m in items:
                need.setdefault(m.text_hash, (m, set()))[1].add(uid)
        ordered = sorted(need.items(), key=lambda kv: kv[1][0].date, reverse=True)  # сначала свежие
        out: dict[str, Analysis | None] = {}

        async def one(i: int, h: str, m: StoredMessage, uids: set[int]) -> None:
            profiled = {u: users[u] for u in uids if u in users and users[u].profile}
            allow = budget is None or i < budget
            out[h] = await self.ai_info(m, profiled, allow_call=allow)

        if budget is None:   # свежие вакансии — сразу, параллельно
            await asyncio.gather(*(one(i, h, m, uids) for i, (h, (m, uids)) in enumerate(ordered)))
        else:                # старые — по одной, чтобы свежие не ждали в очереди за ними
            for i, (h, (m, uids)) in enumerate(ordered):
                await one(i, h, m, uids)
        return out

    async def batch_scores(self, user: User, msgs: list[StoredMessage]) -> None:
        """Оценки сразу пачками по 10 вакансий для одного человека (нужно для «Что нашлось»)."""
        if not (self.ai_on and user.profile and self.ai.available()):
            return
        have = set()
        for m in msgs:
            if await self.db.get_scores(m.text_hash, {user.id: user}):
                have.add(m.text_hash)
        todo = []
        for m in reversed(msgs):          # сначала свежие
            if m.text_hash not in have and m.text_hash not in {x.text_hash for x in todo}:
                todo.append(m)
        todo = todo[:BATCH_SIZE * BATCH_CALLS]
        ctx = ProfileCtx(user.profile, await self.db.recent_dislikes(user.id))
        for start in range(0, len(todo), BATCH_SIZE):
            chunk = todo[start:start + BATCH_SIZE]
            try:
                got = await self.ai.score_batch(ctx, [(i, m.text) for i, m in enumerate(chunk, 1)])
            except AIUnavailable:
                await self.db.incr("ai_failed")
                return
            await self.db.incr("ai_calls")
            for i, (sc, why) in got.items():
                await self.db.put_score(user.id, chunk[i - 1].text_hash, user.profile_ver, sc, why)

    # ---------- отправка ----------
    async def _enqueue(self, uid: int, m: StoredMessage, flt: UserFilter, info: Analysis | None = None) -> bool:
        if not await self.db.reserve_sent(uid, m):
            return False
        source = await self.db.get_source(m.chat_id)
        score = info.scores.get(uid) if info else None
        text, link = render_vacancy(m, source, flt, info, score)
        markup = vacancy_kb(link, m.chat_id, m.message_id, draft=self.ai_on)

        async def on_sent():
            await self.db.incr("vacancies_sent")

        async def on_fail():
            await self.db.unreserve_sent(uid, m.text_hash)

        self.sender.put(Outgoing(uid, text, link, on_fail=on_fail, on_sent=on_sent, markup=markup))
        return True

    async def _filter_by_ai(self, uid: int, items: list[StoredMessage], users: dict[int, User],
                            infos: dict[str, Analysis | None]) -> list[StoredMessage]:
        keep = []
        for m in items:
            if self.passes_ai(users.get(uid), infos.get(m.text_hash)):
                keep.append(m)
            else:
                await self.db.incr("ai_filtered")
        return keep

    async def deliver(self, msgs: list[StoredMessage], backlog: bool = False) -> int:
        """Разослать вакансии всем, кому они подходят. backlog=True — после простоя."""
        if not msgs:
            return 0
        filters = await self.db.active_filters()
        matches = await self.find_matches(msgs, filters)
        if not matches:
            return 0
        users = await self.db.active_users()
        if backlog:   # AI проверяем только то, что реально может быть отправлено
            matches = {uid: items[-self.max_backlog * 2:] for uid, items in matches.items()}
        infos = await self._ai_for(matches, users, BACKLOG_AI_BUDGET if backlog else None)
        total = 0
        for uid, items in matches.items():
            flt = filters[uid]
            items = await self._filter_by_ai(uid, items, users, infos)
            if backlog:
                items = items[-self.max_backlog:]   # самые свежие
                if len(items) >= BACKLOG_HEADER_MIN:
                    self.sender.put(Outgoing(uid, f"🗂 Найдено {len(items)} вакансий за время простоя. Присылаю…"))
            for m in items:
                if await self._enqueue(uid, m, flt, infos.get(m.text_hash)):
                    total += 1
        return total

    async def recent_for_user(self, uid: int, days: int | None = None) -> int:
        """Кнопка «Что нашлось за последние дни»: присылает ещё не отправленные подходящие вакансии."""
        days = days or self.lookback_days
        msgs = await self.db.recent_messages(now() - days * 86400)
        flt = await self.db.get_filter(uid)
        items = (await self.find_matches(msgs, {uid: flt})).get(uid, [])[-RECENT_LIMIT * 2:]
        user = await self.db.get_user(uid)
        users = {uid: user} if user else {}
        if user:
            await self.batch_scores(user, items)
        infos = await self._ai_for({uid: items}, users, RECENT_AI_BUDGET)
        items = (await self._filter_by_ai(uid, items, users, infos))[-RECENT_LIMIT:]
        n = 0
        for m in items:
            if await self._enqueue(uid, m, flt, infos.get(m.text_hash)):
                n += 1
        return n

    async def send_saved(self, uid: int, limit: int = 10) -> int:
        """«⭐ Сохранённые»: присылает сохранённые вакансии ещё раз."""
        items = await self.db.list_saved(uid, limit)
        flt = await self.db.get_filter(uid)
        for m in items:
            source = await self.db.get_source(m.chat_id)
            cached = await self.db.get_ai(m.text_hash)
            info = Analysis.from_cache(cached) if cached else None
            text, link = render_vacancy(m, source, flt, info, None)
            self.sender.put(Outgoing(uid, text, link,
                                     markup=vacancy_kb(link, m.chat_id, m.message_id, draft=self.ai_on, saved=True)))
        return len(items)

    async def title_of(self, m: StoredMessage) -> str:
        cached = await self.db.get_ai(m.text_hash)
        if cached and cached.get("title"):
            return str(cached["title"])
        first = next((ln.strip() for ln in m.text.splitlines() if tokenize(ln)), "")
        return first[:100]

    def notify_admin(self, text: str) -> None:
        if self.admin_id:
            self.sender.put(Outgoing(self.admin_id, f"⚠️ {escape(text)}"))
