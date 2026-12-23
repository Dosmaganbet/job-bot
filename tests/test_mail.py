"""Отклики на почту: поддельные Telegram и Gmail. Настоящих писем и сообщений никто не получает."""
import asyncio
import re
import sqlite3
import threading

import pytest
from telethon.errors import FloodWaitError

from jobbot import outreach as engine
from jobbot.ai import Analysis
from jobbot.cv import CV_NAME
from jobbot.db import FOLLOWUP_DAYS, StoredMessage
from jobbot.mailer import Mailer
from jobbot.outreach import MAIL_MAX

from .fake_gmail import ADDRESS, BAD_LOGIN, PASSWORD, FakeGmail
from .harness import ADMIN, FRIEND, plain
from .test_outreach import DAY, GROUP, HOUR, PDF, real, restart, w  # noqa: F401

HR = "hr@kaspi.kz"


@pytest.fixture
async def g(w):  # noqa: F811
    """Обычная обстановка тестов плюс подключённая почта."""
    gmail = FakeGmail()
    w.gmail, w.o.mailer = gmail, gmail.mailer()
    yield w
    gmail.close()


async def job(w, contacts, title="", score=9, **kw):  # noqa: F811
    """Вакансия, где откликаться просят по contacts (почта, @имя, фраза)."""
    n = w.n + 1
    title = title or f"SOC аналитик {'абвгдежзиклмнопрст'[n % 18] * 3}"
    for name in re.findall(r"(?<![\w.])@(\w{5,})", contacts):
        if name.lower() not in w.account.people:
            w.account.person(name)
    return await w.vacancy("", text=f"{title}\nАстана, офис, отдел номер {n}. {contacts}", score=score, **kw)


async def packed(w, contacts=f"Пишите на {HR}", **kw):  # noqa: F811
    """Один отклик в пачке."""
    await job(w, contacts, **kw)
    await w.o.build_pack()
    [a] = await w.o.drafts()
    return a


def to_whom(w):  # noqa: F811
    return [m.to for m in w.gmail.inbox]


# ---------- письмо работодателю ----------
async def test_real_letter(g):
    await real(g)
    a = await packed(g, title="SOC-аналитик")
    await g.send_all()
    await g.ticks()
    [mail] = g.gmail.inbox
    assert mail.to == HR and mail.subject == "Отклик на вакансию: SOC-аналитик, Досхан Досмаганбет"
    assert mail.text == a.text and "Знаю Linux" in mail.text and "ТЕСТ" not in mail.text
    assert mail.files == [(CV_NAME, PDF)] and not g.account.sent          # только почта, в Telegram ничего
    assert "Отклик отправлен" in await g.told() and HR in await g.told()
    assert await g.db.is_applied(ADMIN, GROUP, a.message_id)
    g.clock.t += (FOLLOWUP_DAYS + 1) * DAY
    assert await g.h.service.send_followups() == 1                        # «Ответили?» работает и для писем


async def test_english_vacancy_gets_english_letter_subject_and_cv(g):
    await real(g)
    g.o.cv.save("en", PDF.replace(b"xxx", b"eng"))
    await g.vacancy("", text="SOC Analyst (Junior)\nOur team in Astana is looking for a person with good English and Linux. "
                             "Contact us: jobs@epam.com")
    await g.o.build_pack()
    await g.send_all()
    await g.ticks()
    [mail] = g.gmail.inbox
    assert mail.subject == "Job application: SOC Analyst (Junior), Doskhan Dosmaganbet" and "Doskhan" in str(mail.msg["From"])
    assert mail.text.startswith("Hello") and "My CV is attached" in mail.text and b"eng" in mail.files[0][1]
    assert g.ai.asked["name"] == "Doskhan" and g.ai.asked["lang"] == "en"


async def test_test_mode_sends_letters_only_to_me(g):
    assert g.o.opt.test
    a = await packed(g)
    await g.h.press(ADMIN, "otk:pack")
    assert "на вашу почту" in g.h.screen(ADMIN)
    await g.send_all()
    await g.ticks()
    [mail] = g.gmail.inbox
    assert mail.to == ADDRESS and mail.subject.startswith("[ТЕСТ] Отклик на вакансию") and HR in mail.text and a.text in mail.text
    assert mail.files == [(CV_NAME, PDF)]
    assert not await g.db.is_applied(ADMIN, GROUP, a.message_id) and "ничего не отправлено" in await g.told()


async def test_test_mode_returned_while_logging_in(g):
    """Отклик одобрен по-настоящему, бот входит в почту, а владелец вернул тестовый режим."""
    await real(g)
    await packed(g)
    await g.send_all()
    g.gmail.hold["login"] = threading.Event()
    task = asyncio.create_task(g.o.tick())
    await asyncio.to_thread(g.gmail.reached["login"].wait, 5)
    await g.h.press(ADMIN, "otk:mode:t")
    g.gmail.hold["login"].set()
    await task
    assert to_whom(g) == [ADDRESS]


