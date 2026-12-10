"""Тихие часы, утренняя пачка, дайджест, «Откликнулся», вакансии с картинок."""
from types import SimpleNamespace
from datetime import datetime, timezone

from jobbot.db import now
from jobbot.filters import INCLUDE
from jobbot.service import Incoming, VacancyService

GROUP = -1001111111111
USER = 100
DAY = 1_765_000_000 - 1_765_000_000 % 86400   # полночь UTC


def at(local_hour: int):
    """Часы, показывающие нужный час по Астане (UTC+5)."""
    return lambda: DAY + 86400 * 10 + (local_hour - 5) % 24 * 3600


async def setup(db, profile=False):
    await db.add_source(GROUP, "Jobs KZ", "jobs_kz")
    await db.add_user(USER, "Аня")
    await db.add_words(USER, INCLUDE, ["soc"])
    if profile:
        await db.set_profile(USER, "Junior SOC в Астане")


async def push(svc, msg_id, text):
    m = await svc.ingest(Incoming(GROUP, msg_id, now(), text))
    if m:
        await svc.deliver([m])
    await svc.sender.join()
    return m


def make(db, sender, hour, ai=None):
    return VacancyService(db, sender, admin_id=1, ai=ai, tz_offset=5, quiet_start=0, quiet_end=8, clock=at(hour))


async def test_quiet_hours_hold_until_morning(db, sender, outbox):
    await setup(db)
    night = make(db, sender, 3)
    assert night.is_quiet_now()
    await push(night, 1, "SOC аналитик, Астана")
    await push(night, 2, "Ещё SOC вакансия, офис")
    assert outbox.to(USER) == []                       # ночью ничего не пришло
    await push(night, 1, "SOC аналитик, Астана")       # повтор не дублируется
    morning = make(db, sender, 8)
    assert not morning.is_quiet_now()
    assert await morning.flush_pending() == 2
    await sender.join()
    texts = [i.text for i in outbox.to(USER)]
    assert "Доброе утро" in texts[0] and "2 вакансии" in texts[0] and len(texts) == 3
    assert await morning.flush_pending() == 0          # второй раз не шлёт


async def test_quiet_off_for_user_sends_at_night(db, sender, outbox):
    await setup(db)
    await db.set_flag(USER, "quiet", False)
    await push(make(db, sender, 2), 1, "SOC аналитик")
    assert len(outbox.to(USER)) == 1


async def test_quiet_window_over_midnight():
    svc = VacancyService(None, None, 1, quiet_start=23, quiet_end=7, clock=at(23))
    assert svc.is_quiet_now()
    svc.clock = at(12)
    assert not svc.is_quiet_now()
    svc.clock = at(6)
    assert svc.is_quiet_now()


async def test_digest_top5(db, sender, outbox, fake_ai):
    await setup(db, profile=True)
    svc = make(db, sender, 12, ai=fake_ai)
    svc.clock = now                                      # дайджест смотрит «последние сутки» по реальному времени
    svc.quiet_end = 0
    await push(svc, 1, "Junior SOC аналитик в Астане, писать @hr")
    outbox.items.clear()
    assert await svc.send_digest(USER)
    await sender.join()
    text = outbox.to(USER)[0].text
    assert "Топ-5" in text and "8/10" in text and "t.me/jobs_kz/1" in text


async def test_applied_list(db, sender, outbox, service):
    await setup(db)
    await push(service, 5, "SOC аналитик в банк")
    assert await db.toggle_applied(USER, GROUP, 5) is True
    assert await service.send_applied(USER) == 1
    await sender.join()
    assert "Мои отклики" in outbox.items[-1].text and "SOC аналитик в банк" in outbox.items[-1].text
    assert await db.toggle_applied(USER, GROUP, 5) is False
    assert await service.send_applied(USER) == 0


class FakeClient:
    def __init__(self):
        self.downloads = 0

    async def download_media(self, msg, file=bytes):
        self.downloads += 1
        return b"\xff\xd8 fake jpeg"


async def test_image_vacancy_is_read(db, ai_service, outbox):
    from jobbot.reader import Reader
    await setup(db)
    reader = Reader.__new__(Reader)       # без подключения к Telegram
    reader.db, reader.service, reader.client = db, ai_service, FakeClient()
    msg = SimpleNamespace(chat_id=GROUP, id=9, date=datetime.now(timezone.utc), message="Вакансия 👇",
                          photo=object())
    inc = await reader._incoming(msg)
    assert "Текст с картинки" in inc.text and "SOC аналитик" in inc.text
    m = await ai_service.ingest(inc)
    await ai_service.deliver([m])
    await ai_service.sender.join()
    assert "@hr_pic" in outbox.to(USER)[0].text
    again = await reader._incoming(msg)   # повторно картинку не распознаём
    assert reader.client.downloads == 1 and again.text == inc.text

    plain = SimpleNamespace(chat_id=GROUP, id=10, date=msg.date, message="Просто текст", photo=None)
    assert (await reader._incoming(plain)).text == "Просто текст"


async def test_image_daily_limit(db, ai_service):
    ai_service.ocr_daily_limit = 1
    assert await ai_service.read_image(b"x", "")
    assert await ai_service.read_image(b"x", "") == ""


async def test_whats_new_sent_once(db, sender, outbox):
    from jobbot.app import announce_whats_new
    await setup(db)
    settings = SimpleNamespace(admin_id=USER)
    await announce_whats_new(db, sender, settings)
    await announce_whats_new(db, sender, settings)
    await sender.join()
    msgs = outbox.to(USER)
    assert len(msgs) == 1 and "Что нового" in msgs[0].text
    buttons = [b.text for row in msgs[0].markup.keyboard for b in row]
    assert "✅ Мои отклики" in buttons and "🔔 Уведомления" in buttons
