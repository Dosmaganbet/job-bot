"""Главная логика: принять сообщение из группы -> найти, кому оно подходит -> (AI) -> поставить в очередь.

Как выбирается, кому отправить вакансию:
1. Слова пользователя («Искать / Исключить / Обязательно») — быстрый бесплатный фильтр.
2. Если у человека есть профиль («кого ищу» обычными словами) и AI доступен, AI ставит оценку 0–10
   и отсеивает то, что не подходит, а также сообщения, которые не являются вакансиями.
3. Если AI недоступен (нет ключей, лимит, сбой) — вакансия всё равно приходит по словам.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from html import escape

from . import presets as P
from .ai import PROFILE_CHARS, AIUnavailable, Analysis, ProfileCtx, SmartAI
from .bot.keyboards import BLUE, btn, followup_kb, markup, url_btn, vacancy_kb, weekly_kb
from .db import Database, StoredMessage, User, is_feed, now
from .filters import UserFilter, text_line
from .formatting import Brief, brief, clean_title, find_contact, first_line, message_link, render_vacancy
from .presets import geo_ok, place_ids
from .salary import fmt_kzt, median_kzt, salary_of
from .sender import Outgoing, Sender
from .textutil import Fingerprint, dedup_key, fingerprint, near_duplicate, tokenize, without_links
from .theme import AUTO, Theme, day_word, resolve

log = logging.getLogger(__name__)

PACK_FROM = 4            # с какого количества присылать одним списком, а не отдельными сообщениями
PACK_LINES = 10          # сколько вакансий перечислить в таком списке
FEED_DAYS = 7            # за сколько дней показывать «🔎 Вакансии»
FEED_LIMIT = 100         # ... и сколько максимум
FEED_FRESH = 3600        # через сколько секунд собирать список заново, пока человек его листает
FEED_REOPEN = 300        # ... и если открыл его снова из меню
BACKLOG_AI_BUDGET = 80   # сколько AI-запросов можно потратить на подтягивание пропущенного за раз
BATCH_SIZE = 10          # сколько вакансий оценивать одним запросом для одного человека
BATCH_CALLS = 6          # ... и сколько таких запросов максимум за раз
PROFILES_PER_CALL = 12   # сколько профилей проверять одним запросом к AI
LINES_CACHE = 12_000     # сколько вакансий держать разобранными на слова (≈ 20 МБ памяти)
DUP_WINDOW = 7 * 86400   # почти одинаковые вакансии ищем среди сообщений за 7 дней
DELIVERY_HOURS = {"twice": (10, 18), "daily": (9,)}      # когда приходят подборки
AI_OFF = -1              # «Точность: без AI» в users.min_score
WARN_DAYS = 2            # за сколько дней предупредить, что доступ заканчивается


def funnel_line(f: dict[str, int]) -> str:
    """«12 откл. → 4 ответили → 2 собесед. → 0 офферов»."""
    total = f.get("total", 0)
    answered = f.get("interview", 0) + f.get("offer", 0) + f.get("rejected", 0)
    interviews = f.get("interview", 0) + f.get("offer", 0)
    return (f"{total} откл. → {answered} ответили → {interviews} собесед. → {f.get('offer', 0)} офферов"
            + (f" · без ответа: {f.get('silent', 0)}" if f.get("silent") else ""))


def plural(n: int, one: str = "вакансия", few: str = "вакансии", many: str = "вакансий") -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


@dataclass
class FeedItem:
    """Строка в списке «🔎 Вакансии»."""
    chat_id: int
    message_id: int
    text_hash: str
    date: int
    brief: Brief
    link: str | None
    score: int | None = None
    is_new: bool = True
    hidden: bool = False


@dataclass
class Feed:
    """Собранный список человека. Виды: new — новые, top — лучшие, date — по дате,
    saved — избранное, pack — последняя присланная подборка."""
    items: list[FeedItem] = field(default_factory=list)
    at: float = 0.0

    def view(self, mode: str) -> list[FeedItem]:
        items = [i for i in self.items if not i.hidden]
        if mode in ("saved", "date", "pack"):
            return items
        if mode == "new":
            items = [i for i in items if i.is_new]
        return sorted(items, key=lambda i: (i.score if i.score is not None else -1, i.date), reverse=True)


@dataclass
class Incoming:
    chat_id: int
    message_id: int
    date: int
    text: str
    url: str | None = None      # у вакансий с сайтов — ссылка на вакансию


STAGE_LABELS = {"": "⏳", "waiting": "⏳", "interview": "🎤", "offer": "🎉", "rejected": "❌", "silent": "🤷"}
REMIND_FROM, REMIND_TO = 10, 21   # напоминания об откликах — только днём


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
                 ai: SmartAI | None = None, ai_min_score: int = 5,
                 tz_offset: int = 5, quiet_start: int = 0, quiet_end: int = 0, clock=None,
                 theme_default: str = AUTO):
        self.tz_offset = tz_offset
        self.quiet_start = quiet_start
        self.quiet_end = quiet_end
        self.clock = clock or now
        self.db = db
        self.sender = sender
        self.admin_id = admin_id
        self.lookback_days = lookback_days
        self.max_backlog = max_backlog
        self.ai = ai
        self.ai_min_score = ai_min_score
        self.dups = DupIndex()
        self.ocr_daily_limit = 300
        self._ocr_used: list = ["", 0]
        self._index_lock = asyncio.Lock()
        # то, что админ меняет в «🛠 Управление ботом» (хранится в базе, см. load_options)
        self.theme_default = theme_default
        self.trial_days = 0            # пробный период для новых (0 — доступ без срока)
        self.stars_price = 0           # цена 30 дней в звёздах Telegram (0 — оплата выключена)
        self._feeds: dict[tuple[int, str], Feed] = {}
        self._feed_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._lines: dict[int, tuple[str, set[str]]] = {}    # текст вакансии -> (слова, города)
        self._in_work: dict[tuple[int, int], float] = {}   # вакансии, которые сейчас собираются или рассылаются
        self._started = False          # уже досылали то, что осталось от прошлого запуска
        self._outdated: set[int] = set()     # кому пришло новое после того, как собрали список «🔎 Вакансии»
        self.admin_username = ""       # чтобы дать людям ссылку на админа
        self.outreach = None           # отклики от имени владельца (outreach.py), подключаются при запуске

    @property
    def ai_on(self) -> bool:
        return bool(self.ai and self.ai.configured)

    async def load_options(self) -> None:
        self.theme_default = await self.db.kv_get("theme_default", self.theme_default)
        self.trial_days = int(await self.db.kv_get("trial_days", "0") or 0)
        self.stars_price = int(await self.db.kv_get("stars_price", "0") or 0)
        self.admin_username = await self.db.kv_get("admin_username")

    async def set_option(self, name: str, value) -> None:
        assert name in ("theme_default", "trial_days", "stars_price")
        setattr(self, name, value)
        await self.db.kv_set(name, str(value))

    # ---------- оформление и доступ ----------
    def today(self) -> date:
        return datetime.fromtimestamp(self.clock() + self.tz_offset * 3600, tz=timezone.utc).date()

    def theme_for(self, user: User | None) -> Theme:
        return resolve(user.theme if user else "", self.theme_default, self.today())

    def has_access(self, user: User) -> bool:
        return user.id == self.admin_id or not user.access_until or user.access_until > self.clock()

    # ---------- время ----------
    def local_hour(self) -> int:
        return ((self.clock() + self.tz_offset * 3600) // 3600) % 24

    def local_day(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self.clock() + self.tz_offset * 3600))

    def quiet_hours(self, user: User | None = None) -> tuple[int, int]:
        """Тихие часы человека (свои или общие из .env)."""
        if user and user.q_from >= 0 and user.q_to >= 0:
            return user.q_from, user.q_to
        return self.quiet_start, self.quiet_end

    def is_quiet_now(self, user: User | None = None) -> bool:
        a, b = self.quiet_hours(user)
        h = self.local_hour()
        if a == b:
            return False
        return a <= h < b if a < b else (h >= a or h < b)

    def holds(self, user: User | None) -> bool:
        """Отложить вакансию: у человека ночь или он просил присылать подборками."""
        return bool(user) and (user.delivery in DELIVERY_HOURS or (user.quiet and self.is_quiet_now(user)))

    def slot(self, user: User) -> str:
        """Последнее наступившее сегодня время подборки: «2026-12-22:10». Пусто — ещё рано."""
        passed = [h for h in DELIVERY_HOURS.get(user.delivery, ()) if h <= self.local_hour()]
        return f"{self.local_day()}:{passed[-1]}" if passed else ""

    # ---------- приём сообщений ----------
    async def _ensure_index(self) -> None:
        if self.dups.loaded:
            return
        async with self._index_lock:
            if self.dups.loaded:
                return
            for i, m in enumerate(await self.db.recent_messages(now() - DUP_WINDOW)):
                self.dups.add(m.chat_id, m.message_id, m.text_hash, fingerprint(m.text), m.date)
                if i % 100 == 99:
                    await asyncio.sleep(0)          # тысячи вакансий: не задерживаем остальных
            self.dups.loaded = True

    async def ingest(self, inc: Incoming) -> StoredMessage | None:
        """Сохраняет сообщение. Возвращает его, если оно новое или текст изменился.
        Дальше его нужно отдать в deliver() или skip(), иначе resend_unsent() решит, что рассылка сорвалась."""
        text = (inc.text or "").strip()
        if not text or not tokenize(text):
            return None
        old = await self.db.get_message(inc.chat_id, inc.message_id)
        if old and old.text == text:                # проверка групп принесла то, что уже пришло событием, или
            return None                             # под сообщением поставили реакцию
        await self._ensure_index()
        key = dedup_key(text)
        fp = fingerprint(text)
        canon = self.dups.find(fp, key, inc.chat_id, inc.message_id)
        m = StoredMessage(inc.chat_id, inc.message_id, inc.date, text, canon, inc.url)
        state = await self.db.save_message(m)
        if state == "same":
            return None
        self.dups.add(inc.chat_id, inc.message_id, canon, fp, inc.date)
        if state == "new":
            await self.db.incr("messages_read")
            if canon != key:
                await self.db.incr("dup_fuzzy")
        self._in_work[(m.chat_id, m.message_id)] = time.monotonic()
        return m

    async def skip(self, m: StoredMessage) -> None:
        """Вакансия сохранена, но рассылать её не нужно (старая)."""
        await self.db.delivered([(m.chat_id, m.message_id)])
        self._in_work.pop((m.chat_id, m.message_id), None)

    # ---------- подбор по словам и городу ----------
    def _line(self, m: StoredMessage) -> tuple[str, set[str]]:
        """Слова вакансии одной строкой и упомянутые города. Считается один раз на вакансию.
        Слова внутри ссылок и @имён не считаем: «наш канал t.me/almaty_jobs» не значит, что работа в Алматы."""
        key = hash((m.chat_id, m.text))
        got = self._lines.get(key)
        if got is None:
            line = text_line(tokenize(without_links(m.text)))
            if len(self._lines) >= LINES_CACHE:
                del self._lines[next(iter(self._lines))]
            got = self._lines[key] = (line, {P.REMOTE} if is_feed(m.chat_id) else place_ids(line))
        return got

    def fits(self, m: StoredMessage, flt: UserFilter) -> bool:
        line, found = self._line(m)
        return flt.quick(line) and geo_ok(found, flt.cities)

    async def find_matches(self, msgs: list[StoredMessage],
                           filters: dict[int, UserFilter] | None = None) -> dict[int, list[StoredMessage]]:
        """Для каждого пользователя — подходящие ему и ещё не отправленные вакансии (без повторов)."""
        if filters is None:
            filters = await self.db.active_filters()
        result: dict[int, list[StoredMessage]] = defaultdict(list)
        for uid, flt in filters.items():
            seen_hashes = set()
            for m in msgs:
                if m.text_hash in seen_hashes or not self.fits(m, flt):
                    continue
                if await self.db.was_sent(uid, m):
                    continue
                seen_hashes.add(m.text_hash)
                result[uid].append(m)
        return dict(result)

    async def matching(self, flt: UserFilter, days: int = FEED_DAYS, limit: int = 0,
                       skip: set[str] = frozenset()) -> list[StoredMessage]:
        """Подходящие по словам и городу вакансии за последние дни, сначала свежие, без повторов."""
        if flt.is_empty():
            return []
        out, seen = [], set(skip)
        for i, m in enumerate(reversed(await self.db.recent_messages(now() - days * 86400))):
            if i % 100 == 99:
                await asyncio.sleep(0)          # не задерживаем остальных, пока перебираем тысячи вакансий
            if m.text_hash not in seen and self.fits(m, flt):
                seen.add(m.text_hash)
                out.append(m)
                if limit and len(out) >= limit:
                    break
        return out

    # ---------- описание поиска для AI ----------
    async def refresh_profile(self, uid: int) -> None:
        """Собирает описание для AI: слова самого человека + то, что он выбрал кнопками.
        Меняется — старые оценки сбрасываются, поэтому пишем только если текст стал другим."""
        self.forget_feed(uid)
        user = await self.db.get_user(uid)
        if user is None:
            return
        flt = await self.db.get_filter(uid)
        if not self.ai_on or user.min_score == AI_OFF or flt.is_empty():
            text = ""
        elif user.wish and not user.tuned:
            text = user.wish
        else:
            text = P.describe(flt, user.level)
            if user.wish:       # не помещается вместе — укорачиваем рассказ, а не уточнение: оно новее
                change = f"\nУточнение (важнее, если отличается): {text}"
                text = user.wish[:max(PROFILE_CHARS - len(change), PROFILE_CHARS // 2)] + change
        if text != user.profile:
            await self.db.set_profile(uid, text)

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
        return sc is None or sc[0] >= self.min_score(user)

    def min_score(self, user: User) -> int:
        """С какой оценки присылать: своя «🎚 Точность» или общая AI_MIN_SCORE."""
        return user.min_score if user.min_score > 0 else self.ai_min_score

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
            try:
                out[h] = await self.ai_info(m, profiled, allow_call=allow)
            except Exception:                      # сбой на одной вакансии остальным не мешает: придёт по словам
                log.exception("Не удалось разобрать вакансию через AI")
                out[h] = None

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
    async def _enqueue(self, user: User, m: StoredMessage, info: Analysis | None = None, hold: bool = False) -> bool:
        if not await self.db.reserve_sent(user.id, m):
            return False
        try:
            if hold:   # ночь или подборки по расписанию: отложим
                await self.db.add_pending(user.id, m.chat_id, m.message_id)
                await self.db.incr("quiet_held")
            else:
                await self._send_card(user, m, info)
        except Exception:                          # не вышло с одной вакансией — остальные идут своим чередом
            log.exception("Не удалось подготовить вакансию к отправке")
            await self._not_sent(user.id, [m])
            return False
        return True

    async def _send_card(self, user: User, m: StoredMessage, info: Analysis | None = None) -> None:
        text, kb, link = await self.card(user, m, info)

        async def on_sent():
            await self.db.incr("vacancies_sent")

        async def on_fail():
            await self._not_sent(user.id, [m])

        self.sender.put(Outgoing(user.id, text, link, on_fail=on_fail, on_sent=on_sent, markup=kb))

    async def _not_sent(self, uid: int, items: list[StoredMessage]) -> None:
        """Не дошло (нет связи, бота остановили): отметку «отправлено» снимаем и пробуем позже."""
        for m in items:
            await self.db.unreserve_sent(uid, m.text_hash)
        await self.db.requeue((m.chat_id, m.message_id) for m in items)

    async def card(self, user: User, m: StoredMessage, info: Analysis | None = None, nav=None):
        """Карточка вакансии: (текст, кнопки, ссылка). nav — кнопки листания, если открыта из списка."""
        info = info or await self.cached_info(m, user)
        source = await self.db.get_source(m.chat_id)
        flt = await self.db.get_filter(user.id)
        score = info.scores.get(user.id) if info else None
        text, link = render_vacancy(m, source, flt, info, score, self.theme_for(user), self.tz_offset)
        ref = (user.id, m.chat_id, m.message_id)
        contact = find_contact(info.contact if info else "")
        applied = await self.db.is_applied(*ref)
        # «🚀 Откликнуться» — только владельцу и только если @имя или почту написал автор вакансии, а не придумал AI
        send = user.id == self.admin_id and self.ai_on and not applied and self.outreach is not None and \
            self.outreach.can_send(m, info)
        kb = vacancy_kb(link, m.chat_id, m.message_id, draft=self.ai_on, saved=await self.db.is_saved(*ref),
                        applied=applied, contact=contact, nav=nav, send=send)
        return text, kb, link

    async def cached_info(self, m: StoredMessage, user: User | None = None) -> Analysis | None:
        """Разбор вакансии и оценка из базы, без обращения к AI."""
        cached = await self.db.get_ai(m.text_hash)
        info = Analysis.from_cache(cached) if cached else None
        scores = await self.db.get_scores(m.text_hash, {user.id: user}) if user else {}
        if scores:
            info = info or Analysis()
            info.scores = scores
        return info

    async def _send_pack(self, user: User, items: list[StoredMessage], title: str) -> None:
        """Много вакансий сразу: один аккуратный список вместо десятков сообщений."""
        rows = []
        for m in items:
            info = await self.cached_info(m, user)
            score = info.scores.get(user.id, (None, ""))[0] if info else None
            rows.append((score if score is not None else -1, m.date, m, info))
        rows.sort(key=lambda r: r[:2], reverse=True)
        icon = self.theme_for(user).score_icon
        lines = [title, ""]
        self.forget_feed(user.id)
        self._feeds[(user.id, "pack")] = Feed([await self._feed_item(user.id, m, info, new=False)
                                               for *_, m, info in rows], time.monotonic())
        for i, (score, _, m, info) in enumerate(rows[:PACK_LINES], 1):
            points = f"{icon} {score} · " if score >= 0 else ""
            lines.append(f"{i}. {points}{brief(m, info).short(await self._link(m))}")
        if len(rows) > PACK_LINES:
            lines.append(f"\n…и ещё {len(rows) - PACK_LINES}")

        async def on_sent():
            await self.db.incr("vacancies_sent", len(items))

        async def on_fail():
            await self._not_sent(user.id, items)

        self.sender.put(Outgoing(user.id, "\n".join(lines), on_sent=on_sent, on_fail=on_fail,
                                 markup=markup([[btn("👀 Смотреть по одной", "n:b:o:pack:0", BLUE)]])))

    async def _filter_by_ai(self, user: User, items: list[StoredMessage],
                            infos: dict[str, Analysis | None]) -> list[StoredMessage]:
        keep = []
        for m in items:
            info = infos.get(m.text_hash)
            if not self.passes_ai(user, info):
                await self.db.incr("ai_filtered")
            elif not self.passes_salary(user, info, m.text):
                await self.db.incr("salary_filtered")
            else:
                keep.append(m)
        return keep

    @staticmethod
    def passes_salary(user: User | None, info: Analysis | None, text: str) -> bool:
        """«Не ниже X ₸»: отсекаем только вакансии, где зарплата указана и она ниже. Не указана — пропускаем."""
        if not user or not user.min_salary:
            return True
        sal = salary_of(info, text)
        return sal is None or sal.high >= user.min_salary

    async def deliver(self, msgs: list[StoredMessage], backlog: bool = False) -> int:
        """Разослать вакансии всем, кому они подходят. backlog=True — после простоя.
        Сорвалось на середине — вакансии остаются неразосланными, и resend_unsent() попробует ещё раз."""
        if not msgs:
            return 0
        refs = {(m.chat_id, m.message_id) for m in msgs}
        self._in_work |= dict.fromkeys(refs, time.monotonic())
        try:
            total = await self._deliver(msgs, backlog)
            await self.db.delivered(refs)
            return total
        except Exception:
            await self.db.requeue(refs)
            raise
        finally:
            for ref in refs:
                self._in_work.pop(ref, None)

    async def resend_unsent(self) -> int:
        """Раз в минуту и сразу после запуска: вакансии, которые не успели разослать (бот перезапустили, не было связи).
        Кто свою уже получил, второй раз не получит."""
        since = now() - self.lookback_days * 86400
        self._in_work = {ref: t for ref, t in self._in_work.items() if time.monotonic() - t < 3600}
        msgs = [m for m in await self.db.unsent(since, now() if self._started else None)
                if (m.chat_id, m.message_id) not in self._in_work]
        self._started = True
        if not msgs:
            return 0
        await self.db.note_try([(m.chat_id, m.message_id) for m in msgs])
        return await self.deliver(msgs, backlog=True)

    async def _deliver(self, msgs: list[StoredMessage], backlog: bool) -> int:
        filters = await self.db.active_filters()
        matches = await self.find_matches(msgs, filters)
        if not matches:
            return 0
        users = await self.db.active_users()
        if backlog:   # AI проверяем только то, что реально может быть отправлено
            matches = {uid: items[-self.max_backlog * 2:] for uid, items in matches.items()}
        infos = await self._ai_for(matches, users, BACKLOG_AI_BUDGET if backlog else None)
        if self.outreach is not None and matches.get(self.admin_id):
            self.outreach.notice()                  # автомат владельца смотрит новую вакансию сразу
        total = 0
        for uid, items in matches.items():
            if uid not in users:
                continue
            try:
                total += await self._deliver_to(users[uid], items, infos, backlog)
            except Exception:                      # у одного человека не вышло — остальные получают своё
                log.exception("Не удалось разослать вакансии одному из людей")
                await self._not_sent(uid, items)
        return total

    async def _deliver_to(self, user: User, items: list[StoredMessage], infos: dict[str, Analysis | None],
                          backlog: bool) -> int:
        hold = self.holds(user)
        items = await self._filter_by_ai(user, items, infos)
        if items:
            self._outdated.add(user.id)
        if backlog:
            items = items[-self.max_backlog:]   # самые свежие
        if len(items) >= PACK_FROM and not hold:
            items = [m for m in items if await self.db.reserve_sent(user.id, m)]
            if items:
                await self._send_pack(user, items, f"🗂 <b>Пока меня не было, нашлось {len(items)} "
                                                   f"{plural(len(items))}</b>" if backlog else
                                      f"📬 <b>{len(items)} {plural(len(items), 'новая', 'новые', 'новых')} "
                                      f"{plural(len(items))}</b>")
            return len(items)
        return sum([await self._enqueue(user, m, infos.get(m.text_hash), hold=hold) for m in items])

    # ---------- «🔎 Вакансии»: список и карточки ----------
    def forget_feed(self, uid: int) -> None:
        """Поиск изменился — при следующем открытии список соберётся заново."""
        for key in [k for k in self._feeds if k[0] == uid]:
            del self._feeds[key]

    def forget_saved(self, uid: int) -> None:
        self._feeds.pop((uid, "saved"), None)

    def hide(self, uid: int, text_hash: str) -> None:
        """«👎» в списке: убираем вакансию из уже собранных списков."""
        for key, feed in self._feeds.items():
            if key[0] == uid:
                for i in feed.items:
                    i.hidden = i.hidden or i.text_hash == text_hash

    async def feed(self, uid: int, mode: str = "date", fresh: bool = False) -> Feed:
        """Подходящие вакансии за неделю. Новые оценивает AI (пачками), остальное берётся из базы.
        Собранный список держим час: иначе номера съезжали бы, пока человек листает."""
        if mode == "pack" and (uid, "pack") in self._feeds:
            return self._feeds[(uid, "pack")]
        key = (uid, "saved" if mode == "saved" else "all")
        async with self._feed_locks[uid]:
            got = self._feeds.get(key)
            if got and not fresh and time.monotonic() - got.at < FEED_FRESH:
                return got
            user = await self.db.get_user(uid)
            if user is None:
                return Feed()
            if mode == "saved":
                msgs = await self.db.list_saved(uid, FEED_LIMIT)
            else:
                self._outdated.discard(uid)
                flt = await self.db.get_filter(uid)
                msgs = await self.matching(flt, limit=FEED_LIMIT, skip=await self.db.disliked_hashes(uid))
                await self.batch_scores(user, msgs[::-1])
            items, held = [], await self.db.pending_hashes(uid)
            for m in msgs:
                info = await self.cached_info(m, user)
                if mode != "saved" and not (self.passes_ai(user, info) and self.passes_salary(user, info, m.text)):
                    continue
                items.append(await self._feed_item(uid, m, info, new=await self._unseen(uid, m, held)))
            if len(self._feeds) > 500:
                self._feeds.clear()
            self._feeds[key] = Feed(items, time.monotonic())
            return self._feeds[key]

    def feed_ready(self, uid: int) -> bool:
        """Список уже собран — покажем сразу, без «подбираю…»."""
        got = self._feeds.get((uid, "all"))
        return bool(got) and time.monotonic() - got.at < FEED_FRESH

    def feed_outdated(self, uid: int) -> bool:
        """Человек открывает список из меню: пришло то, чего в нём ещё нет, или он собран больше 5 минут назад."""
        got = self._feeds.get((uid, "all"))
        return uid in self._outdated or got is not None and time.monotonic() - got.at > FEED_REOPEN

    async def _unseen(self, uid: int, m: StoredMessage, held: set[str]) -> bool:
        """Человек эту вакансию ещё не видел: не присылали или отложили до утра (held — что у него отложено)."""
        return m.text_hash in held or not await self.db.was_sent(uid, m)

    async def _feed_item(self, uid: int, m: StoredMessage, info: Analysis | None, new: bool) -> FeedItem:
        score = info.scores.get(uid, (None, ""))[0] if info else None
        return FeedItem(m.chat_id, m.message_id, m.text_hash, m.date, brief(m, info), await self._link(m), score,
                        is_new=new)

    async def mark_seen(self, uid: int, items: list[FeedItem]) -> None:
        """Показали в списке — отдельным сообщением (или утром, если вакансия отложена) уже не пришлём."""
        for i in items:
            if i.is_new:
                m = await self.db.get_message(i.chat_id, i.message_id)
                if m:
                    await self.db.reserve_sent(uid, m)
                    await self.db.drop_pending(uid, m.text_hash)

    async def count_new(self, user: User) -> int:
        """Сколько подходящих вакансий человек ещё не видел (для главного экрана, без запросов к AI)."""
        msgs = await self.matching(await self.db.get_filter(user.id), limit=FEED_LIMIT,
                                   skip=await self.db.disliked_hashes(user.id))
        n, held = 0, await self.db.pending_hashes(user.id)
        for m in msgs:
            if not await self._unseen(user.id, m, held):
                continue
            info = await self.cached_info(m, user)
            known = not user.profile or bool(info and info.scores)
            n += known and self.passes_ai(user, info) and self.passes_salary(user, info, m.text)
        return n

    # ---------- отложенное: утро и подборки ----------
    async def flush_pending(self) -> int:
        """Раз в минуту: отправляет отложенное тем, у кого закончилась ночь или настало время подборки."""
        waiting = set(await self.db.users_with_pending())
        total = 0
        for uid, user in (await self.db.active_users()).items():
            scheduled = user.delivery in DELIVERY_HOURS
            if scheduled:
                slot = self.slot(user)
                if not slot or await self.db.kv_get(f"slot:{uid}") == slot:
                    continue
                await self.db.kv_set(f"slot:{uid}", slot)
            elif user.quiet and self.is_quiet_now(user):
                continue
            if uid not in waiting:
                continue
            items = (await self.db.take_pending(uid, now() - self.lookback_days * 86400))[-self.max_backlog:]
            if not items:
                continue
            n = len(items)
            found = f"{plural(n, 'нашлась', 'нашлись', 'нашлось')} {n} {plural(n)}"
            title = f"📬 <b>Подборка для вас: {n} {plural(n)}</b>" if scheduled else \
                    f"🌅 <b>Доброе утро! За ночь {found}</b>"
            total += n
            try:
                if n >= PACK_FROM:
                    await self._send_pack(user, items, title)
                    continue
                self.sender.put(Outgoing(uid, title + " 👇"))
                while items:
                    await self._send_card(user, items[0])
                    items.pop(0)
            except Exception:                      # у одного человека не вышло — остальные ждать не должны
                log.exception("Не удалось отправить отложенное")
                await self._not_sent(uid, items)
        return total

    async def send_digest(self, uid: int) -> bool:
        """Утренний дайджест: 5 лучших по оценке AI вакансий за сутки."""
        top = await self.db.top_sent(uid, self.clock() - 86400, 5)
        if not top:
            return False
        user = await self.db.get_user(uid)
        theme = self.theme_for(user)
        lines = [f"{theme.garland}🏆 <b>Лучшее за сутки</b>", ""]
        for i, (m, score, reason) in enumerate(top, 1):
            b = brief(m, await self.cached_info(m))
            lines.append(f"{i}. {theme.score_icon} {score}/10 · {b.short(await self._link(m))}")
            if reason:
                lines.append(f"      {escape(reason[:120])}")
        kb = markup([[btn("👀 Открыть список", "n:b:l:top:0", BLUE)]])
        self.sender.put(Outgoing(uid, "\n".join(lines), markup=kb))
        return True

    async def applied_view(self, uid: int, limit: int = 25) -> tuple[str, object]:
        """«✅ Мои отклики»: куда человек уже откликнулся и чем закончилось."""
        items = await self.db.list_applied(uid, limit)
        home = btn("‹ Меню", "go:home")
        if not items:
            return ("✅ <b>Мои отклики</b>\n\nПока пусто. Откликнулись на вакансию — нажмите под ней «✅ Откликнулся».\n\n"
                    "Я запомню, куда и когда вы писали, через 6 дней спрошу, ответили ли, и посчитаю, "
                    "сколько откликов доходит до собеседования.",
                    markup([[btn("👀 Смотреть вакансии", "b:l:auto:0", BLUE)], [home]]))
        f = await self.db.funnel(uid)
        lines = [f"✅ <b>Мои отклики · {f['total']}</b>", funnel_line(f), ""]
        for m, at, stage in items:
            b = brief(m, await self.cached_info(m))
            link = await self._link(m)
            name = escape(b.title[:60])
            name = f'<a href="{escape(link)}">{name}</a>' if link else name
            day = time.strftime("%d.%m", time.gmtime(at + self.tz_offset * 3600))
            lines.append(f"{STAGE_LABELS.get(stage, '⏳')} {day} · {name}" +
                         (f" — {escape(b.company[:30])}" if b.company else ""))
        lines += ["", "⏳ ждём · 🎤 собеседование · 🎉 оффер · ❌ отказ · 🤷 не ответили"]
        rows = [[btn("✏️ Обновить статусы", "ap:review", BLUE)]] if any(st in ("", "interview")
                                                                      for *_, st in items) else []
        return "\n".join(lines), markup(rows + [[home]])

    # ---------- напоминания об откликах ----------
    async def followup_message(self, uid: int, chat_id: int, message_id: int, stage: str, applied_at: int,
                               on_fail=None) -> bool:
        m = await self.db.get_message(chat_id, message_id)
        if m is None:
            return False
        title = escape(await self.title_of(m))
        link = await self._link(m)
        name = f'<a href="{escape(link)}">{title}</a>' if link else f"<b>{title}</b>"
        days = max(1, (self.clock() - applied_at) // 86400)
        if stage == "interview":
            text = f"🎤 Как прошло собеседование?\n{name}"
        else:
            text = f"⏰ {days} {day_word(days)} назад вы откликнулись:\n{name}\n\nВам ответили?"
        self.sender.put(Outgoing(uid, text, on_fail=on_fail, markup=followup_kb(chat_id, message_id, stage)))
        return True

    async def send_followups(self) -> int:
        """Раз в несколько минут: спросить «Ответили?» по откликам, которым 6 дней (только днём)."""
        if not REMIND_FROM <= self.local_hour() < REMIND_TO:
            return 0
        n = 0
        for r in await self.db.due_followups(self.clock()):
            await self.db.snooze(r["user_id"], r["chat_id"], r["message_id"], 0)   # спрашиваем один раз
            if r["paused"] or not r["remind"]:
                continue
            ref = (r["user_id"], r["chat_id"], r["message_id"])

            async def again(ref=ref) -> None:      # вопрос не дошёл — спросим через час
                await self.db.snooze(*ref, now() + 3600)

            if await self.followup_message(*ref, r["stage"], r["applied_at"], on_fail=again):
                n += 1
                await self.db.incr("followups_sent")
        return n

    async def review_applied(self, uid: int, limit: int = 10) -> int:
        """«✏️ Обновить статусы»: задать вопрос по каждому отклику без итога."""
        n = 0
        for m, at, stage in await self.db.list_applied(uid, 50):
            if stage in ("", "interview") and n < limit:
                if await self.followup_message(uid, m.chat_id, m.message_id, stage, at):
                    n += 1
        return n

    # ---------- недельный отчёт ----------
    async def week_stats(self, uid: int, days: int = 7) -> dict:
        since = self.clock() - days * 86400
        rows = await self.db.sent_since(uid, since)
        skills: Counter = Counter()
        names: dict[str, str] = {}
        salaries, sources = [], Counter()
        good, samples = 0, []
        for r in rows:
            info = None
            if r["ai"]:
                try:
                    info = Analysis.from_cache(json.loads(r["ai"]))
                except (ValueError, TypeError):
                    info = None
            if info is not None and not info.is_vacancy:
                continue
            if r["score"] is not None and r["score"] >= 8:
                good += 1
            if info is not None:
                for sk in info.skills:
                    key = sk.strip().lower()
                    skills[key] += 1
                    names.setdefault(key, sk.strip())
                if info.title or info.summary:
                    samples.append(f"{info.title} — {info.summary}".strip(" —"))
            sal = salary_of(info, r["text"] or "")
            if sal:
                salaries.append(sal.mid)
            sources[r["chat_id"]] += 1
        return {"total": len(rows), "good": good, "skills": [(names[k], n) for k, n in skills.most_common(20)],
                "salaries": salaries, "sources": sources.most_common(3), "samples": samples[-10:]}

    async def send_weekly(self, uid: int) -> bool:
        st = await self.week_stats(uid, 7)
        week = await self.db.funnel(uid, self.clock() - 7 * 86400)
        total = await self.db.funnel(uid)
        start = time.strftime("%d.%m", time.gmtime(self.clock() - 6 * 86400 + self.tz_offset * 3600))
        end = time.strftime("%d.%m", time.gmtime(self.clock() + self.tz_offset * 3600))
        theme = self.theme_for(await self.db.get_user(uid))
        lines = [f"{theme.garland}📊 <b>Итоги недели</b> · {start}–{end}", ""]
        if st["total"]:
            good = f" (🎯 8+ из 10: {st['good']})" if st["good"] else ""
            lines.append(f"📨 Прислал вакансий: <b>{st['total']}</b>{good}")
        else:
            lines.append("📨 Подходящих вакансий за неделю не было. Попробуйте расширить поиск: "
                         "«🎯 Мой поиск» — добавьте профессию или город.")
        lines.append(f"✅ Откликов за неделю: <b>{week['total']}</b>" +
                     (f" · 🎤 собеседований: {week.get('interview', 0) + week.get('offer', 0)}"
                      if week.get("interview") or week.get("offer") else ""))
        if total["total"]:
            lines.append("📈 За всё время: " + funnel_line(total))
        if st["salaries"]:
            lines.append(f"💰 Зарплата в ваших вакансиях: медиана <b>{fmt_kzt(median_kzt(st['salaries']))}</b> "
                         f"(указана в {len(st['salaries'])} из {st['total']})")
        if st["skills"]:
            top = ", ".join(f"{escape(name)} · {n}" for name, n in st["skills"][:8])
            lines.append(f"🛠 Чаще всего просят: {top}")
        if st["sources"]:
            parts = []
            for chat_id, n in st["sources"]:
                src = await self.db.get_source(chat_id)
                parts.append(f"{escape(src.title if src else 'группа')} ({n})")
            lines.append("📍 Больше всего из: " + ", ".join(parts))
        if st["total"] and not week["total"]:
            lines += ["", "💡 На этой неделе откликов не было. 1–2 отклика в день на вакансии с 🎯 8+ — "
                          "и через пару недель будут собеседования."]
        if uid == self.admin_id:
            n = await self.db.count_candidates()
            if n:
                lines += ["", f"🧭 Нашёл {n} новых групп с вакансиями — посмотреть: /suggest"]
        if not st["total"] and not total["total"]:
            return False
        self.sender.put(Outgoing(uid, "\n".join(lines),
                                 markup=weekly_kb(tips=self.ai_on and bool(st["skills"]), top=st["good"] > 0)))
        return True

    async def _link(self, m: StoredMessage) -> str | None:
        if m.url:
            return m.url
        if is_feed(m.chat_id):
            return None
        source = await self.db.get_source(m.chat_id)
        return message_link(m.chat_id, m.message_id, source.username if source else None)

    # ---------- картинки ----------
    async def read_image(self, image: bytes, caption: str) -> str:
        """Текст с картинки через AI. Пустая строка — если не вышло или лимит на день исчерпан."""
        if not (self.ai_on and self.ai.llm.has_vision()) or not self.ocr_left():
            return ""
        try:
            text = await self.ai.read_image(image, caption)
        except AIUnavailable:
            await self.db.incr("ocr_failed")
            return ""
        self._ocr_used[1] += 1
        await self.db.incr("ocr_done")
        return text

    def vision_ready(self) -> bool:
        """Можно ли прочитать картинку прямо сейчас: Gemini не на паузе и дневной лимит не вышел."""
        return self.ai_on and self.ai.llm.vision_ready() and self.ocr_left()

    def ocr_left(self) -> bool:
        day = self.local_day()
        if self._ocr_used[0] != day:
            self._ocr_used = [day, 0]
        return self._ocr_used[1] < self.ocr_daily_limit

    async def title_of(self, m: StoredMessage) -> str:
        cached = await self.db.get_ai(m.text_hash)
        return str(cached["title"]) if cached and cached.get("title") else clean_title(first_line(m.text), 100)

    # ---------- срок доступа ----------
    async def access_tick(self) -> int:
        """Днём: предупреждает за 2 дня до конца доступа и сообщает, когда он закончился."""
        if not REMIND_FROM <= self.local_hour() < REMIND_TO:
            return 0
        n = 0
        for u in await self.db.list_users():
            if not u.access_until or u.id == self.admin_id or u.blocked:
                continue
            left = u.access_until - self.clock()
            stage = 2 if left <= 0 else 1 if left <= WARN_DAYS * 86400 else 0
            if stage <= u.access_warned:
                continue
            await self.db.update_user(u.id, access_warned=stage)
            text, kb = self.access_view(u)
            self.sender.put(Outgoing(u.id, text, markup=kb))
            n += 1
        return n

    def access_view(self, user: User) -> tuple[str, object]:
        """Экран «Доступ»: до какого числа, как продлить."""
        until = time.strftime("%d.%m.%Y", time.gmtime(user.access_until + self.tz_offset * 3600))
        rows = []
        if self.stars_price:
            rows.append([btn(f"⭐️ Продлить на 30 дней · {self.stars_price} звёзд", "pay:buy", BLUE)])
        rows.append([btn("🎟 Ввести код", "pay:code")])
        if self.admin_username:
            rows[-1].append(url_btn("💬 Написать админу", f"https://t.me/{self.admin_username}"))
        if self.has_access(user):
            days = max(1, round((user.access_until - self.clock()) / 86400)) if user.access_until else 0
            text = (f"⏳ <b>Доступ до {until}</b> (ещё {days} {day_word(days)})\n\nПродлите заранее, чтобы вакансии "
                    "приходили без перерыва." if days else "✅ <b>Доступ без ограничения срока</b>")
        else:
            text = (f"🔒 <b>Доступ закончился {until}</b>\n\nПоиск на паузе: новые вакансии не приходят. "
                    "Ваши настройки, избранное и отклики сохранены — после продления всё продолжит работать.")
        return text, markup(rows)

    async def week_top(self, uid: int, limit: int = 5) -> list:
        return await self.db.top_sent(uid, self.clock() - 7 * 86400, limit)

    def notify_admin(self, text: str) -> None:
        """Тревога админу обычным текстом."""
        self.tell_admin(f"⚠️ {escape(text)}")

    def tell_admin(self, html: str) -> None:
        if self.admin_id:
            self.sender.put(Outgoing(self.admin_id, html))
