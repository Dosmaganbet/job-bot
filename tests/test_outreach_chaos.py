"""Хаос: две недели случайных нажатий, обрывов связи и перезапусков. После каждой отправки проверяются все правила.

Отдельные тесты проверяют то, о чём я подумал. Этот ищет сочетания, о которых не подумал никто: Telegram и почта вместе,
автомат в трёх режимах, неверный пароль, «Остановить» и выключение сервера прямо посреди письма."""
import asyncio
import random
import threading

import pytest
from telethon.errors import FloodWaitError, PeerFloodError, UserPrivacyRestrictedError

from jobbot.db import now
from jobbot.outreach import DELAYS, MAIL_MAX, WINDOWS, Outreach

from .fake_gmail import ADDRESS, STAGES
from .harness import ADMIN
from .test_mail import g  # noqa: F401
from .test_outreach import DAY, GROUP, HOUR, w  # noqa: F401

PEOPLE = [f"hr_person{i}" for i in range(14)]
MAILS = [f"hr{i}@company.kz" for i in range(18)]
REFUSALS = [(550, "5.4.5 Daily user sending limit exceeded"), (552, "5.7.0 blocked"), (451, "4.3.0 try later")]


class Judge:
    """Смотрит на каждую отправку в тот миг, когда она уходит."""

    def __init__(self, w):
        self.w = w
        self.times: list[int] = []
        self.days: dict[tuple, int] = {}
        self.broken: list[str] = []
        self.late = False                       # «Остановить» нажали, когда письмо уже было у Gmail
        self.stats = dict.fromkeys(("real", "test", "mail", "mail_test", "auto", "fast", "unsure", "restart", "halt", "mail_halt", "middle"), 0)

    def rule(self, ok: bool, what: str, a) -> None:
        """Нарушения записываем, а не бросаем: ошибку внутри отправки бот примет за обрыв связи."""
        if not ok:
            self.broken.append(f"{what}: отклик {a.id} ({a.kind}, {a.mode}), {self.w.h.service.local_day()} {self.w.h.service.local_hour()}:00")

    async def row(self, number: int):
        return next(x for x in await self.w.db.applications(ADMIN, "sending", "draft", "sent") if x.random_id == number)

    async def common(self, a, real: bool) -> None:
        o = self.w.o
        start, end = WINDOWS[o.opt.hours]
        self.rule(not o.opt.stop or self.late, "отправка после «Остановить»", a)
        self.rule(not (real and (o.opt.test or a.test)), "тест ушёл работодателю", a)
        self.rule(start <= self.w.h.service.local_hour() < end, "нерабочее время", a)
        self.rule(not a.manual, "отправил то, что должен был только показать", a)
        if a.mode == "auto":
            self.stats["auto"] += 1
            self.stats["fast"] += not a.warned_at
            warned = any(a.text[:60] in i.text and "Автомат: отправлю" in i.text for i in self.w.outbox.to(ADMIN))
            self.rule(bool(a.warned_at) <= warned, "автомат не предупредил", a)

    def limit(self, a, real: bool, limit: int) -> None:
        """Лимиты считаем по тому, что действительно дошло. Тест выключили, а в очереди остались тестовые: они приходят
        владельцу и настоящий лимит не занимают."""
        if not real and not self.w.o.opt.test:
            return
        key = (a.kind, real, self.w.h.service.local_day())
        self.days[key] = self.days.get(key, 0) + 1
        self.rule(self.days[key] <= limit, "превышен дневной лимит", a)

    async def look(self, request):
        """Telegram: перед самой отправкой."""
        a, t = await self.row(request.random_id), self.w.clock()
        await self.common(a, hasattr(request.peer, "user_id"))
        self.rule(not self.times or t - self.times[-1] >= 120, "нет паузы", a)
        self.times.append(t)

    async def count(self, sent):
        """Telegram: сразу после доставки."""
        real = sent.to != "me"
        self.limit(await self.row(sent.random_id), real, self.w.o.opt.limit)
        self.stats["real" if real else "test"] += 1

    async def letters(self, seen: list) -> None:
        """Почта: письма, которые Gmail принял с прошлого раза."""
        for mail in self.w.gmail.inbox[len(seen):]:
            seen.append(mail)
            if mail.subject.startswith("Пробное письмо"):                      # письмо себе, а не отклик
                self.rule(mail.to == ADDRESS, "пробное письмо ушло чужому", await self.w.db.get_application(1))
                continue
            a, real = await self.row(number_of(mail)), mail.to != ADDRESS
            await self.common(a, real)
            self.limit(a, real, self.w.o.opt.mail_limit)
            self.stats["mail" if real else "mail_test"] += 1


def number_of(mail) -> int:
    return int(mail.msg["Message-ID"].strip("<>").split("@")[0], 16)


