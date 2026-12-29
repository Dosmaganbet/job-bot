"""Бот глазами человека: вход, первая настройка, поиск текстом и голосом, вакансии, настройки, админ."""
import asyncio

import pytest
from aiogram.methods import SendDocument, SendMessage, SendPhoto

from jobbot import presets as P
from jobbot.ai import PROFILE_CHARS
from jobbot.bot import keyboards as kb
from jobbot.db import now
from jobbot.filters import EXCLUDE, INCLUDE, REQUIRED, UserFilter
from jobbot.service import Incoming

from .harness import ADMIN, FRIEND, STRANGER, Harness, code_in

GROUP = -100555


@pytest.fixture
async def h(db, service, sender):
    return Harness(db, service, sender)


@pytest.fixture
async def ha(db, ai_service, sender):
    return Harness(db, ai_service, sender)


async def friend(h, words=("soc",)):
    await h.db.add_user(FRIEND, "Друг")
    await h.db.add_words(FRIEND, INCLUDE, list(words))


async def fill(h, texts, start=1):
    """Вакансии, которые уже лежат в базе."""
    await h.db.add_source(GROUP, "IT Jobs", "itjobs")
    for i, text in enumerate(texts, start):
        await h.service.ingest(Incoming(GROUP, i, now() - 3600 + i, text))


# ---------- вход ----------
async def test_stranger_is_refused(h):
    out = await h.say(STRANGER, "/start")
    assert "Вход по приглашению" in out[0]
    assert isinstance(h.session.requests[-1], SendPhoto)
    assert "по приглашениям" in (await h.say(STRANGER, "привет"))[0]
    assert "не подошёл" in (await h.say(STRANGER, "ABCDEF12"))[0]
    assert await h.press(STRANGER, "b:l:auto:0") == []
    assert await h.db.get_user(STRANGER) is None


async def test_invite_wizard_and_first_vacancies(h):
    """Весь путь нового человека: ссылка → 4 шага кнопками → вакансии."""
    await fill(h, ["SOC аналитик в Астане", "SOC инженер, Алматы", "Pentest удалённо", "Бухгалтер в Астане"])
    out = await h.say(ADMIN, "/invite")
    code = code_in(out)
    assert f"t.me/test_job_bot?start={code}" in out[0]

    out = await h.say(FRIEND, f"/start {code}")
    assert "Доступ открыт" in out[0] and "Кем хотите работать?" in out[1]
    await h.tap(FRIEND, "Дальше")
    assert "хотя бы одну профессию" in h.toast                    # без профессии дальше не пускает
    await h.tap(FRIEND, "Кибербезопасность")
    assert "✅ Кибербезопасность" in h.labels(FRIEND)
    await h.tap(FRIEND, "Дальше")
    assert "Где искать?" in h.screen(FRIEND)
    await h.tap(FRIEND, "Астана")
    await h.tap(FRIEND, "Удалённо")
    await h.tap(FRIEND, "Дальше")
    out = await h.tap(FRIEND, "Учусь, опыта нет")                  # третий вопрос — последний
    assert "Готово, поиск включён" in out[0] and "<b>2 вакансии</b>" in out[1]      # Алматы и бухгалтер не подошли

    me = await h.db.get_user(FRIEND)
    flt = await h.db.get_filter(FRIEND)
    assert "soc" in flt.include and "senior" in flt.exclude and flt.cities == ["astana", "remote"]
    assert me.level == "intern" and me.min_salary == 0
    assert [b.text for row in h.session.keyboards[FRIEND].keyboard for b in row]

    await h.tap(FRIEND, "Смотреть")
    assert "Новые вакансии</b> · 2" in h.screen(FRIEND)
    # код одноразовый
    assert "не подошёл" in (await h.say(STRANGER, code))[0]


async def test_wizard_back_other_jobs_and_own_salary(h):
    await h.db.add_user(FRIEND, "Друг")
    await h.say(FRIEND, "/start")
    await h.tap(FRIEND, "Другие профессии")
    await h.tap(FRIEND, "Кафе и рестораны")
    await h.tap(FRIEND, "Назад к первым")
    assert "выбрано 1" in " ".join(h.labels(FRIEND))
    await h.tap(FRIEND, "Дальше")
    await h.tap(FRIEND, "‹ Назад")
    assert "Кем хотите работать?" in h.screen(FRIEND)
    await h.tap(FRIEND, "Дальше")
    await h.tap(FRIEND, "Дальше")
    assert any("поиск включён" in t for t in await h.tap(FRIEND, "Не важно"))
    await h.press(FRIEND, "s:pay")
    await h.tap(FRIEND, "Своя сумма")
    assert "Не понял сумму" in (await h.say(FRIEND, "много"))[0]
    assert "250 000" in (await h.say(FRIEND, "250к"))[0]
    await h.press(FRIEND, "w:start")                              # настроил заново — сумма не потерялась
    await h.press(FRIEND, "w:l:intern")
    assert "хотя бы одну профессию" in h.toast                    # без профессии не закончить
    await h.press(FRIEND, "w:j:sec:0")
    await h.press(FRIEND, "w:l:intern")
    assert (await h.db.get_user(FRIEND)).min_salary == 250_000


