import asyncio

import pytest

from jobbot.db import Database
from jobbot.sender import Outgoing, Sender
from jobbot.service import VacancyService


class FakeOutbox:
    """Вместо настоящей отправки в Telegram складывает сообщения в список."""

    def __init__(self):
        self.items: list[Outgoing] = []

    async def send(self, item: Outgoing) -> None:
        self.items.append(item)

    def to(self, chat_id: int) -> list[Outgoing]:
        return [i for i in self.items if i.chat_id == chat_id]


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "test.db")
    await d.connect()
    yield d
    await d.close()


@pytest.fixture
async def outbox():
    return FakeOutbox()


@pytest.fixture
async def sender(outbox):
    s = Sender(outbox.send, global_interval=0, per_chat_interval=0)
    task = asyncio.create_task(s.run())
    yield s
    task.cancel()


@pytest.fixture
async def service(db, sender):
    return VacancyService(db, sender, admin_id=1, lookback_days=3, max_backlog=5)
