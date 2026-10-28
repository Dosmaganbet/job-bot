"""Логи в файл logs/bot.log с ротацией. Токены и ключи в логах заменяются на ***."""
from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Похоже на токен бота: 123456789:AA... — прячем, даже если его нет в .env
BOT_TOKEN_RE = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")
PHONE_RE = re.compile(r"\+\d[\d\s()-]{9,}\d")


class RedactFilter(logging.Filter):
    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = [s for s in secrets if len(s) >= 6]

    def redact(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "***")
        text = BOT_TOKEN_RE.sub("***", text)
        return PHONE_RE.sub("***", text)

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        clean = self.redact(msg)
        if clean != msg:
            record.msg, record.args = clean, None
        return True


class RedactingFormatter(logging.Formatter):
    """Прячет секреты и в текстах ошибок (traceback)."""

    def __init__(self, fmt: str, redact: RedactFilter):
        super().__init__(fmt)
        self._redact = redact

    def format(self, record: logging.LogRecord) -> str:
        return self._redact.redact(super().format(record))


def setup_logging(log_dir: Path, secrets: list[str], level: int = logging.INFO) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    redact = RedactFilter(secrets)
    fmt = RedactingFormatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", redact)

    file_handler = RotatingFileHandler(log_dir / "bot.log", maxBytes=5 * 1024 * 1024,
                                       backupCount=5, encoding="utf-8")
    console = logging.StreamHandler(sys.stdout)
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    for h in (file_handler, console):
        h.setFormatter(fmt)
        h.addFilter(redact)
        root.addHandler(h)
    # Библиотеки слишком болтливы на уровне INFO
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
