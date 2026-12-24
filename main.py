"""Запуск бота.

    python main.py                 — обычный запуск (бот + читатель)
    python main.py --test          — проверка фильтра на примерах из samples/vacancies.txt, без Telegram
    python main.py --test FILE --include "soc, pentest" --exclude "senior" --required "астана*, remote"
"""
import argparse
import asyncio
import logging
import sys

from jobbot.config import ConfigError, load_settings
from jobbot.logs import setup_logging


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Telegram-бот с вакансиями")
    p.add_argument("--test", nargs="?", const="samples/vacancies.txt", metavar="FILE",
                   help="режим теста без Telegram: проверить фильтр на примерах из файла")
    p.add_argument("--include", default="SOC, pentest*, кибербезопасност*, аналитик*")
    p.add_argument("--exclude", default="senior, lead")
    p.add_argument("--required", default="")
    args = p.parse_args()

    if args.test:
        from jobbot.testmode import run_test
        return run_test(args.test, args.include, args.exclude, args.required)

    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"Ошибка настроек: {e}\nОткройте файл .env и заполните его (образец — .env.example).")
        return 2
    setup_logging(settings.log_dir, settings.secrets())
    from jobbot.app import run
    try:
        asyncio.run(run(settings))
    except (KeyboardInterrupt, asyncio.CancelledError):
        logging.getLogger(__name__).info("Остановлено (Ctrl+C или обновление на сервере)")
    except Exception:
        logging.getLogger(__name__).exception("Бот упал с ошибкой — start.bat перезапустит его")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