async def test_wizard_survives_restart(h):
    """Бот перезапустился посреди настройки: кнопка не молчит, а начинает сначала."""
    await h.db.add_user(FRIEND, "Друг")
    out = await h.press(FRIEND, "w:go:where")
    assert "Кем хотите работать?" in out[0]


async def test_open_access_mode(db, service, sender):
    h = Harness(db, service, sender, access_mode="open", max_users=2)
    service.trial_days = 7
    out = await h.say(STRANGER, "/start")
    assert "Нахожу работу за вас" in out[0] and "Кем хотите работать?" in out[1]
    u = await db.get_user(STRANGER)
    assert 6.9 * 86400 < u.access_until - now() < 7.1 * 86400
    await db.add_user(77, "Ещё один")
    assert "места заняты" in (await h.say(78, "/start"))[0]


# ---------- поиск обычным текстом и голосом ----------
async def test_free_text_with_ai(ha):
    await ha.db.add_user(FRIEND, "Друг")
    await ha.say(FRIEND, "/start")
    out = await ha.say(FRIEND, "Студент, ищу стажировку SOC в Астане, от 200к")
    assert "Я понял так" in out[0] and "Астана" in out[0] and "200 000" in out[0]
    out = await ha.tap(FRIEND, "Всё верно")
    assert "поиск включён" in out[0]
    u = await ha.db.get_user(FRIEND)
    flt = await ha.db.get_filter(FRIEND)
    assert u.wish == u.profile == "Ищет: Студент, ищу стажировку SOC в Астане, от 200к"
    assert flt.include == ["pentest", "soc"] and flt.exclude == ["senior"] and flt.cities == ["astana"]
    assert u.min_salary == 200_000 and u.level == "intern"

    # потом поменяли город кнопкой — AI узнаёт об уточнении
    await ha.say(FRIEND, kb.BTN_SEARCH)
    await ha.tap(FRIEND, "📍 Где")
    await ha.tap(FRIEND, "Алматы")
    assert (await ha.db.get_filter(FRIEND)).cities == ["astana", "almaty"]
    assert "Уточнение" in (await ha.db.get_user(FRIEND)).profile


async def test_free_text_without_ai_and_when_ai_is_down(h, ha, fake_ai):
    await friend(h, words=("старое",))
    out = await h.say(FRIEND, "Ищу работу бухгалтером в Алматы")
    assert "Я понял так" in out[0] and "Алматы" in out[0]
    await h.tap(FRIEND, "Заменить мой поиск")
    flt = await h.db.get_filter(FRIEND)
    assert "бухгалтер" in " ".join(flt.include) and "старое" not in flt.include and flt.cities == ["almaty"]
    fake_ai.down = True
    out = await ha.say(FRIEND, "водитель в Астане")
    assert "Я понял так" in out[0]
    await ha.tap(FRIEND, "Добавить к моему поиску")
    flt = await h.db.get_filter(FRIEND)
    assert "водитель" in " ".join(flt.include) and "бухгалтер" in " ".join(flt.include)
    assert flt.cities == ["almaty", "astana"]
    out = await h.say(FRIEND, "какая сегодня погода на улице скажи")
    assert "Не понял" in out[0]


async def test_change_only_the_description(ha, fake_ai):
    """Дописать график, не трогая слова, город, опыт и зарплату."""
    await friend(ha, words=("soc", "siem", "эникейщик"))
    await ha.db.add_words(FRIEND, EXCLUDE, ["курьер"])
    await ha.db.update_user(FRIEND, cities="almaty", level="intern", wish="Старое описание")
    await ha.db.set_min_salary(FRIEND, 150_000)
    await ha.service.refresh_profile(FRIEND)
    await ha.db.put_score(FRIEND, "старый текст", (await ha.db.get_user(FRIEND)).profile_ver, 9, "оценка по-старому")
    before = await ha.db.get_filter(FRIEND)
    await ha.say(FRIEND, "Студент, занят по четвергам, от 900к, в Астане")
    out = await ha.tap(FRIEND, "Сменить только описание")
    assert "Мой поиск" in out[-1] and "занят по четвергам" in out[-1]
    u = await ha.db.get_user(FRIEND)
    assert u.wish == u.profile == "Ищет: Студент, занят по четвергам, от 900к, в Астане"
    assert await ha.db.get_filter(FRIEND) == before and before.cities == ["almaty"] and "эникейщик" in before.include
    assert u.level == "intern" and u.min_salary == 150_000
    assert not await ha.db.get_scores("старый текст", {FRIEND: u})       # оценит заново, уже зная про четверг

    fake_ai.down = True                                                  # без AI описания нет — менять нечего
    await ha.say(FRIEND, "водитель в Астане")
    assert "➕ Добавить к моему поиску" in ha.labels(FRIEND)
    assert "💬 Сменить только описание" not in ha.labels(FRIEND)


