"""Отклики от имени владельца на поддельном аккаунте Telegram: настоящих сообщений никто не получает."""
import asyncio
import random
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from telethon import types
from telethon.errors import (
    FloodWaitError,
    ForbiddenError,
    FrozenMethodInvalidError,
    PeerFloodError,
    UserPrivacyRestrictedError,
)

from jobbot import outreach as engine
from jobbot.bot import outreach as screens
from jobbot.bot.common import IsAdmin
from jobbot.config import ROOT
from jobbot.cv import CV_NAME
from jobbot.db import Database
from jobbot.filters import INCLUDE
from jobbot.outreach import Outreach, outreach_loop
from jobbot.service import Incoming, VacancyService

from .harness import ADMIN, FRIEND, Harness

GROUP = -1001234567890
PDF = b"%PDF-1.7\n" + b"x" * 500 + b"\nstartxref\n10\n%%EOF\n"
HOUR, DAY = 3600, 86400


class Clock:
    """Часы, которые переводит тест. Начало — сегодня в 12:00 по Астане."""

    def __init__(self, hour=12):
        self.t = 0
        self.at(hour)

    def at(self, hour, minute=0, days=0):
        d = datetime.now(timezone.utc) + timedelta(hours=5)
        start = int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()) - 5 * HOUR
        self.t = start + days * DAY + hour * HOUR + minute * 60

    def __call__(self):
        return self.t


class World:
    def __init__(self, h, clock, ai, outbox):
        self.h, self.clock, self.ai, self.outbox = h, clock, ai, outbox
        self.o, self.db, self.account = h.outreach, h.db, h.account
        self.n = 0

    async def vacancy(self, contact="hr_kaspi", text="", score=9, analyzed=True, person=True, date=0, unique=True):
        """Вакансия в базе, уже оценённая AI (как после обычной работы бота)."""
        self.n += 1
        text = text or f"SOC аналитик номер {'абвгдежзиклмн'[self.n % 13] * 4}. Астана, работа в офисе. Писать @{contact}"
        if person and contact and contact.lower() not in self.account.people:
            self.account.person(contact)
        m = await self.h.service.ingest(Incoming(GROUP, self.n, date or self.clock() - HOUR, text))
        self.ai.scores[ADMIN] = score
        user = await self.db.get_user(ADMIN)
        if analyzed:
            await self.h.service.ai_info(m, {ADMIN: user})
        else:
            await self.db.put_score(ADMIN, m.text_hash, user.profile_ver, score, "тест")
        return m

    async def ticks(self, n=1, step=310):
        """Прошло n раз по пять минут."""
        for _ in range(n):
            await self.o.tick()
            self.clock.t += step
        await self.h.service.sender.join()

    async def told(self) -> str:
        """Что бот написал владельцу сам (не в ответ на кнопку)."""
        await self.h.service.sender.join()
        return "\n".join(i.text for i in self.outbox.to(ADMIN))

    async def ready(self, count=1, **kw):
        """Готовые отклики в пачке."""
        for i in range(count):
            await self.vacancy(f"hr_person{i}", **kw)
        await self.o.build_pack()
        return await self.o.drafts()

    async def send_all(self):
        """«🚀 Отправить все» под свежим списком."""
        return await self.h.press(ADMIN, f"otk:all:{self.o.stamp(await self.o.shown())}:{self.o.mode}")


@pytest.fixture
async def w(db, sender, fake_ai, outbox):
    clock = Clock()
    fake_ai.contact = "text"
    service = VacancyService(db, sender, admin_id=ADMIN, ai=fake_ai, ai_min_score=5, clock=clock, theme_default="off")
    h = Harness(db, service, sender)
    h.outreach.rnd = random.Random(1)
    await db.add_source(GROUP, "IT Jobs", "itjobs")
    await db.add_user(ADMIN, "Владелец")
    await db.add_user(FRIEND, "Друг")
    await db.add_words(ADMIN, INCLUDE, ["soc"])
    await db.set_about(ADMIN, "Студент, знаю Linux и сети. Английский B1.")
    await db.set_profile(ADMIN, "Ищу SOC")
    h.outreach.cv.save("ru", PDF)
    return World(h, clock, fake_ai, outbox)


async def real(w):
    """Владелец сам включил настоящую отправку."""
    await w.h.press(ADMIN, "otk:mode")
    await w.h.tap(ADMIN, "Включить настоящую отправку")
    assert w.o.opt.test is False


# ---------- пачка ----------
async def test_daily_pack(w):
    await w.vacancy("hr_kaspi", score=9)
    await w.vacancy("hr_halyk", score=8)
    await w.vacancy("hr_weak", score=7)                                    # ниже 8 не берём
    await w.vacancy("hr_old", score=10, date=w.clock() - 3 * DAY - 60)      # старше 3 дней
    w.clock.at(17, 50)
    await w.ticks()
    assert "отклики готовы" not in await w.told()
    w.clock.at(18, 1)
    await w.ticks()
    text = await w.told()
    assert "Нашёл 2 вакансии, отклики готовы" in text
    assert "@hr_kaspi" in text and "@hr_halyk" in text and "@hr_weak" not in text and "@hr_old" not in text
    assert text.index("@hr_kaspi") < text.index("@hr_halyk") and "🎯 9" in text      # лучшие — первыми
    assert "Тестовый режим" in text and not w.account.sent
    await w.ticks(5)
    assert (await w.told()).count("отклики готовы") == 1                    # раз в день


async def test_nothing_found_means_silence(w):
    await w.vacancy("hr_weak", score=5)
    w.clock.at(18, 1)
    await w.ticks(3)
    assert await w.told() == ""


async def test_pack_skips_filters_scam_disliked_applied(w):
    await w.vacancy("hr_scam", text="SOC аналитик, 50 000 в день без опыта, писать @hr_scam")
    await w.vacancy("hr_cook", text="Повар в кафе, Астана, писать @hr_cook")
    bad = await w.vacancy("hr_bad")
    await w.db.add_dislike(ADMIN, bad.text_hash, "x")
    done = await w.vacancy("hr_done")
    await w.db.toggle_applied(ADMIN, GROUP, done.message_id)
    ok = await w.vacancy("hr_good")
    await w.db.update_user(ADMIN, min_salary=300_000)
    await w.vacancy("hr_poor", text="SOC аналитик, зарплата 150 000 тенге в месяц, писать @hr_poor")
    await w.o.build_pack()
    assert [a.contact for a in await w.o.drafts()] == ["hr_good"]
    assert (await w.o.drafts())[0].message_id == ok.message_id


async def test_score_without_analysis_is_completed(w):
    """Оценка пришла пачкой, а контакта ещё нет: для пачки бот дочитывает вакансию через AI."""
    await w.vacancy("hr_kaspi", analyzed=False)
    assert await w.o.find(8, deep=False) == []
    assert [f.contact for f in await w.o.find(8, deep=True)] == ["hr_kaspi"]


