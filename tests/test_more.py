"""Напоминания об откликах, зарплата, итоги недели, собеседование, резюме, новые группы, сайты."""
from types import SimpleNamespace

import pytest

from jobbot.bot import keyboards as kb
from jobbot.db import FEED_BASE, now
from jobbot.feeds import parse_feed, read_feed, region_ok, seed_feeds
from jobbot.filters import INCLUDE
from jobbot.salary import parse_salary, salary_of
from jobbot.service import Incoming

from .test_bot import ADMIN, FRIEND, Harness

GROUP = -100555


def local_noon(ts: int) -> int:
    """Полдень по Астане (UTC+5) того же дня."""
    start = (ts + 5 * 3600) // 86400 * 86400 - 5 * 3600
    return start + 12 * 3600


async def friend(db, words=("soc",), profile=""):
    await db.add_source(GROUP, "IT Jobs", "itjobs")
    await db.add_user(FRIEND, "Друг")
    await db.add_words(FRIEND, INCLUDE, list(words))
    if profile:
        await db.set_profile(FRIEND, profile)


async def push(svc, msg_id, text, chat=GROUP):
    m = await svc.ingest(Incoming(chat, msg_id, now(), text))
    if m:
        await svc.deliver([m])
    await svc.sender.join()
    return m


@pytest.fixture
async def ha(db, ai_service, sender):
    return Harness(db, ai_service, sender)


# ---------- «Ответили?» ----------
async def test_followup_flow(ha, ai_service, outbox):
    db = ha.db
    await friend(db)
    await push(ai_service, 7, "SOC аналитик, писать @hr")
    await ha.press(FRIEND, f"v:a:{GROUP}:7")
    assert (await db.funnel(FRIEND))["total"] == 1

    ai_service.clock = lambda: now() + 3600                      # рано — не спрашиваем
    assert await ai_service.send_followups() == 0
    later = local_noon(now() + 7 * 86400)
    ai_service.clock = lambda: later - 9 * 3600                   # 03:00 ночи — не спрашиваем
    assert await ai_service.send_followups() == 0
    ai_service.clock = lambda: later
    assert await ai_service.send_followups() == 1
    await ai_service.sender.join()
    q = outbox.to(FRIEND)[-1]
    assert "Вам ответили?" in q.text
    assert [b.callback_data for row in q.markup.inline_keyboard for b in row][0] == f"f:i:{GROUP}:7"
    assert await ai_service.send_followups() == 0                 # второй раз не спрашивает

    out = await ha.press(FRIEND, f"f:i:{GROUP}:7")
    assert any("собеседование" in t for t in out)
    ai_service.clock = lambda: later + 8 * 86400
    assert await ai_service.send_followups() == 1
    await ai_service.sender.join()
    assert "Как прошло собеседование" in outbox.to(FRIEND)[-1].text
    await ha.press(FRIEND, f"f:o:{GROUP}:7")
    f = await db.funnel(FRIEND)
    assert f["offer"] == 1 and f["total"] == 1

    await ha.say(FRIEND, kb.BTN_APPLIED)
    await ai_service.sender.join()
    text = outbox.to(FRIEND)[-1].text
    assert "1 откл. → 1 ответили → 1 собесед. → 1 офферов" in text and "🎉" in text


async def test_followup_snooze_and_review(ha, ai_service, outbox):
    await friend(ha.db)
    await push(ai_service, 8, "SOC инженер")
    await ha.press(FRIEND, f"v:a:{GROUP}:8")
    await ha.press(FRIEND, f"f:l:{GROUP}:8")                      # «спросить через 3 дня»
    row = (await ha.db._all("SELECT remind_at FROM applied"))[0]
    assert row["remind_at"] > now() + 2 * 86400
    await ha.press(FRIEND, "ap:review")
    await ai_service.sender.join()
    assert "Вам ответили?" in outbox.to(FRIEND)[-1].text


# ---------- зарплата ----------
def test_salary_parsing():
    assert parse_salary("300 000 – 400 000 ₸").high == 400_000
    assert parse_salary("от 250к").low == 250_000
    assert parse_salary("$1000-1500").high == 1500 * 460
    assert parse_salary("$80K/year").high < 4_000_000
    assert parse_salary("по договорённости") is None
    assert salary_of(None, "SOC\nЗарплата: от 350 000 до 450 000 тг\n+7 701 123 45 67").low == 350_000
    assert salary_of(None, "Опыт 2 года, звоните 87011234567") is None


