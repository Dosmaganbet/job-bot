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
from dataclasses import dataclass
from html import escape

from .ai import AIUnavailable, Analysis, ProfileCtx, SmartAI
from .bot.keyboards import followup_kb, vacancy_kb, weekly_kb
from .db import Database, StoredMessage, User, is_feed, now
from .filters import UserFilter, match
from .formatting import message_link, render_vacancy
from .salary import fmt_kzt, median_kzt, salary_of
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


def days_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


def funnel_line(f: dict[str, int]) -> str:
    """«12 откликов → 4 ответили → 2 собеседования → 0 офферов»."""
    total = f.get("total", 0)
    answered = f.get("interview", 0) + f.get("offer", 0) + f.get("rejected", 0)
    interviews = f.get("interview", 0) + f.get("offer", 0)
    return (f"{total} откл. → {answered} ответили → {interviews} собесед. → {f.get('offer', 0)} офферов"
            + (f" · без ответа: {f.get('silent', 0)}" if f.get("silent") else ""))


def plural(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "вакансия"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "вакансии"
    return "вакансий"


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
                 tz_offset: int = 5, quiet_start: int = 0, quiet_end: int = 0, clock=None):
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

    @property
    def ai_on(self) -> bool:
        return bool(self.ai and self.ai.configured)

    # ---------- время ----------
    def local_hour(self) -> int:
        return ((self.clock() + self.tz_offset * 3600) // 3600) % 24

    def local_day(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self.clock() + self.tz_offset * 3600))

    def is_quiet_now(self) -> bool:
        h, a, b = self.local_hour(), self.quiet_start, self.quiet_end
        if a == b:
            return False
        return a <= h < b if a < b else (h >= a or h < b)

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
        m = StoredMessage(inc.chat_id, inc.message_id, inc.date, text, canon, inc.url)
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
    async def _enqueue(self, uid: int, m: StoredMessage, flt: UserFilter, info: Analysis | None = None,
                       quiet: bool = False) -> bool:
        if not await self.db.reserve_sent(uid, m):
            return False
        if quiet:   # тихие часы: отложим до утра
            await self.db.add_pending(uid, m.chat_id, m.message_id)
            await self.db.incr("quiet_held")
            return True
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
        user = users.get(uid)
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
        night = self.is_quiet_now()
        for uid, items in matches.items():
            flt = filters[uid]
            quiet = night and bool(users.get(uid) and users[uid].quiet)
            items = await self._filter_by_ai(uid, items, users, infos)
            if backlog:
                items = items[-self.max_backlog:]   # самые свежие
                if len(items) >= BACKLOG_HEADER_MIN and not quiet:
                    self.sender.put(Outgoing(uid, f"🗂 Найдено {len(items)} вакансий за время простоя. Присылаю…"))
            for m in items:
                if await self._enqueue(uid, m, flt, infos.get(m.text_hash), quiet=quiet):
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

    async def _render_again(self, uid: int, m: StoredMessage, flt: UserFilter, **kb) -> None:
        source = await self.db.get_source(m.chat_id)
        cached = await self.db.get_ai(m.text_hash)
        info = Analysis.from_cache(cached) if cached else None
        user = await self.db.get_user(uid)
        score = (await self.db.get_scores(m.text_hash, {uid: user})).get(uid) if user else None
        text, link = render_vacancy(m, source, flt, info, score)
        self.sender.put(Outgoing(uid, text, link,
                                 markup=vacancy_kb(link, m.chat_id, m.message_id, draft=self.ai_on, **kb)))

    async def flush_pending(self) -> int:
        """Утро: присылает вакансии, отложенные в тихие часы, одной пачкой."""
        total = 0
        for uid in await self.db.users_with_pending():
            items = await self.db.take_pending(uid)
            if not items:
                continue
            flt = await self.db.get_filter(uid)
            word = plural(len(items))
            self.sender.put(Outgoing(uid, f"🌅 Доброе утро! За ночь нашлось {len(items)} {word}. Присылаю 👇"))
            for m in items[-self.max_backlog:]:
                await self._render_again(uid, m, flt)
                total += 1
        return total

    async def send_digest(self, uid: int) -> bool:
        """Утренний дайджест: 5 лучших по оценке AI вакансий за сутки."""
        top = await self.db.top_sent(uid, self.clock() - 86400, 5)
        if not top:
            return False
        lines = ["🏆 <b>Топ-5 вакансий за сутки</b> (по оценке AI для вас)", ""]
        for i, (m, score, reason) in enumerate(top, 1):
            title = escape(await self.title_of(m))
            link = await self._link(m)
            name = f'<a href="{link}">{title}</a>' if link else title
            lines.append(f"{i}. 🎯 {score}/10 — {name}")
            if reason:
                lines.append(f"    <i>{escape(reason[:150])}</i>")
        lines += ["", "Откликнулись? Жмите «✅ Откликнулся» под вакансией — список в «✅ Мои отклики»."]
        self.sender.put(Outgoing(uid, "\n".join(lines)))
        return True

    async def send_applied(self, uid: int, limit: int = 30) -> int:
        """«✅ Мои отклики»: список, куда человек уже откликнулся."""
        items = await self.db.list_applied(uid, limit)
        if not items:
            return 0
        f = await self.db.funnel(uid)
        lines = [f"✅ <b>Мои отклики</b> — {f['total']}", funnel_line(f), ""]
        for i, (m, at, stage) in enumerate(items, 1):
            title = escape(await self.title_of(m))
            link = await self._link(m)
            name = f'<a href="{link}">{title}</a>' if link else title
            when = time.strftime("%d.%m", time.gmtime(at + self.tz_offset * 3600))
            lines.append(f"{STAGE_LABELS.get(stage, '⏳')} {when} — {name}")
        lines += ["", "⏳ ждём ответа · 🎤 собеседование · 🎉 оффер · ❌ отказ · 🤷 не ответили",
                  "Через 6 дней после отклика я сам спрошу, ответили ли вам. Убрать отметку — нажмите "
                  "«✅ Откликнулся ✔️» под вакансией ещё раз."]
        from .bot.keyboards import inline
        markup = inline([[("✏️ Обновить статусы", "ap:review")]]) if any(st in ("", "interview")
                                                                         for *_, st in items) else None
        self.sender.put(Outgoing(uid, "\n".join(lines), markup=markup))
        return len(items)

    # ---------- напоминания об откликах ----------
    async def followup_message(self, uid: int, chat_id: int, message_id: int, stage: str, applied_at: int) -> bool:
        m = await self.db.get_message(chat_id, message_id)
        if m is None:
            return False
        title = escape(await self.title_of(m))
        link = await self._link(m)
        name = f'<a href="{link}">{title}</a>' if link else f"<b>{title}</b>"
        days = max(1, (self.clock() - applied_at) // 86400)
        if stage == "interview":
            text = f"🎤 Как прошло собеседование?\n{name}"
        else:
            text = f"⏰ {days} {days_word(days)} назад вы откликнулись:\n{name}\n\nВам ответили?"
        self.sender.put(Outgoing(uid, text, markup=followup_kb(chat_id, message_id, stage)))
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
            if await self.followup_message(r["user_id"], r["chat_id"], r["message_id"], r["stage"], r["applied_at"]):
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
        lines = [f"📊 <b>Итоги недели</b> · {start}–{end}", ""]
        if st["total"]:
            good = f" (🎯 8+ из 10: {st['good']})" if st["good"] else ""
            lines.append(f"📨 Прислал вакансий: <b>{st['total']}</b>{good}")
        else:
            lines.append("📨 Подходящих вакансий за неделю не было. Попробуйте добавить слова в «🔍 Искать» "
                         "или описать шире «🧠 Мой профиль».")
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

    def ocr_left(self) -> bool:
        day = self.local_day()
        if self._ocr_used[0] != day:
            self._ocr_used = [day, 0]
        return self._ocr_used[1] < self.ocr_daily_limit

    async def title_of(self, m: StoredMessage) -> str:
        cached = await self.db.get_ai(m.text_hash)
        if cached and cached.get("title"):
            return str(cached["title"])
        first = next((ln.strip() for ln in m.text.splitlines() if tokenize(ln)), "")
        return first[:100]

    async def week_top(self, uid: int, limit: int = 5) -> list:
        return await self.db.top_sent(uid, self.clock() - 7 * 86400, limit)

    def notify_admin(self, text: str) -> None:
        if self.admin_id:
            self.sender.put(Outgoing(self.admin_id, f"⚠️ {escape(text)}"))
