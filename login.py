"""Первый вход в Telegram для читателя.

Запускайте САМИ в терминале:  login.bat  (или  .venv\\Scripts\\python login.py)
Номер телефона, код из Telegram и пароль двухфакторки вводятся только здесь, в этом окне.
Никому их не отправляйте — ни в чат, ни боту, ни людям.

После входа появится файл data/reader.session — это «ключ» от вашего аккаунта.
Не отправляйте его никому и не заливайте на GitHub.
"""
import asyncio
import getpass
import sys

from telethon import TelegramClient

from jobbot.config import ConfigError, load_settings


async def login() -> int:
    try:
        settings = load_settings(require_bot=False)
    except ConfigError as e:
        print(f"Ошибка настроек: {e}\nЗаполните API_ID и API_HASH в файле .env")
        return 2
    print("Вход в Telegram для читателя вакансий.")
    print("Остановите бота (закройте окно start.bat), если он запущен.\n")
    client = TelegramClient(str(settings.session_path), settings.api_id, settings.api_hash,
                            device_model="job-bot reader")
    await client.start(
        phone=lambda: input("Номер телефона в международном формате (например +77011234567): ").strip(),
        code_callback=lambda: input("Код из Telegram (придёт в приложение Telegram): ").strip(),
        password=lambda: getpass.getpass("Пароль двухфакторной защиты (символы не видны при вводе): "),
    )
    me = await client.get_me()
    await client.disconnect()
    print(f"\nГотово! Вход выполнен: {me.first_name or ''} (id {me.id}).")
    print("Файл сессии сохранён в папке data. Теперь запустите start.bat.")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(asyncio.run(login()))
