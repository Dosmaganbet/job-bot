"""Быстрый автомат: новая вакансия проверяется сразу, отклик уходит сразу, через 5 или через 30 минут.

Поддельные Telegram, Gmail и AI: настоящих сообщений и писем никто не получает."""
import asyncio
import json
import random
import re

import pytest

from jobbot import outreach as engine
from jobbot import reply
from jobbot.ai import LLM, Provider, SmartAI
from jobbot.contacts import target_of
from jobbot.cv import CV_NAME
from jobbot.db import Database, StoredMessage, now
from jobbot.outreach import Options, outreach_loop
from jobbot.service import Incoming

from .harness import ADMIN, FRIEND
from .test_mail import HR, g, job, to_whom  # noqa: F401
from .test_outreach import DAY, GROUP, HOUR, auto_on, break_messages, real, restart, w  # noqa: F401


async def arrives(w, text, score=10):  # noqa: F811
    """Вакансия вышла в группе: путь как у настоящей — сохранить, проверить AI, разослать, разбудить автомат."""
    w.n += 1
    for name in re.findall(r"(?<![\w.])@(\w{5,})", text):
        if name.lower() not in w.account.people:
            w.account.person(name)
    w.ai.scores[ADMIN] = score
    m = await w.h.service.ingest(Incoming(GROUP, w.n, w.clock(), text))
    await w.h.service.deliver([m])
    return m


# ---------- включение ----------
async def test_off_until_the_owner_picks_the_time(g):
    await real(g)
    assert g.o.opt.auto is False and Options().auto is False and Options().auto_score == 9
    await arrives(g, f"SOC аналитик, Астана. Пишите на {HR}")
    await g.ticks(3)
    assert not g.gmail.inbox
    await g.h.press(ADMIN, "otk:auto:on")                                 # кнопка из прошлой версии: сначала спросит, когда отправлять
    assert not g.o.opt.auto and {"⚡️ Сразу", "⏱ Через 5 минут", "🕰 Через 30 минут"} <= set(g.h.labels(ADMIN))
    for minutes, label in ((0, "Сразу"), (5, "Через 5"), (30, "Через 30")):
        await g.h.press(ADMIN, "otk:auto")
        await g.h.tap(ADMIN, label)
        assert g.o.opt.auto and g.o.opt.delay == minutes
    for bad in ("1", "60", "-5", "x"):
        await g.h.press(ADMIN, f"otk:auto:{bad}")
    assert g.o.opt.delay == 30


async def test_choices_survive_restart_and_bad_values_are_safe(g):
    for data in ("otk:auto:5", "otk:score:8", "otk:win:9-21", "otk:mlim:20"):
        await g.h.press(ADMIN, data)
    o = await restart(g)
    assert (o.opt.auto, o.opt.delay, o.opt.auto_score, o.opt.hours, o.opt.mail_limit) == (True, 5, 8, "9-21", 20)
    await g.db.kv_set("outreach", '{"delay": 1, "auto_score": 3, "hours": "0-24", "mail_limit": -4, "mail_stop": 5}')
    await o.load()
    assert (o.opt.auto, o.opt.delay, o.opt.auto_score, o.opt.hours, o.opt.mail_limit, o.opt.mail_stop) == (False, 30, 9, "10-19", 0, "")


async def test_old_settings_keep_30_minutes(g):
    """Автомат включили в прошлой версии: он и дальше ждёт 30 минут, а не начинает отправлять сразу."""
    await g.db.kv_set("outreach", '{"test": false, "auto": true, "limit": 7}')
    await g.o.load()
    assert g.o.opt.auto and g.o.opt.delay == 30 and g.o.opt.auto_score == 9 and g.o.opt.limit == 7


async def test_auto_needs_search_description(g):
    await g.db.set_profile(ADMIN, "")
    await g.h.press(ADMIN, "otk:auto:0")
    assert not g.o.opt.auto and "Мой поиск" in g.h.toast


