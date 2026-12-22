"""AI-проверка, почти одинаковые вакансии, сохранённые, миграция старой базы, резервная копия."""
import sqlite3

from jobbot.db import Database, now
from jobbot.filters import INCLUDE
from jobbot.service import Incoming

GROUP_A = -1001111111111
GROUP_B = -1002222222222
KW_USER = 100        # только слова
AI_USER = 200        # слова + профиль


async def setup(db):
    await db.add_source(GROUP_A, "Jobs KZ", "jobs_kz")
    await db.add_source(GROUP_B, "IT Astana", None)
    await db.add_user(KW_USER, "Аня")
    await db.add_words(KW_USER, INCLUDE, ["soc"])
    await db.add_user(AI_USER, "Болат")
    await db.add_words(AI_USER, INCLUDE, ["soc"])
    await db.set_profile(AI_USER, "Junior SOC в Астане")


async def push(service, chat_id, msg_id, text):
    m = await service.ingest(Incoming(chat_id, msg_id, now(), text))
    if m:
        await service.deliver([m])
    await service.sender.join()
    return m


async def test_ai_lines_and_buttons(db, ai_service, outbox):
    await setup(db)
    await push(ai_service, GROUP_A, 1, "Junior SOC аналитик в Астане, писать @hr")
    for uid in (KW_USER, AI_USER):
        item = outbox.to(uid)[0]
        assert "Суть: Junior" in item.text and "📍 Астана" in item.text and "junior · Linux" in item.text
        assert "✉️ @hr" in item.text
        buttons = [b.callback_data for row in item.markup.inline_keyboard for b in row if b.callback_data]
        assert buttons == [f"v:{x}:{GROUP_A}:1" for x in "dpasn"]
    assert "<b>8 из 10</b>" in outbox.to(AI_USER)[0].text
    assert "из 10" not in outbox.to(KW_USER)[0].text


async def test_low_score_and_non_vacancy_filtered_only_for_profile_users(db, ai_service, outbox, fake_ai):
    await setup(db)
    fake_ai.scores[AI_USER] = 2
    await push(ai_service, GROUP_A, 1, "Senior SOC lead, 10 лет опыта")
    assert len(outbox.to(KW_USER)) == 1 and outbox.to(AI_USER) == []
    fake_ai.scores[AI_USER] = 9
    await push(ai_service, GROUP_A, 2, "Резюме: я SOC-аналитик, ищу работу")
    assert len(outbox.to(KW_USER)) == 2 and outbox.to(AI_USER) == []
    assert (await db.counters())["ai_filtered"] == 2


async def test_scam_warning(db, ai_service, outbox):
    await setup(db)
    await push(ai_service, GROUP_A, 1, "SOC удалёнка, 50 000 в день без опыта")
    assert "Осторожно, похоже на мошенничество" in outbox.to(KW_USER)[0].text
    assert (await db.counters())["scam_flagged"] == 1


async def test_ai_down_falls_back_to_keywords(db, ai_service, outbox, fake_ai):
    await setup(db)
    fake_ai.down = True
    await push(ai_service, GROUP_A, 1, "SOC аналитик")
    assert len(outbox.to(KW_USER)) == 1 and len(outbox.to(AI_USER)) == 1
    assert "из 10" not in outbox.to(AI_USER)[0].text


async def test_analysis_is_cached(db, ai_service, fake_ai):
    await setup(db)
    m = await ai_service.ingest(Incoming(GROUP_A, 1, now(), "SOC аналитик"))
    users = await db.active_users()
    await ai_service.ai_info(m, {AI_USER: users[AI_USER]})
    await ai_service.ai_info(m, {AI_USER: users[AI_USER]})
    assert fake_ai.calls == 1
    await db.set_profile(AI_USER, "Теперь ищу pentest")      # профиль изменился — оценку надо пересчитать
    users = await db.active_users()
    info = await ai_service.ai_info(m, {AI_USER: users[AI_USER]})
    assert fake_ai.calls == 2 and info.scores[AI_USER][0] == 8


LONG = ("🔥 Вакансия: аналитик SOC L1 в компанию Kaspi, город Астана. Требования: знание SIEM, "
        "опыт от 1 года, английский язык. Формат: офис. Писать @hr_kaspi")


async def test_near_duplicate_from_other_group_sent_once(db, service, outbox):
    await setup(db)
    await push(service, GROUP_A, 1, LONG)
    await push(service, GROUP_B, 9, LONG.replace("Писать @hr_kaspi", "Резюме отправлять @hr_kaspi_bot ✅"))
    assert len(outbox.to(KW_USER)) == 1
    assert (await db.counters())["dup_fuzzy"] == 1


