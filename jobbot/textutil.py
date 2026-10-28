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


def dedup_key(text: str) -> str:
    """Отпечаток вакансии: без ссылок, эмодзи, знаков препинания, регистра и лишних пробелов.

    Одна и та же вакансия, выложенная в разные группы (с разными эмодзи или ссылками),
    получает одинаковый отпечаток.
    """
    t = URL_RE.sub(" ", text)
    words = [tok.norm for tok in tokenize(t)]
    return hashlib.sha1(" ".join(words).encode("utf-8")).hexdigest()