# ---------- почта или Telegram ----------
@pytest.mark.parametrize("contacts, ai, where", [
    (f"Пишите на {HR} или в Telegram @hr_kaspi", {}, "mail"),
    (f"Контакты: @hr_kaspi, {HR}", {}, "mail"),
    (f"Писать только в Telegram @hr_kaspi. Почта компании {HR}", {}, "telegram"),
    (f"Откликайтесь @hr_kaspi, {HR}", {"telegram_only": True}, "telegram"),
    (f"Контакт @hr_kaspi. По рекламе {HR}", {"email": ""}, "telegram")])
async def test_mail_and_telegram_in_one_vacancy(g, contacts, ai, where):
    """Есть и почта, и Telegram — уходит только в одно место: на почту, если не просят писать именно в Telegram."""
    await real(g)
    g.ai.mail = ai
    await packed(g, contacts)
    await g.send_all()
    await g.ticks(3)
    assert (to_whom(g), [s.to for s in g.account.sent]) == (([HR], []) if where == "mail" else ([], ["hr_kaspi"]))
    m = await job(g, "Пишите @hr_kaspi", title="SOC инженер на завод")
    await g.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")             # тот же человек, но уже по другому контакту
    assert "за последние 60 дней" in g.h.toast and not await g.o.drafts()


async def test_without_mail_settings_everything_works_as_before(w):  # noqa: F811
    await real(w)
    await packed(w, f"Пишите на {HR} или в Telegram @hr_kaspi")
    await w.send_all()
    await w.ticks()
    assert [s.to for s in w.account.sent] == ["hr_kaspi"]
    await job(w, "Пишите на hr@halyk.kz")                                 # только почта: показать готовый текст
    await w.o.build_pack()
    [a] = await w.o.hand()
    assert a.text and a.kind == "email" and "почта не подключена" in await w.o.approve(a)
    await w.h.press(ADMIN, "otk:home")
    assert "Почта: не подключена" in w.h.screen(ADMIN) and "✉️ Как подключить почту" in w.h.labels(ADMIN)
    await w.h.tap(ADMIN, "Как подключить почту")
    screen = w.h.screen(ADMIN)
    assert "apppasswords" in screen and "GMAIL_APP_PASSWORD=" in screen and "update-server.bat" in screen


# ---------- адрес ----------
async def test_invented_or_vanished_address_is_never_used(g):
    await real(g)
    g.ai.contact, g.ai.mail = "boss@kaspi.kz", {"email": "boss@kaspi.kz"}
    await job(g, "Подробности в личных сообщениях")                       # адреса в тексте нет вовсе
    await job(g, f"Пишите на {HR}")                                       # AI назвал другой адрес
    await g.o.build_pack()
    assert not await g.o.drafts() and not await g.o.hand()
    g.ai.contact, g.ai.mail = "text", {}
    a = await packed(g, "Пишите на jobs@halyk.kz")
    await g.send_all()
    await g.db._exec("UPDATE messages SET text = replace(text, 'jobs@halyk.kz', 'other@halyk.kz')")       # вакансию отредактировали
    await g.ticks(2)
    assert not g.gmail.inbox and "больше нет в тексте" in (await g.db.get_application(a.id)).note


async def test_old_analysis_uses_the_only_address(g):
    """Вакансия разобрана до обновления: про почту AI тогда не спрашивали."""
    g.ai.old_analysis = True
    assert (await packed(g, f"Пишите на {HR}, вопросы @hr_kaspi")).kind == "email"
    m = await job(g, "Контакт @hr_halyk\nРеклама на канале: ads@channel.kz")
    assert g.o.contact_of(m, await g.h.service.cached_info(m)).kind == "telegram"


async def test_address_on_picture_is_only_shown(g):
    await real(g)
    await job(g, "Подробности на баннере\n\n🖼 Текст с картинки:\nОтклики на hr@picture.kz", title="SOC стажёр")
    await g.o.build_pack()
    [a] = await g.o.hand()
    assert not await g.o.drafts() and a.kind == "picture" and "только на картинке" in a.manual and a.text
    assert await g.o.approve(a)
    await g.h.press(ADMIN, f"otk:see:{a.id}")
    assert "hr@picture.kz" in g.h.screen(ADMIN) and "На картинке" not in g.h.screen(ADMIN)
    await g.ticks(5)
    assert not g.gmail.inbox


@pytest.mark.parametrize("ask, ai", [("В теме письма укажите «SOC-2026».", {}), ("С пометкой «Стажировка».", {}),
                                     ("Озаглавить: SOC-77.", {"mail_subject": "SOC-77"})])
