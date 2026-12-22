"""Новогодний режим, срок доступа и оплата, подборки по расписанию, запасные пути отправки."""
import sqlite3
from datetime import datetime, timezone

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerPreCheckoutQuery, RefundStarPayment, SendInvoice, SendMessage, SendPhoto

from jobbot.app import morning_tick, send_item
from jobbot.bot import keyboards as kb
from jobbot.db import Database, now
from jobbot.filters import INCLUDE
from jobbot.sender import Outgoing
from jobbot.service import Incoming, VacancyService
from jobbot.theme import AUTO, OFF, ON, in_season, next_year, resolve

from .harness import ADMIN, FRIEND, STRANGER, Harness, code_in

GROUP = -100555


def ts(*args) -> int:
    """Время по Астане → unix."""
    return int(datetime(*args, tzinfo=timezone.utc).timestamp()) - 5 * 3600


@pytest.fixture
async def h(db, service, sender):
    return Harness(db, service, sender)


async def friend(h, **fields):
    await h.db.add_source(GROUP, "IT Jobs", "itjobs")
    await h.db.add_user(FRIEND, "Асель Серик")
    await h.db.add_words(FRIEND, INCLUDE, ["soc"])
    if fields:
        await h.db.update_user(FRIEND, **fields)


# ---------- новогодний режим ----------
def test_season_and_choice():
    from datetime import date
    assert not in_season(date(2026, 12, 9)) and in_season(date(2026, 12, 10)) and in_season(date(2027, 1, 14))
    assert not in_season(date(2027, 1, 15))
    assert next_year(date(2026, 12, 22)) == 2027 == next_year(date(2027, 1, 5))
    d = date(2026, 12, 22)
    assert resolve("", AUTO, d).ny and not resolve(OFF, AUTO, d).ny and not resolve("", OFF, d).ny
    assert resolve(ON, OFF, date(2026, 6, 1)).ny                   # личный выбор важнее общего правила
    assert "10 дней" in resolve("", AUTO, d).countdown()
    assert "завтра" in resolve("", AUTO, date(2026, 12, 31)).countdown()
    assert "С Новым 2027" in resolve("", AUTO, date(2027, 1, 1)).countdown()


async def test_newyear_screens(h):
    h.service.clock = lambda: ts(2026, 12, 22, 12)
    await friend(h, theme=OFF)
    await h.say(FRIEND, "/menu")
    assert "Новый год" not in " ".join(h.labels(FRIEND))
    await h.press(FRIEND, "nt:theme")                              # включили для себя
    assert (await h.db.get_user(FRIEND)).theme == ON
    assert any(isinstance(r, SendPhoto) for r in h.session.requests)
    assert h.session.keyboards[FRIEND].keyboard[0][0].text == kb.NY_FEED
    await h.say(FRIEND, kb.NY_MENU)
    assert "До Нового года 10 дней" in h.screen(FRIEND)
    await h.tap(FRIEND, "🎄 Новый год")
    await h.tap(FRIEND, "Предсказание")
    first = h.screen(FRIEND)
    await h.tap(FRIEND, "‹ Новый год")
    await h.tap(FRIEND, "Предсказание")
    assert h.screen(FRIEND) == first                               # в один день — одно и то же
    h.service.clock = lambda: ts(2026, 12, 24, 12)
    await h.press(FRIEND, "ny:fate")
    assert h.screen(FRIEND) != first
    await h.press(FRIEND, "ny:goal")
    await h.say(FRIEND, "Стать <пентестером>")
    assert (await h.db.get_user(FRIEND)).goal == "Стать <пентестером>"
    await h.press(FRIEND, "ny:year")
    assert "Ваш 2026 год" in h.screen(FRIEND)
    await h.press(FRIEND, "ny:gift")
    assert "Подарок на 24.12" in h.screen(FRIEND)
    await h.press(FRIEND, "ny:off")
    assert (await h.db.get_user(FRIEND)).theme == OFF
    assert h.session.keyboards[FRIEND].keyboard[0][0].text == kb.BTN_FEED


async def test_admin_rule_for_all(h):
    h.service.clock = lambda: ts(2026, 12, 22, 12)
    await friend(h)
    await h.say(ADMIN, "/admin")
    await h.tap(ADMIN, "Новый год")
    await h.tap(ADMIN, "Выключен")
    assert not h.service.theme_for(await h.db.get_user(FRIEND)).ny
    again = VacancyService(h.db, h.service.sender, admin_id=ADMIN)      # правило переживает перезапуск
    await again.load_options()
    assert again.theme_default == OFF


