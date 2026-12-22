@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Обновляю бота на сервере. Это займёт 2-5 минут, ничего нажимать не нужно...
echo.
if not exist data mkdir data
call deploy-to-server.bat < nul > data\last-deploy.log 2>&1
set "ERR=%errorlevel%"
type data\last-deploy.log
echo.
echo ==========================================
if "%ERR%"=="0" echo Готово, бот обновлён и работает на сервере.
if not "%ERR%"=="0" echo НЕ ПОЛУЧИЛОСЬ. Сделайте скриншот этого окна и пришлите его.
echo Окно можно закрыть.
pause >nul