async def test_pause_is_visible(g):
    """Поиск на паузе: автомат молчит, и на экране видно почему."""
    await auto_on(g, "Сразу")
    await g.db.set_paused(ADMIN, True)
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await g.ticks(2)
    await g.h.press(ADMIN, "otk:home")
    assert "Поиск на паузе" in g.h.screen(ADMIN) and not g.gmail.inbox
    await g.db.set_paused(ADMIN, False)
    await g.h.press(ADMIN, "otk:home")
    assert "Поиск на паузе" not in g.h.screen(ADMIN)


# ---------- сразу ----------
async def test_immediately_with_full_report(g):
    """Вышла вакансия → проверил → написал → отправил. Владелец ничего не нажимал и получил отчёт."""
    await auto_on(g, "Сразу")
    m = await arrives(g, f"SOC-аналитик\nКомпания в Астане, офис. Пишите на {HR}")
    assert g.ai.calls == 1                                                # AI проверил сразу, ещё до автомата
    await g.ticks(1, step=0)
    [mail] = g.gmail.inbox
    assert mail.to == HR and mail.files[0][0] == CV_NAME
    [report] = [i for i in g.outbox.to(ADMIN) if "Автомат откликнулся" in i.text]
    for part in ("SOC-аналитик", HR, mail.text, CV_NAME, "русское", "Тема: Отклик на вакансию: SOC-аналитик", "https://t.me/itjobs/"):
        assert part in report.text, part
    [button] = report.markup.inline_keyboard[0]
    assert button.url == f"https://t.me/itjobs/{m.message_id}" and "Отмена" not in str(report.markup)
    assert "отправлю в" not in await g.told()
    assert await g.db.is_applied(ADMIN, GROUP, m.message_id)


async def test_immediately_in_telegram(w):  # noqa: F811
    await auto_on(w, "Сразу")
    await arrives(w, "SOC-аналитик\nАстана. Пишите @hr_kaspi")
    await w.ticks(1, step=0)
    [sent] = w.account.sent
    assert sent.to == "hr_kaspi" and sent.text in await w.told() and "@hr_kaspi" in await w.told()


async def test_loop_wakes_up_for_a_new_vacancy(g, monkeypatch):
    """Настоящие секунды: обычная проверка раз в минуту, а отклик уходит почти сразу после появления вакансии."""
    monkeypatch.setattr(engine, "WARM_UP", 0)
    monkeypatch.setattr(engine, "TICK", 60)
    await auto_on(g, "Сразу")
    loop = asyncio.create_task(outreach_loop(g.o))
    await asyncio.sleep(0.3)
    try:
        await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
        for _ in range(60):
            if g.gmail.inbox:
                break
            await asyncio.sleep(0.05)
        assert to_whom(g) == [HR]
    finally:
        loop.cancel()


async def test_friends_vacancy_does_not_wake_the_owner(g):
    await auto_on(g, "Сразу")
    await g.ticks(1, step=0)
    await g.db.add_words(FRIEND, "include", ["повар"])
    before = g.o._auto_at
    g.o._wake.clear()
    await arrives(g, f"Повар в кафе, Астана. Пишите на {HR}")
    assert g.o._auto_at == before > 0 and not g.o._wake.is_set()
    await g.ticks(3)
    assert not g.gmail.inbox


async def test_immediate_test_mode_goes_to_me(g):
    await g.h.press(ADMIN, "otk:auto:0")
    assert "Пока включён тест" in g.h.toast
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await arrives(g, "SOC-инженер\nАлматы, другой отдел. Пишите @hr_halyk")
    await g.ticks(2)
    assert to_whom(g) == ["owner@gmail.com"] and [s.to for s in g.account.sent] == ["me"]
    told = await g.told()
    assert told.count("Тест: автомат откликнулся") == 2 and "ничего не получит" in told


# ---------- 5 и 30 минут ----------
@pytest.mark.parametrize("label, minutes", [("Через 5", 5), ("Через 30", 30)])
async def test_warning_then_sending(g, label, minutes):
    await auto_on(g, label)
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await g.ticks(1, step=0)
    [warning] = [i for i in g.outbox.to(ADMIN) if "Автомат: отправлю в" in i.text]
    assert f"отправлю в 12:{minutes:02d}" in warning.text and "Знаю Linux" in warning.text and HR in warning.text
    assert [b.text for b in warning.markup.inline_keyboard[0]] == ["❌ Отмена", "🚀 Отправить сейчас"]
    g.clock.t += minutes * 60 - 20
    await g.ticks(1, step=0)
    assert not g.gmail.inbox
    g.clock.t += 40
    await g.ticks(1, step=0)
    assert to_whom(g) == [HR] and "Автомат откликнулся" not in await g.told()          # текст владелец уже видел: отчёт короткий
    assert "Отклик отправлен" in await g.told()