async def test_no_description_button_for_a_newcomer(ha):
    await ha.db.add_user(FRIEND, "Друг")
    await ha.say(FRIEND, "Ищу стажировку SOC")
    assert "✅ Всё верно" in ha.labels(FRIEND) and "💬 Сменить только описание" not in ha.labels(FRIEND)


async def test_added_wish_is_not_cut_off(ha):
    await friend(ha)
    await ha.db.update_user(FRIEND, wish="старое " * 250)
    await ha.say(FRIEND, "ещё ищу работу модератором, занят по четвергам")
    await ha.tap(FRIEND, "Добавить к моему поиску")
    u = await ha.db.get_user(FRIEND)
    assert u.wish.startswith("старое") and u.wish.endswith("занят по четвергам")
    assert len(u.profile) <= PROFILE_CHARS


def test_main_things_go_first_in_the_description():
    flt = UserFilter(include=[*P.JOB["sec"].words, "что-то ещё"], exclude=["курьер"], cities=["astana"])
    text = P.describe(flt, "intern")
    order = [text.index(x) for x in ("Ищет работу: ", "Где: Астана", "Опыт: ", "Не подходит: курьер", "интересно: что-то ещё")]
    assert order == sorted(order) and order[0] == 0
    only_words = P.describe(UserFilter(include=["что-то ещё"], cities=["astana"]))
    assert only_words == "Ищет работу по словам: что-то ещё. Где: Астана."


async def test_ai_always_sees_place_and_what_does_not_fit(ha):
    """Длинное описание плюс уточнение кнопками: конец с «Не подходит» раньше не помещался."""
    await friend(ha, words=("soc", "siem", "тестировщик", "helpdesk", *[f"слово{i}" for i in range(25)]))
    await ha.db.add_words(FRIEND, EXCLUDE, [f"лишнее{i}" for i in range(18)])
    await ha.db.update_user(FRIEND, wish="Студент. " * 200, tuned=True, cities="astana")
    await ha.service.refresh_profile(FRIEND)
    seen = (await ha.db.get_user(FRIEND)).profile[:PROFILE_CHARS]
    assert seen.startswith("Студент.") and "Уточнение" in seen and "Где: Астана" in seen
    assert "Не подходит: " in seen and "лишнее9" in seen


async def test_voice(ha, fake_ai, monkeypatch):
    from .harness import fake_download
    monkeypatch.setattr(type(ha.bot), "download", lambda self, *a, **k: fake_download(None)(*a, **k))
    await friend(ha)
    out = await ha.voice(FRIEND)
    assert "Ищу стажировку SOC в Астане" in out[0] and "Я понял так" in out[1]
    assert "две минуты" in (await ha.voice(FRIEND, 500))[0]
    fake_ai.heard = ""
    assert "Не расслышал" in (await ha.voice(FRIEND))[0]


async def test_voice_without_ai_and_photo(h):
    await friend(h)
    assert "текстом" in (await h.voice(FRIEND))[0]
    assert "не понимаю" in (await h.sticker_like(FRIEND))[0]


# ---------- «Мой поиск» ----------
async def test_search_screens(h):
    await friend(h)
    await fill(h, ["SOC аналитик. Продажи SIEM", "SOC инженер"])
    out = await h.say(FRIEND, kb.BTN_SEARCH)
    assert "Мой поиск" in out[0] and "<code>soc</code>" in out[0] and "<b>2 вакансии</b>" in out[0]
    await h.tap(FRIEND, "Точнее")
    await h.tap(FRIEND, "Не показывать")
    await h.tap(FRIEND, "Продажи")
    assert "<b>1 вакансия</b>" in h.screen(FRIEND)
    await h.tap(FRIEND, "Своё слово")
    out = await h.say(FRIEND, "инженер, ***")
    assert "Добавлено слов: 1" in out[0] and "Не понял: ***" in out[0]
    assert "инженер" in (await h.db.get_filter(FRIEND)).exclude

    await h.say(FRIEND, kb.BTN_SEARCH)
    await h.tap(FRIEND, "Кем")
    await h.tap(FRIEND, "Кибербезопасность")
    assert len((await h.db.get_filter(FRIEND)).include) > 3
    await h.tap(FRIEND, "Кибербезопасность")                      # последнюю профессию убрать нельзя
    assert "единственная" in h.toast
    await h.tap(FRIEND, "Готово")
    await h.tap(FRIEND, "Опыт")
    await h.tap(FRIEND, "3–5 лет")
    assert "стажировка" in (await h.db.get_filter(FRIEND)).exclude
    await h.tap(FRIEND, "Опыт")
    await h.tap(FRIEND, "Не важно")
    assert "стажировка" not in (await h.db.get_filter(FRIEND)).exclude
    await h.tap(FRIEND, "Зарплата")
    await h.tap(FRIEND, "300 000")
    assert (await h.db.get_user(FRIEND)).min_salary == 300_000