async def test_special_subject_is_shown_and_not_sent(g, ask, ai):
    await real(g)
    await g.h.press(ADMIN, "otk:auto:0")
    g.ai.mail = ai
    await job(g, f"Пишите на {HR}. {ask}", score=10)
    await g.ticks(5)
    [a] = await g.o.hand()
    assert "особую тему" in a.manual and "SOC-" in a.manual + "SOC-" and not g.gmail.inbox and not await g.o.queue()
    told = await g.told()
    assert "откликнуться нужно вам" in told and "особую тему письма" in told and a.text in told
    for data in (f"otk:go:{a.id}:r", f"otk:now:{a.id}"):                  # даже подделанной кнопкой не отправить
        await g.h.press(ADMIN, data)
        await g.ticks(2)
    assert not g.gmail.inbox


async def test_digest_of_vacancies_is_only_shown(g):
    """В одном сообщении несколько компаний: адрес может быть не от этой вакансии, решает владелец."""
    await real(g)
    await g.h.press(ADMIN, "otk:auto:0")
    await job(g, f"Kaspi {HR}, Halyk jobs@halyk.kz, Beeline cv@beeline.kz", score=10)
    await job(g, "Пишите на hr@jusan.kz или cv@jusan.kz, вопросы на info@jusan.kz", score=10)        # одна компания — можно
    await g.ticks(5)
    assert to_whom(g) == ["hr@jusan.kz"]
    [a] = await g.o.hand()
    assert a.contact == HR and "подборку вакансий" in a.manual and "подборку вакансий" in await g.told()


async def test_old_queue_is_not_sent_after_long_downtime(g):
    """Сервер стоял две недели: одобренные до этого отклики уже не уходят, владелец узнаёт почему."""
    await real(g)
    await job(g, f"Пишите на {HR}")
    await job(g, "Пишите @hr_halyk")
    await g.o.build_pack()
    g.clock.at(20)
    await g.send_all()
    g.clock.at(12, days=14)
    await g.ticks(5)
    assert not g.gmail.inbox and not g.account.sent and not await g.o.queue()
    assert (await g.told()).count("ждал отправки больше 7 дней") == 2


async def test_automation_does_not_wake_up_with_old_vacancies(g):
    """То же для автомата с кнопкой «Отмена»: перезапуск не должен освежить старый отклик."""
    await real(g)
    await g.h.press(ADMIN, "otk:auto:30")
    await job(g, f"Пишите на {HR}", score=10)
    await g.ticks(1)
    assert len(await g.o.queue()) == 1
    g.clock.at(12, days=14)
    mailer = g.o.mailer
    o = await restart(g)
    o.mailer = mailer
    await g.ticks(5)
    assert not g.gmail.inbox and not await g.o.queue()


# ---------- лимиты ----------
async def test_mail_has_its_own_daily_limit(g):
    await real(g)
    g.clock.at(10, 1)
    await g.h.press(ADMIN, "otk:auto:0")
    for i in range(13):
        await job(g, f"Пишите на hr{i}@company.kz")
    for i in range(7):
        await job(g, f"Пишите @hr_person{i}")
    await g.ticks(80)
    assert len(g.gmail.inbox) == 10 and len(g.account.sent) == 5          # 10 писем и 5 сообщений, не мешая друг другу
    told = await g.told()
    assert told.count("Лимит откликов на сегодня исчерпан") == 1 and "Telegram: 5" in told
    await g.h.press(ADMIN, "otk:home")
    assert "Telegram 5 из 5, почта 10 из 10" in g.h.screen(ADMIN)
    g.clock.at(10, 1, days=1)
    await g.ticks(80)
    assert len(g.gmail.inbox) == 13 and len(set(to_whom(g))) == 13 and len(g.account.sent) == 7


async def test_mail_limit_for_letters_approved_by_hand(g):
    """Одобрено больше, чем можно отправить за день: остальные ждут следующего дня."""
    await real(g)
    await g.o.set(mail_limit=2)
    for i in range(4):
        m = await job(g, f"Пишите на hr{i}@company.kz")
        await g.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
        await g.h.tap(ADMIN, "🚀 Отправить")
    await g.ticks(10)
    assert len(g.gmail.inbox) == 2 and len(await g.o.queue()) == 2
    await g.h.press(ADMIN, "otk:pack")
    assert "лимит писем (2) исчерпан: продолжу завтра с 10:00" in g.h.screen(ADMIN)
    g.clock.at(10, 1, days=1)
    await g.ticks(10)
    assert len(g.gmail.inbox) == 4


