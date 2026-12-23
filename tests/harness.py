"""Бот без настоящего Telegram, но со строгими правилами настоящего.

FakeTelegram помнит сообщения и кнопки каждого человека и отклоняет то, что отклонил бы Telegram:
битую разметку, слишком длинный текст, плохие кнопки, правку «на то же самое».
Harness нажимает кнопки так, как это делает человек, — по надписи.
"""
from __future__ import annotations

import io
import re
from datetime import datetime
from html.parser import HTMLParser
from itertools import count
from pathlib import Path
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    EditMessageText,
    GetFile,
    GetMe,
    GetMyDescription,
    GetMyShortDescription,
    SendDocument,
    SendInvoice,
    SendMessage,
    SendPhoto,
    TelegramMethod,
)
from aiogram.types import (
    BotDescription,
    BotShortDescription,
    CallbackQuery,
    Chat,
    Document,
    File,
    InlineKeyboardMarkup,
    Message,
    PhotoSize,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
    SuccessfulPayment,
    Update,
    User,
    Voice,
)

from jobbot.app import build_dispatcher
from jobbot.bot import feed as feed_module
from jobbot.config import Settings
from jobbot.cv import CvStore
from jobbot.messenger import Messenger
from jobbot.outreach import Outreach
from jobbot.reader import ChatInfo, ReaderError

from .fake_account import FakeAccount

ADMIN = 1
FRIEND = 2
STRANGER = 3
ids = count(1)

TAGS = {"b", "i", "u", "s", "code", "pre", "a", "blockquote", "tg-spoiler"}
STYLES = {None, "primary", "success", "danger"}


