"""Робот нажимает все кнопки подряд на всех экранах, как любопытный человек.

FakeTelegram при этом проверяет каждое сообщение: разметку, длину, кнопки. Ни одна кнопка не должна
молчать, падать или попадать в «кнопка из старого сообщения»."""
import random

import pytest
from aiogram.methods import AnswerCallbackQuery

from jobbot.db import now
from jobbot.filters import INCLUDE
from jobbot.service import Incoming

from .harness import ADMIN, FRIEND, Harness

GROUP = -1001234567890
TRICKY = [
    "🔥🔥 Вакансия: <b>SOC</b> аналитик & Co!!! Астана. З/п 400 000 – 500 000 тг, писать @hr_kaspi",
    "SOC " + "очень длинное описание обязанностей и требований " * 120,
    "#вакансия #soc\n\nТребуется: SOC инженер (L2) \"ночь\"\nhttps://example.com/<job>?a=1&b=2 +7 701 123 45 67",
    "SOC, 50 000 в день без опыта, пишите hr@mail.kz",
    "SOC\n" * 200,
    "ТОО «Ромашка» ищет SOC аналитика удалённо, junior, python",
    "SOC стажёр в Алматы, Шымкент, Караганда, Актобе",
    "s o c SOC 👩‍💻👨‍👩‍👧‍👦 эмодзи 𝕊𝕆ℂ зарплата $1500",
]


async def world(h, uid, theme="on"):
    db = h.db
    await db.add_source(GROUP, "IT <Jobs> & Co", "itjobs")
    await db.add_source(-100999, "Закрытая группа", None)
    await db.set_source_error(-100999, "Нет доступа: <ChannelPrivate>")
    await db.add_user(uid, "Имя <b>Хитрое</b> & Ко")
    await db.add_words(uid, INCLUDE, ["soc"])
    await db.set_about(uid, "Студент <AITU>, знаю Linux & сети")
    await db.update_user(uid, theme=theme, goal="Работа & <отдых>")
    await h.service.refresh_profile(uid)
    for i, text in enumerate(TRICKY * 2, 1):
        await h.service.ingest(Incoming(GROUP, i, now() - 4000 + i, text + (f"\nвариант {i * 7717}" * (i > 8))))
    await h.service.deliver([await db.get_message(GROUP, i) for i in (1, 2)])
    await db.toggle_applied(uid, GROUP, 1)
    await db.save_vacancy(uid, GROUP, 2)
    await db.add_feed("https://example.com/rss", "Сайт <X>")
    await db.feed_result(1, False, "ошибка <500>")
    for _ in range(3):
        await db.note_candidate("new_jobs_kz")


SKIP = ("adm:backup",)
STARTS = {"user": ("/menu", "/jobs", "/search", "/settings", "/help", "/applied", "/profile"),
          "admin": ("/admin", "/menu")}


async def crawl(h, uid, starts, steps, seed):
    rnd = random.Random(seed)
    pressed: dict[str, int] = {}
    for start in starts:
        await h.say(uid, start)
    for step in range(steps):
        options = [(m, b) for m in h.visible(uid)[-6:] if m.reply_markup
                   for row in m.reply_markup.inline_keyboard for b in row
                   if b.callback_data and b.callback_data not in SKIP]
        if not options or step % 40 == 39:
            if await h.db.get_user(uid) is None:
                await world(h, uid)
            await h.say(uid, rnd.choice(starts))
            continue
        least = min(pressed.get(kind(b.callback_data), 0) for _, b in options)      # где ещё не были — туда
        m, b = rnd.choice([o for o in options if pressed.get(kind(o[1].callback_data), 0) == least])
        pressed[kind(b.callback_data)] = pressed.get(kind(b.callback_data), 0) + 1
        before = len(h.session.requests)
        toasts = len(h.session.toasts)
        await h.press(uid, b.callback_data, m)
        done = h.session.requests[before:]
        assert any(isinstance(r, AnswerCallbackQuery) for r in done), f"кнопка «{b.text}» крутится без ответа"
        assert "старого сообщения" not in " ".join(h.session.toasts[toasts:]), f"«{b.text}» ({b.callback_data})"
        h.session.messages = dict(list(h.session.messages.items())[-30:])
    return pressed