async def test_profile_job_toggle_keeps_own_words(h):
    await friend(h, words=("soc", "моё слово"))
    await h.press(FRIEND, "s:j:qa:0")
    assert "моё слово" in (await h.db.get_filter(FRIEND)).include
    await h.press(FRIEND, "s:j:qa:0")
    assert sorted((await h.db.get_filter(FRIEND)).include) == ["soc", "моё слово"]


async def test_conflicting_hide_is_explained(h):
    await h.db.add_user(FRIEND, "Друг")
    await h.press(FRIEND, "s:j:sales:0")
    await h.press(FRIEND, "s:x:sales")
    assert "Сейчас вы ищете" in h.toast
    assert (await h.db.get_filter(FRIEND)).exclude == []


async def test_words_screen(h):
    await friend(h, words=[f"слово{i}" for i in range(60)])
    await h.press(FRIEND, "s:words")
    await h.tap(FRIEND, "Убрать")
    assert "1 из 3" in h.labels(FRIEND)
    await h.tap(FRIEND, "›")
    await h.tap(FRIEND, "✖️")
    assert len((await h.db.get_filter(FRIEND)).include) == 59


async def test_old_city_words_move_to_where(h):
    """Раньше город писали в «Обязательно» — при первом изменении он переезжает в «📍 Где»."""
    await friend(h)
    await h.db.add_words(FRIEND, REQUIRED, ["астана*", "remote", "siem"])
    out = await h.say(FRIEND, kb.BTN_SEARCH)
    assert "Астана" in out[0]
    await h.tap(FRIEND, "Где")
    await h.tap(FRIEND, "Алматы")
    flt = await h.db.get_filter(FRIEND)
    assert flt.cities == ["astana", "remote", "almaty"] or set(flt.cities) == {"astana", "remote", "almaty"}
    assert flt.required == ["siem"]


async def test_precision(ha):
    await friend(ha)
    await ha.press(FRIEND, "s:fit")
    await ha.tap(FRIEND, "Только точные")
    u = await ha.db.get_user(FRIEND)
    assert u.min_score == 7 and u.profile
    await ha.press(FRIEND, "s:fit")
    await ha.tap(FRIEND, "Без AI")
    assert (await ha.db.get_user(FRIEND)).profile == ""


# ---------- список и карточки ----------
async def test_feed_list_and_cards(h):
    await friend(h)
    await fill(h, [f"SOC вакансия {'абвгдежзик'[i]}. Подробности {i * 7919}" for i in range(10)])
    out = await h.say(FRIEND, kb.BTN_FEED)
    assert "Новые вакансии</b> · 10" in out[0]
    await h.tap(FRIEND, "›")
    assert "9." in h.screen(FRIEND)
    await h.tap(FRIEND, "9")
    assert "☰ 9 из 10" in h.labels(FRIEND)
    await h.tap(FRIEND, "›")
    assert "☰ 10 из 10" in h.labels(FRIEND)
    before = h.screen(FRIEND)
    await h.tap(FRIEND, "👎")                                      # скрыли — сразу следующая
    assert h.screen(FRIEND) != before and "из 9" in " ".join(h.labels(FRIEND))
    await h.tap(FRIEND, "⭐️")
    assert "⭐️ Сохранено" in h.labels(FRIEND) and len(await h.db.list_saved(FRIEND)) == 1
    await h.tap(FRIEND, "Откликнулся")
    assert "✅ Вы откликнулись" in h.labels(FRIEND)
    assert "из 9" in " ".join(h.labels(FRIEND))                    # листание на месте
    await h.tap(FRIEND, "☰")
    assert "⭐️" in h.screen(FRIEND) and "✅" in h.screen(FRIEND)
    # то, что показали, отдельным сообщением уже не придёт
    assert len(await h.service.find_matches(await h.db.recent_messages(0))) == 0


