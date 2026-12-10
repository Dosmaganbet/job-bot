import asyncio

import pytest

from jobbot.db import Database
from jobbot.sender import Outgoing, Sender
from jobbot.service import VacancyService


class FakeOutbox:
    """Вместо настоящей отправки в Telegram складывает сообщения в список."""

    def __init__(self):
        self.items: list[Outgoing] = []

    async def send(self, item: Outgoing) -> None:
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
    return FakeOutbox()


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
        self.llm = type("L", (), {"has_vision": lambda self: True})()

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
        a = Analysis(is_vacancy="резюме" not in low, scam="в день" in low,
                     scam_reason="обещают большой доход без опыта" if "в день" in low else "",
                     title=text.splitlines()[0][:40], city="Астана" if "астан" in low else "",
                     level="junior" if "junior" in low else "", summary="Суть: " + text[:30],
                     contact="@hr" if "@hr" in low else "",
                     skills=(["Linux", "SIEM"] if "soc" in low else []) + (["Python"] if "python" in low else []))
        for uid in profiles:
            a.scores[uid] = (self.scores.get(uid, 8), "тест")
        return a

    async def make_filter(self, profile):
        from jobbot.ai import AIUnavailable
        if self.down:
            raise AIUnavailable("down")
        return {"profile": "Ищет: " + profile, "include": ["soc", "pentest"], "exclude": ["senior"],
                "required": []}

    async def draft_reply(self, vacancy, about, name, lang="auto"):
        if lang == "en":
            return f"Hello! I am {name}."
        return f"Здравствуйте! Я {name}. {about[:20]}"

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
