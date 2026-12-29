@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist data\server_ip.txt goto noip
set /p IP=<data\server_ip.txt
echo Логи бота на сервере %IP%. Чтобы выйти - Ctrl+C (бот продолжит работать).
echo.
ssh -t -o StrictHostKeyChecking=accept-new ubuntu@%IP% "cd ~/job-bot && sudo docker compose ps && sudo docker compose logs --tail 400 -f"
pause
exit /b 0

:noip
echo Сервер ещё не настроен - сначала запустите deploy-to-server.bat
pause
exit /b 1