async def test_pack_buttons_text_edit_remove(w):
    await w.ready(2)
    await w.h.press(ADMIN, "otk:pack")
    assert {"1. 👁 Текст", "✏️ Изменить", "❌ Убрать", "🚀 Отправить все · 2 (тест: мне)", "⛔️ Остановить все отклики"} <= \
        set(w.h.labels(ADMIN))
    await w.h.tap(ADMIN, "👁 Текст")
    assert "Знаю Linux" in w.h.screen(ADMIN) and CV_NAME in w.h.screen(ADMIN) and "@hr_person" in w.h.screen(ADMIN)
    await w.h.tap(ADMIN, "Изменить")
    await w.h.say(ADMIN, "Добрый день! Это мой собственный текст отклика. Резюме во вложении.")
    assert "мой собственный текст" in w.h.screen(ADMIN)
    await w.h.press(ADMIN, "otk:pack")
    await w.h.tap(ADMIN, "❌ Убрать")
    assert "Нашёл 1 вакансию" in w.h.screen(ADMIN)
    await w.o.build_pack()
    assert len(await w.o.drafts()) == 1                                     # убранное больше не предлагаем


async def test_long_own_text_is_shortened(w):
    a = (await w.ready())[0]
    await w.h.press(ADMIN, f"otk:edit:{a.id}")
    said = await w.h.say(ADMIN, "Это длинное предложение про мой опыт. " * 60)
    assert "сократил" in " ".join(said)
    text = (await w.db.get_application(a.id)).text
    assert len(text) <= 900 and text.endswith("опыт.")


async def test_ai_overloaded_pack_is_retried(w):
    await w.vacancy("hr_kaspi")
    w.ai.down = True
    w.clock.at(18, 1)
    await w.ticks()
    assert await w.told() == ""
    w.ai.down = False
    await w.ticks(3)
    assert "отклики готовы" in await w.told()


# ---------- тестовый режим ----------
async def test_test_mode_is_default_and_sends_only_to_me(w):
    assert w.o.opt.test and not w.o.opt.auto and w.o.opt.limit == 5 and w.o.opt.hour == 18
    a = (await w.ready())[0]
    await w.h.press(ADMIN, "otk:pack")
    await w.h.tap(ADMIN, "Отправить все")
    await w.ticks(2)
    [sent] = w.account.sent
    assert sent.to == "me" and sent.file == CV_NAME and sent.path.endswith("ru.pdf")
    assert "ТЕСТ" in sent.text and "@hr_person0" in sent.text and a.text in sent.text      # одно сообщение: и файл, и текст
    assert not await w.db.is_applied(ADMIN, GROUP, a.message_id)             # работодатель ничего не получил
    assert "ничего не отправлено" in await w.told()


async def test_old_test_button_never_sends_for_real(w):
    """Кнопку «тест: мне» нарисовали в тестовом режиме, потом включили настоящий: вслепую не отправляем."""
    a = (await w.ready())[0]
    old = f"otk:all:{w.o.stamp([a])}:t"
    await real(w)
    await w.h.press(ADMIN, old)
    await w.h.press(ADMIN, f"otk:go:{a.id}:t")
    await w.ticks(3)
    assert not w.account.sent and "Режим изменился" in w.h.toast


async def test_approved_as_test_stays_test(w):
    await w.ready()
    await w.send_all()
    await real(w)
    await w.ticks(2)
    assert [s.to for s in w.account.sent] == ["me"]


async def test_back_to_test_mode_catches_the_queue(w):
    await real(w)
    await w.ready()
    await w.send_all()
    await w.h.press(ADMIN, "otk:mode:t")
    await w.ticks(2)
    assert [s.to for s in w.account.sent] == ["me"]


async def during_check(w, action):
    """Сделать что-то ровно в тот момент, когда бот проверяет контакт перед отправкой."""
    check = w.account.get_entity

    async def slow(name):
        await action()
        return await check(name)
    w.account.get_entity = slow


async def test_test_mode_returned_while_contact_is_checked(w):
    """Отклик уже одобрен по-настоящему и бот проверяет контакт, а владелец вернул тестовый режим."""
    await real(w)
    await w.ready()
    await w.send_all()

    async def back():
        await w.h.press(ADMIN, "otk:mode:t")
    await during_check(w, back)
    await w.ticks()
    assert [s.to for s in w.account.sent] == ["me"]


async def test_working_day_ended_while_contact_is_checked(w):
    await real(w)
    a = (await w.ready())[0]
    w.clock.at(18, 59)
    await w.send_all()

    async def late():
        w.clock.at(19, 1)
    await during_check(w, late)
    await w.ticks()
    assert not w.account.sent and (await w.db.get_application(a.id)).status == "approved"


async def test_test_note_fits_with_longest_text_and_name(w):
    name = "n" * 32
    w.account.person(name, first_name="😀" * 60)
    await w.vacancy(name)
    await w.o.build_pack()
    [a] = await w.o.drafts()
    await w.db.move_application(a.id, "draft", text="а" * 900)
    await w.send_all()
    await w.ticks()                                                          # длину проверяет поддельный аккаунт
    assert len(w.account.sent) == 1


async def test_tested_vacancy_can_be_sent_for_real_later(w):
    await w.ready()
    await w.send_all()
    await w.ticks(2)
    await real(w)
    await w.o.build_pack()
    await w.send_all()
    await w.ticks(2)
    assert [s.to for s in w.account.sent] == ["me", "hr_person0"]


# ---------- настоящая отправка ----------
async def test_real_send_marks_applied_and_asks_later(w):
    await real(w)
    a = (await w.ready())[0]
    await w.send_all()
    await w.ticks(2)
    [sent] = w.account.sent
    assert sent.to == "hr_person0" and sent.text == a.text and "ТЕСТ" not in sent.text and "езюме приложено" in sent.text
    assert "Отклик отправлен" in await w.told()
    assert "Мои отклики · 1" in (await w.h.service.applied_view(ADMIN))[0]
    w.clock.t += 7 * DAY
    assert await w.h.service.send_followups() == 1
    assert "Вам ответили?" in await w.told()


async def test_status_is_sending_before_telegram_is_asked(w):
    await real(w)
    a = (await w.ready())[0]
    seen = []

    async def look(request):
        seen.append((await w.db.get_application(a.id)).status)
    w.account.on_send = look
    await w.send_all()
    await w.ticks()
    assert seen == ["sending"]


async def test_daily_limit_is_shared_and_continues_tomorrow(w):
    await real(w)
    w.clock.at(10, 5)
    await w.o.set(limit=10)
    assert len(await w.ready(8)) == 8
    await w.o.set(limit=5)
    await w.send_all()
    await w.ticks(40)
    assert len(w.account.sent) == 5
    assert "исчерпан" in await w.o.eta()
    w.clock.at(10, 1, days=1)
    await w.ticks(20)
    assert len(w.account.sent) == 8 and len({s.to for s in w.account.sent}) == 8


