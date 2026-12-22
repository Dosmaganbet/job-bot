"""Срок доступа: экран «Доступ», оплата звёздами Telegram, продление кодом.

По умолчанию всё выключено: доступ без срока, оплаты нет. Включает админ в «🛠 Управление» → «💳 Аренда»."""
from __future__ import annotations

import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, LabeledPrice, Message, PreCheckoutQuery

from ..db import Database, User
from ..service import VacancyService
from ..theme import EFFECT_PARTY, day_word
from . import keyboards as kb
from .common import Expired, Registered, answer_effect, show

log = logging.getLogger(__name__)

router = Router(name="pay")
router.message.filter(Registered(True))
router.callback_query.filter(Registered(True))

# Для тех, у кого доступ закончился: на всё остальное отвечаем экраном «Доступ»
expired = Router(name="expired")
expired.message.filter(Expired())
expired.callback_query.filter(Expired())

PAY_DAYS = 30
PAYLOAD = f"access:{PAY_DAYS}"
CODE = r"^\s*[0-9A-Fa-f]{8}\s*$"


class Code(StatesGroup):
    waiting = State()


@router.callback_query(F.data == "pay:home")
async def access_open(call: CallbackQuery, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    text, markup = service.access_view(me)
    markup.inline_keyboard.append([kb.HOME])
    await show(call, text, markup)


# ---------- код ----------
@router.callback_query(F.data == "pay:code")
async def code_ask(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Code.waiting)
    await call.answer()
    await call.message.answer("🎟 Отправьте код — 8 букв и цифр.")


async def use_code(message: Message, code: str, state: FSMContext, db: Database, me: User,
                   service: VacancyService) -> bool:
    if not await db.use_invite(code, me.id, me.name):
        return False
    await state.clear()
    await say_extended(message, await db.get_user(me.id), service)
    return True


async def say_extended(message: Message, me: User, service: VacancyService) -> None:
    text, _ = service.access_view(me)
    await answer_effect(message, f"🎉 <b>Готово, спасибо!</b>\n\n{text}", EFFECT_PARTY,
                        kb.markup([[kb.btn("👀 Смотреть вакансии", "b:l:auto:0", kb.BLUE)], [kb.HOME]]))


@router.message(CommandStart(deep_link=True, magic=F.args.regexp(CODE)))
async def start_code(message: Message, command: CommandObject, state: FSMContext, db: Database, me: User,
                     service: VacancyService) -> None:
    if not await use_code(message, command.args, state, db, me, service):
        await message.answer("Этот код уже использован или не существует.",
                             reply_markup=kb.markup([[kb.HOME]]))


@router.message(Code.waiting, F.text & ~F.text.in_(kb.MENU_TEXTS) & ~F.text.startswith("/"))
@expired.message(F.text.regexp(CODE))
async def code_text(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    if not await use_code(message, message.text, state, db, me, service):
        await message.answer("Код не подошёл 😕 Проверьте его или попросите новый.")


# ---------- оплата звёздами ----------
@router.callback_query(F.data == "pay:buy")
async def buy(call: CallbackQuery, bot: Bot, me: User, service: VacancyService) -> None:
    if not service.stars_price:
        return await call.answer("Оплата сейчас выключена. Напишите админу.", show_alert=True)
    if not me.access_until:
        return await call.answer("У вас доступ без ограничения срока 🙂", show_alert=True)
    await call.answer()
    await bot.send_invoice(call.from_user.id, title=f"Доступ на {PAY_DAYS} {day_word(PAY_DAYS)}",
                           description="Поиск вакансий 24/7, оценка AI, отклики и подготовка к собеседованиям.",
                           payload=PAYLOAD, currency="XTR", provider_token="",
                           prices=[LabeledPrice(label=f"{PAY_DAYS} дней", amount=service.stars_price)])


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery, db: Database, service: VacancyService) -> None:
    """Последняя проверка перед списанием: счёт мог устареть (цена изменилась, доступ стал бессрочным)."""
    me = await db.get_user(query.from_user.id)
    ok = (query.invoice_payload == PAYLOAD and query.currency == "XTR" and bool(service.stars_price)
          and query.total_amount == service.stars_price and me is not None and bool(me.access_until))
    await query.answer(ok=ok, error_message=None if ok else "Этот счёт устарел. Откройте «Доступ» и запросите новый.")


@router.message(F.successful_payment)
async def paid(message: Message, db: Database, me: User, service: VacancyService) -> None:
    p = message.successful_payment
    if not await db.add_payment(p.telegram_payment_charge_id, me.id, p.total_amount, PAY_DAYS):
        return
    await db.extend_access(me.id, PAY_DAYS)
    log.info("Оплата: пользователь %s, %s звёзд", me.id, p.total_amount)
    service.tell_admin(f"💳 <b>Оплата: {p.total_amount} ⭐️</b>\n{escape(me.name)} — ещё {PAY_DAYS} дней доступа")
    await say_extended(message, await db.get_user(me.id), service)


@router.message(Command("paysupport"))
async def pay_support(message: Message, service: VacancyService) -> None:
    markup = kb.link_button("💬 Написать админу", f"https://t.me/{service.admin_username}") \
        if service.admin_username else None
    await message.answer("💳 <b>Вопросы об оплате</b>\n\nНапишите администратору: он проверит платёж, продлит доступ "
                         "или вернёт звёзды.", reply_markup=markup)


# ---------- доступ закончился ----------
@expired.message()
async def expired_message(message: Message, state: FSMContext, me: User, service: VacancyService) -> None:
    await state.clear()
    text, markup = service.access_view(me)
    await message.answer(text, reply_markup=markup)


@expired.callback_query()
async def expired_button(call: CallbackQuery, me: User, service: VacancyService) -> None:
    text, markup = service.access_view(me)
    await call.answer("Доступ закончился")
    await call.message.answer(text, reply_markup=markup)
