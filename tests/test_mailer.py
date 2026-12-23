"""Отправка писем: настоящий код почты с поддельным сервером Gmail. Настоящих писем никто не получает."""
import logging
import os
import shutil
import smtplib
import ssl
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from jobbot import mailer as M
from jobbot.config import ROOT, Settings, load_settings
from jobbot.cv import CV_NAME
from jobbot.logs import setup_logging

from .fake_gmail import ADDRESS, PASSWORD, FakeGmail

PDF = b"%PDF-1.7\n" + bytes(range(256)) * 40 + b"\n.\n..\r\n.\r\nstartxref\n10\n%%EOF\n"
HR = "hr@kaspi.kz"


@pytest.fixture
def gmail():
    g = FakeGmail()
    yield g
    g.close()


@pytest.fixture
def pdf(tmp_path):
    p = tmp_path / "ru.pdf"
    p.write_bytes(PDF)
    return p


@pytest.fixture
def big_pdf(tmp_path):
    """Больше, чем помещается в сетевой буфер: видно, что передача прервалась посередине."""
    p = tmp_path / "big.pdf"
    p.write_bytes(b"%PDF" + b"x" * 9_000_000)
    return p


def post(gmail, letter, password=None, flight=None):
    m, flight = gmail.mailer(password), flight or M.Flight()
    m.send(m.open(flight), letter, flight)


def letter(pdf=None, **kw):
    return M.Letter(**({"to": HR, "subject": "Отклик на вакансию: SOC-аналитик, Досхан Досмаганбет", "text": "Здравствуйте!\n.точка\n..две",
                        "pdf": pdf, "number": 0xABC} | kw))


# ---------- само письмо ----------
def test_letter_as_the_employer_sees_it(gmail, pdf):
    post(gmail, letter(pdf))
    [got] = gmail.inbox
    assert got.to == HR and got.sender == ADDRESS and got.subject == "Отклик на вакансию: SOC-аналитик, Досхан Досмаганбет"
    assert got.text == "Здравствуйте!\n.точка\n..две"                     # точка в начале строки не теряется
    assert got.files == [(CV_NAME, PDF)]                                  # файл дошёл байт в байт
    assert str(got.msg["From"]) == f"Досхан Досмаганбет <{ADDRESS}>" and "0000000000000abc@gmail.com" in got.msg["Message-ID"]
    assert max(len(line) for line in got.raw.split(b"\r\n")) < 998 and got.raw.isascii()
    assert "127.0.0.1" in gmail.hello                                     # имя сервера владельца никуда не уходит


def test_english_sender_and_letter_without_file(gmail):
    post(gmail, letter(lang="en"))
    assert str(gmail.inbox[0].msg["From"]) == f"Doskhan Dosmaganbet <{ADDRESS}>" and not gmail.inbox[0].files


def test_big_file(gmail, big_pdf):
    post(gmail, letter(big_pdf))
    assert len(gmail.inbox[0].files[0][1]) == 9_000_004


@pytest.mark.parametrize("subject", ["SOC\r\nBcc: evil@x.kz", "SOC\nTo: evil@x.kz", "SOC\r\n\r\nчужой текст", "SOC\x00\x0b\x0c\x85\u2028Cc: evil@x.kz"])
def test_subject_cannot_add_recipients(gmail, subject):
    post(gmail, letter(subject=f"Отклик: {subject}, Досхан"))
    [got] = gmail.inbox
    assert got.to == HR and got.subject.startswith("Отклик: SOC ") and "\n" not in got.subject
    assert got.text.startswith("Здравствуйте!")


@pytest.mark.parametrize("to", ["hr@x.kz, evil@x.kz", "hr@x.kz evil@x.kz", "hr@x.kz\r\nBcc: evil@x.kz", "HR <hr@x.kz>", "hr@x.kz>\r\nRCPT TO:<evil@x.kz",
                                "hr@x", "", "@hr", "hr@x.kz;evil@x.kz", "почта@x.kz", "a" * 250 + "@x.kz"])
def test_bad_address_is_refused_before_sending(gmail, to):
    with pytest.raises(M.MailRefused):
        post(gmail, letter(to=to))
    assert not gmail.inbox


