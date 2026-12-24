"""Сборка приложения: бот + читатель + очередь отправки + фоновые задачи."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import signal
import sqlite3
import time
from html import unescape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramUnauthorizedError,
)
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import GetUpdates
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    ErrorEvent,
    FSInputFile,
    LinkPreviewOptions,
)

from .ai import SmartAI, build_llm
from .bot import admin, feed, newyear, pay, search, user
from .bot import keyboards as kb
from .bot import outreach as outreach_screens
from .bot.common import ASSETS, NEWYEAR, WELCOME, UserMiddleware
from .bot.keyboards import link_button, main_menu, menu_version, without_links
from .config import Settings
from .cv import CvStore
from .db import Database, now
from .feeds import feeds_loop, seed_feeds
from .mailer import Mailer
from .maintenance import Liveness, backup_loop, healthcheck_loop
from .messenger import Messenger
from .outreach import Outreach, outreach_loop
from .reader import Reader, UnavailableReader
from .sender import Outgoing, Sender
from .service import DELIVERY_HOURS, VacancyService
from .theme import EFFECT_PARTY

log = logging.getLogger(__name__)

HEARTBEAT_EVERY = 60
CONNECT_RETRY = 5          # Telegram не ответил при запуске: через сколько секунд повторить (дальше — вдвое дольше)
CLEANUP_EVERY = 6 * 3600


def build_dispatcher(**deps) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage(), **deps)
    dp.message.filter(F.chat.type == "private")          # в группах бот молчит
    dp.message.outer_middleware(UserMiddleware())
    dp.callback_query.outer_middleware(UserMiddleware())
    dp.errors.register(on_error)
    # Порядок важен: админ, отклики владельца, оплата, вход по коду, «доступ закончился», потом экраны; user — последний,
    # в нём обработчик «любой текст — это описание поиска»
    routers = (admin.router, outreach_screens.router, pay.router, user.gate, pay.expired, newyear.router,
               search.router, feed.router, user.router)
    for r in routers:
        r._parent_router = None  # позволяет собрать диспетчер повторно (нужно для автотестов)
    dp.include_routers(*routers)
    return dp


async def on_error(event: ErrorEvent) -> bool:
    """Непредвиденная ошибка в обработчике: пишем в лог, человеку — понятный ответ вместо тишины."""
    e, update = event.exception, event.update
    if isinstance(e, TelegramForbiddenError):            # заблокировал бота, пока мы отвечали
        return True
    if isinstance(e, TelegramNetworkError):
        log.warning("Нет связи с Telegram: %s", e)
        return True
    log.error("Ошибка в обработчике", exc_info=e)
    with contextlib.suppress(Exception):
        if update.callback_query:
            await update.callback_query.answer("Что-то пошло не так 😕 Попробуйте ещё раз.", show_alert=True)
        elif update.message:
            await update.message.answer("Что-то пошло не так 😕 Попробуйте ещё раз или откройте /menu.")
    return True


async def send_item(bot: Bot, item: Outgoing) -> None:
    """Отправляет сообщение из очереди. Мелкая ошибка в оформлении не должна стоить человеку вакансии:
    не прошли картинка, ссылка в кнопке или разметка — отправляем проще."""
    markup = item.markup or (link_button("🔗 Открыть оригинал", item.link) if item.link else None)
    if item.photo or item.effect:
        try:
            if item.photo:
                await bot.send_photo(item.chat_id, item.photo, caption=item.text, reply_markup=markup,
                                     message_effect_id=item.effect)
            else:
                await bot.send_message(item.chat_id, item.text, reply_markup=markup, message_effect_id=item.effect)
            return
        except (TelegramBadRequest, FileNotFoundError) as e:
            log.info("Картинка или эффект не отправились (%s) — отправляю без них", e)
    try:
        await bot.send_message(item.chat_id, item.text, reply_markup=markup)
    except TelegramBadRequest as e:
        why = str(e).lower()
        if "button" in why:
            log.warning("Telegram не принял ссылку в кнопке (%s) — отправляю без неё", e)
            await bot.send_message(item.chat_id, item.text, reply_markup=without_links(markup))
        elif "parse" in why or "too long" in why:
            log.warning("Telegram не принял разметку (%s) — отправляю простым текстом", e)
            plain = unescape(re.sub(r"<[^>]+>", "", item.text))[:4000]
            await bot.send_message(item.chat_id, plain, reply_markup=markup, parse_mode=None)
        else:
            raise


async def heartbeat(db: Database, started_at: int, live: Liveness | None = None) -> None:
    while True:
        try:
            await db.heartbeat(started_at)
            if live:
                live.touch("база")
        except Exception:
            log.exception("Не удалось записать отметку «онлайн»")
        await asyncio.sleep(HEARTBEAT_EVERY)


async def cleanup(db: Database, days: int) -> None:
    while True:
        try:
            n = await db.cleanup(days)
            if n:
                log.info("Удалено старых сообщений из базы: %s", n)
        except Exception:
            log.exception("Ошибка при очистке базы")
        await asyncio.sleep(CLEANUP_EVERY)


async def morning_tick(db: Database, service: VacancyService, settings: Settings) -> None:
    """Раз в минуту: то, что не успели разослать, отложенное за ночь и подборки, утренний топ-5, «Ответили?»,
    итоги недели, срок доступа, поздравление с Новым годом. Одно не вышло — остальное всё равно выполняется."""
    day, hour = service.local_day(), service.local_hour()

    async def digests() -> None:
        if hour >= settings.digest_hour and await db.kv_get("digest_day") != day:
            await send_digests(db, service, day)

    async def weekly() -> None:
        weekday = time.gmtime(service.clock() + service.tz_offset * 3600).tm_wday
        if weekday == 6 and hour >= settings.weekly_hour and await db.kv_get("weekly_day") != day:
            await db.kv_set("weekly_day", day)
            for u in (await db.active_users()).values():
                if u.weekly:
                    try:
                        await service.send_weekly(u.id)
                    except Exception:
                        log.exception("Итоги недели для %s не собрались", u.id)

    for what, job in (("неразосланные вакансии", service.resend_unsent), ("отложенное", service.flush_pending),
                      ("топ-5", digests), ("«Ответили?»", service.send_followups),
                      ("срок доступа", service.access_tick), ("Новый год", lambda: newyear.greet_new_year(db, service)),
                      ("итоги недели", weekly)):
        try:
            n = await job()
            if n:
                log.info("Отправлено (%s): %s", what, n)
        except Exception:
            log.exception("Не вышло отправить (%s)", what)


async def send_digests(db: Database, service: VacancyService, day: str) -> None:
    """Топ-5 за сутки. У кого ещё тихие часы — получит, когда они закончатся."""
    waiting = False
    for u in (await db.active_users()).values():
        if not (u.digest and u.profile) or u.delivery in DELIVERY_HOURS or await db.kv_get(f"digest:{u.id}") == day:
            continue
        if u.quiet and service.is_quiet_now(u):
            waiting = True
            continue
        await db.kv_set(f"digest:{u.id}", day)
        await service.send_digest(u.id)
    if not waiting:
        await db.kv_set("digest_day", day)


WHATS_NEW_KEY = "whats_new_v4"


def whats_new(voice: bool, ny: bool) -> str:
    """Подпись к картинке: не длиннее 1024 знаков."""
    say = "напишите или наговорите" if voice else "напишите"
    return ("✨ <b>Большое обновление</b>\n\n"
            f"🎯 <b>Поиск одним сообщением.</b> Просто {say}, какую работу ищете, — остальное настрою сам. "
            "Или выберите профессию и город кнопками.\n"
            "🔎 <b>Вакансии лентой.</b> Главное — сверху, полный текст — по нажатию, листать можно пальцем.\n"
            "✉️ <b>Отклик в два нажатия.</b> AI пишет текст, кнопка открывает чат, и текст уже там.\n"
            "👎 <b>Учусь на ответах.</b> Скажите, что не так, — таких станет меньше.\n"
            "🔔 <b>Как удобно вам.</b> Сразу или подборкой, и свои часы тишины.\n" +
            ("🎄 <b>Новогодний режим.</b> Подарок дня, предсказание и итоги года. Выключить можно в «⚙️ Настройки».\n"
             if ny else "") +
            "\nВаш поиск, избранное и отклики на месте. Меню — внизу 👇")


async def announce_whats_new(db: Database, service: VacancyService) -> None:
    """Один раз после обновления рассказывает всем, что появилось нового, и меняет кнопки внизу."""
    if await db.kv_get(WHATS_NEW_KEY):
        return
    await db.kv_set(WHATS_NEW_KEY, "1")
    voice = service.ai_on and service.ai.has_voice()
    for u in (await db.active_users()).values():
        theme = service.theme_for(u)
        await db.update_user(u.id, menu_ver=menu_version(theme))
        service.sender.put(Outgoing(u.id, whats_new(voice, theme.ny), markup=main_menu(theme), effect=EFFECT_PARTY,
                                    photo=FSInputFile(ASSETS / (NEWYEAR if theme.ny else WELCOME))))


OUTREACH_NEWS_KEY = "whats_new_outreach_mail"


async def announce_outreach(db: Database, service: VacancyService) -> None:
    """Один раз рассказывает владельцу про отклики от его имени (остальным они недоступны)."""
    if not service.admin_id or await db.kv_get(OUTREACH_NEWS_KEY):
        return
    await db.kv_set(OUTREACH_NEWS_KEY, "1")
    service.sender.put(Outgoing(service.admin_id, (
        "🚀 <b>Новое: отклики от вашего имени</b>\n\nНахожу подходящие вакансии, пишу короткое письмо, прикладываю ваше резюме и "
        "отправляю работодателю в Telegram или на почту. Видите это только вы.\n\n"
        "🤖 Автомат может отвечать сразу, как вышла вакансия. Он выключен, пока вы сами его не включите.\n"
        "🧪 Сейчас включён тестовый режим: всё приходит только вам.\n\nНачните с загрузки резюме."),
        markup=kb.markup([[kb.btn("📎 Загрузить резюме", "n:cv:home", kb.BLUE)],
                          [kb.btn("✉️ Как подключить почту", "n:otk:mail")], [kb.btn("🚀 Отклики", "n:otk:home")]])))


REPORT_EVERY = 30      # минут


async def log_work(db: Database) -> None:
    """Строка в лог: по ней сразу видно, что бот не просто запущен, а читает группы и присылает вакансии."""
    log.info("За %s мин: новых сообщений %s, отправлено вакансий %s, ждут отправки %s",
             REPORT_EVERY, *await db.work_since(now() - REPORT_EVERY * 60))


async def morning_loop(db: Database, service: VacancyService, settings: Settings) -> None:
    minute = 0
    while True:
        try:
            await morning_tick(db, service, settings)
            if minute % REPORT_EVERY == 5:          # первый раз — через 5 минут после запуска
                await log_work(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка утренней рассылки")
        minute += 1
        await asyncio.sleep(60)


DESCRIPTION = ("Нахожу работу за вас. Круглосуточно читаю Telegram-группы и сайты с вакансиями и присылаю только то, "
               "что подходит вам: без повторов, спама и мошенников.\n\nПишу отклики и готовлю к собеседованиям.")
SHORT_DESCRIPTION = "Вакансии под вас — сразу, как они выходят."


async def set_commands(bot: Bot, admin_id: int) -> None:
    base = [BotCommand(command="menu", description="🏠 Главное меню"),
            BotCommand(command="jobs", description="🔎 Вакансии"),
            BotCommand(command="search", description="🎯 Мой поиск"),
            BotCommand(command="applied", description="✅ Мои отклики"),
            BotCommand(command="settings", description="⚙️ Настройки"),
            BotCommand(command="help", description="❓ Помощь")]
    await bot.set_my_commands(base, scope=BotCommandScopeDefault())
    if admin_id:
        with contextlib.suppress(TelegramBadRequest):  # если админ ещё не писал боту — не страшно
            await bot.set_my_commands(base + [
                BotCommand(command="admin", description="🛠 Управление ботом"),
                BotCommand(command="invite", description="🎟 Новое приглашение"),
                BotCommand(command="stats", description="📊 Статистика"),
            ], scope=BotCommandScopeChat(chat_id=admin_id))
    # описание бота до нажатия Start: заполняем, только если владелец не написал своё в @BotFather
    if not (await bot.get_my_description()).description:
        await bot.set_my_description(DESCRIPTION)
    if not (await bot.get_my_short_description()).short_description:
        await bot.set_my_short_description(SHORT_DESCRIPTION)


def stop_gently() -> None:
    """При обновлении Docker просит бота остановиться (SIGTERM). Если не слушать, через 10 секунд он убивает бота
    на полуслове, и всё, что ждало отправки, теряется."""
    with contextlib.suppress(NotImplementedError):          # в Windows такого сигнала нет
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)


def watch_polling(bot: Bot, live: Liveness) -> None:
    """Отмечает, что Telegram отвечает на запросы новых сообщений: зависший опрос иначе никто не заметит."""
    async def middleware(make_request, bot: Bot, method):
        result = await make_request(bot, method)
        if isinstance(method, GetUpdates):
            live.touch("Telegram")
        return result
    bot.session.middleware(middleware)


async def run(settings: Settings) -> None:
    stop_gently()
    db = Database(settings.db_path)
    try:
        await db.connect()
        await work(settings, db)
    finally:             # пока база открыта, процесс не завершится: упавший бот висел бы, и Docker его не перезапустил бы
        await db.close()


async def work(settings: Settings, db: Database) -> None:
    bot = Bot(settings.bot_token, default=DefaultBotProperties(
        parse_mode=ParseMode.HTML, link_preview=LinkPreviewOptions(is_disabled=True)))

    async def send(item: Outgoing) -> None:
        await send_item(bot, item)

    async def on_blocked(uid: int) -> None:      # вернётся в бота — поиск включится сам (UserMiddleware)
        await db.update_user(uid, blocked=True, paused=True)

    sender = Sender(send, on_blocked)
    problems: dict[str, float] = {}

    def ai_problem(text: str) -> None:   # не чаще раза в 6 часов на одну проблему
        if time.monotonic() - problems.get(text, -1e9) > 6 * 3600:
            problems[text] = time.monotonic()
            service.notify_admin(text)

    ai = SmartAI(build_llm(settings, on_problem=ai_problem)) if settings.ai_configured else None
    service = VacancyService(db, sender, settings.admin_id, settings.lookback_days, settings.max_backlog,
                             ai=ai, ai_min_score=settings.ai_min_score, tz_offset=settings.tz_offset,
                             quiet_start=settings.quiet_start, quiet_end=settings.quiet_end)
    service.ocr_daily_limit = settings.ocr_daily_limit
    await service.load_options()
    if ai:
        log.info("AI включён: %s", ", ".join(p.name for p in ai.llm.providers))
    else:
        log.info("AI выключен (нет GROQ_API_KEY / GEMINI_API_KEY) — фильтр только по словам")
    try:
        reader = Reader(settings, db, service)
    except sqlite3.DatabaseError:
        status = "файл сессии повреждён — нужен повторный вход (login.bat)"
        log.error("Файл сессии читателя %s.session повреждён. Войдите заново: login.bat "
                  "(на сервере: sudo docker compose run --rm bot python login.py)", settings.session_path.name)
        reader = UnavailableReader(status)
        service.notify_admin("Файл сессии читателя повреждён, вакансии из групп не читаются. "
                             "Войдите заново: login.bat (на сервере: sudo docker compose run --rm bot python login.py)")
    outreach = Outreach(service, Messenger(reader), CvStore(settings.data_dir / "cv"),
                        mailer=Mailer(settings.gmail_address, settings.gmail_app_password))
    await outreach.load()
    dp = build_dispatcher(db=db, settings=settings, service=service, reader=reader, sender=sender, outreach=outreach)

    delay = CONNECT_RETRY
    while True:
        try:
            me = await bot.get_me()
            break
        except (TelegramUnauthorizedError, TelegramNotFound):
            log.error("Неверный BOT_TOKEN в файле .env. Проверьте токен у @BotFather.")
            await bot.session.close()
            return
        except TelegramAPIError as e:             # нет связи, сбой на стороне Telegram, «слишком часто»
            log.warning("Telegram не отвечает (%s). Повтор через %s с", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)
    log.info("Бот @%s запущен", me.username)
    try:
        await set_commands(bot, settings.admin_id)
    except Exception as e:
        log.warning("Не удалось обновить список команд бота — не страшно: %s", e)

    live = Liveness("база", "Telegram")
    watch_polling(bot, live)
    tasks = [
        asyncio.create_task(sender.run(), name="sender"),
        asyncio.create_task(reader.run(), name="reader"),
        asyncio.create_task(heartbeat(db, now(), live), name="heartbeat"),
        asyncio.create_task(cleanup(db, settings.retention_days), name="cleanup"),
        asyncio.create_task(backup_loop(bot, settings, db), name="backup"),
        asyncio.create_task(healthcheck_loop(settings.healthcheck_url, live.alive), name="healthcheck"),
        asyncio.create_task(admin.auto_groups_loop(db, reader), name="auto-groups"),
        asyncio.create_task(morning_loop(db, service, settings), name="morning"),
        asyncio.create_task(feeds_loop(db, service, settings), name="feeds"),
        asyncio.create_task(outreach_loop(outreach), name="outreach"),
    ]
    with contextlib.suppress(Exception):
        await seed_feeds(db)
    sender.put(Outgoing(settings.admin_id, "✅ Бот запущен"))
    try:
        await announce_whats_new(db, service)
        await announce_outreach(db, service)
    except Exception:
        log.exception("Не удалось разослать «Что нового»")
    try:
        while True:
            try:
                await dp.start_polling(bot, handle_signals=False, close_bot_session=False)
                break  # остановлен штатно
            except asyncio.CancelledError:
                raise
            except TelegramUnauthorizedError:
                log.error("Telegram отклонил BOT_TOKEN — бот остановлен.")
                break
            except Exception:
                log.exception("Сбой бота, перезапуск через 10 с")
                await asyncio.sleep(10)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await reader.stop()
        left = await sender.give_back()          # не успели отправить — придёт после запуска
        if left:
            log.info("Не успел отправить вакансий: %s — отправлю после запуска", left)
        await bot.session.close()
        log.info("Бот остановлен")