async def test_limit_cannot_exceed_ten(w):
    await w.h.press(ADMIN, "otk:lim:10")
    assert w.o.opt.limit == 10
    for bad in ("11", "0", "999", "-3"):
        await w.h.press(ADMIN, f"otk:lim:{bad}")
    assert w.o.opt.limit == 10
    await w.db.kv_set("outreach", '{"limit": 500}')
    await w.o.load()
    assert w.o.opt.limit == 10 and w.o.opt.test


async def test_pause_and_working_hours(w):
    await real(w)
    await w.ready(3)
    w.clock.at(9, 59)
    await w.send_all()
    assert "начну сегодня в 10:00" in w.h.toast
    await w.ticks(1, step=59)
    assert not w.account.sent
    times = []

    async def note(_):
        times.append(w.clock())
    w.account.on_send = note
    w.clock.at(18, 52)
    await w.ticks(200, step=15)
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert gaps and all(120 <= g <= 330 for g in gaps)
    w.clock.at(19, 0)
    before = len(times)
    await w.ticks(20)
    assert len(times) == before


async def test_same_person_once_in_60_days(w):
    await real(w)
    await w.vacancy("hr_kaspi", text="SOC аналитик в банк, писать @hr_kaspi")
    await w.vacancy("hr_kaspi", text="SOC инженер на завод, обращаться @HR_Kaspi")
    await w.o.build_pack()
    assert len(await w.o.drafts()) == 1                                      # две вакансии одного человека — одна
    await w.send_all()
    await w.ticks(2)
    assert len(w.account.sent) == 1
    m = await w.vacancy("hr_kaspi", text="SOC стажёр в новую команду, писать @hr_kaspi")
    await w.o.build_pack()
    assert not await w.o.drafts()
    await w.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
    assert "за последние 60 дней" in w.h.toast and len(w.account.sent) == 1
    for days, wrote in ((59, True), (61, False)):
        w.clock.at(12, days=days)
        assert await w.db.was_contacted(ADMIN, "hr_kaspi", 0, w.clock() - 60 * DAY, False) is wrote


async def test_same_person_under_new_name(w):
    """Человек сменил @имя, но это тот же аккаунт."""
    await real(w)
    w.account.person("hr_first", id=777)
    await w.vacancy("hr_first")
    await w.o.build_pack()
    await w.send_all()
    await w.ticks(2)
    w.account.person("hr_second", id=777)
    await w.vacancy("hr_second")
    await w.o.build_pack()
    await w.send_all()
    await w.ticks(2)
    assert [s.to for s in w.account.sent] == ["hr_first"] and "уже получал отклик" in await w.told()


async def test_person_i_wrote_myself_is_skipped(w):
    m = await w.vacancy("hr_kaspi")
    await w.db.toggle_applied(ADMIN, GROUP, m.message_id)
    await w.vacancy("hr_kaspi", text="SOC инженер на завод, обращаться @hr_kaspi")
    await w.o.build_pack()
    assert not await w.o.drafts()


# ---------- кому пишем ----------
async def test_invented_contact_is_never_used(w):
    """AI назвал @имя, которого нет в тексте вакансии."""
    w.account.person("hr_invented")
    w.ai.contact = "@hr_invented"
    m = await w.vacancy("", text="SOC аналитик в банк, Астана, подробности в личку")
    await w.o.build_pack()
    assert not await w.o.drafts() and not await w.o.hand()
    await w.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
    assert "нет @имени" in w.h.toast
    text, markup, _ = await w.h.service.card(await w.db.get_user(ADMIN), m)
    assert not any("Откликнуться" in b.text for row in markup.inline_keyboard for b in row)
    # даже если такой отклик как-то попал в очередь, перед отправкой он не пройдёт
    a = await w.db.add_application(m, ADMIN, kind="telegram", contact="hr_invented", text="Здравствуйте!", status="approved", test=0)
    await w.ticks()
    assert not w.account.sent and (await w.db.get_application(a.id)).status == "error"


async def test_similar_name_and_picture_text_do_not_count(w):
    w.ai.contact, w.ai.old_analysis = "@hr_kaspi", True
    m = await w.vacancy("hr_kaspi", text="SOC аналитик, писать @hr_kaspi_bank")
    assert w.o.contact_of(m, await w.h.service.cached_info(m)) is None
    m = await w.vacancy("hr_kaspi", text="SOC аналитик, почта hr_kaspi@mail.kz")
    assert w.o.contact_of(m, await w.h.service.cached_info(m)).kind == "email"          # это почта, а не @имя
    m = await w.vacancy("hr_kaspi", text="SOC аналитик\n\n🖼 Текст с картинки:\nписать @hr_kaspi")
    assert w.o.contact_of(m, await w.h.service.cached_info(m)).kind == "picture"        # только показать владельцу
    await w.o.build_pack()
    assert not await w.o.drafts()


@pytest.mark.parametrize("kind, why", [("bot", "бот"), ("deleted", "удалён"), ("channel", "канал"), ("me", "собственный"),
                                       ("nobody", "нет"), ("paid", "звёзды"), ("premium", "Premium"), ("scam", "мошеннический")])
async def test_only_living_people(w, kind, why):
    await real(w)
    name = "target_name"
    if kind == "channel":
        w.account.channel(name)
    elif kind == "me":
        w.account.people[name] = w.account.me
    elif kind in ("paid", "premium"):
        who = w.account.person(name)
        w.account.needs[who.id] = types.RequirementToContactPaidMessages(50) if kind == "paid" else \
            types.RequirementToContactPremium()
    elif kind != "nobody":
        w.account.person(name, **{kind: True})
    m = await w.vacancy(name, person=False)
    await w.o.build_pack()
    assert not await w.o.drafts()                                            # в пачку не попал
    if kind in ("bot", "channel"):                                           # человек откликнется сам, текст готов
        [a] = await w.o.hand()
        assert a.kind == "link" and why in a.manual and not w.account.sent
        return
    [a] = await w.db.applications(ADMIN, "error")
    assert why in a.note
    b = await w.db.add_application(m, ADMIN, kind="telegram", contact=name, text="Здравствуйте!", status="approved", test=0)
    await w.ticks()                                                          # и перед отправкой проверяется снова
    assert not w.account.sent and why in (await w.db.get_application(b.id)).note
    assert why in await w.told()


