@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   SSH-ключ для сервера
echo ============================================
echo.
where ssh-keygen >nul 2>nul
if errorlevel 1 goto nossh

set "KEY=%USERPROFILE%\.ssh\id_ed25519"
if exist "%KEY%.pub" goto haskey
if not exist "%USERPROFILE%\.ssh" mkdir "%USERPROFILE%\.ssh"
echo Создаю новый ключ...
ssh-keygen -q -t ed25519 -N "" -C job-bot -f "%KEY%"
if errorlevel 1 goto fail
:haskey

type "%KEY%.pub" | clip
echo Публичный ключ СКОПИРОВАН в буфер обмена. Вот он:
echo.
type "%KEY%.pub"
echo.
echo Что дальше: при создании сервера в Oracle в разделе "Add SSH keys"
echo выберите "Paste public keys" и вставьте ключ: Ctrl+V.
echo.
echo Этот ключ публичный, его можно вставлять на сайт.
echo Секретная половина лежит в %KEY% - её никому не отправляйте.
pause
exit /b 0

:nossh
echo Не найдена программа ssh-keygen.
echo Откройте: Параметры - Система - Дополнительные компоненты - Добавить компонент - "Клиент OpenSSH".
pause
exit /b 1

:fail
echo Не удалось создать ключ - посмотрите сообщения выше.
pause
exit /b 1
