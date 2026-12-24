@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem Скачивает свежую версию бота с GitHub в эту папку и обновляет сервер.
rem Файл .env, папки data и logs не трогает. Другая ветка: update-from-github.bat имя-ветки
set "BRANCH=%~1"
if not defined BRANCH set "BRANCH=main"
set "TAR=%SystemRoot%\System32\tar.exe"
set "CURL=%SystemRoot%\System32\curl.exe"
set "TMPD=data\update-tmp"
echo ============================================
echo   Обновление бота с GitHub - ветка %BRANCH%
echo ============================================
echo.
if not exist "%TAR%" goto notools
if not exist "%CURL%" goto notools
if not exist .env goto noenv

echo [1/3] Скачиваю...
if not exist data mkdir data
if exist "%TMPD%" rmdir /s /q "%TMPD%"
mkdir "%TMPD%"
set "TRY=0"
:download
set /a TRY+=1
"%CURL%" -fsSL --connect-timeout 20 --max-time 180 -o "%TMPD%\bot.zip" "https://github.com/Dosmaganbet/job-bot/archive/refs/heads/%BRANCH%.zip"
if not errorlevel 1 goto downloaded
if %TRY% GEQ 6 goto nodownload
echo       GitHub не ответил, пробую ещё раз - %TRY% из 5
goto download

:downloaded
"%TAR%" -xf "%TMPD%\bot.zip" -C "%TMPD%"
if errorlevel 1 goto nodownload
set "SRC="
for /d %%D in ("%TMPD%\job-bot-*") do set "SRC=%%D"
if not defined SRC goto nodownload
if not exist "%SRC%\jobbot\app.py" goto nodownload

rem Защита: не ставим поверх новой версии старую
set "OLDV=0"
set "NEWV=0"
if exist VERSION for /f "usebackq" %%V in ("VERSION") do set "OLDV=%%V"
if exist "%SRC%\VERSION" for /f "usebackq" %%V in ("%SRC%\VERSION") do set "NEWV=%%V"
if %NEWV% LSS %OLDV% goto older

echo [2/3] Обновляю файлы в этой папке - версия %NEWV%...
robocopy "%SRC%" "%CD%" /E /XF .env update-from-github.bat /XD data logs .venv /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto nocopy
rmdir /s /q "%TMPD%"

echo [3/3] Обновляю сервер...
echo.
call update-server.bat
exit /b

:older
echo.
echo На GitHub в ветке %BRANCH% версия старее вашей: там %NEWV%, у вас %OLDV%.
echo Ничего не изменено. Чтобы отправить на сервер то, что уже лежит в папке, запустите update-server.bat.
pause
exit /b 1

:notools
echo Нужна Windows 10 1803 или новее: не найдены программы curl и tar.
pause
exit /b 1

:noenv
echo Нет файла .env - запускайте этот файл из папки бота, например D:\job-bot.
pause
exit /b 1

:nodownload
echo.
echo Не получилось скачать. Проверьте интернет и имя ветки, подождите пару минут и запустите ещё раз.
echo Ничего не изменено, бот на сервере работает как раньше.
pause
exit /b 1

:nocopy
echo.
echo Не получилось обновить файлы. Закройте программы, где открыта папка бота, и запустите ещё раз.
pause
exit /b 1