@pytest.mark.parametrize("label", ["Через 5", "Через 30"])
async def test_cancel_and_send_now(g, label):
    await auto_on(g, label)
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await arrives(g, "SOC-инженер\nАлматы, другой отдел. Пишите на two@x.kz")
    await g.ticks(1, step=0)
    one, two = await g.o.queue()
    await g.h.press(ADMIN, f"otk:no:{one.id}")
    await g.h.press(ADMIN, f"otk:now:{two.id}")
    await g.ticks(1, step=0)
    assert to_whom(g) == [two.contact]
    await g.ticks(20)
    assert len(g.gmail.inbox) == 1


async def test_no_warning_no_sending(g):
    """Текст до владельца не дошёл: «Отменить» он не мог, поэтому отклик остаётся в черновиках."""
    await auto_on(g, "Через 5")
    break_messages(g, "Автомат: отправлю")
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await g.ticks(5)
    assert not g.gmail.inbox and len(await g.o.drafts()) == 1


# ---------- ночь и часы ----------
async def test_night_vacancies_go_in_the_morning_best_first(g):
    """Ночью AI проверяет сразу, но никому ничего не отправляет. Утром уходят лучшие — и сначала самые подходящие."""
    await auto_on(g, "Сразу")
    await g.o.set(limit=2, mail_limit=2)
    g.clock.at(2, 0)
    for i, score in enumerate((9, 10, 8, 10, 9)):
        await arrives(g, f"SOC-аналитик номер {'абвгд'[i] * 5}\nАстана. Пишите на hr{i}@night.kz", score)
        g.clock.t += 600
    assert g.ai.calls == 5
    await g.ticks(10)
    g.clock.at(9, 59)
    await g.ticks(1, step=0)
    assert not g.gmail.inbox and "откликнулся" not in await g.told()
    g.clock.at(10, 0)
    await g.ticks(4, step=15)
    assert to_whom(g) == ["hr3@night.kz", "hr1@night.kz"]                 # обе по 10; из них сначала свежая
    assert "Ещё 2 подходящие вакансии ждут" in await g.told()
    g.clock.at(10, 0, days=1)
    await g.ticks(4, step=15)
    assert to_whom(g)[2:] == ["hr4@night.kz", "hr0@night.kz"]             # остальные — на следующий день, оценка 8 не прошла


async def test_night_with_delay_warns_in_the_morning(g):
    await auto_on(g, "Через 5")
    g.clock.at(3)
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await g.ticks(5)
    assert "отправлю в" not in await g.told()                             # ночью не будит
    g.clock.at(10, 0)
    await g.ticks(1, step=0)
    assert "отправлю в 10:05" in await g.told()


@pytest.mark.parametrize("window, hour, minute, goes", [("10-19", 9, 59, False), ("10-19", 10, 0, True), ("10-19", 18, 59, True), ("10-19", 19, 0, False),
                                                        ("9-21", 8, 59, False), ("9-21", 9, 0, True), ("9-21", 20, 59, True), ("9-21", 21, 0, False)])
async def test_working_hours_setting(g, window, hour, minute, goes):
    await auto_on(g, "Сразу")
    await g.h.press(ADMIN, f"otk:win:{window}")
    g.clock.at(hour, minute)
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await arrives(g, "SOC-инженер\nАлматы, другой отдел. Пишите @hr_halyk")
    await g.ticks(1, step=0)
    assert bool(g.gmail.inbox) is goes and bool(g.account.sent) is goes


