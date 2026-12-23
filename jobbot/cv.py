"""Резюме владельца: два PDF-файла (русское и английское) в папке data/cv на сервере.

Папка data/ не попадает ни в GitHub, ни в образ Docker, ни в копию базы."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path

CV_NAME = "Doskhan_Dosmaganbet_CV.pdf"      # это имя файла видит работодатель
FULL_NAME = {"ru": "Досхан Досмаганбет", "en": "Doskhan Dosmaganbet"}      # в теме письма и в поле «От кого»
FIRST_NAME = {"ru": "Досхан", "en": "Doskhan"}                              # «Меня зовут …»
MAX_BYTES = 10 * 1024 * 1024
LANGS = {"ru": "русское", "en": "английское"}


class BadPdf(Exception):
    """Понятная причина, почему файл не подошёл."""


def check_pdf(data: bytes) -> None:
    """Настоящий PDF целиком: по содержимому, а не по имени файла."""
    if len(data) > MAX_BYTES:
        raise BadPdf("Файл больше 10 МБ. Сохраните резюме в меньшем размере и пришлите снова.")
    if b"%PDF-" not in data[:1024]:
        raise BadPdf("Это не PDF. Сохраните резюме в формате PDF и пришлите снова.")
    tail = data[-2048:]
    if b"%%EOF" not in tail or b"startxref" not in tail:
        raise BadPdf("PDF повреждён или загрузился не до конца. Пришлите его ещё раз.")


class CvStore:
    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def path(self, lang: str) -> Path:
        assert lang in LANGS, lang
        return self.folder / f"{lang}.pdf"

    def has(self, lang: str) -> bool:
        return self.path(lang).is_file()

    def any(self) -> bool:
        return any(self.has(lang) for lang in LANGS)

    def save(self, lang: str, data: bytes) -> None:
        """Сначала пишем рядом, потом заменяем: прежний файл не пропадёт, если место на диске кончится."""
        check_pdf(data)
        self.folder.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            self.folder.chmod(0o700)
        target = self.path(lang)
        tmp = target.with_suffix(".tmp")
        try:
            tmp.write_bytes(data)
            with contextlib.suppress(OSError):
                tmp.chmod(0o600)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)

    def delete(self, lang: str) -> bool:
        had = self.has(lang)
        self.path(lang).unlink(missing_ok=True)
        return had

    def pick(self, vacancy_lang: str) -> tuple[str, bool]:
        """(какое резюме взять, то ли это, что нужно). Пустая строка — нет ни одного."""
        want = "en" if vacancy_lang == "en" else "ru"
        if self.has(want):
            return want, True
        other = "ru" if want == "en" else "en"
        return (other, False) if self.has(other) else ("", False)