async def press_visible(w, rnd, *starts):
    """Нажать одну из кнопок под одним из последних сообщений бота."""
    seen = [(None, b) for i in w.outbox.to(ADMIN)[-6:] if i.markup for row in i.markup.inline_keyboard for b in row]
    seen += [(m, b) for m in w.h.visible(ADMIN)[-3:] if m.reply_markup for row in m.reply_markup.inline_keyboard for b in row]
    options = [(m, b.callback_data) for m, b in seen if (b.callback_data or "").removeprefix("n:").startswith(starts)]
    if options:
        m, data = rnd.choice(options)
        await w.h.press(ADMIN, data, m)


async def restart(w, judge):
    o = Outreach(w.h.service, w.o.messenger, w.o.cv, random.Random(judge.stats["restart"]), mailer=w.o.mailer)
    await o.load()
    w.o = w.h.outreach = o
    w.h.dp["outreach"] = o
    await o.recover()
    await o.check_mail()
    judge.stats["restart"] += 1


async def answer_unsure(w, rnd, judge):
    """Владелец смотрит в чат или в «Отправленные» и отвечает. Иногда ошибается: говорит «не ушло», хотя дошло."""
    for a in await w.db.applications(ADMIN, "sending"):
        if a.note == "unsure" and rnd.random() < 0.7:
            arrived = any(s.random_id == a.random_id for s in w.account.sent) or a.random_id in [number_of(m) for m in w.gmail.inbox]
            what = "yes" if arrived and rnd.random() < 0.8 else rnd.choice(["again", "again", "lost"])
            if arrived and what == "again" and a.kind == "email":
                what = "lost"                                   # у почты защиты от повтора нет: об этом владельца и спрашивают
            await w.h.press(ADMIN, f"otk:{what}:{a.id}")
            judge.stats["unsure"] += 1


async def tick(w, rnd, judge, middle: bool):
    """Обычная проверка. middle — «Остановить» или выключение сервера ровно в середине письма."""
    if not middle:
        return await w.o.tick()
    stage = rnd.choice(STAGES[1:])
    gate = w.gmail.hold[stage] = threading.Event()
    w.gmail.reached[stage].clear()
    task = asyncio.create_task(w.o.tick())
    while not task.done() and not w.gmail.reached[stage].is_set():
        await asyncio.sleep(0.002)
    if task.done():                                             # писем сейчас не было
        w.gmail.hold.pop(stage)
        return
    judge.stats["middle"] += 1
    judge.late = any(f.final for f in w.o._letters)
    before = len(w.gmail.inbox)
    if rnd.random() < 0.6:
        await w.h.press(ADMIN, "otk:stop")
    else:
        task.cancel()
    w.gmail.hold.pop(stage)
    if not judge.late:                                          # до последней точки: письмо не должно дойти ни при каких условиях
        await asyncio.gather(task, return_exceptions=True)
        gate.set()
        await asyncio.sleep(0.02)
        if len(w.gmail.inbox) > before:
            judge.broken.append(f"письмо ушло после «Остановить» на этапе {stage}")
    gate.set()
    await asyncio.gather(task, return_exceptions=True)
    for _ in range(100):                                        # выключились после последней точки: Gmail письмо всё равно примет
        if not judge.late or len(w.gmail.inbox) > before:
            break
        await asyncio.sleep(0.01)
    if task.cancelled():
        await restart(w, judge)


