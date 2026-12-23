"""Поддельный smtp.gmail.com на этом же компьютере. Говорит на настоящем языке почты (SMTP), но никуда ничего не отправляет.

Тесты гоняют через него настоящий код jobbot/mailer.py: вход, адреса, передачу письма частями, отказы и обрывы связи
в любой момент. Этапы одного письма по порядку: connect, login, mail, rcpt, data, body, dot, reply.
dot — «последняя точка» получена, но письмо ещё не принято; reply — письмо принято, а ответ об этом не дошёл."""
from __future__ import annotations

import base64
import contextlib
import email
import email.policy
import re
import smtplib
import socketserver
import threading
from collections import defaultdict
from dataclasses import dataclass

from jobbot.mailer import Mailer

ADDRESS, PASSWORD = "owner@gmail.com", "abcdefghijklmnop"
STAGES = ("connect", "login", "mail", "rcpt", "data", "body", "dot", "reply")
BAD_LOGIN = (535, "5.7.8 Username and Password not accepted. For more information, go to https://support.google.com/mail/?p=BadCredentials")


@dataclass
class Mail:
    sender: str
    rcpts: list[str]
    raw: bytes

    @property
    def msg(self):
        return email.message_from_bytes(self.raw, policy=email.policy.default)

    @property
    def to(self) -> str:
        """Кому письмо ушло на самом деле. Ровно один получатель, и в письме написан он же."""
        [rcpt] = self.rcpts
        assert self.msg["To"] == rcpt and self.msg["Cc"] is None and self.msg["Bcc"] is None, dict(self.msg.items())
        return rcpt

    @property
    def subject(self) -> str:
        return self.msg["Subject"]

    @property
    def text(self) -> str:
        return self.msg.get_body(("plain",)).get_content().replace("\r\n", "\n").strip()

    @property
    def files(self) -> list[tuple[str, bytes]]:
        return [(p.get_filename(), p.get_content()) for p in self.msg.iter_attachments()]


class _Drop(Exception):
    """Порвать связь."""


class _Session(socketserver.StreamRequestHandler):
    def handle(self):
        with contextlib.suppress(_Drop, OSError, ValueError):
            self.talk()

    def say(self, code: int, text: str) -> None:
        self.wfile.write(f"{code} {text}\r\n".encode())

    def talk(self) -> None:
        g: FakeGmail = self.server.gmail
        if not g.at(self, "connect"):
            return
        self.say(220, "smtp.gmail.com ESMTP fake")
        sender, rcpts, logged = "", [], False
        while line := self.rfile.readline():
            cmd = line.decode("ascii").strip()
            word = cmd.split(" ")[0].upper()
            if word in ("EHLO", "HELO"):
                g.hello = cmd
                self.wfile.write(b"250-smtp.gmail.com at your service\r\n250-SIZE 35882577\r\n" +
                                 (b"250-STARTTLS\r\n" if g.tls and not getattr(self, "secure", False) else b"") +
                                 b"250-AUTH LOGIN PLAIN XOAUTH2\r\n250 8BITMIME\r\n")
            elif word == "STARTTLS" and g.tls:
                self.say(220, "Ready to start TLS")
                self.request = g.tls.wrap_socket(self.request, server_side=True)
                self.rfile, self.wfile, self.secure = self.request.makefile("rb"), self.request.makefile("wb", 0), True
            elif word == "AUTH":
                g.tries += 1
                g.wire.append(cmd)
                if not g.at(self, "login"):
                    continue
                data = base64.b64decode(cmd.split(" ")[2]).decode().split("\0") if cmd.count(" ") == 2 else []
                if cmd.upper().startswith("AUTH PLAIN") and data[-2:] == [g.address, g.password]:
                    logged = True
                    g.logins += 1
                    self.say(235, "2.7.0 Accepted")
                else:
                    self.say(*BAD_LOGIN)
            elif word == "MAIL":
                sender = re.search(r"<(.*)>", cmd).group(1)
                if not logged:
                    self.say(530, "5.7.0 Authentication Required")
                elif g.at(self, "mail"):
                    self.say(250, "2.1.0 OK")
            elif word == "RCPT":
                if g.at(self, "rcpt"):
                    rcpts.append(re.search(r"<(.*)>", cmd).group(1))
                    self.say(250, "2.1.5 OK")
            elif word == "DATA":
                if g.at(self, "data"):
                    self.say(354, "Go ahead")
                    raw = self.body(g)
                    if g.at(self, "dot"):
                        g.accept(Mail(sender, list(rcpts), raw))
                        if g.at(self, "reply"):
                            self.say(250, "2.0.0 OK")
            elif word == "QUIT":
                self.say(221, "2.0.0 closing connection")
                return
            else:
                self.say(502, "5.5.1 Unrecognized command")

    def body(self, g: "FakeGmail") -> bytes:
        out, first = [], True
        while line := self.rfile.readline():
            if first:
                first = False
                if not g.at(self, "body"):
                    raise _Drop
            if line == b".\r\n":
                return b"".join(out)
            out.append(line[1:] if line.startswith(b".") else line)
        raise _Drop                         # связь оборвалась раньше последней точки: письмо не принимаем


class FakeGmail:
    def __init__(self, address: str = ADDRESS, password: str = PASSWORD, tls=None):
        self.address, self.password, self.tls = address, password, tls
        self.inbox: list[Mail] = []         # письма, которые сервер принял
        self.tries = self.logins = 0
        self.wire: list[str] = []           # команды входа, как их видно по проводу
        self.hello = ""
        self.fail: dict[str, list] = defaultdict(list)       # этап -> "drop" (порвать связь) или (код, текст)
        self.hold: dict[str, threading.Event] = {}           # этап -> ждать, пока тест не отпустит
        self.reached: dict[str, threading.Event] = defaultdict(threading.Event)
        self.on_accept = None
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Session)
        self._server.daemon_threads = True
        self._server.gmail = self
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def at(self, session: _Session, stage: str) -> bool:
        """Дошли до этапа. False — ответили отказом, дальше по этому этапу не идём."""
        self.reached[stage].set()
        if stage in self.hold:
            self.hold[stage].wait(10)
        if not self.fail[stage]:
            return True
        what = self.fail[stage].pop(0)
        if what == "drop":
            raise _Drop
        session.say(*what)
        return False

    def accept(self, mail: Mail) -> None:
        self.inbox.append(mail)
        if self.on_accept:
            self.on_accept(mail)

    def mailer(self, password: str | None = None) -> Mailer:
        """Настоящий Mailer, который вместо Gmail соединяется с этим сервером."""
        m = Mailer(self.address, self.password if password is None else password)
        m._connect = lambda port, secure: smtplib.SMTP("127.0.0.1", self.port, local_hostname="[127.0.0.1]", timeout=5)
        return m

    def close(self) -> None:
        for e in self.hold.values():
            e.set()
        self._server.shutdown()
        self._server.server_close()
