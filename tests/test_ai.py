"""AI без интернета: ответы сервисов подменяются."""
import json

import pytest

from jobbot.ai import LLM, AIUnavailable, Provider, SmartAI, parse_json, pick_model, ProfileCtx


def test_pick_model_prefers_list_then_guesses():
    assert pick_model(["openai/gpt-oss-20b", "openai/gpt-oss-120b"], ["openai/gpt-oss-120b"], set(), "groq") \
        == "openai/gpt-oss-120b"
    # нужной модели больше нет — берём похожую, а не голосовую/картиночную
    assert pick_model(["whisper-large-v3", "openai/gpt-oss-30b"], ["openai/gpt-oss-120b"], set(), "groq") \
        == "openai/gpt-oss-30b"
    got = pick_model(["models/gemini-9-flash-image", "models/gemini-9-flash", "models/gemini-9-flash-lite",
                      "models/text-embedding-9"], ["gemini-3.8-flash-lite"], set(), "gemini")
    assert got == "gemini-9-flash-lite"


def test_parse_json_tolerates_wrapping():
    assert parse_json('Вот ответ:\n```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(ValueError):
        parse_json("нет json")


class FakeHTTP:
    """Сценарий ответов: {(provider, 'models'|'chat'): [(status, body, headers), ...]}"""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    async def __call__(self, method, url, headers, payload):
        prov = "groq" if "groq" in url else "gemini"
        kind = "models" if url.endswith("/models") else "chat"
        self.calls.append((prov, kind, payload))
        queue = self.script.get((prov, kind)) or [(500, "no script", {})]
        return queue.pop(0) if len(queue) > 1 else queue[0]


def chat(content):
    return 200, json.dumps({"choices": [{"message": {"content": content}}]}), {}


def models(*ids):
    return 200, json.dumps({"data": [{"id": i} for i in ids]}), {}


def providers():
    return [Provider("groq", "https://api.groq.com/openai/v1", "k1", ["openai/gpt-oss-120b"]),
            Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "k2",
                     ["gemini-3.8-flash-lite"])]


ANALYSIS = json.dumps({
    "is_vacancy": True, "scam": False, "title": "Аналитик SOC", "company": "Kaspi", "city": "Астана",
    "format": "office", "level": "junior", "salary": "от 400 000 ₸", "contact": "@hr_kaspi",
    "summary": "Junior SOC-аналитик в Kaspi", "scores": {"100": {"score": 9, "why": "SOC, junior"},
                                                           "200": 2, "999": 10}})


async def test_analyze_parses_and_keeps_only_known_users():
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [chat(ANALYSIS)]})
    ai = SmartAI(LLM(providers()[:1], transport=http))
    a = await ai.analyze("Ищем SOC", {100: ProfileCtx("SOC junior"), 200: ProfileCtx("бухгалтер")})
    assert a.title == "Аналитик SOC" and a.level == "junior" and a.contact == "@hr_kaspi"
    assert a.scores == {100: (9, "SOC, junior"), 200: (2, "")}      # 999 не спрашивали — отброшен
    assert a.tags() == ["junior", "Астана", "офис"]
    body = http.calls[-1][2]
    assert body["model"] == "openai/gpt-oss-120b" and body["response_format"] == {"type": "json_object"}


async def test_fallback_to_gemini_on_rate_limit():
    http = FakeHTTP({
        ("groq", "models"): [models("openai/gpt-oss-120b")],
        ("groq", "chat"): [(429, '{"error": "rate limit"}', {"retry-after": "30"})],
        ("gemini", "models"): [models("models/gemini-3.8-flash-lite")],
        ("gemini", "chat"): [chat('{"ok": true}')],
    })
    llm = LLM(providers(), transport=http)
    assert await llm.complete("s", "u") == '{"ok": true}'
    assert not llm.providers[0].ready()           # Groq на паузе
    assert llm.providers[1].model == "gemini-3.8-flash-lite"
    # следующий запрос сразу идёт в Gemini
    await llm.complete("s", "u")
    assert [c[0] for c in http.calls if c[1] == "chat"] == ["groq", "gemini", "gemini"]


async def test_removed_model_is_replaced_automatically():
    http = FakeHTTP({
        ("groq", "models"): [models("openai/gpt-oss-120b", "openai/gpt-oss-20b")],
        ("groq", "chat"): [(404, '{"error": "model_not_found"}', {}), chat("привет")],
    })
    llm = LLM(providers()[:1], transport=http)
    assert await llm.complete("s", "u", json_mode=False) == "привет"
    assert llm.providers[0].model == "openai/gpt-oss-20b"


async def test_unknown_parameter_retried_without_extras():
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")],
                     ("groq", "chat"): [(400, '{"error": "response_format unsupported"}', {}), chat("{}")]})
    llm = LLM(providers()[:1], transport=http)
    await llm.complete("s", "u")
    last = http.calls[-1][2]
    assert "response_format" not in last and "reasoning_effort" not in last


