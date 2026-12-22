"""Фильтр вакансий по ключевым словам.

Правила:
* «Искать» — достаточно одного совпадения;
* «Исключить» — одно совпадение, и вакансия отбрасывается;
* «Обязательно» — если список не пуст, нужно хотя бы одно совпадение.

Слово ищется целиком (SOC не найдётся внутри «social»), но формы слова бот
понимает сам: «стажировка» найдёт «стажировки», «стажировку»; «Астана» — «Астанада»;
«developer» — «developers». Звёздочка в конце — поиск по любому началу слова:
«аналитик*» найдёт и «аналитический». Слово в кавычках ищется ровно так, как
написано: "аналитик" не найдёт «аналитика».
Можно писать фразы из нескольких слов: «информационная безопасность».
Регистр не важен, ё = е.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .textutil import Token, norm_word, tokenize

INCLUDE = "include"
EXCLUDE = "exclude"
REQUIRED = "required"
KINDS = (INCLUDE, EXCLUDE, REQUIRED)

MAX_WORD_LEN = 60

# ---------- формы слова ----------
CYRILLIC_RE = re.compile(r"[а-яёәғқңөұүһі]")
# Окончания, которые отрезаем, чтобы получить основу (русский; казахские окончания
# добавляются к целому слову, поэтому их отрезать не нужно).
RU_ENDINGS = sorted({
    "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими", "иях", "иям", "ией",
    "ах", "ях", "ов", "ев", "ей", "ой", "ий", "ый", "ая", "яя", "ое", "ее", "ые", "ие",
    "ом", "ем", "ам", "ям", "ию", "ия", "ую", "юю",
    "а", "я", "о", "е", "ы", "и", "у", "ю", "ь", "й",
}, key=len, reverse=True)
MIN_STEM = 4          # основа короче не бывает (иначе «сок» нашёл бы «сокол»)
MAX_SUFFIX = 5        # сколько букв может быть после основы («астан» + «адағы»)
LATIN_SUFFIXES = ("", "s", "es")


def stem(word: str) -> str:
    for end in RU_ENDINGS:
        if word.endswith(end) and len(word) - len(end) >= MIN_STEM:
            return word[: -len(end)]
    return word


@dataclass(frozen=True)
class Part:
    text: str
    prefix: bool          # звёздочка: любое продолжение
    auto: str = ""        # основа для поиска форм слова («» — только точное совпадение)
    latin: bool = False   # английское слово: допускаем -s, -es

    def hits(self, tok: str) -> bool:
        if self.prefix:
            return tok.startswith(self.text)
        if tok == self.text:
            return True
        if self.latin:
            return any(tok == self.text + s for s in LATIN_SUFFIXES)
        if self.auto:
            return tok.startswith(self.auto) and len(tok) - len(self.auto) <= MAX_SUFFIX
        return False


    def regex(self) -> str:
        """То же правило, что hits(), но регулярным выражением: для быстрой проверки всей вакансии сразу."""
        if self.prefix:
            return re.escape(self.text) + r"\S*"
        if self.latin:
            return re.escape(self.text) + "(?:s|es)?"
        if self.auto:
            return rf"(?:{re.escape(self.auto)}\S{{0,{MAX_SUFFIX}}}|{re.escape(self.text)})"
        return re.escape(self.text)


def _make_part(text: str, star: bool, exact: bool) -> Part:
    if star or exact:
        return Part(text, star)
    if CYRILLIC_RE.search(text):
        if len(text) >= MIN_STEM:
            return Part(text, False, auto=stem(text))
        return Part(text, False)
    if len(text) >= 3 and text.isalpha():
        return Part(text, False, latin=True)
    return Part(text, False)


QUOTES = "\"'«»“”„"


@dataclass(frozen=True)
class Keyword:
    raw: str
    parts: tuple[Part, ...]

    @classmethod
    def parse(cls, raw: str) -> "Keyword | None":
        """Разбирает слово/фразу пользователя. Возвращает None, если в ней нет букв или цифр."""
        s = raw.strip()
        exact = len(s) >= 2 and s[0] in QUOTES and s[-1] in QUOTES
        if exact:
            s = s.strip(QUOTES)
        parts: list[Part] = []
        for chunk in s.split():
            star = chunk.endswith("*")
            toks = tokenize(chunk.rstrip("*"))
            for i, t in enumerate(toks):
                parts.append(_make_part(t.norm, star and i == len(toks) - 1, exact))
        if not parts:
            return None
        return cls(raw, tuple(parts))

    def find(self, tokens: list[Token]) -> list[tuple[int, int]]:
        """Все места в тексте (начало, конец), где встречается это слово/фраза."""
        n = len(self.parts)
        spans = []
        for i in range(len(tokens) - n + 1):
            if all(part.hits(tok.norm) for part, tok in zip(self.parts, tokens[i:i + n])):
                spans.append((tokens[i].start, tokens[i + n - 1].end))
        return spans


def _norm_input(raw: str) -> str:
    w = " ".join(norm_word(raw).split())
    for q in "«»“”„":
        w = w.replace(q, '"')
    return w


def clean_words(text: str) -> tuple[list[str], list[str]]:
    """Разбирает ввод пользователя «SOC, pentest, аналитик*».

    Возвращает (хорошие слова, отклонённые слова) — слова уже приведены к нижнему регистру, ё -> е.
    """
    good, bad = [], []
    seen = set()
    for raw in text.replace(";", ",").replace("\n", ",").split(","):
        w = _norm_input(raw)
        if not w:
            continue
        kw = Keyword.parse(w)
        too_short_prefix = kw is not None and kw.parts[-1].prefix and len(kw.parts[-1].text) < 2
        if kw is None or len(w) > MAX_WORD_LEN or too_short_prefix:
            bad.append(raw.strip())
            continue
        if w not in seen:
            seen.add(w)
            good.append(w)
    return good, bad


def text_line(tokens: list[Token]) -> str:
    """Слова текста через пробел — по такой строке быстро ищут регулярные выражения."""
    return " " + " ".join(t.norm for t in tokens) + " "


def any_of(keywords: list[Keyword]) -> re.Pattern | None:
    if not keywords:
        return None
    return re.compile(" (?:" + "|".join(" ".join(p.regex() for p in k.parts) for k in keywords) + ") ")


@dataclass
class UserFilter:
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    required: list[str] = field(default_factory=list)
    cities: list[str] = field(default_factory=list)     # «📍 Где»: id городов из presets.CITIES

    def __post_init__(self) -> None:
        self._compiled = {
            kind: [k for k in (Keyword.parse(w) for w in getattr(self, kind)) if k]
            for kind in KINDS
        }
        self._regex = {kind: any_of(self._compiled[kind]) for kind in KINDS}

    def quick(self, line: str) -> bool:
        """Подходит ли вакансия по словам — без подсветки, но в десятки раз быстрее match().
        line — результат text_line(). Города здесь не проверяются."""
        inc, exc, req = self._regex[INCLUDE], self._regex[EXCLUDE], self._regex[REQUIRED]
        if inc is None or not inc.search(line):
            return False
        if exc is not None and exc.search(line):
            return False
        return req is None or bool(req.search(line))

    def is_empty(self) -> bool:
        return not self._compiled[INCLUDE]


@dataclass
class MatchResult:
    matched: bool
    found: list[str]                      # какие слова из «Искать»/«Обязательно» нашлись
    spans: list[tuple[int, int]]          # где их выделить жирным
    excluded_by: str | None = None


def match(text: str, flt: UserFilter, tokens: list[Token] | None = None) -> MatchResult:
    """Полная проверка по словам: что нашлось и где это выделить в тексте."""
    if tokens is None:
        tokens = tokenize(text)
    if flt.is_empty() or not tokens:
        return MatchResult(False, [], [])

    for kw in flt._compiled[EXCLUDE]:
        if kw.find(tokens):
            return MatchResult(False, [], [], excluded_by=kw.raw)

    found, spans = [], []

    def collect(kind: str) -> bool:
        hit = False
        for kw in flt._compiled[kind]:
            s = kw.find(tokens)
            if s:
                hit = True
                found.append(kw.raw)
                spans.extend(s)
        return hit

    if not collect(INCLUDE):
        return MatchResult(False, [], [])
    if flt._compiled[REQUIRED] and not collect(REQUIRED):
        return MatchResult(False, [], [])
    return MatchResult(True, found, merge_spans(spans))


def merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out
