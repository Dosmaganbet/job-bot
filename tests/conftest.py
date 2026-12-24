import asyncio
import re

import pytest

from jobbot.db import Database
from jobbot.sender import Outgoing, Sender
from jobbot.service import VacancyService


class FakeOutbox:
    """Вместо настоящей отправки в Telegram складывает сообщения в список."""

    def __init__(self):
        self.items: list[Outgoing] = []
        self.errors: list[str] = []

    async def send(self, item: Outgoing) -> None:
        from .harness import check_markup, check_text
        try:                                   # те же строгие правила, что у настоящего Telegram
            check_text(item.text, 1024 if item.photo else 4096)
            check_markup(item.markup)
        except AssertionError as e:
            self.errors.append(str(e))
        self.items.append(item)

    def to(self, chat_id: int) -> list[Outgoing]:
        return [i for i in self.items if i.chat_id == chat_id]


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "test.db")
    await d.connect()
    yield d
    await d.close()


@pytest.fixture
async def outbox():
    box = FakeOutbox()
    yield box
    assert not box.errors, box.errors


@pytest.fixture
async def sender(outbox):
    s = Sender(outbox.send, global_interval=0, per_chat_interval=0)
    task = asyncio.create_task(s.run())
    yield s
    task.cancel()


@pytest.fixture
async def service(db, sender):
    return VacancyService(db, sender, admin_id=1, lookback_days=3, max_backlog=5)


class FakeAI:
    """Вместо настоящего AI: правила зашиты в тест, интернет не нужен."""

    configured = True

    def __init__(self):
        self.calls = 0
        self.down = False
        self.scores = {}          # uid -> оценка
        self.contact = ""         # какой контакт «нашёл» AI; "text" — первое @имя или почта из текста
        self.mail = {}            # что ещё AI ответил про почту: email, telegram_only, mail_subject
        self.old_analysis = False
        self.reply = "Здравствуйте! Меня заинтересовала вакансия. Знаю Linux и сети, быстро учусь. Готов созвониться."
        self.heard = "Ищу стажировку SOC в Астане"
        self.llm = type("L", (), {"has_vision": lambda self: True, "vision_ready": lambda self: True})()

    def available(self):
        return not self.down

    def status(self):
        return "тестовый AI"

    async def analyze(self, text, profiles):
        from jobbot.ai import AIUnavailable, Analysis
        if self.down:
            raise AIUnavailable("down")
        self.calls += 1
        low = text.lower()
        contact = "@hr" if "@hr" in low else ""
        mails = re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]*\w", text)
        if self.contact:
            names = re.findall(r"(?<![\w.])@\w{5,}", text) + mails
            contact = self.contact if self.contact != "text" else names[0] if names else ""
        a = Analysis(is_vacancy="резюме" not in low, scam="в день" in low,
                     scam_reason="обещают большой доход без опыта" if "в день" in low else "",
                     title=text.splitlines()[0][:40], city="Астана" if "астан" in low else "",
                     level="junior" if "junior" in low else "", summary="Суть: " + " ".join(text[:30].split()),
                     contact=contact, **self.mail_answer(mails),
                     skills=(["Linux", "SIEM"] if "soc" in low else []) + (["Python"] if "python" in low else []))
        for uid in profiles:
            a.scores[uid] = (self.scores.get(uid, 8), "тест")
        return a

    def mail_answer(self, mails):
        """Что AI ответил про почту. None — «разбор из прошлой версии», тогда про почту не спрашивали."""
        if self.old_analysis:
            return {}
        return {"email": mails[0] if mails else None} | self.mail

    async def make_filter(self, profile):
        from jobbot.ai import AIUnavailable
        if self.down:
            raise AIUnavailable("down")
        return {"profile": "Ищет: " + profile, "include": ["soc", "pentest"], "exclude": ["senior"],
                "required": []}

    async def draft_reply(self, vacancy, about, name, lang="auto", again=False, attached=False, **kw):
        if self.down:
            from jobbot.ai import AIUnavailable
            raise AIUnavailable("down")
        if attached:
            self.drafts = getattr(self, "drafts", 0) + 1
            self.asked = {"name": name, "lang": lang, **kw}
            if lang == "en":
                return "Hello! I am interested in this position. I know Linux and networks. I can have a call any time."
            return self.reply.pop(0) if isinstance(self.reply, list) else self.reply
        if lang == "en":
            return f"Hello! I am {name}."
        return f"Здравствуйте! Я {name}. {about[:20]}" + (" (вариант 2)" if again else "")

    def has_voice(self):
        return True

    async def transcribe(self, audio):
        assert audio
        return self.heard

    async def read_image(self, image, caption=""):
        return "Требуется SOC аналитик, Астана, писать @hr_pic"

    async def interview_prep(self, vacancy, about):
        return {"questions": [{"q": "Tell me about yourself", "ru": "Расскажите о себе",
                               "a": "I am a 3rd year student.", "tip": "Коротко: учёба и навыки"}],
                "ask": ["What will my first tasks be?"], "review": ["основы SIEM"]}

    async def resume_tips(self, about, profile, skills, total, samples):
        self.tips_args = (skills, total)
        return {"have": ["Linux"], "missing": [{"skill": "SIEM", "count": 5, "how": "Splunk Fundamentals"}],
                "about_fix": "Студент, знаю Linux.", "tips": ["Пишите про лабы"]}


@pytest.fixture
async def fake_ai():
    return FakeAI()


@pytest.fixture
async def ai_service(db, sender, fake_ai):
    return VacancyService(db, sender, admin_id=1, lookback_days=3, max_backlog=5, ai=fake_ai, ai_min_score=5)


async def _fake_score_batch(self, ctx, items):
    from jobbot.ai import AIUnavailable
    if self.down:
        raise AIUnavailable("down")
    self.batch_calls = getattr(self, "batch_calls", 0) + 1
    return {i: (1 if "бухгалтер" in t.lower() else 9, "пачка") for i, t in items}

FakeAI.score_batch = _fake_score_batch
