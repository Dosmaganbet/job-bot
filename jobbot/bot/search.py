"""«🎯 Мой поиск»: первая настройка из трёх вопросов, правка кнопками, обычным текстом или голосом."""
from __future__ import annotations

from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from .. import presets as P
from ..ai import PROFILE_CHARS, AIUnavailable
from ..db import Database, User
from ..filters import EXCLUDE, INCLUDE, KINDS, REQUIRED, UserFilter, clean_words
from ..salary import fmt_kzt, parse_amount
from ..service import AI_OFF, VacancyService, plural
from ..theme import EFFECT_PARTY
from . import keyboards as kb
from .common import MAX_WORDS_PER_LIST, Registered, refresh_menu, set_buttons, show, typing

router = Router(name="search")
router.message.filter(Registered(True))
router.callback_query.filter(Registered(True))

# Текст, который можно принять как ответ: не кнопка меню и не команда
WORDS = F.text & ~F.text.in_(kb.MENU_TEXTS) & ~F.text.startswith("/")


class Search(StatesGroup):
    text = State()       # ждём описание поиска
    words = State()      # ждём слова для списка
    salary = State()     # ждём сумму


# ---------- первая настройка ----------
STEPS = ("jobs", "where", "level")      # зарплату спрашивать сразу незачем: она есть в «Мой поиск»


def example(service: VacancyService) -> str:
    voice = " или запишите голосовое" if service.ai_on and service.ai.has_voice() else ""
    return (f"💬 Или просто напишите{voice}, например:\n"
            "<i>«Студент, ищу стажировку SOC в Астане или удалённо, от 200к»</i>")


def wizard_view(step: str, data: dict, service: VacancyService, page: int = 0) -> tuple[str, object]:
    n = STEPS.index(step)
    dots = "●" * (n + 1) + "○" * (len(STEPS) - n - 1)
    back = [kb.btn("‹ Назад", f"w:go:{STEPS[n - 1]}")] if n else []
    if step == "jobs":
        jobs = data.get("jobs", [])
        text = (f"{dots}\n<b>Кем хотите работать?</b>\n\nОтметьте одну или несколько профессий.\n\n{example(service)}")
        rows = kb.jobs_rows(jobs, page, "w")
        rows.append([kb.btn(f"Дальше › · выбрано {len(jobs)}" if jobs else "Дальше ›", "w:go:where",
                            kb.BLUE if jobs else None)])
    elif step == "where":
        text = (f"{dots}\n<b>Где искать?</b>\n\nМожно несколько городов и «Удалённо» вместе. "
                "Вакансии, где город не указан, тоже покажу.")
        rows = kb.cities_rows(data.get("cities", []), bool(page), "w")
        rows.append(back + [kb.btn("Дальше ›", "w:go:level", kb.BLUE)])
    else:
        text = f"{dots}\n<b>Какой у вас опыт?</b>\n\nЧтобы не присылать то, куда пока не возьмут, или слишком простое."
        rows = kb.levels_rows(data.get("level", ""), "w") + [back]
    return text, kb.markup(rows)


async def begin_setup(event: Message | CallbackQuery, state: FSMContext, service: VacancyService) -> None:
    await state.clear()
    await state.update_data(jobs=[], cities=[], level="", wizard=True)
    text, markup = wizard_view("jobs", {}, service)
    await show(event, text, markup)


@router.callback_query(F.data == "w:start")
async def wizard_start(call: CallbackQuery, state: FSMContext, service: VacancyService) -> None:
    await begin_setup(call, state, service)


