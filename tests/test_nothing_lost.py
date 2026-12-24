"""Ни одна вакансия не теряется: сбои, перезапуски, обрывы связи, ошибки Telegram, старые и отложенные вакансии."""
import asyncio
import sqlite3
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter, TelegramServerError
from aiogram.methods import GetMe, GetUpdates, SendMessage, SetMyCommands
from telethon import types
from telethon.errors import ChatAdminRequiredError, FloodWaitError

from jobbot import db as db_module
from jobbot.app import log_work, morning_loop, morning_tick
from jobbot.config import Settings
from jobbot.db import RESEND_AFTER, Database, feed_chat_id, now
from jobbot.feeds import FeedError, parse_feed, read_all
from jobbot.filters import INCLUDE
from jobbot.maintenance import Liveness
from jobbot.reader import with_links
from jobbot.sender import Outgoing, Sender
from jobbot.service import Incoming, VacancyService

from .harness import ADMIN, FRIEND, FakeTelegram, Harness
from .test_images import VACANCY, Picture
from .test_more import rss_bytes
from .test_reader import GROUP, USER, FakeEvent, FakeMsg, ago, make_reader

OTHER = -1002222222222


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr("jobbot.reader.PAUSE_BETWEEN_GROUPS", 0)


async def person(db, uid=USER, words=("soc",)):
    await db.add_source(GROUP, "Jobs KZ", "jobs_kz")
    await db.add_user(uid, "Аня")
    await db.add_words(uid, INCLUDE, list(words))


def inc(i=1, text="SOC аналитик", date=None, chat=GROUP):
    return Incoming(chat, i, date or now(), text)


def broken_sender(error=None):
    """Очередь, из которой ничего не уходит."""
    async def fail(item):
        raise error or TelegramBadRequest(SendMessage(chat_id=1, text="x"), "bad")
    return Sender(fail, global_interval=0, per_chat_interval=0)


async def run_out(s: Sender) -> None:
    task = asyncio.create_task(s.run())
    await asyncio.wait_for(s.join(), 5)
    task.cancel()


# ---------- одно сообщение приходит сразу с двух сторон ----------
async def test_same_message_from_two_places_at_once(db, service):
    """Событие Telegram и плановая проверка приносят одно сообщение одновременно. Раньше вторая запись падала, и админу
    приходило «Ошибка при обработке сообщения»."""
    await person(db)
    for i in range(1, 30):
        got = await asyncio.gather(*(service.ingest(inc(i, f"SOC аналитик {i}")) for _ in range(3)))
        assert len([m for m in got if m]) == 1


# ---------- перезапуск ----------
async def test_restart_before_delivery(db, sender, outbox):
    """Бот прочитал вакансии и упал до рассылки. После запуска они приходят, и только один раз."""
    await person(db)
    before = VacancyService(db, sender, admin_id=ADMIN)
    for i in (1, 2):
        await before.ingest(inc(i, f"SOC аналитик {i}"))
    after = VacancyService(db, sender, admin_id=ADMIN)
    assert await after.resend_unsent() == 2
    assert await after.resend_unsent() == 0
    await sender.join()
    assert len(outbox.to(USER)) == 2


async def test_restart_with_full_queue(db, sender, outbox):
    """Бота остановили, когда вакансия стояла в очереди: в логе «отправлю после запуска» — и это теперь правда."""
    await person(db)
    old = Sender(outbox.send)                                   # очередь не запущена
    svc = VacancyService(db, old, admin_id=ADMIN)
    await svc.deliver([await svc.ingest(inc())])
    assert await old.give_back() == 1
    svc = VacancyService(db, sender, admin_id=ADMIN)
    assert await svc.resend_unsent() == 1                       # сразу, не дожидаясь паузы
    await sender.join()
    assert len(outbox.to(USER)) == 1


async def test_restart_with_full_queue_of_a_pack(db, sender, outbox):
    await person(db)
    old = Sender(outbox.send)
    svc = VacancyService(db, old, admin_id=ADMIN)
    await svc.deliver([await svc.ingest(inc(i, f"SOC номер {i}")) for i in range(1, 6)])
    assert await old.give_back() == 1
    svc = VacancyService(db, sender, admin_id=ADMIN)
    assert await svc.resend_unsent() == 5
    await sender.join()
    assert "нашлось 5 вакансий" in outbox.to(USER)[0].text


async def test_others_do_not_get_it_twice(db, sender, outbox):
    """Одному вакансия не дошла — повтор приходит только ему."""
    await person(db)
    await person(db, FRIEND)
    svc = VacancyService(db, sender, admin_id=ADMIN)
    m = await svc.ingest(inc())
    await svc.deliver([m])
    await sender.join()
    await svc._not_sent(FRIEND, [m])
    svc._started = False
    assert await svc.resend_unsent() == 1
    await sender.join()
    assert len(outbox.to(USER)) == 1 and len(outbox.to(FRIEND)) == 2


