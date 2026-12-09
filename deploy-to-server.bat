@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   Перенос / обновление бота на сервере
echo ============================================
echo.
where ssh >nul 2>nul
if errorlevel 1 goto nossh
set "TAR=%SystemRoot%\System32\tar.exe"
if not exist "%TAR%" goto notar
if not exist .env goto noenv
if not exist "%USERPROFILE%\.ssh\id_ed25519" goto nokey

set "IP="
if exist data\server_ip.txt set /p IP=<data\server_ip.txt
if defined IP echo Сервер из прошлого раза: %IP%  - нажмите Enter, чтобы использовать его.
set "NEWIP="
set /p "NEWIP=IP-адрес сервера: "
if defined NEWIP set "IP=%NEWIP%"
if not defined IP goto noip
set "IP=%IP: =%"
set "HOST=ubuntu@%IP%"
set "SSHOPT=-o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 -o ServerAliveInterval=30"

echo.
echo [1/5] Проверяю подключение к серверу...
ssh %SSHOPT% %HOST% "echo ok" >nul
if errorlevel 1 goto noconnect
if not exist data mkdir data
>data\server_ip.txt echo %IP%

echo [2/5] Есть ли уже бот на сервере?
set "MODE=first"
ssh %SSHOPT% %HOST% "test -f ~/job-bot/.env"
if not errorlevel 1 set "MODE=update"
if "%MODE%"=="update" echo Бот уже есть на сервере - обновляю код. База, фильтры и вход в Telegram на сервере не трогаю.
if "%MODE%"=="update" echo Новые настройки из .env (ключи AI, пульс, доступ) тоже перенесу, токен и вход - нет.
if "%MODE%"=="first" echo Первый перенос - отправлю код, .env, базу и вход в Telegram.

if "%MODE%"=="first" if not exist data\reader.session echo ВНИМАНИЕ: нет data\reader.session - на сервере нужно будет войти заново.

echo [3/5] Останавливаю бота на ноутбуке, если он запущен...
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop-laptop-bot.ps1
timeout /t 3 /nobreak >nul

echo [4/5] Упаковываю и отправляю...
set "ARCH=job-bot-upload.tgz"
if exist "%ARCH%" del "%ARCH%"
if "%MODE%"=="first" "%TAR%" -czf "%ARCH%" --exclude=.venv --exclude=logs --exclude=__pycache__ --exclude=.pytest_cache --exclude=.git --exclude=server_ip.txt --exclude=MOVED_TO_SERVER --exclude=job-bot-upload.tgz .
if "%MODE%"=="update" "%TAR%" -czf "%ARCH%" --exclude=.venv --exclude=logs --exclude=__pycache__ --exclude=.pytest_cache --exclude=.git --exclude=data --exclude=.env --exclude=job-bot-upload.tgz .
if errorlevel 1 goto fail
scp %SSHOPT% "%ARCH%" %HOST%:job-bot.tgz
set "ERR=%errorlevel%"
del "%ARCH%"
if not "%ERR%"=="0" goto fail
if "%MODE%"=="update" scp %SSHOPT% .env %HOST%:job-bot.env.laptop
if errorlevel 1 goto fail

echo [5/5] Устанавливаю и запускаю на сервере - первый раз это 3-10 минут...
ssh %SSHOPT% %HOST% "mkdir -p ~/job-bot && tar --warning=no-unknown-keyword -xzf ~/job-bot.tgz -C ~/job-bot && rm ~/job-bot.tgz && (test -f ~/job-bot.env.laptop && mv ~/job-bot.env.laptop ~/job-bot/.env.laptop || true) && sed -i 's/\r$//' ~/job-bot/scripts/server-install.sh && bash ~/job-bot/scripts/server-install.sh"
set "ERR=%errorlevel%"
if not "%ERR%"=="0" if not "%ERR%"=="3" goto fail

rem Защита: чтобы бот случайно не запустился сразу в двух местах
>data\MOVED_TO_SERVER echo Бот перенесён на сервер %IP%. Удалите этот файл, только если снова хотите запускать бота на ноутбуке.
if "%ERR%"=="3" goto notelegram

echo.
echo ============================================
echo   Готово! Бот работает на сервере %IP%.
echo   Через минуту он пришлёт вам "Бот запущен".
echo   Ноутбук теперь можно выключать.
echo   Логи сервера: server-logs.bat
echo ============================================
echo Если добавляли start.bat в автозапуск - уберите ярлык: Win+R, shell:startup
pause
exit /b 0

:notelegram
echo.
echo Бот установлен на сервер, но пока не подключился к Telegram - смотрите строки выше.
echo Сделайте скриншот этого окна и пришлите его. Сервер будет пробовать подключиться сам.
pause
exit /b 1

:nossh
echo Не найдена программа ssh.
echo Откройте: Параметры - Система - Дополнительные компоненты - Добавить компонент - "Клиент OpenSSH".
pause
exit /b 1

:notar
echo Не найдена программа tar - нужна Windows 10 1803 или новее.
pause
exit /b 1

:noenv
echo Нет файла .env - сначала настройте бота на ноутбуке по README.md.
pause
exit /b 1

:nokey
echo Нет SSH-ключа. Сначала запустите server-key.bat и вставьте ключ при создании сервера в Oracle.
pause
exit /b 1

:noip
echo IP-адрес не введён.
pause
exit /b 1

:noconnect
echo.
echo Не удалось подключиться к ubuntu@%IP%. Проверьте:
echo  - IP-адрес: Oracle - Compute - Instances - ваш сервер - "Public IP address";
echo  - сервер в состоянии Running и создан минуту-две назад - он может ещё загружаться;
echo  - при создании сервера был вставлен ключ из server-key.bat.
pause
exit /b 1

:fail
echo.
echo Что-то пошло не так - сделайте скриншот этого окна и пришлите его.
pause
exit /b 1
