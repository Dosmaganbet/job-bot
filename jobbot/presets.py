"""Готовые наборы для настройки поиска кнопками: профессии, города, опыт, «не показывать».

Человек нажимает «🛡 Кибербезопасность» и «📍 Астана», а бот сам подставляет все нужные слова
на русском, казахском и английском. Здесь же — разбор запроса обычным текстом без AI
(«ищу бухгалтера в Алматы от 300к»): по этим же наборам.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .filters import EXCLUDE, INCLUDE, REQUIRED, Keyword, UserFilter, any_of, text_line
from .salary import find_salary_text, parse_salary
from .textutil import Token, norm_word, tokenize


# ---------- профессии ----------
@dataclass(frozen=True)
class Job:
    id: str
    emoji: str
    name: str
    words: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.emoji} {self.name}"


JOBS: tuple[Job, ...] = (
    Job("sec", "🛡", "Кибербезопасность", (
        "кибербезопасность", "информационная безопасность", "soc", "siem", "pentest*", "пентест*",
        "cybersecurity", "security engineer", "security analyst", "ақпараттық қауіпсіздік")),
    Job("dev", "💻", "Программист", (
        "программист", "разработчик", "developer", "software engineer", "backend", "frontend", "fullstack",
        "python", "java", "javascript", "golang", "php", "flutter", "бағдарламашы")),
    Job("qa", "🧪", "Тестировщик", (
        "тестировщик", "qa", "tester", "автотест*", "sdet", "тестирование по")),
    Job("data", "📊", "Аналитик, данные", (
        "аналитик данных", "системный аналитик", "бизнес-аналитик", "data analyst", "data engineer",
        "data scientist", "business analyst", "bi аналитик", "power bi", "machine learning")),
    Job("ops", "⚙️", "DevOps, сисадмин", (
        "devops", "sre", "системный администратор", "сисадмин", "system administrator", "sysadmin",
        "сетевой инженер", "network engineer", "жүйелік әкімші")),
    Job("help", "🎧", "Техподдержка", (
        "техподдержка", "техническая поддержка", "helpdesk", "help desk", "service desk",
        "support specialist", "technical support", "support engineer", "it специалист")),
    Job("design", "🎨", "Дизайнер", (
        "дизайнер", "designer", "ui/ux", "figma", "графический дизайн", "motion дизайн")),
    Job("mkt", "📣", "Маркетинг, SMM", (
        "маркетолог", "маркетинг", "smm", "таргетолог", "seo", "marketing", "бренд-менеджер")),
    Job("pm", "📋", "Менеджер проектов", (
        "project manager", "product manager", "менеджер проекта", "руководитель проекта", "проджект",
        "продакт", "scrum master")),
    Job("sales", "💼", "Продажи", (
        "менеджер по продажам", "sales manager", "account manager", "торговый представитель",
        "сату менеджері", "отдел продаж")),
    Job("fin", "🧾", "Бухгалтер, финансы", (
        "бухгалтер", "экономист", "финансист", "финансовый аналитик", "аудитор", "accountant", "есепші")),
    Job("hr", "👥", "HR, рекрутер", (
        "hr менеджер", "hr manager", "hr специалист", "рекрутер", "recruiter", "кадровик",
        "подбор персонала", "менеджер по персоналу")),
    Job("office", "🗂", "Офис, администратор", (
        "администратор", "секретарь", "офис-менеджер", "ассистент", "делопроизводитель",
        "помощник руководителя", "хатшы")),
    Job("call", "📞", "Оператор, колл-центр", (
        "оператор", "call-центр", "колл-центр", "call center", "контакт-центр", "customer support")),
    Job("driver", "🚚", "Водитель, курьер", (
        "водитель", "курьер", "экспедитор", "таксист", "жүргізуші")),
    Job("store", "📦", "Склад, логистика", (
        "логист", "кладовщик", "комплектовщик", "грузчик", "склад", "logistics", "қойма")),
    Job("shop", "🛍", "Продавец, кассир", (
        "продавец", "кассир", "мерчендайзер", "сатушы")),
    Job("food", "☕️", "Кафе и рестораны", (
        "официант", "бариста", "бармен", "повар", "кухонный работник", "хостес", "аспаз", "даяшы")),
    Job("build", "🏗", "Стройка, рабочие", (
        "строитель*", "прораб", "сметчик", "инженер пто", "электрик", "сварщик", "сантехник", "слесарь",
        "разнорабочий")),
    Job("edu", "👩‍🏫", "Образование", (
        "учитель", "преподаватель", "репетитор", "воспитатель", "teacher", "мұғалім")),
    Job("med", "⚕️", "Медицина", (
        "врач", "медсестра", "фармацевт", "провизор", "дәрігер", "мейіргер")),
    Job("law", "⚖️", "Юрист", (
        "юрист", "юрисконсульт", "адвокат", "lawyer", "legal counsel", "заңгер")),
    Job("text", "✍️", "Тексты, перевод", (
        "копирайтер", "переводчик", "редактор", "copywriter", "журналист", "контент-менеджер", "аудармашы")),
    Job("intern", "🎓", "Любая стажировка", (
        "стажировка", "стажер", "internship", "intern", "trainee", "тағылымдама", "тәжірибеден өту")),
)
JOB = {j.id: j for j in JOBS}
JOBS_PER_PAGE = 12
SELECTED_SHARE = 0.6      # профессия «выбрана», если в списке «Искать» есть 60% её слов


# ---------- города ----------
@dataclass(frozen=True)
class City:
    id: str
    name: str
    words: tuple[str, ...]
    selectable: bool = True


REMOTE = "remote"
CITIES: tuple[City, ...] = (
    City(REMOTE, "Удалённо", (
        "удаленно", "удаленка", "remote", "remotely", "дистанционно", "дистанционный", "из дома", "home office",
        "wfh", "anywhere", "worldwide", "қашықтан")),
    City("astana", "Астана", ("астана", "нур-султан", "нұр-сұлтан", "astana", "nur-sultan")),
    City("almaty", "Алматы", ("алматы", "алма-ата", "almaty")),
    City("shymkent", "Шымкент", ("шымкент", "shymkent", "чимкент")),
    City("karaganda", "Караганда", ("караганда", "қарағанды", "karaganda", "karagandy", "qaragandy")),
    City("aktobe", "Актобе", ("актобе", "ақтөбе", "aktobe")),
    City("atyrau", "Атырау", ("атырау", "atyrau")),
    City("aktau", "Актау", ("актау", "ақтау", "aktau")),
    City("pavlodar", "Павлодар", ("павлодар", "pavlodar")),
    City("kostanay", "Костанай", ("костанай", "кустанай", "қостанай", "kostanay")),
    City("oskemen", "Усть-Каменогорск", ("усть-каменогорск", "өскемен", "оскемен", "oskemen")),
    # «семей» — ещё и «для семей», «орал» — «оральный»: берём только однозначные написания
    City("semey", "Семей", ("город семей", "г семей", "семей қаласы", '"семее"', "semey")),
    City("taraz", "Тараз", ("тараз", "taraz")),
    City("kyzylorda", "Кызылорда", ("кызылорда", "қызылорда", "kyzylorda")),
    City("uralsk", "Уральск", ('"уральск"', '"уральске"', '"уральска"', "uralsk", "орал қаласы")),
    City("petropavl", "Петропавловск", ('"петропавловск"', '"петропавловске"', "петропавл қаласы", "petropavl")),
    City("turkestan", "Туркестан", ("туркестан", "түркістан", "turkestan", "turkistan")),
    City("taldykorgan", "Талдыкорган", ("талдыкорган", "талдықорған", "taldykorgan")),
    City("kokshetau", "Кокшетау", ("кокшетау", "көкшетау", "kokshetau")),
    City("ekibastuz", "Экибастуз", ("экибастуз", "екібастұз", "ekibastuz")),
    City("zhezkazgan", "Жезказган", ("жезказган", "жезқазған", "zhezkazgan")),
    # города за границей: выбрать нельзя, но по ним видно, что вакансия не отсюда
    City("moscow", "Москва", ("москва", "мск", "moscow"), False),
    City("spb", "Санкт-Петербург", ("санкт-петербург", "спб", "питер"), False),
    City("tashkent", "Ташкент", ("ташкент", "tashkent"), False),
    City("bishkek", "Бишкек", ("бишкек", "bishkek"), False),
    City("minsk", "Минск", ("минск", "minsk"), False),
)
CITY = {c.id: c for c in CITIES}
PICK_CITIES = tuple(c for c in CITIES if c.selectable and c.id != REMOTE)
_CITY_KW = {c.id: tuple(k for k in (Keyword.parse(norm_word(w)) for w in c.words) if k) for c in CITIES}
_CITY_BY_WORD = {norm_word(w).strip('"'): c.id for c in CITIES for w in c.words}


_CITY_RE = {cid: any_of(list(kws)) for cid, kws in _CITY_KW.items()}
_ANY_CITY_RE = any_of([kw for kws in _CITY_KW.values() for kw in kws])


def place_ids(line: str) -> set[str]:
    """Какие города (и «удалённо») упомянуты. line — слова текста через пробел (filters.text_line)."""
    if not _ANY_CITY_RE.search(line):
        return set()
    return {cid for cid, rx in _CITY_RE.items() if rx.search(line)}


def place_spans(tokens: list[Token], chosen: list[str]) -> list[tuple[int, int]]:
    """Места в тексте, где упомянуты выбранные города, — чтобы выделить их."""
    return [s for cid in chosen for kw in _CITY_KW.get(cid, ()) for s in kw.find(tokens)]


def geo_ok(found: set[str], chosen: list[str]) -> bool:
    """Подходит ли место. Город не указан — подходит (лучше показать, чем потерять).
    Указан только чужой город — нет, если это не удалёнка, которую человек выбрал."""
    if not chosen or not found:
        return True
    return any(c in found for c in chosen)


def city_of_word(word: str) -> str | None:
    """«астана*» → astana, «удаленно» → remote; другие слова → None."""
    return _CITY_BY_WORD.get(norm_word(word).strip().strip('"*').strip())


def split_places(words: list[str]) -> tuple[list[str], list[str]]:
    """Делит слова из «Обязательно» на города и всё остальное."""
    cities, rest = [], []
    for w in words:
        c = city_of_word(w)
        if c is None:
            rest.append(w)
        elif c not in cities:
            cities.append(c)
    return cities, rest


def city_names(ids: list[str]) -> str:
    """«Астана, Алматы или удалённо»."""
    names = [CITY[i].name for i in ids if i in CITY and i != REMOTE]
    text = ", ".join(names)
    if REMOTE in ids:
        text = f"{text} или удалённо" if text else "удалённо"
    return text


# ---------- опыт ----------
@dataclass(frozen=True)
class Level:
    id: str
    label: str
    about: str                      # что видит AI
    exclude: tuple[str, ...] = ()


LEVELS: tuple[Level, ...] = (
    Level("intern", "🎓 Учусь, опыта нет", "студент или без опыта: подходят стажировки, trainee и junior, "
          "а вакансии с опытом от 2 лет не подходят", ("senior", "lead", "тимлид", "сеньор")),
    Level("junior", "🌱 До 1–2 лет", "опыт до 2 лет: подходят junior и младшие специалисты, иногда стажировки; "
          "senior и lead не подходят", ("senior", "lead", "тимлид", "сеньор")),
    Level("middle", "💪 3–5 лет", "опыт 3–5 лет: подходят middle и обычные специалисты; стажировки не подходят",
          ("стажер", "стажировка", "intern", "internship")),
    Level("senior", "🏆 Больше 5 лет", "опыт больше 5 лет: подходят senior, lead и руководящие позиции; стажировки "
          "и junior не подходят", ("стажер", "стажировка", "intern", "internship", "junior")),
)
LEVEL = {lv.id: lv for lv in LEVELS}
LEVEL_WORDS = {w for lv in LEVELS for w in lv.exclude}


# ---------- «не показывать» ----------
@dataclass(frozen=True)
class Hide:
    id: str
    label: str
    words: tuple[str, ...]


HIDES: tuple[Hide, ...] = (
    Hide("sales", "💼 Продажи", ("продажи", "sales", "холодные звонки", "холодные продажи")),
    Hide("courier", "🚚 Курьер, такси", ("курьер", "таксист", "яндекс такси", "indrive")),
    Hide("call", "📞 Колл-центр", ("call-центр", "колл-центр", "контакт-центр", "оператор call")),
    Hide("mlm", "🕸 Сетевой маркетинг", ("сетевой маркетинг", "mlm", "млм")),
    Hide("shift", "⛺️ Вахта", ("вахта", "вахтовый метод", "вахтовым методом")),
    Hide("night", "🌙 Ночные смены", ("ночная смена", "ночные смены", "в ночную смену")),
    Hide("lead", "👔 Senior и Lead", ("senior", "lead", "тимлид", "сеньор")),
    Hide("intern", "🎓 Стажировки", ("стажировка", "стажер", "internship", "intern")),
)
HIDE = {h.id: h for h in HIDES}

SALARIES = (0, 150_000, 200_000, 300_000, 400_000, 500_000, 700_000, 1_000_000)


# ---------- что выбрано (выводится из слов, отдельно не хранится) ----------
def job_selected(job: Job, include: list[str] | set[str]) -> bool:
    have = sum(w in include for w in job.words)
    return have >= max(1, round(len(job.words) * SELECTED_SHARE))


def selected_jobs(include: list[str]) -> list[Job]:
    inc = set(include)
    return [j for j in JOBS if job_selected(j, inc)]


def hide_selected(h: Hide, exclude: list[str] | set[str]) -> bool:
    return all(w in exclude for w in h.words)


def clashing_job(h: Hide, include: list[str]) -> str | None:
    """Профессия, вакансии которой пропали бы, если это скрыть: «Продажи» прячут «менеджера по продажам»."""
    kws = [k for k in (Keyword.parse(w) for w in h.words) if k]
    for j in selected_jobs(include):
        hits = sum(any(k.find(tokenize(w.strip("*"))) for k in kws) for w in j.words)
        if hits >= max(2, len(j.words) // 4):
            return j.name
    return None


def words_for(job_ids: list[str]) -> list[str]:
    out: list[str] = []
    for jid in job_ids:
        for w in JOB[jid].words if jid in JOB else ():
            if w not in out:
                out.append(w)
    return out


def words_to_remove(job: Job, include: list[str]) -> list[str]:
    """Слова профессии, которые можно убрать, не сломав другие выбранные профессии."""
    keep = {w for j in selected_jobs(include) if j.id != job.id for w in j.words}
    return [w for w in job.words if w in include and w not in keep]


def extra_words(include: list[str]) -> list[str]:
    """Слова «Искать», которых нет ни в одной выбранной профессии (человек добавил их сам)."""
    known = {w for j in selected_jobs(include) for w in j.words}
    return [w for w in include if w not in known]


def describe(flt: UserFilter, level: str = "") -> str:
    """Описание поиска для AI, собранное из нажатых кнопок. Сначала главное: если описание не поместится целиком,
    AI не увидит только конец списка слов, а не город и «Не подходит»."""
    parts = []
    jobs = selected_jobs(flt.include)
    extra = ", ".join(w.strip('*"') for w in extra_words(flt.include)[:25])
    if jobs:
        parts.append("Ищет работу: " + "; ".join(f"{j.name} ({', '.join(w.strip('*') for w in j.words[:5])})"
                                                 for j in jobs) + ".")
    elif extra:
        parts.append(f"Ищет работу по словам: {extra}.")
    cities = list(flt.cities) or split_places(flt.required)[0]
    if cities:
        parts.append(f"Где: {city_names(cities)}.")
    if level in LEVEL:
        parts.append(f"Опыт: {LEVEL[level].about}.")
    hidden = [w.strip('*"') for w in flt.exclude if w not in LEVEL_WORDS]
    if hidden:
        parts.append("Не подходит: " + ", ".join(hidden[:20]) + ".")
    if jobs and extra:
        parts.append(f"Также интересно: {extra}.")
    return " ".join(parts)


# ---------- запрос обычным текстом без AI ----------
@dataclass
class Guess:
    jobs: list[str] = field(default_factory=list)
    cities: list[str] = field(default_factory=list)
    level: str = ""
    salary: int = 0

    def __bool__(self) -> bool:
        return bool(self.jobs or self.cities or self.level or self.salary)


_JOB_KW = {j.id: tuple(k for k in (Keyword.parse(w) for w in j.words) if k) for j in JOBS}
# как ещё люди называют эти профессии в разговоре
_SPOKEN = {
    "sec": ("безопасник", "кибербез", "инфобез", "хакер", "иб"),
    "dev": ("разработка", "программирование", "кодер", "веб", "айтишник"),
    "qa": ("тестирование",),
    "data": ("аналитик", "аналитика", "данные"),
    "ops": ("админ", "линукс", "linux"),
    "help": ("поддержка", "саппорт", "support"),
    "design": ("дизайн",),
    "mkt": ("реклама", "таргет"),
    "sales": ("продажи", "продажник"),
    "fin": ("бухгалтерия", "финансы"),
    "hr": ("hr", "эйчар"),
    "office": ("офис-менеджер", "админ в офис", "ресепшн"),
    "driver": ("доставка", "такси"),
    "store": ("логистика",),
    "food": ("кафе", "ресторан"),
    "build": ("стройка", "строительство"),
    "med": ("медицина", "медбрат"),
    "edu": ("школа", "преподавание"),
    "text": ("переводы", "тексты"),
}
_SPOKEN_KW = {jid: tuple(k for k in (Keyword.parse(w) for w in ws) if k) for jid, ws in _SPOKEN.items()}
_LEVEL_HINTS = (
    ("senior", ("senior", "сеньор", "lead", "тимлид")),
    ("middle", ("middle", "мидл")),
    ("intern", ("студент", "студентка", "стажировка", "стажер", "без опыта", "нет опыта", "опыта нет", "intern")),
    ("junior", ("junior", "джуниор", "джун", "младший")),
)
_LEVEL_KW = tuple((lid, tuple(k for k in (Keyword.parse(w) for w in ws) if k)) for lid, ws in _LEVEL_HINTS)


def guess(text: str) -> Guess:
    """«студент, ищу SOC в Астане или удалённо от 200к» → профессии, города, опыт, зарплата."""
    tokens = tokenize(text)
    g = Guess()

    before = {t.start: tokens[i - 1].norm for i, t in enumerate(tokens) if i}

    def hit(kws) -> bool:                           # «не курьер», «без продаж» — не считаем
        return any(before.get(start) not in ("не", "без", "кроме", "ни") for kw in kws for start, _ in kw.find(tokens))

    for jid, kws in _JOB_KW.items():
        if hit(kws) or hit(_SPOKEN_KW.get(jid, ())):
            g.jobs.append(jid)
    if len(g.jobs) > 1 and "intern" in g.jobs:      # «стажировка SOC» — это уровень, а не «любая стажировка»
        g.jobs.remove("intern")
    found = place_ids(text_line(tokens))
    g.cities = [c.id for c in CITIES if c.selectable and c.id in found]
    for lid, kws in _LEVEL_KW:
        if hit(kws):
            g.level = lid
            break
    money = parse_salary(find_salary_text(text)) if find_salary_text(text) else None
    if money and money.low >= 50_000:
        g.salary = money.low
    return g


def filter_from_guess(g: Guess) -> dict[str, list[str]]:
    return {INCLUDE: words_for(g.jobs), EXCLUDE: list(LEVEL[g.level].exclude) if g.level in LEVEL else [],
            REQUIRED: []}
