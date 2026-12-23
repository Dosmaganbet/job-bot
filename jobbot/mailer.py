"""Почта владельца: отправка откликов с его Gmail.

Второе и последнее место (первое — messenger.py), где бот пишет от имени владельца. Умеет только отправлять: чтобы читать
письма, нужен другой протокол (IMAP), его здесь нет, поэтому вашу почту бот не читает.

Одна отправка — это два шага:
1. open() — соединение и вход. Письма ещё нет, ошибка здесь безопасна.
2. send() — адрес, текст и файл уходят частями, а в самом конце — «последняя точка»: только по ней Gmail принимает письмо.
До последней точки письмо точно не ушло, что бы ни случилось, и кнопка «Остановить» успевает. После неё остаётся ждать
ответа, и если он не пришёл, неизвестно, ушло ли письмо.

Функции обычные, не асинхронные: outreach.py запускает их в отдельном потоке, и медленная связь не останавливает бота.
Пароль нигде не показывается: ни в логах, ни в ошибках, ни в сообщениях.
"""
from __future__ import annotations

import contextlib
import logging
import re
import smtplib
import socket
import ssl
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime
from pathlib import Path

from .cv import CV_NAME, FULL_NAME
from .formatting import ADDRESS, one_line

log = logging.getLogger(__name__)

HOST = "smtp.gmail.com"
PORTS = ((465, True), (587, False))     # (порт, шифрование сразу). Порт 25 на серверах Oracle закрыт
CONNECT_TIMEOUT, TIMEOUT = 15, 30       # секунд на соединение и на каждый ответ сервера
LAST_TIMEOUT = 120                      # ... и на последний: письмо уже передано, Gmail проверяет вложение на вирусы
CHUNK = 32 * 1024
MYSELF = "[127.0.0.1]"                  # так представляемся серверу: имя вашего компьютера никуда не уходит


class MailStopped(Exception):
    """Gmail не пускает или запретил отправку: останавливаем всю почту. Письмо точно не ушло.
    why: password — не принял вход, limit — дневной лимит Gmail, refused — отказался отправлять."""

    def __init__(self, why: str, answer: str = ""):
        super().__init__(why)
        self.why, self.answer = why, answer


class MailRefused(Exception):
    """Gmail не принял только этот адрес. Письмо точно не ушло."""


class NotSent(Exception):
    """Нет связи или Gmail просит повторить позже. Письмо точно не ушло."""


class Cancelled(Exception):
    """Нажали «Остановить» или бот выключается. Письмо точно не ушло."""


class Unclear(Exception):
    """Письмо передано целиком, но ответа нет: неизвестно, ушло ли оно."""


