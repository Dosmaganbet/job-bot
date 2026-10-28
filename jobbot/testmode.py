"""Режим теста без Telegram: прогоняет фильтр по примерам вакансий из текстового файла.

Вакансии в файле разделяются строкой из трёх дефисов: ---
"""
from __future__ import annotations

from pathlib import Path

from .config import ROOT
from .filters import UserFilter, clean_words, match
from .textutil import dedup_key


def load_samples(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    parts = [p.strip() for p in text.replace("\r\n", "\n").split("\n---\n")]
    return [p for p in parts if p]


def run_test(file: str, include: str, exclude: str, required: str) -> int:
    path = Path(file)
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        print(f"Файл не найден: {path}")
        return 1
    flt = UserFilter(clean_words(include)[0], clean_words(exclude)[0], clean_words(required)[0])
    print("Фильтр:")
    print(f"  Искать:      {', '.join(flt.include) or '—'}")
    print(f"  Исключить:   {', '.join(flt.exclude) or '—'}")
    print(f"  Обязательно: {', '.join(flt.required) or '—'}")
    print("=" * 70)

    seen: dict[str, int] = {}
    ok = 0
    for i, text in enumerate(load_samples(path), 1):
        first_line = text.splitlines()[0][:60]
        key = dedup_key(text)
        if key in seen:
            print(f"#{i:<3} ↺ ПОВТОР вакансии #{seen[key]} — второй раз не пришлю | {first_line}")
            continue
        seen[key] = i
        res = match(text, flt)
        if res.matched:
            ok += 1
            print(f"#{i:<3} ✅ ПОДХОДИТ (нашлось: {', '.join(res.found)}) | {first_line}")
        elif res.excluded_by:
            print(f"#{i:<3} 🚫 исключена словом «{res.excluded_by}» | {first_line}")
        else:
            print(f"#{i:<3} ·  не подходит | {first_line}")
    print("=" * 70)
    print(f"Подходит {ok} из {len(seen)} уникальных вакансий")
    return 0