async def test_greeting_once_on_january_1(h, outbox):
    await friend(h, goal="Оффер")
    await h.db.add_user(STRANGER, "")
    await h.db.update_user(STRANGER, theme=OFF)
    for t in (ts(2026, 12, 31, 23), ts(2027, 1, 1, 3), ts(2027, 1, 1, 10), ts(2027, 1, 1, 11), ts(2027, 1, 2, 10)):
        h.service.clock = lambda t=t: t
        await morning_tick(h.db, h.service, h.settings)
    await h.service.sender.join()
    got = [i for i in outbox.items if "Новым 2027" in i.text]
    assert [i.chat_id for i in got] == [FRIEND] and "Асель, с" in got[0].text and "Оффер" in got[0].text
    assert got[0].photo and got[0].effect


# ---------- срок доступа ----------
async def test_access_expires_and_returns(h, outbox):
    await friend(h, access_until=now() + 86400)
    h.service.clock = lambda: ts(2030, 1, 1, 12)                    # часы сервиса только для «сейчас день»
    assert (await h.db.active_users()).get(FRIEND)
    await h.db.update_user(FRIEND, access_until=now() - 10)
    h.service.clock = now
    m = await h.service.ingest(Incoming(GROUP, 1, now(), "SOC аналитик"))
    assert await h.service.deliver([m]) == 0                         # срок вышел — вакансии не приходят
    out = await h.say(FRIEND, kb.BTN_FEED)
    assert "Доступ закончился" in out[0]
    assert "Доступ закончился" in (await h.press(FRIEND, "s:home"))[0]

    code = code_in(await h.say(ADMIN, "/invite 30"))
    out = await h.say(FRIEND, code)
    assert "Готово, спасибо" in out[0] and "ещё 30 дней" in out[0]
    assert "Вакансии" in (await h.say(FRIEND, kb.BTN_FEED))[0] or "вакансии" in h.screen(FRIEND)
    # ссылка с кодом тоже продлевает
    code = code_in(await h.say(ADMIN, "/invite 30"))
    before = (await h.db.get_user(FRIEND)).access_until
    await h.say(FRIEND, f"/start {code}")
    assert (await h.db.get_user(FRIEND)).access_until == before + 30 * 86400


async def test_access_warnings_once(h, outbox):
    noon = ts(2026, 12, 22, 12)
    h.service.clock = lambda: noon
    await friend(h, access_until=noon + 5 * 86400)
    assert await h.service.access_tick() == 0
    await h.db.update_user(FRIEND, access_until=noon + 86400)
    assert await h.service.access_tick() == 1 and await h.service.access_tick() == 0
    await h.db.update_user(FRIEND, access_until=noon - 5)
    assert await h.service.access_tick() == 1 and await h.service.access_tick() == 0
    await h.service.sender.join()
    texts = [i.text for i in outbox.to(FRIEND)]
    assert "ещё 1 день" in texts[0] and "закончился" in texts[1]


async def test_everyone_is_unlimited_by_default(h):
    await friend(h)
    u = await h.db.get_user(FRIEND)
    assert u.access_until == 0 and h.service.has_access(u)
    await h.press(FRIEND, "pay:buy")                                # оплата выключена
    assert not any(isinstance(r, SendInvoice) for r in h.session.requests)