@pytest.mark.parametrize("seed", range(6))
async def test_rules_hold_in_chaos(g, seed):  # noqa: F811
    w, rnd = g, random.Random(seed)
    judge, seen, good, bad = Judge(w), [], w.o.mailer, w.gmail.mailer(password="wrongwrongwrongw")
    w.account.on_send, w.account.on_delivered = judge.look, judge.count
    w.o.rnd = random.Random(seed)
    await w.o.set(limit=rnd.choice([3, 5, 7]), mail_limit=rnd.choice([2, 4, MAIL_MAX]), test=seed == 0)
    # база считает возраст вакансий по настоящим часам, поэтому игровое время идёт в прошлом: последние две недели
    w.clock.t = now() - 14 * DAY - (now() + 5 * HOUR) % DAY + 9 * HOUR
    w.h.service.matching.__func__.__globals__["now"] = w.clock
    n = 0
    try:
        for step in range(600):
            p = rnd.random()
            if p < 0.18:
                n += 1
                name, mail = rnd.choice(PEOPLE), rnd.choice(MAILS)
                where = rnd.choice([f"писать @{name}", f"писать @{name}", f"писать на {mail}", f"писать на {mail}", f"писать {mail} или @{name}",
                                    f"писать только в Telegram @{name}, почта {mail}", f"писать на {mail}, в теме письма укажите SOC"])
                if name not in w.account.people:
                    w.account.person(name)
                await w.vacancy("", text=f"SOC аналитик {'абвгдежзик'[n % 10] * (n // 10 + 2)}\nофис, {where}",
                                score=rnd.choice([7, 8, 9, 10]), date=w.clock() - rnd.choice([60, 60, HOUR, DAY, 4 * DAY]))
                w.o.notice()
            elif p < 0.20:
                await w.h.press(ADMIN, "otk:find")
            elif p < 0.24:
                await w.send_all()
            elif p < 0.27:
                await press_visible(w, rnd, "otk:")
            elif p < 0.29:
                await press_visible(w, rnd, "otk:no", "otk:now", "otk:go", "otk:all")
            elif p < 0.31 and n:
                await w.h.press(ADMIN, f"otk:new:{GROUP}:{rnd.randint(1, n)}")
            elif p < 0.32:
                await w.h.press(ADMIN, "otk:stop")
            elif p < 0.40 and w.o.opt.stop:
                await w.h.press(ADMIN, "otk:resume:ok")
            elif p < 0.38:
                await w.h.press(ADMIN, rnd.choice(["otk:mode:r", "otk:mode:r", "otk:mode:t"]) if seed else "otk:mode:t")
            elif p < 0.43:
                await w.h.press(ADMIN, f"otk:auto:{rnd.choice([0, 0, *DELAYS])}" if rnd.random() < 0.9 else "otk:auto:off")
            elif p < 0.44:
                await w.h.press(ADMIN, rnd.choice(["otk:score:8", "otk:score:9", "otk:win:10-19", "otk:win:9-21"]))
            elif p < 0.48:
                kind = rnd.choice(["fail", "fail_after", "fail_after", "check_fail"])
                getattr(w.account, kind).append(rnd.choice([ConnectionError(), TimeoutError()]))
            elif p < 0.51:
                w.gmail.fail[rnd.choice(STAGES)].append("drop")
            elif p < 0.515:
                w.gmail.fail[rnd.choice(("mail", "data", "dot"))].append(rnd.choice(REFUSALS))
            elif p < 0.535:
                w.account.fail.append(rnd.choice([PeerFloodError(None), FloodWaitError(None, capture=2000),
                                                  UserPrivacyRestrictedError(None)]))
            elif p < 0.545:                                      # пароль сломался или его починили
                w.o.mailer = bad if w.o.mailer is good and rnd.random() < 0.4 else good
            elif p < 0.80 and w.o.opt.mail_stop:                 # владелец всё сделал и нажал «Отправить пробное письмо себе»
                judge.stats["mail_halt"] += 1
                w.o.mailer = good
                await w.h.press(ADMIN, "otk:mail:test")
            elif p < 0.58:
                judge.stats["halt"] += bool(w.o.opt.stop)
                await restart(w, judge)
            await answer_unsure(w, rnd, judge)
            due = await w.db.next_application(ADMIN, w.clock(), "email") if w.o.mail_on and not w.o.opt.stop else None
            await tick(w, rnd, judge, middle=due is not None and rnd.random() < 0.3)
            await judge.letters(seen)
            judge.late = False
            await w.h.service.sender.join()
            w.clock.t += rnd.choice([15, 60, 200, 330, 900, 3600])
            if not 8 <= w.h.service.local_hour() < 22:           # ночь пропускаем
                w.clock.t += 11 * HOUR
            w.h.session.messages = dict(list(w.h.session.messages.items())[-15:])
    finally:
        w.h.service.matching.__func__.__globals__["now"] = now
    assert not judge.broken, judge.broken
    chats = [s.to for s in w.account.sent if s.to != "me"]
    mails = [m.to for m in w.gmail.inbox if m.to != ADDRESS]
    assert len(set(chats)) == len(chats) and len(set(mails)) == len(mails), "одному человеку ушло дважды"
    ids = [s.random_id for s in w.account.sent]
    assert len(set(ids)) == len(ids), "одно сообщение ушло дважды"
    rows = await w.db.applications(ADMIN, "sent", "sending", "cancelled", "draft", "error", "approved")
    arrived = {s.random_id: "telegram" for s in w.account.sent if s.to != "me"} | {number_of(m): "email" for m in w.gmail.inbox if m.to != ADDRESS}
    vacancies = [(a.chat_id, a.message_id) for a in rows if a.random_id in arrived]
    assert len(set(vacancies)) == len(vacancies), "на одну вакансию ушло и в Telegram, и на почту"
    assert "Сбой в откликах" not in " ".join(i.text for i in w.outbox.to(ADMIN))
    for a in rows:
        assert a.test or a.status != "sent" or await w.db.is_applied(ADMIN, a.chat_id, a.message_id)
    assert seed or not (chats or mails)                          # тестовый режим: работодателям — ничего
    names = ("test", "mail_test") if seed == 0 else ("real", "mail")
    assert all(judge.stats[k] for k in (*names, "restart", "auto", "fast", "middle")), judge.stats        # игра была не пустой
    print(seed, judge.stats)
