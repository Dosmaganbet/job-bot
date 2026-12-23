"""Поддельный личный аккаунт Telegram: сюда «уходят» отклики. Настоящих сообщений никто не получает.

Отвечает только на то, что нужно для отправки. Любой другой запрос (например, прочитать чат) — ошибка теста:
так видно, что бот не полез в личные переписки."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from telethon import functions, types
from telethon.errors import RandomIdDuplicateError, UsernameNotOccupiedError

ME = 1


@dataclass
class SentByMe:
    to: str              # "me" — «Избранное», иначе @имя
    text: str
    file: str            # имя файла, которое видит получатель
    path: str
    random_id: int


class FakeAccount:
    def __init__(self):
        self.me = types.User(ME, is_self=True, first_name="Владелец", username="owner_tg", access_hash=1)
        self.people: dict[str, object] = {}
        self.needs: dict[int, object] = {}
        self.sent: list[SentByMe] = []
        self.fail: list[Exception] = []           # чем ответит Telegram на следующие отправки
        self.check_fail: list[Exception] = []     # ... и на следующие проверки @имени
        self.fail_after: list[Exception] = []     # ошибки уже ПОСЛЕ доставки
        self.on_send = None                       # вызвать перед самой отправкой
        self.on_delivered = None                  # ... и сразу после доставки
        self.hold: asyncio.Event | None = None    # «зависшая» отправка
        self.checks = 0
        self._ids = set()

    def person(self, name: str, **kw) -> types.User:
        uid = kw.pop("id", 1000 + len(self.people))
        self.people[name.lower()] = types.User(uid, first_name=kw.pop("first_name", "Рекрутер"), username=name, access_hash=7, **kw)
        return self.people[name.lower()]

    def channel(self, name: str) -> None:
        self.people[name.lower()] = types.Channel(5, title=name, photo=types.ChatPhotoEmpty(), date=None, username=name)

    async def get_entity(self, name):
        assert isinstance(name, str), "отклики ищут человека только по @имени"
        self.checks += 1
        if self.check_fail:
            raise self.check_fail.pop(0)
        if name.lower() not in self.people:
            raise UsernameNotOccupiedError(None)
        return self.people[name.lower()]

    async def upload_file(self, path, file_name=None):
        return types.InputFile(1, 1, path, "")

    async def __call__(self, request):
        if isinstance(request, functions.users.GetRequirementsToContactRequest):
            return [self.needs.get(request.id[0].user_id, types.RequirementToContactEmpty())]
        assert isinstance(request, functions.messages.SendMediaRequest), f"лишний запрос: {type(request).__name__}"
        assert request.allow_paid_stars is None, "платить нельзя"
        assert 0 < len(request.message.encode("utf-16-le")) // 2 <= 1024, "подпись к файлу не поместилась"
        if self.on_send:
            await self.on_send(request)
        if self.hold:
            await self.hold.wait()
        if self.fail:
            raise self.fail.pop(0)
        if request.random_id in self._ids:
            raise RandomIdDuplicateError(None)
        self._ids.add(request.random_id)
        to = "me"
        if not isinstance(request.peer, types.InputPeerSelf):
            to = next(n for n, p in self.people.items() if p.id == request.peer.user_id)
        self.sent.append(SentByMe(to, request.message, request.media.attributes[0].file_name, request.media.file.name,
                                  request.random_id))
        if self.on_delivered:
            await self.on_delivered(self.sent[-1])
        if self.fail_after:                       # сообщение дошло, но ответ Telegram до бота — нет
            raise self.fail_after.pop(0)