@pytest.mark.parametrize("contact", ["hr0@company.kz", "@hr_person0"])
async def test_maybe_delivered_counts_even_if_the_second_try_failed(g, contact):
    """Первая попытка дошла, но ответ потерялся. Владелец ответил «не ушёл», а повтор сорвался: дневной лимит уже потрачен."""
    await real(g)
    await g.o.set(limit=2, mail_limit=2)
    a = await packed(g, f"Пишите {contact}")
    await g.send_all()
    (g.gmail.fail["reply"] if a.kind == "email" else g.account.fail_after).append("drop" if a.kind == "email" else ConnectionError())
    await g.ticks(1)
    assert len(g.gmail.inbox) + len(g.account.sent) == 1 and (await g.db.get_application(a.id)).note == "unsure"
    (g.gmail.fail["mail"] if a.kind == "email" else g.account.fail).append("drop" if a.kind == "email" else FloodWaitError(None, capture=900))
    await g.h.press(ADMIN, f"otk:again:{a.id}")
    await g.ticks(1)
    assert await g.o.used_today(a.kind) == 1
    await g.h.press(ADMIN, f"otk:no:{a.id}")                              # этот отменили: сегодня уйдёт ещё один, а не два
    for i in "12":
        m = await job(g, f"Пишите {contact.replace('0', i)}")
        await g.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
        await g.h.tap(ADMIN, "🚀 Отправить")
    await g.ticks(10)
    assert len(g.gmail.inbox) + len(g.account.sent) == 2


async def test_mail_limit_choices(g):
    for n in (20, 0, 10):
        await g.h.press(ADMIN, f"otk:mlim:{n}")
        assert g.o.opt.mail_limit == n
    for bad in ("21", "100", "-1", "x"):
        await g.h.press(ADMIN, f"otk:mlim:{bad}")
    assert g.o.opt.mail_limit == 10 and MAIL_MAX == 20
    await g.db.kv_set("outreach", '{"mail_limit": 999}')
    await g.o.load()
    assert g.o.opt.mail_limit == 20
    await g.o.set(mail_limit=0)                                           # «выкл»: пишем как без почты
    assert not g.o.mail_on and (await packed(g, f"Пишите на {HR} или @hr_kaspi")).kind == "telegram"


async def test_same_address_once_in_60_days(g):
    await real(g)
    await job(g, f"Пишите на {HR}")
    await job(g, "Пишите на HR@Kaspi.KZ")
    await g.o.build_pack()
    assert len(await g.o.drafts()) == 1                                   # большие буквы — тот же адрес
    await g.send_all()
    await g.ticks()
    m = await job(g, f"Пишите на {HR}", title="SOC инженер")
    await g.o.build_pack()
    await g.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
    await g.ticks(3)
    assert len(g.gmail.inbox) == 1 and "за последние 60 дней" in g.h.toast
    for days, wrote in ((59, True), (61, False)):
        g.clock.at(12, days=days)
        assert await g.db.was_contacted(ADMIN, HR, 0, g.clock() - 60 * DAY, False) is wrote


# ---------- Gmail отказал ----------
async def test_wrong_password_stops_only_mail(g):
    await real(g)
    await job(g, f"Пишите на {HR}")
    await job(g, "Пишите @hr_halyk")
    await g.o.build_pack()
    g.o.mailer = g.gmail.mailer(password="wrongwrongwrongw")
    await g.send_all()
    await g.ticks(5)
    told = await g.told()
    assert not g.gmail.inbox and [s.to for s in g.account.sent] == ["hr_halyk"]        # Telegram работает дальше
    assert g.o.opt.mail_stop == "password" and not g.o.opt.stop
    assert told.count("Почта остановлена: Gmail не принял пароль") == 1 and "apppasswords" in told and "update-server.bat" in told
    assert "wrongwrong" not in told and g.gmail.tries == 2                # не долбимся с неверным паролем (два способа входа)
    assert len(await g.o.hand()) == 1 and not await g.o.queue()           # письмо не потерялось, его видно
    await packed(g, "Пишите на new@x.kz или @hr_new")                     # пока почта стоит, такие уходят в Telegram
    await g.h.press(ADMIN, "otk:home")
    assert "Почта остановлена" in g.h.screen(ADMIN)


async def test_fixed_password_turns_mail_on_again(g):
    """Пароль исправили и перезапустили бота: почта проверяется входом, без отправки писем."""
    await g.o.set(mail_stop="password")
    await g.o.check_mail()
    assert not g.o.opt.mail_stop and g.o.mail_on and "снова работает" in await g.told() and not g.gmail.inbox
    await g.h.press(ADMIN, "otk:home")
    assert f"Почта: подключена, {ADDRESS}" in g.h.screen(ADMIN) and "не проверена" not in g.h.screen(ADMIN)


