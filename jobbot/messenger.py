"""Единственное место, где бот пишет от имени владельца.

Читатель (reader.py) только читает группы. Здесь — тот же вход в Telegram, но всего три действия:
проверить, кому пишем, загрузить файл резюме и отправить одно сообщение «файл + текст».
Когда и что отправлять, решает outreach.py. Чужие сообщения и личные чаты здесь не читаются.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from telethon import functions, types
from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    ChatWriteForbiddenError,
    FloodError,
    FloodPremiumWaitError,
    FloodWaitError,
    FrozenMethodInvalidError,
    InputUserDeactivatedError,
    PeerFloodError,
    PeerIdInvalidError,
    PremiumAccountRequiredError,
    RandomIdDuplicateError,
    RPCError,
    SessionRevokedError,
    UserBannedInChannelError,
    UserDeactivatedBanError,
    UserDeactivatedError,
    UserIsBlockedError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    UserPrivacyRestrictedError,
    UserRestrictedError,
    YouBlockedUserError,
)

log = logging.getLogger(__name__)


class Refused(Exception):
    """Этому человеку написать нельзя: пропускаем только его. Сообщение точно не ушло."""


class Restricted(Exception):
    """Telegram ограничил сам аккаунт: останавливаем все отклики. Сообщение точно не ушло."""


class Busy(Exception):
    """Telegram просит подождать. Сообщение точно не ушло."""

    def __init__(self, seconds: int):
        super().__init__(f"подождать {seconds} с")
        self.seconds = max(1, int(seconds))


@dataclass
class Person:
    id: int
    name: str
    peer: object        # адрес для Telegram


# Ограничен весь аккаунт (или вход недействителен): продолжать опасно
_ACCOUNT = (PeerFloodError, UserRestrictedError, FrozenMethodInvalidError, UserBannedInChannelError,
            UserDeactivatedError, UserDeactivatedBanError, AuthKeyUnregisteredError, AuthKeyDuplicatedError,
            SessionRevokedError)
# Не подходит только этот получатель
_PERSON = {
    UserPrivacyRestrictedError: "личка закрыта настройками приватности",
    PremiumAccountRequiredError: "принимает сообщения только от пользователей Telegram Premium",
    UserIsBlockedError: "этот человек вас заблокировал",
    YouBlockedUserError: "вы сами заблокировали этого человека",
    InputUserDeactivatedError: "аккаунт удалён",
    PeerIdInvalidError: "Telegram не даёт написать этому аккаунту",
    ChatWriteForbiddenError: "этому аккаунту нельзя писать",
}
NO_SUCH_NAME = "такого @имени в Telegram нет"
IS_CHANNEL, IS_BOT = "это канал или группа, а не человек", "это бот, а не человек"
PREMIUM_ONLY = "принимает сообщения только от пользователей Telegram Premium"


def explain(e: Exception) -> Exception | None:
    """Переводит ответ Telegram в решение: пропустить человека, подождать или остановить всё.
    None — Telegram ничего определённого не сказал (обрыв связи, сбой сервера)."""
    if isinstance(e, (FloodWaitError, FloodPremiumWaitError)):
        return Busy(e.seconds)
    if isinstance(e, _ACCOUNT):
        return Restricted(type(e).__name__)
    for kind, why in _PERSON.items():
        if isinstance(e, kind):
            return Refused(why)
    if not isinstance(e, RPCError):
        return None
    known = type(e).__module__.endswith("rpcerrorlist")        # у известных ошибок говорящее имя, у прочих — текст
    what = type(e).__name__ if known else str(getattr(e, "message", "") or e).upper()
    if "ALLOW_PAYMENT_REQUIRED" in what:
        return Refused("за сообщения просит звёзды, платить я не буду")
    if "PREMIUM_REQUIRED" in what:
        return Refused(PREMIUM_ONLY)
    if isinstance(e, FloodError) or any(w in what for w in ("FROZEN", "PEER_FLOOD", "USER_RESTRICTED", "SPAM")):
        return Restricted(what[:60])
    if 400 <= abs(int(getattr(e, "code", 0) or 0)) < 500:
        return Refused(f"Telegram не принял сообщение ({what[:60]})")
    return None


class Messenger:
    def __init__(self, reader):
        self.reader = reader

    @property
    def ready(self) -> bool:
        return bool(self.reader.available and getattr(self.reader, "client", None))

    @property
    def me(self):
        """Аккаунт, от имени которого уходят отклики (None — ещё не вошли)."""
        return getattr(self.reader, "me", None)

    @property
    def client(self):
        return self.reader.client

    async def check(self, username: str) -> Person:
        """Проверяет, что @имя — живой человек, которому можно написать бесплатно."""
        try:
            who = await self.client.get_entity(username)
        except (UsernameNotOccupiedError, UsernameInvalidError):
            raise Refused(NO_SUCH_NAME) from None
        except ValueError as e:
            if "unsuccessful" in str(e):         # Telegram не ответил после нескольких попыток — это сбой, а не «нет»
                raise
            raise Refused(NO_SUCH_NAME) from None
        except Exception as e:
            raise (explain(e) or e) from None
        if not isinstance(who, types.User):
            raise Refused(IS_CHANNEL)
        if who.is_self or (self.me and who.id == self.me.id):
            raise Refused("это ваш собственный аккаунт")
        if who.bot:
            raise Refused(IS_BOT)
        if who.deleted:
            raise Refused("аккаунт удалён")
        if who.scam or who.fake:
            raise Refused("Telegram пометил этот аккаунт как мошеннический")
        peer = types.InputPeerUser(who.id, who.access_hash or 0)
        await self._check_free(who)
        name = " ".join(x for x in (who.first_name, who.last_name) if x) or f"@{username}"
        return Person(who.id, name, peer)

    async def _check_free(self, who: types.User) -> None:
        """Платные сообщения и «только Premium» видно заранее, без отправки."""
        try:
            needs = await self.client(functions.users.GetRequirementsToContactRequest(
                [types.InputUser(who.id, who.access_hash or 0)]))
        except Exception as e:
            why = explain(e)
            if isinstance(why, (Busy, Restricted)):
                raise why from None
            log.info("Не удалось заранее узнать условия переписки (%s): ответ даст сама отправка", type(e).__name__)
            return
        for need in needs or []:
            if isinstance(need, types.RequirementToContactPaidMessages):
                raise Refused(f"за сообщение просит звёзды ({need.stars_amount}), платить я не буду")
            if isinstance(need, types.RequirementToContactPremium):
                raise Refused(PREMIUM_ONLY)

    async def upload(self, path: Path, name: str):
        """Загружает файл на серверы Telegram. Получатель пока ничего не видит."""
        try:
            return await self.client.upload_file(str(path), file_name=name)
        except Exception as e:
            raise (explain(e) or e) from None

    async def send(self, person: Person | None, file, name: str, text: str, random_id: int) -> None:
        """Отправляет файл и текст одним сообщением. person=None — себе в «Избранное».

        Refused, Restricted и Busy означают, что сообщение точно не ушло. Любая другая ошибка — что это неизвестно.
        Оплату (allow_paid_stars) не передаём никогда: платное сообщение Telegram просто отклонит."""
        media = types.InputMediaUploadedDocument(
            file=file, mime_type="application/pdf", attributes=[types.DocumentAttributeFilename(name)],
            force_file=True)
        peer = person.peer if person else types.InputPeerSelf()
        try:
            await self.client(functions.messages.SendMediaRequest(peer=peer, media=media, message=text,
                                                                  random_id=random_id))
        except RandomIdDuplicateError:
            log.info("Это сообщение Telegram уже принял раньше — второй раз не отправляю")
        except Exception as e:
            raise (explain(e) or e) from None