async def test_feed_empty_explains(h):
    await h.db.add_user(FRIEND, "Друг")
    out = await h.say(FRIEND, kb.BTN_FEED)
    assert "кем хотите работать" in out[0]
    await h.db.add_words(FRIEND, INCLUDE, ["редкость"])
    out = await h.say(FRIEND, "Да!")
    assert "ничего не подошло" in out[0]
    out = await h.press(FRIEND, "b:l:saved:0")
    assert "Пока пусто" in out[0]


async def test_feed_after_restart(h):
    """Список в памяти пропал — старая кнопка всё равно открывает вакансию или список."""
    await friend(h)
    await fill(h, ["SOC аналитик", "SOC инженер"])
    await h.say(FRIEND, kb.BTN_FEED)
    h.service.forget_feed(FRIEND)
    await h.tap(FRIEND, "2")
    assert "SOC" in h.screen(FRIEND)


async def test_pushed_card_dislike_and_undo(ha):
    await friend(ha)
    await ha.service.refresh_profile(FRIEND)
    await fill(ha, ["SOC аналитик, писать @hr"])
    out = await ha.press(FRIEND, f"v:n:{GROUP}:1")
    assert "Что не так?" in out[0]
    await ha.tap(FRIEND, "Не тот город")
    assert await ha.db.recent_dislikes(FRIEND) == ["SOC аналитик, писать @hr (не тот город)"]
    assert "Изменить города" in " ".join(ha.labels(FRIEND))
    await ha.tap(FRIEND, "Вернуть вакансию")
    assert await ha.db.recent_dislikes(FRIEND) == [] and "аналитик, писать" in ha.screen(FRIEND)


async def test_dislike_without_ai_offers_word(h):
    await friend(h)
    await fill(h, ["SOC менеджер"])
    await h.press(FRIEND, f"v:n:{GROUP}:1")
    await h.tap(FRIEND, "менеджер")
    assert (await h.db.get_filter(FRIEND)).exclude == ["менеджер"]


async def test_vacancy_ai_buttons(ha, fake_ai):
    await friend(ha)
    await fill(ha, ["SOC аналитик, писать @hr_kaspi"], start=7)
    m = await ha.db.get_message(GROUP, 7)
    await ha.service.deliver([m])
    await ha.service.sender.join()

    # черновик: сначала спросит «о себе», потом сам напишет
    out = await ha.press(FRIEND, f"v:d:{GROUP}:7")
    assert "Пара слов о вас" in out[0]
    assert "подробнее" in (await ha.say(FRIEND, "студент"))[0]
    out = await ha.say(FRIEND, "Студент AITU, знаю Linux и сети")
    assert any("Ваш отклик" in t and "Здравствуйте! Я Друг" in t for t in out)
    n = len(ha.visible(FRIEND))
    await ha.tap(FRIEND, "Другой вариант")
    assert "вариант 2" in ha.screen(FRIEND) and len(ha.visible(FRIEND)) == n      # на том же месте
    await ha.tap(FRIEND, "На английском")
    assert "Hello! I am Друг" in ha.screen(FRIEND)
    await ha.tap(FRIEND, "Отправил, отметить")
    assert [m.message_id for m, *_ in await ha.db.list_applied(FRIEND)] == [7]
    await ha.press(FRIEND, f"v:s:{GROUP}:99999")
    assert "уже нет" in ha.toast
    out = await ha.say(FRIEND, kb.BTN_APPLIED)
    assert "Мои отклики · 1" in out[0]
    fake_ai.down = True
    assert "перегружен" in (await ha.press(FRIEND, f"v:d:{GROUP}:7"))[0]


async def test_ai_limit_per_day(ha):
    from jobbot.bot import feed
    await friend(ha)
    await ha.db.set_about(FRIEND, "Студент AITU, знаю Linux")
    await fill(ha, ["SOC аналитик"])
    for _ in range(feed.AI_PER_DAY):
        assert await ha.press(FRIEND, f"v:d:{GROUP}:1")
    assert await ha.press(FRIEND, f"v:d:{GROUP}:1") == []
    assert "На сегодня хватит" in ha.toast


# ---------- меню, настройки, помощь ----------
async def test_home_and_pause(h):
    await friend(h)
    await fill(h, ["SOC аналитик"])
    out = await h.say(FRIEND, "/menu")
    assert "Поиск включён" in out[-1] and "Новых вакансий: <b>1</b>" in out[-1]
    await h.tap(FRIEND, "Пауза")
    assert (await h.db.get_user(FRIEND)).paused and "на паузе" in h.screen(FRIEND)
    await h.tap(FRIEND, "Включить поиск")
    assert not (await h.db.get_user(FRIEND)).paused


