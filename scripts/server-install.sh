#!/usr/bin/env bash
# Установка и запуск бота на сервере Ubuntu одной командой:
#   bash ~/job-bot/scripts/server-install.sh
# Повторный запуск безопасен: пересобирает и перезапускает бота.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "=== 1/4 Docker ==="
if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sudo sh
fi
sudo usermod -aG docker "${USER:-$(id -un)}" 2>/dev/null || true

echo "=== 2/4 Проверка файлов ==="
if [ ! -f .env ]; then
    echo "Нет файла .env — скопируйте его с ноутбука (инструкция: docs/server-oracle.md, шаг 8)"
    exit 1
fi
# .env мог быть сохранён Блокнотом Windows: убираем BOM и символы \r в концах строк
sed -i '1s/^\xEF\xBB\xBF//; s/\r$//' .env
mkdir -p data logs
# Контейнер работает от пользователя с UID 1000 — даём ему доступ к базе, сессии и логам
sudo chown -R 1000:1000 data logs
sudo chmod 600 .env
sudo find data -type f -exec chmod 600 {} +

echo "=== 3/4 Сборка и запуск ==="
sudo docker compose up -d --build

echo "=== 4/4 Состояние ==="
sudo docker compose ps
if [ ! -f data/reader.session ]; then
    echo
    echo "Нет data/reader.session — читатель не сможет войти. Либо скопируйте файл с ноутбука,"
    echo "либо войдите здесь:  cd ~/job-bot && sudo docker compose run --rm bot python login.py"
fi
echo
echo "Готово. Логи: cd ~/job-bot && sudo docker compose logs -f   (выход: Ctrl+C)"
