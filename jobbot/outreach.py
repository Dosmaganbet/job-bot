"""Отклики от имени владельца: кого выбрать, что написать, когда и куда отправить.

Три пути к отправке, очередь одна:
* пачка — раз в день бот готовит отклики, владелец нажимает «🚀 Отправить все»;
* карточка — кнопка «🚀 Откликнуться» под любой вакансией;
* автомат (по умолчанию выключен) — новая вакансия с высокой оценкой проверяется, как только вышла (notice), и отклик
  уходит сразу, через 5 или через 30 минут: так выбрал владелец. Вышла ночью — уйдёт утром, лучшие первыми.

Куда: на почту (mailer.py) или в Telegram (messenger.py), всегда в одно место, его выбирает contacts.py. Лимиты и сбои
у почты и Telegram отдельные, остальные правила общие. Куда бот писать не умеет, владелец откликается сам: текст готов.

Статусы в базе: draft (черновик) → approved (одобрен) → sending (отправляется) → sent (отправлен);
error (не вышло) и cancelled (отменён) — конец. «Отправляется» записывается ДО отправки. Если бот упал
или связь пропала в эту секунду, отклик так и остаётся в «отправляется», а бот спрашивает владельца, ушёл ли он.
Сам он второй раз не отправит никогда.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import secrets
import time
import zlib
from dataclasses import asdict, dataclass, fields, replace
from html import escape

from .ai import AIUnavailable, Analysis
from .bot.keyboards import BLUE, GREEN, RED, btn, markup, url_btn
from .contacts import SPECIAL_SUBJECT, Target, target_of
from .cv import CV_NAME, FIRST_NAME, LANGS, CvStore
from .db import APPLICATION_STATUSES, Application, StoredMessage, User
from .formatting import brief, one_line
from .mailer import Cancelled, Flight, Letter, Mailer, MailRefused, MailStopped, NotSent, Unclear
from .messenger import IS_BOT, IS_CHANNEL, Busy, Messenger, Person, Refused, Restricted
from .reply import (
    alike,
    job_title,
    language,
    mail_addresses,
    mail_subject,
    names_job,
    original,
    plain_dashes,
    problem,
    sentences,
    style,
    telegram_names,
    tidy,
    utf16,
    with_cv_phrase,
)
from .sender import Outgoing
from .service import VacancyService, plural

log = logging.getLogger(__name__)

WINDOWS = {"10-19": (10, 19), "9-21": (9, 21)}      # в какие часы отправляем (по Астане)
PAUSE = (120, 300)                  # случайная пауза между сообщениями в Telegram, секунд
LIMIT_DEFAULT, LIMIT_MAX = 5, 10    # откликов в Telegram в день: пачка, автомат и карточки вместе
MAIL_DEFAULT, MAIL_MAX = 10, 20     # писем в день, лимит отдельный
PACK_SCORE = 8                      # с какой оценки брать в пачку
AUTO_SCORES = (7, 8, 9)              # ... и в автомат: выбирает владелец
DELAYS = {0: "сразу", 5: "через 5 минут", 30: "через 30 минут"}      # автомат: когда отправлять после находки
SENDABLE = ("telegram", "email")    # куда бот умеет писать сам
PACK_MAX = 10                       # больше откликов в одном сообщении не показываем
MAX_AGE_DAYS = 3                    # вакансии старше не берём
WAIT_DAYS = 7                       # одобренный отклик, который ждал дольше (например, сервер стоял), уже не отправляем
CONTACT_DAYS = 60                   # одному человеку или на один адрес — не чаще
AUTO_EVERY = 10 * 60                # полный поиск автомата; о новой вакансии он узнаёт сразу, не дожидаясь поиска
AI_RETRY = 2 * 60                   # AI был занят — автомат пробует снова
RATE_MAX, RATE_TRIES = 8, 3         # сколько вакансий дооценить за раз, если AI не отвечал, когда они вышли
PACK_LAST_HOUR = 22                 # позже пачку не присылаем, если бот был выключен
PACK_RETRY = 10 * 60                # AI перегружен — пробуем собрать пачку снова
HAND_MAX = 5                        # сколько откликов «почта, телефон, сайт» готовить за раз
ANALYZE_MAX = 12                    # сколько вакансий разобрать через AI ради контакта
CHECK_TIMEOUT, SEND_TIMEOUT = 150, 240       # короткие FloodWait (до 2 минут) Telethon пережидает сам
MAIL_TIMEOUT = 240                  # сколько ждать одно письмо вместе с файлом
NET_RETRY, NET_TRIES = 300, 3       # нет связи до отправки: повторить через 5 минут, всего 3 раза
AUTO_TRIES = 36                     # ... автомату некому вернуть отклик, поэтому он пробует три часа
WARM_UP = 60                        # после запуска сначала разбираем нажатые кнопки (вдруг там «Отмена»)
TICK = 15
RETELL, LOST_MAX = 300, 30          # не дошло сообщение владельцу — повторяем раз в 5 минут, помним последние 30

SENTENCES_MAX = 5                   # просим 3–4 предложения, ещё одно — приветствие
NAME_MAX = 40                       # сколько знаков имени показать в пометке «ТЕСТ»

UNSURE = "unsure"
LIMITED = "Telegram ограничил аккаунт"
MAIL_WHY = {"password": "Gmail не принял пароль", "limit": "Gmail не даёт отправить больше писем сегодня",
            "refused": "Gmail отказался отправлять письма"}
KEY, PACK_DAY, LATE_DAY, MAIL_KNOWN = "outreach", "outreach_pack_day", "outreach_late_day", "outreach_mail"
HOME, PROBE = "n:otk:home", "n:otk:mail:test"
ALARM_EVERY = 6 * 3600              # об одинаковых сбоях — не чаще


@dataclass
class Options:
    """Настройки раздела. Хранятся в базе одной строкой. В .env — только адрес и пароль почты."""
    test: bool = True               # тестовый режим: всё уходит владельцу, в «Избранное» и на его же почту
    auto: bool = False
    delay: int = 30                 # автомат: через сколько минут отправлять (0 — сразу)
    auto_score: int = 9             # автомат: с какой оценки
    hours: str = "10-19"            # в какие часы отправлять
    limit: int = LIMIT_DEFAULT      # Telegram: сообщений в день
    mail_limit: int = MAIL_DEFAULT  # почта: писем в день (0 — почту не использовать)
    hour: int = 18                  # во сколько присылать пачку
    stop: str = ""                  # почему всё остановлено; пусто — работает
    mail_stop: str = ""             # почему остановлена только почта (ключ MAIL_WHY); пусто — работает
    next_at: int = 0                # не раньше этого времени следующее сообщение в Telegram (пауза)
    wait_until: int = 0             # Telegram просил подождать до этого времени


class Stopped(Exception):
    """Нажали «⛔️ Остановить» во время работы с Telegram."""


class NoText(Exception):
    """AI не смог написать годный текст."""


@dataclass
class Found:
    m: StoredMessage
    kind: str
    contact: str
    score: int | None
    title: str
    manual: str = ""


def contact_label(a: Application | Found | Target) -> str:
    return f"@{a.contact}" if a.kind == "telegram" else a.contact


class Outreach:
    def __init__(self, service: VacancyService, messenger: Messenger, cv: CvStore, rnd: random.Random | None = None,
                 mailer: Mailer | None = None):
        self.service = service
        service.outreach = self         # чтобы сервис сообщал о новых вакансиях и знал, где рисовать «🚀 Откликнуться»
        self.db = service.db
        self.owner = service.admin_id
        self.messenger = messenger
        self.cv = cv
        self.mailer = mailer or Mailer()              # без настроек в .env почта просто выключена
        self.mail_checked = False                     # Gmail уже принимал пароль после запуска
        self.probing = False                          # пробное письмо отправляется прямо сейчас
        self.rnd = rnd or random.SystemRandom()
        self.opt = Options()
        self._flights: set[asyncio.Task] = set()      # запросы к Telegram, которые идут прямо сейчас
        self._letters: set[Flight] = set()            # ... и письма
        self._wake = asyncio.Event()                  # вышла новая вакансия — не ждать следующей проверки
        self._pack_lock = asyncio.Lock()
        self._auto_at = 0
        self._mail_at = 0
        self._rated: dict[str, int] = {}              # сколько раз AI не смог оценить вакансию
        self._no_text: dict[str, int] = {}            # ... и написать на неё отклик
        self._hand_day = ("", 0)                      # сколько вакансий «откликнуться самому» автомат уже показал сегодня
        self._pack_at = 0
        self._alarm_at = -float(ALARM_EVERY)
        self._lost: list[tuple[int, str, object]] = []      # сообщения владельцу, которые не дошли: (когда повторить, …)

    # ---------- настройки ----------
    async def load(self) -> None:
        """Испорченное значение заменяется безопасным: тестовый режим, автомат выключен. Запуску бота это не мешает."""
        try:
            saved = json.loads(await self.db.kv_get(KEY, "{}"))
        except ValueError:
            saved = None
        if not isinstance(saved, dict):
            log.error("Настройки откликов не прочитались — беру безопасные: тестовый режим, автомат выключен")
            saved = {}
        self.opt = Options(**{f.name: saved[f.name] for f in fields(Options)
                              if f.name in saved and type(saved[f.name]) is type(f.default)})
        o = self.opt
        o.limit, o.mail_limit = max(1, min(LIMIT_MAX, o.limit)), max(0, min(MAIL_MAX, o.mail_limit))
        o.hour = o.hour if 0 <= o.hour <= 23 else Options.hour
        o.delay = o.delay if o.delay in DELAYS else Options.delay
        o.auto_score = o.auto_score if o.auto_score in AUTO_SCORES else Options.auto_score
        o.hours = o.hours if o.hours in WINDOWS else Options.hours

    async def set(self, **values) -> None:
        for k, v in values.items():
            assert k in Options.__dataclass_fields__, k
            setattr(self.opt, k, v)
        await self.db.kv_set(KEY, json.dumps(asdict(self.opt), ensure_ascii=False))

    async def set_hour(self, hour: int) -> None:
        await self.set(hour=hour)
        if self.service.local_hour() >= hour:        # сегодняшнее время уже прошло — начнём с завтра
            await self.db.kv_set(PACK_DAY, self.service.local_day())

    # ---------- время и лимиты ----------
    def now(self) -> int:
        return int(self.service.clock())

    def day_start(self) -> int:
        shift = self.service.tz_offset * 3600
        return (self.now() + shift) // 86400 * 86400 - shift

    @property
    def window(self) -> tuple[int, int]:
        return WINDOWS[self.opt.hours]

    def work_time(self, delay: int = 0) -> bool:
        """Можно ли отправлять сейчас и будет ли можно через delay минут."""
        start, end = self.window
        minute = (self.now() + self.service.tz_offset * 3600) % 86400 // 60
        return start * 60 <= minute and minute + delay < end * 60

    async def used_today(self, kind: str = "telegram") -> int:
        return await self.db.count_attempts(self.owner, self.day_start(), self.opt.test, kind)

    def limit_of(self, kind: str) -> int:
        return self.opt.mail_limit if kind == "email" else self.opt.limit

    async def room(self, kind: str) -> int:
        """Сколько откликов ещё можно добавить сегодня с учётом тех, что уже ждут отправки."""
        waiting = sum(a.kind == kind for a in await self.db.applications(self.owner, "approved"))
        return self.limit_of(kind) - await self.used_today(kind) - waiting

    def clock_text(self, at: int) -> str:
        return time.strftime("%H:%M", time.gmtime(at + self.service.tz_offset * 3600))

    async def eta(self, kind: str = "telegram") -> str:
        """Когда уйдут одобренные отклики — простыми словами."""
        start, end = self.window
        mail = kind == "email"
        if mail and not self.mail_on:
            return "Письма уйдут, когда почта снова заработает."
        if not mail and not self.messenger.ready:
            return "Уйдут, как только восстановится связь с вашим аккаунтом Telegram."
        if not self.cv.any():
            return "Уйдут, когда загрузите резюме: «⚙️ Настройки» → «📎 Моё резюме»."
        if await self.used_today(kind) >= self.limit_of(kind):
            return f"На сегодня лимит {'писем ' if mail else ''}({self.limit_of(kind)}) исчерпан: продолжу завтра с {start}:00."
        if not self.work_time():
            day = "сегодня" if self.service.local_hour() < start else "завтра"
            return f"Отправляю только с {start}:00 до {end}:00: начну {day} в {start}:00."
        if mail:
            return "Письмо уйдёт в течение минуты."
        if self.opt.wait_until > self.now():
            return f"Telegram просил подождать: продолжу в {self.clock_text(self.opt.wait_until)}."
        return "Первый уйдёт через несколько минут, между откликами пауза 2–5 минут."

    def account_lines(self) -> list[str]:
        """С какого аккаунта уходят отклики и тот ли это аккаунт."""
        who = self.messenger.me
        if not self.messenger.ready:
            return [f"❗️ Нет связи с вашим аккаунтом Telegram: {escape(self.messenger.reader.status)}"]
        if not who:
            return []
        name = f"@{who.username}" if who.username else (who.first_name or "без имени")
        return [f"👤 Пишу с аккаунта {escape(name)}"] + (
            ["⚠️ Это не тот аккаунт, с которого вы управляете ботом: отклики и «Избранное» будут в нём"]
            if who.id != self.owner else [])

    # ---------- почта: включена ли ----------
    @property
    def mail_on(self) -> bool:
        """Почта подключена и работает: такие отклики бот отправляет сам."""
        return self.mailer.ready and not self.opt.mail_stop and self.opt.mail_limit > 0

    def mail_line(self) -> str:
        """Состояние почты одной строкой."""
        if self.mailer.problem:
            return f"❗️ Почта не подключена: {escape(self.mailer.problem)}"
        if not self.mailer.ready:
            return "✉️ Почта: не подключена, пишу только в Telegram"
        if self.opt.mail_stop:
            return f"⛔️ Почта остановлена: {escape(MAIL_WHY.get(self.opt.mail_stop, self.opt.mail_stop))}"
        if not self.opt.mail_limit:
            return "✉️ Почта: выключена вами (лимит 0)"
        return f"✉️ Почта: подключена, {escape(self.mailer.address)}" + ("" if self.mail_checked else " (ещё не проверена)")

    def mail_off(self) -> str:
        """Почему письма сейчас не уходят. Пусто — уходят."""
        if self.mail_on:
            return ""
        return "почта не подключена" if not self.mailer.ready else "почта остановлена" if self.opt.mail_stop else "почта выключена"

    def direct(self, a: Application | Found | Target) -> bool:
        """Бот может отправить этот отклик сам. Остальные — «📇 Откликнуться самому»."""
        return not a.manual and (a.kind == "telegram" or a.kind == "email" and self.mail_on)

    def can_send(self, m: StoredMessage, info: Analysis | None) -> bool:
        """Рисовать ли под вакансией «🚀 Откликнуться»."""
        target = self.contact_of(m, info)
        return target is not None and self.direct(target)

    # ---------- чего не хватает ----------
    async def user(self) -> User | None:
        return await self.db.get_user(self.owner)

    def missing(self, user: User | None) -> list[tuple[str, tuple[str, str] | None]]:
        """Без чего отклики невозможны: (что сделать, кнопка)."""
        out = []
        if not self.service.ai_on:
            out.append(("AI не подключён, тексты писать некому", None))
        if not (user and user.about):
            out.append(("Заполните «Обо мне»: из него я беру факты для отклика", ("🙋 Заполнить «Обо мне»", "n:about:edit")))
        if not self.cv.any():
            out.append(("Загрузите резюме в PDF", ("📎 Загрузить резюме", "n:cv:home")))
        return out

    # ---------- поиск вакансий ----------
    async def recent(self) -> list[StoredMessage]:
        """Подходящие владельцу по словам и городу вакансии за последние 3 дня, сначала свежие."""
        flt = await self.db.get_filter(self.owner)
        return await self.service.matching(flt, days=MAX_AGE_DAYS, skip=await self.db.disliked_hashes(self.owner))

    async def find(self, min_score: int, deep: bool, analyze: bool = False,
                   msgs: list[StoredMessage] | None = None) -> list[Found]:
        """Вакансии, на которые стоит откликнуться: лучшие — первыми.
        deep=True — можно спросить AI об оценке и контакте, analyze=True — только о контакте уже оценённых,
        без них — только то, что уже разобрано."""
        user = await self.user()
        if user is None or user.paused or not self.service.ai_on:
            return []
        service, db = self.service, self.db
        msgs = await self.recent() if msgs is None else msgs
        if deep:
            await service.batch_scores(user, msgs[::-1])
        applied = await db.applied_messages(self.owner)
        skip = {m.text_hash for m in applied} | {(m.chat_id, m.message_id) for m in applied}
        skip |= await db.decided_vacancies(self.owner, self.opt.test)
        busy = await self.busy_contacts()
        budget, out = ANALYZE_MAX if deep or analyze else 0, []
        for m in msgs:
            if m.text_hash in skip or (m.chat_id, m.message_id) in skip or m.date < self.now() - MAX_AGE_DAYS * 86400:
                continue
            info = await service.cached_info(m, user)
            score = info.scores.get(self.owner, (None, ""))[0] if info else None
            if score is None or score < min_score:
                continue
            if await db.get_ai(m.text_hash) is None:              # оценка есть, а контакта ещё нет
                if budget <= 0:
                    continue
                budget -= 1
                info = await service.ai_info(m, {user.id: user})
                if await db.get_ai(m.text_hash) is None:
                    continue
            if info.scam or not service.passes_ai(user, info) or not service.passes_salary(user, info, m.text):
                continue
            got = self.contact_of(m, info)
            if got and not (got.kind in SENDABLE and got.contact in busy):
                out.append(Found(m, got.kind, got.contact, score, brief(m, info).title, got.manual))
        out.sort(key=lambda f: (f.score, f.m.date), reverse=True)
        seen, unique = set(), []
        for f in out:                                             # две вакансии одного человека — берём лучшую
            if f.kind not in SENDABLE or f.contact not in seen:
                seen.add(f.contact)
                unique.append(f)
        return unique

    async def rate_missed(self, user: User, msgs: list[StoredMessage]) -> None:
        """AI не отвечал, когда вакансия вышла: оцениваем её сейчас, иначе автомат о ней не узнает."""
        budget = RATE_MAX
        for m in msgs:
            if budget <= 0:
                return
            if self._rated.get(m.text_hash, 0) >= RATE_TRIES or await self.db.get_scores(m.text_hash, {user.id: user}):
                continue
            if not self.service.ai.available():
                self._auto_at = min(self._auto_at, self.now() + AI_RETRY)
                return
            budget -= 1
            self._rated[m.text_hash] = self._rated.get(m.text_hash, 0) + 1
            await self.service.ai_info(m, {user.id: user})

    def contact_of(self, m: StoredMessage, info: Analysis | None) -> Target | None:
        """Куда откликаться: на почту, в Telegram или никуда самому (см. contacts.py)."""
        return target_of(m, info, self.mail_on)

    async def busy_contacts(self) -> set[str]:
        """Кому сейчас писать нельзя: писали за последние 60 дней (бот или вы сами) или отклик уже готовится."""
        since = self.now() - CONTACT_DAYS * 86400
        names: set[str] = set()
        for m in await self.db.applied_messages(self.owner, since):
            names |= telegram_names(m.text) | mail_addresses(m.text)
        for a in await self.db.applications(self.owner, *APPLICATION_STATUSES):
            active = a.status in ("draft", "approved")
            wrote = a.status in ("sending", "sent") and a.sent_at >= since and (self.opt.test or not a.test)
            if a.kind in SENDABLE and (active or wrote or a.maybe_at >= since):
                names.add(a.contact)
        return names

    # ---------- текст ----------
    async def write(self, user: User, m: StoredMessage, title: str = "", again: bool = False) -> tuple[str, str]:
        """(текст, язык вакансии). Один и тот же для Telegram и почты. Текст, который не прошёл проверку, пишется
        заново один раз."""
        lang = language(original(m.text) if len(original(m.text)) > 40 else m.text)
        name, job = FIRST_NAME["en" if lang == "en" else "ru"], job_title(title, m.text, lang)
        past = await self.db.last_letters(self.owner, m.text_hash)
        fix, spare = "", ""
        for attempt in range(2):
            text = await self.service.ai.draft_reply(m.text, user.about, name, lang=lang, again=again or attempt > 0,
                                                     attached=True, title=job, hint=style(self.rnd, lang), fix=fix)
            text = with_cv_phrase(plain_dashes(tidy(text)), lang)
            why = problem(text, user.about, m.text, lang, f"{title} {job}")
            flaw = "" if why else self.flaw(text, job, lang, past)
            if not why and (attempt or not flaw):
                return text, lang
            spare = spare or ("" if why else text)
            fix = why or flaw
            log.info("Текст отклика пишу заново: %s", fix)
        if spare:
            return spare, lang
        raise NoText(fix)

    @staticmethod
    def flaw(text: str, job: str, lang: str, past: list[str]) -> str:
        """С таким текстом отправлять можно, но сначала стоит попробовать написать лучше."""
        if sentences(text) > SENTENCES_MAX:
            return "слишком длинно, нужно приветствие и 3-4 коротких предложения"
        if lang != "kk" and not names_job(text, job):        # на казахском должность может звучать совсем иначе
            return "не названа вакансия"
        return "почти слово в слово повторяет прошлое письмо" if alike(text, past) else ""

    async def draft(self, user: User, f: Found, mode: str) -> Application | None:
        """Пишет отклик и кладёт его в черновики. None — на эту вакансию он уже есть."""
        text, lang = await self.write(user, f.m, f.title)
        ours = f.kind == "email" and not f.manual.startswith(SPECIAL_SUBJECT)      # особую тему владелец впишет сам
        return await self.db.add_application(
            f.m, self.owner, title=f.title, kind=f.kind, contact=f.contact, manual=f.manual, text=text, lang=lang,
            subject=mail_subject(f.title, f.m.text, lang) if ours else "", score=f.score, mode=mode, test=int(self.opt.test))

    async def reject(self, f: Found, mode: str, why: str) -> None:
        """Сюда откликнуться нельзя: запоминаем, чтобы не проверять каждый раз заново."""
        await self.db.add_application(f.m, self.owner, title=f.title, kind=f.kind, contact=f.contact, score=f.score,
                                      mode=mode, status="error", test=int(self.opt.test), note=why)

    # ---------- пачка ----------
    async def drafts(self) -> list[Application]:
        """Готовые отклики, которые бот отправит сам, как только владелец решит. Лучшие — первыми."""
        rows = [a for a in await self.db.applications(self.owner, "draft") if self.direct(a)]
        return sorted(rows, key=lambda a: (-(a.score or 0), a.id))

    async def hand(self) -> list[Application]:
        """Телефон, сайт, картинка, особая тема письма, неподключённая почта: бот только показывает готовый текст."""
        rows = [a for a in await self.db.applications(self.owner, "draft") if not self.direct(a)]
        return sorted(rows, key=lambda a: (-(a.score or 0), -a.id))

    async def queue(self) -> list[Application]:
        return await self.db.applications(self.owner, "approved", "sending")

    async def drop_stale(self) -> None:
        """Черновики, которые потеряли смысл: вакансия старше 3 дней, скрыта или на неё уже откликнулись."""
        disliked = await self.db.disliked_hashes(self.owner)
        for a in await self.db.applications(self.owner, "draft"):
            m = await self.db.get_message(a.chat_id, a.message_id)
            born = a.created_at if a.mode == "card" else m.date if m else 0      # из карточки выбирали сами
            if m is None or born < self.now() - MAX_AGE_DAYS * 86400 or a.text_hash in disliked or \
                    await self.db.is_applied(self.owner, a.chat_id, a.message_id):
                await self.db.move_application(a.id, "draft", status="cancelled", note="устарел")

    async def build_pack(self) -> tuple[int, int, bool]:
        """Готовит отклики. Возвращает (новых, которые отправит бот; новых «откликнуться самому»; всё ли успел AI)."""
        async with self._pack_lock:
            await self.drop_stale()
            user = await self.user()
            found = [f for f in await self.find(PACK_SCORE, deep=True) if not self.auto_takes(f)]
            ready = await self.drafts()
            room = {kind: self.limit_of(kind) - sum(a.kind == kind for a in ready) for kind in SENDABLE}
            total, fresh, hand = PACK_MAX - len(ready), 0, 0
            for f in found:
                direct = self.direct(f)
                if (room[f.kind] <= 0 or fresh >= total) if direct else (hand >= HAND_MAX):
                    continue
                note = await self.person_problem(f.contact) if direct and f.kind == "telegram" else ""
                if self.opt.stop:
                    break
                if note:
                    f = self.by_hand(f, note) or await self.reject(f, "pack", note)
                    if f is None or hand >= HAND_MAX:
                        continue
                    direct = False
                try:
                    a = await self.draft(user, f, "pack")
                except NoText:
                    continue
                except AIUnavailable:
                    return fresh, hand, False
                if a and direct:
                    fresh, room[f.kind] = fresh + 1, room[f.kind] - 1
                elif a:
                    hand += 1
            return fresh, hand, True

    async def person_problem(self, contact: str) -> str:
        """Почему этому @имени написать нельзя (бот, канал, удалённый аккаунт). Нет связи — проверим перед отправкой."""
        if not self.messenger.ready:
            return ""
        try:
            await self._guard(self.messenger.check(contact), CHECK_TIMEOUT)
        except Refused as e:
            return str(e)
        except Restricted as e:
            await self.halt_by_telegram(str(e))
        except Busy as e:
            await self.wait(e.seconds)
        except Exception as e:
            log.info("Контакт пока не проверен (%s), проверю перед отправкой", type(e).__name__)
        return ""

    @staticmethod
    def by_hand(f: Found, note: str) -> Found | None:
        """Отклик принимает бот или канал: сам я туда не пишу, но вакансия хорошая — отдаю владельцу с готовым текстом."""
        if note not in (IS_BOT, IS_CHANNEL):
            return None
        why = "отклики принимает бот: откройте его и ответьте на вопросы" if note == IS_BOT else "указан канал, а не человек"
        return replace(f, kind="link", contact=f"https://t.me/{f.contact}", manual=why)

    async def pack_tick(self) -> None:
        """Раз в день в выбранный час: «Нашёл N вакансий, отклики готовы». Подходящих нет — молчим."""
        hour, day = self.service.local_hour(), self.service.local_day()
        if self.opt.stop or not self.opt.hour <= hour <= max(self.opt.hour, PACK_LAST_HOUR) or \
                self.now() < self._pack_at or await self.db.kv_get(PACK_DAY) == day:
            return
        self._pack_at = self.now() + PACK_RETRY
        gaps = self.missing(await self.user())
        if gaps:
            await self.db.kv_set(PACK_DAY, day)
            n = len(await self.find(PACK_SCORE, deep=False))
            if n and self.service.ai_on:
                self.tell(f"🚀 <b>Есть {n} {plural(n)} для отклика</b>, но сначала нужно:\n\n" +
                          "\n".join(f"• {text}" for text, _ in gaps),
                          [[btn(*b, BLUE)] for _, b in gaps if b])
            return
        fresh, hand, done = await self.build_pack()
        if not done and not fresh and not hand:
            return                                       # AI перегружен: попробуем через 10 минут
        await self.db.kv_set(PACK_DAY, day)
        if fresh:
            self.tell(*await self.pack_view())
        if hand:
            self.tell(*await self.hand_view())
        if self.auto_on() and not await self.used_today() and not await self.used_today("email"):
            text, why = await self.why()
            log.info("За день не ушло ни одного отклика: %s", why)
            self.tell(f"🤖 <b>Сегодня никому не написал</b>\n\n{text}", [[btn("🤖 Автомат", "n:otk:auto"), btn("🚀 Отклики", HOME)]])

    # ---------- почему нет откликов ----------
    async def why(self) -> tuple[str, str]:
        """(подробно для владельца, причина одной строкой). Считает по тем же правилам, по которым выбирает автомат. AI не нужен."""
        o, user, msgs = self.opt, await self.user(), await self.recent()
        applied = await self.db.applied_messages(self.owner)
        decided = {m.text_hash for m in applied} | await self.db.decided_vacancies(self.owner, o.test)
        busy = await self.busy_contacts()
        n = dict.fromkeys(("unrated", "10", "8", "7", "low", "sieved", "done", "self", "hand", "none", "busy"), 0)
        for m in msgs:
            info = await self.service.cached_info(m, user)
            score = info.scores.get(self.owner, (None, ""))[0] if info else None
            if score is None:
                n["unrated"] += 1
                continue
            n["10" if score >= 9 else str(score) if score >= 7 else "low"] += 1
            if score < o.auto_score:
                continue
            to = self.contact_of(m, info)
            if m.text_hash in decided:
                n["done"] += 1
            elif info.scam or not self.service.passes_ai(user, info) or not self.service.passes_salary(user, info, m.text):
                n["sieved"] += 1
            elif to is None:
                n["none"] += 1
            elif not self.direct(to):
                n["hand"] += 1
            elif to.contact in busy:
                n["busy"] += 1
            else:
                n["self"] += 1
        good = sum(n[k] for k in ("done", "sieved", "none", "hand", "busy", "self"))
        lines = [f"За {MAX_AGE_DAYS} дня по вашим словам и городу: <b>{len(msgs)}</b>",
                 f"🎯 Оценка 9-10: {n['10']} · 8: {n['8']} · 7: {n['7']} · ниже: {n['low']}"]
        lines += [f"🤔 AI ещё не оценил: {n['unrated']}"] if n["unrated"] else []
        if good:
            names = {"self": "напишу сам", "hand": "только сайт, телефон или особые условия", "none": "контакта в тексте нет",
                     "busy": "этому человеку уже писали", "sieved": "отсеяны: зарплата, скам или точность",
                     "done": "уже разобраны (отправлены, готовы или убраны)"}
            lines += ["", f"Из них с оценкой от {o.auto_score}: <b>{good}</b>"]
            lines += [f"• {name}: {n[k]}" for k, name in names.items() if n[k]]
        why = self._reason(user, n, len(msgs), good)
        return "\n".join([*lines, "", f"👉 {escape(why)}"]), why

    def _reason(self, user: User | None, n: dict[str, int], total: int, good: int) -> str:
        o = self.opt
        start, end = self.window
        if o.stop:
            return f"Отклики остановлены: {o.stop}."
        if user is None or user.paused:
            return "Поиск на паузе. Снимите её в «Меню»."
        if gaps := self.missing(user):
            return f"{gaps[0][0]}."
        if o.test:
            return "Включён тест: отклики приходят вам, а не работодателям."
        if not o.auto:
            return "Автомат выключен: отправляю только то, что вы нажмёте сами."
        if not self.messenger.ready and not self.mail_on:
            return "Нет связи ни с Telegram, ни с почтой."
        if not total:
            return "По вашим словам и городу ничего не вышло. Добавьте слова в «Мой поиск»."
        if n["self"]:
            return f"Есть кому написать: {n['self']}. " + (
                "Сейчас рабочие часы, отклик уйдёт сам." if self.work_time(o.delay) else
                f"Отправляю с {start}:00 до {end}:00, поэтому они ждут начала рабочих часов.")
        if not good:
            more = [(s, sum(n[k] for k in ("8", "7") if int(k) >= s)) for s in AUTO_SCORES[::-1] if s < o.auto_score]
            best = next(((s, k) for s, k in more if k), None)
            return f"Нет вакансий с оценкой от {o.auto_score}." + (
                f" Если снизить до {best[0]}, добавится {best[1]}." if best else " Чаще всего это значит, что подходящего просто не было.")
        if n["done"] == good:
            return "Все подходящие уже разобраны, жду новые."
        return "У подходящих вакансий нет почты или @имени человека. Тексты для них в «Откликнуться самому»."

    # ---------- решения владельца ----------
    async def approve(self, a: Application) -> str:
        """Черновик → в очередь. Возвращает причину, если нельзя."""
        if self.opt.stop:
            return "Отклики остановлены. Сначала включите их снова в «🚀 Отклики»."
        if a.kind == "email" and not a.manual and not self.mail_on:
            return f"Сейчас {self.mail_off()}, поэтому письмо не уйдёт. Можно отправить его самому, текст готов."
        if not self.direct(a):
            return "Сюда бот сам не пишет: откликнитесь сами, текст готов."
        if not self.cv.any():
            return "Сначала загрузите резюме: «⚙️ Настройки» → «📎 Моё резюме»."
        if not a.text.strip():
            return "Текст отклика пустой."
        if await self.db.is_applied(self.owner, a.chat_id, a.message_id):
            return "На эту вакансию вы уже откликнулись."
        if await self.was_contacted(a.contact, 0, self.opt.test, a.id):
            return f"{contact_label(a)}: ваш отклик уже уходил сюда за последние {CONTACT_DAYS} дней."
        ok = await self.db.move_application(a.id, "draft", status="approved", test=int(self.opt.test), note="", tries=0,
                                            send_at=self.now())
        return "" if ok else "Этот отклик уже обработан."

    async def was_contacted(self, contact: str, peer_id: int, test: bool, skip_id: int = 0) -> bool:
        since = self.now() - CONTACT_DAYS * 86400
        if await self.db.was_contacted(self.owner, contact, peer_id, since, test, skip_id):
            return True
        return any(contact in telegram_names(m.text) | mail_addresses(m.text)
                   for m in await self.db.applied_messages(self.owner, since))

    async def stop(self, why: str = "вы нажали «Остановить»") -> int:
        """Останавливает всё сразу, и Telegram, и почту: одобренное возвращается в черновики, автомат выключается,
        отправка, которая идёт прямо сейчас, обрывается. Возвращает, сколько откликов вернулось в черновики."""
        self.opt.stop, self.opt.auto = why, False        # сначала в памяти: с этой секунды новое не начнётся
        for task in list(self._flights):
            task.cancel()
        for flight in list(self._letters):
            flight.stop()
        await self.set(stop=why, auto=False)
        n = 0
        for a in await self.db.applications(self.owner, "approved"):
            n += await self.db.move_application(a.id, "approved", status="draft", send_at=0)
        log.warning("Отклики остановлены: %s", why)
        return n

    async def halt_by_telegram(self, code: str) -> None:
        log.error("Telegram ограничил аккаунт (%s) — все отклики остановлены", code)
        await self.stop(LIMITED)
        self.tell("⛔️ <b>Telegram ограничил ваш аккаунт</b>\n\nВсе отклики остановлены, автомат выключен. Сам я ничего "
                  "не возобновлю.\n\nЧто сделать: откройте @SpamBot, он скажет, есть ли ограничение и до какого числа. "
                  "Пока оно не снято, отклики не включайте.\n\n"
                  f"<i>Ответ Telegram: {escape(code)}</i>",
                  [[url_btn("Открыть @SpamBot", "https://t.me/SpamBot")], [btn("🚀 Отклики", HOME)]])

    # ---------- автомат ----------
    def notice(self) -> None:
        """Вышла новая вакансия, которая подходит владельцу и уже проверена AI: автомат смотрит её сразу."""
        self._auto_at = 0
        self._wake.set()

    def auto_on(self) -> bool:
        return self.opt.auto and not self.opt.stop

    def auto_takes(self, f: Found) -> bool:
        """Эту вакансию автомат отправит сам (сегодня или завтра утром): в пачку, которая ждёт нажатия, она не идёт."""
        return self.auto_on() and self.direct(f) and (f.score or 0) >= self.opt.auto_score

    async def auto_tick(self) -> None:
        """Подходящие вакансии с высокой оценкой: пишет отклик и отправляет сразу или через 5–30 минут.
        Вне рабочих часов ждёт: вышедшее ночью утром разбирается всё вместе, лучшие — первыми."""
        delay, t = self.opt.delay, self.now()
        if not self.auto_on() or t < self._auto_at or not self.work_time(delay) or self._pack_lock.locked():
            return
        self._auto_at = t + AUTO_EVERY
        user = await self.user()
        if user is None or user.paused or self.missing(user):
            return
        msgs = await self.recent()
        fresh = {m.text_hash for m in msgs}              # счётчики неудач помним, только пока вакансия свежая
        self._rated, self._no_text = ({h: n for h, n in d.items() if h in fresh} for d in (self._rated, self._no_text))
        await self.rate_missed(user, msgs)
        room, late = {kind: await self.room(kind) for kind in SENDABLE}, dict.fromkeys(SENDABLE, 0)
        for f in await self.find(self.opt.auto_score, deep=False, analyze=True, msgs=msgs):
            if not self.auto_on():
                return
            direct = self.direct(f)
            if direct and room[f.kind] <= 0:
                late[f.kind] += 1
                continue
            if direct and f.kind == "telegram":
                if not self.messenger.ready:             # нет связи с аккаунтом: вернёмся к вакансии позже
                    continue
                note = await self.person_problem(f.contact)
                if note:
                    f = self.by_hand(f, note) or await self.reject(f, "auto", note)
                    if f is None:
                        continue
                    direct = False
            if not self.auto_on() or not direct and not self._may_show():
                continue
            try:
                a = await self.draft(user, f, "auto")
            except NoText as e:
                await self.give_up(f, str(e))
                continue
            except AIUnavailable:
                self._auto_at = min(self._auto_at, self.now() + AI_RETRY)
                return
            if a is None:
                continue
            if not direct:
                self._hand_day = (self.service.local_day(), self._hand_day[1] + 1)
                self.tell(*await self.hand_note(a))
                continue
            room[f.kind] -= 1
            if delay:
                await self.warn(a, delay)
            elif self.auto_on():
                await self.db.move_application(a.id, "draft", status="approved", send_at=self.now())
        if any(late.values()):
            await self.tell_late(late)

    def _may_show(self) -> bool:
        """«Откликнуться самому»: сразу показываем не больше 5 вакансий в день, остальные придут одним списком с пачкой."""
        day = self.service.local_day()
        if self._hand_day[0] != day:
            self._hand_day = (day, 0)
        return self._hand_day[1] < HAND_MAX

    async def give_up(self, f: Found, why: str) -> None:
        """AI дважды не написал годный текст: не тратим на вакансию запросы без конца, владелец решит сам."""
        self._no_text[f.m.text_hash] = self._no_text.get(f.m.text_hash, 0) + 1
        if self._no_text[f.m.text_hash] < 2:
            return
        await self.reject(f, "auto", f"AI не смог написать хороший текст ({why})")
        self.tell(f"😕 Не смог написать отклик на <b>{escape(f.title)}</b>: {escape(why)}.\n✉️ {escape(contact_label(f))}\n\n"
                  "Откликнитесь сами, если вакансия нравится.", await self.vacancy_button(f.m))

    async def tell_late(self, late: dict[str, int]) -> None:
        """Раз в день: лимит исчерпан, поэтому подходящие вакансии уйдут завтра."""
        day = self.service.local_day()
        if await self.db.kv_get(LATE_DAY) == day:
            return
        await self.db.kv_set(LATE_DAY, day)
        n = sum(late.values())
        which = ", ".join(f"{'Telegram' if kind == 'telegram' else 'почта'}: {self.limit_of(kind)}" for kind in SENDABLE if late[kind])
        self.tell(f"🔢 <b>Лимит откликов на сегодня исчерпан</b> ({which})\n\nЕщё {n} "
                  f"{plural(n, 'подходящая вакансия ждёт', 'подходящие вакансии ждут', 'подходящих вакансий ждут')}. Отправлю завтра с "
                  f"{self.window[0]}:00, лучшие — первыми.", [[btn("🔢 Изменить лимит", "n:otk:lim")]])

    async def warn(self, a: Application, delay: int) -> None:
        """Отсчёт 5 или 30 минут начинается, только когда текст дошёл до владельца.
        Не дошёл — отклик остаётся в черновиках: без возможности нажать «Отмена» отправлять нельзя."""
        await self.db.move_application(a.id, "draft", send_at=self.now() + delay * 60)

        async def seen() -> None:
            if self.auto_on():
                await self.db.move_application(a.id, "draft", status="approved", warned_at=self.now(),
                                               send_at=self.now() + delay * 60)

        async def unseen() -> None:
            log.warning("Предупреждение автомата не дошло — отклик %s оставляю в черновиках", a.id)

        self.tell(*await self.auto_view(await self.db.get_application(a.id)), on_sent=seen, on_fail=unseen)

    # ---------- отправка ----------
    async def _guard(self, coro, timeout: float):
        """Запрос к Telegram, который можно оборвать кнопкой «Остановить» или по времени."""
        task = asyncio.ensure_future(coro)
        self._flights.add(task)
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout)
        except asyncio.CancelledError:                   # бот выключается
            task.cancel()
            raise
        finally:
            self._flights.discard(task)
        if not done:
            task.cancel()
            raise TimeoutError
        if task.cancelled():
            raise Stopped
        return task.result()

    async def send_tick(self) -> None:
        """Telegram: не больше одного сообщения за раз и только когда можно. Без резюме очередь просто ждёт."""
        t = self.now()
        if self.opt.stop or not self.messenger.ready or not self.cv.any() or not self.work_time() or \
                t < max(self.opt.next_at, self.opt.wait_until) or await self.used_today() >= self.opt.limit:
            return
        a = await self.db.next_application(self.owner, t, "telegram")
        if a:
            await self.deliver(a)

    def stale(self, a: Application) -> bool:
        """Одобрен так давно, что вакансия могла закрыться: например, сервер стоял две недели."""
        return 0 < a.send_at < self.now() - WAIT_DAYS * 86400

    async def recheck(self, a: Application, test: bool) -> str:
        """Последняя проверка перед отправкой: с момента одобрения всё могло измениться."""
        m = await self.db.get_message(a.chat_id, a.message_id)
        if m is None:
            return "вакансии больше нет в базе"
        if a.manual or a.kind not in SENDABLE:           # как бы такой отклик ни попал в очередь
            return a.manual or "сюда бот сам не пишет"
        if self.stale(a):
            return f"он ждал отправки больше {WAIT_DAYS} дней, вакансия могла закрыться"
        text = original(m.text)
        if a.contact not in (mail_addresses(text) if a.kind == "email" else telegram_names(text)):
            return f"{contact_label(a)} больше нет в тексте вакансии"
        if await self.db.is_applied(self.owner, a.chat_id, a.message_id):
            return "на эту вакансию вы уже откликнулись"
        if m.text_hash in await self.db.disliked_hashes(self.owner):
            return "вы скрыли эту вакансию"
        if await self.was_contacted(a.contact, 0, test, a.id):
            return f"{contact_label(a)} уже получал отклик за последние {CONTACT_DAYS} дней"
        return "" if a.text.strip() else "пустой текст"

    async def deliver(self, a: Application) -> None:
        test = a.test or self.opt.test                   # одобрено в тестовом режиме — так тестом и останется
        why = await self.recheck(a, test)
        if why:
            return await self.fail(a, why)
        lang, _ = self.cv.pick(a.lang)
        try:
            who: Person = await self._guard(self.messenger.check(a.contact), CHECK_TIMEOUT)
            if await self.was_contacted(a.contact, who.id, test, a.id):
                return await self.fail(a, f"этот человек уже получал отклик за последние {CONTACT_DAYS} дней")
            file = await self._guard(self.messenger.upload(self.cv.path(lang), CV_NAME), SEND_TIMEOUT)
        except Stopped:
            return
        except Refused as e:
            return await self.fail(a, str(e))
        except Restricted as e:                          # «стоп» сам вернёт отклик в черновики
            return await self.halt_by_telegram(str(e))
        except Busy as e:
            return await self.wait(e.seconds)
        except Exception as e:                           # до отправки дело не дошло — можно повторить
            log.warning("Отклик %s: нет связи до отправки (%s)", a.id, type(e).__name__)
            if a.tries + 1 >= (AUTO_TRIES if a.mode == "auto" else NET_TRIES):
                if await self.db.move_application(a.id, "approved", status="draft", send_at=0):
                    self.tell(f"⚠️ Не получилось связаться с Telegram. Отклик на <b>{escape(a.title)}</b> не ушёл, вернул в "
                              "черновики.", [[btn("📬 Готовые отклики", "n:otk:pack")]])
                return
            await self.db.move_application(a.id, "approved", tries=a.tries + 1)
            return await self.set(next_at=self.now() + NET_RETRY)

        # Точка невозврата: сначала запись в базу, потом отправка. Проверка контакта могла занять минуты —
        # за это время владелец мог вернуть тестовый режим, а рабочие часы — закончиться
        test = a.test or self.opt.test
        same = a.random_id and a.test == test            # повтор после обрыва — с прежним номером
        number = a.random_id if same else secrets.randbits(62) + 1
        if self.opt.stop or not self.work_time() or not await self.db.move_application(
                a.id, "approved", status="sending", test=int(test), random_id=number, peer_id=who.id, sent_at=self.now()):
            return                                       # отменили, пока проверяли контакт
        await self.pause()
        if self.opt.stop or self.opt.test and not test:  # нажали в эту самую секунду: ещё ничего не ушло
            await self.db.move_application(a.id, "sending", status="draft", sent_at=0, send_at=0)
            return
        text = f"{self.test_note(a, who)}\n\n{a.text}" if test else a.text
        try:
            await self._guard(self.messenger.send(None if test else who, file, CV_NAME, text, number), SEND_TIMEOUT)
        except Refused as e:
            await self.fail(a, str(e), "sending")
        except Restricted as e:
            await self.db.move_application(a.id, "sending", status="draft", sent_at=0, send_at=0)
            await self.halt_by_telegram(str(e))
        except Busy as e:
            await self.db.move_application(a.id, "sending", status="approved", sent_at=0)
            await self.wait(e.seconds)
        except Exception as e:                           # обрыв связи, время вышло или нажали «Остановить»
            log.warning("Отклик %s: неизвестно, ушёл ли (%s)", a.id, type(e).__name__)
            await self.unsure(a.id)
        else:
            await self.sent(a.id)
        await self.pause()

    async def pause(self) -> None:
        await self.set(next_at=self.now() + self.rnd.randint(*PAUSE))

    # ---------- отправка на почту ----------
    async def _post(self, job, *args):
        """Работа с Gmail в отдельном потоке. «Остановить» и выключение бота обрывают её, пока письмо не передано целиком."""
        flight = Flight()
        task = asyncio.ensure_future(asyncio.to_thread(job, *args, flight))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())      # поток мог закончить, когда его уже не ждут
        self._letters.add(flight)
        try:
            done, _ = await asyncio.wait({task}, timeout=MAIL_TIMEOUT)
        except asyncio.CancelledError:                   # бот выключается
            flight.stop()
            raise
        finally:
            self._letters.discard(flight)
        if done:
            return task.result()
        raise NotSent("время вышло") if flight.stop() else Unclear("время вышло")

    async def mail_tick(self) -> None:
        """Почта: не больше одного письма за раз. Пауз, как в Telegram, не нужно, лимит свой."""
        t = self.now()
        if self.opt.stop or not self.mail_on or not self.cv.any() or not self.work_time() or t < self._mail_at or \
                await self.used_today("email") >= self.opt.mail_limit:
            return
        a = await self.db.next_application(self.owner, t, "email")
        if a:
            await self.deliver_mail(a)

    async def deliver_mail(self, a: Application) -> None:
        test = a.test or self.opt.test
        why = await self.recheck(a, test)
        if why:
            return await self.fail(a, why)
        try:
            smtp = await self._post(self.mailer.open)    # только соединение и вход, письма ещё нет
        except Cancelled:                                # «Остановить» само вернуло отклик в черновики
            return
        except MailStopped as e:
            return await self.halt_mail(e)
        except Exception as e:
            return await self.mail_later(a, e)
        self.mail_checked = True

        # Точка невозврата: сначала запись в базу, потом письмо. Пока шёл вход, владелец мог вернуть тестовый режим
        # или удалить резюме (тогда отклик подождёт нового файла)
        test, lang = a.test or self.opt.test, self.cv.pick(a.lang)[0]
        subject = a.subject or mail_subject(a.title, "", a.lang)
        number = a.random_id if a.random_id and a.test == test else secrets.randbits(62) + 1
        if self.opt.stop or not lang or not self.work_time() or not await self.db.move_application(
                a.id, "approved", status="sending", test=int(test), random_id=number, sent_at=self.now()):
            return self.mailer.close(smtp)               # отменили, пока шёл вход
        if self.opt.stop or self.opt.test and not test:  # нажали в эту самую секунду: ещё ничего не ушло
            await self.db.move_application(a.id, "sending", status="draft", sent_at=0, send_at=0)
            return self.mailer.close(smtp)
        letter = Letter(a.contact, subject, a.text, self.cv.path(lang), number, a.lang)
        if test:
            letter.to, letter.subject = self.mailer.address, f"[ТЕСТ] {subject}"
            letter.text = f"🧪 ТЕСТ. В настоящем режиме это письмо ушло бы на {a.contact}.\n\n{a.text}"
        try:
            await self._post(self.mailer.send, smtp, letter)
        except Cancelled:                                # остановили раньше, чем письмо было передано целиком
            await self.db.move_application(a.id, "sending", status="draft", sent_at=0, send_at=0)
        except MailRefused as e:
            await self.fail(a, str(e), "sending")
        except MailStopped as e:
            await self.db.move_application(a.id, "sending", status="draft", sent_at=0, send_at=0)
            await self.halt_mail(e)
        except NotSent as e:
            await self.db.move_application(a.id, "sending", status="approved", sent_at=0)
            await self.mail_later(a, e)
        except Exception as e:                           # письмо передано, а ответа нет
            log.warning("Письмо %s: неизвестно, ушло ли (%s)", a.id, type(e).__name__)
            await self.unsure(a.id)
        else:
            await self.sent(a.id)

    async def mail_later(self, a: Application, e: Exception) -> None:
        """Нет связи с Gmail, письмо точно не ушло: повторим через 5 минут, после нескольких раз вернём в черновики."""
        log.warning("Письмо %s не ушло, повторю позже: %s", a.id, e if isinstance(e, NotSent) else type(e).__name__)
        self._mail_at = self.now() + NET_RETRY
        if a.tries + 1 < (AUTO_TRIES if a.mode == "auto" else NET_TRIES):
            await self.db.move_application(a.id, "approved", tries=a.tries + 1)
        elif await self.db.move_application(a.id, "approved", status="draft", send_at=0):
            self.tell(f"⚠️ Не получилось связаться с Gmail. Письмо на <b>{escape(a.title)}</b> не ушло, вернул в черновики.",
                      [[btn("📬 Готовые отклики", "n:otk:pack")]])

    async def stop_mail(self, e: MailStopped) -> None:
        """Gmail отказал: останавливаем только почту, её отклики возвращаются в черновики. Telegram работает дальше."""
        log.error("Почта остановлена: %s (%s)", MAIL_WHY.get(e.why, e.why), e.answer)
        await self.set(mail_stop=e.why)
        for a in await self.db.applications(self.owner, "approved"):
            if a.kind == "email":
                await self.db.move_application(a.id, "approved", status="draft", send_at=0)

    async def halt_mail(self, e: MailStopped, again: bool = False) -> None:
        """Останавливает почту и объясняет, что делать. again=True — объяснить, даже если о той же беде уже писали."""
        known = self.opt.mail_stop == e.why and not again
        await self.stop_mail(e)
        if not known:
            self.tell(self.mail_help(e.why, e.answer), [[btn("✉️ Отправить пробное письмо себе", PROBE)], [btn("🚀 Отклики", HOME)]])

    @staticmethod
    def mail_help(why: str, answer: str = "") -> str:
        """Что случилось с почтой и что сделать владельцу."""
        steps = {
            "password": "Так бывает, если вписан обычный пароль от почты или вы недавно меняли пароль Google: тогда старый пароль "
                        "приложения перестаёт работать.\n\n"
                        "1. Откройте https://myaccount.google.com/apppasswords в том же аккаунте Google.\n"
                        "2. Создайте новый пароль приложения. Google покажет 16 букв, скопируйте их.\n"
                        "3. На ноутбуке откройте файл <code>D:\\job-bot\\.env</code> в Блокноте и впишите буквы после "
                        "<code>GMAIL_APP_PASSWORD=</code>, адрес проверьте в строке <code>GMAIL_ADDRESS=</code>.\n"
                        "4. Дважды щёлкните <code>update-server.bat</code>. Через минуту я сам проверю пароль и напишу.",
            "limit": "Подождите сутки. Потом нажмите «Отправить пробное письмо себе»: дойдёт — почта включится снова.",
            "refused": "Откройте Gmail в браузере и посмотрите, нет ли предупреждения от Google. Потом нажмите «Отправить пробное "
                       "письмо себе»: дойдёт — почта включится снова."}
        return (f"⛔️ <b>Почта остановлена: {escape(MAIL_WHY.get(why, why))}</b>\n\nОстановил только письма, они вернулись в "
                f"черновики. Отклики в Telegram работают как обычно.\n\n<b>Что сделать</b>\n{steps.get(why, steps['refused'])}" +
                (f"\n\n<i>Ответ Gmail: {escape(answer)}</i>" if answer else ""))

    async def check_mail(self) -> None:
        """После запуска: пускает ли Gmail. Письмо не отправляется. Пароль исправили — почта включается сама."""
        if self.mailer.problem:
            self.tell(f"✉️ <b>Почта не подключена</b>\n\nПричина: {escape(self.mailer.problem)}. Отклики в Telegram работают как "
                      "обычно.", [[btn("✉️ Как подключить почту", "n:otk:mail")]])
        if not self.mailer.ready:
            return
        try:
            await self._post(self.mailer.check)
        except MailStopped as e:                         # пароль исправляли, а он опять не подошёл: владелец ждёт ответа
            return await self.halt_mail(e, again=True)
        except Exception as e:
            log.info("Почту проверю при первой отправке: %s", type(e).__name__)
            if await self.db.kv_get(MAIL_KNOWN) != self.mailer.address:      # подключают впервые: владелец ждёт ответа
                self.tell("✉️ <b>Почту проверить не получилось</b>\n\n"
                          f"Причина: {escape(str(e) if isinstance(e, NotSent) else type(e).__name__)}. Через несколько минут нажмите "
                          "кнопку ниже. Отклики в Telegram работают как обычно.", [[btn("✉️ Отправить пробное письмо себе", PROBE)]])
            return
        self.mail_checked = True
        log.info("Почта подключена: Gmail принял вход")
        if self.opt.mail_stop == "password":
            await self.set(mail_stop="")
            self.tell("✉️ <b>Gmail принял пароль, почта снова работает.</b>\n\nПисьма, которые не ушли, лежат в черновиках.",
                      [[btn("📬 Готовые отклики", "n:otk:pack")]])
        elif await self.db.kv_get(MAIL_KNOWN) != self.mailer.address:
            await self.db.kv_set(MAIL_KNOWN, self.mailer.address)
            self.tell(f"✉️ <b>Почта подключена: {escape(self.mailer.address)}</b>\n\nТеперь на вакансии с почтой отвечаю письмом. "
                      "Проверьте, как оно выглядит.", [[btn("✉️ Отправить пробное письмо себе", PROBE)]])

    async def probe(self) -> str:
        """«Отправить пробное письмо себе». Возвращает, что вышло, простыми словами. Дошло — почта снова включена."""
        if not self.mailer.ready:
            return f"❗️ Почта не подключена: {escape(self.mailer.problem or 'в .env не заполнены GMAIL_ADDRESS и GMAIL_APP_PASSWORD')}."
        lang = self.cv.pick("ru")[0]
        letter = Letter(self.mailer.address, "Пробное письмо от бота вакансий",
                        "Почта подключена, письма уходят.\n\n" + (
                            "К этому письму приложено ваше резюме: откройте файл и проверьте. Работодатель увидит его так же."
                            if lang else "Резюме пока не загружено, поэтому письмо без файла."),
                        self.cv.path(lang) if lang else None, secrets.randbits(62) + 1)
        try:
            smtp = await self._post(self.mailer.open)
            await self._post(self.mailer.send, smtp, letter)
        except Cancelled:
            return "⛔️ Остановил, пробное письмо не ушло."
        except MailStopped as e:
            await self.stop_mail(e)
            return self.mail_help(e.why, e.answer)
        except (NotSent, MailRefused) as e:
            return f"😕 Письмо не ушло: {escape(str(e))}. Попробуйте ещё раз через пару минут."
        except Exception as e:
            log.warning("Пробное письмо: неизвестно, ушло ли (%s)", type(e).__name__)
            return "❓ Связь прервалась в самом конце. Посмотрите в почте, пришло ли пробное письмо."
        self.mail_checked = True
        again = "\n\nПочта снова включена." if self.opt.mail_stop else ""
        await self.set(mail_stop="")
        return (f"✅ <b>Пробное письмо ушло на {escape(self.mailer.address)}</b>\n\nОткройте почту и проверьте: пришло ли, открывается "
                f"ли файл. Если его нет во «Входящих», посмотрите «Спам» и «Отправленные».{again}")

    # ---------- чем закончилось ----------
    @staticmethod
    def test_note(a: Application, who: Person) -> str:
        """Пометка вместе с текстом должна поместиться в подпись к файлу (1024 знака)."""
        name = who.name
        while utf16(name) > NAME_MAX:
            name = name[:-1]
        return f"🧪 ТЕСТ. В настоящем режиме ушло бы: @{a.contact} ({name})"

    async def sent(self, app_id: int, expected: str = "sending") -> bool:
        """Отклик ушёл: отмечаем вакансию «Откликнулся» (в тестовом режиме — нет, работодатель ничего не получил)."""
        if not await self.db.move_application(app_id, expected, status="sent", note=""):
            return False
        a = await self.db.get_application(app_id)
        if not a.test:
            await self.db.mark_applied(self.owner, a.chat_id, a.message_id)
        await self.db.incr("outreach_test" if a.test else "outreach_sent")
        log.info("Отклик %s отправлен%s", a.id, " (тест, владельцу)" if a.test else "")
        title, to = f"<b>{escape(a.title)}</b>", escape(contact_label(a))
        if a.mode == "auto" and not a.warned_at:         # автомат «сразу»: владелец этого текста ещё не видел
            self.tell(*await self.report(a))
        elif a.test:
            self.tell(f"🧪 <b>Тест:</b> отклик на {title} {self.test_place(a)}. "
                      f"Настоящему получателю {to} ничего не отправлено.")
        else:
            self.tell(f"✅ Отклик отправлен: {title} → {to}\nЧерез 6 дней спрошу, ответили ли.")
        return True

    def test_place(self, a: Application) -> str:
        return f"лежит в вашей почте {escape(self.mailer.address)}" if a.kind == "email" else "лежит у вас в «Избранном»"

    async def report(self, a: Application) -> tuple[str, object]:
        """Отчёт автомата «сразу»: вакансия, кому, текст, какое резюме и ссылка на вакансию."""
        m = await self.db.get_message(a.chat_id, a.message_id)
        head = f"🧪 <b>Тест: автомат откликнулся</b>\nПисьмо {self.test_place(a)}, {escape(contact_label(a))} ничего не получит." \
            if a.test else "✅ <b>Автомат откликнулся</b>"
        subject = f"\nТема: {escape(a.subject)}" if a.kind == "email" and a.subject else ""
        text = (f"{head}\n\n{await self.line(0, a)}{subject}\n{self.cv_line(a.lang)}\n\n<blockquote>{escape(a.text)}</blockquote>" +
                ("" if a.test else "\n\nЧерез 6 дней спрошу, ответили ли."))
        return text, await self.vacancy_button(m)

    async def vacancy_button(self, m: StoredMessage | None) -> list:
        link = await self.service._link(m) if m else None
        return [[url_btn("🔗 Открыть вакансию", link)]] if link else []

    async def fail(self, a: Application, why: str, expected: str = "approved") -> None:
        if await self.db.move_application(a.id, expected, status="error", note=why, sent_at=0):
            log.info("Отклик %s не отправлен: %s", a.id, why)
            self.tell(f"⚠️ Не отправил отклик на <b>{escape(a.title)}</b>\n{escape(contact_label(a))}: {escape(why)}.",
                      [[btn("👁 Показать текст", f"n:otk:see:{a.id}")]] if a.text else None)

    async def wait(self, seconds: int) -> None:
        until = self.now() + seconds + 5
        log.warning("Telegram просит подождать %s с перед следующим откликом", seconds)
        if seconds >= 600 and self.opt.wait_until < self.now():
            self.tell(f"⏳ Telegram просит подождать с откликами {round(seconds / 60)} мин. Продолжу сам после "
                      f"{self.clock_text(until)}, делать ничего не нужно.", [[btn("🚀 Отклики", HOME)]])
        await self.set(wait_until=until)

    # ---------- «не знаю, ушёл ли» ----------
    async def unsure(self, app_id: int) -> None:
        """Непонятно, ушёл ли отклик: запоминаем это навсегда и спрашиваем владельца."""
        a = await self.db.get_application(app_id)
        if a is None or not await self.db.move_application(
                app_id, "sending", note=UNSURE, maybe_at=a.maybe_at if a.test else a.sent_at):
            return
        if a.kind == "email":
            where = f"в Gmail папку «Отправленные»{' (это был тест)' if a.test else ''}"
        else:
            where = "«Избранное» (это был тест)" if a.test else f"чат с @{escape(a.contact)}"
        self.tell(f"❓ <b>Не знаю, ушёл ли отклик</b>\n{escape(a.title)} → {escape(contact_label(a))}\n\nСвязь прервалась в "
                  f"момент отправки. Откройте {where} и посмотрите. Сам я повторять не буду.",
                  [self.look_button(a), [btn("✅ Да, ушёл", f"otk:yes:{a.id}", GREEN)],
                   [btn("🔁 Нет, отправить", f"otk:again:{a.id}"), btn("❌ Нет, и не надо", f"otk:lost:{a.id}")]])

    @staticmethod
    def look_button(a: Application) -> list:
        """Где посмотреть, ушёл ли отклик."""
        if a.kind == "email":
            return [url_btn("✉️ Открыть «Отправленные»", "https://mail.google.com/mail/#sent")]
        return [] if a.test else [url_btn("💬 Открыть чат", f"https://t.me/{a.contact}")]

    async def recover(self) -> int:
        """После запуска: всё, что было «отправляется», само не повторяем, а спрашиваем владельца."""
        rows = await self.db.applications(self.owner, "sending")
        for a in rows:
            await self.unsure(a.id)
        for a in await self.db.applications(self.owner, "approved"):
            if a.mode == "auto" and a.warned_at and not self.stale(a):      # бот был выключен: дадим время нажать «Отмена»
                await self.db.move_application(a.id, "approved", send_at=max(a.send_at, self.now() + NET_RETRY))
        return len(rows)

    # ---------- сообщения владельцу ----------
    def tell(self, text: str, kb=None, on_sent=None, on_fail=None) -> None:
        """Пишет владельцу. Не дошло (например, пропала связь) — повторит через 5 минут."""
        kb = markup(kb) if isinstance(kb, list) else kb

        async def lost() -> None:
            self._lost = [*self._lost, (self.now() + RETELL, text, kb)][-LOST_MAX:]

        self.service.sender.put(Outgoing(self.owner, text, markup=kb, on_sent=on_sent, on_fail=on_fail or lost))

    async def retell_tick(self) -> None:
        due = [x for x in self._lost if x[0] <= self.now()]
        self._lost = [x for x in self._lost if x[0] > self.now()]
        for _, text, kb in due:
            self.tell(text, kb)

    def cv_line(self, lang: str) -> str:
        """«📎 Doskhan_Dosmaganbet_CV.pdf (английское)» и предупреждение, если нужного резюме нет."""
        got, exact = self.cv.pick(lang)
        if not got:
            return "📎 ❗️ Резюме не загружено"
        want = LANGS["en" if lang == "en" else "ru"]
        return f"📎 {CV_NAME} ({LANGS[got]})" + ("" if exact else f"\n⚠️ Нужно {want} резюме, но его нет")

    async def line(self, n: int, a: Application) -> str:
        """Строка списка: должность, компания, зарплата, оценка, контакт. n=0 — без номера."""
        m = await self.db.get_message(a.chat_id, a.message_id)
        icon = self.service.theme_for(await self.user()).score_icon
        head = f"<b>{escape(a.title[:60])}</b>"
        if m:
            head = brief(m, await self.service.cached_info(m)).short(await self.service._link(m))
        points = f"{icon} {a.score} · " if a.score is not None else ""
        _, exact = self.cv.pick(a.lang)
        warn = "" if exact or not n or not self.direct(a) else "\n      ⚠️ " + (
            "нет английского резюме, приложу русское" if a.lang == "en" else "нет русского резюме, приложу английское")
        why = f"\n      ✋ {escape(one_line(a.manual, 80 if n else 300))}" if a.manual else ""      # в списке — коротко
        mark = {"phone": "📞", "link": "🔗", "picture": "🖼"}.get(a.kind, "✉️")
        return f"{f'{n}. ' if n else ''}{points}{head}\n      {mark} {escape(contact_label(a)[:80])}{warn}{why}"

    async def shown(self) -> list[Application]:
        """Черновики, которые видны в пачке."""
        return (await self.drafts())[:LIMIT_MAX]

    @staticmethod
    def stamp(items: list[Application]) -> str:
        """Отпечаток списка под кнопкой «Отправить все»: старая кнопка не отправит то, чего владелец в ней не видел."""
        return f"{zlib.crc32(','.join(str(a.id) for a in items).encode()):08x}"

    async def pack_view(self) -> tuple[str, object]:
        """«Нашёл N вакансий, отклики готовы» и очередь на отправку."""
        theme = self.service.theme_for(await self.user())
        ready, waiting = await self.shown(), await self.queue()
        unsure = [a for a in waiting if a.status == "sending" and a.note == UNSURE]
        waiting = [a for a in waiting if a not in unsure]
        some = LIMIT_MAX // 2 if ready else LIMIT_MAX     # всё вместе должно поместиться в одно сообщение (4096 знаков)
        queue, rows, lines = waiting[:some], [], []

        def to(a: Application) -> str:
            return f"• {escape(a.title[:50])} → {escape(contact_label(a)[:60])}"

        if unsure:
            lines.append("❓ <b>Не знаю, ушли ли эти отклики. Посмотрите и ответьте:</b>")
            lines += [to(a) for a in unsure[:some]]
            lines += [""] if ready else []
            rows += [[btn(f"❓ {a.title}"[:40], f"otk:see:{a.id}")] for a in unsure[:some]]
        if ready:
            n = len(ready)
            lines += [f"{theme.garland}🚀 <b>Нашёл {n} "
                      f"{plural(n, 'вакансию', 'вакансии', 'вакансий')}, отклики готовы</b>", ""]
            for i, a in enumerate(ready, 1):
                lines.append(await self.line(i, a))
                rows.append([btn(f"{i}. 👁 Текст", f"otk:see:{a.id}"), btn("✏️ Изменить", f"otk:edit:{a.id}"),
                             btn("❌ Убрать", f"otk:del:{a.id}")])
        if queue:
            lines += [""] if lines else []
            lines.append(f"⏳ <b>В очереди на отправку: {len(waiting)}</b>")
            for a in queue:
                now = a.status == "sending"
                lines.append(to(a) + (" — отправляется" if now else ""))
                rows.append([btn(f"📤 {a.title}"[:40], f"otk:see:{a.id}") if now else
                             btn(f"❌ Не отправлять: {a.title}"[:40], f"otk:no:{a.id}")])
            if len(waiting) > len(queue):
                lines.append(f"• … и ещё {len(waiting) - len(queue)}")
            kinds = [k for k in SENDABLE if any(a.kind == k for a in waiting)]
            for kind in kinds:                           # у почты и Telegram своя очередь и свой лимит
                mark = {"telegram": "💬 ", "email": "✉️ "}[kind] if len(kinds) > 1 else ""
                lines.append(mark + await self.eta(kind))
        if not lines:
            lines = [f"{theme.garland}🚀 <b>Готовые отклики</b>", "",
                     f"Пока пусто. Каждый день в {self.opt.hour:02d}:00 я собираю вакансии с оценкой от {PACK_SCORE} и "
                     "пишу отклики. Можно не ждать и подобрать прямо сейчас."]
        if not self.opt.stop:
            if ready:
                if self.opt.test:
                    mail = " и на вашу почту" if any(a.kind == "email" for a in ready) else ""
                    lines += ["", f"🧪 <i>Тестовый режим: всё уйдёт вам в «Избранное»{mail}, а не работодателям.</i>"]
                rows.append([self.send_button(f"🚀 Отправить все · {len(ready)}", f"otk:all:{self.stamp(ready)}")])
            else:
                rows.append([btn("🔎 Подобрать сейчас", "otk:find", BLUE)])
        else:
            lines += ["", f"⛔️ <b>Отклики остановлены:</b> {escape(self.opt.stop)}."]
        rows += [[self.stop_button()], [btn("‹ Отклики", "otk:home")]]
        return "\n".join(lines), markup(rows)

    def send_button(self, text: str, data: str):
        """На кнопке видно, куда уйдёт отклик. Режим зашит в кнопку: старая «тестовая» не отправит по-настоящему."""
        return btn(text + (" (тест: мне)" if self.opt.test else ""), f"{data}:{self.mode}", GREEN)

    @property
    def mode(self) -> str:
        return "t" if self.opt.test else "r"

    @staticmethod
    def stop_button():
        return btn("⛔️ Остановить все отклики", "otk:stop", RED)

    async def hand_view(self) -> tuple[str, object]:
        """Куда бот сам не отправляет: показываем готовый текст, а откликается владелец."""
        found = await self.hand()
        items, n = found[:LIMIT_MAX], len(found)
        if not items:
            return ("📇 <b>Откликнуться самому</b>\n\nПока пусто. Здесь появятся вакансии, куда я сам не пишу: просят звонить, "
                    "заполнить форму на сайте или указать особую тему письма.",
                    markup([[self.stop_button()], [btn("‹ Отклики", "otk:home")]]))
        lines = [f"📇 <b>Откликнуться самому · {n}</b>", "Сюда я сам не пишу, но тексты готовы.", ""]
        rows = []
        for i, a in enumerate(items, 1):
            lines.append(await self.line(i, a))
            rows.append([btn(f"{i}. 👁 Текст и контакт", f"otk:see:{a.id}"), btn("❌ Убрать", f"otk:del:{a.id}")])
        if n > len(items):
            lines += ["", f"И ещё {n - len(items)}: покажу, когда разберёте эти."]
        return "\n".join(lines), markup(rows + [[self.stop_button()], [btn("‹ Отклики", "otk:home")]])

    async def hand_note(self, a: Application) -> tuple[str, object]:
        """Автомат нашёл вакансию, куда бот сам не пишет: сразу показывает её с готовым текстом."""
        why = {"phone": "просят звонить", "link": "отклик только на сайте", "email": self.mail_off()}.get(a.kind, "")
        note = "" if a.manual or not why else f"\n      ✋ {why}"
        text = (f"📇 <b>Подходит, но откликнуться нужно вам</b>\n\n{await self.line(0, a)}{note}\n\n"
                f"Готовый текст, нажмите, чтобы скопировать:\n<code>{escape(a.text)}</code>")
        return text, markup([[btn("👁 Контакт и резюме", f"n:otk:see:{a.id}", BLUE)],
                             [btn("✅ Я откликнулся", f"otk:done:{a.id}", GREEN), btn("❌ Убрать", f"otk:del:{a.id}")],
                             *await self.vacancy_button(await self.db.get_message(a.chat_id, a.message_id))])

    async def auto_view(self, a: Application) -> tuple[str, object]:
        """За 5 или 30 минут до отправки: вакансия, текст, кому, «Отмена» и «Отправить сейчас»."""
        test = f"\n🧪 <i>Тестовый режим: {'уйдёт на вашу же почту' if a.kind == 'email' else 'уйдёт вам в «Избранное»'}.</i>" \
            if a.test or self.opt.test else ""
        subject = f"\nТема: {escape(a.subject)}" if a.kind == "email" and a.subject else ""
        text = (f"🤖 <b>Автомат: отправлю в {self.clock_text(a.send_at)}</b>\n\n{await self.line(0, a)}{subject}\n"
                f"{self.cv_line(a.lang)}\n\n<blockquote>{escape(a.text)}</blockquote>{test}\n\n"
                "Ничего не нажмёте — отклик уйдёт сам.")
        return text, markup([[btn("❌ Отмена", f"otk:no:{a.id}", RED), btn("🚀 Отправить сейчас", f"otk:now:{a.id}", GREEN)],
                             [self.stop_button()]])

    # ---------- фоновая задача ----------
    def alarm(self, e: Exception) -> None:
        if time.monotonic() - self._alarm_at >= ALARM_EVERY:
            self._alarm_at = time.monotonic()
            self.service.notify_admin(f"Сбой в откликах от вашего имени ({type(e).__name__}). Вакансии приходят как "
                                      "обычно, подробности в логе.")

    async def tick(self) -> None:
        """Сбой в одной части (например, в подборе) не мешает остальным."""
        for part in (self.retell_tick, self.auto_tick, self.send_tick, self.mail_tick, self.pack_tick):
            try:
                await part()
            except Exception as e:
                log.exception("Ошибка в откликах (%s), продолжу позже", part.__name__)
                self.alarm(e)

    async def nap(self, seconds: float) -> None:
        """Пауза между проверками. Новая вакансия будит раньше."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._wake.wait(), seconds)
        self._wake.clear()


async def outreach_loop(o: Outreach) -> None:
    """Живёт отдельно: её сбой не мешает ни чтению групп, ни рассылке вакансий."""
    while True:
        try:
            n = await o.recover()
            break
        except Exception:                                # без этой проверки отправлять опасно
            log.exception("Не удалось проверить очередь откликов после запуска, повторю через минуту")
            await asyncio.sleep(60)
    if n:
        log.warning("После запуска неясно, ушли ли отклики: %s — спросил владельца", n)
    ready_at = asyncio.get_running_loop().time() + WARM_UP
    try:
        await o.check_mail()
    except Exception:
        log.exception("Не удалось проверить почту после запуска")
    await asyncio.sleep(max(0.0, ready_at - asyncio.get_running_loop().time()))
    while True:
        await o.tick()
        await o.nap(TICK)


__all__ = ["Outreach", "Options", "outreach_loop"]
