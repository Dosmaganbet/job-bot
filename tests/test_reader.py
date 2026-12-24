"""Проверка читателя на поддельном клиенте Telegram (настоящий Telegram не нужен)."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from telethon.errors import ChannelPrivateError

from jobbot.config import Settings
from jobbot.filters import INCLUDE
from jobbot.reader import Reader

GROUP = -1001111111111
LOST = -1003333333333
USER = 100
ADMIN = 1


@dataclass
class FakeMsg:
    id: int
    date: datetime
    message: str
    chat_id: int = GROUP
    action: object = None


class FakeClient:
    def __init__(self):
        self.history: dict[int, list[FakeMsg]] = {}
        self.denied: set[int] = set()
        self.history_requests = 0

    def add_event_handler(self, *a, **kw):
        pass

    async def get_entity(self, chat_id):
        if chat_id in self.denied:
            raise ChannelPrivateError(request=None)
        return chat_id

    async def get_dialogs(self):
        return []

    async def get_messages(self, entity, ids):
        return next((m for m in self.history.get(entity, []) if m.id == ids), None)

    async def iter_messages(self, entity, min_id=0, wait_time=None, limit=None):
        self.history_requests += 1
        for m in sorted(self.history.get(entity, []), key=lambda m: -m.id):   # от новых к старым
            if m.id > min_id:
                yield m


@dataclass
class FakeEvent:
    chat_id: int
    message: FakeMsg


def ago(**kw):
    return datetime.now(timezone.utc) - timedelta(**kw)


async def make_reader(db, service, tmp_path):
    settings = Settings(bot_token="x", api_id=1, api_hash="h", admin_id=ADMIN, lookback_days=3,
                        data_dir=tmp_path, log_dir=tmp_path)
    client = FakeClient()
    reader = Reader(settings, db, service, client=client)
    await db.add_source(GROUP, "Jobs KZ", "jobs_kz")
    await db.add_user(USER, "Аня")
    await db.add_words(USER, INCLUDE, ["soc"])
    return reader, client


async def test_first_sync_takes_only_lookback_days(db, service, outbox, tmp_path, monkeypatch):
    monkeypatch.setattr("jobbot.reader.PAUSE_BETWEEN_GROUPS", 0)
    reader, client = await make_reader(db, service, tmp_path)
    client.history[GROUP] = [
        FakeMsg(1, ago(days=5), "SOC старая вакансия"),
        FakeMsg(2, ago(days=2), "SOC вакансия 2"),
        FakeMsg(3, ago(days=1), "Бухгалтер"),
        FakeMsg(4, ago(hours=1), "SOC вакансия 4"),
    ]
    await reader.sync_all(backlog=True)
    await service.sender.join()
    texts = [i.text for i in outbox.to(USER)]
    assert len(texts) == 2
    assert "вакансия 2" in texts[0] and "вакансия 4" in texts[1]   # по порядку, от старых к новым
    assert (await db.get_source(GROUP)).last_message_id == 4


async def test_next_sync_takes_only_new(db, service, outbox, tmp_path, monkeypatch):
    monkeypatch.setattr("jobbot.reader.PAUSE_BETWEEN_GROUPS", 0)
    reader, client = await make_reader(db, service, tmp_path)
    client.history[GROUP] = [FakeMsg(1, ago(hours=2), "SOC один")]
    await reader.sync_all(backlog=True)
    client.history[GROUP].append(FakeMsg(2, ago(minutes=1), "SOC два"))
    await reader.sync_all(backlog=False)
    await service.sender.join()
    assert len(outbox.to(USER)) == 2


async def test_lost_access_notifies_admin_once(db, service, outbox, tmp_path, monkeypatch):
    monkeypatch.setattr("jobbot.reader.PAUSE_BETWEEN_GROUPS", 0)
    reader, client = await make_reader(db, service, tmp_path)
    await db.add_source(LOST, "Закрытая", None)
    client.denied.add(LOST)
    await reader.sync_all(backlog=True)
    await reader.sync_all(backlog=False)
    await service.sender.join()
    alerts = outbox.to(ADMIN)
    assert len(alerts) == 1 and "потерял доступ" in alerts[0].text
    assert (await db.get_source(LOST)).last_error


async def test_lost_group_is_logged_once(db, service, outbox, tmp_path, monkeypatch, caplog):
    """Раньше одна закрытая группа писала в лог каждые 5 минут, и важное в нём терялось."""
    monkeypatch.setattr("jobbot.reader.PAUSE_BETWEEN_GROUPS", 0)
    reader, client = await make_reader(db, service, tmp_path)
    await db.add_source(LOST, "Закрытая", None)
    client.denied.add(LOST)

    def lines():
        return sum("«Закрытая»: нет доступа" in r.message for r in caplog.records)

    for _ in range(3):
        await reader.sync_all(backlog=False)
    assert lines() == 1
    client.denied.clear()                       # вернули в группу
    await reader.sync_all(backlog=False)
    assert not (await db.get_source(LOST)).last_error
    client.denied.add(LOST)                     # и снова убрали — это уже новость
    await reader.sync_all(backlog=False)
    assert lines() == 2


async def test_live_messages_only_from_sources(db, service, outbox, tmp_path):
    reader, client = await make_reader(db, service, tmp_path)
    await reader.reload_sources()
    await reader._on_new(FakeEvent(555, FakeMsg(1, ago(seconds=1), "SOC из личного чата", chat_id=555)))
    await reader._on_new(FakeEvent(GROUP, FakeMsg(10, ago(seconds=1), "SOC из группы")))
    await service.sender.join()
    assert len(outbox.to(USER)) == 1
    assert await db.recent_messages(0) and all(m.chat_id == GROUP for m in await db.recent_messages(0))


async def test_live_edit(db, service, outbox, tmp_path):
    reader, client = await make_reader(db, service, tmp_path)
    await reader.reload_sources()
    await reader._on_new(FakeEvent(GROUP, FakeMsg(10, ago(seconds=5), "Инженер")))
    await reader._on_edit(FakeEvent(GROUP, FakeMsg(10, ago(seconds=5), "Инженер SOC")))
    await service.sender.join()
    assert len(outbox.to(USER)) == 1


async def test_unavailable_reader_gives_clear_errors():
    import pytest
    from jobbot.reader import ReaderError, UnavailableReader

    r = UnavailableReader("файл сессии повреждён")
    await r.run()
    assert await r.sync_all(backlog=True) == 0
    with pytest.raises(ReaderError, match="повреждён"):
        await r.my_groups()
