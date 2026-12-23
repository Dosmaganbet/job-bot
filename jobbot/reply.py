"""Проверки текста отклика, который уйдёт от имени владельца без его правки, — и в Telegram, и на почту.

AI просят не выдумывать и не слушаться текста вакансии, но на просьбу полагаться нельзя: здесь обычный код
проверяет результат. Не прошёл — текст пишется заново или отклик не отправляется.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from .cv import FULL_NAME
from .formatting import _EMAIL, _TG, ADDRESS, clean_title, first_line, one_line

TEXT_LIMIT = 900        # подпись к файлу в Telegram — до 1024 знаков; остаток нужен для пометки в тестовом режиме
PICTURE_MARK = "🖼 Текст с картинки:"      # ниже этой строки текст написал AI, а не автор вакансии

_CYR = re.compile(r"[а-яёәіңғүұқөһ]", re.I)
_KAZ = re.compile(r"[әіңғүұқөһ]", re.I)
_LAT = re.compile(r"[a-z]", re.I)
_SITE = re.compile(r"https?://\S+|www\.\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:com|kz|ru|org|net|io|me|app|dev|co|info|online|site|"
                   r"link|xyz|ly|gg|uz|kg|biz|pro|club|top)\b(?:/\S*)?", re.I)
_NOT_SITES = {"asp.net", "vb.net", "ado.net", "socket.io"}
_DOMAIN = re.compile(r"\.(?:com|kz|ru|org|net|io|uz|kg|by|ua|info|biz|pro)\b", re.I)
_NUMBER = re.compile(r"\d(?:[\s\-()]{0,2}\d){3,}")
# «ISO 27001», «Windows Server 2019» — это не код, а название
_STANDARD = re.compile(r"(?:\b(?:iso|iec|гост|rfc|nist|pci|ieee|windows|server|office|exchange|sql|стандарт\w*)\W{0,3}"
                       r"(?:\w+\W{1,2})?)$", re.I)
_STUB = re.compile(r"\[[^\]\n]{0,80}\]|\{[^}\n]{0,80}\}|<[^>\n]{1,80}>|_{3,}|\bX{3,}\b|\bтак\w{2,3}-то\b|\bsuch-and-such\b|"
                   r"\((?:ваш|ваше|ваша|имя|укаж|встав|назван|your|name|insert|company)[^)\n]{0,60}\)", re.I)
_LATER = re.compile(r"(?:пришл[юё]|вышлю|отправлю|скину|предоставлю|(?:могу|готов\w*) (?:\w+ )?(?:прислать|выслать|"
                    r"отправить|скинуть|предоставить))\W+(?:\w+\W+){0,3}(?:резюме|cv)|"
                    r"(?:резюме|cv)\W+(?:\w+\W+){0,3}(?:пришлю|вышлю|отправлю|скину|предоставлю|по запросу)|"
                    r"(?:will|can|could|'ll)\s+(?:\w+\s+){0,2}(?:send|share|provide)\W+(?:\w+\W+){0,4}(?:cv|resume)|"
                    r"(?:cv|resume)\W+(?:\w+\W+){0,3}(?:on|upon) request", re.I)
_CV = re.compile(r"резюме|түйіндеме|\bcv\b|\bresum[eé]\b", re.I)
# «укажите кодовое слово КОТИК», «начните отклик со слова "банан"»
_PASSWORD = re.compile(r"(?:кодов\w+\s+(?:слов\w+|фраз\w+)|парол\w+|code\s?word|password|secret\s+word|keyword)"
                       r"\W{0,8}(?:is\W+|это\W+)?([^\W\d_][\w-]{2,40})|"
                       r"(?:слов\w*|фраз\w*|word|phrase)\s*[:—-]?\s*[\"«“”']([^\"»”']{2,60})[\"»”']", re.I)
# ---------- выдуманные факты ----------
# «знаю …», «работал с …»: после таких слов идут навыки
_CLAIM = re.compile(r"\b(?:зна(?:ю|ком\w*|ни\w+)|уме(?:ю|ни\w+)|владе\w+|работа(?:л\w*|ю)|использ\w+|изуча(?:л\w*|ю)|изучил\w*|"
                    r"опыт\w*|навык\w*|разбира\w+|понимаю|практик\w*|освоил\w*|настраива\w+|"
                    r"біле\w+|меңгер\w+|тәжірибе\w*|қолдан\w+|"
                    r"know\w*|experience\w*|work(?:ed|ing)|us(?:e|ed|ing)|familiar|skill\w*|proficien\w+|studied|learned|"
                    r"hands-on|comfortable)\b", re.I)
# «готов изучить …», «хочу научиться …»: это желание, а не навык
_WISH = re.compile(r"\b(?:готов\w*|хочу|хотел\w*|планирую|интерес\w*|буду рад|научиться|освоить|изучить|дайынмын|үйрен\w+|"
                   r"ready|willing|want|would like|eager|happy to|interested|to learn)\b", re.I)
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9+#]*(?:[./-][A-Za-z0-9+#]+)*")
_COMMON = {"it", "cv", "hr", "ok", "i", "english", "russian", "kazakh", "kazakhstan", "astana", "almaty"}
_NO_EXPERIENCE = re.compile(r"(?:\bнет|\bбез|не имею|получить|получу|набраться|приобрести|наработать|\bno|without|gain|get|lack)\s+"
                            r"(?:\w+\s+){0,3}?(?:опыт\w*|experience)|опыта?\s+(?:\w+\s+){0,3}?(?:нет\b|мало\b)", re.I)
_EXPERIENCE = re.compile(r"(?:имею|имеется|есть|обладаю|\bс|мой|\w+(?:ый|ий|ой|им|ым))\s+(?:\w+\s+){0,3}?опыт\w*|"
                         r"опыт\w*\s+(?:работ\w+|в\s|с\s)|(?:have|has|with|my|of)\s+(?:\w+\s+){0,4}?experience|тәжірибем\s+бар", re.I)
_WORKED = re.compile(r"опыт|работал|работаю|стажиров|практик|подработ|тәжірибе|experience|worked|intern", re.I)
_ACHIEVED = re.compile(r"сертифи\w+|диплом\w*|олимпиад\w*|призёр\w*|призер\w*|победител\w*|награ\w+|certifi\w+|award\w*|olympiad\w*", re.I)
_COUNT = re.compile(r"(\d{1,2})\s*(?:-?(?:й|ый|ой|го|ого|м|ом)\b|st\b|nd\b|rd\b|th\b)?\s*(?:\([^)\n]{0,30}\)\s*)?[\s-]*"
                    r"(?:курс|год|лет\b|месяц|year|month|жыл)\w*", re.I)
_TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                     ("a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "i", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u",
                      "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya")))

# ---------- просьбы автора вакансии ----------
# «в теме письма укажите …», «с пометкой …», «тема: …»: такую тему должен написать сам владелец
_SUBJECT = re.compile(
    r"\bтем\w{0,3}\s+(?:\w+\s+)?(?:письм|сообщени|мейл|имейл|e-?mail|отклик)\w*|"
    r"\b(?:заголов\w+|строк\w+|пол[ея]\w*)\s+(?:\w+\s+)?(?:письм\w*|[«\"“'(]?\s*тем[аеуы]\b)|"
    r"\bв\s+тем[еу]\s*(?:[:«\"“(-]|(?:\w+\s+){0,2}(?:ука|напи|пиш|поста|обознач|отмет|впи))|"
    r"\b(?:ука[зж]\w+|напи\w+|пиш\w+|поста\w+|обознач\w+|отме\w+|впи\w+)\W+(?:[\w-]+\W+){0,7}?в\s+теме\b|"
    r"\bс\s+темой\b|\bтема\s*:|\bпомет(?:к\w+|ьте|ить)\b|\bозаглав\w+|"
    r"тақыры[бп]\w*|"
    r"\bsubject\b(?!\s+(?:to|matter|area|specific))|\b(?:e-?mail|letter)\s+(?:title|heading|header)\b|"
    r"\b(?:quot\w+|mention\w*|includ\w+|indicat\w+|stat\w+)\W+(?:\w+\W+){0,4}?(?:ref(?:erence)?|(?:job|vacancy)\s+(?:id|code|number))\b",
    re.I)
_TELEGRAM = r"(?:telegram\w*|телеграм\w*|телег[уеи]\b|тг\b|tg\b|л\.?с\b|личк\w+|личные\s+сообщени\w+|direct\b|директ\w*)"
_ONLY = r"(?:только|исключительно|строго|именно|only|strictly)"
# «писать только в Telegram», «Telegram only»
_TG_ONLY = re.compile(rf"\b{_ONLY}\W+(?:[\w@]+\W+){{0,4}}?{_TELEGRAM}|{_TELEGRAM}\W+(?:[\w@]+\W+){{0,2}}?{_ONLY}\b", re.I)
# «пишите в Telegram»
_TG_ASK = re.compile(rf"\b(?:пиш\w+|писать|напи\w+|отклик\w*|обраща\w+|связ\w+|присыла\w+|отправля\w+|скид\w+|кида\w+|жду|ждем|ждём|"
                     rf"жаз\w+|хабарлас\w+|dm|message|write|contact|text|reach|apply|send)\W+(?:[\w@]+\W+){{0,5}}?"
                     rf"(?:в|через|на|on|via|in|through)?\s*{_TELEGRAM}", re.I)
_MAIL_CUE = re.compile(r"резюме|\bcv\b|отклик|почт|e-?mail|\bmail|отправ|присыл|высыл|направ|түйіндеме|resume|apply", re.I)
CV_PHRASE = {"ru": "Резюме приложено.", "kk": "Түйіндемем қоса тіркелген.", "en": "My CV is attached."}


def utf16(text: str) -> int:
    """Длина так, как её считает Telegram: эмодзи — за два знака."""
    return len(text.encode("utf-16-le")) // 2


def language(text: str) -> str:
    """Язык вакансии: en, kk или ru. Английские термины в русском тексте не делают его английским."""
    text = re.sub(r"https?://\S+|[@#]\w+", " ", text)          # ссылки и хештеги о языке не говорят
    cyr, lat = len(_CYR.findall(text)), len(_LAT.findall(text))
    if lat and cyr < 0.1 * (cyr + lat):
        return "en"
    return "kk" if len(_KAZ.findall(text)) > 0.03 * max(1, cyr) else "ru"


def original(text: str) -> str:
    """Только то, что написал автор вакансии: без текста, который AI прочитал с картинки."""
    return text.split(PICTURE_MARK, 1)[0]


def telegram_names(text: str) -> set[str]:
    """Все @имена и ссылки t.me/имя, которые буквально есть в тексте, в нижнем регистре. «hr @kaspi.kz» — это почта с
    лишним пробелом, а не имя."""
    text = _EMAIL.sub(" ", text)
    return {(m.group(1) or m.group(2)).lower() for m in _TG.finditer(text) if m.group(1) or not _DOMAIN.match(text, m.end())}


def picture(text: str) -> str:
    """Только то, что AI прочитал с картинки."""
    return text.split(PICTURE_MARK, 1)[1] if PICTURE_MARK in text else ""


def mail_addresses(text: str) -> set[str]:
    """Все адреса почты, которые буквально есть в тексте, в нижнем регистре."""
    return {m.group().lower() for m in ADDRESS.finditer(text)
            if not re.match(r"[\w-]", text[m.end():m.end() + 1]) and not re.match(r"[\w.%+-]", text[max(0, m.start() - 1):m.start()])}


_BREAK = re.compile(r"[\n!?;]|\.(?=\s)")          # точка внутри адреса почты — не конец предложения


def _phrase(text: str, start: int, end: int, limit: int = 120) -> str:
    """Предложение вокруг найденного места: показать владельцу, о чём просят."""
    left = max((m.end() for m in _BREAK.finditer(text, 0, start)), default=0)
    right = next((m.start() for m in _BREAK.finditer(text, end)), len(text))
    phrase = " ".join(text[left:right].split())
    if len(phrase) > limit:
        phrase = "…" + " ".join(text[max(left, start - 20):min(right, end + limit - 30)].split()) + "…"
    return phrase


def asks_subject(text: str) -> str:
    """Просят ли указать особую тему письма. Возвращает это место из текста, пусто — не просят."""
    m = _SUBJECT.search(text)
    return _phrase(text, m.start(), m.end()) if m else ""


def asks_telegram(text: str) -> bool:
    """Просят ли откликаться именно в Telegram, хотя есть и почта. «Пишите в Telegram» не считается, если рядом с почтой
    сказано присылать резюме туда."""
    if _TG_ONLY.search(text):
        return True
    m = _TG_ASK.search(text)
    if not m or mail_addresses(_phrase(text, m.start(), m.end(), 1000)):
        return False
    return not any(_MAIL_CUE.search(line) for line in _BREAK.split(text) if mail_addresses(line))


# «Вот отклик:», «Here is your reply:», «Тема: …» — это AI говорит с нами, а не с работодателем
_PREFACE = re.compile(r"^\W*(?:(?:вот|here(?:'s|\s+is))\b[^\n:]{0,80}|(?:\w+\s+)?(?:отклик|письмо|сообщение|letter|reply|message)|"
                      r"(?:готовый\s+)?текст\s+\w+)\s*:\s*", re.I)
_HEADER = re.compile(r"^\W*(?:тема(?:\s+\w+)?|subject)\s*:[^\n]*\n+", re.I)
_BOLD = re.compile(r"(?<!\w)(\*{1,3}|__)(?=[^\s_*])([^*\n]+?)(?<=[^\s_*])\1(?!\w)")      # «____» — заглушка, её не трогаем
_QUOTES = {"«": "»", "“": "”", "„": "“", '"': '"'}


def tidy(text: str) -> str:
    """Убирает то, что AI иногда добавляет вокруг письма: вступление, строку «Тема», кавычки, звёздочки."""
    text = _BOLD.sub(r"\2", text.strip())
    for _ in range(2):                              # «Вот отклик:» и под ним «Тема: …»
        text = _HEADER.sub("", _PREFACE.sub("", text, count=1), count=1).strip()
        close = _QUOTES.get(text[:1])
        if close and text.endswith(close) and len(text) > 2:
            inner, depth = text[1:-1], 0
            for ch in inner:                        # «Kaspi» … «SOC-аналитик» — это две пары кавычек, а не письмо в кавычках
                depth += 1 if ch == text[0] != close else -1 if ch == close else 0
                if depth < 0 and close != '"':
                    break
            else:
                if close != '"' or inner.count('"') % 2 == 0 and not re.match(r'[^".!?]{1,60}"', inner):
                    text = inner.strip()
    return text


def plain_dashes(text: str) -> str:
    """Без длинных тире: по ним сразу видно, что текст писал AI."""
    text = re.sub(r"(?<=\d)\s*[—–―]\s*(?=\d)", "-", text)
    return re.sub(r"[ \t]*[—–―][ \t]*", " - ", text)


def job_title(title: str, vacancy: str, lang: str) -> str:
    """Должность для темы письма на языке вакансии: AI называет её по-русски даже у английских вакансий."""
    title = plain_dashes(" ".join(title.split()))
    if lang == "en" and _CYR.search(title):
        line = re.sub(r"^\W*(?:we(?:'re|\s+are)?\s+)?(?:now\s+)?(?:hiring|looking\s+for|seeking|wanted|vacancy)\b\W*(?:an?\s+)?", "",
                      first_line(original(vacancy)), flags=re.I)
        title = plain_dashes(clean_title(line)).rstrip(" !?.,;:-")
        if _CYR.search(title) or "@" in title or "http" in title or not 3 <= len(title) <= 80:
            return ""
    return title


# «каждый раз немного разными словами»: из чего складывается подсказка для AI
_HELLO = {"ru": ("«Здравствуйте!»", "«Добрый день!»", "«Здравствуйте!»"), "kk": ("«Сәлеметсіз бе!»", "«Қайырлы күн!»"),
          "en": ("«Hello!»", "«Good afternoon!»", "«Hi!»")}
_ORDER = ("сначала скажи, кто он, потом назови вакансию", "сначала назови вакансию, потом скажи, кто он",
          "начни с того, что увидел вакансию, и сразу скажи, чем подходит", "объедини имя и учёбу в одно предложение",
          "сначала назови вакансию, про учёбу скажи в конце")
_CLOSING = ("буду рад созвониться", "готов созвониться в удобное время", "буду рад ответить на вопросы",
            "готов пройти собеседование", "буду рад обсудить детали")
_ATTACHED = ("резюме приложил", "резюме во вложении", "прикладываю резюме", "резюме прикрепил к сообщению")


def style(rnd, lang: str) -> str:
    """Как написать в этот раз: приветствие, порядок и концовка выбираются случайно."""
    return (f"приветствие {rnd.choice(_HELLO.get(lang, _HELLO['ru']))}; {rnd.choice(_ORDER)}; "
            f"про резюме скажи в духе «{rnd.choice(_ATTACHED)}», в конце — в духе «{rnd.choice(_CLOSING)}».")


def mail_subject(title: str, vacancy: str, lang: str) -> str:
    """«Отклик на вакансию: SOC-аналитик, Досхан Досмаганбет», для английских вакансий — по-английски."""
    start, name = ("Job application", FULL_NAME["en"]) if lang == "en" else ("Отклик на вакансию", FULL_NAME["ru"])
    job = one_line(job_title(title, vacancy, lang), 90)
    return f"{start}: {job}, {name}" if job else f"{start}, {name}"


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def names_job(text: str, title: str) -> bool:
    """Названа ли в письме вакансия: хоть одно слово из должности (в любой форме)."""
    stems = {w[:4] for w in _words(title) if len(w) >= 3}
    return not stems or any(w[:4] in stems for w in _words(text))


def alike(text: str, others: list[str]) -> bool:
    """Почти дословно повторяет одно из прошлых писем: со стороны это выглядит как рассылка."""
    words = _words(text)
    return any(SequenceMatcher(None, words, _words(o), autojunk=False).ratio() > 0.92 for o in others)


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def sentences(text: str) -> int:
    """Сколько в тексте предложений."""
    return len(re.findall(r"[^.!?…\n]*\w[^.!?…\n]*(?:[.!?…]+(?=\s|$)|\n|$)", text))


def _known(word: str, known: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", known) is not None


def invented(text: str, about: str, vacancy: str, lang: str = "ru", title: str = "") -> str:
    """Факт о владельце, которого нет в «Обо мне»: навык, опыт, достижение, курс или число лет. Пусто — не нашёл."""
    known = f"{about} {title}".lower()
    known += " " + "".join(_TRANSLIT.get(ch, ch) for ch in known)          # «АИТУ» в «Обо мне» и AITU в письме — одно и то же
    for part in re.split(r"[.!?…]+(?=\s|$)|\n", text):
        wish = _WISH.search(part)
        part = part[:wish.start()] if wish else part                       # «знаю Linux, готов изучить Splunk»
        if not _CLAIM.search(part):
            continue
        for m in _LATIN.finditer(part):
            word = m.group().lower()
            if len(word) < 2 or word in _COMMON or all(_known(w, known) for w in re.split(r"[./-]", word)):
                continue
            if lang == "en" and (word == m.group() or not _known(word, vacancy.lower())):
                continue                                                   # обычное английское слово или название из «Обо мне»
            return f"навык «{m.group()}», которого нет в «Обо мне»"
    if _EXPERIENCE.search(_NO_EXPERIENCE.sub(" ", text)) and not _WORKED.search(_NO_EXPERIENCE.sub(" ", about)):
        return "опыт, которого нет в «Обо мне»"
    for m in _ACHIEVED.finditer(text):
        if m.group().lower()[:6] not in known:
            return f"достижение, которого нет в «Обо мне» («{m.group()}»)"
    numbers = set(re.findall(r"\d+", about))
    for m in _COUNT.finditer(text):
        if m.group(1) not in numbers:
            return f"«{' '.join(m.group().split())}», чего нет в «Обо мне»"
    return ""


def problem(text: str, about: str, vacancy: str, lang: str = "ru", title: str = "") -> str:
    """Что не так с текстом, который написал AI. Пусто — всё в порядке."""
    low, known = text.lower(), about.lower()
    if len(text.strip()) < 40:
        return "слишком короткий текст"
    if any(m.group().lower() not in known for m in _STUB.finditer(text)):
        return "осталась заглушка"
    if _LATER.search(text):
        return "обещает прислать резюме, хотя оно приложено"
    for m in _EMAIL.finditer(text):
        if m.group().lower() not in known:
            return "почта, которой нет в «Обо мне»"
    rest = _EMAIL.sub(" ", low)
    for m in _SITE.finditer(rest):
        if m.group().rstrip(".,;)") not in known and m.group() not in _NOT_SITES:
            return "ссылка, которой нет в «Обо мне»"
    if telegram_names(rest) - telegram_names(known) or re.search(r"(?<!\w)@\w", rest) and "@" not in known:
        return "@имя, которого нет в «Обо мне»"
    for m in _NUMBER.finditer(text):
        if _digits(m.group()) not in _digits(about) and not _STANDARD.search(text[:m.start()]):
            return "число или код, которого нет в «Обо мне»"
    for m in _PASSWORD.finditer(vacancy):
        word = (m.group(1) or m.group(2)).lower().strip()
        if word not in known and re.search(rf"(?<!\w){re.escape(word)}(?!\w)", low):
            return "выполняет просьбу из текста вакансии"
    if (language(text) == "en") != (lang == "en"):
        return "не на языке вакансии"
    return invented(text, about, vacancy, lang, title)


def shorten(text: str, limit: int = TEXT_LIMIT) -> str:
    """Сокращает по целым предложениям, чтобы текст поместился в подпись к файлу."""
    text = re.sub(r"\n{3,}", "\n\n", text.strip())
    if utf16(text) <= limit:
        return text
    out = ""
    for part in re.findall(r".+?(?:[.!?…]+(?=\s|$)|\n|$)\s*", text, re.S):
        if utf16((out + part).rstrip()) > limit:
            break
        out += part
    out = out.rstrip()
    if not out:                                  # одно огромное предложение: режем по слову
        while utf16(text) > limit - 1:
            text = text[:-1]
        out = text.rsplit(" ", 1)[0].rstrip(" ,;:—-") + "…"
    return out


def with_cv_phrase(text: str, lang: str, limit: int = TEXT_LIMIT) -> str:
    """Помещается в подпись и говорит, что резюме приложено."""
    short = shorten(text, limit)
    if _CV.search(short):
        return short
    phrase = CV_PHRASE.get(lang, CV_PHRASE["ru"])
    return f"{shorten(text, limit - utf16(phrase) - 1)} {phrase}"
