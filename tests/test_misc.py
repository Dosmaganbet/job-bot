import asyncio
import html
import logging
import re

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage

from jobbot.db import Source, StoredMessage
from jobbot.filters import UserFilter
from jobbot.formatting import highlight, message_link, render_vacancy, truncate
from jobbot.logs import RedactFilter
from jobbot.sender import Outgoing, Sender


def test_highlight_escapes_html():
    text = "<script> SOC & co"
    assert highlight(text, [(9, 12)]) == "&lt;script&gt; <b>SOC</b> &amp; co"


def test_truncate():
    long = "слово " * 1000
    t = truncate(long, 100)
    assert len(t) <= 102 and t.endswith("…")
    assert truncate("коротко", 100) == "коротко"


def test_links():
    assert message_link(-1001234, 5, "jobs") == "https://t.me/jobs/5"
    assert message_link(-1001234, 5, None) == "https://t.me/c/1234/5"
    assert message_link(-1234, 5, None) is None   # обычная группа — ссылок нет


def test_render_vacancy_long_text_fits_telegram_limit():
    m = StoredMessage(-1001, 1, 1700000000, "SOC <аналитик> " * 500, "h")
    text, link = render_vacancy(m, Source(-1001, "Группа & Ко", "g", 0, None), UserFilter(["soc"]))
    # Telegram считает лимит 4096 по видимому тексту (после разбора HTML-разметки)
    visible = html.unescape(re.sub(r"<[^>]+>", "", text))
    assert len(visible) < 4096
    assert "<b>SOC</b>" in text and "&lt;аналитик&gt;" in text and "Группа &amp; Ко" in text


def test_log_redaction():
    f = RedactFilter(["supersecrethash"])
    rec = logging.LogRecord("x", logging.INFO, "", 0, "hash=%s token=%s phone=%s",
                            ("supersecrethash", "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", "+7 701 123 45 67"), None)
    f.filter(rec)
    msg = rec.getMessage()
    assert "supersecrethash" not in msg and "AAHdq" not in msg and "701" not in msg


async def test_sender_retry_after_and_blocked():
    calls = []
    blocked = []

    async def send(item: Outgoing):
        calls.append(item.chat_id)
        if item.chat_id == 1 and calls.count(1) == 1:
            raise TelegramRetryAfter(SendMessage(chat_id=1, text="x"), "flood", retry_after=0)
        if item.chat_id == 2:
            raise TelegramForbiddenError(SendMessage(chat_id=2, text="x"), "blocked")

    async def on_blocked(uid):
        blocked.append(uid)

    s = Sender(send, on_blocked, global_interval=0, per_chat_interval=0)
    task = asyncio.create_task(s.run())
    s.put(Outgoing(1, "a"))
    s.put(Outgoing(2, "b"))
    await asyncio.wait_for(s.join(), 5)
    task.cancel()
    assert calls == [1, 2, 1]     # пока ждём первого, второй получает своё; потом повтор первому
    assert blocked == [2]


async def test_sender_respects_per_chat_interval():
    times = []

    async def send(item):
        times.append(asyncio.get_running_loop().time())

    s = Sender(send, global_interval=0, per_chat_interval=0.2)
    task = asyncio.create_task(s.run())
    for _ in range(3):
        s.put(Outgoing(1, "x"))
    await asyncio.wait_for(s.join(), 5)
    task.cancel()
    assert times[2] - times[0] >= 0.39
