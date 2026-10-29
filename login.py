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
import time
import webbrowser
from pathlib import Path

import qrcode
from qrcode.image.svg import SvgPathImage

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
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


async def ask_password(client: TelegramClient) -> bool:
    """Пароль двухфакторной защиты (облачный пароль), если он включён на аккаунте."""
    print("\nНа аккаунте включён облачный пароль (двухфакторная защита).")
    for _ in range(3):
        pw = getpass.getpass("Пароль двухфакторной защиты (символы не видны при вводе): ")
        try:
            await client.sign_in(password=pw)
            return True
        except PasswordHashInvalidError:
            print("Неверный пароль, попробуйте ещё раз.")
    return False


def show_qr(url: str, svg_path: Path, first: bool) -> None:
    """Рисует QR-код в окне и сохраняет его картинкой (на случай, если в окне он плохо виден)."""
    qr = qrcode.QRCode(border=2)
    qr.add_data(url)
    print()
    qr.print_ascii(invert=True)
    qrcode.make(url, image_factory=SvgPathImage, border=2).save(str(svg_path))
    if first:
        webbrowser.open(svg_path.resolve().as_uri())
        print("Этот же QR-код открыт в браузере. Если он там устарел — обновите страницу (F5).")


async def login_qr(client: TelegramClient, data_dir: Path) -> bool:
    print("""
Вход по QR-коду. Нужен телефон, где открыт аккаунт-читатель (дополнительный):
  1. Откройте Telegram на телефоне в аккаунте-читателе.
  2. Настройки -> Устройства -> «Подключить устройство» (Link Desktop Device).
  3. Наведите камеру на QR-код ниже (или в браузере).
QR-код обновляется каждые ~30 секунд, это нормально — сканируйте последний.""")
    svg_path = data_dir / "login_qr.svg"
    qr = await client.qr_login()
    deadline = time.monotonic() + 300
    first = True
    try:
        while True:
            show_qr(qr.url, svg_path, first)
            first = False
            try:
                await qr.wait()
                return True
            except asyncio.TimeoutError:
                if time.monotonic() > deadline:
                    print("За 5 минут QR-код так и не отсканировали. Запустите login.bat заново.")
                    return False
                await qr.recreate()
            except SessionPasswordNeededError:
                return await ask_password(client)
    finally:
        svg_path.unlink(missing_ok=True)


async def login_code(client: TelegramClient) -> bool:
    phone = input("Номер телефона в международном формате (например +77011234567): ").strip()
    try:
        sent = await client.send_code_request(phone)
    except PhoneNumberInvalidError:
        print("Неверный номер. Пишите с плюсом и кодом страны: +77011234567")
        return False
    except FloodWaitError as e:
        print(f"Telegram просит подождать {e.seconds} секунд перед новой попыткой "
              f"(~{e.seconds // 60 + 1} мин). Подождите и запустите login.bat снова.")
        return False

    print(f"\nКод отправлен {where_code_sent(sent)}.")
    print("Иногда код приходит на почту, привязанную к аккаунту, — проверьте и её (в том числе «Спам»).")
    print("Если код так и не пришёл — закройте окно, запустите login.bat заново и выберите вход по QR-коду.\n")

    for _ in range(5):
        code = input("Код из Telegram: ").strip().replace(" ", "").replace("-", "")
        if not code:
            continue
        try:
            await client.sign_in(phone, code)
            return True
        except PhoneCodeInvalidError:
            print("Неверный код, попробуйте ещё раз.")
        except PhoneCodeExpiredError:
            print("Код устарел. Запустите login.bat заново.")
            return False
        except SessionPasswordNeededError:
            return await ask_password(client)
    return False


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

        print("Как войти в аккаунт-читатель?")
        print("  1 — по QR-коду: отсканировать телефоном (рекомендуется, код не нужен)")
        print("  2 — по коду, который Telegram пришлёт в приложение или на почту")
        choice = input("Введите 1 или 2 и нажмите Enter [1]: ").strip()
        try:
            ok = await (login_code(client) if choice == "2" else login_qr(client, settings.data_dir))
        except FloodWaitError as e:
            print(f"Слишком много попыток, Telegram просит подождать {e.seconds} с "
                  f"(~{e.seconds // 60 + 1} мин). Подождите и запустите login.bat снова.")
            return 1
        if not ok or not await client.is_user_authorized():
            print("\nВход не выполнен. Запустите login.bat заново.")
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