async def test_mail_phone_site_only_shown(w):
    w.ai.contact = "hr@kaspi.kz"
    await w.vacancy("", text="SOC аналитик в банк, пишите на hr@kaspi.kz")
    w.ai.contact = "+7 701 123 45 67"
    await w.vacancy("", text="SOC инженер на завод, звонить +7 701 123 45 67")
    w.ai.contact = "https://kaspi.kz/job"
    await w.vacancy("", text="SOC стажёр, анкета https://kaspi.kz/job")
    w.clock.at(18, 1)
    await w.ticks()
    text = await w.told()
    assert "Откликнуться самому · 3" in text and "hr@kaspi.kz" in text and "отклики готовы" not in text
    for a in await w.o.hand():
        assert a.text and await w.o.approve(a)                               # одобрить нельзя
    await w.h.press(ADMIN, "otk:hand")
    mail = next(a for a in await w.o.hand() if a.kind == "email")
    await w.h.press(ADMIN, f"otk:see:{mail.id}")
    assert "hr@kaspi.kz" in w.h.screen(ADMIN) and "Знаю Linux" in w.h.screen(ADMIN)
    await w.h.tap(ADMIN, "Я откликнулся")
    assert len(await w.o.hand()) == 2 and (await w.db.funnel(ADMIN))["total"] == 1
    await w.ticks(3)
    assert not w.account.sent


# ---------- перезапуск посреди отправки ----------
async def restart(w) -> Outreach:
    """Бот перезапустился: память пустая, база та же."""
    o = Outreach(w.h.service, w.o.messenger, w.o.cv, random.Random(2))
    await o.load()
    w.o = o
    w.h.dp["outreach"] = o
    await o.recover()
    return o


async def crash_while_sending(w):
    await real(w)
    a = (await w.ready())[0]
    await w.send_all()
    w.account.hold = asyncio.Event()
    task = asyncio.create_task(w.o.tick())
    while (await w.db.get_application(a.id)).status != "sending":
        await asyncio.sleep(0.01)
    task.cancel()                                                            # сервер выключился в эту секунду
    await asyncio.gather(task, return_exceptions=True)
    w.account.hold = None
    return a


async def test_restart_never_sends_twice(w):
    a = await crash_while_sending(w)
    await restart(w)
    assert "Не знаю, ушёл ли отклик" in await w.told()
    await w.ticks(20)
    w.clock.at(12, days=1)
    await w.ticks(20)
    assert not w.account.sent and (await w.db.get_application(a.id)).status == "sending"


async def test_restart_owner_says_it_was_sent(w):
    a = await crash_while_sending(w)
    await restart(w)
    await w.h.press(ADMIN, f"otk:yes:{a.id}")
    assert (await w.db.get_application(a.id)).status == "sent" and await w.db.is_applied(ADMIN, GROUP, a.message_id)
    await w.h.press(ADMIN, f"otk:again:{a.id}")                              # вторая кнопка уже не действует
    await w.ticks(3)
    assert not w.account.sent


async def test_restart_owner_says_send_again(w):
    """«Нет, отправить» — с тем же номером сообщения: если первое всё-таки дошло, Telegram второе не примет."""
    a = await crash_while_sending(w)
    number = (await w.db.get_application(a.id)).random_id
    await restart(w)
    await w.h.press(ADMIN, f"otk:again:{a.id}")
    await w.ticks(3)
    assert [s.random_id for s in w.account.sent] == [number]
    b = await w.db.get_application(a.id)
    assert b.status == "sent"
    await w.db.move_application(a.id, "sent", status="approved", sent_at=0)
    await w.db.toggle_applied(ADMIN, GROUP, a.message_id)
    await w.ticks(3)
    assert len(w.account.sent) == 1


async def test_restart_owner_drops_it(w):
    a = await crash_while_sending(w)
    await restart(w)
    await w.h.press(ADMIN, f"otk:lost:{a.id}")
    await w.ticks(3)
    assert not w.account.sent and (await w.db.get_application(a.id)).status == "cancelled"


async def test_restart_keeps_queue_pause_and_gives_time_to_cancel(w):
    await real(w)
    await w.ready(2)
    await w.send_all()
    await w.ticks(1, step=30)
    o = await restart(w)
    await w.ticks(3, step=20)
    assert len(w.account.sent) == 1 and o.opt.next_at > w.clock()            # пауза не сбросилась
    await w.ticks(2)
    assert len(w.account.sent) == 2


async def test_lost_connection(w):
    await real(w)
    a = (await w.ready())[0]
    w.account.check_fail = [ConnectionError(), ConnectionError()]            # до отправки: спокойно повторяем
    await w.send_all()
    await w.ticks(2)
    assert not w.account.sent and (await w.db.get_application(a.id)).status == "approved"
    w.account.fail = [ConnectionError()]                                     # во время отправки: спрашиваем
    await w.ticks(4)
    assert not w.account.sent and "Не знаю, ушёл ли отклик" in await w.told()
    assert (await w.db.get_application(a.id)).status == "sending"


# ---------- ограничения Telegram ----------
@pytest.mark.parametrize("error", [PeerFloodError(None), FrozenMethodInvalidError(None)])
async def test_account_limited_stops_everything(w, error):
    await real(w)
    await w.ready(3)
    await w.h.press(ADMIN, "otk:auto:30")
    await w.send_all()
    w.account.fail = [error]
    await w.ticks(5)
    assert not w.account.sent and w.o.opt.stop and not w.o.opt.auto
    assert "Telegram ограничил ваш аккаунт" in await w.told()
    assert not await w.db.applications(ADMIN, "approved", "sending")
    assert len(await w.o.drafts()) == 3                                      # ничего не потерялось
    o = await restart(w)                                                     # сам не возобновляет
    w.clock.at(12, days=1)
    await w.ticks(10)
    assert not w.account.sent and o.opt.stop
    await w.send_all()
    assert "остановлены" in w.h.toast and not await w.db.applications(ADMIN, "approved")
    await w.h.press(ADMIN, "otk:resume")
    await w.h.tap(ADMIN, "Да, включить")
    assert not o.opt.stop and not o.opt.auto


async def test_account_limited_while_checking_contact(w):
    await real(w)
    await w.ready(2)
    await w.send_all()
    w.account.check_fail = [PeerFloodError(None)]
    await w.ticks(3)
    assert not w.account.sent and w.o.opt.stop


async def test_flood_wait_waits_as_asked(w):
    await real(w)
    await w.ready()
    w.clock.at(12)
    await w.send_all()
    w.account.fail = [FloodWaitError(None, capture=3600)]
    start = w.clock()
    await w.ticks(12, step=290)
    assert not w.account.sent and w.clock() - start < 3600 and not w.o.opt.stop
    assert "подождать" in await w.told()
    await w.ticks(3)
    assert len(w.account.sent) == 1


@pytest.mark.parametrize("error, why", [
    (UserPrivacyRestrictedError(None), "личка закрыта"),
    (ForbiddenError(None, "ALLOW_PAYMENT_REQUIRED_25", 403), "звёзды"),
    (ForbiddenError(None, "PRIVACY_PREMIUM_REQUIRED", 403), "Premium")])
async def test_closed_or_paid_chat_is_skipped_and_shown(w, error, why):
    await real(w)
    await w.ready(2)
    await w.send_all()
    w.account.fail = [error]
    await w.ticks(4)
    assert len(w.account.sent) == 1 and not w.o.opt.stop                      # остальные уходят
    assert "Не отправил отклик" in await w.told() and why in await w.told()


