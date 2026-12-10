"""Оформление вакансии для отправки в Telegram (HTML)."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape

from typing import TYPE_CHECKING

from .db import Source, StoredMessage
from .filters import UserFilter, match
from .salary import salary_of

if TYPE_CHECKING:
    from .ai import Analysis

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


def ai_lines(info: "Analysis | None", score: tuple[int, str] | None) -> list[str]:
    """Строки от AI над текстом вакансии: суть, теги, оценка, контакт, предупреждение о мошенничестве."""
    if info is None:
        return []
    lines = []
    if info.scam:
        why = f" — {escape(info.scam_reason)}" if info.scam_reason else ""
        lines.append(f"⚠️ <b>Осторожно, похоже на мошенничество</b>{why}. "
                     "Не платите заранее и не передавайте данные карты.")
    if info.summary:
        lines.append(f"🤖 {escape(info.summary)}")
    tags = [escape(t) for t in info.tags()]
    if info.salary:
        money = f"💰 {escape(info.salary)}"
        if (info.currency or "KZT") != "KZT" or info.salary_period not in ("", "month"):
            sal = salary_of(info)
            if sal:
                money += f" ({sal.short()} в мес.)"
        tags.append(money)
    if tags:
        lines.append("🏷 " + " · ".join(tags))
    if score is not None:
        sc, why = score
        lines.append(f"🎯 Подходит на {sc}/10" + (f" — {escape(why)}" if why else ""))
    if info.contact:
        lines.append(f"✉️ Отклик: {escape(info.contact)}")
    return lines


def render_vacancy(m: StoredMessage, source: Source | None, flt: UserFilter,
                   info: "Analysis | None" = None, score: tuple[int, str] | None = None) -> tuple[str, str | None]:
    """Возвращает (HTML-текст сообщения, ссылка на оригинал или None)."""
    text = truncate(m.text)
    res = match(text, flt)  # пересчитываем места на сокращённом тексте
    title = escape(source.title if source else "Группа")
    username = source.username if source else None
    if m.url:      # вакансия с сайта: ссылка ведёт на сайт-источник
        link = m.url
        group, post = title, f' · <a href="{link}">вакансия на сайте</a>'
    else:
        link = message_link(m.chat_id, m.message_id, username)
        group = f'<a href="https://t.me/{username}">{title}</a>' if username else title
        post = f' · <a href="{link}">пост</a>' if link else ""
    header = f"📌 <b>{group}</b>{post} · {format_date(m.date)}"
    extra = ai_lines(info, score)
    if extra:
        header += "\n" + "\n".join(extra)
    body = highlight(text, res.spans)
    note = ("\n\n🔒 <i>Оригинал откроется только у участников группы</i>"
            if link and not username and not m.url else "")
    return f"{header}\n\n{body}{note}", link
