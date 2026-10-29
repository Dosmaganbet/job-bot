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
from telethon.errors import (
    FloodWaitError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.tl.types import auth

from jobbot.config import ConfigError, load_settings


def where_code_sent(sent) -> str:
    """Понятное описание, куда Telegram отправил код."""
    t = sent.type
    if isinstance(t, auth.SentCodeTypeApp):
        return ("в приложение Telegram этого аккаунта: чат «Telegram» с синей галочкой "
                "(на ВСЕХ устройствах, где этот аккаунт открыт — телефон, компьютер)")
    if isinstance(t, (auth.SentCodeTypeSms, auth.SentCodeTypeSmsWord, auth.SentCodeTypeSmsPhrase,
                      auth.SentCodeTypeFirebaseSms)):
        return "по SMS на этот номер"
    if isinstance(t, auth.SentCodeTypeEmailCode):
        return f"на электронную почту, привязанную к аккаунту ({t.email_pattern})"
    if isinstance(t, auth.SentCodeTypeSetUpEmailRequired):
        return ("Telegram требует сначала привязать почту к аккаунту. Откройте этот аккаунт на телефоне: "
                "Настройки → Конфиденциальность → Почта для входа, привяжите почту и запустите login.bat заново")
    if isinstance(t, (auth.SentCodeTypeCall, auth.SentCodeTypeFlashCall, auth.SentCodeTypeMissedCall)):
        return "звонком на этот номер (код — последние цифры номера, с которого звонят, или продиктуют)"
    if isinstance(t, auth.SentCodeTypeFragmentSms):
        return "через Fragment (fragment.com) — номер куплен на Fragment"
    return f"способом {type(t).__name__}"


async def login() -> int:
    try:
        settings = load_settings(require_bot=False)
    except ConfigError as e:
        print(f"Ошибка настроек: {e}\nЗаполните API_ID и API_HASH в файле .env")
        return 2
    print("Остановите бота (закройте окно start.bat), если он запущен.\n")
    client = TelegramClient(str(settings.session_path), settings.api_id, settings.api_hash,
                            device_model="job-bot reader")
    await client.connect()
    try:
        if await client.is_user_authorized():
            me = await client.get_me()
            print(f"Вход уже выполнен: {me.first_name or ''} (id {me.id}). Можно запускать start.bat.")
            return 0

        phone = input("Номер телефона в международном формате (например +77011234567): ").strip()
        try:
            sent = await client.send_code_request(phone)
        except PhoneNumberInvalidError:
            print("Неверный номер. Пишите с плюсом и кодом страны: +77011234567")
            return 1
        except FloodWaitError as e:
            print(f"Telegram просит подождать {e.seconds} секунд перед новой попыткой "
                  f"(~{e.seconds // 60 + 1} мин). Подождите и запустите login.bat снова.")
            return 1

        print(f"\nКод отправлен {where_code_sent(sent)}.")
        print("Иногда код приходит на почту, привязанную к аккаунту, — проверьте и её (в том числе «Спам»).")
        print("Если код не пришёл за 2 минуты — нажмите Enter, не вводя ничего: попрошу Telegram отправить "
              "его ещё раз.\n")

        for _ in range(5):
            code = input("Код из Telegram: ").strip().replace(" ", "").replace("-", "")
            if not code:
                try:
                    sent = await client.send_code_request(phone)   # повторная отправка
                    print(f"Отправил ещё раз: {where_code_sent(sent)}.")
                except FloodWaitError as e:
                    print(f"Слишком много попыток, Telegram просит подождать {e.seconds} с.")
                    return 1
                except Exception:
                    print("Другим способом Telegram код не отправляет. Прежний код всё ещё действует — "
                          "проверьте чат «Telegram» и почту (в том числе «Спам»).")
                continue
            try:
                await client.sign_in(phone, code)
                break
            except PhoneCodeInvalidError:
                print("Неверный код, попробуйте ещё раз.")
            except PhoneCodeExpiredError:
                print("Код устарел. Запустите login.bat заново.")
                return 1
            except SessionPasswordNeededError:
                for _ in range(3):
                    pw = getpass.getpass("Пароль двухфакторной защиты (символы не видны при вводе): ")
                    try:
                        await client.sign_in(password=pw)
                        break
                    except Exception:
                        print("Неверный пароль, попробуйте ещё раз.")
                break
        if not await client.is_user_authorized():
            print("Вход не выполнен. Запустите login.bat заново.")
            return 1

        me = await client.get_me()
        print(f"\nГотово! Вход выполнен: {me.first_name or ''} (id {me.id}).")
        print("Файл сессии сохранён в папке data. Теперь запустите start.bat.")
        return 0
    finally:
        await client.disconnect()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(asyncio.run(login()))
