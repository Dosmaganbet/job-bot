"""Оформление: обычное и новогоднее 🎄.

Новогодний режим включается сам с 10 декабря по 14 января (Старый Новый год). Каждый человек может
включить или выключить его для себя в «⚙️ Настройки», админ — задать правило для всех.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date

AUTO, ON, OFF = "auto", "on", "off"
SEASON_START = (12, 10)
SEASON_END = (1, 14)

# Эффекты Telegram на весь экран (работают в личных чатах)
EFFECT_PARTY = "5046509860389126442"     # 🎉 конфетти
EFFECT_FIRE = "5104841245755180586"      # 🔥


def in_season(d: date) -> bool:
    return (d.month, d.day) >= SEASON_START or (d.month, d.day) <= SEASON_END


def next_year(d: date) -> int:
    """Какой год встречаем (после 1 января — уже наступивший)."""
    return d.year + 1 if d.month > 6 else d.year


def days_left(d: date) -> int:
    """Дней до 1 января; 0 — Новый год уже наступил (первая половина года)."""
    return (date(d.year + 1, 1, 1) - d).days if d.month > 6 else 0


def day_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


@dataclass(frozen=True)
class Theme:
    ny: bool = False
    today: date | None = None

    @property
    def score_icon(self) -> str:
        return "🎄" if self.ny else "🎯"

    @property
    def garland(self) -> str:
        return "❄️ ✨ 🎄 ✨ ❄️ ✨ 🎄 ✨ ❄️\n" if self.ny else ""

    def bar(self, score: int) -> str:
        """9 → «▰▰▰▰▰▰▰▰▰▱» (в новогоднем режиме — звёзды)."""
        score = max(0, min(10, score))
        full, empty = ("★", "☆") if self.ny else ("▰", "▱")
        return full * score + empty * (10 - score)

    def countdown(self) -> str:
        """«До Нового года 9 дней» / «С Новым 2027 годом!» — строка для главного экрана."""
        if not self.ny or self.today is None:
            return ""
        n = days_left(self.today)
        if n == 1:
            return "🎆 Новый год уже завтра!"
        if n:
            return f"🎄 До Нового года {n} {day_word(n)}"
        return f"🎆 С Новым {next_year(self.today)} годом!"


PLAIN = Theme()


def resolve(user_choice: str, default: str, today: date) -> Theme:
    """Выбор человека важнее общего правила; «авто» — по календарю."""
    choice = user_choice if user_choice in (ON, OFF) else default
    ny = choice == ON or (choice != OFF and in_season(today))
    return Theme(ny, today)


def pick(items: tuple, *seed) -> object:
    """«Случайный», но постоянный выбор: одному человеку в один день — одно и то же."""
    h = hashlib.sha1(":".join(str(s) for s in seed).encode()).digest()
    return items[int.from_bytes(h[:4], "big") % len(items)]