# ---------- не отправилось ----------
async def test_not_sent_is_tried_again_but_not_forever(db, monkeypatch):
    """Telegram отклоняет сообщение: повторяем всё реже и в конце концов сдаёмся."""
    await person(db)
    clock = [now()]
    monkeypatch.setattr(db_module, "now", lambda: clock[0])
    monkeypatch.setattr("jobbot.service.now", lambda: clock[0])
    s = broken_sender()
    svc = VacancyService(db, s, admin_id=ADMIN, lookback_days=30)
    m = await svc.ingest(inc())
    await svc.deliver([m])
    await run_out(s)
    await svc.resend_unsent()                                   # первый вызов после запуска
    tries = 1
    await run_out(s)
    for _ in range(200):                                        # двое суток по 15 минут
        clock[0] += 900
        if await svc.resend_unsent():
            tries += 1
            await run_out(s)
    assert tries == len(RESEND_AFTER)
    assert not await db.was_sent(USER, m)


async def test_unexpected_error_does_not_eat_the_vacancy(db):
    """Ошибка, которой не ждали (не из списка Telegram): вакансия возвращается в «не отправлено»."""
    await person(db)
    s = broken_sender(RuntimeError("неизвестно что"))
    svc = VacancyService(db, s, admin_id=ADMIN)
    m = await svc.ingest(inc())
    await svc.deliver([m])
    await run_out(s)
    assert not await db.was_sent(USER, m)
    assert [x.message_id for x in await db.unsent(0)] == [1]


async def test_failure_faster_than_delivery_end(db, monkeypatch):
    """Не отправилось ещё до того, как закончилась рассылка: отметка «разослано» не должна стереть повтор."""
    await person(db)
    s = broken_sender()
    svc = VacancyService(db, s, admin_id=ADMIN)
    real = svc._deliver

    async def slow(msgs, backlog):
        n = await real(msgs, backlog)
        await run_out(s)
        return n
    monkeypatch.setattr(svc, "_deliver", slow)
    await svc.deliver([await svc.ingest(inc())])
    assert len(await db.unsent(0)) == 1