async def test_min_salary_filter(ha, service, outbox):
    await friend(ha.db)
    await ha.db.set_min_salary(FRIEND, 300_000)
    await push(service, 1, "SOC аналитик. Зарплата 200 000 тг")
    await push(service, 2, "SOC инженер. Зарплата 400 000 тг")
    await push(service, 3, "SOC стажёр, зарплата по итогам собеседования")
    got = [i.text for i in outbox.to(FRIEND)]
    assert len(got) == 2 and not any("200 000" in t for t in got)
    assert (await ha.db.counters())["salary_filtered"] == 1


async def test_settings_menu_and_salary_input(ha):
    await friend(ha.db)
    out = await ha.say(FRIEND, kb.BTN_NOTIFY)
    assert "Настройки" in out[0] and "Итоги недели" in out[0]
    out = await ha.say(FRIEND, kb.OLD_NOTIFY)                     # старая кнопка тоже работает
    assert "Настройки" in out[0]
    await ha.press(FRIEND, "nt:weekly")
    await ha.press(FRIEND, "nt:remind")
    await ha.press(FRIEND, "nt:salary")
    out = await ha.say(FRIEND, "двести")
    assert "Не понял" in out[0]
    out = await ha.say(FRIEND, "250к")
    assert "250 000 ₸" in out[0]
    me = await ha.db.get_user(FRIEND)
    assert not me.weekly and not me.remind and me.min_salary == 250_000


# ---------- итоги недели и советы по резюме ----------
async def test_weekly_report_and_tips(ha, ai_service, outbox, fake_ai):
    await friend(ha.db, profile="Junior SOC")
    await ha.db.set_about(FRIEND, "Студент, знаю Linux")
    for i in range(6):
        await push(ai_service, 10 + i, f"SOC аналитик {i}. Python. Зарплата {300 + i * 20} 000 тг")
    await ha.press(FRIEND, f"v:a:{GROUP}:10")
    outbox.items.clear()
    assert await ai_service.send_weekly(FRIEND)
    await ai_service.sender.join()
    rep = outbox.to(FRIEND)[0]
    assert "Итоги недели" in rep.text and "Прислал вакансий: <b>6</b>" in rep.text
    assert "Linux · 6" in rep.text and "SIEM · 6" in rep.text and "медиана" in rep.text
    assert "Откликов за неделю: <b>1</b>" in rep.text
    cb = [b.callback_data for row in rep.markup.inline_keyboard for b in row]
    assert cb == ["wk:top", "cv:tips"]

    out = await ha.press(FRIEND, "cv:tips")
    assert any("Чего не хватает" in t and "SIEM" in t and "Студент, знаю Linux." in t for t in out)
    assert fake_ai.tips_args[1] == 6
    out = await ha.press(FRIEND, "wk:top")
    assert any("Лучшие вакансии недели" in t and "вы откликнулись" in t for t in out)


async def test_weekly_skips_empty_users(ha, ai_service):
    await friend(ha.db)
    assert not await ai_service.send_weekly(FRIEND)


async def test_admin_weekly_mentions_new_groups(ha, ai_service, outbox):
    await ha.db.add_user(ADMIN, "Админ")
    await ha.db.add_source(GROUP, "IT Jobs", "itjobs")
    await ha.db.add_words(ADMIN, INCLUDE, ["soc"])
    await push(ai_service, 1, "SOC аналитик")
    for _ in range(3):
        await ha.db.note_candidate("new_jobs_kz")
    assert await ai_service.send_weekly(ADMIN)
    await ai_service.sender.join()
    assert "/suggest" in outbox.to(ADMIN)[-1].text


# ---------- собеседование ----------
async def test_interview_prep_button(ha, ai_service):
    await friend(ha.db)
    await push(ai_service, 5, "SOC аналитик, писать @hr")
    out = await ha.press(FRIEND, f"v:p:{GROUP}:5")
    assert any("Коротко о себе" in t for t in out)               # сначала «о себе»
    out = await ha.say(FRIEND, "Студент AITU, знаю Linux и сети")
    assert any("Подготовка к собеседованию" in t and "Tell me about yourself" in t for t in out)
    out = await ha.press(FRIEND, f"v:p:{GROUP}:5")
    assert any("Что спросить у работодателя" in t for t in out)


