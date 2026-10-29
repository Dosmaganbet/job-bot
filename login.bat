@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist .venv\Scripts\python.exe goto nosetup
rem Доустановить библиотеки, если после обновления проекта появились новые
.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt
echo Вход в Telegram для читателя вакансий.
echo Номер, код и пароль вводите ТОЛЬКО здесь. Никому их не сообщайте.
echo.
.venv\Scripts\python login.py
pause
exit /b 0

:nosetup
echo Сначала запустите setup.bat
pause
exit /b 1
