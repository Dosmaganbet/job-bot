@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Обновляю бота на сервере. Это займёт 2-5 минут, ничего нажимать не нужно...
echo.
call deploy-to-server.bat < nul > data\last-deploy.log 2>&1
type data\last-deploy.log
echo.
echo ==========================================
echo Готово. Если выше есть строка "Бот подключился к Telegram" - всё обновилось.
echo Окно можно закрыть.
pause >nul
