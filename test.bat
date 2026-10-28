@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist .venv\Scripts\python.exe goto nosetup
echo === Автотесты ===
.venv\Scripts\python -m pytest -q
echo.
echo === Проверка фильтра на примерах из samples\vacancies.txt ===
.venv\Scripts\python main.py --test
pause
exit /b 0

:nosetup
echo Сначала запустите setup.bat
pause
exit /b 1