async def test_evening_pack_leaves_the_best_for_the_automation(g):
    """Лимит исчерпан: лучшее автомат отправит утром сам. Вечерняя пачка не забирает его в черновики, где нужно нажимать."""
    await auto_on(g, "Сразу")
    await g.o.set(mail_limit=1)
    for i, score in enumerate((10, 9, 8)):
        await arrives(g, f"SOC-аналитик номер {'абв'[i] * 5}\nАстана. Пишите на hr{i}@x.kz", score)
    g.clock.at(18, 1)
    await g.ticks(3)
    await g.o.set(mail_limit=10)
    await g.o.build_pack()
    assert to_whom(g)[0] == "hr0@x.kz" and [a.contact for a in await g.o.drafts()] == ["hr2@x.kz"]       # 8 — только в пачку
    g.clock.at(10, 1, days=1)
    await g.ticks(2)
    assert to_whom(g) == ["hr0@x.kz", "hr1@x.kz"]


# ---------- оценка и лимит ----------
@pytest.mark.parametrize("score", [8, 9])
async def test_score_setting(g, score):
    await auto_on(g, "Сразу")
    await g.h.press(ADMIN, f"otk:score:{score}")
    for i, s in enumerate((7, 8, 9)):
        await arrives(g, f"SOC-аналитик номер {'абв'[i] * 5}\nАстана. Пишите на hr{i}@x.kz", s)
    await g.ticks(4, step=30)
    assert sorted(to_whom(g)) == [f"hr{i}@x.kz" for i, s in enumerate((7, 8, 9)) if s >= score]
    for bad in ("1", "6", "10"):
        await g.h.press(ADMIN, f"otk:score:{bad}")
    assert g.o.opt.auto_score == score


async def test_telegram_pause_and_common_limit_stay(w):  # noqa: F811
    """Паузы 2–5 минут и общий лимит 5 действуют и в режиме «сразу»."""
    await auto_on(w, "Сразу")
    w.clock.at(10, 0)
    times = []

    async def note(_):
        times.append(w.clock())
    w.account.on_send = note
    for i in range(8):
        await arrives(w, f"SOC-аналитик номер {'абвгдежз'[i] * 5}\nАстана. Пишите @hr_fast{i}")
    await w.ticks(200, step=20)
    assert len(times) == 5 and all(120 <= b - a <= 330 for a, b in zip(times, times[1:]))
    assert (await w.told()).count("Лимит откликов на сегодня исчерпан") == 1


# ---------- сбои ----------
async def test_ai_was_down_when_the_vacancy_appeared(g):
    await auto_on(g, "Сразу")
    g.ai.down = True
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await g.ticks(3)
    assert not g.gmail.inbox
    g.ai.down = False
    await g.ticks(2, step=130)
    assert to_whom(g) == [HR]


async def test_ai_cannot_write_a_good_text(g):
    """AI дважды выдумывает факты: отклик не уходит, запросы не тратятся без конца, владелец узнаёт."""
    await auto_on(g, "Сразу")
    g.ai.reply = "Здравствуйте! Имею опыт работы со Splunk 5 лет и сертификат CEH. Резюме приложено."
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await g.ticks(30)
    assert not g.gmail.inbox and g.ai.drafts == 4
    assert (await g.told()).count("Не смог написать отклик") == 1


async def test_long_outage_does_not_need_the_owner(g):
    """Связи не было час: автомат сам дождался и отправил один раз."""
    await auto_on(g, "Сразу")
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    g.gmail.fail["connect"] = ["drop"] * 24                               # 12 попыток на двух портах
    await g.ticks(12)
    assert not g.gmail.inbox
    await g.ticks(3)
    assert to_whom(g) == [HR] and "черновики" not in await g.told()


async def test_stop_turns_off_everything_at_once(g):
    await auto_on(g, "Через 5")
    await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await arrives(g, "SOC-инженер\nАлматы, другой отдел. Пишите @hr_halyk")
    await g.ticks(1, step=0)
    await g.h.press(ADMIN, "otk:stop")
    await arrives(g, "SOC-стажёр\nШымкент, третий отдел. Пишите на new@x.kz")
    await g.ticks(20)
    assert not g.gmail.inbox and not g.account.sent and not g.o.opt.auto and len(await g.o.drafts()) == 2