async def test_mail_check_after_start(g):
    await g.o.check_mail()
    assert (await g.told()).count("Почта подключена") == 1
    await g.o.check_mail()                                                # следующий запуск: об этом уже говорили
    assert (await g.told()).count("Почта подключена") == 1
    g.o.mailer = g.gmail.mailer(password="wrongwrongwrongw")
    await g.o.check_mail()
    await g.o.check_mail()                                                # пароль «исправили», но он опять не подошёл: владелец ждёт ответа
    assert (await g.told()).count("Gmail не принял пароль") == 2 and g.o.opt.mail_stop
    g.o.mailer = Mailer(ADDRESS, "")
    await g.o.check_mail()
    assert "не заполнен GMAIL_APP_PASSWORD" in await g.told()


async def test_no_connection_at_start(g):
    """Почту подключают впервые, а Gmail недоступен: владелец ждёт ответа, молчать нельзя. Дальше это мелочь."""
    g.gmail.fail["connect"] = ["drop"] * 2
    await g.o.check_mail()
    assert not g.o.opt.mail_stop and "Почту проверить не получилось" in await g.told() and "нет связи с Gmail" in await g.told()
    await g.o.check_mail()
    assert "Почта подключена" in await g.told()
    g.gmail.fail["connect"] = ["drop"] * 2
    await g.o.check_mail()
    assert (await g.told()).count("проверить не получилось") == 1 and not g.o.opt.mail_stop


@pytest.mark.parametrize("stage, answer, why", [("mail", (550, "5.4.5 Daily user sending limit exceeded"), "limit"),
                                                ("dot", (552, "5.7.0 This message was blocked"), "refused")])
async def test_other_refusals_stop_only_mail(g, stage, answer, why):
    await real(g)
    a = await packed(g)
    await g.send_all()
    g.gmail.fail[stage] = [answer]
    await g.ticks(4)
    assert g.o.opt.mail_stop == why and not g.o.opt.stop and not g.gmail.inbox
    assert (await g.db.get_application(a.id)).status == "draft" and "Почта остановлена" in await g.told()


async def test_bad_recipient_skips_only_this_letter(g):
    await real(g)
    await job(g, "Пишите на nobody@x.kz", score=10)
    await job(g, f"Пишите на {HR}")
    await g.o.build_pack()
    await g.send_all()
    g.gmail.fail["rcpt"] = [(550, "5.1.1 does not exist")]
    await g.ticks(3)
    assert to_whom(g) == [HR] and not g.o.opt.mail_stop and "Gmail не принял этот адрес" in await g.told()


# ---------- обрыв связи ----------
@pytest.mark.parametrize("stage", ["connect", "login", "mail", "rcpt", "data"])
async def test_break_before_sending_is_repeated(g, stage):
    """Письмо точно не ушло: бот сам повторит через 5 минут, и работодатель получит ровно одно."""
    await real(g)
    a = await packed(g)
    await g.send_all()
    g.gmail.fail[stage] = ["drop"] * (2 if stage == "connect" else 1)     # закрыты оба порта
    await g.ticks(1)
    assert not g.gmail.inbox and (await g.db.get_application(a.id)).status == "approved"
    await g.ticks(3)
    assert to_whom(g) == [HR] and "Не знаю" not in await g.told()


async def test_long_break_returns_letter_to_drafts(g):
    await real(g)
    await packed(g)
    await g.send_all()
    g.gmail.fail["login"] = ["drop"] * 3
    await g.ticks(6)
    assert not g.gmail.inbox and len(await g.o.drafts()) == 1 and "вернул в черновики" in await g.told()


@pytest.mark.parametrize("stage, arrived", [("dot", 0), ("reply", 1)])
@pytest.mark.parametrize("answer", ["yes", "again", "lost", ""])
async def test_break_in_the_last_second_asks_the_owner(g, stage, arrived, answer):
    """Непонятно, ушло ли письмо: сам бот второй раз не отправит, решает владелец."""
    await real(g)
    a = await packed(g)
    await g.send_all()
    g.gmail.fail[stage] = ["drop"]
    await g.ticks(20)
    told = await g.told()
    assert len(g.gmail.inbox) == arrived and told.count("Не знаю, ушёл ли отклик") == 1 and "Отправленные" in told
    assert (await g.db.get_application(a.id)).status == "sending"
    if answer:
        await g.h.press(ADMIN, f"otk:{answer}:{a.id}")
    await g.ticks(5)
    assert len(g.gmail.inbox) == arrived + (answer == "again")
    if answer == "again":                                                 # у повтора тот же номер письма
        assert len({m.msg["Message-ID"] for m in g.gmail.inbox}) == 1
    await job(g, f"Пишите на {HR}", title="SOC инженер")                  # другой отклик сюда не уйдёт, что бы владелец ни ответил
    await g.o.build_pack()
    assert not await g.o.drafts()