async def test_error_during_delivery(db, sender, outbox, monkeypatch):
    await person(db)
    svc = VacancyService(db, sender, admin_id=ADMIN)
    m = await svc.ingest(inc())
    monkeypatch.setattr(svc, "find_matches", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        await svc.deliver([m])
    monkeypatch.undo()
    assert await svc.resend_unsent() == 1
    await sender.join()
    assert len(outbox.to(USER)) == 1


@pytest.mark.parametrize("step", ["_send_card", "_send_pack", "_filter_by_ai", "add_pending"])
async def test_error_for_one_person_during_delivery(db, sender, outbox, monkeypatch, step):
    """Одному человеку вакансии не оформились: у него они не считаются отправленными и придут позже, другие получают
    сразу. Раньше такая вакансия оставалась «отправленной», и человек её никогда не видел."""
    await person(db)
    await person(db, FRIEND)
    svc = VacancyService(db, sender, admin_id=ADMIN, clock=lambda: NIGHT + 10 * 3600)
    if step == "add_pending":
        await db.update_user(USER, delivery="daily")
    owner = db if step == "add_pending" else svc
    real, broken = getattr(owner, step), [True]

    async def once(who, *args, **kw):
        if broken and USER in (who, getattr(who, "id", None)):
            raise RuntimeError("не вышло")
        return await real(who, *args, **kw)
    monkeypatch.setattr(owner, step, once)
    msgs = [await svc.ingest(inc(i, f"SOC номер {i}")) for i in range(1, 6 if step == "_send_pack" else 3)]
    await svc.deliver(msgs)
    await sender.join()
    assert outbox.to(FRIEND) and outbox.to(USER) == [] and not await db.was_sent(USER, msgs[0])
    broken.clear()
    assert await svc.resend_unsent() == len(msgs)
    await sender.join()
    assert len(await db.pending_hashes(USER)) == 2 if step == "add_pending" else outbox.to(USER)
    assert len(outbox.to(FRIEND)) == (1 if step == "_send_pack" else 2)


async def test_work_in_progress_is_not_resent(db, sender):
    """Проверка групп ещё собирает вакансии — минутная задача их не трогает."""
    await person(db)
    svc = VacancyService(db, sender, admin_id=ADMIN)
    m = await svc.ingest(inc())
    assert await svc.resend_unsent() == 0
    assert await svc.deliver([m]) == 1


async def test_old_unsent_is_forgotten(db, sender):
    await person(db)
    await VacancyService(db, sender, admin_id=ADMIN).ingest(inc(date=now() - 5 * 86400))
    assert await VacancyService(db, sender, admin_id=ADMIN, lookback_days=3).resend_unsent() == 0


# ---------- AI ответил странно ----------
async def test_ai_crash_on_one_vacancy(db, ai_service, fake_ai, outbox):
    """Непредвиденная ошибка AI: вакансия приходит по словам, остальные — как обычно."""
    await person(db)
    await db.set_profile(USER, "SOC")
    real = fake_ai.analyze

    async def analyze(text, profiles):
        if "сломай" in text:
            raise AttributeError("'list' object has no attribute 'get'")
        return await real(text, profiles)
    fake_ai.analyze = analyze
    await ai_service.deliver([await ai_service.ingest(inc(1, "SOC сломай")), await ai_service.ingest(inc(2, "SOC ок"))])
    await ai_service.sender.join()
    assert len(outbox.to(USER)) == 2


# ---------- чтение групп ----------
async def world(db, service, tmp_path, **history):
    reader, client = await make_reader(db, service, tmp_path)
    await db.add_source(OTHER, "Вторая", "second")
    client.history = {GROUP: [FakeMsg(1, ago(hours=2), "SOC один")], OTHER: [FakeMsg(1, ago(hours=1), "SOC два", OTHER)]}
    return reader, client


def failing(client, chat, error):
    real = client.get_entity

    async def get_entity(chat_id):
        if chat_id == chat and error[0]:
            raise error[0]
        return await real(chat_id)
    client.get_entity = get_entity


async def test_one_bad_group_does_not_stop_others(db, service, outbox, tmp_path):
    """Незнакомая ошибка в одной группе раньше обрывала проверку всех групп, а прочитанное никому не приходило."""
    reader, client = await world(db, service, tmp_path)
    error = [ChatAdminRequiredError(None)]
    failing(client, OTHER, error)
    await reader.sync_all(backlog=True)
    await service.sender.join()
    assert len(outbox.to(USER)) == 1
    assert (await db.get_source(OTHER)).last_error is None      # разовый сбой админа не беспокоит
    await reader.sync_all(backlog=False)
    await reader.sync_all(backlog=False)
    assert "не читается" in (await db.get_source(OTHER)).last_error
    error[0] = None
    await reader.sync_all(backlog=False)
    await service.sender.join()
    assert (await db.get_source(OTHER)).last_error is None and len(outbox.to(USER)) == 2


async def test_telegram_hiccup_is_not_lost_access(db, service, outbox, tmp_path):
    """Сбой на стороне Telegram: раньше бот сообщал, что аккаунт удалили из группы."""
    reader, client = await world(db, service, tmp_path)
    failing(client, OTHER, [ValueError("Request was unsuccessful 6 time(s)")])
    await reader.sync_all(backlog=True)
    await service.sender.join()
    assert outbox.to(ADMIN) == [] and (await db.get_source(OTHER)).last_error is None


async def test_connection_lost_halfway(db, service, outbox, tmp_path):
    """Связь пропала посреди проверки: то, что успели прочитать, приходит."""
    reader, client = await world(db, service, tmp_path)
    failing(client, OTHER, [ConnectionError("нет связи")])
    with pytest.raises(ConnectionError):
        await reader.sync_all(backlog=True)
    await service.sender.join()
    assert len(outbox.to(USER)) == 1


async def test_long_flood_wait_does_not_freeze_reader(db, service, outbox, tmp_path):
    """Telegram просит подождать час: заканчиваем проверку и рассылаем собранное, а не засыпаем на час."""
    reader, client = await world(db, service, tmp_path)
    failing(client, OTHER, [FloodWaitError(None, capture=3600)])
    await asyncio.wait_for(reader.sync_all(backlog=True), 5)
    await service.sender.join()
    assert len(outbox.to(USER)) == 1


async def test_bad_message_does_not_block_group(db, service, outbox, tmp_path, monkeypatch):
    reader, client = await world(db, service, tmp_path)
    client.history[GROUP].append(FakeMsg(2, ago(hours=1), "SOC три"))
    real = service.ingest

    async def ingest(i):
        if i.text == "SOC один":
            raise RuntimeError("не разобрал")
        return await real(i)
    monkeypatch.setattr(service, "ingest", ingest)
    await reader.sync_all(backlog=True)
    await service.sender.join()
    assert len(outbox.to(USER)) == 2 and "не разобрал" in outbox.to(ADMIN)[0].text
    assert (await db.get_source(GROUP)).last_message_id == 2


async def test_sync_finds_what_events_missed(db, service, outbox, tmp_path):
    """Событие о вакансии потерялось, о следующей — пришло. Раньше потерянную уже никто не искал."""
    reader, client = await make_reader(db, service, tmp_path)
    await reader.sync_all(backlog=True)
    client.history[GROUP] = [FakeMsg(5, ago(minutes=3), "SOC пропущенная"), FakeMsg(6, ago(minutes=2), "SOC дошедшая")]
    await reader._on_new(FakeEvent(GROUP, client.history[GROUP][1]))
    await reader.sync_all(backlog=False)
    await service.sender.join()
    texts = " ".join(i.text for i in outbox.to(USER))
    assert len(outbox.to(USER)) == 2 and "пропущенная" in texts.replace("<b>", "").replace("</b>", "")


async def test_reaction_on_old_vacancy(db, service, outbox, tmp_path):
    """Под вакансией месячной давности поставили реакцию — Telegram шлёт это как правку. Новой она не становится."""
    reader, client = await make_reader(db, service, tmp_path)
    await reader.reload_sources()
    await reader._on_edit(FakeEvent(GROUP, FakeMsg(1, ago(days=30), "SOC старая")))
    assert await db.get_message(GROUP, 1) is None
    # старая, но знакомая: текст обновляем (вдруг её закрыли), а рассылать не нужно
    await service.skip(await service.ingest(inc(2, "Инженер", now() - 5 * 86400)))
    await reader._on_edit(FakeEvent(GROUP, FakeMsg(2, ago(days=5), "Инженер SOC")))
    await service.sender.join()
    assert outbox.to(USER) == [] and (await db.get_message(GROUP, 2)).text == "Инженер SOC"
    assert await service.resend_unsent() == 0
    await reader._on_edit(FakeEvent(GROUP, FakeMsg(3, ago(hours=5), "SOC свежая")))
    await service.sender.join()
    assert len(outbox.to(USER)) == 1


# ---------- картинки ----------
@pytest.fixture
async def pictures(db, ai_service, fake_ai, tmp_path, monkeypatch):
    fake_ai.reads, fake_ai.picture_text, fake_ai.vision_ok = 0, VACANCY, True

    async def read_image(image, caption=""):
        fake_ai.reads += 1
        return fake_ai.picture_text
    monkeypatch.setattr(fake_ai, "read_image", read_image)
    monkeypatch.setattr(ai_service, "vision_ready", lambda: fake_ai.vision_ok and ai_service.ocr_left())

    async def make():
        reader, client = await make_reader(db, ai_service, tmp_path)

        async def download_media(msg, file=None):
            if getattr(msg, "expired", False):
                raise RuntimeError("FileReferenceExpired")
            return b"jpeg"
        client.download_media = download_media
        return reader, client
    return make, fake_ai


async def test_waiting_pictures_survive_restart(pictures, ai_service, outbox):
    """Лимит Gemini кончился, а бота перезапустили: картинку дочитает новый запуск, взяв сообщение заново."""
    make, ai = pictures
    reader, client = await make()
    ai.vision_ok = False
    client.history[GROUP] = [Picture(1, ago(hours=1), "")]
    await reader.sync_all(backlog=False)
    assert ai.reads == 0
    reader, client = await make()                               # новый запуск: в памяти ничего нет
    client.history[GROUP] = [Picture(1, ago(hours=1), "")]
    ai.vision_ok = True
    await reader.sync_all(backlog=False)
    await reader.sync_all(backlog=False)
    await ai_service.sender.join()
    assert ai.reads == 1 and "аналитик в банк" in outbox.to(USER)[0].text


async def test_old_file_link_does_not_lose_picture(pictures, ai_service, outbox):
    """Через несколько часов ссылка на файл в сохранённом сообщении не работает — берём сообщение заново."""
    make, ai = pictures
    reader, client = await make()
    ai.vision_ok = False
    old = Picture(1, ago(hours=20), "")
    client.history[GROUP] = [old]
    await reader.sync_all(backlog=False)
    old.expired = True
    client.history[GROUP] = [Picture(1, ago(hours=20), "")]
    ai.vision_ok = True
    await reader.sync_all(backlog=False)
    await ai_service.sender.join()
    assert len(outbox.to(USER)) == 1


async def test_picture_that_cannot_be_read_is_dropped(pictures):
    make, ai = pictures
    reader, client = await make()
    msg = Picture(1, ago(hours=1), "")
    msg.expired = True
    client.history[GROUP] = [msg]
    await reader.sync_all(backlog=False)
    assert reader._postponed                                    # не скачалась — ещё одна попытка
    await reader.sync_all(backlog=False)
    assert not reader._postponed and ai.reads == 0
    client.history[GROUP] = []                                  # сообщение удалили
    reader._postpone(msg)
    await reader.sync_all(backlog=False)
    assert not reader._postponed


async def test_edited_caption_is_noticed(pictures, db, ai_service):
    make, ai = pictures
    reader, client = await make()
    await reader.reload_sources()
    await reader._on_new(FakeEvent(GROUP, Picture(1, ago(minutes=5), "Вакансия")))
    await reader._on_edit(FakeEvent(GROUP, Picture(1, ago(minutes=5), "Вакансия закрыта")))
    text = (await db.get_message(GROUP, 1)).text
    assert text.startswith("Вакансия закрыта\n\n🖼 Текст с картинки:") and VACANCY in text and ai.reads == 1


@dataclass
class AlbumPicture(Picture):
    grouped_id: int = 77


async def test_album_with_long_caption(pictures):
    """Вакансия описана в подписи к первой картинке альбома — остальные картинки лимит Gemini не тратят."""
    make, ai = pictures
    reader, client = await make()
    client.history[GROUP] = [AlbumPicture(1, ago(hours=1), "SOC аналитик. " + "Подробности. " * 20)] + \
        [AlbumPicture(i, ago(hours=1), "") for i in range(2, 6)]
    await reader.sync_all(backlog=False)
    assert ai.reads == 0
    client.history[GROUP] += [AlbumPicture(i, ago(minutes=9), "Вакансии недели" if i == 6 else "", grouped_id=78)
                              for i in (6, 7)]
    await reader.sync_all(backlog=False)
    assert ai.reads == 2                                        # короткая подпись: читаем все


# ---------- ссылки под словами ----------
def link(text, word, url):
    start = len(text[:text.index(word)].encode("utf-16-le")) // 2
    return types.MessageEntityTextUrl(start, len(word.encode("utf-16-le")) // 2, url)


def test_hidden_links_are_shown():
    text = "🔥🔥 SOC аналитик\nОткликнуться\n\nНаш канал | Реклама | сайт"
    out = with_links(text, [link(text, "Откликнуться", "https://t.me/hr_anna"), link(text, "Наш канал", "https://t.me/jobs_kz"),
                            link(text, "Реклама", "https://t.me/ads_kz"), link(text, "сайт", "https://kaspi.kz/jobs/1")])
    assert out == "🔥🔥 SOC аналитик\nОткликнуться (https://t.me/hr_anna)\n\nНаш канал | Реклама | сайт (https://kaspi.kz/jobs/1)"
    text = "Пишите @hr_anna, kaspi.kz/jobs, тут, там и сюда"
    assert with_links(text, [link(text, "@hr_anna", "https://t.me/hr_anna"), link(text, "kaspi.kz/jobs", "https://kaspi.kz/jobs/"),
                             link(text, "тут", "https://t.me/jobs_kz/12"), link(text, "там", "https://t.me/+AbCd"),
                             link(text, "сюда", "https://t.me/jobs_kz")], own="Jobs_KZ") == text
    assert with_links("без ссылок", None) == "без ссылок" and with_links("", []) == ""


async def test_fixed_link_is_noticed(db, service, outbox):
    """В вакансии поправили только ссылку для отклика: второй раз не присылаем, но в базе уже новая."""
    await person(db)
    await service.deliver([await service.ingest(inc(1, "SOC аналитик, отклик: https://t.me/old_hr"))])
    assert await service.ingest(inc(1, "SOC аналитик, отклик: https://t.me/new_hr")) is None
    assert "new_hr" in (await db.get_message(GROUP, 1)).text
    await service.sender.join()
    assert len(outbox.to(USER)) == 1


async def test_contact_under_a_word(db, ai_service, fake_ai, tmp_path):
    """HR спрятан под словом «Откликнуться» — теперь боту есть куда писать."""
    from jobbot.contacts import target_of
    reader, client = await make_reader(db, ai_service, tmp_path)
    text = "SOC аналитик, Астана\nОткликнуться"
    msg = FakeMsg(1, ago(hours=1), text)
    msg.entities = [link(text, "Откликнуться", "https://t.me/hr_anna")]
    client.history[GROUP] = [msg]
    await reader.sync_all(backlog=False)
    m = await db.get_message(GROUP, 1)
    info = await ai_service.ai_info(m, {})
    info.contact = "https://t.me/hr_anna"
    assert target_of(m, info).contact == "hr_anna"


@pytest.mark.parametrize("footer", ["Наш канал: https://t.me/jobs_almaty", "Подписывайтесь t.me/almaty_work", "@almaty_jobs",
                                    "cv@almaty.kz", "www.almaty-jobs.kz"])
async def test_city_in_a_link_is_not_the_city(db, service, outbox, footer):
    """Раньше «наш канал t.me/jobs_almaty» прятал вакансию от тех, кто ищет в Астане."""
    await person(db)
    await db.update_user(USER, cities="astana")
    await service.deliver([await service.ingest(inc(1, f"SOC аналитик в банк\n{footer}"))])
    await service.deliver([await service.ingest(inc(2, "SOC аналитик, Алматы"))])
    await service.sender.join()
    assert len(outbox.to(USER)) == 1 and "в банк" in outbox.to(USER)[0].text


async def test_words_in_links_do_not_match(db, service, outbox):
    await person(db)
    await service.deliver([await service.ingest(inc(1, "Бухгалтер в ТОО\nБольше вакансий: t.me/soc_jobs_kz, @soc_hr"))])
    await service.sender.join()
    assert outbox.to(USER) == []


# ---------- сайты ----------
async def test_one_broken_site_does_not_stop_others(db, service, outbox):
    await person(db)
    await db.add_feed("https://bad.example/rss", "Плохой")
    await db.add_feed("https://good.example/rss", "Хороший")

    async def fetch(url):
        if "bad" in url:
            raise RuntimeError("не ожидали")
        return rss_bytes(now() - 3600, now() - 2 * 86400 - 3600)
    await read_all(db, service, 3, fetch, pause=0)
    await service.sender.join()
    bad, good = await db.list_feeds()
    assert "ошибка" in bad["last_error"] and good["items"] == 1 and len(outbox.to(USER)) == 1
    after = VacancyService(db, service.sender, admin_id=ADMIN)
    assert await after.resend_unsent() == 0                     # старая запись сайта — не «неразосланная»


@pytest.mark.parametrize("data", [b"\x00\x01", b'<?xml version="1.0" encoding="no-such"?><rss/>', b"", b"<rss><channel>",
                                  b"\xff\xfe<\x00"])
def test_garbage_instead_of_feed(data):
    with pytest.raises(FeedError):
        parse_feed(data)


async def test_removed_site_keeps_what_people_saved(db, service):
    """Сайт убрали — избранное и отклики людей с него остаются."""
    await person(db)
    feed_id = await db.add_feed("https://x.example/rss", "Сайт")
    chat = feed_chat_id(feed_id)
    for i in (1, 2, 3):
        await service.ingest(Incoming(chat, i, now(), f"SOC номер {i}", f"https://x.example/{i}"))
    await db.save_vacancy(USER, chat, 1)
    await db.toggle_applied(USER, chat, 2)
    await db.delete_feed(feed_id)
    [saved] = await db.list_saved(USER)
    assert saved.message_id == 1 and [m.message_id for m, *_ in await db.list_applied(USER)] == [2]
    assert await db.get_message(chat, 3) is None                # остальное убрали
    text, _, _ = await service.card(await db.get_user(USER), saved)
    assert "🌐 Сайт" in text


# ---------- убранные группы ----------
async def test_auto_does_not_return_removed_group(db, service, sender):
    from jobbot.bot.admin import AUTO_KEY, auto_add
    h = Harness(db, service, sender)
    await db.kv_set(AUTO_KEY, "1")
    assert await auto_add(db, h.reader) == 2
    await h.press(ADMIN, "srcdel:-100555:0")
    assert await auto_add(db, h.reader) == 0                    # раньше группа возвращалась через полчаса
    assert [s.chat_id for s in await db.list_sources()] == [-100666]
    await h.press(ADMIN, "mg:t:-100555:0")                      # вернул сам
    await db._exec("DELETE FROM sources WHERE chat_id = -100555")
    assert await auto_add(db, h.reader) == 1


# ---------- ночь, подборки, пауза ----------
NIGHT = 1_798_153_200 // 86400 * 86400 - 5 * 3600 + 2 * 3600   # 02:00 по Астане


async def test_night_vacancy_is_new_until_seen(db, service, outbox):
    """Отложенная до утра вакансия видна в «Новых». Открыл её ночью сам — утром она не повторяется."""
    await person(db)
    await db.update_user(USER, quiet=True, q_from=0, q_to=8)
    service.clock = lambda: NIGHT
    await service.deliver([await service.ingest(inc(1, "SOC первая")), await service.ingest(inc(2, "SOC вторая"))])
    user = await db.get_user(USER)
    assert await service.count_new(user) == 2
    feed = await service.feed(USER)
    assert len(feed.view("new")) == 2
    copy = await service.ingest(inc(9, "SOC первая"))            # та же вакансия ещё в одной группе
    await service.mark_seen(USER, [await service._feed_item(USER, copy, None, new=True)])
    await service.deliver([copy])
    assert await service.count_new(user) == 1
    service.clock = lambda: NIGHT + 7 * 3600
    assert await service.flush_pending() == 1
    await service.sender.join()
    texts = " ".join(i.text for i in outbox.to(USER))
    assert "вторая" in texts and "первая" not in texts


async def test_long_pause_does_not_bring_old_vacancies(db, service, outbox):
    """Две недели на паузе: при возвращении не приходит отложенное двухнедельной давности."""
    await person(db)
    service.clock = lambda: NIGHT
    await db.update_user(USER, quiet=True, q_from=0, q_to=8)
    await service.deliver([await service.ingest(inc(1, "SOC первая"))])
    await db._exec("UPDATE pending SET added_at = added_at - 14 * 86400")
    service.clock = lambda: NIGHT + 7 * 3600
    assert await service.flush_pending() == 0
    await service.sender.join()
    assert outbox.to(USER) == [] and await db.users_with_pending() == []


async def test_one_person_error_does_not_stop_morning(db, service, sender, outbox, monkeypatch):
    await person(db)
    await person(db, FRIEND)
    for uid in (USER, FRIEND):
        await db.update_user(uid, quiet=True, q_from=0, q_to=8)
    service.clock = lambda: NIGHT
    await service.deliver([await service.ingest(inc())])
    real = service._send_card

    async def card(user, m, info=None):
        if user.id == FRIEND and not outbox.to(FRIEND)[1:]:
            raise RuntimeError("не оформилась")
        await real(user, m, info)
    monkeypatch.setattr(service, "_send_card", card)
    service.clock = lambda: NIGHT + 7 * 3600
    settings = Settings(bot_token="x", api_id=1, api_hash="h", admin_id=ADMIN)
    await morning_tick(db, service, settings)
    await sender.join()
    assert any("SOC" in i.text for i in outbox.to(USER))
    monkeypatch.setattr(service, "_send_card", real)
    assert len(await db.unsent(0)) == 1                         # придёт при следующей попытке
    service._started = False
    assert await service.resend_unsent() == 1


async def test_one_failed_job_does_not_stop_the_rest(db, service, monkeypatch):
    done = []

    async def fail():
        raise RuntimeError("сломалось")

    async def ok():
        done.append(1)
    monkeypatch.setattr(service, "resend_unsent", fail)
    monkeypatch.setattr(service, "flush_pending", fail)
    monkeypatch.setattr(service, "send_followups", ok)
    monkeypatch.setattr(service, "access_tick", ok)
    await morning_tick(db, service, Settings(bot_token="x", api_id=1, api_hash="h", admin_id=ADMIN))
    assert len(done) == 2


async def test_question_not_delivered_is_asked_later(db):
    await person(db)
    s = broken_sender()
    svc = VacancyService(db, s, admin_id=ADMIN, clock=lambda: NIGHT + 10 * 3600)
    await svc.skip(await svc.ingest(inc()))
    await db.toggle_applied(USER, GROUP, 1)
    await db.snooze(USER, GROUP, 1, 100)
    assert await svc.send_followups() == 1
    await run_out(s)
    assert (await db._one("SELECT remind_at FROM applied"))["remind_at"] > now() + 3000


async def test_link_with_quote_in_followup(db, service, outbox):
    """В адресе вакансии с сайта кавычка: вопрос «Ответили?» всё равно приходит целым."""
    await person(db)
    chat = feed_chat_id(await db.add_feed("https://x.example/rss", "Сайт"))
    m = await service.ingest(Incoming(chat, 1, now(), "SOC", 'https://x.example/a?q="soc"&b=<1>'))
    assert await service.followup_message(USER, chat, m.message_id, "", now() - 86400)
    await service.sender.join()
    text = outbox.to(USER)[0].text
    assert "Вам ответили?" in text and 'href="https://x.example/a?q=&quot;soc&quot;&amp;b=&lt;1&gt;"' in text


# ---------- список «Вакансии» ----------
async def test_list_shows_what_has_just_come(db, service, sender):
    """Список собирается раз в час, но пришло новое — при следующем открытии оно уже в списке."""
    await person(db, FRIEND)
    h = Harness(db, service, sender)
    await service.deliver([await service.ingest(inc(i, f"SOC номер {i}")) for i in (1, 2)])
    await h.press(FRIEND, "b:l:auto:0")
    await service.deliver([await service.ingest(inc(3, "SOC самая свежая"))])
    await h.press(FRIEND, "b:o:date:0")
    assert "из 2" in " ".join(h.labels(FRIEND))                  # листает — номера не съезжают
    await h.press(FRIEND, "b:l:auto:0")
    assert "самая свежая" in h.screen(FRIEND)


async def test_list_agrees_with_home_screen(db, service, sender, monkeypatch):
    """На паузе вакансии не приходят, но на главном экране «Новых: 1» — значит, и в списке она должна быть."""
    await person(db, FRIEND)
    h = Harness(db, service, sender)
    await service.deliver([await service.ingest(inc(1, "SOC первая"))])
    await h.press(FRIEND, "b:l:auto:0")
    await db.set_paused(FRIEND, True)
    await service.deliver([await service.ingest(inc(2, "SOC вторая"))])
    service._feeds[(FRIEND, "all")].at -= 301
    await h.press(FRIEND, "go:home")
    assert "Новых вакансий: <b>1</b>" in h.screen(FRIEND)
    await h.tap(FRIEND, "Смотреть вакансии · 1")
    assert "🆕 Новые вакансии</b> · 1" in h.screen(FRIEND) and "вторая" in h.screen(FRIEND)


# ---------- запуск и остановка ----------
def test_alive_only_if_every_part_moves(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("jobbot.maintenance.time.monotonic", lambda: clock[0])
    live = Liveness("база", "Telegram")
    clock[0] += 600
    live.touch("база")
    assert live.alive()
    clock[0] += 600
    live.touch("база")
    assert not live.alive()                                     # база пишется, а Telegram молчит 20 минут
    live.touch("Telegram")
    assert live.alive()


class Server(FakeTelegram):
    """Telegram для целого запуска бота: на второстепенные запросы отвечает «слишком часто»."""

    def __init__(self, deliver=True):
        super().__init__()
        self.deliver = deliver
        self.down = 2                                           # первые запросы: «сервер Telegram недоступен»

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe) and self.down:
            self.down -= 1
            raise TelegramServerError(method, "Bad Gateway")
        if isinstance(method, GetUpdates):
            await asyncio.sleep(0.02)
            return []
        if isinstance(method, SetMyCommands):
            raise TelegramRetryAfter(method, "Too Many Requests", retry_after=600)
        if isinstance(method, SendMessage) and not self.deliver:
            await asyncio.sleep(60)                             # Telegram «завис»: сообщения стоят в очереди
        return await super().make_request(bot, method, timeout)


async def test_whole_run_stop_and_start(tmp_path, monkeypatch):
    """Настоящий запуск приложения: сбои Telegram при старте его не роняют, а остановка с полной очередью ничего не теряет."""
    from aiogram import Bot

    from jobbot import app
    settings = Settings(bot_token="42:TEST", api_id=1, api_hash="h", admin_id=ADMIN, data_dir=tmp_path, log_dir=tmp_path)
    db = Database(settings.db_path)
    await db.connect()
    await person(db, FRIEND)
    await db.update_user(FRIEND, quiet=False)                    # тест должен проходить и ночью
    await VacancyService(db, None, ADMIN).ingest(inc())          # прочитали, разослать не успели
    await db.close()

    def no_reader(*a):
        raise sqlite3.DatabaseError("нет сессии")
    monkeypatch.setattr(app, "Reader", no_reader)
    monkeypatch.setattr(app, "CONNECT_RETRY", 0.01)
    seen, touched = [], set()

    class Watched(Liveness):
        def touch(self, part):
            touched.add(part)
            super().touch(part)
    monkeypatch.setattr(app, "Liveness", Watched)

    async def launch(server, until):
        monkeypatch.setattr(app, "Bot", lambda token, default: Bot(token, session=server, default=default))
        task = asyncio.create_task(app.run(settings))
        for _ in range(300):
            await asyncio.sleep(0.02)
            if until(server) or task.done():
                break
        assert not task.done(), task.exception()
        task.cancel()                                           # то же делает сигнал остановки
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        seen.append(len([1 for (chat, _), m in server.messages.items() if chat == FRIEND and "SOC" in (m.text or "")]))

    await launch(Server(deliver=False), lambda s: len(s.requests) > 3)
    await asyncio.sleep(0)
    await launch(Server(), lambda s: any(chat == FRIEND and "SOC" in (m.text or "") for (chat, _), m in s.messages.items()))
    assert seen == [0, 1]
    assert touched == {"база", "Telegram"}                      # «пульс» следит и за базой, и за опросом Telegram


def test_crash_at_start_ends_the_process(tmp_path):
    """Бот упал при запуске — процесс завершается, и Docker запускает его снова. Раньше он зависал молча и навсегда:
    открытая база держала поток."""
    code = ("import asyncio, sys\nfrom pathlib import Path\nfrom jobbot import app\nfrom jobbot.config import Settings\n"
            "async def fail(self):\n raise RuntimeError('не запустился')\n"
            "app.VacancyService.load_options = fail\nhere = Path(sys.argv[1])\n"
            "s = Settings(bot_token='42:TEST', api_id=1, api_hash='h', admin_id=1, data_dir=here, log_dir=here)\n"
            "try:\n asyncio.run(app.run(s))\nexcept RuntimeError:\n sys.exit(1)\n")
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(tmp_path)], cwd=Path(__file__).parent.parent, timeout=30)
    assert p.returncode == 1