async def test_automation_ignores_vacancy_when_it_is_edited_after_sending(g):
    await auto_on(g, "Сразу")
    m = await arrives(g, f"SOC-аналитик\nАстана. Пишите на {HR}")
    await g.ticks(1)
    m = await g.h.service.ingest(Incoming(GROUP, m.message_id, m.date, f"SOC-аналитик\nАстана, срочно! Пишите на {HR} или new@x.kz"))
    await g.h.service.deliver([m])
    await g.ticks(5)
    assert to_whom(g) == [HR]


# ---------- куда бот сам не пишет ----------
async def test_phone_site_and_picture_are_shown_at_once(g):
    await auto_on(g, "Сразу")
    cases = {"+7 701 123 45 67": "SOC-аналитик\nАстана. Звонить +7 701 123 45 67", "https://x.kz/job": "SOC-инженер\nАнкета https://x.kz/job",
             "@hr_picture": "SOC-стажёр\nПодробности\n\n🖼 Текст с картинки:\nПисать @hr_picture"}
    for contact, text in cases.items():
        g.ai.contact = contact
        await arrives(g, text)
    await g.ticks(3)
    told = await g.told()
    assert told.count("откликнуться нужно вам") == 3 and not g.gmail.inbox and not g.account.sent
    assert all(contact in told for contact in cases) and "просят звонить" in told and "только на сайте" in told and "только на картинке" in told
    assert told.count("Знаю Linux") == 3                                  # у каждой готовый текст
    [a, *_] = await g.o.hand()
    await g.h.press(ADMIN, f"otk:done:{a.id}")
    assert await g.db.is_applied(ADMIN, a.chat_id, a.message_id)


async def test_not_more_than_five_such_vacancies_a_day(g):
    await auto_on(g, "Сразу")
    for i in range(8):
        g.ai.contact = f"+7 701 123 45 6{i}"
        await arrives(g, f"SOC-аналитик номер {'абвгдежз'[i] * 5}\nАстана. Звонить +7 701 123 45 6{i}")
    await g.ticks(5)
    assert (await g.told()).count("откликнуться нужно вам") == 5


# ---------- письмо ----------
async def test_letters_differ_and_have_no_long_dashes(g):
    """Каждый раз другая подсказка для AI, длинные тире убираются, повтор слово в слово пишется заново."""
    await auto_on(g, "Сразу")
    hints, base = set(), "Здравствуйте! Меня зовут Досхан — студент. Заинтересовала вакансия SOC-аналитика. Знаю Linux — и сети. Резюме приложил."
    for i in range(4):
        g.ai.reply = [base, base.replace("Здравствуйте", "Добрый день").replace("Знаю Linux — и сети", "Хорошо понимаю сети, работаю в Linux")]
        await arrives(g, f"SOC-аналитик номер {'абвг'[i] * 5}\nАстана. Пишите на hr{i}@x.kz")
        await g.ticks(1)
        hints.add(g.ai.asked["hint"])
        assert g.ai.asked["title"].startswith("SOC-аналитик") and g.ai.asked["name"] == "Досхан"
    texts = [m.text for m in g.gmail.inbox]
    assert len(texts) == 4 and not any("—" in t or "–" in t for t in texts) and "Досхан - студент" in texts[0]
    assert len(hints) > 1 and "Добрый день" in texts[1]                   # второе повторило бы первое, поэтому написано заново


def test_hints_are_various():
    rnd = random.Random(1)
    for lang in ("ru", "kk", "en"):
        assert len({reply.style(rnd, lang) for _ in range(60)}) > 30


