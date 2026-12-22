from jobbot.db import now
from jobbot.filters import EXCLUDE, INCLUDE, REQUIRED
from jobbot.service import Incoming

GROUP_A = -1001111111111
GROUP_B = -1002222222222
USER = 100
USER2 = 200


async def setup_users(db):
    await db.add_source(GROUP_A, "Jobs KZ", "jobs_kz")
    await db.add_source(GROUP_B, "Закрытая группа", None)
    await db.add_user(USER, "Аня")
    await db.add_words(USER, INCLUDE, ["soc", "pentest*"])
    await db.add_words(USER, EXCLUDE, ["senior"])
    await db.add_user(USER2, "Болат")
    await db.add_words(USER2, INCLUDE, ["бухгалтер*"])


async def push(service, chat_id, msg_id, text, date=None):
    m = await service.ingest(Incoming(chat_id, msg_id, date or now(), text))
    if m:
        await service.deliver([m])
    await service.sender.join()
    return m


async def test_invite_flow(db):
    code = await db.create_invite()
    assert len(code) == 8
    assert not await db.use_invite("WRONG123", 5, "X")
    assert await db.use_invite(code.lower(), 5, "X")      # регистр кода не важен
    assert await db.get_user(5) is not None
    assert not await db.use_invite(code, 6, "Y")          # код одноразовый
    assert await db.get_user(6) is None


async def test_matching_vacancy_is_sent_only_to_right_user(db, service, outbox):
    await setup_users(db)
    await push(service, GROUP_A, 1, "Ищем аналитика SOC, Астана")
    assert len(outbox.to(USER)) == 1
    assert outbox.to(USER2) == []
    item = outbox.to(USER)[0]
    assert "<b>SOC</b>" in item.text
    assert "Jobs KZ" in item.text
    assert item.link == "https://t.me/jobs_kz/1"
    assert (await db.counters())["vacancies_sent"] == 1


async def test_duplicate_from_other_group_not_sent_twice(db, service, outbox):
    await setup_users(db)
    await push(service, GROUP_A, 1, "🔥 Вакансия: SOC аналитик https://hh.kz/1")
    await push(service, GROUP_B, 7, "Вакансия:  SOC   аналитик ✅ t.me/x/5")
    assert len(outbox.to(USER)) == 1


async def test_excluded_and_paused(db, service, outbox):
    await setup_users(db)
    await push(service, GROUP_A, 1, "Senior pentester, remote")
    assert outbox.to(USER) == []
    await db.set_paused(USER, True)
    await push(service, GROUP_A, 2, "Junior pentester, remote")
    assert outbox.to(USER) == []


async def test_edited_message_sent_if_now_matches(db, service, outbox):
    await setup_users(db)
    await push(service, GROUP_A, 1, "Вакансия: инженер")
    assert outbox.to(USER) == []
    await push(service, GROUP_A, 1, "Вакансия: инженер SOC")       # отредактировали — теперь подходит
    assert len(outbox.to(USER)) == 1
    await push(service, GROUP_A, 1, "Вакансия: инженер SOC, Астана")  # ещё правка — не дублируем
    assert len(outbox.to(USER)) == 1


async def test_same_message_twice_is_ignored(db, service, outbox):
    await setup_users(db)
    await push(service, GROUP_A, 1, "SOC аналитик")
    assert await push(service, GROUP_A, 1, "SOC аналитик") is None
    assert len(outbox.to(USER)) == 1
    assert (await db.counters())["messages_read"] == 1


async def test_required_words(db, service, outbox):
    await setup_users(db)
    await db.add_words(USER, REQUIRED, ["астана*", "remote"])
    await push(service, GROUP_A, 1, "SOC аналитик, Алматы")
    await push(service, GROUP_A, 2, "SOC аналитик, Астанада")
    assert len(outbox.to(USER)) == 1


async def test_backlog_header_and_cap(db, service, outbox):
    await setup_users(db)
    msgs = []
    for i in range(1, 9):
        m = await service.ingest(Incoming(GROUP_A, i, now() - 3600 + i, f"SOC вакансия номер {i}"))
        msgs.append(m)
    await service.deliver(msgs, backlog=True)
    await service.sender.join()
    got = outbox.to(USER)
    assert len(got) == 1 and "нашлось 5 вакансий" in got[0].text   # одним списком, max_backlog=5
    assert "номер 8" in got[0].text and "номер 3" not in got[0].text   # самые свежие


async def test_recent_for_user(db, service, outbox):
    await setup_users(db)
    await service.ingest(Incoming(GROUP_A, 1, now() - 86400, "SOC аналитик"))
    await service.ingest(Incoming(GROUP_A, 2, now() - 10 * 86400, "SOC старая вакансия"))
    user = await db.get_user(USER)
    assert await service.count_new(user) == 1
    feed = await service.feed(USER)
    assert [i.message_id for i in feed.view("new")] == [1]         # старше недели — не показываем
    await service.mark_seen(USER, feed.items)
    assert await service.count_new(user) == 0                       # уже видел


async def test_failed_send_can_be_retried_later(db, outbox):
    import asyncio
    from jobbot.sender import Sender
    from jobbot.service import VacancyService
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    async def broken(item):
        raise TelegramBadRequest(SendMessage(chat_id=1, text="x"), "bad")

    s = Sender(broken, global_interval=0, per_chat_interval=0)
    task = asyncio.create_task(s.run())
    svc = VacancyService(db, s, admin_id=1)
    await setup_users(db)
    m = await svc.ingest(Incoming(GROUP_A, 1, now(), "SOC"))
    await svc.deliver([m])
    await s.join()
    task.cancel()
    assert not await db.was_sent(USER, m)   # не отправилось — значит, не помечено отправленным


async def test_private_group_link(db, service, outbox):
    await setup_users(db)
    await push(service, GROUP_B, 42, "SOC аналитик")
    item = outbox.to(USER)[0]
    assert item.link == "https://t.me/c/2222222222/42"
    assert "только у участников" in item.text


async def test_cleanup(db, service):
    await setup_users(db)
    await service.ingest(Incoming(GROUP_A, 1, now() - 40 * 86400, "SOC старая"))
    await service.ingest(Incoming(GROUP_A, 2, now(), "SOC новая"))
    assert await db.cleanup(30) == 1
    assert [m.message_id for m in await db.recent_messages(0)] == [2]


async def test_delete_user_and_words(db):
    await setup_users(db)
    rows = await db.list_words(USER)
    assert await db.delete_word(USER, rows[0]["id"])
    assert not await db.delete_word(USER2, rows[1]["id"])   # чужое слово удалить нельзя
    assert await db.delete_user(USER)
    assert await db.list_words(USER) == []
