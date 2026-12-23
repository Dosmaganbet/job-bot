"""Отклики от имени владельца: кого выбрать, что написать, когда отправить.

Три пути к отправке, очередь одна:
* пачка — раз в день бот готовит отклики, владелец нажимает «🚀 Отправить все»;
* карточка — кнопка «🚀 Откликнуться» под любой вакансией;
* автомат (по умолчанию выключен) — только оценка 9–10, за 30 минут до отправки предупреждает.

Статусы в базе: draft (черновик) → approved (одобрен) → sending (отправляется) → sent (отправлен);
error (не вышло) и cancelled (отменён) — конец. «Отправляется» записывается ДО отправки. Если бот упал
или связь пропала в эту секунду, отклик так и остаётся в «отправляется», а бот спрашивает владельца, ушёл ли он.
Сам он второй раз не отправит никогда.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import secrets
import time
import zlib
from dataclasses import asdict, dataclass, fields
from html import escape

from .ai import AIUnavailable, Analysis
from .bot.keyboards import BLUE, GREEN, RED, btn, markup, url_btn
from .cv import CV_NAME, LANGS, CvStore
from .db import APPLICATION_STATUSES, Application, StoredMessage, User
from .formatting import brief, find_contact, good_url
from .messenger import Busy, Messenger, Person, Refused, Restricted
from .reply import language, original, problem, sentences, telegram_names, utf16, with_cv_phrase
from .sender import Outgoing
from .service import VacancyService, plural

log = logging.getLogger(__name__)

SEND_FROM, SEND_TO = 10, 19         # отправляем только с 10:00 до 19:00 по Астане
PAUSE = (120, 300)                  # случайная пауза между откликами, секунд
LIMIT_DEFAULT, LIMIT_MAX = 5, 10    # откликов в день на всё вместе
AUTO_LIMIT = 3                      # ... из них автомат
PACK_SCORE, AUTO_SCORE = 8, 9       # с какой оценки брать
MAX_AGE_DAYS = 3                    # вакансии старше не берём
CONTACT_DAYS = 60                   # одному человеку — не чаще
AUTO_DELAY = 30 * 60                # автомат предупреждает за столько секунд
AUTO_EVERY = 10 * 60                # как часто автомат ищет вакансии
PACK_LAST_HOUR = 22                 # позже пачку не присылаем, если бот был выключен
PACK_RETRY = 10 * 60                # AI перегружен — пробуем собрать пачку снова
HAND_MAX = 5                        # сколько откликов «почта, телефон, сайт» готовить за раз
ANALYZE_MAX = 12                    # сколько вакансий разобрать через AI ради контакта
CHECK_TIMEOUT, SEND_TIMEOUT = 150, 240       # короткие FloodWait (до 2 минут) Telethon пережидает сам
NET_RETRY, NET_TRIES = 300, 3       # нет связи до отправки: повторить через 5 минут, всего 3 раза
WARM_UP = 60                        # после запуска сначала разбираем нажатые кнопки (вдруг там «Отмена»)
TICK = 15
RETELL, LOST_MAX = 300, 30          # не дошло сообщение владельцу — повторяем раз в 5 минут, помним последние 30

SENTENCES_MAX = 7                   # просим 3–5 предложений, ещё два — приветствие и «резюме приложено»
NAME_MAX = 40                       # сколько знаков имени показать в пометке «ТЕСТ»

UNSURE = "unsure"
LIMITED = "Telegram ограничил аккаунт"
KEY, PACK_DAY = "outreach", "outreach_pack_day"
HOME = "n:otk:home"
ALARM_EVERY = 6 * 3600              # об одинаковых сбоях — не чаще


@dataclass
class Options:
    """Настройки раздела. Хранятся в базе одной строкой, в .env ничего добавлять не нужно."""
    test: bool = True               # тестовый режим: всё уходит владельцу в «Избранное»
    auto: bool = False
    limit: int = LIMIT_DEFAULT
    hour: int = 18                  # во сколько присылать пачку
    stop: str = ""                  # почему всё остановлено; пусто — работает
    next_at: int = 0                # не раньше этого времени следующий отклик (пауза)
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
    score: int
    title: str


def contact_label(a: Application | Found) -> str:
    return f"@{a.contact}" if a.kind == "telegram" else a.contact


class Outreach:
    def __init__(self, service: VacancyService, messenger: Messenger, cv: CvStore, rnd: random.Random | None = None):
        self.service = service
        self.db = service.db
        self.owner = service.admin_id
        self.messenger = messenger
        self.cv = cv
        self.rnd = rnd or random.SystemRandom()
        self.opt = Options()
        self._flights: set[asyncio.Task] = set()      # запросы к Telegram, которые идут прямо сейчас
        self._pack_lock = asyncio.Lock()
        self._auto_at = 0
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
        self.opt.limit = max(1, min(LIMIT_MAX, self.opt.limit))
        self.opt.hour = self.opt.hour if 0 <= self.opt.hour <= 23 else Options.hour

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

    def work_time(self) -> bool:
        return SEND_FROM <= self.service.local_hour() < SEND_TO

    async def used_today(self, mode: str = "") -> int:
        return await self.db.count_attempts(self.owner, self.day_start(), self.opt.test, mode)

    def clock_text(self, at: int) -> str:
        return time.strftime("%H:%M", time.gmtime(at + self.service.tz_offset * 3600))

    async def eta(self) -> str:
        """Когда уйдут одобренные отклики — простыми словами."""
        if not self.messenger.ready:
            return "Уйдут, как только восстановится связь с вашим аккаунтом Telegram."
        if not self.cv.any():
            return "Уйдут, когда загрузите резюме: «⚙️ Настройки» → «📎 Моё резюме»."
        if await self.used_today() >= self.opt.limit:
            return f"На сегодня лимит ({self.opt.limit}) исчерпан: продолжу завтра с {SEND_FROM}:00."
        if not self.work_time():
            day = "сегодня" if self.service.local_hour() < SEND_FROM else "завтра"
            return f"Отправляю только с {SEND_FROM}:00 до {SEND_TO}:00: начну {day} в {SEND_FROM}:00."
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
    async def find(self, min_score: int, deep: bool) -> list[Found]:
        """Вакансии, на которые стоит откликнуться: лучшие — первыми.
        deep=True — можно спросить AI об оценке и контакте, False — только то, что уже разобрано."""
        user = await self.user()
        if user is None or user.paused or not self.service.ai_on:
            return []
        service, db = self.service, self.db
        flt = await db.get_filter(self.owner)
        msgs = await service.matching(flt, days=MAX_AGE_DAYS, skip=await db.disliked_hashes(self.owner))
        if deep:
            await service.batch_scores(user, msgs[::-1])
        applied = await db.applied_messages(self.owner)
        skip = {m.text_hash for m in applied} | {(m.chat_id, m.message_id) for m in applied}
        skip |= await db.decided_vacancies(self.owner, self.opt.test)
        busy = await self.busy_contacts()
        budget, out = ANALYZE_MAX, []
        for m in msgs:
            if m.text_hash in skip or (m.chat_id, m.message_id) in skip or m.date < self.now() - MAX_AGE_DAYS * 86400:
                continue
            info = await service.cached_info(m, user)
            score = info.scores.get(self.owner, (None, ""))[0] if info else None
            if score is None or score < min_score:
                continue
            if await db.get_ai(m.text_hash) is None:              # оценка есть, а контакта ещё нет
                if not deep or budget <= 0:
                    continue
                budget -= 1
                info = await service.ai_info(m, {user.id: user})
                if await db.get_ai(m.text_hash) is None:
                    continue
            if info.scam or not service.passes_ai(user, info) or not service.passes_salary(user, info, m.text):
                continue
            got = self.contact_of(m, info)
            if got and not (got[0] == "telegram" and got[1] in busy):
                out.append(Found(m, *got, score, brief(m, info).title))
        out.sort(key=lambda f: (f.score, f.m.date), reverse=True)
        seen, unique = set(), []
        for f in out:                                             # две вакансии одного человека — берём лучшую
            if f.kind != "telegram" or f.contact not in seen:
                seen.add(f.contact)
                unique.append(f)
        return unique

    @staticmethod
    def contact_of(m: StoredMessage, info: Analysis | None) -> tuple[str, str] | None:
        """(вид, контакт). Telegram — только если @имя буквально написал автор вакансии: AI может его выдумать
        или прочитать с картинки с ошибкой."""
        c = find_contact(info.contact if info else "")
        if c is None:
            return ("link", m.url) if m.url and good_url(m.url) else None
        if c.kind != "telegram":
            return c.kind, c.value
        name = c.value.lower()
        return ("telegram", name) if name in telegram_names(original(m.text)) else None

    async def busy_contacts(self) -> set[str]:
        """Кому сейчас писать нельзя: писали за последние 60 дней (бот или вы сами) или отклик уже готовится."""
        since = self.now() - CONTACT_DAYS * 86400
        names: set[str] = set()
        for m in await self.db.applied_messages(self.owner, since):
            names |= telegram_names(m.text)
        for a in await self.db.applications(self.owner, *APPLICATION_STATUSES):
            active = a.status in ("draft", "approved")
            wrote = a.status in ("sending", "sent") and a.sent_at >= since and (self.opt.test or not a.test)
            if a.kind == "telegram" and (active or wrote or a.maybe_at >= since):
                names.add(a.contact)
        return names

    # ---------- текст ----------
    async def write(self, user: User, m: StoredMessage, again: bool = False) -> tuple[str, str]:
        """(текст, язык вакансии). Текст, который не прошёл проверку, пишется заново один раз."""
        lang = language(original(m.text) if len(original(m.text)) > 40 else m.text)
        why, long = "", ""
        for attempt in range(2):
            text = await self.service.ai.draft_reply(m.text, user.about, user.name, lang="en" if lang == "en" else "auto",
                                                     again=again or attempt > 0, attached=True)
            text = with_cv_phrase(text, lang)
            why = problem(text, user.about, m.text, lang)
            if not why and (attempt or sentences(text) <= SENTENCES_MAX):
                return text, lang
            long = long or ("" if why else text)
            log.info("Текст отклика пишу заново: %s", why or "слишком длинный")
        if long:
            return long, lang
        raise NoText(why)

    # ---------- пачка ----------
    async def drafts(self) -> list[Application]:
        """Готовые отклики, которые ждут решения владельца, лучшие — первыми."""
        rows = [a for a in await self.db.applications(self.owner, "draft") if a.kind == "telegram"]
        return sorted(rows, key=lambda a: (-(a.score or 0), a.id))

    async def hand(self) -> list[Application]:
        """Почта, телефон, сайт: бот их не отправляет, только показывает готовый текст."""
        return [a for a in await self.db.applications(self.owner, "draft") if a.kind != "telegram"]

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
        """Готовит отклики. Возвращает (новых в Telegram, новых «вручную», всё ли успел AI)."""
        async with self._pack_lock:
            await self.drop_stale()
            user = await self.user()
            found = await self.find(PACK_SCORE, deep=True)
            room = self.opt.limit - len(await self.drafts())
            fresh, hand = 0, 0
            for f in found:
                direct = f.kind == "telegram"
                if (fresh >= room) if direct else (hand >= HAND_MAX):
                    continue
                note = await self.person_problem(f.contact) if direct else ""
                if self.opt.stop:
                    break
                try:
                    text, lang = ("", "ru") if note else await self.write(user, f.m)
                except NoText:
                    continue
                except AIUnavailable:
                    return fresh, hand, False
                row = await self.db.add_application(
                    f.m, self.owner, title=f.title, kind=f.kind, contact=f.contact, text=text, lang=lang, score=f.score,
                    mode="pack", status="error" if note else "draft", test=int(self.opt.test), note=note)
                if row and not note:
                    fresh, hand = fresh + direct, hand + (not direct)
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

    # ---------- решения владельца ----------
    async def approve(self, a: Application) -> str:
        """Черновик → в очередь. Возвращает причину, если нельзя."""
        if self.opt.stop:
            return "Отклики остановлены. Сначала включите их снова в «🚀 Отклики»."
        if a.kind != "telegram":
            return "Сюда бот писать не умеет: откликнитесь сами, текст готов."
        if not self.cv.any():
            return "Сначала загрузите резюме: «⚙️ Настройки» → «📎 Моё резюме»."
        if not a.text.strip():
            return "Текст отклика пустой."
        if await self.db.is_applied(self.owner, a.chat_id, a.message_id):
            return "На эту вакансию вы уже откликнулись."
        if await self.was_contacted(a.contact, 0, self.opt.test, a.id):
            return f"@{a.contact} уже получал ваш отклик за последние {CONTACT_DAYS} дней."
        ok = await self.db.move_application(a.id, "draft", status="approved", test=int(self.opt.test), note="", tries=0,
                                            send_at=self.now())
        return "" if ok else "Этот отклик уже обработан."

    async def was_contacted(self, contact: str, peer_id: int, test: bool, skip_id: int = 0) -> bool:
        since = self.now() - CONTACT_DAYS * 86400
        if await self.db.was_contacted(self.owner, contact, peer_id, since, test, skip_id):
            return True
        return any(contact in telegram_names(m.text) for m in await self.db.applied_messages(self.owner, since))

    async def stop(self, why: str = "вы нажали «Остановить»") -> int:
        """Останавливает всё сразу: одобренное возвращается в черновики, автомат выключается,
        запрос к Telegram обрывается. Возвращает, сколько откликов вернулось в черновики."""
        await self.set(stop=why, auto=False)
        n = 0
        for a in await self.db.applications(self.owner, "approved"):
            n += await self.db.move_application(a.id, "approved", status="draft", send_at=0)
        for task in list(self._flights):
            task.cancel()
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
    async def auto_tick(self) -> None:
        """Находит вакансию с оценкой 9–10, предупреждает владельца и через 30 минут отправляет."""
        t = self.now()
        ends = self.service.local_hour() * 3600 + (t + self.service.tz_offset * 3600) % 3600 + AUTO_DELAY
        if not self.opt.auto or self.opt.stop or t < self._auto_at or not self.messenger.ready or \
                not self.work_time() or ends >= SEND_TO * 3600:
            return
        self._auto_at = t + AUTO_EVERY
        user = await self.user()
        if self.missing(user) or self._pack_lock.locked():
            return
        waiting = await self.queue()
        room = min(self.opt.limit - await self.used_today() - sum(a.status == "approved" for a in waiting),
                   AUTO_LIMIT - await self.used_today("auto") - sum(a.status == "approved" and a.mode == "auto"
                                                                    for a in waiting))
        for f in await self.find(AUTO_SCORE, deep=False):
            if room <= 0 or self.opt.stop or not self.opt.auto:
                return
            if f.kind != "telegram":
                continue
            note = await self.person_problem(f.contact)
            if self.opt.stop:
                return
            try:
                text, lang = ("", "ru") if note else await self.write(user, f.m)
            except NoText:
                continue
            except AIUnavailable:
                return
            if self.opt.stop or not self.opt.auto:
                return
            row = await self.db.add_application(
                f.m, self.owner, title=f.title, kind=f.kind, contact=f.contact, text=text, lang=lang, score=f.score,
                mode="auto", status="error" if note else "draft", test=int(self.opt.test), note=note,
                send_at=self.now() + AUTO_DELAY)
            if row and not note:
                room -= 1
                await self.warn(row)

    async def warn(self, a: Application) -> None:
        """Отклик одобряется и отсчёт 30 минут начинается, только когда предупреждение дошло до владельца.
        Не дошло — остаётся в черновиках: без возможности нажать «Отмена» отправлять нельзя."""
        async def seen() -> None:
            if self.opt.auto and not self.opt.stop:
                await self.db.move_application(a.id, "draft", status="approved", send_at=self.now() + AUTO_DELAY)

        async def unseen() -> None:
            log.warning("Предупреждение автомата не дошло — отклик %s оставляю в черновиках", a.id)

        self.tell(*await self.auto_view(a), on_sent=seen, on_fail=unseen)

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
        """Отправляет не больше одного отклика за раз и только когда можно. Без резюме очередь просто ждёт."""
        t = self.now()
        if self.opt.stop or not self.messenger.ready or not self.cv.any() or not self.work_time() or \
                t < max(self.opt.next_at, self.opt.wait_until) or await self.used_today() >= self.opt.limit:
            return
        auto = await self.used_today("auto") < AUTO_LIMIT
        a = await self.db.next_application(self.owner, t, auto)
        if a:
            await self.deliver(a)

    async def recheck(self, a: Application, test: bool) -> str:
        """Последняя проверка перед отправкой: с момента одобрения всё могло измениться."""
        m = await self.db.get_message(a.chat_id, a.message_id)
        if m is None:
            return "вакансии больше нет в базе"
        if a.contact not in telegram_names(original(m.text)):
            return f"@{a.contact} больше нет в тексте вакансии"
        if await self.db.is_applied(self.owner, a.chat_id, a.message_id):
            return "на эту вакансию вы уже откликнулись"
        if m.text_hash in await self.db.disliked_hashes(self.owner):
            return "вы скрыли эту вакансию"
        if await self.was_contacted(a.contact, 0, test, a.id):
            return f"@{a.contact} уже получал отклик за последние {CONTACT_DAYS} дней"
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
            if a.tries + 1 >= NET_TRIES:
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
        log.info("Отклик %s отправлен%s", a.id, " (тест, в «Избранное»)" if a.test else "")
        title = f"<b>{escape(a.title)}</b>"
        if a.test:
            self.tell(f"🧪 <b>Тест:</b> отклик на {title} лежит у вас в «Избранном». "
                      f"Настоящему получателю @{escape(a.contact)} ничего не отправлено.")
        else:
            self.tell(f"✅ Отклик отправлен: {title} → @{escape(a.contact)}\nЧерез 6 дней спрошу, ответили ли.")
        return True

    async def fail(self, a: Application, why: str, expected: str = "approved") -> None:
        if await self.db.move_application(a.id, expected, status="error", note=why, sent_at=0):
            log.info("Отклик %s не отправлен: %s", a.id, why)
            self.tell(f"⚠️ Не отправил отклик на <b>{escape(a.title)}</b>\n@{escape(a.contact)}: {escape(why)}.",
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
        where = "«Избранное» (это был тест)" if a.test else f"чат с @{escape(a.contact)}"
        self.tell(f"❓ <b>Не знаю, ушёл ли отклик</b>\n{escape(a.title)} → @{escape(a.contact)}\n\nСвязь прервалась в "
                  f"момент отправки. Откройте {where} и посмотрите. Сам я повторять не буду.",
                  [[url_btn("💬 Открыть чат", f"https://t.me/{a.contact}")] if not a.test else [],
                   [btn("✅ Да, ушёл", f"otk:yes:{a.id}", GREEN)],
                   [btn("🔁 Нет, отправить", f"otk:again:{a.id}"), btn("❌ Нет, и не надо", f"otk:lost:{a.id}")]])

    async def recover(self) -> int:
        """После запуска: всё, что было «отправляется», само не повторяем, а спрашиваем владельца."""
        rows = await self.db.applications(self.owner, "sending")
        for a in rows:
            await self.unsure(a.id)
        for a in await self.db.applications(self.owner, "approved"):
            if a.mode == "auto":                         # бот был выключен: дадим время нажать «Отмена»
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
        """Строка списка: должность, компания, зарплата, оценка, контакт."""
        m = await self.db.get_message(a.chat_id, a.message_id)
        icon = self.service.theme_for(await self.user()).score_icon
        head = f"<b>{escape(a.title[:60])}</b>"
        if m:
            head = brief(m, await self.service.cached_info(m)).short(await self.service._link(m))
        points = f"{icon} {a.score} · " if a.score is not None else ""
        _, exact = self.cv.pick(a.lang)
        warn = "" if exact or a.kind != "telegram" else "\n      ⚠️ " + (
            "нет английского резюме, приложу русское" if a.lang == "en" else "нет русского резюме, приложу английское")
        return f"{n}. {points}{head}\n      ✉️ {escape(contact_label(a)[:80])}{warn}"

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
        ready, queue = await self.shown(), (await self.queue())[:LIMIT_MAX]
        rows, lines = [], []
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
            lines.append(f"⏳ <b>В очереди на отправку: {len(queue)}</b>")
            for a in queue:
                unsure = a.status == "sending"
                lines.append(f"• {escape(a.title[:50])} → @{escape(a.contact)}" + (" — ❓ ушёл ли?" if unsure and a.note
                                                                                 else " — отправляется" if unsure else ""))
                rows.append([btn(f"❓ {a.title}"[:40], f"otk:see:{a.id}") if unsure else
                             btn(f"❌ Не отправлять: {a.title}"[:40], f"otk:no:{a.id}")])
            lines.append(await self.eta())
        if not lines:
            lines = [f"{theme.garland}🚀 <b>Готовые отклики</b>", "",
                     f"Пока пусто. Каждый день в {self.opt.hour:02d}:00 я собираю вакансии с оценкой от {PACK_SCORE} и "
                     "пишу отклики. Можно не ждать и подобрать прямо сейчас."]
        if not self.opt.stop:
            if ready:
                if self.opt.test:
                    lines += ["", "🧪 <i>Тестовый режим: всё уйдёт вам в «Избранное», а не работодателям.</i>"]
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
        """Контакт — почта, телефон или сайт: показываем, а откликается владелец сам."""
        items = (await self.hand())[:LIMIT_MAX]
        if not items:
            return ("📇 <b>Откликнуться самому</b>\n\nПока пусто. Здесь появятся вакансии, где просят писать на почту, "
                    "звонить или заполнить форму на сайте.", markup([[self.stop_button()], [btn("‹ Отклики", "otk:home")]]))
        n = len(items)
        lines = [f"📇 <b>Откликнуться самому · {n}</b>", "Здесь почта, телефон или сайт. Туда я не пишу, но тексты готовы.", ""]
        rows = []
        for i, a in enumerate(items, 1):
            lines.append(await self.line(i, a))
            rows.append([btn(f"{i}. 👁 Текст и контакт", f"otk:see:{a.id}"), btn("❌ Убрать", f"otk:del:{a.id}")])
        return "\n".join(lines), markup(rows + [[self.stop_button()], [btn("‹ Отклики", "otk:home")]])

    async def auto_view(self, a: Application) -> tuple[str, object]:
        """За 30 минут до отправки: вакансия, текст, кому, «Отмена» и «Отправить сейчас»."""
        test = "\n🧪 <i>Тестовый режим: уйдёт вам в «Избранное».</i>" if a.test or self.opt.test else ""
        text = (f"🤖 <b>Автомат: отправлю в {self.clock_text(a.send_at)}</b>\n\n{await self.line(1, a)}\n"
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
        for part in (self.retell_tick, self.send_tick, self.auto_tick, self.pack_tick):
            try:
                await part()
            except Exception as e:
                log.exception("Ошибка в откликах (%s), продолжу позже", part.__name__)
                self.alarm(e)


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
    await asyncio.sleep(WARM_UP)
    while True:
        await o.tick()
        await asyncio.sleep(TICK)


__all__ = ["Outreach", "Options", "outreach_loop"]
