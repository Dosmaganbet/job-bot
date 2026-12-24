"""Сайты с вакансиями: публичные RSS/Atom-ленты.

Работает с любыми RSS/Atom-лентами. По умолчанию подключены ленты We Work Remotely и Remotive:
они сами разрешают использовать свои ленты при условии ссылки на вакансию у них на сайте
(ссылка «🔗 Открыть оригинал» ведёт туда) и указания источника (🌐 название сайта в заголовке).

hh.kz сюда не подключить: с 2026 года HeadHunter не отдаёт вакансии без зарегистрированного приложения.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape

from .db import Database, feed_chat_id, now
from .service import Incoming, VacancyService

log = logging.getLogger(__name__)

# (название, ссылка) — то, что можно подключить одной кнопкой
RECOMMENDED = [
    ("We Work Remotely · DevOps и сисадмины", "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss"),
    ("We Work Remotely · программирование", "https://weworkremotely.com/categories/remote-programming-jobs.rss"),
    ("Remotive · DevOps", "https://remotive.com/remote-jobs/feed/devops"),
    ("Remotive · IT", "https://remotive.com/remote-jobs/feed/information-technology"),
    ("Remotive · разработка", "https://remotive.com/remote-jobs/feed/software-development"),
    ("Remotive · QA и тестирование", "https://remotive.com/remote-jobs/feed/qa"),
    ("Remotive · данные и аналитика", "https://remotive.com/remote-jobs/feed/data"),
]
DEFAULT_FEEDS = [0, 1, 3]          # какие из RECOMMENDED подключить сразу (у Remotive вакансий мало)
SEEDED_KEY = "feeds_seeded"

# Удалённые вакансии, доступные из Казахстана. «Только США», «только Европа» и т.п. — пропускаем.
OPEN_REGIONS = ("anywhere", "worldwide", "world", "global", "asia", "emea", "kazakhstan", "cis", "any location")
LIMITED_REGIONS = ("usa", "us only", "u.s.", "united states", "canada", "uk only", "united kingdom", "europe",
                   "eu only", "latam", "latin america", "americas", "north america", "australia", "germany",
                   "india", "brazil", "mexico")
MAX_BYTES = 5 * 1024 * 1024
FIRST_RUN_DAYS = 2                 # при первом чтении ленты присылаем только свежее
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; job-bot/1.0; Telegram vacancy bot)",
           "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}


@dataclass
class FeedItem:
    guid: str
    title: str
    link: str
    date: int
    text: str
    region: str = ""

    @property
    def message_id(self) -> int:
        return int(hashlib.sha1(self.guid.encode("utf-8")).hexdigest()[:12], 16)


class FeedError(Exception):
    pass


# ---------- разбор ----------
def html_to_text(html: str) -> str:
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html or "")
    t = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>|</div>|</tr>", "\n", t)
    t = re.sub(r"(?i)<li\b[^>]*>", "• ", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = unescape(t).replace(" ", " ")
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n\s*\n+", "\n\n", t)
    return "\n".join(line.strip() for line in t.splitlines()).strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child(el: ET.Element, *names: str) -> ET.Element | None:
    """Первый дочерний элемент из names — в порядке предпочтения (а не в порядке в файле)."""
    for name in names:
        for c in el:
            if _local(c.tag) == name:
                return c
    return None


def _text(el: ET.Element, *names: str) -> str:
    c = _child(el, *names)
    return (c.text or "").strip() if c is not None and c.text else ""


def _date(value: str) -> int:
    if not value:
        return now()
    try:
        return int(parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError, IndexError):
        pass
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return now()


def parse_feed(data: bytes, source_name: str = "") -> tuple[str, list[FeedItem]]:
    """RSS 2.0 или Atom → (название ленты, вакансии)."""
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, LookupError) as e:      # в том числе неизвестная кодировка
        raise FeedError(f"это не RSS/Atom ({e})") from None
    kind = _local(root.tag)
    items: list[FeedItem] = []
    if kind == "rss" or kind == "rdf":
        channel = _child(root, "channel")
        title = _text(channel, "title") if channel is not None else ""
        entries = [e for e in root.iter() if _local(e.tag) == "item"]
        for e in entries:
            link = _text(e, "link")
            guid = _text(e, "guid") or link
            desc_el = _child(e, "encoded", "description")
            desc = html_to_text(desc_el.text or "") if desc_el is not None else ""
            extra = {}
            for name in ("region", "location", "company", "type", "category", "job_type", "salary"):
                v = _text(e, name)
                if v:
                    extra[name] = html_to_text(v)
            items.append(_make_item(guid, _text(e, "title"), link, _date(_text(e, "pubdate", "date")), desc, extra))
    elif kind == "feed":
        title = _text(root, "title")
        for e in root:
            if _local(e.tag) != "entry":
                continue
            link_el = next((c for c in e if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate"),
                           None)
            if link_el is None:
                link_el = _child(e, "link")
            link = (link_el.get("href") or "").strip() if link_el is not None else ""
            body = _child(e, "content", "summary")
            desc = html_to_text(body.text or "") if body is not None else ""
            items.append(_make_item(_text(e, "id") or link, _text(e, "title"), link,
                                    _date(_text(e, "updated", "published")), desc, {}))
    else:
        raise FeedError("это не RSS/Atom-лента")
    return html_to_text(title) or source_name, [i for i in items if i.guid and i.title]


def _make_item(guid: str, title: str, link: str, date: int, desc: str, extra: dict) -> FeedItem:
    title = html_to_text(title)
    company = extra.get("company", "")
    if not company and ": " in title:            # We Work Remotely: «Компания: Должность»
        company, title = title.split(": ", 1)
    region = extra.get("region") or extra.get("location") or ""
    lines = [title]
    if company:
        lines.append(f"🏢 {company}")
    if region:
        lines.append(f"🌍 {region}")
    for key, label in (("type", "📄"), ("job_type", "📄"), ("salary", "💰")):
        if extra.get(key):
            lines.append(f"{label} {extra[key]}")
    if desc:
        lines += ["", desc[:3000]]
    return FeedItem(guid.strip(), title, link.strip(), date, "\n".join(lines), region)


def region_ok(region: str) -> bool:
    """Подходит ли удалёнка человеку из Казахстана: «Anywhere» — да, «USA Only» — нет."""
    r = (region or "").lower()
    if not r or any(x in r for x in OPEN_REGIONS):
        return True
    return not any(x in r for x in LIMITED_REGIONS)


# ---------- загрузка ----------
async def download(url: str, timeout: int = 40) -> bytes:
    import aiohttp
    try:
        async with aiohttp.ClientSession(headers=HEADERS, timeout=aiohttp.ClientTimeout(total=timeout)) as http:
            async with http.get(url, allow_redirects=True) as r:
                if r.status != 200:
                    raise FeedError(f"сайт ответил {r.status}")
                data = bytearray()          # read(n) отдаёт только то, что уже пришло, — читаем до конца
                async for chunk in r.content.iter_chunked(64 * 1024):
                    data += chunk
                    if len(data) > MAX_BYTES:
                        break
                data = bytes(data)
    except FeedError:
        raise
    except asyncio.TimeoutError:
        raise FeedError("сайт не ответил вовремя") from None
    except Exception as e:
        raise FeedError(f"не удалось открыть ({type(e).__name__})") from None
    if len(data) > MAX_BYTES:
        raise FeedError("лента слишком большая")
    return data


async def check_feed(url: str) -> tuple[str, int]:
    """Проверка перед добавлением: (название, сколько вакансий в ленте)."""
    title, items = parse_feed(await download(url))
    if not items:
        raise FeedError("в ленте нет записей")
    return title, len(items)


async def read_feed(db: Database, service: VacancyService, feed, lookback_days: int, fetch=download) -> int:
    """Читает одну ленту: новые вакансии → в базу и тем, кому подходят. Возвращает число новых."""
    try:
        title, items = parse_feed(await fetch(feed["url"]), feed["title"])
    except FeedError as e:
        await db.feed_result(feed["id"], ok=False, error=str(e))
        if not feed["last_error"]:
            service.notify_admin(f"Сайт «{feed['title'] or feed['url']}» не читается: {e}")
        return 0
    first = not feed["last_ok"]
    cutoff = now() - (FIRST_RUN_DAYS if first else lookback_days) * 86400
    chat_id = feed_chat_id(feed["id"])
    fresh = []
    for it in sorted(items, key=lambda i: i.date):
        if it.date < now() - lookback_days * 86400:
            continue
        if not region_ok(it.region):
            await db.incr("feed_region_skipped")
            continue
        m = await service.ingest(Incoming(chat_id, it.message_id, it.date, it.text, it.link or None))
        if m and it.date >= cutoff:
            fresh.append(m)
        elif m:
            await service.skip(m)
    await db.feed_result(feed["id"], ok=True, added=len(fresh), title=title)
    if fresh:
        await db.incr("feed_items", len(fresh))
        await service.deliver(fresh)
    return len(fresh)


async def seed_feeds(db: Database) -> int:
    """Первый запуск: подключить ленты по умолчанию (один раз — если админ их удалит, не вернутся)."""
    if await db.kv_get(SEEDED_KEY):
        return 0
    await db.kv_set(SEEDED_KEY, "1")
    n = 0
    for i in DEFAULT_FEEDS:
        name, url = RECOMMENDED[i]
        if await db.add_feed(url, name):
            n += 1
    return n


async def feeds_loop(db: Database, service: VacancyService, settings) -> None:
    await asyncio.sleep(60)            # дать боту спокойно запуститься
    while True:
        try:
            await read_all(db, service, settings.lookback_days)
        except Exception:
            log.exception("Ошибка при чтении сайтов")
        await asyncio.sleep(settings.feeds_minutes * 60)


async def read_all(db: Database, service: VacancyService, lookback_days: int, fetch=download, pause: float = 3) -> None:
    """Читает все сайты по очереди. Ошибка на одном остальным не мешает."""
    for feed in await db.list_feeds():
        try:
            await read_feed(db, service, feed, lookback_days, fetch)
        except Exception as e:
            log.exception("Ошибка при чтении сайта «%s»", feed["title"] or feed["url"])
            await db.feed_result(feed["id"], ok=False, error=f"ошибка при разборе ({type(e).__name__})")
        await asyncio.sleep(pause)