# ---------- «Остановить» и «Отмена» ----------
async def test_stop_button_works_at_once(w):
    await real(w)
    await w.ready(3)
    await w.h.press(ADMIN, "otk:auto:30")
    await w.send_all()
    await w.ticks(1)
    await w.h.press(ADMIN, "otk:stop")
    await w.ticks(20)
    assert len(w.account.sent) == 1 and not w.o.opt.auto and len(await w.o.drafts()) == 2
    assert "Остановлено" in w.h.screen(ADMIN)


async def test_stop_while_checking_the_contact(w):
    await real(w)
    a = (await w.ready())[0]
    await w.send_all()
    started, go = asyncio.Event(), asyncio.Event()
    original = w.account.get_entity

    async def slow(name):
        started.set()
        await go.wait()
        return await original(name)
    w.account.get_entity = slow
    task = asyncio.create_task(w.o.tick())
    await started.wait()
    await w.h.press(ADMIN, "otk:stop")
    await task
    assert not w.account.sent and (await w.db.get_application(a.id)).status == "draft"


async def test_stop_in_the_middle_of_sending_asks(w):
    await real(w)
    a = (await w.ready())[0]
    await w.send_all()
    w.account.hold = asyncio.Event()
    task = asyncio.create_task(w.o.tick())
    while (await w.db.get_application(a.id)).status != "sending" or not w.o._flights:
        await asyncio.sleep(0.01)
    await w.h.press(ADMIN, "otk:stop")
    await task
    assert "Не знаю, ушёл ли отклик" in await w.told()


async def test_stop_button_is_on_every_screen(w):
    a = (await w.ready())[0]
    for data in ("otk:home", "otk:pack", "otk:hand", "otk:mode", "otk:auto", "otk:hour", "otk:lim", "otk:resume",
                 f"otk:see:{a.id}", f"otk:edit:{a.id}"):
        await w.h.press(ADMIN, data)
        assert "⛔️ Остановить все отклики" in w.h.labels(ADMIN), data


async def test_cancel_one_from_the_queue(w):
    await real(w)
    a, b = await w.ready(2)
    await w.send_all()
    await w.h.press(ADMIN, f"otk:no:{a.id}")
    await w.ticks(5)
    assert [s.to for s in w.account.sent] == [b.contact]
    await w.h.press(ADMIN, f"otk:no:{b.id}")
    assert "уже ушёл" in w.h.toast


# ---------- автомат ----------
async def auto_on(w, when="Через 30 минут"):
    """Автомат включается выбором времени, после экрана с рисками."""
    await real(w)
    await w.h.press(ADMIN, "otk:auto")
    assert "Чем рискуете" in w.h.screen(ADMIN) and not w.o.opt.auto
    await w.h.tap(ADMIN, when)
    assert w.o.opt.auto


async def test_auto_is_off_until_enabled(w):
    await real(w)
    await w.vacancy("hr_kaspi", score=10)
    w.clock.at(11)
    await w.ticks(20)
    assert not w.account.sent and await w.told() == ""


async def test_auto_warns_then_sends_after_30_minutes(w):
    await auto_on(w)
    await w.vacancy("hr_eight", score=8)                                     # автомат берёт только 9–10
    await w.vacancy("hr_scam", text="SOC аналитик, 50 000 в день без опыта, писать @hr_scam", score=10)
    a = await w.vacancy("hr_ten", score=10)
    start = w.clock()
    await w.ticks(1, step=60)
    text = await w.told()
    assert "Автомат: отправлю в 12:30" in text and "@hr_ten" in text and "Знаю Linux" in text
    assert "@hr_eight" not in text and "@hr_scam" not in text
    assert [b.text for row in w.outbox.to(ADMIN)[-1].markup.inline_keyboard for b in row][:2] == ["❌ Отмена", "🚀 Отправить сейчас"]
    await w.ticks(28, step=60)
    assert not w.account.sent and w.clock() - start < 1800
    await w.ticks(4, step=60)
    assert [s.to for s in w.account.sent] == ["hr_ten"] and await w.db.is_applied(ADMIN, GROUP, a.message_id)


async def test_auto_cancel_button(w):
    await auto_on(w)
    await w.vacancy("hr_ten", score=10)
    await w.ticks()
    [a] = await w.o.queue()
    await w.h.press(ADMIN, f"otk:no:{a.id}")
    assert "Отменил" in w.h.toast
    await w.ticks(20)
    assert not w.account.sent and (await w.db.get_application(a.id)).status == "cancelled"
    assert (await w.told()).count("Автомат: отправлю") == 1                  # отменённую вакансию снова не предлагает


async def test_auto_send_now(w):
    await auto_on(w)
    await w.vacancy("hr_ten", score=10)
    await w.ticks(1, step=30)
    [a] = await w.o.queue()
    await w.h.press(ADMIN, f"otk:now:{a.id}")
    await w.ticks(1)
    assert [s.to for s in w.account.sent] == ["hr_ten"]


async def test_auto_uses_the_common_daily_limit(w):
    """Отдельного лимита у автомата нет: только общий дневной."""
    await auto_on(w)
    w.clock.at(10, 1)
    for i in range(7):
        await w.vacancy(f"hr_auto{i}", score=10)
    await w.ticks(60)
    assert len(w.account.sent) == 5
    w.clock.at(10, 1, days=1)
    await w.ticks(60)
    assert len(w.account.sent) == 7


async def test_auto_respects_common_limit(w):
    await auto_on(w)
    await w.h.press(ADMIN, "otk:auto:off")
    await w.o.set(limit=1)
    await w.ready(1)
    await w.send_all()
    await w.ticks(2)
    await w.h.press(ADMIN, "otk:auto:30")
    await w.vacancy("hr_ten", score=10)
    await w.ticks(20)
    assert [s.to for s in w.account.sent] == ["hr_person0"] and "Автомат: отправлю" not in await w.told()


async def test_auto_does_not_start_too_late(w):
    await auto_on(w)
    await w.vacancy("hr_ten", score=10)
    w.clock.at(18, 31)
    await w.ticks(3, step=60)
    assert "Автомат: отправлю" not in await w.told()


async def test_turning_auto_off_cancels_its_queue(w):
    await auto_on(w)
    await w.vacancy("hr_ten", score=10)
    await w.ticks()
    await w.h.press(ADMIN, "otk:auto:off")
    await w.ticks(20)
    assert not w.account.sent and len(await w.o.drafts()) == 1


async def test_auto_after_downtime_gives_time_to_cancel(w):
    await auto_on(w)
    await w.vacancy("hr_ten", score=10)
    await w.ticks()
    w.clock.t += 2 * HOUR                                                    # бот был выключен
    await restart(w)
    await w.ticks(1, step=60)
    assert not w.account.sent
    await w.ticks(3)
    assert len(w.account.sent) == 1


