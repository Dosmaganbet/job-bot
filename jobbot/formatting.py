"""Оформление вакансии для отправки в Telegram (HTML)."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape

from .db import Source, StoredMessage
from .filters import UserFilter, match

MAX_TEXT = 3000  # лимит Telegram — 4096 символов вместе с разметкой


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


def format_date(ts: int, tz=None) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz)
    return dt.strftime("%d.%m.%Y %H:%M")


def render_vacancy(m: StoredMessage, source: Source | None, flt: UserFilter) -> tuple[str, str | None]:
    """Возвращает (HTML-текст сообщения, ссылка на оригинал или None)."""
    text = truncate(m.text)
    res = match(text, flt)  # пересчитываем места на сокращённом тексте
    title = escape(source.title if source else "Группа")
    header = f"📌 <b>{title}</b> · {format_date(m.date)}"
    body = highlight(text, res.spans)
    username = source.username if source else None
    link = message_link(m.chat_id, m.message_id, username)
    note = "\n\n🔒 <i>Оригинал откроется только у участников группы</i>" if link and not username else ""
    return f"{header}\n\n{body}{note}", link
