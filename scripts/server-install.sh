#!/usr/bin/env bash
# Установка и запуск бота на сервере Ubuntu одной командой:
#   bash ~/job-bot/scripts/server-install.sh
# Повторный запуск безопасен: пересобирает и перезапускает бота.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "=== 1/5 Docker ==="
if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sudo sh
fi
sudo usermod -aG docker "${USER:-$(id -un)}" 2>/dev/null || true

echo "=== 2/5 Проверка файлов ==="
if [ ! -f .env ]; then
    echo "Нет файла .env — запустите на ноутбуке deploy-to-server.bat (инструкция: docs/server-oracle.md, шаг 4)"
    exit 1
fi
# .env мог быть сохранён Блокнотом Windows: убираем BOM и символы \r в концах строк
sed -i '1s/^\xEF\xBB\xBF//; s/\r$//' .env
# При обновлении с ноутбука приходит .env.laptop: переносим из него только новые настройки
# (ключи AI, пульс, доступ). Токен бота, API_ID/API_HASH и ADMIN_ID на сервере не меняем.
if [ -f .env.laptop ]; then
    sed -i '1s/^\xEF\xBB\xBF//; s/\r$//' .env.laptop
    python3 scripts/merge_env.py .env .env.laptop
    rm -f .env.laptop
fi
mkdir -p data logs
# Контейнер работает от пользователя с UID 1000 — даём ему доступ к базе, сессии и логам
sudo chown -R 1000:1000 data logs
sudo chmod 600 .env
sudo find data -type f -exec chmod 600 {} +

echo "=== 3/5 Сборка и запуск ==="
# --force-recreate: всегда свежий запуск, чтобы проверка ниже смотрела лог именно этого запуска
sudo docker compose up -d --build --force-recreate

echo "=== 4/5 Состояние ==="
sudo docker compose ps

echo "=== 5/5 Проверяю, что бот подключился к Telegram (до 90 секунд) ==="
bot_ok=""; reader_ok=""
for _ in $(seq 1 45); do
    logs="$(sudo docker compose logs --no-color bot 2>/dev/null || true)"
    grep -q "Бот @.* запущен" <<<"$logs" && bot_ok=1
    grep -q "Читатель вошёл в Telegram" <<<"$logs" && reader_ok=1
    [ -n "$bot_ok" ] && [ -n "$reader_ok" ] && break
    sleep 2
done
echo
if [ -z "$bot_ok" ]; then
    echo "ОШИБКА: бот не подключился к Telegram. Последние строки лога:"
    sudo docker compose logs --no-color --tail 25 bot || true
    exit 3
fi
echo "Бот подключился к Telegram ✅"
if [ -n "$reader_ok" ]; then
    echo "Читатель вошёл в Telegram ✅"
else
    echo "ВНИМАНИЕ: читатель не вошёл в Telegram — бот работает, но вакансии из групп не читаются."
    echo "Войти заново:  cd ~/job-bot && sudo docker compose stop && sudo docker compose run --rm bot python login.py && sudo docker compose start"
fi
echo
echo "Готово. Логи: cd ~/job-bot && sudo docker compose logs -f   (выход: Ctrl+C)"