class Flight:
    """Одна отправка. «Остановить» и «последняя точка» не могут сработать обе: кто первый, тот и решил."""

    def __init__(self):
        self._lock = threading.Lock()
        self._smtp: smtplib.SMTP | None = None
        self.stopped = False
        self.final = False              # последняя точка ушла: письмо у Gmail, останавливать поздно

    def hold(self, smtp: smtplib.SMTP) -> None:
        self._smtp = smtp

    def stop(self) -> bool:
        """Остановить. False — поздно, письмо уже передано целиком."""
        with self._lock:
            if self.final:
                return False
            self.stopped = True
        sock = getattr(self._smtp, "sock", None)
        if sock is not None:            # будим поток, который ждёт ответа сервера (у SSLSocket свой shutdown, он тут мешает)
            with contextlib.suppress(OSError, ValueError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
        return True

    def check(self) -> None:
        if self.stopped:
            raise Cancelled

    def commit(self) -> None:
        with self._lock:
            if self.stopped:
                raise Cancelled
            self.final = True


@dataclass
class Letter:
    to: str
    subject: str
    text: str
    pdf: Path | None
    number: int                         # номер письма: при повторе после обрыва он прежний
    lang: str = "ru"


class Mailer:
    def __init__(self, address: str = "", password: str = "", host: str = HOST, ports=PORTS,
                 context: ssl.SSLContext | None = None):
        self.address = address.strip()
        self._password = "".join(password.split())      # Google показывает пароль с пробелами: «abcd efgh ijkl mnop»
        self.host, self.ports = host, tuple(ports)
        self._context = context
        self._good_port = None          # какой порт сработал в прошлый раз

    # ---------- настройки ----------
    @property
    def problem(self) -> str:
        """Что не так с настройками. Пусто — всё в порядке или почту не подключали."""
        if not self.address and not self._password:
            return ""
        if not self._password:
            return "в файле .env не заполнен GMAIL_APP_PASSWORD"
        if not self.address:
            return "в файле .env не заполнен GMAIL_ADDRESS"
        if not ADDRESS.fullmatch(self.address):
            return "GMAIL_ADDRESS в файле .env записан неправильно"
        if not re.fullmatch(r"[!-~]+", self._password):
            return "в GMAIL_APP_PASSWORD лишние знаки: нужны 16 латинских букв"
        return ""

    @property
    def ready(self) -> bool:
        return bool(self.address and self._password) and not self.problem

    def _clean(self, answer: bytes | str) -> str:
        """Ответ сервера для сообщений и логов: коротко и без пароля, даже если сервер его повторит."""
        text = answer.decode("utf-8", "replace") if isinstance(answer, bytes) else str(answer)
        return one_line(text.replace(self._password, "***") if self._password else text, 200)

    # ---------- шаг 1: соединение и вход ----------
    def _connect(self, port: int, secure: bool) -> smtplib.SMTP:
        context = self._context or ssl.create_default_context()      # проверяет, что это настоящий Gmail
        if secure:
            smtp = smtplib.SMTP_SSL(self.host, port, local_hostname=MYSELF, timeout=CONNECT_TIMEOUT, context=context)
        else:
            smtp = smtplib.SMTP(self.host, port, local_hostname=MYSELF, timeout=CONNECT_TIMEOUT)
            try:
                smtp.starttls(context=context)       # без шифрования — ошибка: пароль открытым текстом не отправляем
            except BaseException:
                smtp.close()
                raise
        smtp.sock.settimeout(TIMEOUT)
        return smtp

    def open(self, flight: Flight) -> smtplib.SMTP:
        """Соединяется и входит. Закрыт один порт — пробует второй. Письма ещё нет."""
        why = ""
        for port, secure in sorted(self.ports, key=lambda p: p != self._good_port):
            flight.check()
            try:
                smtp = self._connect(port, secure)
            except (OSError, smtplib.SMTPException) as e:
                why = type(e).__name__
                log.info("Почта: порт %s не отвечает (%s)", port, why)
                continue
            flight.hold(smtp)
            try:
                flight.check()
                smtp.login(self.address, self._password)
            except Exception as e:
                smtp.close()
                raise self._login_error(e, flight) from None
            self._good_port = (port, secure)
            return smtp
        flight.check()
        raise NotSent(f"нет связи с Gmail ({why})")

    def check(self, flight: Flight) -> None:
        """Проверить соединение и пароль. Ничего не отправляет."""
        self.close(self.open(flight), polite=True)

    def _login_error(self, e: Exception, flight: Flight) -> Exception:
        if flight.stopped or isinstance(e, Cancelled):
            return Cancelled()
        if isinstance(e, smtplib.SMTPResponseException):
            if 500 <= e.smtp_code < 600:
                return MailStopped("password", f"{e.smtp_code} {self._clean(e.smtp_error)}")
            return NotSent(f"Gmail просит повторить позже ({e.smtp_code})")
        return NotSent(type(e).__name__)

    # ---------- шаг 2: само письмо ----------
    def build(self, letter: Letter) -> bytes:
        """Готовое письмо: один получатель, без копий, PDF во вложении."""
        msg = EmailMessage(policy=SMTP)
        msg["From"] = Address(FULL_NAME["en" if letter.lang == "en" else "ru"], addr_spec=self.address)
        msg["To"] = Address(addr_spec=letter.to)
        msg["Subject"] = one_line(letter.subject)
        msg["Date"] = format_datetime(datetime.now(timezone(timedelta(hours=5))))
        msg["Message-ID"] = f"<{letter.number:016x}@{self.address.rsplit('@', 1)[1]}>"
        msg.set_content(letter.text, charset="utf-8", cte="base64")
        if letter.pdf:
            msg.add_attachment(letter.pdf.read_bytes(), maintype="application", subtype="pdf", filename=CV_NAME)
        data = re.sub(rb"(?m)^\.", b"..", msg.as_bytes())        # точка в начале строки для SMTP значит «конец письма»
        return data if data.endswith(b"\r\n") else data + b"\r\n"

    def send(self, smtp: smtplib.SMTP, letter: Letter, flight: Flight) -> None:
        """Отправляет письмо. Закончилась без ошибки — Gmail его принял."""
        done = False
        flight.hold(smtp)               # чтобы «Остановить» могло разбудить поток, пока он ждёт ответа
        try:
            if not ADDRESS.fullmatch(letter.to) or len(letter.to) > 254:
                raise MailRefused("адрес записан неправильно")
            data = self.build(letter)
            flight.check()
            self._expect(smtp.mail(self.address), 250)
            self._expect(smtp.rcpt(letter.to), 250, 251, address=True)
            self._expect(smtp.docmd("DATA"), 354)
            for i in range(0, len(data), CHUNK):
                flight.check()
                smtp.send(data[i:i + CHUNK])
            flight.commit()
            smtp.sock.settimeout(LAST_TIMEOUT)
            smtp.send(b".\r\n")
            self._expect(smtp.getreply(), 250)
            done = True
        except (MailStopped, MailRefused, NotSent, Cancelled) as e:
            raise (Cancelled() if flight.stopped else e) from None
        except Exception as e:
            if flight.final:
                raise Unclear(type(e).__name__) from None
            raise (Cancelled() if flight.stopped else NotSent(type(e).__name__)) from None
        finally:
            self.close(smtp, polite=done)

    def _expect(self, reply: tuple[int, bytes], *good: int, address: bool = False) -> None:
        code, text = reply
        if code in good:
            return
        answer = f"{code} {self._clean(text)}"
        low = answer.lower()
        if "5.4.5" in low or code >= 500 and "limit" in low and "size" not in low:      # не путать с размером письма
            raise MailStopped("limit", answer)
        if code < 500:
            raise NotSent(f"Gmail просит повторить позже ({code})")
        if address and "5.7." not in low:            # 5.7.x — запрет самого Gmail, остальное — плохой адрес
            raise MailRefused("Gmail не принял этот адрес")
        raise MailStopped("refused", answer)

    @staticmethod
    def close(smtp: smtplib.SMTP, polite: bool = False) -> None:
        with contextlib.suppress(Exception):
            if polite:
                smtp.sock.settimeout(5)
                smtp.quit()
        with contextlib.suppress(Exception):
            smtp.close()
