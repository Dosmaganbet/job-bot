@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Job Bot - не закрывайте это окно, пока бот нужен
set PYTHONIOENCODING=utf-8
if not exist .venv\Scripts\python.exe goto nosetup

rem Доустановить библиотеки, если после обновления проекта появились новые
.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt
:loop
.venv\Scripts\python main.py
if errorlevel 2 goto config
echo.
echo Бот остановился. Перезапуск через 15 секунд... Чтобы выключить бота - закройте это окно.
timeout /t 15 /nobreak >nul
goto loop

:config
echo.
echo Исправьте файл .env (смотрите сообщение выше) и запустите start.bat снова.
pause
exit /b 2

:nosetup
echo Сначала запустите setup.bat
pause
exit /b 1