@pytest.mark.skipif(sys.platform == "win32", reason="в Windows бота останавливают закрытием окна")
def test_stop_signal_is_heard():
    """Docker останавливает бота сигналом SIGTERM. Раньше бот его не слышал, и через 10 секунд его убивали."""
    code = ("import asyncio, sys\nfrom jobbot.app import stop_gently\n"
            "async def main():\n stop_gently()\n print('go', flush=True)\n"
            " try:\n  await asyncio.sleep(30)\n finally:\n  print('всё записал', flush=True)\n"
            "try:\n asyncio.run(main())\nexcept asyncio.CancelledError:\n sys.exit(0)\n")
    p = subprocess.Popen([sys.executable, "-X", "utf8", "-c", code], stdout=subprocess.PIPE, text=True, encoding="utf-8",
                         cwd=Path(__file__).parent.parent)
    assert p.stdout.readline().strip() == "go"
    p.terminate()
    out, _ = p.communicate(timeout=10)
    assert p.returncode == 0 and "всё записал" in out


async def test_lost_network_while_sending(db):
    """Обычная сеть: повторяем сами, без возврата в очередь."""
    sent = []

    async def send(item):
        sent.append(item)
        if len(sent) == 1:
            raise OSError("нет сети")
    s = Sender(send, global_interval=0, per_chat_interval=0)
    s._retry = lambda item, delay: s._queues.setdefault(item.chat_id, deque()).appendleft(item)
    s.put(Outgoing(1, "x"))
    await run_out(s)
    assert len(sent) == 2


