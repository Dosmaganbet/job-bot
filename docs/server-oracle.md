# Перенос бота на бесплатный сервер Oracle Cloud (Always Free, Ubuntu)

На сервере бот работает 24/7, и ноутбук можно выключать. Сначала убедитесь, что бот нормально
работает на ноутбуке.

> ⚠️ Один файл сессии нельзя использовать в двух местах одновременно, иначе Telegram может его
> отключить. **Перед запуском на сервере остановите бота на ноутбуке** и уберите его из автозапуска.

Команды для вашего компьютера выполняются в **PowerShell** на Windows (Пуск → «PowerShell»).
Команды для сервера выполняются после подключения к нему по `ssh`.

---

## 1. Создайте аккаунт Oracle Cloud

1. Зарегистрируйтесь на https://www.oracle.com/cloud/free/ («Start for free»).
2. Понадобится банковская карта для проверки. Ресурсы Always Free бесплатны.
3. **Home Region** потом поменять нельзя: выберите ближайший из доступных.

## 2. Создайте SSH-ключ на ноутбуке

В PowerShell:

```bash
ssh-keygen -t ed25519
```

Нажимайте Enter на все вопросы. Появятся два файла: `C:\Users\ВАШЕ_ИМЯ\.ssh\id_ed25519` (секретный,
никому не отдавать) и `id_ed25519.pub` (публичный, его загружают на сервер).

## 3. Создайте сервер

1. В консоли Oracle: **☰ → Compute → Instances → Create instance**.
2. **Image:** нажмите *Change image* → **Ubuntu** → Canonical Ubuntu 24.04 (или 22.04).
3. **Shape:** *Change shape* → вариант с пометкой **Always Free-eligible**:
   * `VM.Standard.A1.Flex` (Ampere, ARM), например 1 OCPU и 6 GB памяти;
   * или `VM.Standard.E2.1.Micro` (AMD, 1 GB памяти), этого тоже хватит.
   Если пишет «Out of capacity», попробуйте другую форму или повторите позже.
4. **Networking:** оставьте как есть (создастся сеть с публичным IP).
5. **Add SSH keys:** *Upload public key files* → выберите `id_ed25519.pub`.
6. **Create**. Через пару минут статус станет **Running**. Скопируйте **Public IP address**.

Боту не нужны открытые порты: он сам подключается к Telegram. Ничего открывать в файрволе не нужно.

## 4. Подключитесь к серверу

```bash
ssh ubuntu@ВАШ_IP
```

На вопрос «Are you sure you want to continue connecting» ответьте `yes`.

## 5. Установите Docker (на сервере)

```bash
sudo apt update && sudo apt upgrade -y
```

```bash
curl -fsSL https://get.docker.com | sudo sh
```

```bash
sudo usermod -aG docker ubuntu
```

Выйдите (`exit`) и подключитесь снова (`ssh ubuntu@ВАШ_IP`), чтобы права применились. Проверка:

```bash
docker compose version
```

## 6. Скачайте проект на сервер

Репозиторий приватный, поэтому для `git clone` нужен токен GitHub только на чтение:

1. На GitHub: **Settings → Developer settings → Personal access tokens → Fine-grained tokens →
   Generate new token**.
2. Repository access: **Only select repositories** → `job-bot`. Permissions: **Contents → Read-only**.
   Срок действия: например, 30 дней.
3. На сервере:

```bash
git clone https://github.com/Dosmaganbet/job-bot.git ~/job-bot
```

Вместо пароля Git спросит **токен**: вставьте его (при вставке символы не видны).

## 7. Остановите бота на ноутбуке

Закройте окно `start.bat` (или снимите задачу `python.exe` в Диспетчере задач) и уберите ярлык
из автозапуска (`Win + R` → `shell:startup`).

## 8. Перенесите секреты: `.env` и файл сессии

Секреты передаются напрямую с ноутбука на сервер по зашифрованному `scp`.
Не отправляйте их через мессенджеры, почту или GitHub.

В **PowerShell на ноутбуке**:

```bash
ssh ubuntu@ВАШ_IP "mkdir -p ~/job-bot/data ~/job-bot/logs"
```

```bash
scp D:\job-bot\.env ubuntu@ВАШ_IP:~/job-bot/.env
```

```bash
scp D:\job-bot\data\reader.session ubuntu@ВАШ_IP:~/job-bot/data/reader.session
```

Чтобы сохранить пользователей, их фильтры и группы, перенесите и базу. Бот на ноутбуке при этом
должен быть остановлен:

```bash
scp D:\job-bot\data\bot.db ubuntu@ВАШ_IP:~/job-bot/data/bot.db
```

Затем **на сервере** закройте доступ к секретам для других пользователей системы:

```bash
chmod 600 ~/job-bot/.env ~/job-bot/data/*
```

Если файл сессии переносить не хочется, войдите в Telegram прямо на сервере (код придёт в Telegram):

```bash
cd ~/job-bot && docker compose run --rm bot python login.py
```

## 9. Запустите бота

```bash
cd ~/job-bot && docker compose up -d --build
```

Посмотреть логи (выход: `Ctrl+C`, бот при этом продолжит работать):

```bash
docker compose logs -f
```

Бот пришлёт вам «✅ Бот запущен». Он сам перезапускается при сбоях и после перезагрузки сервера
(`restart: unless-stopped`).

## 10. Полезные команды (на сервере, в папке `~/job-bot`)

| Что сделать | Команда |
|---|---|
| Остановить | `docker compose stop` |
| Запустить снова | `docker compose start` |
| Перезапустить | `docker compose restart` |
| Обновить код с GitHub | `git pull && docker compose up -d --build` |
| Логи бота в файле | `tail -n 100 logs/bot.log` |
| Состояние | `docker compose ps` |

## 11. Безопасность и обслуживание

* Раз в месяц обновляйте систему: `sudo apt update && sudo apt upgrade -y`, затем `sudo reboot`.
* Не давайте никому доступ по SSH. Файл `id_ed25519` с ноутбука никому не отправляйте.
* После переноса можно удалить `data\reader.session` с ноутбука (или хранить в надёжном месте),
  чтобы случайно не запустить бота в двух местах.
* Если в Telegram («Настройки → Устройства») вы завершите сеанс «job-bot reader», читатель перестанет
  работать. Тогда повторите вход командой из шага 8.
* Oracle может остановить бесплатный сервер, если он долго почти не нагружен (политика для простаивающих
  Always Free серверов). Если бот пропал, проверьте в консоли, что сервер **Running**, и нажмите
  **Start**. Бот запустится сам и подтянет пропущенное за `LOOKBACK_DAYS` дней.