async def test_near_duplicate_survives_restart(db, sender, outbox):
    from jobbot.service import VacancyService
    await setup(db)
    s1 = VacancyService(db, sender, admin_id=1)
    await push(s1, GROUP_A, 1, LONG)
    s2 = VacancyService(db, sender, admin_id=1)            # «перезапуск»: индекс строится из базы
    await push(s2, GROUP_B, 9, LONG.replace("Писать", "Резюме сюда:"))
    assert len(outbox.to(KW_USER)) == 1


async def test_saved_kept_after_cleanup(db, service):
    await setup(db)
    await service.ingest(Incoming(GROUP_A, 1, now() - 40 * 86400, "SOC старая, но сохранённая"))
    await service.ingest(Incoming(GROUP_A, 2, now() - 40 * 86400, "SOC старая"))
    assert await db.save_vacancy(KW_USER, GROUP_A, 1)
    assert not await db.save_vacancy(KW_USER, GROUP_A, 1)
    assert await db.cleanup(30) == 1
    assert [m.message_id for m in await db.list_saved(KW_USER)] == [1]
    assert await db.unsave_vacancy(KW_USER, GROUP_A, 1)
    assert await db.list_saved(KW_USER) == []


async def test_old_database_is_upgraded(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', "
                "joined_at INTEGER NOT NULL, paused INTEGER NOT NULL DEFAULT 0, invite_code TEXT)")
    con.execute("INSERT INTO users(id, name, joined_at) VALUES (5, 'Старый', 1)")
    con.commit()
    con.close()
    db = Database(path)
    await db.connect()
    u = await db.get_user(5)
    assert u.name == "Старый" and u.profile == "" and u.about == ""
    await db.set_about(5, "Студент")
    assert (await db.get_user(5)).about == "Студент"
    await db.close()


async def test_backup_copy(db, tmp_path):
    from jobbot.maintenance import make_backup
    await db.add_user(7, "Копия")
    out = make_backup(db.path, tmp_path / "b.db")
    con = sqlite3.connect(out)
    assert con.execute("SELECT name FROM users WHERE id = 7").fetchone()[0] == "Копия"
    con.close()


async def test_healthcheck_pings_only_when_alive():
    import asyncio
    from jobbot import maintenance
    pings = []

    async def pinger(url):
        pings.append(url)
        return True

    old = maintenance.PING_EVERY
    maintenance.PING_EVERY = 0.01
    try:
        alive = [True]
        task = asyncio.create_task(maintenance.healthcheck_loop("https://hc/x", lambda: alive[0], pinger))
        await asyncio.sleep(0.05)
        alive[0] = False
        n = len(pings)
        await asyncio.sleep(0.05)
        task.cancel()
        assert n >= 2 and len(pings) == n
    finally:
        maintenance.PING_EVERY = old


async def test_recent_uses_batch_scores(db, ai_service, outbox, fake_ai):
    await setup(db)
    for i in range(1, 13):
        text = f"SOC вакансия номер {i}" + (" бухгалтер" if i % 4 == 0 else "")
        await ai_service.ingest(Incoming(GROUP_A, i, now() - 3600 + i, text))
    feed = await ai_service.feed(AI_USER)
    assert fake_ai.batch_calls == 2                        # 12 вакансий — 2 запроса, а не 12
    assert len(feed.items) == 9                            # 3 «бухгалтера» отсеяны
    assert all("бухгалтер" not in i.brief.title for i in feed.items)
    await ai_service.feed(AI_USER)
    assert fake_ai.batch_calls == 2                        # второй раз — из памяти
    await ai_service.feed(AI_USER, fresh=True)
    assert fake_ai.batch_calls == 2                        # всё уже оценено — AI больше не спрашиваем
    assert outbox.to(AI_USER) == []


async def test_score_shown_even_if_analysis_fails(db, ai_service, outbox, fake_ai):
    await setup(db)
    m = await ai_service.ingest(Incoming(GROUP_A, 1, now(), "SOC аналитик стажёр"))
    users = await db.active_users()
    await db.put_score(AI_USER, m.text_hash, users[AI_USER].profile_ver, 7, "подходит")
    fake_ai.down = True
    info = await ai_service.ai_info(m, {AI_USER: users[AI_USER]})
    assert info is not None and info.scores[AI_USER] == (7, "подходит")