async def test_restart_in_the_middle_of_sending(g):
    await real(g)
    a = await packed(g)
    await g.send_all()
    g.gmail.hold["dot"] = threading.Event()
    task = asyncio.create_task(g.o.tick())
    await asyncio.to_thread(g.gmail.reached["dot"].wait, 5)
    assert (await g.db.get_application(a.id)).status == "sending"         # записано ДО отправки
    task.cancel()                                                         # сервер выключился в эту секунду
    await asyncio.gather(task, return_exceptions=True)
    g.gmail.hold.pop("dot").set()
    old = g.o.mailer
    await restart(g)
    g.o.mailer = old
    assert "Не знаю, ушёл ли отклик" in await g.told()
    await g.ticks(20)
    g.clock.at(12, days=1)
    await g.ticks(5)
    assert len(g.gmail.inbox) == 1                                        # второе само не ушло


# ---------- «Остановить» ----------
@pytest.mark.parametrize("stage", ["login", "mail", "rcpt", "data"])
async def test_stop_in_the_middle_of_a_letter(g, stage):
    await real(g)
    a = await packed(g)
    await g.send_all()
    g.gmail.hold[stage] = threading.Event()
    task = asyncio.create_task(g.o.tick())
    await asyncio.to_thread(g.gmail.reached[stage].wait, 5)
    await g.h.press(ADMIN, "otk:stop")
    assert "Остановил" in g.h.toast
    await asyncio.wait_for(task, 3)                                       # сервер ещё молчит, а бот уже свободен
    g.gmail.hold.pop(stage).set()
    await g.ticks(10)
    assert not g.gmail.inbox and (await g.db.get_application(a.id)).status == "draft"
    assert "Не знаю" not in await g.told()                                # бот точно знает, что письмо не ушло
    await g.h.press(ADMIN, "otk:resume:ok")
    await g.ticks(5)
    assert not g.gmail.inbox                                              # само не возобновляется


async def test_stop_when_the_letter_is_already_at_gmail(g):
    await real(g)
    a = await packed(g)
    await job(g, "Пишите на second@x.kz")
    await g.o.build_pack()
    await g.send_all()
    g.gmail.hold["reply"] = threading.Event()
    task = asyncio.create_task(g.o.tick())
    await asyncio.to_thread(g.gmail.reached["reply"].wait, 5)
    await g.h.press(ADMIN, "otk:stop")
    g.gmail.hold.pop("reply").set()
    await task
    await g.ticks(10)
    sent = await g.db.applications(ADMIN, "sent")
    assert len(g.gmail.inbox) == 1 and len(sent) == 1                     # это ушло, и бот честно так и записал; второе — нет
    assert "Отклик отправлен" in await g.told() and a.id in {x.id for x in sent + await g.o.drafts()}


async def test_cancel_a_letter_from_the_queue(g):
    await real(g)
    a = await packed(g)
    g.clock.at(8)
    await g.send_all()
    assert "начну сегодня в 10:00" in g.h.toast
    await g.ticks(3)
    assert g.gmail.tries == 0                                             # до начала рабочих часов Gmail даже не беспокоим
    await g.h.press(ADMIN, "otk:pack")
    await g.h.tap(ADMIN, "Не отправлять")
    g.clock.at(11)
    await g.ticks(5)
    assert not g.gmail.inbox and (await g.db.get_application(a.id)).status == "cancelled"


# ---------- пробное письмо ----------
async def test_probe_letter(g):
    await g.h.press(ADMIN, "otk:home")
    await g.h.tap(ADMIN, "Отправить пробное письмо себе")
    [mail] = g.gmail.inbox
    assert mail.to == ADDRESS and "Пробное письмо" in mail.subject and mail.files == [(CV_NAME, PDF)]
    assert "Пробное письмо ушло" in g.h.screen(ADMIN) and await g.o.used_today("email") == 0
    assert g.o.mail_checked


async def test_probe_explains_problems_and_turns_mail_on(g):
    good = g.o.mailer
    g.o.mailer = g.gmail.mailer(password="wrongwrongwrongw")
    await g.h.press(ADMIN, "otk:mail:test")
    assert "Gmail не принял пароль" in g.h.screen(ADMIN) and "wrongwrong" not in g.h.screen(ADMIN) and g.o.opt.mail_stop
    g.o.mailer = good
    g.gmail.fail["connect"] = ["drop", "drop"]
    await g.h.press(ADMIN, "otk:mail:test")
    assert "Письмо не ушло" in g.h.screen(ADMIN) and g.o.opt.mail_stop
    g.gmail.fail["reply"] = ["drop"]
    await g.h.press(ADMIN, "otk:mail:test")
    assert "Связь прервалась" in g.h.screen(ADMIN)
    await g.h.press(ADMIN, "otk:mail:test")
    assert "Почта снова включена" in g.h.screen(ADMIN) and not g.o.opt.mail_stop


