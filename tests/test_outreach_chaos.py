"""Хаос: две недели случайных нажатий, обрывов связи и перезапусков. После каждой отправки проверяются все правила.

Отдельные тесты проверяют то, о чём я подумал. Этот ищет сочетания, о которых не подумал никто."""
import random

import pytest
from telethon.errors import FloodWaitError, PeerFloodError, UserPrivacyRestrictedError

from jobbot.db import now
from jobbot.outreach import AUTO_LIMIT, Outreach

from .harness import ADMIN
from .test_outreach import DAY, GROUP, HOUR, w  # noqa: F401

PEOPLE = [f"hr_person{i}" for i in range(14)]


class Judge:
    """Смотрит на каждую отправку в тот миг, когда она уходит в Telegram."""

    def __init__(self, w):
        self.w = w
        self.times: list[int] = []
        self.days: dict[tuple, int] = {}
        self.broken: list[str] = []
        self.stats = {"real": 0, "test": 0, "auto": 0, "unsure": 0, "restart": 0, "halt": 0}

    async def look(self, request):
        """Нарушения записываем, а не бросаем: ошибку внутри отправки бот примет за обрыв связи."""
        w, o, t = self.w, self.w.o, self.w.clock()
        real = hasattr(request.peer, "user_id")
        a = next(x for x in await w.db.applications(ADMIN, "sending") if x.random_id == request.random_id)
        day, hour = w.h.service.local_day(), w.h.service.local_hour()

        def rule(ok: bool, what: str) -> None:
            if not ok:
                self.broken.append(f"{what}: отклик {a.id}, {day} {hour}:00")
        rule(not o.opt.stop, "отправка после «Остановить»")
        rule(not (real and (o.opt.test or a.test)), "тест ушёл работодателю")
        rule(10 <= hour < 19, "нерабочее время")
        rule(not self.times or t - self.times[-1] >= 120, "нет паузы")
        self.times.append(t)

    async def count(self, sent):
        """Лимиты считаем по тому, что действительно дошло."""
        w, o, real = self.w, self.w.o, sent.to != "me"
        a = next(x for x in await w.db.applications(ADMIN, "sending") if x.random_id == sent.random_id)
        day = w.h.service.local_day()

        def rule(ok: bool, what: str) -> None:
            if not ok:
                self.broken.append(f"{what}: отклик {a.id}, {day}")
        key = (day, real)
        self.days[key] = self.days.get(key, 0) + 1
        rule(self.days[key] <= o.opt.limit, "превышен дневной лимит")
        if a.mode == "auto":
            self.stats["auto"] += 1
            self.days[key + ("auto",)] = self.days.get(key + ("auto",), 0) + 1
            rule(self.days[key + ("auto",)] <= AUTO_LIMIT, "автомат превысил свой лимит")
            rule(any(f"@{a.contact}" in i.text and "Автомат: отправлю" in i.text for i in w.outbox.to(ADMIN)),
                 "автомат не предупредил")
        self.stats["real" if real else "test"] += 1


async def press_visible(w, rnd, *starts):
    """Нажать одну из кнопок под одним из последних сообщений бота."""
    seen = [(None, b) for i in w.outbox.to(ADMIN)[-6:] if i.markup for row in i.markup.inline_keyboard for b in row]
    seen += [(m, b) for m in w.h.visible(ADMIN)[-3:] if m.reply_markup for row in m.reply_markup.inline_keyboard for b in row]
    options = [(m, b.callback_data) for m, b in seen if (b.callback_data or "").removeprefix("n:").startswith(starts)]
    if options:
        m, data = rnd.choice(options)
        await w.h.press(ADMIN, data, m)


async def restart(w, judge):
    o = Outreach(w.h.service, w.o.messenger, w.o.cv, random.Random(judge.stats["restart"]))
    await o.load()
    w.o = w.h.outreach = o
    w.h.dp["outreach"] = o
    await o.recover()
    judge.stats["restart"] += 1


async def answer_unsure(w, rnd, judge):
    """Владелец смотрит в чат и отвечает. Иногда ошибается: говорит «не ушло», хотя сообщение дошло."""
    for a in await w.db.applications(ADMIN, "sending"):
        if a.note == "unsure" and rnd.random() < 0.7:
            arrived = any(s.random_id == a.random_id for s in w.account.sent)
            what = "yes" if arrived and rnd.random() < 0.6 else rnd.choice(["again", "again", "lost"])
            if arrived and what == "lost":
                what = "yes"
            await w.h.press(ADMIN, f"otk:{what}:{a.id}")
            judge.stats["unsure"] += 1


