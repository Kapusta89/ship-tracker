@echo off
rem Загружает настройки бота (config.json с токеном и ключами) на сервер.
rem Файл не хранится в git, поэтому его надо передать руками один раз,
rem а потом — заново после смены токена или ключей.
chcp 65001 >nul
setlocal
set "HOST=root@72.56.88.77"
set "SRC=%~dp0..\..\ship_tracker\data\config.json"
set "DST=%HOST%:/opt/ship_tracker/ship_tracker/data/config.json"

if not exist "%SRC%" (
    echo Не найден %SRC%
    pause
    exit /b 1
)

echo Загружаю настройки на %HOST% ...
scp "%SRC%" "%DST%"
if errorlevel 1 (
    echo.
    echo Не удалось загрузить. Проверьте, что сервер доступен и пароль/ключ подходят.
    pause
    exit /b 1
)
echo Готово. Перезапустите бота на сервере:
echo     ssh %HOST% "systemctl restart ship-bot"
pause