# ---------- кнопка под вакансией ----------
async def test_card_button(w):
    m = await w.vacancy("hr_kaspi", score=6)
    text, markup, _ = await w.h.service.card(await w.db.get_user(ADMIN), m)
    assert markup.inline_keyboard[0][0].text == "🚀 Откликнуться"
    text, markup, _ = await w.h.service.card(await w.db.get_user(FRIEND), m)
    assert not any("🚀" in b.text for row in markup.inline_keyboard for b in row)
    await w.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
    assert "@hr_kaspi" in w.h.screen(ADMIN) and CV_NAME in w.h.screen(ADMIN) and "Знаю Linux" in w.h.screen(ADMIN)
    drafts = w.ai.drafts
    await w.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")                # второй раз — тот же черновик
    assert w.ai.drafts == drafts
    await w.h.tap(ADMIN, "Открыть файл")
    await w.h.tap(ADMIN, "🚀 Отправить")
    await w.ticks(2)
    assert [s.to for s in w.account.sent] == ["me"]


async def test_card_scam_is_refused(w):
    m = await w.vacancy("hr_scam", text="SOC аналитик, 50 000 в день без опыта, писать @hr_scam")
    await w.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
    assert "мошенничество" in w.h.toast and not await w.o.drafts()


# ---------- «Обо мне» ----------
async def test_empty_about_asks_and_sends_nothing(w):
    await real(w)
    await w.db.set_about(ADMIN, "")
    m = await w.vacancy("hr_kaspi", score=10)
    await w.h.press(ADMIN, "otk:auto:30")
    assert not w.o.opt.auto and "Обо мне" in w.h.toast
    w.clock.at(18, 1)
    await w.ticks(3)
    assert "Заполните «Обо мне»" in await w.told() and not await w.o.drafts()
    await w.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
    assert "Заполните «Обо мне»" in w.h.screen(ADMIN)
    await w.h.press(ADMIN, "otk:find")
    assert not await w.o.drafts() and not w.account.sent


# ---------- чужие люди ----------
async def test_stranger_cannot_press_anything(w):
    a = (await w.ready())[0]
    await w.vacancy("hr_two")
    before = [(x.id, x.status, x.text) for x in await w.db.applications(ADMIN, "draft", "approved", "cancelled")]
    opt = w.o.opt.__dict__.copy()
    stamp = w.o.cv.path("ru").read_bytes()
    shown = []
    buttons = ["otk:home", "otk:stop", "otk:resume", "otk:resume:ok", "otk:mode", "otk:mode:r", "otk:mode:t", "otk:auto",
               "otk:auto:on", "otk:auto:0", "otk:auto:5", "otk:auto:30", "otk:auto:off", "otk:score:8", "otk:mail", "otk:mail:test",
               "otk:win:9-21", "otk:mlim:20", "otk:hour", "otk:hour:9", "otk:lim", "otk:lim:10", "otk:pack", "otk:hand",
               "otk:find", f"otk:all:{w.o.stamp(await w.o.shown())}:t", "otk:all:r", f"otk:new:{GROUP}:2", "cv:home", "cv:up:ru", "cv:see:ru", "cv:del:ru",
               "cv:delok:ru", "cv:as:ru", "n:otk:home"] + \
              [f"otk:{act}:{a.id}" for act in ("see", "edit", "del", "no", "now", "file", "done", "yes", "again", "lost", "re")] + \
              [f"otk:go:{a.id}:t", f"otk:go:{a.id}:r"]
    for who in (FRIEND, 3):                                                  # друг с доступом и совсем чужой
        for data in buttons:
            shown += await w.h.press(who, data)
        shown += await w.h.document(who, PDF)
        await w.h.press(who, "go:settings")
        assert not any("Отклики" in x and "Мои" not in x or "резюме" in x for x in w.h.labels(who))
    await w.ticks(3)
    assert not any("@hr_" in t or CV_NAME in t or "резюме" in t.lower() for t in shown)
    assert before == [(x.id, x.status, x.text) for x in await w.db.applications(ADMIN, "draft", "approved", "cancelled")]
    assert opt == w.o.opt.__dict__ and w.o.cv.path("ru").read_bytes() == stamp and not w.account.sent


def test_every_handler_checks_the_owner():
    """Проверка владельца стоит в каждом обработчике, а не только на разделе."""
    handlers = screens.router.message.handlers + screens.router.callback_query.handlers
    assert len(handlers) > 30
    for h in handlers:
        assert any(isinstance(f.callback, IsAdmin) for f in h.filters), h.callback.__name__


async def test_friend_with_own_ai_feed_gets_no_outreach(w):
    await w.db.add_words(FRIEND, INCLUDE, ["soc"])
    m = await w.vacancy("hr_kaspi")
    await w.h.service.deliver([m])
    await w.h.service.sender.join()
    assert not any("🚀" in b.text for i in w.outbox.to(FRIEND) for row in i.markup.inline_keyboard for b in row)
    assert any("🚀 Откликнуться" == b.text for i in w.outbox.to(ADMIN) for row in i.markup.inline_keyboard for b in row)


# ---------- резюме ----------
async def test_cv_upload_replace_delete(w):
    w.o.cv.delete("ru")
    await w.h.press(ADMIN, "go:settings")
    await w.h.tap(ADMIN, "Моё резюме")
    assert "пока нет" in w.h.screen(ADMIN)
    await w.h.tap(ADMIN, "Загрузить русское")
    await w.h.say(ADMIN, "вот оно")
    assert "Жду файл PDF" in w.h.screen(ADMIN)
    for data, why in ((b"PK\x03\x04 word", "не PDF"), (PDF[:300], "не до конца")):
        assert why in " ".join(await w.h.document(ADMIN, data))
    assert "больше 10 МБ" in " ".join(await w.h.document(ADMIN, PDF, size=11 * 1024 * 1024))
    assert not w.o.cv.any()
    assert "Сохранил русское" in " ".join(await w.h.document(ADMIN, PDF, name="как угодно.pdf"))
    assert w.o.cv.path("ru").read_bytes() == PDF and w.o.cv.path("ru").parent.name == "cv"
    assert w.o.cv.path("ru").stat().st_mode & 0o077 == 0                     # другим пользователям сервера не видно
    await w.h.tap(ADMIN, "Заменить")
    new = PDF.replace(b"xxx", b"yyy")
    await w.h.document(ADMIN, new)
    assert w.o.cv.path("ru").read_bytes() == new
    await w.h.tap(ADMIN, "Удалить")
    assert w.o.cv.has("ru")                                                  # сначала переспрашивает
    await w.h.tap(ADMIN, "Да, удалить")
    assert not w.o.cv.any()


async def test_cv_sent_without_button_asks_language(w):
    await w.h.document(ADMIN, PDF)
    assert "На каком оно языке" in w.h.screen(ADMIN)
    await w.h.tap(ADMIN, "Английское")
    assert w.o.cv.has("en")