async def test_stars_payment_and_refund(h, outbox):
    await friend(h, access_until=now() - 10)
    await h.press(ADMIN, "adm:rent")
    await h.tap(ADMIN, "Своя цена")
    assert "от 1 до 10000" in (await h.say(ADMIN, "0"))[0]
    await h.say(ADMIN, "150")
    assert h.service.stars_price == 150
    await h.say(FRIEND, "/start")
    await h.tap(FRIEND, "Продлить на 30 дней · 150")
    invoice = [r for r in h.session.requests if isinstance(r, SendInvoice)][-1]
    assert invoice.currency == "XTR" and invoice.prices[0].amount == 150 and invoice.payload == "access:30"

    answer = await h.checkout(FRIEND, 150)
    assert isinstance(answer, AnswerPreCheckoutQuery) and answer.ok
    assert not (await h.checkout(FRIEND, 1)).ok                      # старая цена
    assert not (await h.checkout(STRANGER, 150)).ok                  # незнакомец
    out = await h.paid(FRIEND, 150)
    assert "Готово, спасибо" in out[0]
    until = (await h.db.get_user(FRIEND)).access_until
    assert until > now() + 29 * 86400
    assert await h.paid(FRIEND, 150) == []                           # повторное уведомление не продлевает дважды
    assert (await h.db.get_user(FRIEND)).access_until == until
    await h.service.sender.join()
    assert any("Оплата: 150" in i.text for i in outbox.to(ADMIN))

    await h.press(ADMIN, f"adm:uc:{FRIEND}:0")
    await h.tap(ADMIN, "Вернуть 150")
    await h.tap(ADMIN, "Да, вернуть")
    refund = [r for r in h.session.requests if isinstance(r, RefundStarPayment)][-1]
    assert refund.user_id == FRIEND and refund.telegram_payment_charge_id == "ch1"
    assert not h.service.has_access(await h.db.get_user(FRIEND))


# ---------- когда присылать ----------
async def test_twice_a_day_delivery(h, outbox):
    await friend(h, delivery="twice", digest=True)
    day = (2026, 12, 22)
    h.service.clock = lambda: ts(*day, 9)
    for i in range(1, 6):
        m = await h.service.ingest(Incoming(GROUP, i, now(), f"SOC вакансия {'абвгд'[i - 1]} {i * 7919}"))
        await h.service.deliver([m])
    await h.service.sender.join()
    assert outbox.to(FRIEND) == []
    await morning_tick(h.db, h.service, h.settings)
    h.service.clock = lambda: ts(*day, 10)
    await morning_tick(h.db, h.service, h.settings)
    await morning_tick(h.db, h.service, h.settings)
    await h.service.sender.join()
    got = outbox.to(FRIEND)
    assert len(got) == 1 and "Подборка для вас: 5 вакансий" in got[0].text
    await h.press(FRIEND, "n:b:o:pack:0")
    assert "☰ 1 из 5" in h.labels(FRIEND)
    m = await h.service.ingest(Incoming(GROUP, 9, now(), "SOC поздняя"))
    await h.service.deliver([m])
    h.service.clock = lambda: ts(*day, 18)
    await morning_tick(h.db, h.service, h.settings)
    await h.service.sender.join()
    assert any("поздняя" in i.text for i in outbox.to(FRIEND))


async def test_own_quiet_hours(h, outbox):
    await friend(h, quiet=True, q_from=22, q_to=7)
    h.service.clock = lambda: ts(2026, 12, 22, 23)
    m = await h.service.ingest(Incoming(GROUP, 1, now(), "SOC ночная"))
    await h.service.deliver([m])
    await h.service.flush_pending()
    await h.service.sender.join()
    assert outbox.to(FRIEND) == []
    h.service.clock = lambda: ts(2026, 12, 23, 7)
    assert await h.service.flush_pending() == 1
    await h.service.sender.join()
    assert "За ночь нашлась 1 вакансия" in outbox.to(FRIEND)[0].text


# ---------- отправка: мелкая ошибка не стоит вакансии ----------
class PickyBot:
    """Отклоняет сообщение, пока в нём есть то, что ему не нравится."""

    def __init__(self, error, bad):
        self.error, self.bad, self.sent = error, bad, []

    async def send_message(self, chat_id, text, **kw):
        if self.bad(text, kw):
            raise TelegramBadRequest(SendMessage(chat_id=1, text="x"), self.error)
        self.sent.append((text, kw))

    async def send_photo(self, *a, **kw):
        raise FileNotFoundError("нет картинки")


async def test_send_falls_back():
    link = kb.markup([[kb.url_btn("x", "https://bad.example")], [kb.btn("👎", "v:n:1:1")]])
    bot = PickyBot("BUTTON_URL_INVALID", lambda t, kw: any(
        b.url for row in kw["reply_markup"].inline_keyboard for b in row))
    await send_item(bot, Outgoing(1, "текст", markup=link))
    assert len(bot.sent) == 1 and len(bot.sent[0][1]["reply_markup"].inline_keyboard) == 1

    bot = PickyBot("can't parse entities", lambda t, kw: "parse_mode" not in kw)
    await send_item(bot, Outgoing(1, "<b>SOC</b> &amp; Co"))
    assert bot.sent[0][0] == "SOC & Co"

    bot = PickyBot("", lambda t, kw: "message_effect_id" in kw)
    await send_item(bot, Outgoing(1, "с новым годом", photo="p", effect="1"))
    assert bot.sent[0][0] == "с новым годом"

    bot = PickyBot("chat not found", lambda t, kw: True)
    with pytest.raises(TelegramBadRequest):
        await send_item(bot, Outgoing(1, "текст"))


