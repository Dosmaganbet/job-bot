"""Оформление вакансии для отправки в Telegram (HTML)."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .db import Source, StoredMessage, now
from .filters import UserFilter, match, merge_spans, text_line
from .presets import CITY, REMOTE, place_ids, place_spans
from .salary import salary_of
from .textutil import tokenize, without_links
from .theme import PLAIN, Theme

if TYPE_CHECKING:
    from .ai import Analysis

MAX_TEXT = 3000      # лимит Telegram — 4096 символов вместе с разметкой
SHORT_TEXT = 220     # такой текст показываем целиком, длиннее — сворачиваем
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
          "ноября", "декабря")


def truncate(text: str, limit: int = MAX_TEXT) -> str:
    """Сокращает длинный текст по границе слова или строки."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in ("\n", " "):
        pos = cut.rfind(sep)
        if pos > limit * 0.7:
            cut = cut[:pos]
            break
    return cut.rstrip() + " …"


def one_line(text: str, limit: int = 150) -> str:
    """Одна строка без служебных знаков. Для темы письма это ещё и защита: перенос строки в ней мог бы добавить
    чужих получателей."""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return text if len(text) <= limit else text[:limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"


def highlight(text: str, spans: list[tuple[int, int]]) -> str:
    """Экранирует HTML и выделяет найденные места жирным."""
    out, pos = [], 0
    for s, e in spans:
        out.append(escape(text[pos:s]))
        out.append(f"<b>{escape(text[s:e])}</b>")
        pos = e
    out.append(escape(text[pos:]))
    return "".join(out)


def message_link(chat_id: int, message_id: int, username: str | None) -> str | None:
    """Ссылка на сообщение. Для закрытых групп откроется только у участников группы."""
    if username:
        return f"https://t.me/{username}/{message_id}"
    s = str(chat_id)
    if s.startswith("-100"):
        return f"https://t.me/c/{s[4:]}/{message_id}"
    return None  # у старых «обычных» групп ссылок на сообщения нет


def when(ts: int, tz_offset: int = 5, at: int | None = None) -> str:
    """«сегодня в 14:20», «вчера в 09:05», «3 декабря»."""
    shift = tz_offset * 3600
    today = ((at or now()) + shift) // 86400
    t = time.gmtime(ts + shift)
    clock = time.strftime("%H:%M", t)
    ago = today - (ts + shift) // 86400
    if ago <= 0:
        return f"сегодня в {clock}"
    if ago == 1:
        return f"вчера в {clock}"
    return f"{t.tm_mday} {MONTHS[t.tm_mon - 1]}"


# ---------- суть вакансии ----------
def first_line(text: str) -> str:
    """Первая строка, в которой есть слова (без «🖼 Текст с картинки:»)."""
    for line in text.splitlines():
        if tokenize(line) and not line.startswith("🖼"):
            return line.strip()
    return ""


_EDGES = re.compile(r"^[^\w«\"(]+|[^\w»\")!?+#.]+$")


def clean_title(line: str, limit: int = 70) -> str:
    """«🔥🔥 Вакансия: SOC аналитик!!!» → «SOC аналитик»."""
    t = _EDGES.sub("", line.replace("*", "").replace("__", ""))
    t = re.sub(r"^(#\w+\s*)+", "", t).strip()
    t = re.sub(r"^(вакансия|требуется|требуются|ищем|в поиске|нужен|нужна|vacancy|hiring|жұмыс)\s*[:\-–—]\s*", "", t,
               flags=re.I)
    t = _EDGES.sub("", t) or line.strip()
    return t[:1].upper() + t[1:] if len(t) <= limit else t[:1].upper() + t[1:limit].rsplit(" ", 1)[0] + "…"


@dataclass
class Brief:
    """Главное о вакансии: из разбора AI, а если его нет — из самого текста."""
    title: str
    company: str = ""
    place: str = ""       # «Астана · удалённо»
    money: str = ""

    def short(self, link: str | None = None, limit: int = 60) -> str:
        """Одна строка для списков: «SOC-аналитик — Kaspi, Астана · 350 000 ₸»."""
        name = self.title if len(self.title) <= limit else self.title[:limit].rsplit(" ", 1)[0] + "…"
        head = f'<a href="{escape(link)}">{escape(name)}</a>' if link else f"<b>{escape(name)}</b>"
        details = [escape(x) for x in (self.company[:30], self.place, self.money) if x]
        return head + (f"\n      <i>{' · '.join(details)}</i>" if details else "")


def _dedup_join(items: list[str]) -> str:
    out: list[str] = []
    for x in items:
        if x and x.lower() not in {o.lower() for o in out}:
            out.append(x)
    return " · ".join(out)


def brief(m: StoredMessage, info: "Analysis | None" = None) -> Brief:
    from .ai import FORMATS
    title = clean_title(info.title if info and info.title else first_line(m.text))
    if info and (info.city or info.work_format):
        place = _dedup_join([info.city, FORMATS.get(info.work_format, info.work_format)])
    else:
        found = place_ids(text_line(tokenize(without_links(m.text))))
        cities = [CITY[c].name for c in CITY if c in found and c != REMOTE]
        place = _dedup_join((cities if len(cities) <= 3 else ["разные города"]) +
                            (["удалённо"] if REMOTE in found or m.url else []))
    money = ""
    if info and info.salary:
        money = info.salary
        if (info.currency or "KZT") != "KZT" or info.salary_period not in ("", "month"):
            sal = salary_of(info)
            if sal:
                money += f" ({sal.short()} в мес.)"
    else:
        sal = salary_of(info, m.text)
        if sal:
            money = sal.short()
    return Brief(title, info.company if info else "", place, money)


# ---------- карточка ----------
def head_lines(b: Brief, info: "Analysis | None", score: tuple[int, str] | None, theme: Theme) -> list[str]:
    from .ai import LEVELS
    lines = []
    if info and info.scam:
        why = f" — {escape(info.scam_reason)}" if info.scam_reason else ""
        lines += [f"⚠️ <b>Осторожно, похоже на мошенничество</b>{why}.\n"
                  "Не платите заранее и не передавайте данные карты.", ""]
    lines.append(f"<b>{escape(b.title)}</b>")
    where = " · ".join(escape(x) for x in (b.company, b.place) if x)
    if where:
        lines.append(f"{'🏢' if b.company else '📍'} {where}")
    if b.money:
        lines.append(f"💰 {escape(b.money)}")
    if info:
        need = _dedup_join([LEVELS.get(info.level, info.level), *info.skills])
        if need:
            lines.append(f"🧩 {escape(need)}")
    if score is not None:
        sc, why = score
        lines += ["", f"{theme.score_icon} <b>{sc} из 10</b>  {theme.bar(sc)}" + (f"\n<i>{escape(why)}</i>" if why else "")]
    if info and info.summary:
        lines += ["", escape(info.summary)]
    return lines


def render_vacancy(m: StoredMessage, source: Source | None, flt: UserFilter,
                   info: "Analysis | None" = None, score: tuple[int, str] | None = None,
                   theme: Theme = PLAIN, tz_offset: int = 5) -> tuple[str, str | None]:
    """Возвращает (HTML-текст сообщения, ссылка на оригинал или None).

    Сверху — главное: должность, компания, место, зарплата, оценка. Полный текст вакансии свёрнут
    (в Telegram раскрывается нажатием), внизу — контакт и откуда вакансия."""
    text = truncate(m.text)
    tokens = tokenize(text)
    spans = merge_spans(match(text, flt, tokens).spans + place_spans(tokens, flt.cities))
    title = escape(source.title if source else "🌐 Сайт" if m.url else "Группа")
    username = source.username if source else None
    if m.url:      # вакансия с сайта: ссылка ведёт на сайт-источник
        link = m.url
        group = f'<a href="{escape(link)}">{title}</a>'
    else:
        link = message_link(m.chat_id, m.message_id, username)
        group = f'<a href="{link}">{title}</a>' if link else title

    body = highlight(text, spans)
    parts: list[str] = []
    long = len(text) > SHORT_TEXT
    if long or info is not None or score is not None:
        parts += head_lines(brief(m, info), info, score, theme) + [""]
        parts.append(f"<blockquote expandable>{body}</blockquote>" if long else f"<blockquote>{body}</blockquote>")
    else:
        parts.append(body)
    if info and info.contact:
        parts += ["", f"✉️ {escape(info.contact)}"]
    elif not long:
        parts.append("")
    parts.append(f"📌 {group} · {when(m.date, tz_offset)}")
    if link and not username and not m.url:
        parts.append("🔒 <i>Оригинал откроется только у участников группы</i>")
    return "\n".join(parts), link


# ---------- куда откликаться ----------
@dataclass
class Contact:
    kind: str            # telegram / link / email / phone
    value: str
    label: str


_TG = re.compile(r"(?:https?://)?(?:t|telegram)\.me/([A-Za-z][A-Za-z0-9_]{4,31})\b(?!/)|(?<![\w.@/])@([A-Za-z][A-Za-z0-9_]{4,31})\b")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]*\w")
# Строгий адрес, на который можно отправлять: только латиница, без пробелов, кавычек, запятых и скобок
ADDRESS = re.compile(r"[A-Za-z0-9_%+-]+(?:\.[A-Za-z0-9_%+-]+)*@"
                     r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24}")