# ---------- пароль ----------
def test_wrong_password_stops_mail_and_is_never_shown(gmail, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    secret = "zyxwvutsrqponmlk"
    monkeypatch.setattr("tests.fake_gmail.BAD_LOGIN", (535, f"5.7.8 not accepted: {secret}"))        # сервер повторил пароль
    with pytest.raises(M.MailStopped) as e:
        post(gmail, letter(), password=secret)
    assert e.value.why == "password" and "535" in e.value.answer and not gmail.inbox
    seen = [caplog.text, str(e.value), repr(e.value), e.value.answer, repr(e.value.__dict__), repr(gmail.mailer(secret))]
    assert not any(secret in x for x in seen)
    assert secret not in "".join(gmail.wire)                              # по проводу он идёт не как есть (и внутри шифрования)


def test_google_shows_password_with_spaces(gmail):
    post(gmail, letter(), password="abcd efgh\u00a0ijkl mnop ")
    assert len(gmail.inbox) == 1


@pytest.mark.parametrize("address, password, why", [
    ("", "", ""), (ADDRESS, PASSWORD, ""), (ADDRESS, "", "GMAIL_APP_PASSWORD"), ("", PASSWORD, "GMAIL_ADDRESS"),
    ("owner", PASSWORD, "неправильно"), ("a@b.kz, c@d.kz", PASSWORD, "неправильно"), (ADDRESS, "пароль", "16 латинских")])
def test_settings_problem_is_explained(address, password, why):
    m = M.Mailer(address, password)
    assert (why in m.problem) if why else m.problem == ""
    assert m.ready is (address == ADDRESS and password == PASSWORD)
    assert "пароль" not in m.problem


def test_password_is_hidden_in_settings_and_logs(tmp_path, monkeypatch, capsys):
    for key, value in {"BOT_TOKEN": "42:T", "API_ID": "1", "API_HASH": "hash", "ADMIN_ID": "1", "GMAIL_ADDRESS": ADDRESS,
                       "GMAIL_APP_PASSWORD": '"abcd efgh ijkl mnop"', "DATA_DIR": str(tmp_path), "LOG_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(key, value)
    s = load_settings()
    assert s.gmail_app_password == PASSWORD and PASSWORD not in repr(s) and PASSWORD not in str(s)
    root = logging.getLogger()
    old, level = root.handlers[:], root.level
    try:
        setup_logging(tmp_path, s.secrets())
        logging.getLogger("x").warning("пароль %s или abcd efgh ijkl mnop", PASSWORD)
        try:
            raise ValueError(PASSWORD)
        except ValueError:
            logging.getLogger("x").exception("сбой")
        for h in root.handlers:
            h.flush()
    finally:
        for h in root.handlers:
            h.close()
        root.handlers[:], root.level = old, level
    text = (tmp_path / "bot.log").read_text(encoding="utf-8") + "".join(capsys.readouterr())
    assert "сбой" in text and PASSWORD not in text and "abcd efgh" not in text


def test_bot_starts_without_mail_settings(monkeypatch, tmp_path):
    for key in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    for key, value in {"BOT_TOKEN": "42:T", "API_ID": "1", "API_HASH": "hash", "ADMIN_ID": "1", "DATA_DIR": str(tmp_path),
                       "LOG_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(key, value)
    s = load_settings()
    assert s.gmail_address == "" and not M.Mailer(s.gmail_address, s.gmail_app_password).ready
    assert Settings("t", 1, "h", 1).gmail_app_password == ""


def test_merge_env_brings_mail_to_the_server(tmp_path):
    """Обновление с ноутбука переносит почту на сервер, меняет исправленный пароль и не печатает его."""
    server, laptop = tmp_path / ".env", tmp_path / ".env.laptop"
    server.write_text("BOT_TOKEN=server\nGMAIL_APP_PASSWORD=old\n", encoding="utf-8")
    laptop.write_text("BOT_TOKEN=laptop\nGMAIL_ADDRESS=me@gmail.com\nGMAIL_APP_PASSWORD=abcd efgh ijkl mnop\n", encoding="utf-8")
    out = subprocess.run([sys.executable, str(ROOT / "scripts/merge_env.py"), str(server), str(laptop)], capture_output=True,
                         encoding="utf-8", env=os.environ | {"PYTHONUTF8": "1"}, check=True)
    text = server.read_text(encoding="utf-8")
    assert "GMAIL_ADDRESS=me@gmail.com" in text and "GMAIL_APP_PASSWORD=abcd efgh ijkl mnop" in text and "BOT_TOKEN=server" in text
    assert "GMAIL_APP_PASSWORD" in out.stdout and "abcd" not in out.stdout + out.stderr
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "\nGMAIL_ADDRESS=\n" in example and "\nGMAIL_APP_PASSWORD=\n" in example


# ---------- обрывы и отказы ----------
@pytest.mark.parametrize("stage", ["connect", "login", "mail", "rcpt", "data", "body"])
def test_break_before_the_last_dot_means_not_sent(gmail, big_pdf, stage):
    gmail.fail[stage] = ["drop", "drop"]
    with pytest.raises(M.NotSent):
        post(gmail, letter(big_pdf))
    assert not gmail.inbox


@pytest.mark.parametrize("stage, arrived", [("dot", 0), ("reply", 1)])
def test_break_after_the_last_dot_means_unknown(gmail, pdf, stage, arrived):
    """Со стороны бота эти случаи неразличимы: в одном письмо не дошло, в другом дошло."""
    gmail.fail[stage] = ["drop"]
    with pytest.raises(M.Unclear):
        post(gmail, letter(pdf))
    assert len(gmail.inbox) == arrived


def test_slow_answer_after_the_last_dot(gmail, pdf):
    """Gmail проверяет вложение на вирусы и отвечает не сразу: это не обрыв, спрашивать владельца незачем."""
    m, flight = gmail.mailer(), M.Flight()
    smtp = m.open(flight)
    smtp.sock.settimeout(0.3)                                             # на обычный ответ ждём недолго
    gmail.hold["dot"] = threading.Event()
    threading.Timer(1, gmail.hold["dot"].set).start()
    m.send(smtp, letter(pdf), flight)
    assert len(gmail.inbox) == 1


@pytest.mark.parametrize("stage, answer, error, why", [
    ("login", (534, "5.7.9 Application-specific password required"), M.MailStopped, "password"),
    ("login", (454, "4.7.0 Too many login attempts, please try again later"), M.NotSent, ""),
    ("mail", (550, "5.4.5 Daily user sending limit exceeded"), M.MailStopped, "limit"),
    ("dot", (550, "5.4.5 Daily user sending limit exceeded"), M.MailStopped, "limit"),
    ("rcpt", (550, "5.1.1 The email account that you tried to reach does not exist"), M.MailRefused, ""),
    ("rcpt", (553, "5.1.3 The recipient address is not a valid RFC-5321 address"), M.MailRefused, ""),
    ("rcpt", (550, "5.7.1 Relaying denied"), M.MailStopped, "refused"),
    ("dot", (552, "5.7.0 This message was blocked because its content presents a potential security issue"), M.MailStopped, "refused"),
    ("data", (421, "4.7.0 Try again later, closing connection"), M.NotSent, ""),
    ("dot", (451, "4.3.0 Mail server temporarily rejected message"), M.NotSent, "")])
def test_gmail_answers_are_understood(gmail, stage, answer, error, why):
    gmail.fail[stage] = [answer, answer]
    with pytest.raises(error) as e:
        post(gmail, letter())
    assert getattr(e.value, "why", "") == why and not gmail.inbox


def test_second_port_is_tried_and_remembered(gmail):
    m, real, tried = gmail.mailer(), gmail.mailer()._connect, []

    def connect(port, secure):
        tried.append((port, secure))
        if port == 465:
            raise TimeoutError
        return real(port, secure)
    m._connect = connect
    for _ in range(2):
        flight = M.Flight()
        m.send(m.open(flight), letter(), flight)
    assert tried == [(465, True), (587, False), (587, False)] and len(gmail.inbox) == 2
    m._connect = lambda *a: (_ for _ in ()).throw(ConnectionRefusedError())
    with pytest.raises(M.NotSent, match="нет связи"):
        m.open(M.Flight())


# ---------- «Остановить» ----------
@pytest.mark.parametrize("stage", ["login", "mail", "rcpt", "data", "body"])
def test_stop_works_until_the_last_dot(gmail, big_pdf, stage):
    """Нажали «Остановить», пока письмо передаётся: поток просыпается сразу, письмо не уходит."""
    gmail.hold[stage] = threading.Event()
    flight, result = M.Flight(), []

    def run():
        try:
            post(gmail, letter(big_pdf), flight=flight)
        except Exception as e:
            result.append(type(e))
    t = threading.Thread(target=run)
    t.start()
    assert gmail.reached[stage].wait(5)
    assert flight.stop() is True
    t.join(3)                                                             # сервер всё ещё молчит, а поток уже свободен
    assert not t.is_alive() and result == [M.Cancelled]
    gmail.hold[stage].set()
    assert not gmail.inbox


def test_stop_after_the_last_dot_is_too_late(gmail):
    gmail.hold["reply"] = threading.Event()
    flight = M.Flight()
    t = threading.Thread(target=post, args=(gmail, letter()), kwargs={"flight": flight})
    t.start()
    assert gmail.reached["reply"].wait(5)
    assert flight.stop() is False and flight.final                        # честный ответ: письмо уже у Gmail
    gmail.hold["reply"].set()
    t.join(5)
    assert len(gmail.inbox) == 1


def test_stop_before_start():
    flight = M.Flight()
    flight.stop()
    m = M.Mailer(ADDRESS, PASSWORD)
    m._connect = lambda *a: pytest.fail("соединяться уже нельзя")
    with pytest.raises(M.Cancelled):
        m.open(flight)
    with pytest.raises(M.Cancelled):
        flight.commit()


# ---------- шифрование ----------
@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("нет программы openssl")
    d: Path = tmp_path_factory.mktemp("cert")
    done = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost", "-addext",
                           "subjectAltName=DNS:localhost", "-keyout", str(d / "key.pem"), "-out", str(d / "cert.pem")], capture_output=True)
    if done.returncode:
        pytest.skip("openssl не создал сертификат")
    return d


def server_context(d):
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    c.load_cert_chain(d / "cert.pem", d / "key.pem")
    return c


def test_encryption_is_required_and_checked(certificate, pdf):
    """Порт 587: сначала шифрование, потом пароль. Чужой сертификат или сервер без шифрования — пароль не отправляем."""
    g = FakeGmail(tls=server_context(certificate))
    try:
        trusted = ssl.create_default_context(cafile=str(certificate / "cert.pem"))
        ok = M.Mailer(ADDRESS, PASSWORD, host="localhost", ports=[(g.port, False)], context=trusted)
        flight = M.Flight()
        ok.send(ok.open(flight), letter(pdf), flight)
        assert g.inbox[0].files == [(CV_NAME, PDF)] and g.tries == 1
        with pytest.raises(M.NotSent, match="SSLCertVerificationError"):  # сертификат никем не подтверждён: это не Gmail
            M.Mailer(ADDRESS, PASSWORD, host="localhost", ports=[(g.port, False)]).open(M.Flight())
        g.tls = None                                                      # сервер «забыл» про шифрование
        with pytest.raises(M.NotSent, match="SMTPNotSupportedError"):
            M.Mailer(ADDRESS, PASSWORD, host="localhost", ports=[(g.port, False)], context=trusted).open(M.Flight())
        assert g.tries == 1                                               # пароль видели только один раз
    finally:
        g.close()


def test_encryption_from_the_first_byte(certificate):
    """Порт 465: шифрование сразу."""
    g = FakeGmail()
    g._server.socket = server_context(certificate).wrap_socket(g._server.socket, server_side=True)
    try:
        trusted = ssl.create_default_context(cafile=str(certificate / "cert.pem"))
        m, flight = M.Mailer(ADDRESS, PASSWORD, host="localhost", ports=[(g.port, True)], context=trusted), M.Flight()
        m.send(m.open(flight), letter(), flight)
        m.check(M.Flight())
        assert len(g.inbox) == 1 and g.logins == 2
        flight = M.Flight()
        smtp = m.open(flight)
        assert isinstance(smtp, smtplib.SMTP_SSL)
        g.hold["mail"] = threading.Event()
        t = threading.Thread(target=lambda: pytest.raises(M.Cancelled, m.send, smtp, letter(), flight))
        t.start()
        assert g.reached["mail"].wait(5) and flight.stop()                # «Остановить» будит и зашифрованное соединение
        t.join(3)
        assert not t.is_alive() and len(g.inbox) == 1
    finally:
        g.close()


def test_real_settings_point_to_gmail_and_not_to_port_25():
    m = M.Mailer(ADDRESS, PASSWORD)
    assert m.host == "smtp.gmail.com" and {p for p, _ in m.ports} == {465, 587}
    text = (ROOT / "jobbot/mailer.py").read_text(encoding="utf-8")
    assert "imaplib" not in text and "poplib" not in text                 # читать почту бот не умеет
