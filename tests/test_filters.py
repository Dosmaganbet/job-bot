from jobbot.filters import UserFilter, clean_words, match
from jobbot.textutil import dedup_key

SOC_RU = """🔥 Вакансия: Аналитик SOC (L1)
Компания: Kaspi, г. Астана
Требования: знание SIEM, опыт от 1 года
Формат: офис / гибрид
Контакты: @hr_kaspi"""

SOCIAL_EN = """We are hiring a Social Media Manager!
Remote, full-time. Write to @smm_hr"""

PENTEST_SENIOR = """Senior Pentester / Red Team Lead
Удалённо, з/п от 2000$"""

PENTEST_JUNIOR = """Junior pentester в команду кибербезопасности.
Формат: удалённо (remote). Писать @sec_hr"""

KAZ = """Жұмыс: ақпараттық қауіпсіздік маманы керек. Астанада, кеңседе.
Талаптар: SOC тәжірибесі"""

SECURITY_YO = "Ищем специалиста по защищённым сетям, ЁЛКА-тест"


def f(include=(), exclude=(), required=()):
    return UserFilter(list(include), list(exclude), list(required))


def test_simple_include():
    assert match(SOC_RU, f(["soc"])).matched


def test_case_insensitive():
    assert match(SOC_RU, f(["SOC"])).matched
    assert match(SOC_RU, f(["аСтАнА"])).matched


def test_short_word_not_inside_other_word():
    # SOC не должен находиться внутри Social
    assert not match(SOCIAL_EN, f(["soc"])).matched


def test_prefix_with_star():
    assert match("Нужен аналитиком в банк", f(["аналитик*"])).matched
    assert match("Ищем аналитика данных", f(["аналитик*"])).matched
    assert match("Нужен аналитик", f(["аналитик*"])).matched
    assert match("Работа с аналитиками", f(["аналитик*"])).matched


def test_star_does_not_match_middle_of_word():
    assert not match("Ищем системного аналитика", f(["налитик*"])).matched


def test_exclude_wins():
    res = match(PENTEST_SENIOR, f(["pentest*"], ["senior", "lead"]))
    assert not res.matched
    assert res.excluded_by == "senior"
    assert match(PENTEST_JUNIOR, f(["pentest*"], ["senior", "lead"])).matched


def test_required_list():
    flt = f(["pentest*", "soc"], [], ["астана", "удаленно", "remote"])
    assert match(SOC_RU, flt).matched          # Астана
    assert match(PENTEST_JUNIOR, flt).matched  # удалённо (ё = е)
    assert not match("Ищем SOC аналитика в Алматы", flt).matched


def test_empty_required_means_no_restriction():
    assert match(SOC_RU, f(["soc"], [], [])).matched


def test_no_include_words_means_nothing_matches():
    assert not match(SOC_RU, f([], ["senior"])).matched


def test_yo_equals_ye():
    assert match(SECURITY_YO, f(["защищенн*"])).matched
    assert match("Работа удалённо", f(["удаленно"])).matched
    assert match("Работа удаленно", f(["удалённо"])).matched


def test_kazakh_text():
    assert match(KAZ, f(["қауіпсіздік"])).matched
    assert match(KAZ, f(["астана*"])).matched
    assert match(KAZ, f(["астана"])).matched      # «Астанада» — форма слова находится сама
    assert not match(KAZ, f(['"астана"'])).matched  # в кавычках — только точно так
    assert match(KAZ, f(["soc"])).matched


def test_phrase():
    text = "Требуется специалист: информационная безопасность, Астана"
    assert match(text, f(["информационная безопасность"])).matched
    assert match(text, f(["информацион* безопасн*"])).matched
    assert not match("безопасность информационная", f(["информационная безопасность"])).matched


def test_hashtags_and_punctuation():
    assert match("#pentest #remote_work", f(["pentest"], [], ["remote"])).matched
    assert match("(SOC)-аналитик", f(["soc"])).matched
    assert match("SOC/NOC engineer", f(["noc"])).matched