_URL = re.compile(r"https?://[^\s<>\"']+", re.I)
_PHONE = re.compile(r"(?:\+7|\b8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}\b")


def good_url(url: str) -> bool:
    """Telegram отклоняет всё сообщение, если в кнопке странный адрес."""
    try:
        u = urlsplit(url)
        return u.scheme in ("http", "https") and len(url) <= 2000 and \
            bool(re.fullmatch(r"[\w-]+(\.[\w-]+)*\.[^\W\d_][\w-]+", u.hostname or ""))
    except ValueError:
        return False


def find_contact(contact: str) -> Contact | None:
    """Из «писать @hr_kaspi или hr@kaspi.kz» — самый удобный способ откликнуться."""
    if not contact:
        return None
    rest = _EMAIL.sub(" ", contact)
    if m := _TG.search(rest):
        name = m.group(1) or m.group(2)
        return Contact("telegram", name, f"@{name}")
    if (m := _URL.search(rest)) and good_url(m.group().rstrip(".,;)")):
        return Contact("link", m.group().rstrip(".,;)"), "на сайте")
    if m := _EMAIL.search(contact):
        return Contact("email", m.group(), m.group())
    if m := _PHONE.search(rest):
        return Contact("phone", m.group().strip(), m.group().strip())
    return None