async def test_probe_without_cv(g):
    g.o.cv.delete("ru")
    await g.h.press(ADMIN, "otk:mail:test")
    assert g.gmail.inbox[0].files == [] and "Резюме пока не загружено" in g.gmail.inbox[0].text


@pytest.mark.parametrize("text", ["abcd efgh ijkl mnop", "Abcd\u00a0efgh\u00a0ijkl\u00a0mnop", "abcdefghijklmnop",
                                  "GMAIL_ADDRESS=me@gmail.com\nGMAIL_APP_PASSWORD=abcd efgh ijkl mnop"])
async def test_password_sent_to_the_chat_is_removed(w, text):  # noqa: F811
    """Любой обычный текст бот отдаёт AI как описание поиска. Пароль туда попасть не должен."""
    asked = []

    async def make_filter(profile):
        asked.append(profile)
        return {}
    w.ai.make_filter = make_filter
    said = " ".join(await w.h.say(ADMIN, text))
    assert "пароль приложения" in said and "bcd" not in said and not asked
    assert any(type(r).__name__ == "DeleteMessage" for r in w.h.session.requests)


async def test_ordinary_words_are_not_taken_for_a_password(g):
    """Почта уже работает или бот ждёт другой ответ: четыре слова по четыре буквы — это просто слова."""
    await g.h.say(ADMIN, "java ruby rust perl")
    assert not any(type(r).__name__ == "DeleteMessage" for r in g.h.session.requests)
    g.o.mailer = Mailer()
    await g.h.press(ADMIN, "about:edit")
    await g.h.say(ADMIN, "java ruby rust perl")
    assert (await g.db.get_user(ADMIN)).about == "java ruby rust perl"


async def test_stop_button_on_every_mail_screen(g):
    await real(g)
    a = await packed(g)
    await job(g, "Пишите на cv@x.kz, в теме письма укажите «SOC-1»")
    await g.o.build_pack()
    [special] = await g.o.hand()
    for data in ("otk:mail", "otk:mail:test", "otk:lim", "otk:mlim:5", "otk:win:9-21", "otk:score:8", "otk:auto:5", "otk:auto", "otk:hand",
                 f"otk:see:{special.id}", f"otk:see:{a.id}", f"otk:go:{a.id}:r"):
        await g.h.press(ADMIN, data)
        assert "⛔️ Остановить все отклики" in g.h.labels(ADMIN), data
    g.o.mailer = Mailer()
    await g.h.press(ADMIN, "otk:mail")
    assert "⛔️ Остановить все отклики" in g.h.labels(ADMIN)


# ---------- прочие правила те же, что в Telegram ----------
async def test_working_hours_scam_and_dislikes(g):
    await real(g)
    await g.h.press(ADMIN, "otk:auto:0")
    await job(g, "Пишите на scam@x.kz. 50 000 в день без опыта", score=10)
    bad = await job(g, "Пишите на disliked@x.kz", score=10)
    await g.db.add_dislike(ADMIN, bad.text_hash, "x")
    await job(g, f"Пишите на {HR}", score=10)
    for hour in (9, 19, 22):
        g.clock.at(hour, 30)
        await g.ticks(2, step=60)
        assert not g.gmail.inbox
    g.clock.at(10, 0, days=1)
    await g.ticks(2)
    assert to_whom(g) == [HR]


async def test_card_button_for_mail(g):
    await real(g)
    m = await job(g, f"Пишите на {HR}", score=6)
    user = await g.db.get_user(ADMIN)
    _, markup, _ = await g.h.service.card(user, m)
    assert markup.inline_keyboard[0][0].text == "🚀 Откликнуться"
    _, markup, _ = await g.h.service.card(await g.db.get_user(FRIEND), m)
    assert not any("🚀" in b.text for row in markup.inline_keyboard for b in row)
    await g.h.press(ADMIN, f"otk:new:{GROUP}:{m.message_id}")
    assert HR in g.h.screen(ADMIN) and "Тема: Отклик на вакансию" in g.h.screen(ADMIN)
    await g.h.tap(ADMIN, "Изменить")
    await g.h.say(ADMIN, "Добрый день! Это мой собственный текст письма. Резюме во вложении.")
    await g.h.tap(ADMIN, "🚀 Отправить")
    await g.ticks()
    assert g.gmail.inbox[0].text == "Добрый день! Это мой собственный текст письма. Резюме во вложении."
    special = await job(g, "Пишите на other@x.kz, в теме письма укажите «SOC-5»")
    _, markup, _ = await g.h.service.card(user, special)
    assert not any("Откликнуться" in b.text and "🚀" in b.text for row in markup.inline_keyboard for b in row)