async def test_cv_language_follows_vacancy(w):
    english = "SOC analyst for our team in Astana. English B2, Linux, Splunk. Please contact"
    await w.vacancy("hr_one", text=f"{english} @hr_one")
    await w.vacancy("hr_two", text="SOC талдаушы қажет, Астана қаласы, өтінішті жазыңыз @hr_two")
    await w.o.build_pack()
    view = (await w.o.pack_view())[0]
    assert view.count("нет английского резюме, приложу русское") == 1         # предупредил
    w.o.cv.save("en", PDF)
    assert "нет английского" not in (await w.o.pack_view())[0]
    await w.send_all()
    await w.ticks(4)
    files = {("hr_one" in s.text): s.path.rsplit("/", 1)[1] for s in w.account.sent}
    assert files == {True: "en.pdf", False: "ru.pdf"}
    assert all(s.file == CV_NAME for s in w.account.sent)
    assert "My CV is attached" in next(s.text for s in w.account.sent if "hr_one" in s.text)


async def test_no_cv_nothing_is_sent(w):
    w.o.cv.delete("ru")
    await w.vacancy("hr_kaspi")
    w.clock.at(18, 1)
    await w.ticks()
    assert "Загрузите резюме" in await w.told() and not await w.o.drafts()


async def test_queue_waits_when_cv_is_deleted(w):
    await w.ready()
    await w.send_all()
    w.o.cv.delete("ru")
    await w.ticks(3)
    assert not w.account.sent and "загрузите резюме" in await w.o.eta()
    w.o.cv.save("ru", PDF)
    await w.ticks(1)
    assert len(w.account.sent) == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="git не установлен")