# ---------- по логу видно, что бот работает ----------
async def test_log_says_what_was_done(db, outbox, caplog):
    caplog.set_level("INFO")
    await person(db)
    svc = VacancyService(db, Sender(outbox.send, global_interval=0, per_chat_interval=0), ADMIN)
    await svc.deliver([await svc.ingest(inc(1, "SOC аналитик")), await svc.ingest(inc(2, "Бухгалтер"))])
    await svc.ingest(inc(3, "SOC инженер"))                                   # ещё не разослали
    await svc.ingest(inc(4, "SOC давно", date=now() - 7200))
    await log_work(db)
    assert "новых сообщений 3, отправлено вакансий 1, ждут отправки 2" in caplog.text


async def test_log_line_comes_every_half_hour(db, outbox, monkeypatch):
    minutes, lines = [], []

    async def tick(*_):
        minutes.append(1)
        if len(minutes) > 100:
            raise asyncio.CancelledError

    async def line(_):
        lines.append(len(minutes) - 1)

    async def no_sleep(_):
        pass

    monkeypatch.setattr("jobbot.app.morning_tick", tick)
    monkeypatch.setattr("jobbot.app.log_work", line)
    monkeypatch.setattr("jobbot.app.asyncio.sleep", no_sleep)
    with pytest.raises(asyncio.CancelledError):
        await morning_loop(db, None, None)
    assert lines == [5, 35, 65, 95]
