"""База данных SQLite: пользователи, фильтры, группы-источники, сообщения, отправленное."""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass, fields
from pathlib import Path

import aiosqlite

from .filters import KINDS, UserFilter

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,          -- Telegram ID пользователя
    name        TEXT NOT NULL DEFAULT '',
    joined_at   INTEGER NOT NULL,
    paused      INTEGER NOT NULL DEFAULT 0,
    invite_code TEXT
);
CREATE TABLE IF NOT EXISTS keywords (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind    TEXT NOT NULL,                    -- include / exclude / required
    word    TEXT NOT NULL,
    UNIQUE (user_id, kind, word)
);
CREATE TABLE IF NOT EXISTS invites (
    code       TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    used_by    INTEGER,
    used_at    INTEGER
);
CREATE TABLE IF NOT EXISTS sources (
    chat_id         INTEGER PRIMARY KEY,      -- ID группы в формате Telethon (-100...)
    title           TEXT NOT NULL DEFAULT '',
    username        TEXT,
    added_at        INTEGER NOT NULL,
    last_message_id INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    date       INTEGER NOT NULL,              -- время публикации (unix)
    text       TEXT NOT NULL,
    text_hash  TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS messages_date ON messages(date);
CREATE TABLE IF NOT EXISTS sent (
    user_id    INTEGER NOT NULL,
    text_hash  TEXT NOT NULL,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    sent_at    INTEGER NOT NULL,
    PRIMARY KEY (user_id, text_hash)
);
CREATE INDEX IF NOT EXISTS sent_msg ON sent(user_id, chat_id, message_id);
CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS uptime (
    started_at INTEGER PRIMARY KEY,
    last_seen  INTEGER NOT NULL
);
-- разбор вакансии искусственным интеллектом (один раз на текст)
CREATE TABLE IF NOT EXISTS ai_cache (
    text_hash  TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    data       TEXT NOT NULL
);
-- оценка «насколько вакансия подходит человеку» (0–10) для текущей версии его профиля
CREATE TABLE IF NOT EXISTS ai_scores (
    user_id     INTEGER NOT NULL,
    text_hash   TEXT NOT NULL,
    profile_ver TEXT NOT NULL,
    score       INTEGER NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (user_id, text_hash)
);
CREATE INDEX IF NOT EXISTS ai_scores_text ON ai_scores(text_hash);
-- «👎 Не то»: помогает AI понять, что человеку не подходит
CREATE TABLE IF NOT EXISTS dislikes (
    user_id    INTEGER NOT NULL,
    text_hash  TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, text_hash)
);
-- «⭐ Сохранить»
CREATE TABLE IF NOT EXISTS saved (
    user_id    INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    saved_at   INTEGER NOT NULL,
    PRIMARY KEY (user_id, chat_id, message_id)
);
-- «✅ Откликнулся»
CREATE TABLE IF NOT EXISTS applied (
    user_id    INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    applied_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, chat_id, message_id)
);
-- вакансии, найденные в тихие часы: придут утром
CREATE TABLE IF NOT EXISTS pending (
    user_id    INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    added_at   INTEGER NOT NULL,
    PRIMARY KEY (user_id, chat_id, message_id)
);
-- группы, на которые ссылаются или из которых пересылают вакансии: кандидаты в источники
CREATE TABLE IF NOT EXISTS candidates (
    username   TEXT PRIMARY KEY,          -- в нижнем регистре, без @
    mentions   INTEGER NOT NULL DEFAULT 0,
    forwards   INTEGER NOT NULL DEFAULT 0,
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    status     TEXT NOT NULL DEFAULT 'new',   -- new / added / hidden / skip (не группа)
    title      TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL DEFAULT '',      -- channel / group / user / bot
    members    INTEGER NOT NULL DEFAULT 0,
    checked_at INTEGER NOT NULL DEFAULT 0
);
-- сайты с вакансиями (RSS/Atom-ленты)
CREATE TABLE IF NOT EXISTS feeds (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    url        TEXT NOT NULL UNIQUE,
    title      TEXT NOT NULL DEFAULT '',
    added_at   INTEGER NOT NULL,
    last_ok    INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    items      INTEGER NOT NULL DEFAULT 0
);
-- оплаты доступа звёздами Telegram (charge_id нужен для возврата)
CREATE TABLE IF NOT EXISTS payments (
    charge_id   TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    stars       INTEGER NOT NULL,
    days        INTEGER NOT NULL,
    paid_at     INTEGER NOT NULL,
    refunded_at INTEGER NOT NULL DEFAULT 0
);
-- служебные значения (когда был последний бэкап и т.п.)
CREATE TABLE IF NOT EXISTS kv (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- отклики, которые бот отправляет от имени владельца (см. outreach.py)
CREATE TABLE IF NOT EXISTS outreach (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    text_hash  TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL,                 -- telegram / email — отправит бот; phone / link / picture — только показать
    contact    TEXT NOT NULL,                 -- @имя без @ и в нижнем регистре, почта, телефон или ссылка
    text       TEXT NOT NULL DEFAULT '',      -- текст отклика
    lang       TEXT NOT NULL DEFAULT 'ru',    -- язык вакансии: ru / kk / en (какое резюме приложить)
    mode       TEXT NOT NULL DEFAULT 'pack',  -- pack — пачка, auto — автомат, card — из карточки вакансии
    status     TEXT NOT NULL DEFAULT 'draft', -- draft / approved / sending / sent / error / cancelled
    test       INTEGER NOT NULL DEFAULT 1,    -- 1 — ушло (уйдёт) владельцу в «Избранное», а не работодателю
    score      INTEGER,
    note       TEXT NOT NULL DEFAULT '',      -- почему не отправлен; 'unsure' — непонятно, ушёл ли
    send_at    INTEGER NOT NULL DEFAULT 0,    -- не раньше этого времени (автомат ждёт 30 минут)
    peer_id    INTEGER NOT NULL DEFAULT 0,    -- кому ушло: человек мог сменить @имя
    random_id  INTEGER NOT NULL DEFAULT 0,    -- номер сообщения для Telegram: с тем же номером дважды не примет
    tries      INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    sent_at    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS outreach_status ON outreach(user_id, status);
-- на одну вакансию — не больше одного незаконченного отклика
CREATE UNIQUE INDEX IF NOT EXISTS outreach_active ON outreach(user_id, text_hash)
    WHERE status IN ('draft', 'approved', 'sending');
"""

# Колонки, которых не было в первой версии: добавляются в старую базу автоматически
MIGRATIONS = {
    "users": {
        "profile": "TEXT NOT NULL DEFAULT ''",   # «кого ищу» обычными словами — для AI
        "about": "TEXT NOT NULL DEFAULT ''",     # «о себе» — для черновиков откликов
        "quiet": "INTEGER NOT NULL DEFAULT 1",   # тихие часы: ночью не присылать, утром пачкой
        "digest": "INTEGER NOT NULL DEFAULT 1",  # утренний дайджест «топ-5 за сутки»
        "weekly": "INTEGER NOT NULL DEFAULT 1",  # отчёт по воскресеньям
        "remind": "INTEGER NOT NULL DEFAULT 1",  # напоминать «Ответили на отклик?»
        "min_salary": "INTEGER NOT NULL DEFAULT 0",  # не присылать вакансии с зарплатой ниже (тенге)
        # --- версия 4 ---
        "wish": "TEXT NOT NULL DEFAULT ''",      # «кого ищу» словами самого человека
        "tuned": "INTEGER NOT NULL DEFAULT 0",   # после этого меняли поиск кнопками — уточнить профиль для AI
        "cities": "TEXT NOT NULL DEFAULT ''",    # «📍 Где»: id городов через запятую
        "level": "TEXT NOT NULL DEFAULT ''",     # опыт: intern / junior / middle / senior
        "min_score": "INTEGER NOT NULL DEFAULT 0",   # точность: 0 — как у всех, -1 — без AI, иначе порог 1–10
        "delivery": "TEXT NOT NULL DEFAULT 'now'",   # now / twice / daily — когда присылать
        "q_from": "INTEGER NOT NULL DEFAULT -1",     # свои тихие часы (-1 — как в .env)
        "q_to": "INTEGER NOT NULL DEFAULT -1",
        "theme": "TEXT NOT NULL DEFAULT ''",     # новогодний режим: '' — как у всех, on / off
        "menu_ver": "TEXT NOT NULL DEFAULT ''",  # какие кнопки меню сейчас у человека внизу
        "goal": "TEXT NOT NULL DEFAULT ''",      # цель на новый год
        "blocked": "INTEGER NOT NULL DEFAULT 0", # заблокировал бота (вернётся — включим поиск сами)
        "last_seen": "INTEGER NOT NULL DEFAULT 0",
        "access_until": "INTEGER NOT NULL DEFAULT 0",    # 0 — без срока, иначе до этого времени
        "access_warned": "INTEGER NOT NULL DEFAULT 0",   # 1 — предупредили за 2 дня, 2 — сообщили об окончании
    },
    "invites": {
        "days": "INTEGER NOT NULL DEFAULT 0",    # на сколько дней даёт доступ (0 — без срока)
    },
    "dislikes": {
        "reason": "TEXT NOT NULL DEFAULT ''",    # что не так: должность, город, зарплата, опыт
    },
    "messages": {
        "url": "TEXT",                           # ссылка на вакансию с сайта (для Telegram — пусто)
        # Ещё не разослана (бот перезапустился, не было связи): когда попробовать снова. 0 — всё, разослана
        "queued": "INTEGER NOT NULL DEFAULT 0",
        "tries": "INTEGER NOT NULL DEFAULT 0",   # сколько раз уже пробовали
    },
    "applied": {
        "stage": "TEXT NOT NULL DEFAULT ''",     # '' / interview / offer / rejected / silent
        "remind_at": "INTEGER NOT NULL DEFAULT 0",   # когда спросить «Ответили?» (0 — не спрашивать)
        "updated_at": "INTEGER NOT NULL DEFAULT 0",
    },
    "outreach": {
        # когда настоящая отправка оборвалась и осталось неясно, дошла ли она. Не стирается, даже если владелец
        # ответил «не ушёл»: он мог ошибиться, а писать человеку второй раз нельзя
        "maybe_at": "INTEGER NOT NULL DEFAULT 0",
        # --- почта и быстрый автомат ---
        "subject": "TEXT NOT NULL DEFAULT ''",       # тема письма (только для почты)
        "manual": "TEXT NOT NULL DEFAULT ''",        # почему отправить должен сам владелец: особая тема письма и т.п.
        "warned_at": "INTEGER NOT NULL DEFAULT 0",   # когда владелец увидел текст автомата (0 — ушло сразу, без показа)
    },
}

FEED_BASE = -9_000_000_000_000   # «chat_id» сайтов: FEED_BASE - id (не пересекается с Telegram)
FOLLOWUP_DAYS = 6                # через сколько дней спросить «Ответили?»
RESEND_AFTER = (300, 900, 3600, 3 * 3600, 6 * 3600)   # не дошло — повторяем всё реже, потом сдаёмся
REMOVED_KEY = "removed_groups"   # группы, которые админ убрал сам: «Авто» их не возвращает
STAGES = ("interview", "offer", "rejected", "silent")
# Сохранённые («⭐») и те, на которые откликнулись, не удаляем, пока человек сам их не уберёт
NOT_KEPT = ("NOT EXISTS (SELECT 1 FROM saved s WHERE s.chat_id = messages.chat_id AND s.message_id = messages.message_id) "
            "AND NOT EXISTS (SELECT 1 FROM applied a WHERE a.chat_id = messages.chat_id "
            "AND a.message_id = messages.message_id)")


def feed_chat_id(feed_id: int) -> int:
    return FEED_BASE - feed_id


def is_feed(chat_id: int) -> bool:
    return chat_id < FEED_BASE


@dataclass
class User:
    id: int
    name: str
    joined_at: int
    paused: bool
    profile: str = ""
    about: str = ""
    quiet: bool = False
    digest: bool = False
    weekly: bool = False
    remind: bool = False
    min_salary: int = 0
    wish: str = ""
    tuned: bool = False
    cities: str = ""
    level: str = ""
    min_score: int = 0
    delivery: str = "now"
    q_from: int = -1
    q_to: int = -1
    theme: str = ""
    menu_ver: str = ""
    goal: str = ""
    blocked: bool = False
    last_seen: int = 0
    access_until: int = 0
    access_warned: int = 0

    @property
    def city_list(self) -> list[str]:
        return [c for c in self.cities.split(",") if c]

    @property
    def profile_ver(self) -> str:
        return profile_version(self.profile)


def profile_version(profile: str) -> str:
    return hashlib.sha1(profile.strip().lower().encode("utf-8")).hexdigest()[:12]


_BOOL_FIELDS = {"paused", "quiet", "digest", "weekly", "remind", "tuned", "blocked"}
_USER_FIELDS = tuple(f.name for f in fields(User))
# что можно менять через update_user()
_EDITABLE = set(_USER_FIELDS) - {"id", "joined_at", "profile"}


def _user(r) -> User:
    return User(**{f: bool(r[f]) if f in _BOOL_FIELDS else r[f] for f in _USER_FIELDS})


@dataclass
class Source:
    chat_id: int
    title: str
    username: str | None
    last_message_id: int
    last_error: str | None


@dataclass
class StoredMessage:
    chat_id: int
    message_id: int
    date: int
    text: str
    text_hash: str
    url: str | None = None     # только у вакансий с сайтов


@dataclass
class Application:
    """Отклик от имени владельца: от черновика до отправки."""
    id: int
    user_id: int
    chat_id: int
    message_id: int
    text_hash: str
    title: str
    kind: str
    contact: str
    text: str
    lang: str
    mode: str
    status: str
    test: bool
    score: int | None
    note: str
    send_at: int
    peer_id: int
    random_id: int
    tries: int
    created_at: int
    updated_at: int
    sent_at: int
    maybe_at: int = 0
    subject: str = ""
    manual: str = ""
    warned_at: int = 0


APPLICATION_FIELDS = tuple(f.name for f in fields(Application))
APPLICATION_STATUSES = ("draft", "approved", "sending", "sent", "error", "cancelled")


def _application(r) -> Application:
    return Application(**{f: bool(r[f]) if f == "test" else r[f] for f in APPLICATION_FIELDS})


def _msg(r) -> StoredMessage:
    return StoredMessage(r["chat_id"], r["message_id"], r["date"], r["text"], r["text_hash"],
                         r["url"] if "url" in r.keys() else None)


def now() -> int:
    return int(time.time())


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA foreign_keys = ON")
        await self.conn.execute("PRAGMA journal_mode = WAL")
        before = {r["name"] for r in await self._all("SELECT name FROM sqlite_master WHERE type = 'table'")}
        await self.conn.executescript(SCHEMA)
        await self._migrate(before)
        await self.conn.commit()

    async def _backup_before_upgrade(self) -> None:
        """Перед обновлением структуры сохраняет копию базы рядом: bot.before-upgrade.db."""
        if self.path == ":memory:" or not await self._one("SELECT 1 FROM users LIMIT 1"):
            return
        dest = Path(self.path).with_suffix(".before-upgrade.db")
        dest.unlink(missing_ok=True)
        await self.conn.commit()
        await self.conn.execute("VACUUM INTO ?", (str(dest),))
        with contextlib.suppress(OSError):
            dest.chmod(0o600)                  # в базе личные данные — другим пользователям сервера не видно
        log.info("База обновляется до новой версии, копия прежней — %s", dest.name)

    async def _migrate(self, before: set[str]) -> None:
        """before — какие таблицы были до обновления. Меняется структура — сначала копия базы рядом."""
        added = set()
        have = {t: {r["name"] for r in await self._all(f"PRAGMA table_info({t})")} for t in MIGRATIONS}
        outdated = any(t in before and not set(cols) <= have[t] for t, cols in MIGRATIONS.items())
        if "users" in before and (outdated or "outreach" not in before):
            try:
                await self._backup_before_upgrade()
            except Exception:                        # нет места на диске и т.п. — обновлению это не мешает
                log.exception("Не удалось сделать копию базы перед обновлением")
        for table, cols in MIGRATIONS.items():
            for col, decl in cols.items():
                if col not in have[table]:
                    await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                    added.add((table, col))
        if ("applied", "remind_at") in added:   # отклики из прошлой версии: тоже спросить «Ответили?»
            await self.conn.execute("UPDATE applied SET remind_at = applied_at + ?, updated_at = applied_at",
                                    (FOLLOWUP_DAYS * 86400,))
        if ("users", "wish") in added:           # описания из прошлой версии люди писали сами
            await self.conn.execute("UPDATE users SET wish = profile")
        await self.conn.execute("CREATE INDEX IF NOT EXISTS messages_queued ON messages(queued) WHERE queued > 0")

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
            self.conn = None

    async def _exec(self, sql: str, args: tuple = ()) -> aiosqlite.Cursor:
        cur = await self.conn.execute(sql, args)
        await self.conn.commit()
        return cur

    async def _all(self, sql: str, args: tuple = ()) -> list[aiosqlite.Row]:
        async with self.conn.execute(sql, args) as cur:
            return list(await cur.fetchall())

    async def _one(self, sql: str, args: tuple = ()) -> aiosqlite.Row | None:
        async with self.conn.execute(sql, args) as cur:
            return await cur.fetchone()

    # ---------- приглашения ----------
    async def create_invite(self, days: int = 0) -> str:
        """Одноразовый код. days — на сколько дней даёт доступ (0 — без срока)."""
        code = secrets.token_hex(4).upper()
        await self._exec("INSERT INTO invites(code, created_at, days) VALUES (?, ?, ?)", (code, now(), days))
        return code

    async def use_invite(self, code: str, user_id: int, name: str) -> bool:
        """Если код существует и не использован — открывает доступ (новому) или продлевает его."""
        code = code.strip().upper()
        cur = await self._exec("UPDATE invites SET used_by = ?, used_at = ? WHERE code = ? AND used_by IS NULL",
                               (user_id, now(), code))
        if cur.rowcount != 1:
            return False
        days = (await self._one("SELECT days FROM invites WHERE code = ?", (code,)))["days"]
        if await self.get_user(user_id) is None:
            await self._exec("INSERT OR IGNORE INTO users(id, name, joined_at, invite_code, access_until) "
                             "VALUES (?, ?, ?, ?, ?)",
                             (user_id, name, now(), code, now() + days * 86400 if days else 0))
        elif days:
            await self.extend_access(user_id, days)
        else:
            await self.update_user(user_id, access_until=0, access_warned=0)
        return True

    async def invite_exists(self, code: str) -> bool:
        return bool(await self._one("SELECT 1 FROM invites WHERE code = ? AND used_by IS NULL",
                                    (code.strip().upper(),)))

    async def list_invites(self) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM invites WHERE used_by IS NULL ORDER BY created_at DESC")

    # ---------- пользователи ----------
    async def add_user(self, user_id: int, name: str, trial_days: int = 0) -> None:
        await self._exec(
            "INSERT OR IGNORE INTO users(id, name, joined_at, access_until) VALUES (?, ?, ?, ?)",
            (user_id, name, now(), now() + trial_days * 86400 if trial_days else 0)
        )

    async def update_user(self, user_id: int, **values) -> None:
        """Меняет поля пользователя: update_user(5, theme="on", delivery="daily")."""
        assert values and set(values) <= _EDITABLE, values
        cols = ", ".join(f"{k} = ?" for k in values)
        args = tuple(int(v) if isinstance(v, bool) else v for v in values.values())
        await self._exec(f"UPDATE users SET {cols} WHERE id = ?", (*args, user_id))

    # ---------- срок доступа и оплаты ----------
    async def extend_access(self, user_id: int, days: int) -> int:
        """Продлевает доступ на days дней от конца текущего срока (или от сегодня). Возвращает новый срок.
        У кого доступ без срока, тот так и остаётся без срока."""
        u = await self.get_user(user_id)
        if u is None or not u.access_until:
            return 0
        until = max(u.access_until, now()) + days * 86400
        await self.update_user(user_id, access_until=until, access_warned=0)
        return until

    async def add_payment(self, charge_id: str, user_id: int, stars: int, days: int) -> bool:
        """False — эта оплата уже записана (Telegram может прислать уведомление повторно)."""
        cur = await self._exec("INSERT OR IGNORE INTO payments(charge_id, user_id, stars, days, paid_at) "
                               "VALUES (?, ?, ?, ?, ?)", (charge_id, user_id, stars, days, now()))
        return cur.rowcount == 1

    async def last_payment(self, user_id: int) -> aiosqlite.Row | None:
        return await self._one("SELECT * FROM payments WHERE user_id = ? AND refunded_at = 0 "
                               "ORDER BY paid_at DESC LIMIT 1", (user_id,))

    async def mark_refunded(self, charge_id: str) -> None:
        await self._exec("UPDATE payments SET refunded_at = ? WHERE charge_id = ?", (now(), charge_id))

    async def payment_totals(self) -> tuple[int, int]:
        r = await self._one("SELECT COUNT(*) AS n, COALESCE(SUM(stars), 0) AS s FROM payments WHERE refunded_at = 0")
        return r["n"], r["s"]

    async def get_user(self, user_id: int) -> User | None:
        r = await self._one("SELECT * FROM users WHERE id = ?", (user_id,))
        return _user(r) if r else None

    async def list_users(self) -> list[User]:
        rows = await self._all("SELECT * FROM users ORDER BY joined_at")
        return [_user(r) for r in rows]

    async def count_users(self) -> int:
        r = await self._one("SELECT COUNT(*) AS n FROM users")
        return r["n"]

    async def delete_user(self, user_id: int) -> bool:
        cur = await self._exec("DELETE FROM users WHERE id = ?", (user_id,))
        for table in ("sent", "ai_scores", "dislikes", "saved", "applied", "pending", "outreach"):
            await self._exec(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        return cur.rowcount > 0

    async def set_profile(self, user_id: int, profile: str) -> None:
        """Описание, по которому AI оценивает вакансии. Старые оценки после этого не действуют."""
        await self._exec("UPDATE users SET profile = ? WHERE id = ?", (profile.strip(), user_id))
        await self._exec("DELETE FROM ai_scores WHERE user_id = ?", (user_id,))

    async def set_about(self, user_id: int, about: str) -> None:
        await self._exec("UPDATE users SET about = ? WHERE id = ?", (about.strip(), user_id))

    async def set_flag(self, user_id: int, flag: str, value: bool) -> None:
        assert flag in ("quiet", "digest", "weekly", "remind")
        await self._exec(f"UPDATE users SET {flag} = ? WHERE id = ?", (int(value), user_id))

    async def set_min_salary(self, user_id: int, amount: int) -> None:
        await self._exec("UPDATE users SET min_salary = ? WHERE id = ?", (max(0, int(amount)), user_id))

    async def active_users(self) -> dict[int, User]:
        """Кому сейчас присылать: не на паузе и доступ не закончился."""
        rows = await self._all("SELECT * FROM users WHERE paused = 0 AND (access_until = 0 OR access_until > ?)",
                               (now(),))
        return {r["id"]: _user(r) for r in rows}

    async def set_paused(self, user_id: int, paused: bool) -> None:
        await self._exec("UPDATE users SET paused = ? WHERE id = ?", (int(paused), user_id))

    # ---------- фильтры ----------
    async def add_words(self, user_id: int, kind: str, words: list[str]) -> int:
        assert kind in KINDS
        added = 0
        for w in words:
            cur = await self.conn.execute(
                "INSERT OR IGNORE INTO keywords(user_id, kind, word) VALUES (?, ?, ?)", (user_id, kind, w)
            )
            added += cur.rowcount
        await self.conn.commit()
        return added

    async def list_words(self, user_id: int) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM keywords WHERE user_id = ? ORDER BY kind, word", (user_id,))

    async def remove_words(self, user_id: int, kind: str, words: list[str]) -> None:
        await self.conn.executemany("DELETE FROM keywords WHERE user_id = ? AND kind = ? AND word = ?",
                                    [(user_id, kind, w) for w in words])
        await self.conn.commit()

    async def delete_word(self, user_id: int, word_id: int) -> bool:
        cur = await self._exec("DELETE FROM keywords WHERE id = ? AND user_id = ?", (word_id, user_id))
        return cur.rowcount > 0

    async def clear_words(self, user_id: int, kind: str) -> None:
        await self._exec("DELETE FROM keywords WHERE user_id = ? AND kind = ?", (user_id, kind))

    async def replace_words(self, user_id: int, lists: dict[str, list[str]]) -> None:
        """Заменяет все слова пользователя (используется, когда слова предложил AI)."""
        await self.conn.execute("DELETE FROM keywords WHERE user_id = ?", (user_id,))
        for kind, words in lists.items():
            assert kind in KINDS
            for w in words:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO keywords(user_id, kind, word) VALUES (?, ?, ?)", (user_id, kind, w))
        await self.conn.commit()

    async def get_filter(self, user_id: int) -> UserFilter:
        lists: dict[str, list[str]] = {k: [] for k in KINDS}
        for r in await self.list_words(user_id):
            lists[r["kind"]].append(r["word"])
        r = await self._one("SELECT cities FROM users WHERE id = ?", (user_id,))
        return UserFilter(**lists, cities=[c for c in r["cities"].split(",") if c] if r else [])

    async def active_filters(self) -> dict[int, UserFilter]:
        """Фильтры всех, кому сейчас присылаем вакансии (см. active_users)."""
        rows = await self._all(
            "SELECT k.user_id, k.kind, k.word, u.cities FROM keywords k JOIN users u ON u.id = k.user_id "
            "WHERE u.paused = 0 AND (u.access_until = 0 OR u.access_until > ?) ORDER BY k.kind, k.word", (now(),)
        )
        lists: dict[int, dict[str, list[str]]] = {}
        for r in rows:
            if r["user_id"] not in lists:
                lists[r["user_id"]] = {k: [] for k in KINDS} | {"cities": [c for c in r["cities"].split(",") if c]}
            lists[r["user_id"]][r["kind"]].append(r["word"])
        return {uid: UserFilter(**v) for uid, v in lists.items()}

    # ---------- группы-источники ----------
    async def add_source(self, chat_id: int, title: str, username: str | None) -> bool:
        cur = await self._exec(
            "INSERT OR IGNORE INTO sources(chat_id, title, username, added_at) VALUES (?, ?, ?, ?)",
            (chat_id, title, username, now()),
        )
        if cur.rowcount == 0:
            await self._exec(
                "UPDATE sources SET title = ?, username = ? WHERE chat_id = ?", (title, username, chat_id)
            )
        elif chat_id in (removed := await self.removed_sources()):
            await self.kv_set(REMOVED_KEY, json.dumps(sorted(removed - {chat_id})))
        return cur.rowcount > 0

    async def delete_source(self, chat_id: int) -> bool:
        cur = await self._exec("DELETE FROM sources WHERE chat_id = ?", (chat_id,))
        if cur.rowcount:
            await self.kv_set(REMOVED_KEY, json.dumps(sorted(await self.removed_sources() | {chat_id})))
        return cur.rowcount > 0

    async def removed_sources(self) -> set[int]:
        """Группы, которые админ убрал из бота."""
        try:
            return {int(x) for x in json.loads(await self.kv_get(REMOVED_KEY, "[]"))}
        except (ValueError, TypeError):
            return set()

    async def list_sources(self) -> list[Source]:
        rows = await self._all("SELECT * FROM sources ORDER BY title")
        return [Source(r["chat_id"], r["title"], r["username"], r["last_message_id"], r["last_error"]) for r in rows]

    async def get_source(self, chat_id: int) -> Source | None:
        if is_feed(chat_id):
            f = await self._one("SELECT * FROM feeds WHERE id = ?", (FEED_BASE - chat_id,))
            return Source(chat_id, f"🌐 {f['title'] or 'Сайт'}", None, 0, f["last_error"]) if f else None
        r = await self._one("SELECT * FROM sources WHERE chat_id = ?", (chat_id,))
        return Source(r["chat_id"], r["title"], r["username"], r["last_message_id"], r["last_error"]) if r else None

    async def update_source_progress(self, chat_id: int, message_id: int) -> None:
        await self._exec(
            "UPDATE sources SET last_message_id = MAX(last_message_id, ?) WHERE chat_id = ?",
            (message_id, chat_id),
        )

    async def set_source_error(self, chat_id: int, error: str | None) -> None:
        await self._exec("UPDATE sources SET last_error = ? WHERE chat_id = ?", (error, chat_id))

    # ---------- сообщения ----------
    async def save_message(self, m: StoredMessage) -> str:
        """Сохраняет сообщение. Возвращает 'new', 'changed' (текст отредактирован) или 'same'.

        Проверка и запись — одним запросом: одно и то же сообщение могут одновременно принести и событие Telegram,
        и плановая проверка групп. Новое и изменённое ждёт рассылки (queued), пока её не закончат."""
        cur = await self._exec(
            "INSERT OR IGNORE INTO messages(chat_id, message_id, date, text, text_hash, url, queued) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (m.chat_id, m.message_id, m.date, m.text, m.text_hash, m.url, now()))
        if cur.rowcount == 1:
            return "new"
        cur = await self._exec(
            "UPDATE messages SET text = ?, text_hash = ?, queued = ?, tries = 0 "
            "WHERE chat_id = ? AND message_id = ? AND text_hash != ?",
            (m.text, m.text_hash, now(), m.chat_id, m.message_id, m.text_hash))
        if cur.rowcount:
            return "changed"
        # та же вакансия, но, например, исправили ссылку для отклика: рассылать не нужно, а текст обновим
        await self._exec("UPDATE messages SET text = ? WHERE chat_id = ? AND message_id = ? AND text != ?",
                         (m.text, m.chat_id, m.message_id, m.text))
        return "same"

    async def get_message(self, chat_id: int, message_id: int) -> StoredMessage | None:
        r = await self._one("SELECT * FROM messages WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))
        return _msg(r) if r else None

    async def recent_messages(self, since: int) -> list[StoredMessage]:
        rows = await self._all(
            "SELECT * FROM messages WHERE date >= ? AND (chat_id IN (SELECT chat_id FROM sources) "
            "OR chat_id IN (SELECT ? - id FROM feeds)) ORDER BY date", (since, FEED_BASE)
        )
        return [_msg(r) for r in rows]

    # ---------- ещё не разосланное ----------
    async def delivered(self, refs) -> None:
        """Вакансии разосланы всем, кому подходят. refs — пары (chat_id, message_id). Если за это время кому-то
        не дошло и requeue() назначил повтор на потом, он остаётся в силе."""
        await self.conn.executemany(
            "UPDATE messages SET queued = 0 WHERE chat_id = ? AND message_id = ? AND queued <= ?",
            [(*ref, now()) for ref in refs])
        await self.conn.commit()

    async def requeue(self, refs) -> None:
        """Не дошло до человека: попробуем позже, с каждым разом реже."""
        for chat_id, message_id in refs:
            r = await self._one("SELECT tries FROM messages WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))
            if r and r["tries"] < len(RESEND_AFTER):
                await self._exec("UPDATE messages SET queued = ? WHERE chat_id = ? AND message_id = ?",
                                 (now() + RESEND_AFTER[r["tries"]], chat_id, message_id))

    async def unsent(self, since: int, at: int | None = None) -> list[StoredMessage]:
        """Неразосланные вакансии не старше since, которым пора к моменту at (None — все, не дожидаясь срока)."""
        rows = await self._all(
            "SELECT * FROM messages WHERE queued > 0 AND queued <= ? AND tries < ? AND date >= ? ORDER BY date",
            (2 ** 62 if at is None else at, len(RESEND_AFTER), since))
        return [_msg(r) for r in rows]

    async def note_try(self, refs) -> None:
        """Сейчас попробуем ещё раз. Записываем заранее: если от вакансии бот падает, это не повторится бесконечно."""
        await self.conn.executemany(
            "UPDATE messages SET tries = tries + 1, queued = ? WHERE chat_id = ? AND message_id = ?",
            [(now(), *ref) for ref in refs])
        await self.conn.commit()

    # ---------- что кому отправлено ----------
    async def reserve_sent(self, user_id: int, m: StoredMessage) -> bool:
        """Отмечает вакансию как отправленную. False — этот человек её уже получал
        (тот же текст из другой группы или то же сообщение до редактирования)."""
        if await self._one(
            "SELECT 1 FROM sent WHERE user_id = ? AND chat_id = ? AND message_id = ?",
            (user_id, m.chat_id, m.message_id),
        ):
            return False
        cur = await self._exec(
            "INSERT OR IGNORE INTO sent(user_id, text_hash, chat_id, message_id, sent_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, m.text_hash, m.chat_id, m.message_id, now()),
        )
        return cur.rowcount == 1

    async def was_sent(self, user_id: int, m: StoredMessage) -> bool:
        return bool(await self._one(
            "SELECT 1 FROM sent WHERE user_id = ? AND (text_hash = ? OR (chat_id = ? AND message_id = ?))",
            (user_id, m.text_hash, m.chat_id, m.message_id),
        ))

    async def unreserve_sent(self, user_id: int, text_hash: str) -> None:
        await self._exec("DELETE FROM sent WHERE user_id = ? AND text_hash = ?", (user_id, text_hash))

    # ---------- AI ----------
    async def get_ai(self, text_hash: str) -> dict | None:
        r = await self._one("SELECT data FROM ai_cache WHERE text_hash = ?", (text_hash,))
        if not r:
            return None
        try:
            return json.loads(r["data"])
        except ValueError:
            return None

    async def put_ai(self, text_hash: str, data: dict) -> None:
        await self._exec("INSERT OR REPLACE INTO ai_cache(text_hash, created_at, data) VALUES (?, ?, ?)",
                         (text_hash, now(), json.dumps(data, ensure_ascii=False)))

    async def get_scores(self, text_hash: str, users: dict[int, User]) -> dict[int, tuple[int, str]]:
        """Оценки для этих пользователей (только для их текущей версии профиля)."""
        rows = await self._all("SELECT * FROM ai_scores WHERE text_hash = ?", (text_hash,))
        out = {}
        for r in rows:
            u = users.get(r["user_id"])
            if u and u.profile and r["profile_ver"] == u.profile_ver:
                out[r["user_id"]] = (r["score"], r["reason"])
        return out

    async def put_score(self, user_id: int, text_hash: str, profile_ver: str, score: int, reason: str) -> None:
        await self._exec(
            "INSERT OR REPLACE INTO ai_scores(user_id, text_hash, profile_ver, score, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (user_id, text_hash, profile_ver, score, reason[:200], now()))

    # ---------- «Не то» и «Сохранить» ----------
    async def add_dislike(self, user_id: int, text_hash: str, title: str) -> None:
        await self._exec("INSERT OR REPLACE INTO dislikes(user_id, text_hash, title, created_at) VALUES (?, ?, ?, ?)",
                         (user_id, text_hash, title[:120], now()))

    async def remove_dislike(self, user_id: int, text_hash: str) -> None:
        await self._exec("DELETE FROM dislikes WHERE user_id = ? AND text_hash = ?", (user_id, text_hash))

    async def set_dislike_reason(self, user_id: int, text_hash: str, reason: str) -> None:
        await self._exec("UPDATE dislikes SET reason = ? WHERE user_id = ? AND text_hash = ?",
                         (reason, user_id, text_hash))

    async def recent_dislikes(self, user_id: int, limit: int = 8) -> list[str]:
        """Что человеку не понравилось — для AI: «Менеджер по продажам (не та работа)»."""
        rows = await self._all("SELECT title, reason FROM dislikes WHERE user_id = ? AND title != '' "
                               "ORDER BY created_at DESC LIMIT ?", (user_id, limit))
        return [r["title"] + (f" ({r['reason']})" if r["reason"] else "") for r in rows]

    async def disliked_hashes(self, user_id: int) -> set[str]:
        return {r["text_hash"] for r in await self._all("SELECT text_hash FROM dislikes WHERE user_id = ?", (user_id,))}

    async def save_vacancy(self, user_id: int, chat_id: int, message_id: int) -> bool:
        cur = await self._exec("INSERT OR IGNORE INTO saved(user_id, chat_id, message_id, saved_at) VALUES (?, ?, ?, ?)",
                               (user_id, chat_id, message_id, now()))
        return cur.rowcount == 1

    async def unsave_vacancy(self, user_id: int, chat_id: int, message_id: int) -> bool:
        cur = await self._exec("DELETE FROM saved WHERE user_id = ? AND chat_id = ? AND message_id = ?",
                               (user_id, chat_id, message_id))
        return cur.rowcount > 0

    async def is_saved(self, user_id: int, chat_id: int, message_id: int) -> bool:
        return bool(await self._one("SELECT 1 FROM saved WHERE user_id = ? AND chat_id = ? AND message_id = ?",
                                    (user_id, chat_id, message_id)))

    async def count_saved(self, user_id: int) -> int:
        return (await self._one("SELECT COUNT(*) AS n FROM saved WHERE user_id = ?", (user_id,)))["n"]

    async def count_sent(self, user_id: int, since: int = 0) -> int:
        return (await self._one("SELECT COUNT(*) AS n FROM sent WHERE user_id = ? AND sent_at >= ?",
                                (user_id, since)))["n"]

    async def sent_total(self, since: int) -> int:
        """Сколько вакансий получили все люди с момента since."""
        return (await self._one("SELECT COUNT(*) AS n FROM sent WHERE sent_at >= ?", (since,)))["n"]

    async def work_since(self, since: int) -> tuple[int, int, int]:
        """Для лога: сколько пришло сообщений, сколько вакансий ушло людям и сколько ещё ждёт отправки."""
        r = await self._one("SELECT (SELECT COUNT(*) FROM messages WHERE date >= ?) AS got, "
                            "(SELECT COUNT(*) FROM sent WHERE sent_at >= ?) AS sent, "
                            "(SELECT COUNT(*) FROM messages WHERE queued > 0 AND tries < ?) AS waiting",
                            (since, since, len(RESEND_AFTER)))
        return r["got"], r["sent"], r["waiting"]

    async def count_messages(self, chat_id: int, since: int) -> int:
        return (await self._one("SELECT COUNT(*) AS n FROM messages WHERE chat_id = ? AND date >= ?",
                                (chat_id, since)))["n"]

    async def list_saved(self, user_id: int, limit: int = 20) -> list[StoredMessage]:
        rows = await self._all(
            "SELECT m.* FROM saved s JOIN messages m ON m.chat_id = s.chat_id AND m.message_id = s.message_id "
            "WHERE s.user_id = ? ORDER BY s.saved_at DESC LIMIT ?", (user_id, limit))
        return [_msg(r) for r in rows]

    # ---------- «Откликнулся» ----------
    async def toggle_applied(self, user_id: int, chat_id: int, message_id: int) -> bool:
        """Возвращает True, если отметка поставлена, False — если снята."""
        cur = await self._exec("DELETE FROM applied WHERE user_id = ? AND chat_id = ? AND message_id = ?",
                               (user_id, chat_id, message_id))
        if cur.rowcount:
            return False
        t = now()
        await self._exec("INSERT INTO applied(user_id, chat_id, message_id, applied_at, stage, remind_at, updated_at) "
                         "VALUES (?, ?, ?, ?, '', ?, ?)",
                         (user_id, chat_id, message_id, t, t + FOLLOWUP_DAYS * 86400, t))
        return True

    async def mark_applied(self, user_id: int, chat_id: int, message_id: int) -> None:
        """Отметка «Откликнулся», если её ещё нет (в отличие от toggle_applied, не снимает)."""
        t = now()
        await self._exec("INSERT OR IGNORE INTO applied(user_id, chat_id, message_id, applied_at, stage, remind_at, "
                         "updated_at) VALUES (?, ?, ?, ?, '', ?, ?)",
                         (user_id, chat_id, message_id, t, t + FOLLOWUP_DAYS * 86400, t))

    async def is_applied(self, user_id: int, chat_id: int, message_id: int) -> bool:
        return bool(await self._one("SELECT 1 FROM applied WHERE user_id = ? AND chat_id = ? AND message_id = ?",
                                    (user_id, chat_id, message_id)))

    async def list_applied(self, user_id: int, limit: int = 30) -> list[tuple[StoredMessage, int, str]]:
        rows = await self._all(
            "SELECT m.*, a.applied_at, a.stage FROM applied a JOIN messages m ON m.chat_id = a.chat_id "
            "AND m.message_id = a.message_id WHERE a.user_id = ? ORDER BY a.applied_at DESC LIMIT ?",
            (user_id, limit))
        return [(_msg(r), r["applied_at"], r["stage"] or "") for r in rows]

    async def set_stage(self, user_id: int, chat_id: int, message_id: int, stage: str, remind_at: int = 0) -> bool:
        assert stage in STAGES or stage == ""
        cur = await self._exec(
            "UPDATE applied SET stage = ?, remind_at = ?, updated_at = ? WHERE user_id = ? AND chat_id = ? "
            "AND message_id = ?", (stage, remind_at, now(), user_id, chat_id, message_id))
        return cur.rowcount > 0

    async def snooze(self, user_id: int, chat_id: int, message_id: int, remind_at: int) -> None:
        await self._exec("UPDATE applied SET remind_at = ? WHERE user_id = ? AND chat_id = ? AND message_id = ?",
                         (remind_at, user_id, chat_id, message_id))

    async def due_followups(self, at: int, limit: int = 50) -> list[aiosqlite.Row]:
        """Отклики, по которым пора спросить «Ответили?» / «Как прошло собеседование?»."""
        return await self._all(
            "SELECT a.*, u.paused, u.remind FROM applied a JOIN users u ON u.id = a.user_id "
            "WHERE a.remind_at > 0 AND a.remind_at <= ? AND a.stage IN ('', 'interview') "
            "ORDER BY a.remind_at LIMIT ?", (at, limit))

    async def funnel(self, user_id: int, since: int = 0) -> dict[str, int]:
        """Воронка откликов: сколько всего, сколько на каждом этапе."""
        rows = await self._all("SELECT stage, COUNT(*) AS n FROM applied WHERE user_id = ? AND applied_at >= ? "
                               "GROUP BY stage", (user_id, since))
        out = {r["stage"] or "waiting": r["n"] for r in rows}
        out["total"] = sum(r["n"] for r in rows)
        return out

    # ---------- отклики от имени владельца (очередь) ----------
    async def add_application(self, m: StoredMessage, user_id: int, **values) -> Application | None:
        """Новый отклик. None — на эту вакансию уже есть незаконченный."""
        assert set(values) <= set(APPLICATION_FIELDS), values
        t = now()
        row = {"user_id": user_id, "chat_id": m.chat_id, "message_id": m.message_id, "text_hash": m.text_hash,
               "created_at": t, "updated_at": t} | values
        cur = await self._exec(f"INSERT OR IGNORE INTO outreach({', '.join(row)}) "
                               f"VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
        return await self.get_application(cur.lastrowid) if cur.rowcount == 1 else None

    async def get_application(self, app_id: int) -> Application | None:
        r = await self._one("SELECT * FROM outreach WHERE id = ?", (app_id,))
        return _application(r) if r else None

    async def applications(self, user_id: int, *statuses: str) -> list[Application]:
        """Отклики в этих статусах, старые — первыми."""
        assert statuses and set(statuses) <= set(APPLICATION_STATUSES), statuses
        rows = await self._all(f"SELECT * FROM outreach WHERE user_id = ? AND status IN "
                               f"({', '.join('?' * len(statuses))}) ORDER BY id", (user_id, *statuses))
        return [_application(r) for r in rows]

    async def move_application(self, app_id: int, expected: str | tuple[str, ...], **values) -> bool:
        """Меняет отклик, только если он сейчас в ожидаемом статусе. False — его уже изменил кто-то другой:
        так «Отмена» и отправка не могут сработать обе."""
        expected = (expected,) if isinstance(expected, str) else expected
        assert values and set(values) <= set(APPLICATION_FIELDS), values
        assert values.get("status", "draft") in APPLICATION_STATUSES, values
        values = values | {"updated_at": now()}
        cur = await self._exec(
            f"UPDATE outreach SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ? AND status IN "
            f"({', '.join('?' * len(expected))})", (*values.values(), app_id, *expected))
        return cur.rowcount == 1

    async def next_application(self, user_id: int, at: int, kind: str = "telegram") -> Application | None:
        """Следующий одобренный отклик, которому пора уходить: в Telegram или на почту. Одобрены вместе — лучший первым."""
        r = await self._one("SELECT * FROM outreach WHERE user_id = ? AND status = 'approved' AND send_at <= ? "
                            "AND kind = ? ORDER BY send_at, score DESC, id LIMIT 1", (user_id, at, kind))
        return _application(r) if r else None

    async def count_attempts(self, user_id: int, since: int, test: bool, kind: str = "telegram") -> int:
        """Сколько откликов ушло (или, возможно, ушло) с момента since: у Telegram и почты лимиты отдельные.
        Настоящие считаются всегда, тестовые — только в тестовом режиме. Если точно не ушёл, sent_at равен 0
        и попытка не считается. maybe_at — неясная настоящая попытка: она считается, даже если повтор сорвался."""
        return (await self._one(
            "SELECT COUNT(*) AS n FROM outreach WHERE user_id = ? AND kind = ? "
            "AND ((sent_at > 0 AND sent_at >= ? AND test <= ?) OR (maybe_at > 0 AND maybe_at >= ?))",
            (user_id, kind, since, int(test), since)))["n"]

    async def was_contacted(self, user_id: int, contact: str, peer_id: int, since: int, test: bool,
                            skip_id: int = 0) -> bool:
        """Писали ли (или, возможно, писали) этому человеку с момента since: по @имени, почте или его ID в Telegram.
        skip_id — сам этот отклик: повтор после обрыва связи идёт с тем же random_id."""
        return bool(await self._one(
            "SELECT 1 FROM outreach WHERE user_id = ? AND id != ? AND kind IN ('telegram', 'email') "
            "AND ((status IN ('sent', 'sending') AND sent_at >= ? AND test <= ?) OR (maybe_at > 0 AND maybe_at >= ?)) "
            "AND (contact = ? OR (? != 0 AND peer_id = ?)) LIMIT 1",
            (user_id, skip_id, since, int(test), since, contact.lower(), peer_id, peer_id)))

    async def last_letters(self, user_id: int, skip_hash: str = "", limit: int = 15) -> list[str]:
        """Последние тексты откликов на другие вакансии: новый не должен повторять их слово в слово."""
        return [r["text"] for r in await self._all(
            "SELECT text FROM outreach WHERE user_id = ? AND text != '' AND text_hash != ? ORDER BY id DESC LIMIT ?",
            (user_id, skip_hash, limit))]

    async def applied_messages(self, user_id: int, since: int = 0) -> list[StoredMessage]:
        """Вакансии с отметкой «Откликнулся» с момента since."""
        return [_msg(r) for r in await self._all(
            "SELECT m.* FROM applied a JOIN messages m ON m.chat_id = a.chat_id AND m.message_id = a.message_id "
            "WHERE a.user_id = ? AND a.applied_at >= ?", (user_id, since))]

    async def decided_vacancies(self, user_id: int, test: bool) -> set:
        """Вакансии, которые снова предлагать не нужно: отклик готов, ушёл, не вышел или его убрали.
        То, что ушло в тестовом режиме, для настоящей отправки не считается."""
        rows = await self._all("SELECT chat_id, message_id, text_hash FROM outreach WHERE user_id = ? "
                               "AND (test <= ? OR status != 'sent')", (user_id, int(test)))
        return {r["text_hash"] for r in rows} | {(r["chat_id"], r["message_id"]) for r in rows}

    # ---------- тихие часы ----------
    async def add_pending(self, user_id: int, chat_id: int, message_id: int) -> None:
        await self._exec("INSERT OR IGNORE INTO pending(user_id, chat_id, message_id, added_at) VALUES (?, ?, ?, ?)",
                         (user_id, chat_id, message_id, now()))

    async def take_pending(self, user_id: int, since: int = 0) -> list[StoredMessage]:
        """Забирает отложенное. Что отложили раньше since (человек был на паузе), уже не нужно."""
        rows = await self._all(
            "SELECT m.* FROM pending p JOIN messages m ON m.chat_id = p.chat_id AND m.message_id = p.message_id "
            "WHERE p.user_id = ? AND p.added_at >= ? ORDER BY m.date", (user_id, since))
        await self._exec("DELETE FROM pending WHERE user_id = ?", (user_id,))
        return [_msg(r) for r in rows]

    async def pending_hashes(self, user_id: int) -> set[str]:
        """Вакансии, отложенные до утра или до подборки: человек их ещё не видел."""
        return {r["text_hash"] for r in await self._all(
            "SELECT m.text_hash FROM pending p JOIN messages m ON m.chat_id = p.chat_id AND m.message_id = p.message_id "
            "WHERE p.user_id = ?", (user_id,))}

    async def drop_pending(self, user_id: int, text_hash: str) -> None:
        """Посмотрел сам, не дожидаясь утра."""
        await self._exec("DELETE FROM pending WHERE user_id = ? AND EXISTS (SELECT 1 FROM messages m WHERE "
                         "m.chat_id = pending.chat_id AND m.message_id = pending.message_id AND m.text_hash = ?)",
                         (user_id, text_hash))

    async def users_with_pending(self) -> list[int]:
        """У кого есть отложенное и кому его можно отправить (не на паузе, доступ действует)."""
        return [r["user_id"] for r in await self._all(
            "SELECT DISTINCT p.user_id FROM pending p JOIN users u ON u.id = p.user_id "
            "WHERE u.paused = 0 AND (u.access_until = 0 OR u.access_until > ?)", (now(),))]

    async def top_sent(self, user_id: int, since: int, limit: int = 5) -> list[tuple[StoredMessage, int, str]]:
        """Лучшие по оценке AI вакансии, отправленные человеку с момента since (без отмеченных «👎»)."""
        rows = await self._all(
            "SELECT m.*, sc.score, sc.reason FROM sent s "
            "JOIN ai_scores sc ON sc.user_id = s.user_id AND sc.text_hash = s.text_hash "
            "JOIN messages m ON m.chat_id = s.chat_id AND m.message_id = s.message_id "
            "WHERE s.user_id = ? AND s.sent_at >= ? AND s.text_hash NOT IN "
            "(SELECT text_hash FROM dislikes d WHERE d.user_id = s.user_id) "
            "ORDER BY sc.score DESC, m.date DESC LIMIT ?", (user_id, since, limit))
        return [(_msg(r),
                 r["score"], r["reason"]) for r in rows]

    async def sent_since(self, user_id: int, since: int) -> list[aiosqlite.Row]:
        """Всё, что человеку прислали с момента since: текст, разбор AI и его оценка."""
        return await self._all(
            "SELECT s.chat_id, s.message_id, s.text_hash, s.sent_at, m.text, m.date, m.url, c.data AS ai, "
            "sc.score FROM sent s LEFT JOIN messages m ON m.chat_id = s.chat_id AND m.message_id = s.message_id "
            "LEFT JOIN ai_cache c ON c.text_hash = s.text_hash "
            "LEFT JOIN ai_scores sc ON sc.user_id = s.user_id AND sc.text_hash = s.text_hash "
            "WHERE s.user_id = ? AND s.sent_at >= ? ORDER BY s.sent_at", (user_id, since))

    # ---------- кандидаты в группы-источники ----------
    async def note_candidate(self, username: str, forwarded: bool = False) -> None:
        u = username.lower().lstrip("@")
        t = now()
        col = "forwards" if forwarded else "mentions"
        await self._exec(
            f"INSERT INTO candidates(username, {col}, first_seen, last_seen) VALUES (?, 1, ?, ?) "
            f"ON CONFLICT(username) DO UPDATE SET {col} = {col} + 1, last_seen = excluded.last_seen", (u, t, t))

    async def list_candidates(self, limit: int = 8, min_score: int = 2) -> list[aiosqlite.Row]:
        """Лучшие новые кандидаты (пересылка весит больше, чем ссылка), без уже добавленных групп."""
        return await self._all(
            "SELECT *, forwards * 3 + mentions AS score FROM candidates WHERE status = 'new' "
            "AND forwards * 3 + mentions >= ? AND username NOT IN "
            "(SELECT lower(username) FROM sources WHERE username IS NOT NULL) "
            "ORDER BY score DESC, last_seen DESC LIMIT ?", (min_score, limit))

    async def get_candidate(self, username: str) -> aiosqlite.Row | None:
        return await self._one("SELECT * FROM candidates WHERE username = ?", (username.lower(),))

    async def update_candidate(self, username: str, **fields) -> None:
        allowed = {"status", "title", "kind", "members", "checked_at"}
        assert set(fields) <= allowed
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self._exec(f"UPDATE candidates SET {cols} WHERE username = ?", (*fields.values(), username.lower()))

    async def count_candidates(self, min_score: int = 2) -> int:
        r = await self._one(
            "SELECT COUNT(*) AS n FROM candidates WHERE status = 'new' AND forwards * 3 + mentions >= ? "
            "AND username NOT IN (SELECT lower(username) FROM sources WHERE username IS NOT NULL)", (min_score,))
        return r["n"]

    # ---------- сайты (RSS) ----------
    async def add_feed(self, url: str, title: str) -> int | None:
        cur = await self._exec("INSERT OR IGNORE INTO feeds(url, title, added_at) VALUES (?, ?, ?)",
                               (url.strip(), title.strip()[:80], now()))
        return cur.lastrowid if cur.rowcount else None

    async def list_feeds(self) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM feeds ORDER BY id")

    async def get_feed(self, feed_id: int) -> aiosqlite.Row | None:
        return await self._one("SELECT * FROM feeds WHERE id = ?", (feed_id,))

    async def delete_feed(self, feed_id: int) -> bool:
        cur = await self._exec("DELETE FROM feeds WHERE id = ?", (feed_id,))
        await self._exec(f"DELETE FROM messages WHERE chat_id = ? AND {NOT_KEPT}", (feed_chat_id(feed_id),))
        return cur.rowcount > 0

    async def feed_result(self, feed_id: int, ok: bool, error: str | None = None, added: int = 0,
                          title: str | None = None) -> None:
        if ok:
            await self._exec("UPDATE feeds SET last_ok = ?, last_error = NULL, items = items + ?, "
                             "title = CASE WHEN title = '' AND ? IS NOT NULL THEN ? ELSE title END WHERE id = ?",
                             (now(), added, title, (title or "")[:80], feed_id))
        else:
            await self._exec("UPDATE feeds SET last_error = ? WHERE id = ?", ((error or "ошибка")[:200], feed_id))

    # ---------- служебные значения ----------
    async def kv_get(self, name: str, default: str = "") -> str:
        r = await self._one("SELECT value FROM kv WHERE name = ?", (name,))
        return r["value"] if r else default

    async def kv_set(self, name: str, value: str) -> None:
        await self._exec("INSERT OR REPLACE INTO kv(name, value) VALUES (?, ?)", (name, value))

    # ---------- статистика ----------
    async def incr(self, name: str, by: int = 1) -> None:
        await self._exec(
            "INSERT INTO counters(name, value) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
            (name, by),
        )

    async def counters(self) -> dict[str, int]:
        return {r["name"]: r["value"] for r in await self._all("SELECT * FROM counters")}

    async def heartbeat(self, started_at: int) -> None:
        await self._exec(
            "INSERT INTO uptime(started_at, last_seen) VALUES (?, ?) "
            "ON CONFLICT(started_at) DO UPDATE SET last_seen = excluded.last_seen",
            (started_at, now()),
        )

    async def uptime_sessions(self, limit: int = 10) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM uptime ORDER BY started_at DESC LIMIT ?", (limit,))

    # ---------- уборка ----------
    async def cleanup(self, retention_days: int) -> int:
        """Удаляет записи старше retention_days дней. Возвращает число удалённых сообщений."""
        cutoff = now() - retention_days * 86400
        cur = await self._exec(f"DELETE FROM messages WHERE date < ? AND {NOT_KEPT}", (cutoff,))
        await self._exec("DELETE FROM sent WHERE sent_at < ?", (cutoff,))
        await self._exec("DELETE FROM ai_cache WHERE created_at < ?", (cutoff,))
        await self._exec("DELETE FROM ai_scores WHERE created_at < ?", (cutoff,))
        await self._exec("DELETE FROM dislikes WHERE created_at < ?", (now() - 90 * 86400,))
        await self._exec("DELETE FROM uptime WHERE last_seen < ?", (cutoff,))
        await self._exec("DELETE FROM invites WHERE used_by IS NOT NULL AND used_at < ?", (cutoff,))
        await self._exec("DELETE FROM candidates WHERE status = 'new' AND last_seen < ?", (now() - 90 * 86400,))
        # отправленные отклики храним год (нужны, чтобы не писать одному человеку дважды), неясные — пока не решены
        await self._exec("DELETE FROM outreach WHERE status IN ('draft', 'error', 'cancelled') AND maybe_at = 0 "
                         "AND updated_at < ?", (cutoff,))
        await self._exec("DELETE FROM outreach WHERE status NOT IN ('approved', 'sending') AND updated_at < ?",
                         (now() - 365 * 86400,))
        return cur.rowcount
