"""Проверка диалогов бота без настоящего Telegram: запросы к Bot API перехватываются."""
import re
from datetime import datetime
from itertools import count

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import EditMessageText, GetMe, SendMessage, TelegramMethod
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from jobbot.app import build_dispatcher
from jobbot.bot import keyboards as kb
from jobbot.config import Settings
from jobbot.filters import EXCLUDE, INCLUDE
from jobbot.reader import ChatInfo, ReaderError

ADMIN = 1
FRIEND = 2
STRANGER = 3
ids = count(1)


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests: list[TelegramMethod] = []

    async def make_request(self, bot, method, timeout=None):
        self.requests.append(method)
        if isinstance(method, GetMe):
            return User(id=999, is_bot=True, first_name="Bot", username="test_job_bot")
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(message_id=next(ids), date=datetime.now(),
                           chat=Chat(id=method.chat_id or 0, type="private"), text=method.text)
        return True

    async def close(self):
        pass

    async def stream_content(self, *a, **kw):
        yield b""


class FakeReader:
    status = "работает"

    def __init__(self):
        self.synced = 0

    async def reload_sources(self):
        pass

    async def sync_all(self, backlog):
        self.synced += 1

    async def resolve(self, link):
        if "bad" in link:
            raise ReaderError("Группа с таким именем не найдена")
        return ChatInfo(-100555, "IT Jobs", "itjobs")

    async def my_groups(self):
        return [ChatInfo(-100555, "IT Jobs", "itjobs"), ChatInfo(-100666, "Работа Астана", None)]

    async def describe(self, username):
        if username.startswith("hr_"):
            return {"kind": "user", "title": "", "members": 0}
        return {"kind": "channel", "title": f"Канал {username}", "members": 1500}

    async def join(self, username):
        self.joined = username
        return ChatInfo(-100777, f"Канал {username}", username)


class Harness:
    def __init__(self, db, service, sender, **settings_kw):
        self.session = FakeSession()
        self.bot = Bot("42:TEST", session=self.session)
        self.db = db
        self.reader = FakeReader()
        settings = Settings(bot_token="42:TEST", api_id=1, api_hash="h", admin_id=ADMIN, **settings_kw)
        self.dp = build_dispatcher(db=db, settings=settings, service=service, reader=self.reader, sender=sender)

    def _user(self, uid):
        return User(id=uid, is_bot=False, first_name=f"User{uid}")

    async def say(self, uid, text) -> list[str]:
        start = len(self.session.requests)
        msg = Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=uid, type="private"),
                      from_user=self._user(uid), text=text)
        await self.dp.feed_update(self.bot, Update(update_id=next(ids), message=msg))
        return self._texts(start)

    async def press(self, uid, data) -> list[str]:
        start = len(self.session.requests)
        msg = Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=uid, type="private"),
                      from_user=self._user(999), text="кнопки")
        cb = CallbackQuery(id=str(next(ids)), from_user=self._user(uid), chat_instance="x", data=data, message=msg)
        await self.dp.feed_update(self.bot, Update(update_id=next(ids), callback_query=cb))
        return self._texts(start)

    def _texts(self, start):
        return [r.text for r in self.session.requests[start:] if isinstance(r, (SendMessage, EditMessageText))]

    def last_markup(self):
        for r in reversed(self.session.requests):
            if isinstance(r, (SendMessage, EditMessageText)) and r.reply_markup is not None:
                return r.reply_markup


@pytest.fixture
async def h(db, service, sender):
    return Harness(db, service, sender)


async def test_stranger_is_refused(h):
    out = await h.say(STRANGER, "/start")
    assert "код приглашения" in out[0]
    out = await h.say(STRANGER, "привет")
    assert "только по приглашению" in out[0]
    out = await h.say(STRANGER, "ABCDEF12")
    assert "не подошёл" in out[0]
    out = await h.press(STRANGER, "recent")
    assert out == []
    assert await h.db.get_user(STRANGER) is None


async def test_invite_and_setup(h):
    out = await h.say(ADMIN, "/invite")
    code = re.search(r"<code>([0-9A-F]{8})</code>", out[0]).group(1)
    assert f"t.me/test_job_bot?start={code}" in out[0]

    out = await h.say(FRIEND, f"/start {code}")
    assert "Доступ открыт" in out[0] and "Шаг 1 из 3" in out[1]

    # кнопка меню во время настройки не должна сохраниться как слово
    await h.say(FRIEND, kb.BTN_HELP)
    assert await h.db.list_words(FRIEND) == []

    await h.say(FRIEND, "/start")
    out = await h.say(FRIEND, "SOC, pentest*, ***")
    assert "Добавлено слов: 2" in out[0] and "Не понял: ***" in out[0]
    assert "Шаг 2 из 3" in out[1]
    out = await h.press(FRIEND, "setup:skip")
    assert any("Шаг 3 из 3" in t for t in out)
    out = await h.say(FRIEND, "Астана*, remote")
    assert any("Готово" in t for t in out)

    flt = await h.db.get_filter(FRIEND)
    assert flt.include == ["pentest*", "soc"] and flt.exclude == [] and flt.required == ["remote", "астана*"]

    # код одноразовый
    out = await h.say(STRANGER, code)
    assert "не подошёл" in out[0]