class _Html(HTMLParser):
    """Разбор разметки по правилам Telegram: только разрешённые теги, правильная вложенность."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.out, self.errors = [], [], []

    def handle_starttag(self, tag, attrs):
        if tag not in TAGS:
            self.errors.append(f"тег <{tag}>")
        if tag == "blockquote" and "blockquote" in self.stack:
            self.errors.append("цитата в цитате")
        if self.stack and self.stack[-1] in ("code", "pre"):
            self.errors.append(f"<{tag}> внутри <{self.stack[-1]}>")
        if tag == "a" and not dict(attrs).get("href"):
            self.errors.append("ссылка без адреса")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.errors.append(f"лишний </{tag}>")

    def handle_data(self, data):
        self.out.append(data)


def plain(html: str) -> str:
    p = _Html()
    p.feed(html)
    p.close()
    assert not p.errors and not p.stack, f"плохая разметка {p.errors or p.stack}: {html[:300]}"
    return "".join(p.out)


def utf16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def check_text(html: str, limit: int = 4096) -> None:
    text = plain(html)
    assert text.strip(), "пустое сообщение"
    assert utf16(text) <= limit, f"длинное сообщение: {utf16(text)}"
    assert "None" not in text and "{" not in text, f"в тексте мусор: {text[:300]}"
    assert "\n\n\n" not in text, f"лишние пустые строки: {text[:300]!r}"


def check_markup(markup) -> None:
    if isinstance(markup, ReplyKeyboardMarkup):
        assert all(b.text for row in markup.keyboard for b in row)
        return
    if not isinstance(markup, InlineKeyboardMarkup):
        return
    buttons = [b for row in markup.inline_keyboard for b in row]
    assert buttons and all(markup.inline_keyboard), "пустой ряд кнопок"
    assert len(buttons) <= 100 and all(len(row) <= 8 for row in markup.inline_keyboard)
    for b in buttons:
        assert b.text.strip() and len(b.text) <= 64, b.text
        assert b.style in STYLES
        actions = [x for x in (b.callback_data, b.url, b.copy_text) if x is not None]
        assert len(actions) == 1, f"кнопка «{b.text}» делает {len(actions)} действий"
        if b.callback_data is not None:
            assert 1 <= len(b.callback_data.encode()) <= 64, b.callback_data
        if b.url is not None:
            u = urlsplit(b.url)
            assert u.scheme in ("http", "https") and "." in (u.hostname or "") and len(b.url) <= 4096, b.url
        if b.copy_text is not None:
            assert 1 <= len(b.copy_text.text) <= 256


class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests: list[TelegramMethod] = []
        self.messages: dict[tuple[int, int], Message] = {}      # что сейчас видно в чатах
        self.keyboards: dict[int, ReplyKeyboardMarkup] = {}     # кнопки внизу экрана
        self.toasts: list[str] = []
        self.description = ""
        self.file = b"OggS voice"        # что «скачает» бот, когда человек прислал файл

    def _store(self, chat_id: int, text: str | None, markup, **kw) -> Message:
        if isinstance(markup, ReplyKeyboardMarkup):
            self.keyboards[chat_id] = markup
        m = Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=chat_id, type="private"), text=text,
                    from_user=User(id=999, is_bot=True, first_name="Bot"),
                    reply_markup=markup if isinstance(markup, InlineKeyboardMarkup) else None, **kw)
        self.messages[(chat_id, m.message_id)] = m
        return m

    async def make_request(self, bot, method, timeout=None):
        result = self._answer(method)
        return result.as_(bot) if isinstance(result, Message) else result

    def _answer(self, method):
        self.requests.append(method)
        markup = getattr(method, "reply_markup", None)
        check_markup(markup)
        if isinstance(method, GetMe):
            return User(id=999, is_bot=True, first_name="Bot", username="test_job_bot")
        if isinstance(method, SendMessage):
            check_text(method.text)
            return self._store(method.chat_id, method.text, markup)
        if isinstance(method, SendPhoto):
            check_text(method.caption, 1024)
            return self._store(method.chat_id, None, markup, caption=method.caption,
                               photo=[PhotoSize(file_id="p", file_unique_id="p", width=1, height=1)])
        if isinstance(method, EditMessageText):
            check_text(method.text)
            old = self.messages.get((method.chat_id, method.message_id))
            if old is None:
                raise TelegramBadRequest(method, "message to edit not found")
            assert old.text is not None, "правка текста у сообщения без текста"
            if old.text == method.text and old.reply_markup == markup:
                raise TelegramBadRequest(method, "message is not modified")
            new = old.model_copy(update={"text": method.text, "reply_markup": markup})
            self.messages[(method.chat_id, method.message_id)] = new
            return new
        if isinstance(method, EditMessageReplyMarkup):
            old = self.messages.get((method.chat_id, method.message_id))
            if old is None or old.reply_markup == markup:
                raise TelegramBadRequest(method, "message is not modified")
            new = old.model_copy(update={"reply_markup": markup})
            self.messages[(method.chat_id, method.message_id)] = new
            return new
        if isinstance(method, AnswerCallbackQuery):
            assert len(method.text or "") <= 200, f"длинная подсказка: {method.text}"
            if method.text:
                self.toasts.append(method.text)
            return True
        if isinstance(method, (SendDocument, SendInvoice)):
            return self._store(method.chat_id, "файл", markup)
        if isinstance(method, GetFile):
            return File(file_id="f", file_unique_id="f", file_path="voice/1.oga")
        if isinstance(method, GetMyDescription):
            return BotDescription(description=self.description)
        if isinstance(method, GetMyShortDescription):
            return BotShortDescription(short_description=self.description)
        return True

    async def close(self):
        pass

    async def stream_content(self, *a, **kw):
        yield self.file


class FakeReader:
    status = "работает"
    available = True

    def __init__(self):
        self.synced = 0
        self.client = FakeAccount()
        self.me = self.client.me

    async def reload_sources(self):
        pass

    async def sync_all(self, backlog):
        self.synced += 1

    async def resolve(self, link):
        if "bad" in link:
            raise ReaderError("Группа с таким именем не найдена")
        return ChatInfo(-100555, "IT Jobs", "itjobs")

    async def my_groups(self):
        return [ChatInfo(-100555, "IT Jobs", "itjobs"), ChatInfo(-100666, "Работа Астана", None)]

    async def describe(self, username):
        if username.startswith("hr_"):
            return {"kind": "user", "title": "", "members": 0}
        return {"kind": "channel", "title": f"Канал {username}", "members": 1500}

    async def join(self, username):
        self.joined = username
        return ChatInfo(-100777, f"Канал {username}", username)


class Harness:
    def __init__(self, db, service, sender, **settings_kw):
        self.session = FakeTelegram()
        self.bot = Bot("42:TEST", session=self.session, default=DefaultBotProperties(parse_mode="HTML"))
        self.db = db
        self.service = service
        self.reader = FakeReader()
        feed_module._ai_used.clear()
        self.settings = Settings(bot_token="42:TEST", api_id=1, api_hash="h", admin_id=ADMIN, **settings_kw)
        self.account = self.reader.client
        self.outreach = Outreach(service, Messenger(self.reader), CvStore(Path(db.path).parent / "cv"))   # почта не подключена
        self.dp = build_dispatcher(db=db, settings=self.settings, service=service, reader=self.reader, sender=sender,
                                   outreach=self.outreach)
        self.dp.errors.handlers.clear()          # в тестах ошибка должна быть видна, а не «что-то пошло не так»

    @staticmethod
    def _user(uid):
        return User(id=uid, is_bot=False, first_name=f"User{uid}", username=f"user{uid}")

    def _incoming(self, uid, **kw) -> Message:
        return Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=uid, type="private"),
                       from_user=self._user(uid), **kw)

    async def _feed(self, **update) -> list[str]:
        start = len(self.session.requests)
        await self.dp.feed_update(self.bot, Update(update_id=next(ids), **update))
        return self._texts(start)

    async def say(self, uid, text) -> list[str]:
        return await self._feed(message=self._incoming(uid, text=text))

    async def voice(self, uid, seconds=5) -> list[str]:
        v = Voice(file_id="v", file_unique_id="v", duration=seconds)
        return await self._feed(message=self._incoming(uid, voice=v))

    async def document(self, uid, data: bytes, name="cv.pdf", mime="application/pdf", size=None) -> list[str]:
        """Прислать файл."""
        self.session.file = data
        doc = Document(file_id="d", file_unique_id="d", file_name=name, mime_type=mime, file_size=size or len(data))
        return await self._feed(message=self._incoming(uid, document=doc))

    async def sticker_like(self, uid) -> list[str]:
        photo = [PhotoSize(file_id="x", file_unique_id="x", width=1, height=1)]
        return await self._feed(message=self._incoming(uid, photo=photo))

    async def paid(self, uid, stars, charge="ch1", payload="access:30") -> list[str]:
        p = SuccessfulPayment(currency="XTR", total_amount=stars, invoice_payload=payload,
                              telegram_payment_charge_id=charge, provider_payment_charge_id="")
        return await self._feed(message=self._incoming(uid, successful_payment=p))

    async def checkout(self, uid, stars, payload="access:30"):
        q = PreCheckoutQuery(id="q", from_user=self._user(uid), currency="XTR", total_amount=stars,
                             invoice_payload=payload)
        await self._feed(pre_checkout_query=q)
        return self.session.requests[-1]

    async def press(self, uid, data, message: Message | None = None) -> list[str]:
        """Нажать кнопку с этими данными (message — под каким сообщением, иначе под условным старым)."""
        if message is None:
            message = self.session._store(uid, "кнопки", None)
        cb = CallbackQuery(id=str(next(ids)), from_user=self._user(uid), chat_instance="x", data=data,
                           message=message)
        return await self._feed(callback_query=cb)

    # ---------- как человек: по надписи ----------
    def visible(self, uid) -> list[Message]:
        return [m for (chat, _), m in sorted(self.session.messages.items()) if chat == uid]

    def screen(self, uid) -> str:
        """Последнее сообщение на экране."""
        m = self.visible(uid)[-1]
        return m.text or m.caption or ""

    def labels(self, uid) -> list[str]:
        for m in reversed(self.visible(uid)):
            if m.reply_markup:
                return [b.text for row in m.reply_markup.inline_keyboard for b in row]
        return []

    async def tap(self, uid, label: str) -> list[str]:
        """Нажать на последнюю видимую кнопку, в надписи которой есть label."""
        for m in reversed(self.visible(uid)):
            for row in (m.reply_markup.inline_keyboard if m.reply_markup else []):
                for b in row:
                    if label in b.text and b.callback_data:
                        return await self.press(uid, b.callback_data, m)
        raise AssertionError(f"нет кнопки «{label}», есть: {self.labels(uid)}")

    def _texts(self, start):
        out = []
        for r in self.session.requests[start:]:
            if isinstance(r, (SendMessage, EditMessageText)):
                out.append(r.text)
            elif isinstance(r, SendPhoto):
                out.append(r.caption)
        return out

    @property
    def toast(self) -> str:
        return self.session.toasts[-1] if self.session.toasts else ""


def fake_download(session):
    async def download(file, *a, **kw):
        return io.BytesIO(b"OggS voice")
    return download


def code_in(texts: list[str]) -> str:
    return re.search(r"<code>([0-9A-F]{8})</code>", " ".join(texts)).group(1)