# ---------- новые группы ----------
async def test_candidates_suggest_and_join(ha):
    db = ha.db
    await db.add_source(GROUP, "IT Jobs", "itjobs")
    for _ in range(2):
        await db.note_candidate("it_jobs_kz")
        await db.note_candidate("hr_anna")
    await db.note_candidate("kz_devops", forwarded=True)
    await db.note_candidate("itjobs", forwarded=True)            # уже источник — не предлагаем
    await db.note_candidate("once_only")                         # одна ссылка — мало
    out = await ha.say(ADMIN, "/suggest")
    assert "Канал kz_devops" in out[0] and "Канал it_jobs_kz" in out[0]
    assert "hr_anna" not in out[0] and "once_only" not in out[0] and "itjobs" not in out[0].replace("it_jobs", "")
    assert (await db.get_candidate("hr_anna"))["status"] == "skip"
    await ha.press(ADMIN, "cand:h:it_jobs_kz")
    assert (await db.get_candidate("it_jobs_kz"))["status"] == "hidden"
    out = await ha.press(ADMIN, "cand:j:kz_devops")
    assert ha.reader.joined == "kz_devops"
    assert any("добавлена" in t for t in out)
    assert -100777 in {s.chat_id for s in await db.list_sources()}


async def test_reader_collects_candidates(db):
    from telethon import types
    from jobbot.reader import Reader
    reader = Reader.__new__(Reader)
    reader.db = db
    chan = types.Channel(id=5, title="KZ IT", photo=types.ChatPhotoEmpty(), date=None, username="KZ_IT_Jobs",
                         access_hash=1)
    msg = SimpleNamespace(message="Ещё вакансии: t.me/devjobs_kz и t.me/hr_anna/3",
                          forward=SimpleNamespace(chat=chan),
                          entities=[types.MessageEntityTextUrl(offset=0, length=3, url="https://t.me/secjobs")])
    await reader._collect(msg)
    names = {r["username"]: r for r in await db._all("SELECT * FROM candidates")}
    assert set(names) == {"kz_it_jobs", "devjobs_kz", "hr_anna", "secjobs"}
    assert names["kz_it_jobs"]["forwards"] == 1