async def friend(h, words=("soc",)):
    await h.db.add_user(FRIEND, "Друг")
    await h.db.add_words(FRIEND, INCLUDE, list(words))


async def test_menu_buttons(h):
    await friend(h)
    out = await h.say(FRIEND, kb.BTN_FILTERS)
    assert "<code>soc</code>" in out[0]

    await h.say(FRIEND, kb.BTN_ADD)
    await h.press(FRIEND, f"addkind:{EXCLUDE}")
    await h.say(FRIEND, "senior, lead")
    assert (await h.db.get_filter(FRIEND)).exclude == ["lead", "senior"]

    out = await h.say(FRIEND, kb.BTN_PAUSE)
    assert "Пауза включена" in out[0]
    assert (await h.db.get_user(FRIEND)).paused
    await h.say(FRIEND, kb.BTN_RESUME)
    assert not (await h.db.get_user(FRIEND)).paused

    await h.say(FRIEND, kb.BTN_DEL)
    markup = h.last_markup()
    first = markup.inline_keyboard[0][0].callback_data
    await h.press(FRIEND, first)
    assert len(await h.db.list_words(FRIEND)) == 2

    out = await h.say(FRIEND, kb.BTN_RECENT)
    assert "новых подходящих вакансий нет" in out[0]

    # ответ «Да» на вопрос «Показать, что уже нашлось?» тоже понимается
    out = await h.say(FRIEND, "Да!")
    assert "новых подходящих вакансий нет" in out[0]

    out = await h.say(FRIEND, kb.BTN_HELP)
    assert "Звёздочка" in out[0]


async def test_admin_commands_hidden_from_users(h):
    await friend(h)
    out = await h.say(FRIEND, "/stats")
    assert not any("Статистика" in t for t in out)
    out = await h.press(FRIEND, "adm:invite")
    assert out == []


async def test_admin_sources(h):
    out = await h.say(ADMIN, "/addgroup https://t.me/bad_link")
    assert "не найдена" in out[0]
    out = await h.say(ADMIN, "/addgroup @itjobs")
    assert "добавлена" in out[0]
    assert (await h.db.get_source(-100555)).title == "IT Jobs"

    out = await h.say(ADMIN, "/mygroups")
    assert "всего 2" in out[0]
    await h.press(ADMIN, "mg:t:-100666:0")
    assert await h.db.get_source(-100666)
    await h.press(ADMIN, "mg:t:-100666:0")          # повторное нажатие убирает группу
    assert await h.db.get_source(-100666) is None

    out = await h.say(ADMIN, "/groups")
    assert "IT Jobs" in out[0]
    await h.press(ADMIN, "srcdel:-100555")
    assert await h.db.list_sources() == []


async def test_admin_users_and_stats(h):
    await friend(h)
    out = await h.say(ADMIN, "/users")
    assert "Друг" in out[0]
    await h.press(ADMIN, f"udelok:{FRIEND}")
    assert await h.db.get_user(FRIEND) is None
    out = await h.say(ADMIN, "/stats")
    assert "Прочитано сообщений" in out[0] and "работает" in out[0]
    out = await h.say(ADMIN, kb.BTN_ADMIN)
    assert "Админка" in out[0]


# ---------- AI, профиль, кнопки под вакансией, открытый доступ ----------
@pytest.fixture
async def ha(db, ai_service, sender):
    return Harness(db, ai_service, sender)


async def test_profile_onboarding_with_ai(ha):
    out = await ha.say(ADMIN, "/invite")
    code = re.search(r"<code>([0-9A-F]{8})</code>", out[0]).group(1)
    out = await ha.say(FRIEND, f"/start {code}")
    assert "Опишите обычными словами" in out[1]
    out = await ha.say(FRIEND, "коротко")
    assert "чуть подробнее" in out[0]
    out = await ha.say(FRIEND, "Студент, ищу стажировку SOC в Астане")
    assert any("Я понял так" in t and "<code>soc</code>" in t for t in out)
    await ha.press(FRIEND, "prof:ok")
    u = await ha.db.get_user(FRIEND)
    assert u.profile == "Ищет: Студент, ищу стажировку SOC в Астане"
    flt = await ha.db.get_filter(FRIEND)
    assert flt.include == ["pentest", "soc"] and flt.exclude == ["senior"]


async def test_profile_ai_down_falls_back_to_words(ha, fake_ai):
    await ha.db.add_user(FRIEND, "Друг")
    await ha.say(FRIEND, "/start")
    fake_ai.down = True
    out = await ha.say(FRIEND, "Ищу работу бухгалтером в Алматы")
    assert any("Шаг 1 из 3" in t for t in out)