def test_cv_never_gets_into_git(tmp_path):
    """Правила берём из .gitignore проекта, а проверяем в пустом хранилище: проект могли скачать архивом, без git."""
    shutil.copy(ROOT / ".gitignore", tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for path in ("data/cv/ru.pdf", "data/cv/en.pdf", "resume.pdf", ".env", "data/bot.db"):
        assert subprocess.run(["git", "check-ignore", "-q", path], cwd=tmp_path).returncode == 0, path
    assert subprocess.run(["git", "check-ignore", "-q", "README.md"], cwd=tmp_path).returncode == 1


# ---------- надёжность ----------
async def test_failure_does_not_break_the_rest(w, monkeypatch):
    """Сбой в откликах не роняет фоновую задачу, владелец узнаёт о нём один раз."""
    monkeypatch.setattr(engine, "WARM_UP", 0)
    monkeypatch.setattr(engine, "TICK", 0)
    calls = 0

    async def broken():
        nonlocal calls
        calls += 1
        raise RuntimeError("сломалось")
    w.o.send_tick = broken
    task = asyncio.create_task(outreach_loop(w.o))
    while calls < 5:
        await asyncio.sleep(0.01)
    assert not task.done()
    task.cancel()
    m = await w.vacancy("hr_kaspi")
    assert await w.h.service.deliver([m]) == 1                               # вакансии приходят как обычно
    assert (await w.told()).count("Сбой в откликах") == 1


async def test_no_account_no_sending(w):
    await w.ready()
    w.h.reader.available = False
    w.h.reader.status = "сбой"
    await w.h.press(ADMIN, "otk:home")
    assert "Нет связи" in w.h.screen(ADMIN)
    await w.send_all()
    await w.ticks(3)
    assert not w.account.sent
    w.h.reader.available = True
    await w.ticks(1)
    assert len(w.account.sent) == 1


async def test_other_account_is_shown(w):
    w.account.me = w.h.reader.me = types.User(55, is_self=True, first_name="Запасной", username="spare", access_hash=1)
    await w.h.press(ADMIN, "otk:home")
    assert "@spare" in w.h.screen(ADMIN) and "не тот аккаунт" in w.h.screen(ADMIN)


async def test_new_year_look(w):
    await w.ready()
    await w.db.update_user(ADMIN, theme="on")
    for data in ("otk:home", "otk:pack"):
        await w.h.press(ADMIN, data)
        assert w.h.screen(ADMIN).startswith("❄️")


async def test_old_database_is_upgraded_with_a_copy(tmp_path):
    """База прошлой версии: рядом остаётся копия, данные на месте, таблица откликов появилась."""
    path = tmp_path / "bot.db"
    d = Database(path)
    await d.connect()
    await d.add_user(5, "Аня")
    await d._exec("DROP TABLE outreach")
    await d.close()
    d = Database(path)
    await d.connect()
    assert (await d.get_user(5)).name == "Аня" and await d.applications(5, "draft") == []
    await d.close()
    copy = tmp_path / "bot.before-upgrade.db"
    assert sqlite3.connect(copy).execute("SELECT name FROM users").fetchall() == [("Аня",)]
    stamp = copy.stat().st_mtime_ns
    d = Database(path)
    await d.connect()                                                        # второй запуск копию не трогает
    await d.close()
    assert copy.stat().st_mtime_ns == stamp


async def test_cleanup_keeps_history_of_contacts(w):
    a, b = await w.ready(2)
    old = w.clock() - 100 * DAY
    await w.db._exec("UPDATE outreach SET status = 'sent', test = 0, sent_at = ?, updated_at = ? WHERE id = ?", (old, old, a.id))
    await w.db._exec("UPDATE outreach SET status = 'cancelled', updated_at = ? WHERE id = ?", (old, b.id))
    await w.db.cleanup(30)
    assert await w.db.get_application(a.id) and await w.db.get_application(b.id) is None


# ---------- найдено при перепроверке ----------
def break_messages(w, *words):
    """Бот не может доставить владельцу сообщения с этими словами (нет связи с Telegram)."""
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage
    sender, normal = w.h.service.sender, w.h.service.sender._send

    async def send(item):
        if any(x in item.text for x in words):
            raise TelegramBadRequest(SendMessage(chat_id=1, text="x"), "нет связи")
        await normal(item)
    sender._send = send

    def repair():
        sender._send = normal
    return repair


async def test_old_send_all_button_never_sends_unseen(w):
    """Под вчерашней пачкой нажали «Отправить все», а черновики уже другие: новых владелец в ней не видел."""
    await real(w)
    await w.ready(2)
    await w.h.press(ADMIN, "otk:pack")
    old = w.h.visible(ADMIN)[-1]
    data = next(b.callback_data for row in old.reply_markup.inline_keyboard for b in row if "Отправить все" in b.text)
    await w.vacancy("hr_unseen", score=10)
    await w.o.build_pack()
    await w.h.press(ADMIN, data, old)
    await w.ticks(10)
    assert not w.account.sent and "Список изменился" in w.h.toast and "@hr_unseen" in w.h.screen(ADMIN)


async def test_auto_never_sends_without_delivered_warning(w):
    """Предупреждение за 30 минут не дошло — значит, владелец не мог нажать «Отмена», и отправлять нельзя."""
    await auto_on(w)
    break_messages(w, "Автомат: отправлю")
    await w.vacancy("hr_ten", score=10)
    await w.ticks(20)
    assert not w.account.sent


async def test_unsure_question_is_repeated_until_delivered(w):
    """Связь пропала и у отправки, и у вопроса о ней: вопрос должен дойти, когда связь вернётся."""
    await real(w)
    await w.ready()
    await w.h.press(ADMIN, "otk:pack")
    await w.h.tap(ADMIN, "Отправить все")
    repair = break_messages(w, "Не знаю, ушёл ли")
    w.account.fail = [ConnectionError()]
    await w.ticks(2)
    assert "Не знаю, ушёл ли" not in await w.told()
    repair()
    await w.ticks(3)
    assert (await w.told()).count("Не знаю, ушёл ли") == 1


async def test_broken_settings_do_not_stop_the_bot(w):
    for bad in ('{"limit": "много", "test": 0, "auto": "да", "hour": 99}', "[]", "null", "{", '{"test": false, "limit": null}'):
        await w.db.kv_set("outreach", bad)
        await w.o.load()
        assert w.o.opt.auto is False and 1 <= w.o.opt.limit <= 10 and 0 <= w.o.opt.hour <= 23, bad
        assert w.o.opt.test is ("false" not in bad), bad


async def test_long_outage_keeps_the_application(w):
    """Связи не было полчаса, ничего не ушло: отклик возвращается в черновики, а не пропадает."""
    await real(w)
    await w.ready()
    await w.h.press(ADMIN, "otk:pack")
    await w.h.tap(ADMIN, "Отправить все")
    w.account.check_fail = [ConnectionError() for _ in range(3)]
    await w.ticks(6)
    assert not w.account.sent and len(await w.o.drafts()) == 1 and "вернул в черновики" in await w.told()


async def test_one_broken_part_does_not_block_the_others(w):
    await w.vacancy("hr_kaspi")

    async def broken():
        raise RuntimeError("сломалось")
    w.o.send_tick = broken
    w.clock.at(18, 1)
    await w.ticks()
    assert "отклики готовы" in await w.told()


async def test_wrong_account_is_shown_before_going_real(w):
    w.account.me = w.h.reader.me = types.User(55, is_self=True, first_name="Запасной", username="spare", access_hash=1)
    await w.h.press(ADMIN, "otk:mode")
    assert "@spare" in w.h.screen(ADMIN) and "не тот аккаунт" in w.h.screen(ADMIN)


async def test_wrong_answer_does_not_cause_second_message(w):
    """Отклик дошёл, но связь оборвалась, и владелец ошибся: ответил «не ушёл». Второго отклика человек не получит."""
    await real(w)
    await w.vacancy("hr_kaspi")
    await w.o.build_pack()
    await w.send_all()
    w.account.fail_after = [ConnectionError()]
    await w.ticks(2)
    [a] = await w.db.applications(ADMIN, "sending")
    await w.h.press(ADMIN, f"otk:lost:{a.id}")
    assert len(w.account.sent) == 1 and "60 дней" in w.h.toast
    m = await w.vacancy("hr_kaspi", text="SOC инженер на завод, обращаться @hr_kaspi")
    await w.o.build_pack()
    await w.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
    await w.db.cleanup(0)                                                    # уборка об этом не забывает
    await w.ticks(5)
    assert len(w.account.sent) == 1 and not await w.o.drafts() and "уже получал" in w.h.toast


async def test_wrong_send_again_is_not_delivered_twice(w):
    await real(w)
    await w.ready()
    await w.send_all()
    w.account.fail_after = [ConnectionError()]
    await w.ticks(2)
    [a] = await w.db.applications(ADMIN, "sending")
    await w.h.press(ADMIN, f"otk:again:{a.id}")
    await w.ticks(3)
    assert len(w.account.sent) == 1 and (await w.db.get_application(a.id)).status == "sent"


# ---------- контакт — бот, и почему откликов нет ----------
async def automat(w, score=9):
    await real(w)
    await w.o.set(auto=True, delay=0, auto_score=score)


async def test_auto_gives_bot_contact_to_the_owner(w):
    """Раньше такая вакансия молча пропадала."""
    w.account.person("iqbtechbot", bot=True)
    await automat(w)
    await w.vacancy("iqbtechbot")
    await w.ticks(3)
    said = await w.told()
    assert "откликнуться нужно вам" in said and "https://t.me/iqbtechbot" in said and "принимает бот" in said
    assert said.count("откликнуться нужно вам") == 1 and not w.account.sent
    [a] = await w.o.hand()
    assert a.kind == "link" and a.text
    assert not await w.o.drafts() and not await w.o.queue()


async def test_pack_gives_bot_contact_to_the_owner(w):
    w.account.person("iqbtechbot", bot=True)
    await w.vacancy("iqbtechbot")
    assert await w.o.build_pack() == (0, 1, True)
    assert [a.contact for a in await w.o.hand()] == ["https://t.me/iqbtechbot"]


async def test_card_with_bot_contact_shows_ready_text(w):
    w.account.person("iqbtechbot", bot=True)
    m = await w.vacancy("iqbtechbot")
    await w.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
    assert "Знаю Linux" in w.h.screen(ADMIN) and "Сам написать не могу" not in w.h.screen(ADMIN)
    assert not any("Отправить" in x for x in w.h.labels(ADMIN)) and not w.account.sent


async def test_silent_day_is_explained(w):
    await automat(w)
    await w.vacancy("hr_one", score=8)
    await w.o.set(hour=21)
    await w.o.drop_stale()
    await w.vacancy("hr_two", score=7)
    text, why = await w.o.why()
    assert "8: 1 · 7: 1" in text and "Если снизить до 8, добавится 1" in why
    a = (await w.o.build_pack())[0]
    assert a == 1
    w.clock.at(21, 1)
    await w.ticks(3)
    assert (await w.told()).count("Сегодня никому не написал") == 1


async def test_no_report_when_something_was_sent(w):
    await automat(w)
    await w.vacancy("hr_one")
    await w.ticks(3)
    assert len(w.account.sent) == 1
    w.clock.at(21, 1)
    await w.ticks(2)
    assert "никому не написал" not in await w.told()


async def test_why_names_each_reason(w):
    async def why():
        return (await w.o.why())[1]

    assert "Включён тест" in await why()
    await real(w)
    assert "Автомат выключен" in await why()
    await w.o.set(auto=True)
    assert "ничего не вышло" in await why()
    await w.vacancy("hr_one")
    assert "Есть кому написать: 1" in await why()
    w.clock.at(20)
    assert "ждут начала рабочих часов" in await why()
    await w.h.press(ADMIN, "otk:why")
    assert "напишу сам: 1" in w.h.screen(ADMIN)
    await w.o.stop()
    assert "остановлены" in await why()


async def test_auto_can_take_seven(w):
    await automat(w, score=7)
    await w.vacancy("hr_seven", score=7)
    await w.ticks(2)
    assert len(w.account.sent) == 1
