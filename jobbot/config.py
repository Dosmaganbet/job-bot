"""Чтение настроек из файла .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


class ConfigError(Exception):
    """Понятная ошибка о неправильных настройках."""


@dataclass(frozen=True)
class Settings:
    bot_token: str
    api_id: int
    api_hash: str
    admin_id: int
    lookback_days: int = 3
    max_backlog: int = 50
    retention_days: int = 30
    data_dir: Path = ROOT / "data"
    log_dir: Path = ROOT / "logs"
    # ---- AI (необязательно: без ключей бот работает только по словам) ----
    groq_api_key: str = ""
    gemini_api_key: str = ""
    groq_model: str = ""          # пусто — бот сам выберет рабочую модель
    gemini_model: str = ""
    ai_min_score: int = 5         # от 0 до 10: ниже — вакансия не присылается тем, у кого есть профиль
    ai_daily_limit: int = 900     # запросов в день на каждый сервис (запас под бесплатный лимит)
    # ---- почта владельца (необязательно: без неё отклики уходят только в Telegram) ----
    gmail_address: str = ""
    gmail_app_password: str = field(default="", repr=False)      # пароль приложения Google, а не от самой почты
    # ---- доступ ----
    access_mode: str = "invite"   # invite — по приглашениям, open — любой, кто нажал Start
    max_users: int = 300
    # ---- надёжность ----
    healthcheck_url: str = ""     # адрес «пульса» (например, healthchecks.io), пусто — выключено
    backup_days: int = 7          # раз во сколько дней присылать админу копию базы (0 — не присылать)
    # ---- время ----
    tz_offset: int = 5            # часовой пояс пользователей (Астана/Алматы — UTC+5)
    quiet_start: int = 0          # тихие часы: с 00:00 ...
    quiet_end: int = 8            # ... до 08:00 — утром всё приходит пачкой
    digest_hour: int = 9          # во сколько присылать утренний дайджест
    weekly_hour: int = 19         # итоги недели — в воскресенье в это время
    feeds_minutes: int = 30       # как часто проверять сайты (RSS)
    ocr_daily_limit: int = 300    # сколько картинок в день распознавать (AI Gemini)

    @property
    def ai_configured(self) -> bool:
        return bool(self.groq_api_key or self.gemini_api_key)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bot.db"

    @property
    def session_path(self) -> Path:
        # Telethon сам добавит расширение .session
        return self.data_dir / "reader"

    def secrets(self) -> list[str]:
        """Значения, которые нельзя показывать в логах."""
        mail = self.gmail_app_password
        spaced = " ".join(mail[i:i + 4] for i in range(0, len(mail), 4))      # так пароль показывает Google
        return [s for s in (self.bot_token, self.api_hash, self.groq_api_key, self.gemini_api_key,
                            self.healthcheck_url, mail, spaced) if s]


def _int(name: str, default: int | None = None) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        if default is None:
            raise ConfigError(f"В файле .env не заполнено {name}")
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} в файле .env должно быть числом") from None


def _str(name: str) -> str:
    return os.getenv(name, "").strip().strip('"').strip("'")


def _access_mode() -> str:
    mode = _str("ACCESS_MODE").lower() or "invite"
    if mode not in ("invite", "open"):
        raise ConfigError("ACCESS_MODE в файле .env должно быть invite или open")
    return mode


def _path(name: str, default: str) -> Path:
    p = Path(os.getenv(name, "").strip() or default)
    return p if p.is_absolute() else ROOT / p


def load_settings(require_bot: bool = True) -> Settings:
    """Загружает .env. require_bot=False — для login.py, где токен бота не нужен."""
    load_dotenv(ROOT / ".env")
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if require_bot and not bot_token:
        raise ConfigError("В файле .env не заполнено BOT_TOKEN (токен от @BotFather)")
    api_hash = os.getenv("API_HASH", "").strip()
    if not api_hash:
        raise ConfigError("В файле .env не заполнено API_HASH (с сайта my.telegram.org)")
    settings = Settings(
        bot_token=bot_token,
        api_id=_int("API_ID"),
        api_hash=api_hash,
        admin_id=_int("ADMIN_ID") if require_bot else _int("ADMIN_ID", 0),
        lookback_days=max(1, _int("LOOKBACK_DAYS", 3)),
        max_backlog=max(1, _int("MAX_BACKLOG", 50)),
        retention_days=max(1, _int("RETENTION_DAYS", 30)),
        data_dir=_path("DATA_DIR", "data"),
        log_dir=_path("LOG_DIR", "logs"),
        groq_api_key=_str("GROQ_API_KEY"),
        gemini_api_key=_str("GEMINI_API_KEY"),
        groq_model=_str("GROQ_MODEL"),
        gemini_model=_str("GEMINI_MODEL"),
        gmail_address=_str("GMAIL_ADDRESS"),
        gmail_app_password="".join(_str("GMAIL_APP_PASSWORD").split()),
        ai_min_score=min(10, max(0, _int("AI_MIN_SCORE", 5))),
        ai_daily_limit=max(1, _int("AI_DAILY_LIMIT", 900)),
        access_mode=_access_mode(),
        max_users=max(1, _int("MAX_USERS", 300)),
        healthcheck_url=_str("HEALTHCHECK_URL"),
        backup_days=max(0, _int("BACKUP_DAYS", 7)),
        tz_offset=min(14, max(-12, _int("TZ_OFFSET", 5))),
        quiet_start=min(23, max(0, _int("QUIET_START", 0))),
        quiet_end=min(23, max(0, _int("QUIET_END", 8))),
        digest_hour=min(23, max(0, _int("DIGEST_HOUR", 9))),
        weekly_hour=min(23, max(0, _int("WEEKLY_HOUR", 19))),
        feeds_minutes=max(10, _int("FEEDS_MINUTES", 30)),
        ocr_daily_limit=max(0, _int("OCR_DAILY_LIMIT", 300)),
    )
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    return settings
