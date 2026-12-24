"""Работа с текстом: разбиение на слова, нормализация, отпечаток для поиска дубликатов."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass

# Слово — буквы/цифры любого алфавита (русский, казахский, английский...).
# Подчёркивание разделяет слова (#remote_work -> remote, work).
# Хвостовые + и # оставляем, чтобы C++ и C# не превращались в «c».
TOKEN_RE = re.compile(r"[^\W_]+[+#]*")

URL_RE = re.compile(r"(https?://\S+|www\.\S+|t\.me/\S+)", re.IGNORECASE)
# То же, а ещё почта и @имена: слова внутри них о самой вакансии ничего не говорят
LINK_RE = re.compile(r"https?://\S+|www\.\S+|\b(?:t|telegram)\.me/\S+|[\w.+-]+@[\w-]+\.[\w.-]+|(?<![\w.])@\w+", re.IGNORECASE)


def norm_word(s: str) -> str:
    """Нижний регистр, ё -> е, единая форма Unicode."""
    s = unicodedata.normalize("NFKC", s).lower()
    return s.replace("ё", "е")


@dataclass(frozen=True)
class Token:
    norm: str
    start: int
    end: int


def tokenize(text: str) -> list[Token]:
    """Разбивает текст на слова, запоминая их позиции в исходном тексте."""
    return [Token(norm_word(m.group()), m.start(), m.end()) for m in TOKEN_RE.finditer(text)]


def without_links(text: str) -> str:
    """Текст без ссылок, почты и @имён — чтобы искать в нём слова и города."""
    return LINK_RE.sub(" ", text)


def _plain_words(text: str) -> list[str]:
    return [tok.norm for tok in tokenize(URL_RE.sub(" ", text))]


def dedup_key(text: str) -> str:
    """Отпечаток вакансии: без ссылок, эмодзи, знаков препинания, регистра и лишних пробелов.

    Одна и та же вакансия, выложенная в разные группы (с разными эмодзи или ссылками),
    получает одинаковый отпечаток.
    """
    return hashlib.sha1(" ".join(_plain_words(text)).encode("utf-8")).hexdigest()


# ---------- почти одинаковые тексты ----------
SHINGLE = 3           # кусочки по 3 слова подряд
HEAD_WORDS = 12       # «заголовок» — первые слова текста (обычно там должность)
MIN_FUZZY_WORDS = 15  # короткие тексты сравниваем только точно (иначе «инженер» ≈ «инженер SOC»)
BODY_THRESHOLD = 0.65
HEAD_THRESHOLD = 0.5


@dataclass(frozen=True)
class Fingerprint:
    body: frozenset[int]
    head: frozenset[int]

    def __bool__(self) -> bool:
        return bool(self.body)


def _grams(words: list[str], n: int) -> frozenset[int]:
    return frozenset(hash(" ".join(words[i:i + n])) for i in range(max(0, len(words) - n + 1)))


def fingerprint(text: str) -> Fingerprint:
    """Отпечаток для поиска почти одинаковых вакансий. Пустой — если текст слишком короткий."""
    words = _plain_words(text)
    if len(words) < MIN_FUZZY_WORDS:
        return Fingerprint(frozenset(), frozenset())
    return Fingerprint(_grams(words, SHINGLE), _grams(words[:HEAD_WORDS], 2))


def similarity(a: frozenset[int], b: frozenset[int]) -> float:
    """Доля общих кусочков (коэффициент Жаккара), от 0 до 1."""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def near_duplicate(a: Fingerprint, b: Fingerprint) -> bool:
    """Та же вакансия, переписанная чуть-чуть (другой контакт, эмодзи, лишняя строка).
    Заголовок тоже должен совпадать: у шаблонных вакансий одной компании общий текст,
    но разные должности — их склеивать нельзя."""
    if not a or not b:
        return False
    ratio = len(a.body) / len(b.body)
    if ratio < 0.5 or ratio > 2:
        return False
    return similarity(a.head, b.head) >= HEAD_THRESHOLD and similarity(a.body, b.body) >= BODY_THRESHOLD