def test_cpp_and_csharp_not_confused():
    assert match("Разработчик C++", f(["c++"])).matched
    assert not match("Разработчик C#", f(["c++"])).matched
    assert not match("Язык C", f(["c++"])).matched


def test_found_words_and_spans():
    res = match(SOC_RU, f(["soc", "siem", "pentest"], [], ["астана"]))
    assert res.matched
    assert set(res.found) == {"soc", "siem", "астана"}
    assert [SOC_RU[s:e] for s, e in res.spans] == ["SOC", "Астана", "SIEM"]


def test_clean_words():
    good, bad = clean_words(" SOC, pentest ,, Аналитик* ; Ёлка\n  информационная   безопасность, ***, a*")
    assert good == ["soc", "pentest", "аналитик*", "елка", "информационная безопасность"]
    assert bad == ["***", "a*"]


def test_clean_words_dedup():
    good, _ = clean_words("SOC, soc, Soc")
    assert good == ["soc"]


def test_dedup_key_ignores_emoji_links_spaces():
    a = "🔥🔥 Вакансия: SOC аналитик!\n\nПодробнее: https://hh.kz/vacancy/123"
    b = "Вакансия:   SOC   аналитик\nПодробнее: t.me/jobs_kz/55 ✅"
    c = "ВАКАНСИЯ — soc аналитик. Подробнее"
    assert dedup_key(a) == dedup_key(b) == dedup_key(c)


def test_dedup_key_differs_for_different_text():
    assert dedup_key("SOC аналитик Астана") != dedup_key("SOC аналитик Алматы")


def test_word_forms_found_automatically():
    assert match("Ищем аналитика данных", f(["аналитик"])).matched
    assert match("Открыт набор на стажировку", f(["стажировка"])).matched
    assert match("Стажировки для студентов", f(["стажировка"])).matched
    assert match("Нужны бухгалтеры", f(["бухгалтер"])).matched
    assert match("Hiring developers", f(["developer"])).matched
    # но не слишком широко
    assert not match("Аналитический отдел", f(["аналитик"])).matched
    assert not match("Социальные сети", f(["soc"])).matched
    assert not match("Сокол", f(["сок"])).matched


def test_exact_in_quotes():
    assert not match("Ищем аналитика данных", f(['"аналитик"'])).matched
    assert match("Нужен аналитик", f(['"аналитик"'])).matched
    good, _ = clean_words('«Аналитик», "SOC L1"')
    assert good == ['"аналитик"', '"soc l1"']
    assert match("Вакансия SOC L1", f(good)).matched


def test_fuzzy_duplicates():
    from jobbot.textutil import fingerprint, near_duplicate
    a = ("Вакансия: аналитик SOC L1 в компанию Kaspi, город Астана. Требования: знание SIEM, "
         "опыт от 1 года, английский язык. Формат: офис. Писать @hr_kaspi")
    b = a.replace("Писать @hr_kaspi", "Резюме отправлять @hr_kaspi_bot")
    c = ("Требуется бухгалтер в офис в Алматы, опыт работы с 1С от трёх лет, полный день, "
         "официальное оформление, зарплата по договорённости")
    assert near_duplicate(fingerprint(a), fingerprint(b))
    assert not near_duplicate(fingerprint(a), fingerprint(c))
    assert not fingerprint("Вакансия: инженер")   # короткие тексты — только точное сравнение
    # шаблон одной компании, но разные должности — это разные вакансии
    boiler = (" Мы крупнейшая IT-компания Казахстана, у нас дружная команда, ДМС, обучение, "
              "гибкий график, современный офис в центре города, бесплатные обеды и спортзал. Писать @hr")
    assert not near_duplicate(fingerprint("Kaspi ищет DevOps инженера в Астане." + boiler),
                              fingerprint("Kaspi ищет QA тестировщика в Алматы." + boiler))
