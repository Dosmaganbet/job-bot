"""Читатель: заходит в Telegram под вашим аккаунтом и читает группы из списка источников.

В этом файле нет ни одной отправки: читатель не пишет, не ставит реакции и не отмечает прочитанным. В новую группу
вступает только тогда, когда админ сам нажал «➕ Вступить и читать» в разделе «🧭 Новые группы».
Личные чаты и группы не из списка полностью игнорируются (даже не сохраняются), в том числе ответы работодателей.
Писать от имени владельца (отклики на вакансии) умеет только messenger.py, а решает, когда и кому, — outreach.py.
Попутно запоминает, на какие публичные группы ссылаются вакансии и откуда их пересылают, —
так бот находит новые группы-источники.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, events, functions, types, utils
from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    ChannelInvalidError,
    ChannelPrivateError,
    ChatForbiddenError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    SessionRevokedError,
    UserDeactivatedError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.helpers import add_surrogate, del_surrogate

from .config import Settings
from .db import Database, Source, StoredMessage
from .reply import PICTURE_MARK, picture
from .service import Incoming, VacancyService

OCR_MAX_CAPTION = 200          # картинки с длинной подписью не распознаём — текст уже есть
OCR_MAX_BYTES = 5 * 1024 * 1024
OCR_REMEMBER = 3000            # сколько картинок без текста помнить, чтобы не распознавать их снова
OCR_POSTPONED = 300            # сколько картинок держать до восстановления лимита Gemini
OCR_RETRY_PER_SYNC = 10        # сколько отложенных картинок читать за одну проверку групп
log = logging.getLogger(__name__)

SYNC_INTERVAL = 300        # раз в 5 минут проверяем, не пропущено ли что-то (страховка)
PAUSE_BETWEEN_GROUPS = 2   # пауза между группами при чтении истории, секунд
HISTORY_WAIT = 1           # пауза между порциями истории (по 100 сообщений), секунд
MAX_HISTORY_PER_GROUP = 3000
LONG_FLOOD = 300           # Telegram просит ждать дольше (секунд) — заканчиваем обход, продолжим в следующий раз
FAILS_TO_REPORT = 3        # столько проверок подряд группа не прочиталась — показываем ошибку админу
POSTPONED_KEY = "postponed_pictures"
MAX_HIDDEN_LINKS = 5       # сколько спрятанных под словами ссылок дописать в текст вакансии

FATAL_AUTH = (AuthKeyUnregisteredError, AuthKeyDuplicatedError, SessionRevokedError, UserDeactivatedError)
LOST_ACCESS = (ChannelPrivateError, ChatForbiddenError, ChannelInvalidError)


# t.me/<имя> в тексте: служебные пути Telegram и боты — не группы
TG_LINK = re.compile(r"(?:https?://)?(?:t|telegram)\.me/(?!\+|joinchat/|c/|s/|addlist/|share/|iv\b|proxy|socks|"
                     r"addstickers/|addemoji/|setlanguage/|login/|boost/|m/)([A-Za-z][A-Za-z0-9_]{4,31})\b", re.I)


def candidate_names(text: str, urls: list[str] = ()) -> set[str]:
    names = set()
    for chunk in [text or ""] + list(urls):
        for m in TG_LINK.finditer(chunk):
            name = m.group(1).lower()
            if not name.endswith("bot"):
                names.add(name)
    return names


# ссылка на человека или сайт — но не на пост, приглашение в группу или папку
_USEFUL_LINK = re.compile(r"(?:https?://)?(?:t|telegram)\.me/(?P<name>\w+)/?(?:\?\S*)?$|https?://(?!(?:t|telegram)\.me/)\S+$",
                          re.I)
# «Наш канал», «Подписаться», «Реклама»: по таким ссылкам на вакансию не откликаются
_FOOTER = re.compile(r"канал|подпис|\bчат|групп|паблик|реклам|все вакансии|больше вакансий|каналға|жазыл|channel|subscribe|"
                     r"\bjoin\b|\bchat\b|instagram|инстаграм", re.I)


def with_links(text: str, entities, own: str = "") -> str:
    """Дописывает в текст ссылки, спрятанные под словами: «Откликнуться» → «Откликнуться (https://t.me/hr_anna)».
    Иначе ни AI, ни владелец не увидят, куда писать. own — @имя самой группы: ссылка на неё не нужна."""
    raw, low = add_surrogate(text), text.lower()    # Telegram считает позиции в UTF-16: эмодзи — два знака
    found: dict[str, int] = {}
    for e in entities or []:
        if not isinstance(e, types.MessageEntityTextUrl):
            continue
        url = re.sub(r"^tg://resolve\?domain=(\w+)$", r"https://t.me/\1", e.url)
        m = _USEFUL_LINK.match(url)
        if not m or len(url) > 200 or url in found or _FOOTER.search(raw[e.offset:e.offset + e.length]):
            continue
        name = (m["name"] or "").lower()
        if re.sub(r"^https?://(?:www\.)?|/$", "", url).lower() in low or name and (name == own.lower() or f"@{name}" in low):
            continue                                # эту ссылку в тексте и так видно
        found[url] = e.offset + e.length
    for url, end in sorted(list(found.items())[:MAX_HIDDEN_LINKS], key=lambda x: x[1], reverse=True):
        end = len(raw[:end].rstrip())
        raw = f"{raw[:end]} ({url}){raw[end:]}"
    return del_surrogate(raw)


def with_picture(caption: str, found: str) -> str:
    """Подпись к картинке и текст, который AI прочитал на ней."""
    if not found:
        return caption
    return f"{caption}\n\n{PICTURE_MARK}\n{found}" if caption else f"{PICTURE_MARK}\n{found}"


class ReaderError(Exception):
    """Понятная ошибка для админа (например, «аккаунт не состоит в группе»)."""


class UnavailableReader:
    """Заглушка вместо читателя, если его нельзя запустить (например, файл сессии повреждён).
    Бот при этом продолжает работать: меню, фильтры, админка."""

    available = False
    client = me = None

    def __init__(self, status: str):
        self.status = status
        self.source_ids: set[int] = set()

    async def run(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def alert(self, key: str, text: str) -> None:
        return None

    async def reload_sources(self) -> None:
        return None

    async def sync_all(self, backlog: bool) -> int:
        return 0

    async def resolve(self, link: str):
        raise ReaderError(f"Читатель сейчас недоступен: {self.status}")

    async def my_groups(self, limit: int = 300):
        raise ReaderError(f"Читатель сейчас недоступен: {self.status}")

    async def describe(self, username: str) -> dict:
        raise ReaderError(f"Читатель сейчас недоступен: {self.status}")

    async def join(self, username: str):
        raise ReaderError(f"Читатель сейчас недоступен: {self.status}")


@dataclass
class ChatInfo:
    chat_id: int
    title: str
    username: str | None


class Reader:
    def __init__(self, settings: Settings, db: Database, service: VacancyService,
                 client: TelegramClient | None = None):
        self.settings = settings
        self.db = db
        self.service = service
        self.client = client or TelegramClient(
            str(settings.session_path), settings.api_id, settings.api_hash,
            flood_sleep_threshold=120,   # короткие FloodWait Telethon переждёт сам
            connection_retries=None,     # переподключаться бесконечно (пропал интернет)
            retry_delay=10,
            auto_reconnect=True,
            device_model="job-bot reader",
        )
        self.source_ids: set[int] = set()
        self.available = False
        self.status = "ещё не запущен"
        self.me: types.User | None = None      # чей это аккаунт (от его имени уходят отклики)
        self._alerts: dict[str, float] = {}
        self._sync_lock = asyncio.Lock()
        self._no_text: dict[tuple[int, int], bool] = {}       # картинки, на которых нет вакансии
        self._postponed: dict[tuple[int, int], int] = {}      # картинки, которые пока нечем прочитать → их время
        self._postponed_loaded = False
        self._albums: dict[int, bool] = {}     # альбомы, где вакансия уже описана в подписи к одной из картинок
        self._fails: dict[int, int] = {}       # сколько проверок подряд группа не читается
        self._lost: set[int] = set()           # группы без доступа, о которых в логе уже написано
        self.client.add_event_handler(self._on_new, events.NewMessage())
        self.client.add_event_handler(self._on_edit, events.MessageEdited())

    # ---------- уведомления админу (не чаще раза в час на одну тему) ----------
    def alert(self, key: str, text: str) -> None:
        t = time.monotonic()
        if t - self._alerts.get(key, -1e9) < 3600:
            return
        self._alerts[key] = t
        self.service.notify_admin(text)

    async def reload_sources(self) -> None:
        self.source_ids = {s.chat_id for s in await self.db.list_sources()}

    # ---------- события в реальном времени ----------
    def _to_incoming(self, msg) -> Incoming:
        own = getattr(getattr(msg, "chat", None), "username", None) or ""
        return Incoming(msg.chat_id, msg.id, int(msg.date.timestamp()),
                        with_links(msg.message or "", getattr(msg, "entities", None), own))

    def _cutoff(self) -> datetime:
        """Что старше, то уже не новость."""
        return datetime.now(timezone.utc) - timedelta(days=self.settings.lookback_days)

    # ---------- картинки, которые пока нечем прочитать ----------
    def _postpone(self, msg) -> None:
        """Gemini на паузе: прочитаем картинку позже, а не потеряем вакансию."""
        if not self.service.ai_on or not self.service.ai.llm.has_vision():
            return
        self._postponed[(msg.chat_id, msg.id)] = int(msg.date.timestamp())
        while len(self._postponed) > OCR_POSTPONED:
            del self._postponed[next(iter(self._postponed))]

    async def _save_postponed(self) -> None:
        """Список переживает перезапуск бота."""
        await self.db.kv_set(POSTPONED_KEY, json.dumps([[*key, at] for key, at in self._postponed.items()]))

    async def _load_postponed(self) -> None:
        if self._postponed_loaded:
            return
        self._postponed_loaded = True
        with contextlib.suppress(ValueError, TypeError):
            for chat_id, message_id, at in json.loads(await self.db.kv_get(POSTPONED_KEY, "[]")):
                self._postponed.setdefault((chat_id, message_id), at)

    async def _read_postponed(self, fresh: list[StoredMessage]) -> None:
        """Читает отложенные картинки, когда лимит восстановился. Новые вакансии складывает в fresh."""
        await self._load_postponed()
        cutoff = self._cutoff().timestamp()
        for key in list(self._postponed)[:OCR_RETRY_PER_SYNC]:
            if not self.service.vision_ready():
                break
            chat_id, message_id = key
            at = self._postponed.pop(key)
            stored = await self.db.get_message(chat_id, message_id)
            if at >= cutoff and chat_id in self.source_ids and not (stored and PICTURE_MARK in stored.text):
                try:
                    # берём сообщение заново: ссылка на файл в старом через несколько часов перестаёт работать
                    msg = await self.client.get_messages(await self._entity(chat_id), ids=message_id)
                    m = await self.service.ingest(await self._incoming(msg, again=True)) if msg else None
                    if m:
                        fresh.append(m)
                except FloodWaitError:
                    self._postponed[key] = at          # дело не в картинке: попробуем в следующий раз
                    break
                except FATAL_AUTH + (ConnectionError,):
                    self._postponed[key] = at
                    raise
                except Exception as e:
                    log.warning("Отложенная картинка не прочиталась: %s", type(e).__name__)
            await self._save_postponed()

    async def _incoming(self, msg, again: bool = False) -> Incoming:
        """Как _to_incoming, но вакансии-картинки (баннер без текста) прогоняет через распознавание текста."""
        inc = self._to_incoming(msg)
        key = (inc.chat_id, inc.message_id)
        album = getattr(msg, "grouped_id", None)
        if album and len(inc.text) >= OCR_MAX_CAPTION:
            self._albums[album] = True
            if len(self._albums) > OCR_REMEMBER:
                del self._albums[next(iter(self._albums))]
        if not getattr(msg, "photo", None) or len(inc.text) >= OCR_MAX_CAPTION or key in self._no_text or \
                album in self._albums:
            return inc
        stored = None if again else await self.db.get_message(inc.chat_id, inc.message_id)
        if stored is not None:      # уже распознавали — второй раз не тратим лимит, но подпись могли изменить
            inc.text = with_picture(inc.text, picture(stored.text).strip())
            return inc
        if not self.service.vision_ready():
            self._postpone(msg)
            await self._save_postponed()
            return inc
        try:
            data = await self.client.download_media(msg, file=bytes)
        except Exception as e:
            log.warning("Не удалось скачать картинку: %s", type(e).__name__)
            if not again:                    # ещё одна попытка — при следующей проверке групп
                self._postpone(msg)
                await self._save_postponed()
            return inc
        if not data or len(data) > OCR_MAX_BYTES:
            return inc
        found = (await self.service.read_image(data, inc.text)).strip()
        if len(found) < 20:
            if not found and not self.service.vision_ready():
                self._postpone(msg)          # лимит кончился как раз на этой картинке
                await self._save_postponed()
            else:
                self._no_text[key] = True    # просто картинка: больше её не читаем
                if len(self._no_text) > OCR_REMEMBER:
                    del self._no_text[next(iter(self._no_text))]
            return inc
        inc.text = with_picture(inc.text, found)
        return inc

    async def _collect(self, msg) -> None:
        """Запоминает публичные группы, на которые ссылается сообщение или откуда оно переслано."""
        try:
            fwd = getattr(msg, "forward", None)
            chat = getattr(fwd, "chat", None) if fwd else None
            fname = getattr(chat, "username", None) if isinstance(chat, types.Channel) else None
            if fname:
                await self.db.note_candidate(fname, forwarded=True)
            urls = [e.url for e in (getattr(msg, "entities", None) or [])
                    if isinstance(e, types.MessageEntityTextUrl)]
            for name in candidate_names(msg.message or "", urls) - {(fname or "").lower()}:
                await self.db.note_candidate(name)
        except Exception:
            log.debug("Не удалось разобрать ссылки сообщения", exc_info=True)

    async def _on_new(self, event) -> None:
        if event.chat_id not in self.source_ids or event.message.action:
            return
        await self._handle(event)

    async def _on_edit(self, event) -> None:
        """Текст изменился — возможно, теперь вакансия подходит кому-то ещё. Telegram присылает «правку» и когда под
        сообщением просто поставили реакцию, даже если вакансии уже месяц: старое не рассылаем."""
        if event.chat_id not in self.source_ids or event.message.action:
            return
        old = event.message.date < self._cutoff()
        if old and await self.db.get_message(event.chat_id, event.message.id) is None:
            return
        await self._handle(event, send=not old)

    async def _handle(self, event, send: bool = True) -> None:
        try:
            m = await self.service.ingest(await self._incoming(event.message))
            if m:
                await (self.service.deliver([m]) if send else self.service.skip(m))
        except Exception as e:
            log.exception("Ошибка при обработке сообщения")
            try:
                src = await self.db.get_source(event.chat_id)
            except Exception:
                src = None
            self._bad_message(src.title if src else str(event.chat_id), e)

    def _bad_message(self, title: str, e: Exception) -> None:
        self.alert("handler", f"Ошибка при обработке сообщения из «{title}»: {type(e).__name__}: {str(e)[:200]}. "
                              "Остальные сообщения обрабатываются как обычно.")

    # ---------- подтягивание пропущенного ----------
    async def _entity(self, chat_id: int):
        try:
            return await self.client.get_entity(chat_id)
        except ValueError:
            # В кэше сессии нет этой группы — обновим список диалогов один раз
            await self.client.get_dialogs()
            return await self.client.get_entity(chat_id)

    async def fetch_missed(self, chat_id: int, last_id: int) -> list:
        """Сообщения новее last_id, но не старше LOOKBACK_DAYS дней (от старых к новым)."""
        cutoff = self._cutoff()
        entity = await self._entity(chat_id)
        out = []
        # Идём от новых к старым и останавливаемся на границе — так не читаем лишнюю историю.
        async for msg in self.client.iter_messages(entity, min_id=last_id, wait_time=HISTORY_WAIT,
                                                   limit=MAX_HISTORY_PER_GROUP):
            if msg.date < cutoff:
                break
            if not msg.action:
                out.append(msg)
        out.reverse()
        return out

    async def sync_all(self, backlog: bool) -> int:
        """Проходит по всем группам-источникам и забирает то, что пропустили. Связь оборвалась посередине — то, что
        уже собрали, всё равно рассылаем."""
        async with self._sync_lock:
            await self.reload_sources()
            fresh: list[StoredMessage] = []
            broken: Exception | None = None
            try:
                await self._read_postponed(fresh)
                for src in await self.db.list_sources():
                    if not await self._sync_group(src, fresh):
                        break
                    await asyncio.sleep(PAUSE_BETWEEN_GROUPS)
            except Exception as e:
                broken = e
            fresh.sort(key=lambda m: m.date)
            sent = await self.service.deliver(fresh, backlog=backlog)
            if fresh:
                log.info("Подтянуто сообщений: %s, поставлено в отправку вакансий: %s", len(fresh), sent)
            if broken:
                raise broken
            return sent

    async def _sync_group(self, src: Source, fresh: list[StoredMessage]) -> bool:
        """Читает одну группу, новое складывает в fresh. Её ошибка не мешает остальным группам.
        False — Telegram просит долгую паузу: обход пора закончить."""
        for _ in range(2):
            try:
                msgs = await self.fetch_missed(src.chat_id, src.last_message_id)
                break
            except FloodWaitError as e:
                log.warning("FloodWait %s с при чтении «%s»", e.seconds, src.title)
                if e.seconds > LONG_FLOOD:
                    return False
                await asyncio.sleep(e.seconds + 1)
            except FATAL_AUTH + (ConnectionError,):
                raise
            except LOST_ACCESS + (ValueError,) as e:
                # «Request was unsuccessful» — так Telethon говорит о сбое на стороне Telegram, а не о потере доступа
                if isinstance(e, ValueError) and "unsuccessful" in str(e):
                    await self._group_failed(src, e)
                    return True
                err = "нет доступа к группе (аккаунт удалён из группы или группа закрыта)"
                if src.chat_id not in self._lost:       # в лог — один раз, а не каждые 5 минут
                    self._lost.add(src.chat_id)
                    log.warning("«%s»: %s (%s)", src.title, err, type(e).__name__)
                if src.last_error != err:
                    await self.db.set_source_error(src.chat_id, err)
                    self.service.notify_admin(f"Читатель потерял доступ к группе «{src.title}»: {err}")
                return True
            except Exception as e:
                await self._group_failed(src, e)
                return True
        else:
            return True                 # дважды попросили подождать — вернёмся к группе при следующей проверке
        self._fails.pop(src.chat_id, None)
        self._lost.discard(src.chat_id)
        if src.last_error:
            await self.db.set_source_error(src.chat_id, None)
        for msg in msgs:
            try:
                await self._collect(msg)
                m = await self.service.ingest(await self._incoming(msg))
                if m:
                    fresh.append(m)
            except Exception as e:      # одно сообщение не обработалось — остальные из-за него не ждут
                log.exception("Ошибка при обработке сообщения из «%s»", src.title)
                self._bad_message(src.title, e)
            # Отметку «прочитано до этого места» двигает только проверка групп: если событие о сообщении потерялось,
            # а следующее пришло, проверка всё равно найдёт пропущенное
            await self.db.update_source_progress(src.chat_id, msg.id)
        return True

    async def _group_failed(self, src: Source, e: Exception) -> None:
        """Разовый сбой — попробуем через 5 минут. Не читается несколько раз подряд — показываем админу."""
        log.warning("«%s» сейчас не читается: %s: %s", src.title, type(e).__name__, str(e)[:200])
        self._fails[src.chat_id] = self._fails.get(src.chat_id, 0) + 1
        if self._fails[src.chat_id] >= FAILS_TO_REPORT:
            await self.db.set_source_error(src.chat_id, f"не читается, пробую каждые 5 минут ({type(e).__name__})")

    # ---------- главный цикл ----------
    async def run(self) -> None:
        """Подключается, подтягивает пропущенное и слушает новые сообщения. Переподключается при сбоях."""
        first = True
        delay = 10
        while True:
            try:
                if not self.client.is_connected():
                    await self.client.connect()
                if not await self.client.is_user_authorized():
                    self.status = "не выполнен вход — запустите login.bat"
                    log.error("Читатель: вход в Telegram не выполнен. Запустите login.bat и перезапустите бота.")
                    self.service.notify_admin(
                        "Читатель не может войти в Telegram. Остановите бота, запустите login.bat, "
                        "введите номер и код в окне терминала, затем снова запустите start.bat.")
                    await self.client.disconnect()
                    return
                me = self.me = await self.client.get_me()
                log.info("Читатель вошёл в Telegram (id %s)", me.id)
                self.available = True
                self.status = "работает"
                await self.sync_all(backlog=first)
                first = False
                delay = 10
                while True:
                    await asyncio.sleep(SYNC_INTERVAL)
                    if not self.client.is_connected():
                        break
                    await self.sync_all(backlog=False)
            except asyncio.CancelledError:
                raise
            except FATAL_AUTH as e:
                self.available = False
                self.status = "сессия недействительна — нужен повторный вход (login.bat)"
                log.error("Сессия Telegram недействительна: %s", type(e).__name__)
                self.service.notify_admin(
                    "Сессия Telegram читателя стала недействительной (возможно, её завершили в настройках "
                    "Telegram или она используется на двух компьютерах сразу). Запустите login.bat заново.")
                return
            except Exception as e:
                self.available = False
                self.status = f"сбой, переподключение через {delay} с"
                log.exception("Сбой читателя, переподключусь через %s с", delay)
                self.alert("reader-crash", f"Сбой читателя: {type(e).__name__}. Пробую переподключиться.")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 600)

    async def stop(self) -> None:
        if self.client.is_connected():
            await self.client.disconnect()

    # ---------- для команд админа ----------
    def _require(self) -> None:
        if not self.available:
            raise ReaderError(f"Читатель сейчас недоступен: {self.status}")

    async def resolve(self, link: str) -> ChatInfo:
        """Находит группу по ссылке, @username или ID. Сам в группу НЕ вступает."""
        self._require()
        link = link.strip()
        try:
            if m := re.search(r"(?:t\.me/\+|t\.me/joinchat/)([\w-]+)", link):
                inv = await self.client(functions.messages.CheckChatInviteRequest(m.group(1)))
                if not isinstance(inv, types.ChatInviteAlready):
                    raise ReaderError("Ваш аккаунт не состоит в этой группе. Вступите в неё вручную "
                                      "с телефона, затем добавьте снова.")
                entity = inv.chat
            elif m := re.search(r"t\.me/c/(\d+)", link):
                entity = await self._entity(int("-100" + m.group(1)))
            elif re.fullmatch(r"-?\d+", link):
                entity = await self._entity(int(link))
            else:
                name = re.sub(r"^(https?://)?(www\.)?(t\.me/|telegram\.me/)?@?", "", link).split("/")[0]
                if not re.fullmatch(r"\w{4,}", name):
                    raise ReaderError("Не понимаю ссылку. Пример: @jobs_kz или https://t.me/jobs_kz")
                entity = await self.client.get_entity(name)
        except (UsernameNotOccupiedError, UsernameInvalidError):
            raise ReaderError("Группа с таким именем не найдена") from None
        except (InviteHashExpiredError, InviteHashInvalidError):
            raise ReaderError("Ссылка-приглашение недействительна или устарела") from None
        except LOST_ACCESS + (ValueError,):
            raise ReaderError("Нет доступа: ваш аккаунт не состоит в этой группе") from None
        except FloodWaitError as e:
            raise ReaderError(f"Telegram просит подождать {e.seconds} с. Попробуйте позже.") from None

        if isinstance(entity, types.User):
            raise ReaderError("Это личный аккаунт, а не группа. Личные чаты бот не читает.")
        if getattr(entity, "left", False):
            raise ReaderError("Ваш аккаунт не состоит в этой группе. Вступите в неё вручную, затем добавьте снова.")
        return ChatInfo(utils.get_peer_id(entity), getattr(entity, "title", "") or str(entity.id),
                        getattr(entity, "username", None))

    async def describe(self, username: str) -> dict:
        """Что это за @имя: канал, группа, человек или бот; название и число участников."""
        self._require()
        try:
            entity = await self.client.get_entity(username)
        except (UsernameNotOccupiedError, UsernameInvalidError, ValueError):
            return {"kind": "none", "title": "", "members": 0}
        except FloodWaitError as e:
            raise ReaderError(f"Telegram просит подождать {e.seconds} с. Попробуйте позже.") from None
        if isinstance(entity, types.User):
            return {"kind": "bot" if entity.bot else "user", "title": "", "members": 0}
        kind = "group" if getattr(entity, "megagroup", False) else "channel"
        members = getattr(entity, "participants_count", None) or 0
        if not members and isinstance(entity, types.Channel):
            with contextlib.suppress(Exception):
                full = await self.client(functions.channels.GetFullChannelRequest(entity))
                members = full.full_chat.participants_count or 0
        joined = not getattr(entity, "left", True)
        return {"kind": kind, "title": getattr(entity, "title", "") or username, "members": members,
                "joined": joined, "chat_id": utils.get_peer_id(entity)}

    async def join(self, username: str) -> ChatInfo:
        """Вступает в публичную группу/канал (только по нажатию админа) и возвращает её данные."""
        self._require()
        try:
            entity = await self.client.get_entity(username)
            if isinstance(entity, types.User):
                raise ReaderError("Это личный аккаунт, а не группа.")
            if getattr(entity, "left", True):
                await self.client(functions.channels.JoinChannelRequest(entity))
        except (UsernameNotOccupiedError, UsernameInvalidError, ValueError):
            raise ReaderError("Группа с таким именем не найдена") from None
        except FloodWaitError as e:
            raise ReaderError(f"Telegram просит подождать {e.seconds // 60 + 1} мин. Попробуйте позже.") from None
        except LOST_ACCESS:
            raise ReaderError("В эту группу нельзя вступить (закрыта или по заявке)") from None
        return ChatInfo(utils.get_peer_id(entity), getattr(entity, "title", "") or username,
                        getattr(entity, "username", None))

    async def my_groups(self, limit: int = 300) -> list[ChatInfo]:
        """Группы и каналы, в которых состоит ваш аккаунт (только список, без чтения сообщений)."""
        self._require()
        out = []
        async for d in self.client.iter_dialogs(limit=limit):
            if d.is_group or d.is_channel:
                out.append(ChatInfo(d.id, d.name or str(d.id), getattr(d.entity, "username", None)))
        return out