async def test_bad_key_reports_and_gives_up():
    problems = []
    http = FakeHTTP({("groq", "models"): [(401, "bad key", {})]})
    llm = LLM(providers()[:1], transport=http, on_problem=problems.append)
    with pytest.raises(AIUnavailable):
        await llm.complete("s", "u")
    assert problems and "GROQ" in problems[0]
    assert not llm.available()


async def test_daily_limit_is_respected():
    p = providers()[:1]
    p[0].daily_limit = 1
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [chat("{}")]})
    llm = LLM(p, transport=http)
    await llm.complete("s", "u")
    with pytest.raises(AIUnavailable):
        await llm.complete("s", "u")


async def test_make_filter_and_draft():
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [
        chat('{"profile": "Студент, ищет стажировку SOC в Астане", "include": ["soc", "стажировка"], '
             '"exclude": ["senior"], "required": "астана, remote"}'),
        chat("```\nЗдравствуйте! Хочу откликнуться.\n```")]})
    ai = SmartAI(LLM(providers()[:1], transport=http))
    f = await ai.make_filter("я студент ищу стажировку")
    assert f["include"] == ["soc", "стажировка"] and f["required"] == ["астана", "remote"]
    assert await ai.draft_reply("вакансия", "о себе", "Досхан") == "Здравствуйте! Хочу откликнуться."


async def test_cut_off_answer_retried_with_more_room():
    cut = 200, json.dumps({"choices": [{"message": {"content": '{"a": '}, "finish_reason": "length"}]}), {}
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [cut, chat('{"a": 1}')]})
    llm = LLM(providers()[:1], transport=http)
    assert await llm.complete("s", "u", max_tokens=100) == '{"a": 1}'
    sent = [c[2]["max_tokens"] for c in http.calls if c[1] == "chat"]
    assert sent == [100, 200]


# ---------- у каждой модели свой дневной лимит ----------
DAILY = (429, '{"error": {"message": "Quota exceeded", "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}}', {})


def gemini():
    return Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "k",
                    ["gemini-3.8-flash", "gemini-3.6-flash-lite", "gemini-3.6-flash"])


async def test_daily_limit_moves_to_next_model():
    http = FakeHTTP({("gemini", "models"): [models("models/gemini-3.8-flash", "models/gemini-3.6-flash-lite")],
                     ("gemini", "chat"): [DAILY, chat("привет")]})
    llm = LLM([gemini()], transport=http)
    assert await llm.complete("s", "u", json_mode=False, images=[b"x"]) == "привет"
    p = llm.providers[0]
    assert p.model == "gemini-3.6-flash-lite" and p.ready() and llm.vision_ready()
    assert [c[2]["model"] for c in http.calls if c[1] == "chat"] == ["gemini-3.8-flash", "gemini-3.6-flash-lite"]
    p.tired["gemini-3.8-flash"] = 0                # прошло время — снова лучшая модель
    await llm.complete("s", "u", json_mode=False)
    assert p.model == "gemini-3.8-flash"


async def test_pause_only_when_every_model_is_used_up():
    http = FakeHTTP({("gemini", "models"): [models("gemini-3.8-flash", "gemini-3.6-flash-lite", "gemini-pro")],
                     ("gemini", "chat"): [DAILY]})
    llm = LLM([gemini()], transport=http)
    with pytest.raises(AIUnavailable):
        await llm.complete("s", "u")
    p = llm.providers[0]
    assert not p.ready() and not llm.vision_ready()
    assert set(p.tired) == {"gemini-3.8-flash", "gemini-3.6-flash-lite"}      # незнакомые модели не трогаем
    assert len([c for c in http.calls if c[1] == "chat"]) == 2


async def test_minute_limit_and_fixed_model_just_wait():
    listed = [models("gemini-3.8-flash", "gemini-3.6-flash-lite")]
    http = FakeHTTP({("gemini", "models"): listed, ("gemini", "chat"): [(429, "per minute", {"retry-after": "20"})]})
    llm = LLM([gemini()], transport=http)
    with pytest.raises(AIUnavailable):
        await llm.complete("s", "u")
    assert not llm.providers[0].tired and not llm.providers[0].ready()

    p = gemini()
    p.fixed_model = "gemini-3.8-flash"             # модель выбрал владелец — сами не меняем
    http = FakeHTTP({("gemini", "models"): listed, ("gemini", "chat"): [DAILY]})
    llm = LLM([p], transport=http)
    with pytest.raises(AIUnavailable):
        await llm.complete("s", "u")
    assert p.model == "gemini-3.8-flash" and not p.ready()


async def test_scores_as_a_list():
    """Вместо словаря модель прислала список. Раньше на этом падали «🔎 Вакансии» и сбор пачки откликов."""
    answers = ['{"scores": [{"id": 1, "score": 9, "why": "SOC"}, {"id": "2", "score": 3}, {"score": 5}, 7, null]}',
               '{"scores": [9, 3]}', '{"scores": "нет"}', '{"scores": {"1": {"score": 1e999}, "#2": 8, "три": 1, "3": null}}']
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [chat(a) for a in answers]})
    ai = SmartAI(LLM(providers()[:1], transport=http))
    got = [await ai.score_batch(ProfileCtx("SOC"), [(1, "SOC"), (2, "Бухгалтер"), (3, "Повар")]) for _ in answers]
    assert got == [{1: (9, "SOC"), 2: (3, "")}, {}, {}, {2: (8, "")}]