async def test_old_buttons_still_work(h):
    """Кнопки прошлых версий у людей ещё на экране — ни одна не должна молчать."""
    await friend(h)
    for text in sorted(kb.MENU_TEXTS):
        assert await h.say(FRIEND, text), text
    await h.db.set_paused(FRIEND, False)
    for data in ("recent", "setup:skip", "prof:ok", "delw:1", "nt:salary", "wk:top", f"addkind:{EXCLUDE}"):
        assert await h.press(FRIEND, data), data
    await h.press(FRIEND, "совсем старое")
    assert "старого сообщения" in h.toast


async def test_settings(h):
    await friend(h)
    out = await h.say(FRIEND, "/settings")
    assert "Настройки" in out[0]
    assert len(h.labels(FRIEND)) <= 4                              # на первом экране только главное
    await h.tap(FRIEND, "Отчёты")
    await h.tap(FRIEND, "Утренний топ-5")
    await h.tap(FRIEND, "Итоги недели")
    await h.tap(FRIEND, "Спрашивать об ответе")
    await h.tap(FRIEND, "‹ Настройки")
    await h.tap(FRIEND, "Присылать")
    await h.tap(FRIEND, "Раз в день")
    await h.tap(FRIEND, "Не беспокоить")
    await h.tap(FRIEND, "23:00–09:00")
    u = await h.db.get_user(FRIEND)
    assert (u.digest, u.weekly, u.remind, u.delivery, u.quiet, u.q_from, u.q_to) == \
        (False, False, False, "daily", True, 23, 9)
    await h.tap(FRIEND, "Не беспокоить")
    await h.tap(FRIEND, "и ночью")
    assert not (await h.db.get_user(FRIEND)).quiet


async def test_help_and_about(ha):
    await friend(ha)
    await ha.say(FRIEND, "/help")
    await ha.tap(FRIEND, "Почему мало вакансий")
    assert "Узкий поиск" in ha.screen(FRIEND)
    await ha.press(FRIEND, "go:about")
    await ha.tap(FRIEND, "Заполнить")
    await ha.say(FRIEND, "3 курс AITU, кибербезопасность, Linux, Python")
    assert (await ha.db.get_user(FRIEND)).about.startswith("3 курс")


async def test_blocked_user_returns(h):
    await friend(h)
    await h.db.update_user(FRIEND, blocked=True, paused=True)
    await h.say(FRIEND, "/start")
    u = await h.db.get_user(FRIEND)
    assert not u.blocked and not u.paused


async def test_groups_are_ignored(h):
    from datetime import datetime
    from aiogram.types import Chat, Message, Update
    await friend(h)
    msg = Message(message_id=5, date=datetime.now(), chat=Chat(id=-5, type="group"), from_user=h._user(FRIEND),
                  text="/start")
    n = len(h.session.requests)
    await h.dp.feed_update(h.bot, Update(update_id=5, message=msg))
    assert len(h.session.requests) == n


# ---------- админ ----------
async def test_admin_hidden_from_users(h):
    await friend(h)
    out = await h.say(FRIEND, "/stats")
    assert not any("Статистика" in t for t in out)
    for data in ("adm:home", "adm:invite", "adm:u:0", "adm:castok", f"adm:ud:{FRIEND}:0:0", f"udelok:{FRIEND}:0"):
        assert await h.press(FRIEND, data) == []
    assert await h.db.get_user(FRIEND) and await h.db.list_invites() == []


async def test_admin_sources(h):
    assert "не найдена" in (await h.say(ADMIN, "/addgroup https://t.me/bad_link"))[0]
    assert "добавлена" in (await h.say(ADMIN, "/addgroup @itjobs"))[0]
    assert (await h.db.get_source(GROUP)).title == "IT Jobs"
    out = await h.say(ADMIN, "/mygroups")
    assert "Читаю 1 из 2" in out[0]
    await h.tap(ADMIN, "Работа Астана")
    assert await h.db.get_source(-100666)
    await h.tap(ADMIN, "Работа Астана")                           # повторное нажатие убирает группу
    assert await h.db.get_source(-100666) is None
    await h.db.set_source_error(GROUP, "нет доступа <к группе>")
    out = await h.say(ADMIN, "/groups")
    assert "С ошибками: 1" in out[0]
    await h.tap(ADMIN, "IT Jobs")
    assert "нет доступа" in h.screen(ADMIN)
    await h.tap(ADMIN, "Убрать из бота")
    assert "Убрать группу <b>IT Jobs</b>?" in h.screen(ADMIN)      # одно случайное нажатие группу не убирает
    await h.tap(ADMIN, "Отмена")
    assert await h.db.get_source(GROUP)
    await h.tap(ADMIN, "Убрать из бота")
    await h.tap(ADMIN, "Да, убрать")
    assert await h.db.list_sources() == []


