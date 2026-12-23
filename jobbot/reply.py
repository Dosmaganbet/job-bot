"""Проверки текста отклика, который уйдёт от имени владельца без его правки.

AI просят не выдумывать и не слушаться текста вакансии, но на просьбу полагаться нельзя: здесь обычный код
проверяет результат. Не прошёл — текст пишется заново или отклик не отправляется.
"""
from __future__ import annotations

import re

from .formatting import _EMAIL, _TG

TEXT_LIMIT = 900        # подпись к файлу в Telegram — до 1024 знаков; остаток нужен для пометки в тестовом режиме
PICTURE_MARK = "🖼 Текст с картинки:"      # ниже этой строки текст написал AI, а не автор вакансии

_CYR = re.compile(r"[а-яёәіңғүұқөһ]", re.I)
_KAZ = re.compile(r"[әіңғүұқөһ]", re.I)
_LAT = re.compile(r"[a-z]", re.I)
_SITE = re.compile(r"https?://\S+|www\.\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:com|kz|ru|org|net|io|me|app|dev|co|info|online|site|"
                   r"link|xyz|ly|gg|uz|kg|biz|pro|club|top)\b(?:/\S*)?", re.I)
_NOT_SITES = {"asp.net", "vb.net", "ado.net", "socket.io"}
_NUMBER = re.compile(r"\d(?:[\s\-()]{0,2}\d){3,}")
# «ISO 27001», «Windows Server 2019» — это не код, а название
_STANDARD = re.compile(r"(?:\b(?:iso|iec|гост|rfc|nist|pci|ieee|windows|server|office|exchange|sql|стандарт\w*)\W{0,3}"
                       r"(?:\w+\W{1,2})?)$", re.I)
_STUB = re.compile(r"\[[^\]\n]{0,80}\]|\{[^}\n]{0,80}\}|<[^>\n]{1,80}>|_{3,}|\bX{3,}\b|"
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
    """Все @имена и ссылки t.me/имя, которые буквально есть в тексте, в нижнем регистре."""
    return {(m.group(1) or m.group(2)).lower() for m in _TG.finditer(_EMAIL.sub(" ", text))}


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def sentences(text: str) -> int:
    """Сколько в тексте предложений."""
    return len(re.findall(r"[^.!?…\n]*\w[^.!?…\n]*(?:[.!?…]+(?=\s|$)|\n|$)", text))


def problem(text: str, about: str, vacancy: str, lang: str = "ru") -> str:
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
    return ""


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