@router.callback_query(F.data.startswith("w:"))
async def wizard(call: CallbackQuery, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    data = await state.get_data()
    if not data.get("wizard"):          # бот перезапускался — начинаем с первого шага
        await begin_setup(call, state, service)
        return
    _, act, *args = call.data.split(":")
    toast = None
    page = 0
    step = "jobs"
    if act == "j" and args[0] in P.JOB:
        jobs = list(data["jobs"])
        jobs.remove(args[0]) if args[0] in jobs else jobs.append(args[0])
        data["jobs"], page = jobs, int(args[1])
    elif act == "jp":
        page = int(args[0])
    elif act == "c":
        cities = list(data["cities"])
        if args[0] == "any":
            cities = []
        elif args[0] in P.CITY:
            cities.remove(args[0]) if args[0] in cities else cities.append(args[0])
        data["cities"], step, page = cities, "where", int(args[1])
    elif act == "cp":
        step, page = "where", int(args[0])
    elif act == "l":
        if not data["jobs"]:
            return await call.answer("Отметьте хотя бы одну профессию или напишите, что ищете", show_alert=True)
        await call.answer()
        await state.update_data(level=args[0] if args[0] in P.LEVEL else "")
        return await finish_wizard(call.message, state, db, me, service)
    elif act == "go" and args[0] in STEPS:
        step = args[0]
        if step != "jobs" and not data["jobs"]:
            return await call.answer("Отметьте хотя бы одну профессию или напишите, что ищете", show_alert=True)
    await state.update_data(jobs=data["jobs"], cities=data["cities"], level=data["level"])
    text, markup = wizard_view(step, data, service, page)
    await show(call, text, markup, toast)


async def finish_wizard(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    data = await state.get_data()
    await state.clear()
    level = data.get("level", "")
    await db.replace_words(me.id, {INCLUDE: P.words_for(data["jobs"]),
                                   EXCLUDE: list(P.LEVEL[level].exclude) if level else [], REQUIRED: []})
    await db.update_user(me.id, cities=",".join(data["cities"]), level=level, wish="", tuned=True,
                         min_score=0 if me.min_score == AI_OFF else me.min_score, paused=False)
    await setup_done(message, db, me.id, service)


async def setup_done(message: Message, db: Database, uid: int, service: VacancyService) -> None:
    """Общий конец любой настройки: итог, кнопки меню внизу и сразу — что уже нашлось."""
    await service.refresh_profile(uid)
    me = await db.get_user(uid)
    flt = await db.get_filter(uid)
    await refresh_menu(message, me, service, db,
                       "🎉 <b>Готово, поиск включён!</b>\n\n" + "\n".join(summary_lines(me, flt)) +
                       "\n\nНовые вакансии буду присылать сам. Меню — внизу 👇", EFFECT_PARTY)
    n = len(await service.matching(flt))
    if n:
        await message.answer(f"👀 За последнюю неделю уже {plural(n, 'есть', 'есть', 'есть')} <b>{n} "
                             f"{plural(n)}</b> по вашему запросу." +
                             (" AI оценит их и покажет лучшие." if me.profile else ""),
                             reply_markup=kb.markup([[kb.btn("👀 Смотреть", "b:l:auto:0", kb.BLUE)]]))
    else:
        await message.answer("За последнюю неделю таких вакансий не было. Как только появится — сразу пришлю.\n"
                             "Чтобы находилось больше, добавьте профессию или город.",
                             reply_markup=kb.markup([[kb.btn("🎯 Расширить поиск", "s:home", kb.BLUE)]]))


# ---------- экран «Мой поиск» ----------
def words_line(words: list[str], limit: int = 12) -> str:
    shown = ", ".join(f"<code>{escape(w)}</code>" for w in words[:limit])
    return shown + (f" и ещё {len(words) - limit}" if len(words) > limit else "")


def shown_cities(flt: UserFilter) -> list[str]:
    """Города из «📍 Где», а у тех, кто настраивал раньше, — из слов «Обязательно»."""
    return flt.cities or P.split_places(flt.required)[0]


def summary_lines(me: User, flt: UserFilter) -> list[str]:
    jobs = P.selected_jobs(flt.include)
    extra = P.extra_words(flt.include)
    lines = []
    if jobs:
        lines.append("💼 " + ", ".join(j.name for j in jobs))
    if extra:
        lines.append(("➕ Ещё слова: " if jobs else "🔍 Слова: ") + words_line(extra))
    lines.append("📍 " + (P.city_names(shown_cities(flt)).capitalize() if shown_cities(flt) == [P.REMOTE]
                         else P.city_names(shown_cities(flt)) or "Где угодно"))
    if rest := P.split_places(flt.required)[1]:
        lines.append("📌 Обязательно: " + words_line(rest))
    if me.level in P.LEVEL:
        lines.append(P.LEVEL[me.level].label)
    if me.min_salary:
        lines.append(f"💰 От {fmt_kzt(me.min_salary)}")
    hides = [h for h in P.HIDES if P.hide_selected(h, flt.exclude) and h.id not in ("lead", "intern")]
    known = {w for h in hides for w in h.words} | P.LEVEL_WORDS
    hidden = [h.label.split(" ", 1)[1].lower() for h in hides] + [w for w in flt.exclude if w not in known]
    if hidden:
        lines.append("🚫 Не показываю: " + escape(", ".join(hidden[:10])) + ("…" if len(hidden) > 10 else ""))
    return lines


async def search_view(db: Database, uid: int, service: VacancyService) -> tuple[str, object]:
    me = await db.get_user(uid)
    flt = await db.get_filter(uid)
    if flt.is_empty():
        return ("🎯 <b>Мой поиск</b>\n\nПока не настроен. Это три коротких вопроса — или одно сообщение.\n\n" +
                example(service), kb.markup([[kb.btn("🚀 Настроить", "w:start", kb.BLUE)], [kb.HOME]]))
    lines = ["🎯 <b>Мой поиск</b>", ""]
    if me.wish:
        lines += [f"<blockquote expandable>💬 {escape(me.wish)}</blockquote>", ""]
    lines += summary_lines(me, flt)
    if service.ai_on:
        fit = next((label for label, v in kb.FITS if v == me.min_score), "⚖️ Обычная")
        lines.append(f"{fit.split(' ', 1)[0]} Точность: {fit.split(' ', 1)[1].lower()}")
    n = len(await service.matching(flt))
    lines += ["", f"За неделю подходит: <b>{n} {plural(n)}</b>" +
              (", AI выбирает из них лучшие" if me.profile and n else "")]
    if not n:
        lines.append("Маловато. Добавьте профессию или город — число сразу изменится.")
    return "\n".join(lines), kb.search_kb(service.ai_on)


@router.message(Command("search"))
@router.message(F.text.in_(kb.SEARCH_TEXTS))
async def search_text(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    await state.clear()
    text, markup = await search_view(db, me.id, service)
    await show(message, text, markup)


@router.callback_query(F.data == "s:home")
async def search_home(call: CallbackQuery, state: FSMContext, db: Database, me: User,
                      service: VacancyService) -> None:
    await state.clear()
    text, markup = await search_view(db, me.id, service)
    await show(call, text, markup)


async def count_line(db: Database, uid: int, service: VacancyService) -> str:
    n = len(await service.matching(await db.get_filter(uid)))
    return f"\n\nЗа неделю подходит: <b>{n} {plural(n)}</b>"


# --- кем ---
async def jobs_view(db: Database, uid: int, service: VacancyService, page: int) -> tuple[str, object]:
    selected = [j.id for j in P.selected_jobs((await db.get_filter(uid)).include)]
    return ("💼 <b>Кем хотите работать?</b>\n\nНажмите, чтобы добавить или убрать. Слова на русском, казахском и "
            "английском подставлю сам." + await count_line(db, uid, service),
            kb.markup(kb.jobs_rows(selected, page, "s") + [[kb.BACK_SEARCH]]))


@router.callback_query(F.data == "s:jobs")
@router.callback_query(F.data.startswith("s:jp:"))
async def jobs_open(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    page = int(call.data.split(":")[2]) if call.data.startswith("s:jp:") else 0
    text, markup = await jobs_view(db, me.id, service, page)
    await show(call, text, markup)


@router.callback_query(F.data.startswith("s:j:"))
async def job_toggle(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    _, _, jid, page = call.data.split(":")
    job = P.JOB.get(jid)
    if job is None:
        return await call.answer()
    include = (await db.get_filter(me.id)).include
    toast = None
    if P.job_selected(job, set(include)):
        drop = P.words_to_remove(job, include)
        if len(drop) >= len(include):
            return await call.answer("Это единственная профессия в поиске. Сначала добавьте другую.", show_alert=True)
        await db.remove_words(me.id, INCLUDE, drop)
    elif len(include) + len(job.words) > MAX_WORDS_PER_LIST:
        return await call.answer("Выбрано уже много профессий — уберите лишние, чтобы добавить эту.", show_alert=True)
    else:
        await db.add_words(me.id, INCLUDE, list(job.words))
        toast = f"{job.emoji} Добавил"
    await db.update_user(me.id, tuned=True)
    await service.refresh_profile(me.id)
    text, markup = await jobs_view(db, me.id, service, int(page))
    await show(call, text, markup, toast)


# --- где ---
async def where_view(db: Database, uid: int, service: VacancyService, full: bool) -> tuple[str, object]:
    chosen = shown_cities(await db.get_filter(uid))
    return ("📍 <b>Где искать?</b>\n\nМожно несколько городов и «Удалённо» вместе. Вакансии только из других городов "
            "скрываю, а где город не указан — показываю." + await count_line(db, uid, service),
            kb.markup(kb.cities_rows(chosen, full, "s") + [[kb.BACK_SEARCH]]))


@router.callback_query(F.data == "s:where")
@router.callback_query(F.data.startswith("s:cp:"))
async def where_open(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    full = call.data.startswith("s:cp:") and call.data.endswith("1")
    text, markup = await where_view(db, me.id, service, full)
    await show(call, text, markup)


@router.callback_query(F.data.startswith("s:c:"))
async def city_toggle(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    _, _, cid, full = call.data.split(":")
    flt = await db.get_filter(me.id)
    chosen = list(shown_cities(flt))
    if cid == "any":
        chosen = []
    elif cid in P.CITY:
        chosen.remove(cid) if cid in chosen else chosen.append(cid)
    geo_words = [w for w in flt.required if P.city_of_word(w)]      # старые «Обязательно: астана» — теперь здесь
    if geo_words:
        await db.remove_words(me.id, REQUIRED, geo_words)
    await db.update_user(me.id, cities=",".join(chosen), tuned=True)
    await service.refresh_profile(me.id)
    text, markup = await where_view(db, me.id, service, full == "1")
    await show(call, text, markup)


# --- опыт ---
@router.callback_query(F.data == "s:level")
async def level_open(call: CallbackQuery, me: User) -> None:
    await show(call, "🎓 <b>Какой у вас опыт?</b>\n\nЧтобы не присылать то, куда пока не возьмут, или слишком простое.",
               kb.markup(kb.levels_rows(me.level, "s") + [[kb.BACK_SEARCH]]))


@router.callback_query(F.data.startswith("s:l:"))
async def level_set(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    level = call.data.split(":")[2]
    level = level if level in P.LEVEL else ""
    if level != me.level:
        if me.level:                          # убираем только то, что поставили сами вместе с прошлым выбором
            await db.remove_words(me.id, EXCLUDE, list(P.LEVEL[me.level].exclude))
        if level:
            clash = P.LEVEL_WORDS - set(P.LEVEL[level].exclude)
            await db.remove_words(me.id, EXCLUDE, sorted(clash))
            await db.add_words(me.id, EXCLUDE, list(P.LEVEL[level].exclude))
        await db.update_user(me.id, level=level, tuned=True)
        await service.refresh_profile(me.id)
    text, markup = await search_view(db, me.id, service)
    await show(call, text, markup, "Сохранил")


# --- зарплата ---
@router.callback_query(F.data == "s:pay")
async def pay_open(call: CallbackQuery, me: User) -> None:
    await show(call, "💰 <b>Зарплата не ниже</b>\n\nВакансии с суммой ниже не пришлю. Где зарплата не указана — "
                     "пришлю. Доллары и рубли пересчитываю в тенге.",
               kb.markup(kb.salary_rows(me.min_salary, "s") + [[kb.BACK_SEARCH]]))


async def ask_salary(message: Message, me: User) -> None:
    await message.answer("💰 Напишите сумму в тенге в месяц, например <code>250000</code> или <code>250к</code>.\n"
                         "<code>0</code> — не важно.")


@router.callback_query(F.data.startswith("s:m:"))
async def pay_set(call: CallbackQuery, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    value = call.data.split(":")[2]
    if value == "own":
        await state.set_state(Search.salary)
        await call.answer()
        return await ask_salary(call.message, me)
    await db.set_min_salary(me.id, int(value))
    service.forget_feed(me.id)
    text, markup = await search_view(db, me.id, service)
    await show(call, text, markup, "Сохранил")


@router.message(Search.salary, WORDS)
async def pay_text(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    amount = parse_amount(message.text)
    if amount is None:
        return await message.answer("Не понял сумму 🙂 Напишите числом, например <code>300000</code> или "
                                    "<code>300к</code>. <code>0</code> — не важно.")
    await state.clear()
    await db.set_min_salary(me.id, amount)
    service.forget_feed(me.id)
    text, markup = await search_view(db, me.id, service)
    await message.answer(text, reply_markup=markup)


# --- точнее ---
@router.callback_query(F.data == "s:more")
async def more_open(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    flt = await db.get_filter(me.id)
    precise = "🎚 <b>Точность</b> — присылать больше вакансий или только самые подходящие\n" if service.ai_on else ""
    await show(call, "🔧 <b>Настроить точнее</b>\n\nОбычно это не нужно.\n\n"
                     "🚫 <b>Не показывать</b> — курьеры, продажи, вахта и ваши слова\n" + precise +
                     "🔤 <b>Все слова</b> — по каким словам ищу",
               kb.more_kb(service.ai_on, len(flt.include) + len(flt.exclude) + len(flt.required)))


# --- не показывать ---
async def hides_view(db: Database, uid: int, service: VacancyService) -> tuple[str, object]:
    exclude = (await db.get_filter(uid)).exclude
    own = [w for w in exclude if w not in {x for h in P.HIDES for x in h.words}]
    text = "🚫 <b>Что не показывать?</b>\n\nНажмите — и таких вакансий не будет."
    if own:
        text += "\n\nВаши слова: " + words_line(own)
    return text + await count_line(db, uid, service), kb.hides_kb(exclude)


@router.callback_query(F.data == "s:hide")
async def hides_open(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    text, markup = await hides_view(db, me.id, service)
    await show(call, text, markup)


@router.callback_query(F.data.startswith("s:x:"))
async def hide_toggle(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    h = P.HIDE.get(call.data.split(":")[2])
    if h is None:
        return await call.answer()
    flt = await db.get_filter(me.id)
    if P.hide_selected(h, flt.exclude):
        await db.remove_words(me.id, EXCLUDE, list(h.words))
    else:
        if clash := P.clashing_job(h, flt.include):
            return await call.answer(f"Сейчас вы ищете «{clash}». Сначала уберите эту профессию в «💼 Кем».",
                                     show_alert=True)
        await db.add_words(me.id, EXCLUDE, list(h.words))
    await db.update_user(me.id, tuned=True)
    await service.refresh_profile(me.id)
    text, markup = await hides_view(db, me.id, service)
    await show(call, text, markup)


# --- точность ---
@router.callback_query(F.data == "s:fit")
async def fit_open(call: CallbackQuery, me: User) -> None:
    await show(call, "🎚 <b>Точность подбора</b>\n\nAI ставит каждой вакансии оценку от 0 до 10. Чем выше точность, "
                     "тем меньше вакансий, зато все по делу.\n\n"
                     "🌊 <b>Больше вакансий</b> — если боитесь что-то пропустить\n"
                     "🎯 <b>Только точные</b> — если приходит слишком много\n"
                     "🔤 <b>Без AI</b> — присылать всё, где есть ваши слова",
               kb.fit_kb(me.min_score))


@router.callback_query(F.data.startswith("s:f:"))
async def fit_set(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    value = int(call.data.split(":")[2])
    if value not in {v for _, v in kb.FITS}:
        return await call.answer()
    await db.update_user(me.id, min_score=value)
    await service.refresh_profile(me.id)
    text, markup = await search_view(db, me.id, service)
    await show(call, text, markup, "Сохранил")


# --- слова вручную ---
async def words_view(db: Database, uid: int) -> tuple[str, object]:
    flt = await db.get_filter(uid)
    lines = ["🔧 <b>Все слова поиска</b>", ""]
    for kind in KINDS:
        words = getattr(flt, kind)
        lines += [f"{kb.KIND_NAMES[kind]} · {len(words)}", words_line(words, 40) or "—", ""]
    lines.append("Обычно хватает кнопок «Кем» и «Где». Подробнее о словах — «❓ Помощь».")
    return "\n".join(lines), kb.words_kb()


@router.callback_query(F.data == "s:words")
async def words_open(call: CallbackQuery, state: FSMContext, db: Database, me: User) -> None:
    await state.clear()
    text, markup = await words_view(db, me.id)
    await show(call, text, markup)


@router.message(F.text.in_({kb.OLD_ADD, kb.OLD_DEL}))
async def words_open_text(message: Message, state: FSMContext, db: Database, me: User) -> None:
    await state.clear()
    text, markup = await words_view(db, me.id)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("s:add:"))
@router.callback_query(F.data.startswith("addkind:"))
async def words_add(call: CallbackQuery, state: FSMContext) -> None:
    kind = call.data.rsplit(":", 1)[1]
    if kind not in KINDS:
        return await call.answer()
    await state.set_state(Search.words)
    await state.update_data(kind=kind)
    await show(call, f"{kb.KIND_NAMES[kind]}\n\nНапишите слова через запятую.\n"
                     "Формы слова понимаю сам, звёздочка — любое окончание: <code>аналитик*</code>",
               kb.markup([[kb.btn("‹ Отмена", "s:words")]]))


async def save_words(message: Message, kind: str, text: str, db: Database, me: User) -> int:
    good, bad = clean_words(text)
    have = len(getattr(await db.get_filter(me.id), kind))
    added = await db.add_words(me.id, kind, good[:max(0, MAX_WORDS_PER_LIST - have)])
    reply = f"Добавлено слов: {added}"
    if bad:
        reply += "\nНе понял: " + ", ".join(escape(b) for b in bad[:20])
    await message.answer(reply)
    return added


@router.message(Search.words, WORDS)
async def words_text(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService) -> None:
    kind = (await state.get_data()).get("kind", INCLUDE)
    await state.clear()
    if await save_words(message, kind, message.text, db, me):
        await db.update_user(me.id, tuned=True)
        await service.refresh_profile(me.id)
    text, markup = await words_view(db, me.id)
    await message.answer(text, reply_markup=markup)


WORDS_PAGE = 24


async def delete_view(db: Database, uid: int, kind: str, page: int) -> tuple[str, object] | None:
    rows = [r for r in await db.list_words(uid) if r["kind"] == kind]
    if not rows:
        return None
    pages = (len(rows) + WORDS_PAGE - 1) // WORDS_PAGE
    page = min(page, pages - 1)
    buttons = [kb.btn(f"✖️ {r['word']}"[:40], f"s:dw:{r['id']}:{kind}:{page}")
               for r in rows[page * WORDS_PAGE:(page + 1) * WORDS_PAGE]]
    return (f"{kb.KIND_NAMES[kind]}\n\nНажмите на слово, чтобы убрать его.",
            kb.markup(kb.grid(buttons) + [kb.pager(page, pages, f"s:del:{kind}:"),
                                          [kb.btn("‹ Готово", "s:words", kb.BLUE)]]))


@router.callback_query(F.data.startswith("s:del:"))
async def words_delete(call: CallbackQuery, db: Database, me: User) -> None:
    _, _, kind, page = call.data.split(":")
    view = await delete_view(db, me.id, kind, int(page))
    if view is None:
        return await call.answer("Этот список пуст")
    await show(call, *view)


@router.callback_query(F.data.startswith("s:dw:"))
async def word_delete(call: CallbackQuery, db: Database, me: User, service: VacancyService) -> None:
    _, _, word_id, kind, page = call.data.split(":")
    await db.delete_word(me.id, int(word_id))
    await db.update_user(me.id, tuned=True)
    await service.refresh_profile(me.id)
    await show(call, *(await delete_view(db, me.id, kind, int(page)) or await words_view(db, me.id)), "Убрал")


# ---------- поиск обычным текстом ----------
@router.callback_query(F.data == "s:text")
async def describe_open(call: CallbackQuery, state: FSMContext, service: VacancyService) -> None:
    await state.set_state(Search.text)
    voice = "или запишите голосовое сообщение" if service.ai_on and service.ai.has_voice() else "одним сообщением"
    await show(call, f"✨ <b>Опишите, какую работу ищете</b>\n\nПросто напишите {voice}: кем, где, какой опыт, от какой "
                     "зарплаты, когда можете работать и что точно не подходит.\n\nНапример:\n<i>«Студент 3 курса, "
                     "кибербезопасность. Ищу стажировку или junior SOC в Астане или удалённо, от 200к. По четвергам "
                     "занят. Продажи не предлагать»</i>",
               kb.markup([[kb.btn("‹ Назад", "s:home")]]))


async def understand(text: str, service: VacancyService) -> dict | None:
    """Обычный текст → черновик поиска: через AI, а без него — по готовым наборам. None — не понял."""
    g = P.guess(text)
    draft = {"cities": g.cities, "level": g.level, "salary": g.salary, "wish": ""}
    if service.ai_on:
        try:
            res = await service.ai.make_filter(text)
            lists = {k: clean_words(", ".join(res[k]))[0][:MAX_WORDS_PER_LIST] for k in KINDS}
            cities, lists[REQUIRED] = P.split_places(lists[REQUIRED])
            if lists[INCLUDE]:
                return draft | {"lists": lists, "wish": res["profile"],
                                "cities": [c for c in cities or g.cities if P.CITY[c].selectable]}
        except AIUnavailable:
            pass
    lists = P.filter_from_guess(g)
    if not lists[INCLUDE]:                      # профессии нет в наборах: берём короткий текст как слова
        words = clean_words(text)[0]
        if "," in text or len(text.split()) <= 3:
            lists[INCLUDE] = [w for w in words if not P.city_of_word(w)][:MAX_WORDS_PER_LIST]
    return draft | {"lists": lists} if lists[INCLUDE] else None


async def propose(message: Message, state: FSMContext, db: Database, me: User, service: VacancyService,
                  text: str) -> bool:
    """Показывает, как бот понял запрос, и просит подтвердить. False — не понял."""
    await typing(message)
    draft = await understand(text, service)
    if draft is None:
        return False
    await state.set_state(None)
    await state.update_data(draft=draft)
    flt = UserFilter(**draft["lists"], cities=draft["cities"])
    shown = User(me.id, me.name, 0, False, level=draft["level"], min_salary=draft["salary"])
    lines = ["✨ <b>Я понял так:</b>", ""]
    if draft["wish"]:
        lines += [f"<i>{escape(draft['wish'])}</i>", ""]
    n = len(await service.matching(flt))
    lines += summary_lines(shown, flt) + ["", f"За неделю подходит: <b>{n} {plural(n)}</b>"]
    has = bool((await db.get_filter(me.id)).include)
    rows = [[kb.btn("✅ Заменить мой поиск" if has else "✅ Всё верно", "d:ok", kb.GREEN)]]
    if has:
        rows.append([kb.btn("➕ Добавить к моему поиску", "d:add")])
        if draft["wish"]:                       # дописать график или «не предлагать», не трогая слова и город
            rows.append([kb.btn("💬 Сменить только описание", "d:wish")])
    rows.append([kb.btn("✏️ Описать иначе", "s:text"), kb.btn("🎛 Выбрать кнопками", "w:start")])
    await message.answer("\n".join(lines), reply_markup=kb.markup(rows))
    return True


@router.callback_query(F.data.in_({"d:ok", "d:add", "d:wish"}))
async def draft_apply(call: CallbackQuery, state: FSMContext, db: Database, me: User,
                      service: VacancyService) -> None:
    draft = (await state.get_data()).get("draft")
    if not draft:
        return await call.answer("Это предложение устарело. Напишите ещё раз, что ищете.", show_alert=True)
    await state.clear()
    await call.answer("Сохранил")
    await set_buttons(call, None)
    if call.data == "d:wish":                   # слова, город, опыт и зарплата остаются как были
        await db.update_user(me.id, wish=draft["wish"])
        await service.refresh_profile(me.id)
        text, markup = await search_view(db, me.id, service)
        await call.message.answer(text, reply_markup=markup)
        return
    lists, level = draft["lists"], draft["level"]
    if call.data == "d:ok":
        if level and not service.ai_on:
            lists[EXCLUDE] = list(dict.fromkeys(lists[EXCLUDE] + list(P.LEVEL[level].exclude)))
        await db.replace_words(me.id, lists)
        await db.update_user(me.id, cities=",".join(draft["cities"]), level=level, wish=draft["wish"],
                             tuned=not draft["wish"], paused=False,
                             min_score=0 if me.min_score == AI_OFF else me.min_score)
        await db.set_min_salary(me.id, draft["salary"])
    else:
        old = await db.get_filter(me.id)
        for kind in (INCLUDE, EXCLUDE):
            await db.add_words(me.id, kind, [w for w in lists[kind] if w not in old.include][:MAX_WORDS_PER_LIST])
        cities = list(old.cities)
        if cities and draft["cities"]:                       # «где угодно» новым городом не сужаем
            cities += [c for c in draft["cities"] if c not in cities]
        wish = me.wish
        if draft["wish"]:                                    # не помещается вместе — новое важнее старого
            added = f" Также ищет: {draft['wish']}"
            wish = (me.wish or P.describe(old, me.level))[:PROFILE_CHARS - len(added)] + added
        await db.update_user(me.id, cities=",".join(cities), wish=wish, tuned=not draft["wish"], paused=False)
    await setup_done(call.message, db, me.id, service)


@router.message(Search.text, WORDS)
async def describe_text(message: Message, state: FSMContext, db: Database, me: User,
                        service: VacancyService) -> None:
    if not await propose(message, state, db, me, service, message.text):
        await message.answer("Не понял, какая профессия нужна 🙂 Напишите её названием, например «бухгалтер», "
                             "или выберите кнопками.",
                             reply_markup=kb.markup([[kb.btn("🎛 Выбрать кнопками", "w:start", kb.BLUE)]]))