async def test_prompt_for_letters():
    seen = []

    async def transport(method, url, headers, payload):
        seen.append(payload)
        return 200, json.dumps({"choices": [{"message": {"content": "Здравствуйте!"}}]}), {}
    ai = SmartAI(LLM([Provider("groq", "https://x", "k", ["m"], fixed_model="m")], transport=transport))
    await ai.draft_reply("Ищем SOC", "Студент", "Досхан", lang="ru", attached=True, title="SOC-аналитик", hint="начни с вакансии",
                         fix="слишком длинно")
    await ai.draft_reply("We need SOC", "Студент", "Doskhan", lang="en", attached=True)
    await ai.draft_reply("SOC керек", "Студент", "Досхан", lang="kk", attached=True)
    system, user = (m["content"] for m in seen[0]["messages"])
    assert "3-4 коротких" in system and "Меня зовут Досхан" in system and "длинные тире" in system and "ТОЛЬКО факты" in system
    assert "ДОЛЖНОСТЬ: SOC-аналитик" in user and "начни с вакансии" in user and "слишком длинно" in user and "Ищем SOC" in user
    assert "английский" in seen[1]["messages"][0]["content"] and "My name is Doskhan" in seen[1]["messages"][0]["content"]
    assert "казахский" in seen[2]["messages"][0]["content"]
    assert seen[0]["temperature"] > 0.4


async def test_ai_is_asked_about_mail_only_when_there_is_an_address():
    seen = []

    async def transport(method, url, headers, payload):
        seen.append(payload["messages"][0]["content"])
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps({
            "is_vacancy": True, "title": "SOC", "contact": "@hr_kaspi", "email": "HR@kaspi.kz", "telegram_only": True,
            "mail_subject": "SOC-1", "scores": {}})}}]}), {}
    ai = SmartAI(LLM([Provider("groq", "https://x", "k", ["m"], fixed_model="m")], transport=transport))
    a = await ai.analyze("SOC, пишите @hr_kaspi", {})
    assert "mail_subject" not in seen[0] and a.email is None and not a.telegram_only and a.mail_subject == ""
    a = await ai.analyze("SOC, пишите @hr_kaspi или hr@kaspi.kz", {})
    assert "mail_subject" in seen[1] and a.email == "HR@kaspi.kz" and a.telegram_only and a.mail_subject == "SOC-1"
    assert type(a).from_cache(a.to_cache()) == a


@pytest.mark.parametrize("text, contact, mail_on, kind, to", [
    ("Пишите на hr@x.kz", "hr@x.kz", True, "email", "hr@x.kz"), ("Пишите на hr@x.kz", "hr@x.kz", False, "email", "hr@x.kz"),
    ("@hr_kaspi hr@x.kz", "@hr_kaspi", True, "email", "hr@x.kz"), ("@hr_kaspi hr@x.kz", "@hr_kaspi", False, "telegram", "hr_kaspi"),
    ("Только в Telegram @hr_kaspi, не на hr@x.kz", "hr@x.kz", True, "telegram", "hr_kaspi"), ("Звоните +77011234567", "+77011234567", True, "phone", "+77011234567"),
    ("Без контактов", "", True, None, ""), ("Без контактов", "@invented", True, None, ""), ("Без контактов", "no@invented.kz", True, None, "")])
def test_one_target_for_every_vacancy(text, contact, mail_on, kind, to):
    from jobbot.ai import Analysis
    got = target_of(StoredMessage(1, 1, 0, text, "h"), Analysis(contact=contact), mail_on)
    assert (got.kind, got.contact) == (kind, to) if kind else got is None


# ---------- база ----------
async def test_first_branch_version_is_upgraded(tmp_path):
    """База первой версии откликов: новые поля добавляются, отклики на месте, рядом — копия."""
    path = tmp_path / "bot.db"
    d = Database(path)
    await d.connect()
    await d.add_user(1, "Аня")
    m = StoredMessage(GROUP, 1, now(), "SOC", "h")
    await d.save_message(m)
    await d.add_application(m, 1, kind="telegram", contact="hr_kaspi", text="Здравствуйте", status="sent", test=0, sent_at=now())
    for column in ("subject", "manual", "warned_at"):
        await d._exec(f"ALTER TABLE outreach DROP COLUMN {column}")
    await d.close()
    d = Database(path)
    await d.connect()
    [a] = await d.applications(1, "sent")
    assert (a.contact, a.subject, a.manual, a.warned_at) == ("hr_kaspi", "", "", 0) and await d.was_contacted(1, "hr_kaspi", 0, 1, False)
    await d.close()
    assert (tmp_path / "bot.before-upgrade.db").exists()


assert DAY == 24 * HOUR
