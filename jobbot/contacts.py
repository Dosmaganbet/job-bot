"""Куда откликаться на вакансию: на почту, в Telegram или показать владельцу, чтобы он откликнулся сам.

Адрес или @имя берутся, только если автор вакансии буквально написал их в тексте. AI лишь подсказывает, какой из контактов
нужен для отклика: придумать новый он не может."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .db import StoredMessage
from .formatting import find_contact, good_url
from .reply import asks_subject, asks_telegram, mail_addresses, original, picture, telegram_names

if TYPE_CHECKING:
    from .ai import Analysis

SPECIAL_SUBJECT = "в вакансии просят особую тему письма"
MANY_MAILS = "похоже на подборку вакансий: в сообщении адреса разных компаний, проверьте, какой относится к этой"
ON_PICTURE = "контакт только на картинке: сверьте его с картинкой, AI мог ошибиться"
_NOT_FOR_CV = re.compile(r"реклам|сотруднич|поддержк|жалоб|подписк|партнёр|партнер|\bпресс|support|advert|press\b|partnership", re.I)


@dataclass(frozen=True)
class Target:
    kind: str            # telegram / email — бот может отправить сам; phone / link / picture — только показать
    contact: str         # @имя без @ или почта, в нижнем регистре; телефон, ссылка
    manual: str = ""     # почему отправить должен владелец, хотя контакт подходящий


def reply_mail(text: str, info: "Analysis | None") -> str:
    """Почта для отклика из текста автора вакансии. Пусто — её нет или она указана для другого."""
    mails = mail_addresses(text)
    if not mails or info is None:
        return ""
    for said in (info.email or "", info.contact):
        for m in re.split(r"[\s,;|]+", said.lower()):
            if m.strip("<>().") in mails:
                return m.strip("<>().")
    if info.email is not None or len(mails) != 1:       # AI спросили про почту, и он её не назвал
        return ""
    [only] = mails                                      # разбор из прошлой версии: про почту тогда не спрашивали
    line = next(x for x in text.splitlines() if only in x.lower())
    return "" if _NOT_FOR_CV.search(line) else only


def subject_wanted(text: str, info: "Analysis | None") -> str:
    """Какую особую тему письма просят указать. Пусто — не просят."""
    said = (info.mail_subject if info else "").strip(" «»\"“”")
    return asks_subject(text) or (said if said and said.lower() in text.lower() else "")


def target_of(m: StoredMessage, info: "Analysis | None", mail_on: bool = False) -> Target | None:
    """Один контакт для отклика. Есть и почта, и Telegram — почта: так меньше риск, что Telegram ограничит аккаунт.
    Исключения: почта не подключена или в вакансии просят писать именно в Telegram."""
    text = original(m.text)
    c = find_contact(info.contact if info else "")
    names, mail = telegram_names(text), reply_mail(text, info)
    name = c.value.lower() if c and c.kind == "telegram" and c.value.lower() in names else ""
    if mail:
        only_telegram = bool(info and info.telegram_only) or asks_telegram(text)
        if only_telegram and not name and len(names) == 1:
            [name] = names
        if not name or mail_on and not only_telegram:
            wanted = subject_wanted(text, info)
            companies = {m.split("@")[1] for m in mail_addresses(text)}
            return Target("email", mail, f"{SPECIAL_SUBJECT}: «{wanted}»" if wanted else MANY_MAILS if len(companies) > 2 else "")
    if name:
        return Target("telegram", name)
    if c is None:
        return Target("link", m.url) if m.url and good_url(m.url) else None
    if c.kind in ("phone", "link"):
        return Target(c.kind, c.value)
    if c.kind == "email" and c.value.lower() in text.lower():
        return Target("email", c.value.lower(), "адрес записан в тексте необычно, проверьте его")
    # AI назвал @имя или почту, но автор вакансии их не писал: это прочитано с картинки или выдумано
    seen = picture(m.text)
    if c.value.lower() in (telegram_names(seen) if c.kind == "telegram" else mail_addresses(seen)):
        return Target("picture", c.label, ON_PICTURE)
    return None