@pytest.mark.parametrize("seed", range(6))
async def test_rules_hold_in_chaos(w, seed):  # noqa: F811
    rnd = random.Random(seed)
    judge = Judge(w)
    w.account.on_send, w.account.on_delivered = judge.look, judge.count
    w.o.rnd = random.Random(seed)
    await w.o.set(limit=rnd.choice([3, 5, 7]), test=seed == 0)
    w.clock.at(9)
    # база считает возраст вакансий по настоящим часам, поэтому игровое время идёт в прошлом: последние две недели
    w.clock.t = now() - 14 * DAY - (now() + 5 * HOUR) % DAY + 9 * HOUR
    w.h.service.matching.__func__.__globals__["now"] = w.clock
    n = 0
    try:
        for step in range(600):
            p = rnd.random()
            if p < 0.10:
                n += 1
                await w.vacancy(rnd.choice(PEOPLE), text=f"SOC аналитик {'абвгдежзик'[n % 10] * (n // 10 + 2)}, офис, писать @"
                                + (name := rnd.choice(PEOPLE)), score=rnd.choice([7, 8, 9, 10]), date=w.clock() - rnd.randint(0, 4 * DAY))
                if name not in w.account.people:
                    w.account.person(name)
            elif p < 0.14:
                await w.h.press(ADMIN, "otk:find")
            elif p < 0.20:
                await w.send_all()
            elif p < 0.24:
                await press_visible(w, rnd, "otk:")
            elif p < 0.26:
                await press_visible(w, rnd, "otk:no", "otk:now", "otk:go", "otk:all")
            elif p < 0.28 and n:
                await w.h.press(ADMIN, f"otk:new:{GROUP}:{rnd.randint(1, n)}")
            elif p < 0.29:
                await w.h.press(ADMIN, "otk:stop")
            elif p < 0.33 and w.o.opt.stop:
                await w.h.press(ADMIN, "otk:resume:ok")
            elif p < 0.35:
                await w.h.press(ADMIN, rnd.choice(["otk:mode:r", "otk:mode:r", "otk:mode:t"]) if seed else "otk:mode:t")
            elif p < 0.38:
                await w.h.press(ADMIN, "otk:auto:on" if rnd.random() < 0.8 else "otk:auto:off")
            elif p < 0.42:
                kind = rnd.choice(["fail", "fail_after", "fail_after", "check_fail"])
                getattr(w.account, kind).append(rnd.choice([ConnectionError(), TimeoutError()]))
            elif p < 0.425:
                w.account.fail.append(rnd.choice([PeerFloodError(None), FloodWaitError(None, capture=2000),
                                                  UserPrivacyRestrictedError(None)]))
            elif p < 0.44:
                judge.stats["halt"] += bool(w.o.opt.stop)
                await restart(w, judge)
            await answer_unsure(w, rnd, judge)
            await w.o.tick()
            await w.h.service.sender.join()
            w.clock.t += rnd.choice([15, 60, 200, 330, 900, 3600])
            if not 9 <= w.h.service.local_hour() < 20:       # ночь пропускаем
                w.clock.t += 13 * HOUR
            w.h.session.messages = dict(list(w.h.session.messages.items())[-15:])
    finally:
        w.h.service.matching.__func__.__globals__["now"] = now
    assert not judge.broken, judge.broken
    got = [s for s in w.account.sent if s.to != "me"]
    assert len({s.to for s in got}) == len(got), "одному человеку ушло дважды"
    ids = [s.random_id for s in w.account.sent]
    assert len(set(ids)) == len(ids), "одно сообщение ушло дважды"
    texts = " ".join(i.text for i in w.outbox.to(ADMIN))
    assert "Сбой в откликах" not in texts
    rows = await w.db.applications(ADMIN, "sent")
    for a in rows:
        assert a.test or await w.db.is_applied(ADMIN, a.chat_id, a.message_id)
    assert seed or not got                                       # тестовый режим: работодателям — ничего
    assert judge.stats["test" if seed == 0 else "real"] > 3 and judge.stats["restart"] > 3, judge.stats
    print(seed, judge.stats)
