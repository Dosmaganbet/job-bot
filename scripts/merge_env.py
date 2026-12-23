"""Переносит новые настройки из .env ноутбука в .env сервера.

    python3 scripts/merge_env.py .env .env.laptop

* Настройки из списка UPDATABLE берутся с ноутбука, если там они заполнены (ключи AI, пульс, доступ, почта...).
* Остальные (BOT_TOKEN, API_ID, API_HASH, ADMIN_ID...) добавляются, только если на сервере их нет совсем:
  вход в Telegram на сервере не сбивается.
"""
import re
import sys

UPDATABLE = {"GROQ_API_KEY", "GEMINI_API_KEY", "GROQ_MODEL", "GEMINI_MODEL", "AI_MIN_SCORE", "AI_DAILY_LIMIT",
             "ACCESS_MODE", "MAX_USERS", "HEALTHCHECK_URL", "BACKUP_DAYS", "TZ_OFFSET", "QUIET_START", "QUIET_END", "DIGEST_HOUR", "WEEKLY_HOUR", "FEEDS_MINUTES", "OCR_DAILY_LIMIT", "LOOKBACK_DAYS", "MAX_BACKLOG",
             "RETENTION_DAYS", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"}
LINE = re.compile(r"^\s*([A-Z_][A-Z0-9_]*)\s*=\s*(.*?)\s*$")


def parse(path):
    out = {}
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            m = LINE.match(line)
            if m:
                out[m.group(1)] = m.group(2)
    return out


def main(server_path, laptop_path):
    laptop = parse(laptop_path)
    with open(server_path, encoding="utf-8-sig") as f:
        lines = f.read().splitlines()
    have = {}
    for i, line in enumerate(lines):
        m = LINE.match(line)
        if m:
            have[m.group(1)] = (i, m.group(2))
    changed = []
    for key, value in laptop.items():
        if not value:
            continue
        if key in have:
            i, old = have[key]
            if old == value or (key not in UPDATABLE and old):
                continue
            lines[i] = f"{key}={value}"
        else:
            lines.append(f"{key}={value}")
        changed.append(key)
    with open(server_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("Настройки обновлены: " + (", ".join(changed) if changed else "нет новых"))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