async def test_analyze_survives_strange_values():
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [chat(
        '{"title": "SOC\\n\\nаналитик", "salary_min": 1e999, "salary_max": "250 000", "skills": "Linux", '
        '"scores": [{"id": 100, "score": 7}]}')]})
    a = await SmartAI(LLM(providers()[:1], transport=http)).analyze("SOC", {100: ProfileCtx("SOC")})
    assert (a.title, a.salary_min, a.salary_max, a.skills, a.scores) == ("SOC аналитик", 0, 250000, [], {100: (7, "")})


async def test_spare_model_when_model_list_did_not_load():
    """Список моделей при запуске не загрузился, а у первой модели кончился дневной лимит: берём следующую,
    а не ставим весь сервис на паузу."""
    p = Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "k",
                 ["gemini-3.8-flash-lite", "gemini-3.8-flash"])
    http = FakeHTTP({("gemini", "models"): [(503, "", {})],
                     ("gemini", "chat"): [(429, '{"error": "quota: requests per day"}', {}), chat("привет")]})
    assert await LLM([p], transport=http).complete("s", "u", json_mode=False) == "привет"
    assert p.model == "gemini-3.8-flash"


# ---------- описание «кого ищу» доходит до AI целиком, график учитывается ----------
LONG = ("Студент 3 курса, Астана. " + "Ищу стажировку SOC или техподдержку. " * 20 +
        "Занят по четвергам с 8 до 20. Не подходит: холодные продажи")


async def test_retelling_keeps_the_schedule():
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [
        chat(json.dumps({"profile": LONG, "include": ["soc"]})), chat('{"include": ["soc"]}')]})
    ai = SmartAI(LLM(providers()[:1], transport=http))
    assert 700 < len(LONG) < 1000
    assert (await ai.make_filter("я студент"))["profile"] == LONG             # раньше обрывалось на 500 знаках
    asked = http.calls[-1][2]["messages"][0]["content"]
    assert "БЕЗ ПОТЕРЬ" in asked and "дни и часы" in asked
    assert (await ai.make_filter(LONG))["profile"] == LONG                    # AI не пересказал — берём слова человека


async def test_schedule_rule_is_in_every_scoring_request():
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")],
                     ("groq", "chat"): [chat(ANALYSIS), chat('{"scores": {"1": 3}}')]})
    ai = SmartAI(LLM(providers()[:1], transport=http))
    await ai.analyze("SOC-аналитик, 5/2", {100: ProfileCtx("Занят по четвергам")})
    await ai.score_batch(ProfileCtx("Занят по четвергам"), [(1, "SOC-аналитик, 5/2")])
    for call in [c for c in http.calls if c[1] == "chat"]:
        rules = " ".join(call[2]["messages"][0]["content"].split())
        assert "когда человек может или не может работать" in rules and "явно не совмещается" in rules.lower()
        assert "не выше 4" in rules and "для стажировки — не выше 6" in rules and "не указан" in rules


async def test_whole_profile_for_one_and_fair_share_for_many():
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [chat(ANALYSIS)]})
    ai = SmartAI(LLM(providers()[:1], transport=http))
    await ai.analyze("вакансия", {1: ProfileCtx("я" * 1700 + "КОНЕЦ")})
    assert "КОНЕЦ" in http.calls[-1][2]["messages"][1]["content"]
    await ai.analyze("вакансия", {i: ProfileCtx("ж" * 3000) for i in range(12)})
    assert 12 * 1000 < http.calls[-1][2]["messages"][1]["content"].count("ж") <= 14400


# ---------- лишний хвост после ответа (так падал разбор на сервере 28 декабря) ----------
@pytest.mark.parametrize("raw", [
    '{"title": "SOC", "scores": {"7": {"score": 9, "why": "да"}}}}',
    '{"title": "SOC"}, "scores": {"7": {"score": 9, "why": "да"}}}',
    '{"title": "SOC"}\n{"scores": {"7": {"score": 9, "why": "да"}}}',
    '{"title": "SOC", "scores": {"7": {"score": 9, "why": "да"}}} пояснение {не json}'])
async def test_tail_after_json_is_not_fatal(raw):
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [chat(raw)]})
    a = await SmartAI(LLM(providers()[:1], transport=http)).analyze("SOC", {7: ProfileCtx("SOC")})
    assert a.title == "SOC" and a.scores == {7: (9, "да")}
    assert len([c for c in http.calls if c[1] == "chat"]) == 1


async def test_answer_without_scores_is_asked_again():
    http = FakeHTTP({("groq", "models"): [models("openai/gpt-oss-120b")], ("groq", "chat"): [
        chat('{"title": "SOC"}'), chat('{"title": "SOC", "scores": {"7": {"score": 8, "why": ""}}}')]})
    a = await SmartAI(LLM(providers()[:1], transport=http)).analyze("SOC", {7: ProfileCtx("SOC")})
    assert a.scores == {7: (8, "")}