async def test_password_never_appears_anywhere(g, caplog):
    """Весь путь письма, включая отказ Gmail: пароля нет ни в сообщениях, ни в логах, ни в базе."""
    caplog.set_level(0)
    await real(g)
    await packed(g)
    await g.send_all()
    g.gmail.fail["login"] = [(535, f"bad password {PASSWORD}"), (535, f"bad password {PASSWORD}")]
    await g.ticks(2)
    await g.h.press(ADMIN, "otk:mail:test")
    for data in ("otk:home", "otk:mail", "otk:pack", "otk:hand"):
        await g.h.press(ADMIN, data)
    dump = "\n".join(sqlite3.connect(g.db.path).iterdump())
    assert HR in dump
    seen = await g.told() + "".join(str(r) for r in g.h.session.requests) + caplog.text + dump
    assert PASSWORD not in seen and "Gmail не принял пароль" in seen


async def test_mail_failure_does_not_touch_the_rest(g, monkeypatch):
    await real(g)

    async def broken():
        raise RuntimeError("сломалось")
    monkeypatch.setattr(g.o, "mail_tick", broken)
    await packed(g, "Пишите @hr_halyk")
    await g.send_all()
    await g.ticks(2)
    assert [s.to for s in g.account.sent] == ["hr_halyk"] and (await g.told()).count("Сбой в откликах") == 1


async def test_hanging_gmail_does_not_freeze_the_bot(g, monkeypatch):
    """Gmail молчит: кнопки и чтение групп работают, письмо через время отменяется."""
    await real(g)
    a = await packed(g)
    await g.send_all()
    monkeypatch.setattr(engine, "MAIL_TIMEOUT", 0.5)
    g.gmail.hold["mail"] = threading.Event()
    task = asyncio.create_task(g.o.tick())
    await asyncio.to_thread(g.gmail.reached["mail"].wait, 5)
    await g.h.press(ADMIN, "otk:home")
    assert "Отклики от моего имени" in g.h.screen(ADMIN) and not task.done()
    await asyncio.wait_for(task, 3)
    assert (await g.db.get_application(a.id)).status == "approved" and not g.gmail.inbox
    g.gmail.hold.pop("mail").set()
    await g.ticks(3)
    assert to_whom(g) == [HR]


assert BAD_LOGIN[0] == 535 and HOUR == 3600


async def test_full_lists_fit_in_one_message(g):
    """Самый плохой случай: полные списки, длинные названия, компании и адреса. Telegram принимает до 4096 знаков."""
    await real(g)
    await g.o.set(limit=10, mail_limit=20)
    statuses = ["draft"] * 12 + ["approved"] * 22 + ["sending"] * 11
    for i, status in enumerate(statuses):
        a = await _long(g, i, "email" if i % 2 else "telegram", status)
        if status == "sending":
            await g.db.move_application(a.id, "sending", note="unsure")
    for i in range(50, 65):
        await _long(g, i, "email", "draft", manual="в вакансии просят особую тему письма: «" + "очень длинная просьба " * 6 + "»")
    for data in ("otk:pack", "otk:hand", "otk:home"):
        await g.h.press(ADMIN, data)
        assert len(plain(g.h.screen(ADMIN))) <= 4096, data
    await g.h.press(ADMIN, "otk:pack")
    screen = g.h.screen(ADMIN)
    assert "Нашёл 10 вакансий" in screen and "В очереди на отправку: 22" in screen and "и ещё 17" in screen
    await g.h.press(ADMIN, "otk:hand")
    assert "Откликнуться самому · 15" in g.h.screen(ADMIN) and "И ещё 5" in g.h.screen(ADMIN)


async def _long(w, i, kind, status, manual=""):  # noqa: F811
    title = f"Ведущий специалист по информационной безопасности и мониторингу {i:02d}"
    m = StoredMessage(GROUP, 1000 + i, w.clock() - 60, f"{title}\\nТекст вакансии {i}", f"long{i}")
    await w.db.save_message(m)
    await w.db.put_ai(m.text_hash, Analysis(title=title, company="Акционерное общество «Национальные информационные технологии»", city="Астана",
                                            salary="от 1 200 000 до 1 500 000 тенге в месяц на руки").to_cache())
    contact = f"otdel.podbora.personala.{i:02d}@national-information-technologies.kz" if kind == "email" else f"hr_long_username_number_{i:02d}"
    return await w.db.add_application(m, ADMIN, title=title, kind=kind, contact=contact, manual=manual, text="Здравствуйте! " + "Текст. " * 120,
                                      lang="ru", score=10, mode="pack", status=status, test=0,
                                      sent_at=w.clock() if status == "sending" else 0)
