"""Вакансии-картинки: лимит Gemini маленький, поэтому каждую картинку читаем один раз и ничего не теряем."""
from dataclasses import dataclass

import pytest

from .test_reader import GROUP, USER, FakeEvent, FakeMsg, ago, make_reader

VACANCY = "SOC аналитик в банк, Астана, 400 000 тенге, писать @hr"


@dataclass
class Picture(FakeMsg):
    photo: bool = True


@pytest.fixture
async def world(db, ai_service, fake_ai, tmp_path, monkeypatch):
    monkeypatch.setattr("jobbot.reader.PAUSE_BETWEEN_GROUPS", 0)
    reader, client = await make_reader(db, ai_service, tmp_path)
    client.downloads = 0

    async def download_media(msg, file=None):
        client.downloads += 1
        return b"jpeg"
    client.download_media = download_media
    fake_ai.reads, fake_ai.picture_text, fake_ai.vision_ok = 0, "", True

    async def read_image(image, caption=""):
        fake_ai.reads += 1
        return fake_ai.picture_text
    monkeypatch.setattr(fake_ai, "read_image", read_image)
    monkeypatch.setattr(ai_service, "vision_ready", lambda: fake_ai.vision_ok and ai_service.ocr_left(), raising=False)
    return reader, client, fake_ai


async def test_picture_without_text_is_read_once(world):
    """Последнее сообщение в группе — мем. Раньше его распознавали заново каждые 5 минут."""
    reader, client, ai = world
    client.history[GROUP] = [Picture(1, ago(hours=1), "")]
    for _ in range(5):
        await reader.sync_all(backlog=False)
    await reader._on_edit(FakeEvent(GROUP, client.history[GROUP][0]))      # изменилось число реакций
    assert ai.reads == 1 and client.downloads == 1


async def test_picture_waits_for_gemini_and_is_not_lost(world, ai_service, outbox):
    """Лимит кончился: картинку читаем позже, даже если за ней уже пришли другие сообщения."""
    reader, client, ai = world
    ai.vision_ok, ai.picture_text = False, VACANCY
    client.history[GROUP] = [Picture(1, ago(hours=1), ""), Picture(2, ago(minutes=50), "Вакансия 👇"),
                             FakeMsg(3, ago(minutes=30), "Просто текст")]
    await reader.sync_all(backlog=False)
    assert ai.reads == 0 and client.downloads == 0 and len(reader._postponed) == 2
    ai.vision_ok = True
    await reader.sync_all(backlog=False)
    await reader.sync_all(backlog=False)
    await ai_service.sender.join()
    assert ai.reads == 2 and not reader._postponed
    assert "аналитик в банк" in outbox.to(USER)[0].text


async def test_live_picture_postponed_when_limit_ends_on_it(world, ai_service):
    reader, client, ai = world
    await reader.reload_sources()

    async def fails(image, caption=""):
        from jobbot.ai import AIUnavailable
        ai.vision_ok = False
        raise AIUnavailable("лимит")
    ai_service.ai.read_image = fails
    await reader._on_new(FakeEvent(GROUP, Picture(5, ago(minutes=1), "")))
    assert list(reader._postponed) == [(GROUP, 5)] and not reader._no_text


async def test_old_postponed_pictures_are_dropped(world):
    reader, client, ai = world
    await reader.reload_sources()
    reader._postpone(Picture(1, ago(days=9), ""))
    await reader.sync_all(backlog=False)
    assert ai.reads == 0 and not reader._postponed


async def test_no_queue_without_gemini(db, service, tmp_path):
    reader, _ = await make_reader(db, service, tmp_path)
    inc = await reader._incoming(Picture(1, ago(hours=1), "Вакансия"))
    assert inc.text == "Вакансия" and not reader._postponed