async def test_unsent_returns_after_restart(db, outbox):
    """Бот остановили с полной очередью — вакансии придут после запуска."""
    from jobbot.sender import Sender
    s = Sender(outbox.send)                                         # очередь не запущена
    svc = VacancyService(db, s, admin_id=ADMIN)
    await db.add_source(GROUP, "IT Jobs", "itjobs")
    await db.add_user(FRIEND, "Друг")
    await db.add_words(FRIEND, INCLUDE, ["soc"])
    m = await svc.ingest(Incoming(GROUP, 1, now(), "SOC аналитик"))
    await svc.deliver([m])
    assert await db.was_sent(FRIEND, m)
    assert await s.give_back() == 1
    assert not await db.was_sent(FRIEND, m)


# ---------- обновление базы прошлой версии ----------
async def test_previous_version_database(tmp_path, sender):
    """База из версии, которая сейчас работает на сервере: ничего не теряется, рядом появляется копия."""
    path = tmp_path / "bot.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', joined_at INTEGER NOT NULL,
            paused INTEGER NOT NULL DEFAULT 0, invite_code TEXT, profile TEXT NOT NULL DEFAULT '',
            about TEXT NOT NULL DEFAULT '', quiet INTEGER NOT NULL DEFAULT 1, digest INTEGER NOT NULL DEFAULT 1,
            weekly INTEGER NOT NULL DEFAULT 1, remind INTEGER NOT NULL DEFAULT 1, min_salary INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE keywords (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id)
            ON DELETE CASCADE, kind TEXT NOT NULL, word TEXT NOT NULL, UNIQUE (user_id, kind, word));
        CREATE TABLE invites (code TEXT PRIMARY KEY, created_at INTEGER NOT NULL, used_by INTEGER, used_at INTEGER);
        CREATE TABLE dislikes (user_id INTEGER NOT NULL, text_hash TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL, PRIMARY KEY (user_id, text_hash));
        INSERT INTO users(id, name, joined_at, profile, about, min_salary)
            VALUES (2, 'Друг', 100, 'Junior SOC в Астане', 'Студент', 200000);
        INSERT INTO keywords(user_id, kind, word) VALUES (2, 'include', 'soc'), (2, 'required', 'астана*'),
            (2, 'exclude', 'senior');
        INSERT INTO invites VALUES ('ABCDEF12', 1, NULL, NULL);
        INSERT INTO dislikes VALUES (2, 'h1', 'Менеджер', 1);
    """)
    con.commit()
    con.close()

    db = Database(path)
    await db.connect()
    u = await db.get_user(2)
    assert (u.profile, u.wish, u.about, u.min_salary, u.access_until, u.delivery) == \
        ("Junior SOC в Астане", "Junior SOC в Астане", "Студент", 200000, 0, "now")
    flt = await db.get_filter(2)
    assert (flt.include, flt.required, flt.exclude) == (["soc"], ["астана*"], ["senior"])
    assert await db.recent_dislikes(2) == ["Менеджер"]
    svc = VacancyService(db, sender, admin_id=ADMIN)
    await svc.refresh_profile(2)                                    # AI выключен — слова на месте
    h = Harness(db, svc, sender)
    assert "Астана" in (await h.say(2, kb.OLD_FILTERS))[0]
    assert "Доступ открыт" in (await h.say(9, "/start ABCDEF12"))[0]     # старое приглашение работает
    await db.close()

    copy = sqlite3.connect(tmp_path / "bot.before-upgrade.db")
    assert copy.execute("SELECT name FROM users").fetchall() == [("Друг",)]
    copy.close()
    db = Database(path)                                             # второй запуск: копия не перезаписывается
    stamp = (tmp_path / "bot.before-upgrade.db").stat().st_mtime_ns
    await db.connect()
    assert (tmp_path / "bot.before-upgrade.db").stat().st_mtime_ns == stamp
    await db.close()