async def test_admin_many_groups_and_users_fit(h):
    """50 групп и 60 человек: раньше такой список не помещался в одно сообщение."""
    for i in range(50):
        await h.db.add_source(-100_000 - i, f"Очень длинное название группы с вакансиями номер {i} " * 2, None)
    for i in range(60):
        await h.db.add_user(1000 + i, f"Человек с длинным именем {i} " * 3)
    await h.say(ADMIN, "/groups")
    assert "1 из 5" in h.labels(ADMIN)
    await h.tap(ADMIN, "›")
    await h.say(ADMIN, "/users")
    assert "Люди</b> · 61" in h.screen(ADMIN)
    await h.tap(ADMIN, "›")
    await h.say(ADMIN, "/admin")
    assert "Управление ботом" in h.screen(ADMIN)


async def test_admin_user_card_and_access(h):
    await friend(h)
    await h.say(ADMIN, "/users")
    await h.tap(ADMIN, "Друг")
    assert "без срока" in h.screen(ADMIN)
    await h.tap(ADMIN, "30 дней")
    until = (await h.db.get_user(FRIEND)).access_until
    assert 29 * 86400 < until - now() <= 30 * 86400
    await h.tap(ADMIN, "+7 дней")
    assert (await h.db.get_user(FRIEND)).access_until == until + 7 * 86400
    await h.tap(ADMIN, "Без срока")
    assert (await h.db.get_user(FRIEND)).access_until == 0
    await h.tap(ADMIN, "Удалить")
    await h.tap(ADMIN, "Отмена")
    assert await h.db.get_user(FRIEND)
    await h.tap(ADMIN, "Удалить")
    await h.tap(ADMIN, "Да, удалить")
    assert await h.db.get_user(FRIEND) is None


async def test_admin_stats_and_backup(ha):
    out = await ha.say(ADMIN, "/stats")
    assert "Прочитано сообщений" in out[0] and "тестовый AI" in out[0] and "работает" in out[0]
    await ha.say(ADMIN, "/backup")
    assert any(isinstance(r, SendDocument) for r in ha.session.requests)


async def test_broadcast(h, outbox):
    await friend(h)
    await h.db.add_user(5, "Ушёл")
    await h.db.update_user(5, blocked=True)
    await h.say(ADMIN, "/admin")
    await h.tap(ADMIN, "Рассылка")
    await h.say(ADMIN, "Новые группы <подключены>!")
    await h.tap(ADMIN, "Отправить · 1")
    await h.service.sender.join()
    assert [i.chat_id for i in outbox.items] == [FRIEND]
    assert outbox.items[0].text == "Новые группы &lt;подключены&gt;!"
    await h.press(ADMIN, "adm:castok")                            # второе нажатие не отправляет ещё раз
    await h.service.sender.join()
    assert len(outbox.items) == 1


async def test_add_all_groups_and_auto(h):
    from jobbot.bot import admin
    await h.say(ADMIN, "/mygroups")
    await h.tap(ADMIN, "Добавить все")
    assert {s.chat_id for s in await h.db.list_sources()} == {-100555, -100666}
    await asyncio.sleep(0)
    assert h.reader.synced >= 1
    await h.tap(ADMIN, "Авто")
    assert await h.db.kv_get(admin.AUTO_KEY) == "1"
    # новая группа, в которую аккаунт вступил позже, добавится сама
    orig = h.reader.my_groups

    async def more():
        return (await orig()) + [admin.ChatInfo(-100777, "Новая группа", None)]
    h.reader.my_groups = more
    assert await admin.add_many(h.reader, h.db, await h.reader.my_groups()) == 1
    assert await h.db.get_source(-100777)
    await h.tap(ADMIN, "Авто")
    assert await h.db.kv_get(admin.AUTO_KEY) == "0"


async def test_error_answer(db, service, sender):
    """Непредвиденная ошибка: человек получает понятный ответ, а не тишину."""
    from jobbot.app import on_error
    h = Harness(db, service, sender)
    h.dp.errors.register(on_error)
    await friend(h)

    async def broken(*a, **k):
        raise RuntimeError("сломалось")
    service.feed = broken
    assert "Что-то пошло не так" in (await h.say(FRIEND, kb.BTN_FEED))[-1]
    await h.press(FRIEND, "b:l:date:0")
    assert "Что-то пошло не так" in h.toast
    assert any(isinstance(r, SendMessage) for r in h.session.requests)