# ---------- сайты (RSS) ----------
RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>We Work Remotely: DevOps</title>
<item><title>Acme: Junior Security Engineer</title><region>Anywhere in the World</region>
<link>https://weworkremotely.com/remote-jobs/acme-1</link><guid>acme-1</guid><pubDate>{fresh}</pubDate>
<description>&lt;p&gt;SOC analyst, Linux, SIEM&lt;/p&gt;</description></item>
<item><title>Big: SOC Lead</title><region>USA Only</region><link>https://x/2</link><guid>big-2</guid>
<pubDate>{fresh}</pubDate><description>SOC</description></item>
<item><title>Old: SOC analyst</title><region>Anywhere</region><link>https://x/3</link><guid>old-3</guid>
<pubDate>{old}</pubDate><description>SOC</description></item>
</channel></rss>"""


def rss_bytes(fresh_ts, old_ts):
    from email.utils import formatdate
    return RSS.format(fresh=formatdate(fresh_ts), old=formatdate(old_ts)).encode()


async def test_feed_items_delivered_with_site_link(db, service, outbox):
    await friend(db)
    assert await seed_feeds(db) == 3 and await seed_feeds(db) == 0
    feed = (await db.list_feeds())[0]
    data = rss_bytes(now() - 3600, now() - 2 * 86400 - 3600)   # третья — старше 2 дней: в базу, но не присылаем

    async def fetch(url):
        return data

    n = await read_feed(db, service, feed, lookback_days=3, fetch=fetch)
    await service.sender.join()
    texts = [i for i in outbox.to(FRIEND)]
    assert n == 1 and len(texts) == 1                           # «только США» и старое не прислали
    item = texts[0]
    assert "🌐 We Work Remotely" in item.text and "вакансия на сайте" in item.text
    assert item.link == "https://weworkremotely.com/remote-jobs/acme-1"
    assert "Junior Security Engineer" in item.text and "🏢 Acme" in item.text
    feed = (await db.list_feeds())[0]
    assert feed["last_ok"] and feed["items"] == 1
    # повторное чтение — без повторов
    assert await read_feed(db, service, feed, lookback_days=3, fetch=fetch) == 0
    # «Что нашлось» тоже видит вакансии с сайтов
    assert any(m.chat_id < FEED_BASE for m in await db.recent_messages(now() - 86400))


async def test_feed_error_is_reported_once(db, service, outbox):
    from jobbot.feeds import FeedError
    await db.add_feed("https://bad.example/rss", "Плохой сайт")

    async def broken(url):
        raise FeedError("сайт ответил 500")

    for _ in range(2):
        feed = (await db.list_feeds())[0]
        await read_feed(db, service, feed, 3, fetch=broken)
    await service.sender.join()
    assert len([i for i in outbox.items if "не читается" in i.text]) == 1


def test_region_rules():
    assert region_ok("") and region_ok("Anywhere in the World") and region_ok("Worldwide")
    assert not region_ok("USA Only") and not region_ok("Europe") and region_ok("EMEA")


def test_atom_feed():
    title, items = parse_feed(b'<feed xmlns="http://www.w3.org/2005/Atom"><title>Jobs</title><entry>'
                              b'<title>Pentester</title><link href="https://a/1"/><id>u1</id>'
                              b'<updated>2026-12-09T10:00:00Z</updated><summary>Remote</summary></entry></feed>')
    assert title == "Jobs" and items[0].link == "https://a/1" and items[0].text.startswith("Pentester")


async def test_admin_feeds_menu(ha):
    await seed_feeds(ha.db)
    out = await ha.say(ADMIN, "/feeds")
    assert "We Work Remotely" in out[0] and "Remotive" in out[0]
    feed_id = (await ha.db.list_feeds())[0]["id"]
    await ha.press(ADMIN, f"fd:del:{feed_id}")
    assert len(await ha.db.list_feeds()) == 2
    out = await ha.press(ADMIN, "fd:rec")
    assert any("Рекомендованные" in t for t in out)
    await ha.press(ADMIN, "fd:r:0")
    assert len(await ha.db.list_feeds()) == 3


async def test_old_applied_get_reminders_after_upgrade(tmp_path):
    """База от прошлой версии (отклики без напоминаний) после обновления тоже получает «Ответили?»."""
    import sqlite3
    from jobbot.db import Database
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE applied (user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, "
                      "message_id INTEGER NOT NULL, applied_at INTEGER NOT NULL, "
                      "PRIMARY KEY (user_id, chat_id, message_id));"
                      "INSERT INTO applied VALUES (2, -100555, 7, 1000);")
    con.commit()
    con.close()
    d = Database(path)
    await d.connect()
    row = (await d._all("SELECT * FROM applied"))[0]
    assert row["remind_at"] == 1000 + 6 * 86400 and row["stage"] == ""
    await d.close()


async def test_download_reads_whole_feed_in_chunks():
    """Лента приходит кусками — должны прочитать целиком, а не первый кусок."""
    from aiohttp import web
    from jobbot.feeds import download
    big = rss_bytes(now(), now()) * 1 + b"<!--" + b"x" * 300_000 + b"-->"

    async def handler(request):
        resp = web.StreamResponse()
        await resp.prepare(request)
        for i in range(0, len(big), 7000):
            await resp.write(big[i:i + 7000])
        await resp.write_eof()
        return resp

    app = web.Application()
    app.router.add_get("/rss", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        data = await download(f"http://127.0.0.1:{port}/rss")
    finally:
        await runner.cleanup()
    assert data == big
    title, items = parse_feed(data)
    assert len(items) == 3


def test_salary_mixed_periods_not_inflated():
    from types import SimpleNamespace as NS
    info = NS(salary_min=35000, salary_max=800000, currency="KZT", salary_period="day", salary="")
    s = salary_of(info)
    assert s.low == 770_000 and s.high == 800_000
    assert parse_salary("от 35000 ₸ в день до 800000 ₸ в месяц").high <= 1_000_000


def test_long_profile_is_not_cut_for_ai():
    from jobbot.ai import ANALYZE_SYSTEM, PROFILE_CHARS
    assert PROFILE_CHARS >= 1000
    assert "не подходит: X" in ANALYZE_SYSTEM