def kind(data: str) -> str:
    """Вид кнопки без номеров: b:l:top:3 → b:l:top."""
    return ":".join(p for p in data.split(":") if not p.lstrip("-").isdigit())


@pytest.mark.parametrize("seed", range(4))
async def test_user_presses_everything(db, ai_service, sender, seed):
    h = Harness(db, ai_service, sender)
    await world(h, FRIEND, theme="on" if seed % 2 else "off")
    if seed == 3:
        await db.update_user(FRIEND, access_until=now() + 86400)
    pressed = await crawl(h, FRIEND, STARTS["user"], 400, seed)
    assert len(pressed) > 90, sorted(pressed)
    await sender.join()


@pytest.mark.parametrize("seed", range(2))
async def test_user_without_ai(db, service, sender, seed):
    h = Harness(db, service, sender)
    await world(h, FRIEND, theme="on")
    assert len(await crawl(h, FRIEND, STARTS["user"], 300, seed)) > 70


@pytest.mark.parametrize("seed", range(2))
async def test_admin_presses_everything(db, ai_service, sender, seed):
    h = Harness(db, ai_service, sender)
    ai_service.admin_username = "boss"
    await world(h, ADMIN)
    await db.add_user(FRIEND, "Друг <3")
    await db.add_payment("c1", FRIEND, 100, 30)
    pressed = await crawl(h, ADMIN, STARTS["admin"], 400, seed)
    assert len([p for p in pressed if p.startswith(("adm", "mg", "fd", "cand", "srcdel", "udel"))]) > 25, sorted(pressed)


ADMIN_BUTTONS = ("adm:home", "adm:src:0", "adm:invite", "adm:inv:30", "adm:u:0", f"adm:uc:{ADMIN}:0", f"adm:ud:{FRIEND}:0:3650",
                 f"udel:{ADMIN}", f"udelok:{ADMIN}", "adm:cast", "adm:castok", "adm:rent", "adm:tr:14", "adm:pr:1",
                 "adm:prown", "adm:ny:off", "adm:backup", "srcdel:1", "adm:mygroups:0")
ADMIN_COMMANDS = ("/admin", "/invite 30", "/users", f"/deluser {ADMIN}", "/groups", "/addgroup @x", "/stats", "/backup",
                  "/feeds", "/suggest", "/mygroups")


@pytest.mark.parametrize("who", ["user", "expired", "stranger"])
async def test_no_way_into_admin_panel(db, ai_service, sender, outbox, who):
    h = Harness(db, ai_service, sender)
    await db.add_user(ADMIN, "Админ")
    if who != "stranger":
        await world(h, FRIEND)
        await db.update_user(FRIEND, access_until=now() - 5 if who == "expired" else now() + 86400)
    before = await db.get_user(FRIEND)
    price, theme = ai_service.stars_price, ai_service.theme_default
    texts = []
    for data in ADMIN_BUTTONS:
        texts += await h.press(FRIEND, data) or []
    for command in ADMIN_COMMANDS:
        texts += await h.say(FRIEND, command) or []
    await sender.join()
    assert not any(w in t for t in texts for w in ("Управление ботом", "Аренда", "?start=", "Рассылка", "Статистика"))
    assert await db.get_user(ADMIN) and (ai_service.stars_price, ai_service.theme_default) == (price, theme)
    after = await db.get_user(FRIEND)
    assert (after and after.access_until) == (before and before.access_until)
    assert len(await db.list_sources()) == (0 if who == "stranger" else 2)


async def test_expired_user_sees_no_vacancies(db, ai_service, sender):
    h = Harness(db, ai_service, sender)
    await world(h, FRIEND)
    await db.update_user(FRIEND, access_until=now() - 5)
    texts = []
    for data in ("b:l:new:0", "b:l:top:0", "b:o:top:0", "n:b:o:pack:0", f"v:d:{GROUP}:1", f"v:p:{GROUP}:1", "ny:gift", "ny:v:1"):
        texts += await h.press(FRIEND, data) or []
    for text in ("/jobs", "/search", "ищу работу SOC в Астане", "🔎 Вакансии"):
        texts += await h.say(FRIEND, text) or []
    assert texts and not any("SOC аналитик" in t for t in texts)
    assert all("Доступ закончился" in t for t in texts), texts
