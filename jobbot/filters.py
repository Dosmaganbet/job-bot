"""Фильтр вакансий по ключевым словам.

Правила:
* «Искать» — достаточно одного совпадения;
* «Исключить» — одно совпадение, и вакансия отбрасывается;
* «Обязательно» — если список не пуст, нужно хотя бы одно совпадение.

Слово ищется целиком (SOC не найдётся внутри «social»). Звёздочка в конце —
поиск по началу слова: «аналитик*» находит «аналитика», «аналитиком».
Можно писать фразы из нескольких слов: «информационная безопасность».
Регистр не важен, ё = е.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .textutil import Token, norm_word, tokenize

INCLUDE = "include"
EXCLUDE = "exclude"
REQUIRED = "required"
KINDS = (INCLUDE, EXCLUDE, REQUIRED)

MAX_WORD_LEN = 60


@dataclass(frozen=True)
class Part:
    text: str
    prefix: bool


@dataclass(frozen=True)
class Keyword:
    raw: str
    parts: tuple[Part, ...]

    @classmethod
    def parse(cls, raw: str) -> "Keyword | None":
        """Разбирает слово/фразу пользователя. Возвращает None, если в ней нет букв или цифр."""
        parts: list[Part] = []
        for chunk in raw.split():
            star = chunk.endswith("*")
            toks = tokenize(chunk.rstrip("*"))
            for i, t in enumerate(toks):
                parts.append(Part(t.norm, star and i == len(toks) - 1))
        if not parts:
            return None
        return cls(raw, tuple(parts))

    def find(self, tokens: list[Token]) -> list[tuple[int, int]]:
        """Все места в тексте (начало, конец), где встречается это слово/фраза."""
        n = len(self.parts)
        spans = []
        for i in range(len(tokens) - n + 1):
            ok = True
            for part, tok in zip(self.parts, tokens[i:i + n]):
                if part.prefix:
                    if not tok.norm.startswith(part.text):
                        ok = False
                        break
                elif tok.norm != part.text:
                    ok = False
                    break
            if ok:
                spans.append((tokens[i].start, tokens[i + n - 1].end))
        return spans


def clean_words(text: str) -> tuple[list[str], list[str]]:
    """Разбирает ввод пользователя «SOC, pentest, аналитик*».

    Возвращает (хорошие слова, отклонённые слова) — слова уже приведены к нижнему регистру, ё -> е.
    """
    good, bad = [], []
    seen = set()
    for raw in text.replace(";", ",").replace("\n", ",").split(","):
        w = " ".join(norm_word(raw).split())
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


@dataclass
class UserFilter:
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    required: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._compiled = {
            kind: [k for k in (Keyword.parse(w) for w in getattr(self, kind)) if k]
            for kind in KINDS
        }

    def is_empty(self) -> bool:
        return not self._compiled[INCLUDE]


@dataclass
class MatchResult:
    matched: bool
    found: list[str]                      # какие слова из «Искать»/«Обязательно» нашлись
    spans: list[tuple[int, int]]          # где их выделить жирным
    excluded_by: str | None = None


def match(text: str, flt: UserFilter, tokens: list[Token] | None = None) -> MatchResult:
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
