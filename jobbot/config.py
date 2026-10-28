"""Чтение настроек из файла .env."""
from __future__ import annotations

import os
from dataclasses import dataclass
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

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bot.db"

    @property
    def session_path(self) -> Path:
        # Telethon сам добавит расширение .session
        return self.data_dir / "reader"

    def secrets(self) -> list[str]:
        """Значения, которые нельзя показывать в логах."""
        return [s for s in (self.bot_token, self.api_hash) if s]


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
    )
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    return settings