async def test_profile_menu_and_about(ha):
    await friend(ha)
    out = await ha.say(FRIEND, kb.BTN_PROFILE)
    assert "AI-проверка выключена" in out[0]
    await ha.press(FRIEND, "about:edit")
    await ha.say(FRIEND, "3 курс AITU, кибербезопасность, Linux, Python")
    assert (await ha.db.get_user(FRIEND)).about.startswith("3 курс")


async def test_vacancy_buttons(ha, ai_service):
    from jobbot.db import now
    from jobbot.service import Incoming
    await friend(ha)
    await ha.db.add_source(-100555, "IT Jobs", "itjobs")
    m = await ai_service.ingest(Incoming(-100555, 7, now(), "SOC аналитик, писать @hr"))
    await ai_service.deliver([m])
    await ai_service.sender.join()

    out = await ha.press(FRIEND, "v:s:-100555:7")
    assert [x.message_id for x in await ha.db.list_saved(FRIEND)] == [7]
    await ha.say(FRIEND, kb.BTN_SAVED)
    await ai_service.sender.join()

    await ha.press(FRIEND, "v:n:-100555:7")
    assert await ha.db.recent_dislikes(FRIEND) == ["SOC аналитик, писать @hr"]

    # черновик: сначала спросит «о себе», потом сам напишет
    out = await ha.press(FRIEND, "v:d:-100555:7")
    assert any("Коротко о себе" in t for t in out)
    out = await ha.say(FRIEND, "Студент AITU, знаю Linux и сети")
    assert any("Черновик отклика" in t and "Здравствуйте! Я Друг" in t and "@hr" in t for t in out)
    out = await ha.press(FRIEND, "v:d:-100555:7")
    assert any("Черновик отклика" in t for t in out)

    out = await ha.press(FRIEND, "v:s:-100555:99999")       # такой вакансии нет
    assert await ha.db.list_saved(FRIEND) != []

    # отклик на английском
    out = await ha.press(FRIEND, "v:e:-100555:7")
    assert any("на английском" in t and "Hello! I am Друг" in t for t in out)

    # «Откликнулся» + «Мои отклики»
    out = await ha.say(FRIEND, kb.BTN_APPLIED)
    assert any("Пока пусто" in t for t in out)
    await ha.press(FRIEND, "v:a:-100555:7")
    assert [m.message_id for m, *_ in await ha.db.list_applied(FRIEND)] == [7]
    await ha.say(FRIEND, kb.BTN_APPLIED)
    await ai_service.sender.join()
    await ha.press(FRIEND, "v:a:-100555:7")                  # повторное нажатие снимает отметку
    assert await ha.db.list_applied(FRIEND) == []


async def test_notify_toggles(ha):
    await friend(ha)
    me = await ha.db.get_user(FRIEND)
    assert me.quiet and me.digest                           # по умолчанию включены
    out = await ha.say(FRIEND, kb.BTN_NOTIFY)
    assert any("Тихие часы" in t for t in out)
    await ha.press(FRIEND, "nt:quiet")
    await ha.press(FRIEND, "nt:digest")
    me = await ha.db.get_user(FRIEND)
    assert not me.quiet and not me.digest


async def test_open_access_mode(db, service, sender):
    h = Harness(db, service, sender, access_mode="open", max_users=2)
    out = await h.say(STRANGER, "/start")
    assert "Здравствуйте" in out[0] and "Шаг 1 из 3" in out[1]
    assert await db.get_user(STRANGER)
    await db.add_user(77, "Ещё один")
    out = await h.say(78, "/start")
    assert "мест нет" in out[0]


async def test_admin_stats_and_backup(ha):
    out = await ha.say(ADMIN, "/stats")
    assert "AI:</b> тестовый AI" in out[0] and "Последняя копия базы" in out[0]
    await ha.say(ADMIN, "/backup")
    from aiogram.methods import SendDocument
    assert any(isinstance(r, SendDocument) for r in ha.session.requests)


async def test_add_all_groups_and_auto(h):
    import asyncio
    from jobbot.bot import admin
    await h.say(ADMIN, "/mygroups")
    await h.press(ADMIN, "mg:all:0")
    assert {s.chat_id for s in await h.db.list_sources()} == {-100555, -100666}
    await asyncio.sleep(0)
    assert h.reader.synced >= 1
    await h.press(ADMIN, "mg:auto:0")
    assert await h.db.kv_get(admin.AUTO_KEY) == "1"
    # новая группа, в которую аккаунт вступил позже, добавится сама
    h.reader.available = True
    orig = h.reader.my_groups

    async def more():
        return (await orig()) + [admin.ChatInfo(-100777, "Новая группа", None)]
    h.reader.my_groups = more
    assert await admin.add_many(h.reader, h.db, await h.reader.my_groups()) == 1
    assert await h.db.get_source(-100777)
    await h.press(ADMIN, "mg:auto:0")
    assert await h.db.kv_get(admin.AUTO_KEY) == "0"
