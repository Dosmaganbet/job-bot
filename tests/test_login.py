"""Проверка входа по QR-коду на поддельном клиенте (настоящий Telegram не нужен)."""
import asyncio

import login


class FakeQR:
    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.url = "tg://login?token=abc"
        self.recreated = 0

    async def wait(self, timeout=None):
        if self.fail_times:
            self.fail_times -= 1
            raise asyncio.TimeoutError
        return object()

    async def recreate(self):
        self.recreated += 1


class FakeClient:
    def __init__(self, qr):
        self.qr = qr

    async def qr_login(self):
        return self.qr


async def test_qr_login_refreshes_until_scanned(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(login.webbrowser, "open", lambda url: None)
    qr = FakeQR(fail_times=2)
    assert await login.login_qr(FakeClient(qr), tmp_path)
    assert qr.recreated == 2
    assert not (tmp_path / "login_qr.svg").exists()   # картинку с QR убираем после входа
    assert "Подключить устройство" in capsys.readouterr().out
