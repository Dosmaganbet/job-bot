@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   Установка бота вакансий
echo ============================================
echo.

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY goto nopython

%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 goto oldpython
echo Найден Python:
%PY% --version

if exist .venv\Scripts\python.exe goto venvok
echo.
echo Создаю виртуальное окружение .venv ...
%PY% -m venv .venv
if errorlevel 1 goto fail
:venvok

echo.
echo Устанавливаю библиотеки, это займёт пару минут...
.venv\Scripts\python -m pip install --upgrade pip --quiet
.venv\Scripts\python -m pip install -r requirements-dev.txt --quiet
if errorlevel 1 goto fail

if exist .env goto envok
copy .env.example .env >nul
echo.
echo Создан файл .env - откройте его в Блокноте и заполните по инструкции из README.md
:envok

echo.
echo Проверяю, что всё работает - запускаю автотесты...
.venv\Scripts\python -m pytest -q
if errorlevel 1 goto fail

echo.
echo ============================================
echo   Готово! Дальше: заполните .env, затем login.bat, затем start.bat
echo ============================================
pause
exit /b 0

:nopython
echo Python не найден.
echo Установите Python 3.11 или новее: https://www.python.org/downloads/
echo При установке поставьте галочку "Add python.exe to PATH".
pause
exit /b 1

:oldpython
echo Нужен Python 3.11 или новее, а установлен:
%PY% --version
echo Скачайте новую версию: https://www.python.org/downloads/
pause
exit /b 1

:fail
echo.
echo Что-то пошло не так - посмотрите сообщения выше.
pause
exit /b 1