# ---------- бот ждёт текст, а человек ушёл на другой экран ----------
async def test_leaving_the_screen_cancels_waiting(ha):
    """Нажал «Изменить» в «Обо мне», передумал и открыл другой экран. Раньше следующее сообщение молча заменяло «Обо мне»,
    а из него AI пишет письма работодателям."""
    await fill(ha, ["SOC аналитик, писать @hr"])
    await friend(ha)
    about = "3 курс, кибербезопасность, Linux и сети"
    await ha.db.set_about(FRIEND, about)
    for screen in ("go:settings", "go:help", "go:applied", "b:l:auto:0", "b:o:date:0", "nt:when", "hp:few", "ny:home", "go:home"):
        await ha.press(FRIEND, "about:edit")
        await ha.press(FRIEND, screen)
        out = await ha.say(FRIEND, "ищу стажировку SOC в Астане от 200к")
        assert "Я понял так" in out[-1], screen
        assert (await ha.db.get_user(FRIEND)).about == about, screen
    await ha.press(FRIEND, "s:pay")
    await ha.press(FRIEND, "s:m:own")
    await ha.press(FRIEND, "s:hide")
    await ha.say(FRIEND, "300000")
    assert (await ha.db.get_user(FRIEND)).min_salary == 0


async def test_marks_under_vacancy_do_not_cancel_waiting(ha):
    """Бот попросил рассказать о себе, человек по пути отметил ⭐️ другую вакансию — ответ всё равно принимается."""
    await fill(ha, ["SOC аналитик, писать @hr", "SOC инженер"])
    await friend(ha)
    await ha.press(FRIEND, f"v:d:{GROUP}:1")
    assert "Пара слов о вас" in ha.screen(FRIEND)
    await ha.press(FRIEND, f"v:s:{GROUP}:2")
    out = await ha.say(FRIEND, "3 курс, кибербезопасность, Linux и сети")
    assert "Сохранил" in out[0] and "Ваш отклик" in out[1]


async def test_wizard_and_draft_survive_navigation(ha):
    """Подсказки «Я понял так» и шаги настройки работают, даже если между делом открыли другой экран."""
    await friend(ha)
    await ha.press(FRIEND, "s:text")
    await ha.say(FRIEND, "ищу SOC в Астане")
    await ha.press(FRIEND, "go:help")
    await ha.press(FRIEND, "d:ok")
    assert (await ha.db.get_filter(FRIEND)).include == ["pentest", "soc"]
    await ha.press(FRIEND, "w:start")
    await ha.press(FRIEND, "w:j:sec:0")
    await ha.press(FRIEND, "w:go:where")
    await ha.press(FRIEND, "go:help")
    await ha.press(FRIEND, "w:l:intern")
    assert (await ha.db.get_user(FRIEND)).level == "intern"


async def test_long_draft_does_not_break_the_button(ha, monkeypatch):
    """Весь текст отклика лежит в ссылке кнопки «Написать». Telegram не принял длинную ссылку — отклик всё равно приходит."""
    from aiogram.exceptions import TelegramBadRequest
    await fill(ha, ["SOC аналитик, писать @hr_kaspi"])
    await friend(ha)
    await ha.db.set_about(FRIEND, "3 курс, кибербезопасность")
    m = await ha.db.get_message(GROUP, 1)
    info = await ha.service.ai_info(m, {})
    info.contact = "@hr_kaspi"
    await ha.db.put_ai(m.text_hash, info.to_cache())

    async def long_draft(*a, **kw):
        return "Здравствуйте! " + "Очень подробный отклик. " * 40
    monkeypatch.setattr(ha.service.ai, "draft_reply", long_draft)
    real = ha.session._answer

    def strict(method):
        markup = getattr(method, "reply_markup", None)
        if any(b.url and len(b.url) > 2048 for row in getattr(markup, "inline_keyboard", None) or [] for b in row):
            raise TelegramBadRequest(method, "Bad Request: BUTTON_URL_INVALID")
        return real(method)
    monkeypatch.setattr(ha.session, "_answer", strict)
    for _ in range(2):                                             # новый отклик и «Другой вариант» на его месте
        await (ha.press(FRIEND, f"v:d:{GROUP}:1") if _ == 0 else ha.tap(FRIEND, "Другой вариант"))
        assert "Очень подробный отклик" in ha.screen(FRIEND) and "текст уже будет там" not in ha.screen(FRIEND)
        assert "✉️ Написать @hr_kaspi" in ha.labels(FRIEND)


async def test_site_is_removed_only_after_yes(h):
    feed_id = await h.db.add_feed("https://x.example/rss", "Мой сайт")
    await h.say(ADMIN, "/feeds")
    await h.tap(ADMIN, "🗑 Мой сайт")
    assert "Убрать сайт <b>Мой сайт</b>?" in h.screen(ADMIN) and await h.db.get_feed(feed_id)
    await h.tap(ADMIN, "Да, убрать")
    assert await h.db.get_feed(feed_id) is None
    await h.press(ADMIN, f"fd:ask:{feed_id}")                       # старая кнопка: сайта уже нет
    assert "Пока ни одного сайта" in h.screen(ADMIN)
