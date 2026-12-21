"""Зарплата в вакансии → тенге в месяц.

Берём числа из разбора AI (salary_min / salary_max / currency / period), а если их нет —
пробуем найти зарплату прямо в тексте («от 250 000 тг», «300-400 тыс», «$1500»).
Курсы валют примерные: зарплата нужна только для фильтра «не ниже X ₸» и средней по рынку.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from statistics import median

# Примерный курс (тенге за единицу валюты), декабрь 2026
RATES = {"KZT": 1.0, "USD": 460.0, "EUR": 530.0, "RUB": 5.8, "GBP": 610.0, "UZS": 0.037, "KGS": 5.3}
# Во сколько раз умножить, чтобы получить месяц
PERIODS = {"month": 1.0, "year": 1 / 12, "week": 4.33, "day": 22.0, "shift": 22.0, "hour": 176.0}

MIN_KZT = 30_000          # меньше — это не месячная зарплата (или ошибка разбора)
MAX_KZT = 30_000_000

_CURRENCY = [
    ("USD", r"\$|usd|долл|dollar"),
    ("EUR", r"€|eur\b|евро"),
    ("RUB", r"₽|rub\b|руб"),
    ("GBP", r"£|gbp"),
    ("KZT", r"₸|тг\b|тнг|тенге|теңге|kzt|tenge"),
]
_PERIOD = [
    ("year", r"в\s*год|/\s*год|годов|per\s*year|a\s*year|/\s*y(?:ea)?r?\b|annual|yearly|\bk/y"),
    ("hour", r"в\s*час|/\s*час|per\s*hour|an\s*hour|/\s*h(?:ou)?r\b|hourly"),
    ("day", r"в\s*день|/\s*день|за\s*день|per\s*day|a\s*day|daily"),
    ("shift", r"за\s*смену|в\s*смену"),
    ("week", r"в\s*неделю|/\s*нед|per\s*week|weekly"),
]
_KEYWORDS = re.compile(r"(зарплат\w*|заработн\w*|з\s*/\s*п|\bзп\b|оклад\w*|доход\w*|оплат\w*|ставк\w*|"
                       r"salary|компенсац\w*|жалақы\w*|вознагражд\w*)", re.I)
_NUMBER = re.compile(r"(\d+(?:[.,]\d+)?)\s*(млн|mln|m\b|тыс\w*|к\b|k\b|тг\.?к)?", re.I)
_MONEYISH = re.compile(r"(\$\s*\d|\d[\d\s.,]*\s*(?:₸|тг\b|тенге|kzt|\$|usd|eur|€|руб|₽|тыс|млн|k\b|к\b))", re.I)


@dataclass
class Salary:
    low: int    # тенге в месяц
    high: int

    @property
    def mid(self) -> int:
        return (self.low + self.high) // 2

    def short(self) -> str:
        if self.low == self.high:
            return f"≈ {fmt_kzt(self.low)}"
        return f"≈ {fmt_kzt(self.low)}–{fmt_kzt(self.high)}"


def fmt_kzt(n: int) -> str:
    """350000 → «350 000 ₸»."""
    return f"{round(n, -3):,}".replace(",", " ") + " ₸"


def to_kzt(amount: float, currency: str = "KZT", period: str = "month") -> int:
    rate = RATES.get((currency or "KZT").upper(), 0)
    mult = PERIODS.get((period or "month").lower(), 1.0)
    return int(amount * rate * mult) if rate else 0


def _clean(text: str) -> str:
    t = text.lower().replace(" ", " ").replace(" ", " ").replace(" ", " ")
    # «350 000» / «350.000» / «350,000» → «350000» (разделитель тысяч)
    for _ in range(2):
        t = re.sub(r"(?<=\d)[ .,](?=\d{3}(?!\d))", "", t)
    return t


def _detect(text: str, table: list[tuple[str, str]], default: str) -> str:
    for name, rx in table:
        if re.search(rx, text, re.I):
            return name
    return default


def parse_salary(text: str) -> Salary | None:
    """Разбирает строку про зарплату: «от 250 000 до 300 000 тг», «300-400 тыс», «$1500/month»."""
    if not text:
        return None
    t = _clean(text)
    nums: list[tuple[float, str]] = []
    for m in _NUMBER.finditer(t):
        try:
            value = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        nums.append((value, (m.group(2) or "").lower()))
    if not nums:
        return None
    currency = _detect(t, _CURRENCY, "KZT")
    period = _detect(t, _PERIOD, "month")
    # множитель «тыс»/«к»/«млн» из последнего числа применяем к предыдущим без него: «250-350 тыс»
    last_mult = next((suf for _, suf in reversed(nums) if suf), "")
    values = []
    for value, suf in nums[:4]:
        suf = suf or (last_mult if value < 1000 else "")
        if suf.startswith(("млн", "mln", "m")):
            value *= 1_000_000
        elif suf.startswith(("тыс", "к", "k", "тг.к")):
            value *= 1000
        values.append(value)
    if currency in ("USD", "EUR", "GBP") and period == "month" and min(values) >= 20_000:
        period = "year"           # «$80 000» в зарубежных вакансиях — это в год
    kzt = [_monthly(v, currency, period) for v in values]
    kzt = [v for v in kzt if MIN_KZT <= v <= MAX_KZT]
    if not kzt:
        return None
    kzt = kzt[:2]
    low, high = min(kzt), max(kzt)
    if "от" in t.split() and len(kzt) == 1 and re.search(r"\bдо\b", t) is None:
        high = low                 # «от 250 000» — знаем только нижнюю границу
    return Salary(low, high)


PLAUSIBLE_KZT = 5_000_000   # больше в месяц — скорее ошибка периода («до 800 000 в месяц» при «35 000 в день»)


def _monthly(amount: float, currency: str, period: str) -> int:
    """В тенге за месяц; если после пересчёта периода выходит нереально много — сумма, видимо, уже месячная."""
    v = to_kzt(amount, currency, period)
    if (period or "month") not in ("month", "year") and v > PLAUSIBLE_KZT:
        return to_kzt(amount, currency, "month")
    return v


def find_salary_text(text: str) -> str:
    """Кусок текста вакансии, где, похоже, написана зарплата."""
    for m in _KEYWORDS.finditer(text):
        window = text[m.end():m.end() + 70].split("\n")[0]
        if re.search(r"\d", window):
            return window
    m = _MONEYISH.search(text)
    if m:
        start = max(0, m.start() - 15)
        return text[start:m.end() + 40].split("\n")[0]
    return ""


def salary_of(info, text: str = "") -> Salary | None:
    """Зарплата вакансии в тенге в месяц: из разбора AI, иначе из текста."""
    if info is not None:
        lo, hi = getattr(info, "salary_min", 0) or 0, getattr(info, "salary_max", 0) or 0
        if lo or hi:
            cur, per = getattr(info, "currency", "") or "KZT", getattr(info, "salary_period", "") or "month"
            vals = [_monthly(v, cur, per) for v in (lo, hi) if v]
            vals = [v for v in vals if MIN_KZT <= v <= MAX_KZT]
            if vals:
                return Salary(min(vals), max(vals))
        if getattr(info, "salary", ""):
            s = parse_salary(info.salary)
            if s:
                return s
    snippet = find_salary_text(text) if text else ""
    return parse_salary(snippet) if snippet else None


def parse_amount(text: str) -> int | None:
    """Ввод пользователя «250000», «250к», «250 тыс», «0» → число тенге (0 — убрать фильтр)."""
    t = _clean(text.strip())
    if re.fullmatch(r"0+|нет|убрать|-", t):
        return 0
    m = _NUMBER.search(t)
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    suf = (m.group(2) or "").lower()
    if suf.startswith(("млн", "mln", "m")):
        value *= 1_000_000
    elif suf.startswith(("тыс", "к", "k")) or value < 1000:
        value *= 1000
    n = int(value)
    return n if MIN_KZT <= n <= MAX_KZT else None


def median_kzt(values: list[int]) -> int:
    return int(median(values)) if values else 0
