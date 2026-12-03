"""Document intake (V45): employees send documents to a Telegram group, the bot files and checks them.

How it works
- An employee sends a file (PDF, Word, photo) to the documents group (DOCS_CHAT_ID) with a short
  caption, e.g. "полис ОСГО 01A123BC до 31.12.2027" or "права Каримов Алишер CE до 12.05.2030".
  In the management group the caption must start with /doc.
- The bot works out what the document is (caption first, then the text of a PDF/Word file),
  checks it and writes a row to "Документы" with a link to the Telegram message. Techpassports,
  OSGO, techinspection, GPS and partner contracts also update "Машины"; driving licences and
  medical certificates update "Водители".
- Mistakes are reported right away (no expiry date, expired, wrong plate, no category, someone
  else's INN or an empty field in a filled form). The employee fixes them by replying to the
  bot's message with the correction, e.g. "до 31.12.2027" — the row is updated.
- Once a day the bot reminds the group of documents with mistakes, expiring documents, trucks
  without GPS/OSGO, drivers with expired licences and what is still missing for checked tenders
  (see tender_check.py), mentioning the responsible employee from the sheet "Сотрудники".
Nothing is sent outside the company: the bot only files, checks and reminds.
"""

from __future__ import annotations

import asyncio
import html
import io
import logging
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from .base import Base, new_id, now_local, parse_date, stamp

logger = logging.getLogger("trans_ocean.doc_intake")

AGENT = "Документовед"
DOC_SHEET = "Документы"
FLEET_SHEET = "Машины"
DRIVER_SHEET = "Водители"
STAFF_SHEET = "Сотрудники"

COMPANY_INN = "303372643"
COMPANY_NAME_KEYS = ("trans ocean", "транс оушен", "trans oсean")
DIRECTOR_KEYS = ("нуриддинов", "nuriddinov")

ROLE_DOCS = "Сотрудник по документам"
ROLE_DISPATCH = "Диспетчер"
ROLE_ACCOUNT = "Бухгалтер"
ROLE_OWNER = "Владелец"
ROLE_PRICE = "Экономист"

DEFAULT_STAFF = [
    (ROLE_DOCS, "Лицензии, разрешения, свидетельство, устав, договоры, бланки заявок"),
    (ROLE_DISPATCH, "Машины: техпаспорта, GPS, техосмотр, ОСГО; водители: права, медсправки; договоры с перевозчиками"),
    (ROLE_ACCOUNT, "Справки (налоги, MIB), баланс, расчётный счёт, страхование грузов"),
    (ROLE_PRICE, "Цена тендера: анализ рынка (Ценовой агент), расчёт и ценовое предложение"),
    (ROLE_OWNER, "Утверждает пакет и цену"),
]

STATUS_OK = "Принят"
STATUS_ERR = "Есть ошибки"
STATUS_FIXED = "Исправлен"
STATUS_DELETED = "Удалён"
DELETE_WORDS = ("удалить", "удали", "удалите", "не документ", "ошибочно", "o'chir", "ochir", "delete")
TZ_KEYS = ("texnik topshiriq", "texnik topshirig", "техническое задание", "техзадание", "техническое задания",
           "tz ", "тз ")


def is_tz(caption: str, file_name: str = "", file_text: str = "") -> bool:
    """A tender's technical specification: checked against the base, not filed as a company document."""
    head = " ".join([caption or "", (file_name or "").replace("_", " "), (file_text or "")[:600]]).lower()
    head = head.replace("‘", "'").replace("’", "'").replace("ʻ", "'")
    return any(k in head + " " for k in TZ_KEYS)


@dataclass(frozen=True)
class Kind:
    code: str
    title: str
    keys: Tuple[str, ...]
    role: str
    needs_expiry: bool = False
    needs_plate: bool = False
    driver: bool = False


# Order matters: the first match wins, so specific kinds come before general ones.
KINDS: List[Kind] = [
    Kind("form", "Бланк заявки / предложения", ("бланк", "заявк", "ariza", "taklif", "предложени", "анкет"),
         ROLE_DOCS),
    Kind("permit_heavy", "Разрешение на тяжеловесные и крупногабаритные грузы",
         ("тяжелов", "негабарит", "крупногабарит", "og'ir yuk", "ogir yuk", "og‘ir yuk", "yirik hajm"),
         ROLE_DOCS, needs_expiry=True),
    Kind("order", "Приказ / протокол о назначении директора",
         ("приказ", "prikaz", "buyruq", "протокол", "protokol", "назначени", "tayinla"), ROLE_DOCS),
    Kind("license", "Лицензия на перевозку грузов", ("лицензи", "litsenziya", "litsenziy", "licenz", "license"),
         ROLE_DOCS),
    Kind("osgo", "Полис ОСГО", ("осго", "osgo", "осаго", "osago"), ROLE_DISPATCH,
         needs_expiry=True, needs_plate=True),
    Kind("cargo_insurance", "Страхование грузов",
         ("страхован", "страховк", "sug'urta", "sugurta", "sug‘urta", "полис груз", "straxov", "strahov",
          "polis gruz"), ROLE_ACCOUNT, needs_expiry=True),
    Kind("techinspection", "Техосмотр", ("техосмотр", "тех осмотр", "texko'rik", "texkorik", "texnik ko'rik", "texosmotr", "tehosmotr"),
         ROLE_DISPATCH, needs_expiry=True, needs_plate=True),
    Kind("tech_passport", "Техпаспорт", ("техпаспорт", "тех паспорт", "texpasport", "texpassport", "tehpasport", "qayd guvoh",
                                          "регистрации тс", "регистрации транспорт"), ROLE_DISPATCH, needs_plate=True),
    Kind("gps", "GPS-мониторинг", ("gps", "жпс", "трекер", "мониторинг транспорт"), ROLE_DISPATCH),
    Kind("med", "Медсправка водителя", ("медсправ", "медосмотр", "мед справ", "tibbiy", "medspravka", "medosmotr"), ROLE_DISPATCH,
         needs_expiry=True, driver=True),
    Kind("driver_license", "Водительские права", ("права", "водительск", "haydovchilik", "haydovchi guvoh", "prava", "voditel",
                                                  "вод. удостов", "удостоверени"), ROLE_DISPATCH,
         needs_expiry=True, driver=True),
    Kind("tax", "Справка об отсутствии налоговой задолженности", ("налог", "soliq", "nalog"), ROLE_ACCOUNT, needs_expiry=True),
    Kind("mib", "Справка MIB (нет долгов по исполнительным документам)", ("mib", "миб", "принудит", "majburiy ijro"),
         ROLE_ACCOUNT, needs_expiry=True),
    Kind("balance", "Бухгалтерский баланс / финансовая отчётность", ("баланс", "balans", "финансов", "moliyaviy hisobot"),
         ROLE_ACCOUNT),
    Kind("contract_partner", "Договор сотрудничества с перевозчиком",
         ("сотрудничеств", "hamkorlik", "договор с перевозчик", "договор перевозчик", "sotrudnichest",
          "dogovor perevozchik"), ROLE_DISPATCH, needs_expiry=True),
    Kind("lease", "Договор аренды", ("аренд", "ijara", "arenda"), ROLE_DOCS, needs_expiry=True),
    Kind("certificate", "Свидетельство о госрегистрации", ("свидетельств", "guvohnoma", "гувоҳнома", "svidetelstv"), ROLE_DOCS),
    Kind("charter", "Устав", ("устав", "ustav", "nizom"), ROLE_DOCS),
    Kind("eds", "ЭЦП директора", ("эцп", "eri kalit", "электронн", "ecp"), ROLE_DOCS, needs_expiry=True),
    Kind("reference", "Опыт работы / отзывы", ("отзыв", "рекоменд", "референс", "tavsiya", "опыт работ",
                                               "tajriba", "портфолио"), ROLE_DOCS),
    Kind("contract", "Договор", ("договор", "shartnoma", "контракт", "dogovor", "kontrakt"), ROLE_DOCS),
]
KIND_BY_CODE = {k.code: k for k in KINDS}
OTHER = Kind("other", "Прочий документ", (), ROLE_DOCS)

FLEET_KINDS = {"tech_passport", "osgo", "techinspection", "gps", "contract_partner"}

HELP = (
    "📥 <b>Как присылать документы</b>\n\n"
    "Отправьте файл (PDF, Word или фото) <b>с подписью</b>: что это, номер, госномер, срок.\n"
    "Примеры подписей:\n"
    "• <code>полис ОСГО 01A123BC до 31.12.2027</code>\n"
    "• <code>техпаспорт 01A123BC Isuzu 20 т на балансе</code>\n"
    "• <code>права Каримов Алишер CE до 12.05.2030</code>\n"
    "• <code>справка налог от 01.12.2026 до 31.12.2026</code>\n"
    "• <code>договор сотрудничества 30B456CD 25 т партнёр Ali Trans до 31.12.2027</code>\n"
    "• <code>лицензия междугородние АТ 123456 от 10.05.2024</code>\n"
    "• <code>заявка Узбектелеком</code> — бот проверит заполненный бланк\n\n"
    "Бот запишет документ в базу и сразу скажет, если что-то не так. "
    "Исправление — <b>ответом</b> на сообщение бота, например: <code>до 31.12.2027</code>; "
    "прислали по ошибке — ответьте <code>удалить</code>.\n"
    "Техническое задание тендера бот узнаёт сам и проверяет, чего нам не хватает.\n\n"
    "Команды: <code>/mashiny</code> — машины, <code>/voditeli</code> — водители, "
    "<code>/documents</code> — сроки документов, <code>/tender</code> (с PDF ТЗ) — что нужно для тендера, "
    "<code>/proverka</code> (с файлом) — проверить бланк без записи, <code>/arhiv</code> — все документы одним архивом."
)


# ---------------------------------------------------------------- parsing helpers

LOOKALIKE = str.maketrans("АВСЕНКМОРТХУавсенкмортху", "ABCEHKMOPTXYABCEHKMOPTXY")
PLATE_PERSON = re.compile(r"(?<![\dA-Z])(\d{2})\s?([A-Z])\s?(\d{3})\s?([A-Z]{2})(?![A-Z\d])")
PLATE_COMPANY = re.compile(r"(?<![\dA-Z])(\d{2})\s?(\d{3})\s?([A-Z]{3})(?![A-Z\d])")
PLATE_REGIONS = {"01", "10", "20", "25", "30", "40", "50", "60", "70", "75", "80", "85", "90", "95"}
DATE_RE = re.compile(r"(?<!\d)(\d{1,2})[./](\d{1,2})[./](\d{2,4})(?!\d)|(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
EXPIRY_MARK = re.compile(r"(?:до|по|срок\w*|действ\w*\s+до|amal\s+qilish\s+muddati|gacha|годен\s+до|valid\s+until)\s*:?\s*$",
                         re.I)
ISSUE_MARK = re.compile(r"(?:от|выдан\w*|дата\s+выдачи|berilgan\s+sana|berilgan)\s*:?\s*$", re.I)
YEAR_ONLY = re.compile(r"(?:до|gacha)\s+(20\d{2})\b(?![./-]\d)", re.I)
TONNAGE_RE = re.compile(r"(\d{1,2}(?:[.,]\d)?)\s*(?:т\b|тн\b|тонн\w*|tonna\w*|t\b)", re.I)
NUMBER_RE = re.compile(r"(?:№|N\s?[º°]|\bномер|\bseriya|\bserия)\s*:?\s*([A-ZА-Я0-9][A-ZА-Я0-9\-/ ]{1,20}?)(?=\s+(?:от|до|выдан|на|для)\b|[,;]|\s*$|\s{2})",
                       re.I)
CATEGORY_RE = re.compile(r"(?:кат(?:егори[яиюй])?\.?|toifa\w*|category)\s*:?\s*([A-ZА-Я0-9, ]{1,20})", re.I)
CATEGORY_TOKENS = {"A", "A1", "B", "B1", "BE", "C", "C1", "C1E", "CE", "D", "D1", "D1E", "DE"}
PHONE_RE = re.compile(r"(?:\+?998)?[\s-]?\(?\d{2}\)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}")
INN_RE = re.compile(r"(?:СТИР|ИНН|STIR|INN)\D{0,15}(\d{9})", re.I)
ACCOUNT_RE = re.compile(r"(?<!\d)(\d{20})(?!\d)")
BLANK_RE = re.compile(r"_{4,}|\.{6,}|\[\s*\]|\[[^\]\n]{1,40}\]|\bXX+\b|«\s*»|\"\s*\"")


def norm_latin(text: str) -> str:
    return (text or "").upper().translate(LOOKALIKE)


def fmt_date(d: Optional[datetime]) -> str:
    return d.strftime("%Y-%m-%d") if d else ""


def show_date(value: Any) -> str:
    d = parse_date(value)
    return d.strftime("%d.%m.%Y") if d else str(value or "")


def _to_date(m: re.Match) -> Optional[datetime]:
    try:
        if m.group(4):
            y, mo, d = int(m.group(4)), int(m.group(5)), int(m.group(6))
        else:
            d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if y < 100:
                y += 2000
        return datetime(y, mo, d, tzinfo=now_local().tzinfo)
    except ValueError:
        return None


def find_dates(text: str) -> Dict[str, Any]:
    """Dates with their role: 'expiry' after до/срок/gacha, 'issue' after от/выдан, otherwise 'plain'.
    Also reports impossible dates like 31.02.2027 as 'bad'."""
    out: Dict[str, Any] = {"expiry": None, "issue": None, "plain": [], "bad": []}
    for m in DATE_RE.finditer(text or ""):
        d = _to_date(m)
        if d is None:
            out["bad"].append(m.group(0))
            continue
        before = text[max(0, m.start() - 30):m.start()]
        after = text[m.end():m.end() + 12].lower()
        if EXPIRY_MARK.search(before) or after.strip().startswith(("gacha", "гача")):
            out["expiry"] = out["expiry"] or d
        elif ISSUE_MARK.search(before):
            out["issue"] = out["issue"] or d
        else:
            out["plain"].append(d)
    if out["expiry"] is None:
        y = YEAR_ONLY.search(text or "")
        if y:
            out["expiry"] = datetime(int(y.group(1)), 12, 31, tzinfo=now_local().tzinfo)
            out["year_only"] = True
    return out


def find_plates(text: str) -> Tuple[List[str], List[str]]:
    """(valid plates, plate-like strings with an unknown region)."""
    t = norm_latin(text)
    found: List[str] = []
    bad: List[str] = []
    for m in list(PLATE_PERSON.finditer(t)) + list(PLATE_COMPANY.finditer(t)):
        plate = "".join(m.groups())
        (found if m.group(1) in PLATE_REGIONS else bad).append(plate)
    seen: List[str] = []
    for p in found:
        if p not in seen:
            seen.append(p)
    return seen, [b for b in dict.fromkeys(bad)]


def find_categories(text: str, driver: bool = False) -> List[str]:
    cats: List[str] = []
    for m in CATEGORY_RE.finditer(text or ""):
        for token in re.split(r"[,\s]+", norm_latin(m.group(1))):
            if token in CATEGORY_TOKENS and token not in cats:
                cats.append(token)
    if not cats:
        # "права Каримов CE до ..." — standalone category tokens written in capitals.
        for token in re.findall(r"(?<![\wА-Яа-я])([ABCDАВСЕ][1]?[EЕ]?)(?![\wА-Яа-я])", text or ""):
            t = norm_latin(token)
            if t in CATEGORY_TOKENS and t not in cats and (driver or t not in {"A", "B"}):
                cats.append(t)
    return cats


def detect_kind(text: str) -> Optional[Kind]:
    low = (text or "").lower().replace("ʻ", "'").replace("’", "'")
    for kind in KINDS:
        if any(k in low for k in kind.keys):
            return kind
    return None


STOP_WORDS = {"права", "водителя", "водительские", "удостоверение", "категория", "кат", "до", "от", "медсправка",
              "медосмотр", "на", "для", "водитель", "haydovchilik", "guvohnomasi", "срок", "по", "toifa"}


def find_person(text: str) -> str:
    """Name after the document words: 'права Каримов Алишер CE до …' -> 'Каримов Алишер'."""
    clean = DATE_RE.sub(" ", text or "")
    words = re.findall(r"[A-ZА-ЯЁЎҚҒҲ][a-zа-яёўқғҳ'ʻ’]+", clean)
    words = [w for w in words if w.lower() not in STOP_WORDS and norm_latin(w) not in CATEGORY_TOKENS]
    return " ".join(words[:3])


def find_partner(text: str) -> str:
    m = re.search(r"(?:партн[её]р|перевозчик|hamkor|владелец)\s*:?\s*([^,;\n]+?)(?=\s+(?:до|от)\s+\d|[,;\n]|$)", text or "",
                  re.I)
    return m.group(1).strip() if m else ""


def find_ownership(text: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in ("на балансе", "свой", "своя", "собствен", "balans")):
        return "На балансе"
    if any(k in low for k in ("по договору", "наём", "наем", "наёмн", "партн", "hamkor", "сотрудничеств", "аренд")):
        return "По договору"
    return ""


@dataclass
class Parsed:
    kind: Kind
    kind_from: str = ""            # "подпись" | "файл" | ""
    number: str = ""
    issue: Optional[datetime] = None
    expiry: Optional[datetime] = None
    year_only: bool = False
    bad_dates: List[str] = field(default_factory=list)
    plates: List[str] = field(default_factory=list)
    bad_plates: List[str] = field(default_factory=list)
    categories: List[str] = field(default_factory=list)
    person: str = ""
    partner: str = ""
    ownership: str = ""
    tonnage: str = ""
    model: str = ""
    phone: str = ""
    caption: str = ""


def parse_caption(caption: str, file_text: str = "", kind_hint: Optional[Kind] = None) -> Parsed:
    """Everything the bot can understand from the caption; the file text fills only what the caption lacks.
    kind_hint: the kind already known (a correction like "31.12.2027" to a policy is its expiry date)."""
    caption = re.sub(r"^/doc(@\w+)?(?=\s|$)", "", (caption or "").strip(), flags=re.I).strip()
    kind = detect_kind(caption)
    kind_from = "подпись" if kind else ""
    head = (file_text or "")[:3000]
    if kind is None and head:
        kind = detect_kind(head)
        if kind is not None and kind.code == "form":
            kind = None                  # "ariza"/"taklif" appear in many texts: a form is named in the caption
        kind_from = "файл" if kind else ""
    p = Parsed(kind=kind or kind_hint or OTHER, kind_from=kind_from, caption=caption)
    dates = find_dates(caption)
    if not (dates["expiry"] or dates["issue"] or dates["plain"]) and head:
        dates = find_dates(head)
    p.expiry, p.issue, p.bad_dates = dates["expiry"], dates["issue"], dates["bad"]
    p.year_only = bool(dates.get("year_only"))
    plain = dates["plain"]
    if plain:
        # One unmarked date: for documents with a validity period it is the expiry date.
        if p.kind.needs_expiry and p.expiry is None:
            p.expiry = max(plain)
        elif p.issue is None:
            p.issue = min(plain)
    num = NUMBER_RE.search(caption)
    if num:
        p.number = num.group(1).strip()
    else:
        m = re.search(r"\b([A-ZА-Я]{1,3}\s?№?\s?\d{5,9})\b", caption)
        if m and not find_plates(m.group(1))[0]:
            p.number = m.group(1)
    p.plates, p.bad_plates = find_plates(caption)
    if not p.plates and not p.bad_plates and head:
        if p.kind.code in ("gps", "contract_partner"):
            p.plates = find_plates(file_text)[0]          # a list of trucks inside the contract
        elif p.kind.needs_plate:
            p.plates = find_plates(head)[0][:1]
    p.categories = find_categories(caption, driver=p.kind.driver)
    if p.kind.driver:
        p.person = find_person(caption)
    p.partner = find_partner(caption)
    p.ownership = find_ownership(caption)
    t = TONNAGE_RE.search(caption)
    p.tonnage = t.group(1).replace(",", ".") if t else ""
    m = re.search(r"\b(Isuzu|Kamaz|КАМАЗ|MAN|Volvo|Scania|DAF|Mercedes|Howo|Shacman|Foton|FAW|Sitrak|Iveco|Renault|"
                  r"Hyundai|Gazel|Газель|Dongfeng|JAC|МАЗ|MAZ)\b(?:\s+(?!\d+(?:[.,]\d)?\s*(?:т|t)\b)[A-Za-zА-Яа-я0-9\-]+)?",
                  caption, re.I)
    p.model = m.group(0).strip() if m else ""
    ph = PHONE_RE.search(caption)
    p.phone = ph.group(0).strip() if ph and len(re.sub(r"\D", "", ph.group(0))) >= 9 else ""
    return p


# ---------------------------------------------------------------- checks

def check_parsed(p: Parsed, has_file: bool, readable: bool, now: Optional[datetime] = None,
                 warn_days: int = 30) -> Tuple[List[str], List[str]]:
    """(errors, warnings) for a document described by its caption."""
    now = now or now_local()
    errors: List[str] = []
    warnings: List[str] = []
    if not has_file:
        errors.append("нет файла — пришлите документ файлом или фото")
    if p.kind.code == "other":
        if not p.caption and not readable:
            errors.append("нет подписи, а фото бот прочитать не может — напишите, что это за документ")
        else:
            errors.append("не понял, что это за документ — напишите, например: «полис ОСГО», «техпаспорт», «права»")
    for bad in p.bad_dates:
        errors.append(f"неправильная дата «{bad}»")
    if p.kind.needs_expiry and p.expiry is None:
        errors.append("нет срока действия — допишите «до ДД.ММ.ГГГГ»")
    if p.expiry is not None:
        left = (p.expiry.date() - now.date()).days
        if left < 0:
            errors.append(f"документ просрочен ({p.expiry.strftime('%d.%m.%Y')}) — нужен новый")
        elif left <= warn_days:
            warnings.append(f"срок кончается через {left} дн. ({p.expiry.strftime('%d.%m.%Y')}) — пора продлевать")
        if p.year_only:
            warnings.append("указан только год — бот поставил 31.12; если срок другой, допишите полную дату")
    if p.issue is not None:
        if p.issue.date() > now.date():
            errors.append(f"дата выдачи в будущем ({p.issue.strftime('%d.%m.%Y')})")
        if p.expiry is not None and p.issue > p.expiry:
            errors.append("дата выдачи позже срока действия — даты перепутаны")
    for bad in p.bad_plates:
        errors.append(f"госномер «{bad}» не похож на узбекский (код региона)")
    if p.kind.needs_plate and not p.plates and not p.bad_plates:
        errors.append("нет госномера машины — допишите, например «01A123BC»")
    if p.kind.code == "driver_license":
        if not p.person:
            errors.append("нет ФИО водителя")
        if not p.categories:
            errors.append("нет категорий прав — допишите, например «CE»")
        elif not any(c.startswith("C") for c in p.categories):
            warnings.append(f"категории {', '.join(p.categories)}: для грузовиков нужна C или CE")
    if p.kind.code == "med" and not p.person:
        errors.append("нет ФИО водителя")
    if p.kind.code == "tech_passport" and not p.tonnage:
        warnings.append("не указана грузоподъёмность — допишите, например «20 т» (нужно для тендеров)")
    if p.kind.code == "contract_partner" and not p.plates:
        warnings.append("не указаны госномера машин партнёра")
    return errors, warnings


def check_form(text: str, requisites: Optional[Dict[str, str]] = None) -> Tuple[List[str], List[str]]:
    """Mistakes in a filled application form or offer: wrong requisites and empty fields."""
    requisites = requisites or {}
    errors: List[str] = []
    warnings: List[str] = []
    low = (text or "").lower()
    if len(low.strip()) < 50:
        return ["в файле нет текста (скан или фото) — пришлите Word или PDF с текстом"], []
    inns = set(INN_RE.findall(text))
    inn = re.sub(r"\D", "", requisites.get("СТИР", COMPANY_INN)) or COMPANY_INN
    if not inns and inn not in text:
        errors.append(f"нет нашего ИНН (СТИР {inn})")
    elif inns and inn not in inns and inn not in text:
        errors.append(f"ИНН в бланке ({', '.join(sorted(inns))}) не наш — должен быть {inn}")
    account = re.sub(r"\D", "", requisites.get("Расчётный счёт", ""))
    accounts = set(ACCOUNT_RE.findall(text))
    if account and accounts and account not in accounts:
        errors.append(f"расчётный счёт {', '.join(sorted(accounts))} не совпадает с реквизитами ({account})")
    mfo = re.sub(r"\D", "", requisites.get("МФО", ""))
    m = re.search(r"(?:МФО|MFO)\D{0,5}(\d{5})", text, re.I)
    if mfo and m and m.group(1) != mfo:
        errors.append(f"МФО {m.group(1)} не совпадает с реквизитами ({mfo})")
    if not any(k in low for k in COMPANY_NAME_KEYS):
        errors.append("нет названия компании «TRANS OCEAN LOGISTICS»")
    if not any(k in low for k in DIRECTOR_KEYS):
        warnings.append("нет фамилии директора (Нуриддинов) — проверьте подпись")
    blanks = [b.group(0) for b in BLANK_RE.finditer(text)]
    if blanks:
        sample = ", ".join(dict.fromkeys(b.strip()[:40] for b in blanks[:6]))
        errors.append(f"не заполнено полей: {len(blanks)} ({html.escape(sample)})")
    for m in DATE_RE.finditer(text):
        if _to_date(m) is None:
            errors.append(f"неправильная дата «{m.group(0)}»")
    return errors, warnings


def file_text(content: bytes, filename: str, mime: str = "") -> str:
    name = (filename or "").lower()
    try:
        if name.endswith(".pdf") or mime == "application/pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(content))
            return "\n".join((page.extract_text() or "") for page in reader.pages[:30])
        if name.endswith(".docx") or "wordprocessingml" in mime:
            from docx import Document
            doc = Document(io.BytesIO(content))
            parts = [p.text for p in doc.paragraphs]
            for table in doc.tables:
                for row in table.rows:
                    parts += [c.text for c in row.cells]
            return "\n".join(parts)
    except Exception:
        logger.exception("Could not read %s", filename)
    return ""


def message_file(message: Dict[str, Any]) -> Optional[Dict[str, str]]:
    doc = message.get("document")
    if doc:
        return {"file_id": doc.get("file_id", ""), "name": doc.get("file_name", "") or "document",
                "mime": doc.get("mime_type", ""), "size": str(doc.get("file_size") or 0),
                "unique": doc.get("file_unique_id", "")}
    photos = message.get("photo") or []
    if photos:
        best = max(photos, key=lambda p: int(p.get("file_size") or 0) or p.get("width", 0))
        return {"file_id": best.get("file_id", ""), "name": "photo.jpg", "mime": "image/jpeg",
                "size": str(best.get("file_size") or 0), "unique": best.get("file_unique_id", "")}
    return None


def message_link(chat_id: Any, message_id: Any) -> str:
    cid = str(chat_id or "")
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{message_id}"
    return f"TG {cid}/{message_id}"


def sender_name(message: Dict[str, Any]) -> str:
    s = message.get("from") or {}
    name = " ".join(x for x in [s.get("first_name"), s.get("last_name")] if x)
    if s.get("username"):
        name = f"{name} (@{s['username']})" if name else f"@{s['username']}"
    return name or "неизвестно"


def doc_title(p: Parsed) -> str:
    extra = []
    if p.kind.driver and p.person:
        extra.append(p.person)
    if p.plates:
        extra.append(", ".join(p.plates[:3]))
    if p.kind.code in ("form", "other", "contract", "reference") and p.caption:
        extra.append(p.caption[:60])
    return p.kind.title + (f" — {'; '.join(extra)}" if extra else "")


def is_valid_doc(row: Dict[str, str], now: Optional[datetime] = None) -> bool:
    now = now or now_local()
    if row.get("Статус проверки") in (STATUS_ERR, STATUS_DELETED):
        return False
    until = parse_date(row.get("Действует до"))
    return until is None or until.date() >= now.date()


def row_kind(row: Dict[str, str]) -> str:
    """Kind code of a row in "Документы" (rows typed by hand are recognised by their name)."""
    t = (row.get("Тип") or "").strip()
    if t in KIND_BY_CODE:
        return t
    for kind in KINDS:
        if kind.title == t:
            return kind.code
    k = detect_kind(f"{row.get('Документ', '')} {t}")
    return k.code if k else "other"


# ---------------------------------------------------------------- fleet / drivers summaries

def is_yes(value: str) -> bool:
    return (value or "").strip().lower() in {"да", "есть", "yes", "+", "1", "true", "ha"}


def fleet_status(machines: List[Dict[str, str]], now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or now_local()
    rows = [m for m in machines if m.get("Госномер")]
    own = [m for m in rows if "баланс" in (m.get("Принадлежность") or "").lower()
           or "свой" in (m.get("Принадлежность") or "").lower()]
    partner = [m for m in rows if m not in own and (m.get("Принадлежность") or "").strip()]

    def tons(m: Dict[str, str]) -> Optional[float]:
        try:
            return float((m.get("Грузоподъёмность (т)") or "").replace(",", "."))
        except ValueError:
            return None

    def expired(m: Dict[str, str], col: str) -> bool:
        d = parse_date(m.get(col))
        return d is None or d.date() < now.date()

    return {
        "total": len(rows), "own": len(own), "partner": len(partner),
        "unknown_owner": [m["Госномер"] for m in rows if m not in own and m not in partner],
        "tons": [t for t in (tons(m) for m in rows) if t is not None],
        "no_tons": [m["Госномер"] for m in rows if tons(m) is None],
        "in_range": lambda lo, hi: sum(1 for m in rows if (t := tons(m)) is not None and lo <= t <= hi),
        "gps": sum(1 for m in rows if is_yes(m.get("GPS", ""))),
        "no_gps": [m["Госномер"] for m in rows if not is_yes(m.get("GPS", ""))],
        "no_osgo": [m["Госномер"] for m in rows if expired(m, "ОСГО до")],
        "no_inspection": [m["Госномер"] for m in rows if expired(m, "Техосмотр до")],
        "no_passport": [m["Госномер"] for m in rows if not m.get("Техпаспорт")],
    }


def driver_status(drivers: List[Dict[str, str]], now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or now_local()
    rows = [d for d in drivers if d.get("ФИО")]

    def valid(d: Dict[str, str], col: str) -> bool:
        x = parse_date(d.get(col))
        return x is not None and x.date() >= now.date()

    truck = [d for d in rows if any(c.strip().startswith("C") for c in norm_latin(d.get("Категории", "")).split(","))
             and valid(d, "Права до")]
    return {
        "total": len(rows), "truck_ok": len(truck),
        "expired": [d["ФИО"] for d in rows if d.get("Права до") and not valid(d, "Права до")],
        "no_category": [d["ФИО"] for d in rows if not d.get("Категории")],
        "no_med": [d["ФИО"] for d in rows if not valid(d, "Медсправка до")],
    }


# Roles may be written in the sheet in the employee's own words: "Расчитать цену" is the Экономист.
ROLE_WORDS = {
    ROLE_PRICE: ("эконом", "цен", "narx", "price"),
    ROLE_DOCS: ("документ", "hujjat"),
    ROLE_DISPATCH: ("диспетч", "dispetch", "машин"),
    ROLE_ACCOUNT: ("бухгалт", "buxgalter", "hisobchi"),
    ROLE_OWNER: ("владел", "директор", "руковод", "rahbar", "direktor"),
}


def role_matches(written: str, role: str) -> bool:
    w, r = (written or "").strip().lower(), (role or "").strip().lower()
    if not w:
        return False
    if w == r:
        return True
    for canonical, words in ROLE_WORDS.items():
        if canonical.lower() == r:
            return any(k in w for k in words)
    return False


def short_list(items: List[str], n: int = 8) -> str:
    items = list(items)
    more = f" и ещё {len(items) - n}" if len(items) > n else ""
    return html.escape(", ".join(items[:n])) + more


def format_fleet(fs: Dict[str, Any]) -> str:
    lines = ["🚛 <b>Машины</b>",
             f"Всего: <b>{fs['total']}</b> · на балансе: <b>{fs['own']}</b> · по договорам: <b>{fs['partner']}</b>"]
    if fs["tons"]:
        lines.append(f"Грузоподъёмность: от {min(fs['tons']):g} до {max(fs['tons']):g} т")
    lines.append(f"С GPS: {fs['gps']} из {fs['total']}")
    for key, title in (("unknown_owner", "не указано, своя или по договору"), ("no_tons", "нет грузоподъёмности"),
                       ("no_gps", "нет GPS"), ("no_osgo", "нет действующего ОСГО"),
                       ("no_inspection", "нет действующего техосмотра"), ("no_passport", "нет техпаспорта")):
        if fs[key]:
            lines.append(f"⚠️ {title}: {short_list(fs[key])}")
    if not fs["total"]:
        lines.append("\nПока пусто. Пришлите техпаспорта с подписью: <code>техпаспорт 01A123BC Isuzu 20 т на балансе</code>")
    return "\n".join(lines)


def format_drivers(ds: Dict[str, Any]) -> str:
    lines = ["👤 <b>Водители</b>",
             f"Всего: <b>{ds['total']}</b> · с действующими правами категории C/CE: <b>{ds['truck_ok']}</b>"]
    for key, title in (("expired", "права просрочены"), ("no_category", "нет категорий"),
                       ("no_med", "нет действующей медсправки")):
        if ds[key]:
            lines.append(f"⚠️ {title}: {short_list(ds[key])}")
    if not ds["total"]:
        lines.append("\nПока пусто. Пришлите права с подписью: <code>права Каримов Алишер CE до 12.05.2030</code>")
    return "\n".join(lines)


# ---------------------------------------------------------------- agent

class DocIntake:
    def __init__(self, base_factory: Callable[[], Optional[Base]], telegram: Any, docs_chat_id: str = "",
                 registry_load: Optional[Callable[[], Dict[str, str]]] = None,
                 registry_save: Optional[Callable[[str, str, str], None]] = None,
                 reminder_hour: int = 10, warn_days: int = 30, tender_checker: Any = None):
        self.base_factory = base_factory
        self.telegram = telegram
        self.docs_chat_id = str(docs_chat_id or "")
        self.registry_load = registry_load or (lambda: {})
        self.registry_save = registry_save or (lambda k, v, d: None)
        self.reminder_hour = reminder_hour
        self.warn_days = warn_days
        self.tender_checker = tender_checker
        self.last_result: Dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self._albums: Dict[str, Dict[str, Any]] = {}
        self._done_day = ""

    # ---- setup / helpers
    def _base(self) -> Base:
        base = self.base_factory()
        if base is None:
            raise RuntimeError("Google Sheets не настроен")
        return base

    @property
    def chat_id(self) -> str:
        return self.docs_chat_id or str(getattr(self.telegram, "chat_id", ""))

    def setup(self, base: Optional[Base] = None) -> Dict[str, int]:
        base = base or self._base()
        known = {(r.get("Роль") or "").strip() for r in base.records(STAFF_SHEET)}
        rows = [{"Роль": role, "Отвечает за": what} for role, what in DEFAULT_STAFF if role not in known]
        return {STAFF_SHEET: base.append_many(STAFF_SHEET, rows)} if rows else {}

    LEGACY_ROLES = {"тендерный специалист": ROLE_DOCS}

    @staticmethod
    def mention(staff: List[Dict[str, str]], role: str) -> str:
        """Everyone with this role: several rows per role and several people in one cell are allowed
        ("@sev7371, @otabek" or "Nuriddin / @sev7371"). @usernames are mentioned, names without
        a username are written as they are."""
        role = DocIntake.LEGACY_ROLES.get((role or "").strip().lower(), role)
        people: List[str] = []
        for r in staff:
            if not role_matches(r.get("Роль") or "", role):
                continue
            cell = (r.get("Telegram") or "").strip() or (r.get("Имя") or "").strip()
            for part in re.split(r"[/,;]|\s+(?=@)", cell):
                part = part.strip()
                if part:
                    m = re.match(r"@[A-Za-z0-9_]{4,32}", part)
                    people.append(m.group(0) if m else part)    # a name without "@" is not pinged
        unique = list(dict.fromkeys(people))
        return html.escape(", ".join(unique)) if unique else html.escape(role)

    # ---- intake
    def file_document(self, message: Dict[str, Any], text_in_file: str,
                      too_big: bool = False) -> Tuple[str, Dict[str, Any]]:
        """Parse, check and write one document. Returns (reply HTML, info)."""
        base = self._base()
        caption = (message.get("caption") or message.get("text") or "").strip()
        f = message_file(message)
        hint = caption
        if not caption and f and f.get("name") not in ("photo.jpg", "document", ""):
            # No caption: the file name often says what it is ("опыт работы.pdf", "OSGO 01A123BC.pdf").
            hint = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", f["name"]).replace("_", " ")
            hint = re.sub(r"\b(compressed|copy|копия)\b|\(\d+\)", " ", hint, flags=re.I).strip()
        p = parse_caption(hint, text_in_file)
        readable = bool(text_in_file.strip())
        errors, warnings = check_parsed(p, has_file=bool(f), readable=readable, warn_days=self.warn_days)
        if p.kind.code == "form":
            from .documents import requisites_dict, REQ_SHEET
            ferr, fwarn = check_form(text_in_file, requisites_dict(base.records(REQ_SHEET)))
            if not readable:
                ferr = ["бланк пришёл фото/сканом — бот не может его проверить; пришлите Word или PDF с текстом"]
            errors += ferr
            warnings += fwarn
        if too_big:
            warnings.append("файл больше 20 МБ — бот не может его открыть и не положит в /arhiv; "
                            "лучше сжать (например, ilovepdf.com) и прислать ещё раз")
        if not caption and p.kind.code != "other":
            warnings.append(f"подписи нет — тип понял по названию файла: «{html.escape(hint)}»")
        rows = base.records(DOC_SHEET)
        if f and f.get("unique") and any(f["unique"] in (r.get("Файл TG") or "") for r in rows):
            warnings.append("этот файл уже присылали — записал ещё раз")
        doc_id = new_id("D")
        chat_id = (message.get("chat") or {}).get("id", "")
        record = {
            "ID": doc_id, "Документ": doc_title(p), "Тип": p.kind.title, "Номер": p.number,
            "Дата выдачи": fmt_date(p.issue), "Действует до": fmt_date(p.expiry),
            "Ссылка на файл": message_link(chat_id, message.get("message_id", "")),
            "Ответственный": p.kind.role, "Заметки": (caption or hint)[:300],
            "Статус проверки": STATUS_ERR if errors else STATUS_OK,
            "Ошибки": "; ".join(errors)[:500], "Прислал": sender_name(message), "Получено": stamp(),
            "Файл TG": f"{f['file_id']}|{f['unique']}|{f['name']}" if f else "",
            "Сообщение TG": str(message.get("message_id", "")),
        }
        base.append(DOC_SHEET, record)
        updated = self._update_registers(base, p, record)
        base.log(AGENT, "Документ получен", f"{record['Документ']} от {record['Прислал']}: "
                                             f"{record['Статус проверки']} {record['Ошибки']}"[:900], doc_id)
        return self._reply(p, record, errors, warnings, updated), {"id": doc_id, "errors": errors,
                                                                    "warnings": warnings, "kind": p.kind.code}

    def _update_registers(self, base: Base, p: Parsed, record: Dict[str, Any]) -> List[str]:
        """Copy what the document says into "Машины" / "Водители"."""
        done: List[str] = []
        link = record.get("Ссылка на файл", "")
        if p.kind.code in FLEET_KINDS and p.plates:
            machines = {norm_latin(m.get("Госномер", "")).replace(" ", ""): m for m in base.records(FLEET_SHEET)}
            for plate in p.plates:
                data: Dict[str, Any] = {"Обновлено": stamp()}
                if p.kind.code == "tech_passport":
                    data["Техпаспорт"] = link
                    if p.tonnage:
                        data["Грузоподъёмность (т)"] = p.tonnage
                    if p.model:
                        data["Марка / модель"] = p.model
                elif p.kind.code == "osgo" and p.expiry:
                    data["ОСГО до"] = fmt_date(p.expiry)
                elif p.kind.code == "techinspection" and p.expiry:
                    data["Техосмотр до"] = fmt_date(p.expiry)
                elif p.kind.code == "gps":
                    data["GPS"] = "да"
                elif p.kind.code == "contract_partner":
                    data["Принадлежность"] = "По договору"
                    if p.partner:
                        data["Владелец / партнёр"] = p.partner
                    if p.tonnage:
                        data["Грузоподъёмность (т)"] = p.tonnage
                if p.ownership and "Принадлежность" not in data:
                    data["Принадлежность"] = p.ownership
                existing = machines.get(plate)
                if existing:
                    base.update_fields(FLEET_SHEET, int(existing["_row"]), data)
                else:
                    base.append(FLEET_SHEET, dict(data, **{"Госномер": plate}))
                done.append(f"машина {plate}")
        if p.kind.driver and p.person:
            drivers = {d.get("ФИО", "").strip().lower(): d for d in base.records(DRIVER_SHEET)}
            data = {"Обновлено": stamp()}
            if p.kind.code == "driver_license":
                data.update({"Права (файл)": link})
                if p.categories:
                    data["Категории"] = ", ".join(p.categories)
                if p.expiry:
                    data["Права до"] = fmt_date(p.expiry)
            elif p.expiry:
                data["Медсправка до"] = fmt_date(p.expiry)
            if p.phone:
                data["Телефон"] = p.phone
            if p.plates:
                data["Машина"] = p.plates[0]
            key = p.person.strip().lower()
            if key in drivers:
                base.update_fields(DRIVER_SHEET, int(drivers[key]["_row"]), data)
            else:
                base.append(DRIVER_SHEET, dict(data, **{"ФИО": p.person}))
            done.append(f"водитель {p.person}")
        return done

    def _reply(self, p: Parsed, record: Dict[str, Any], errors: List[str], warnings: List[str],
               updated: List[str]) -> str:
        e = html.escape
        head = "⚠️" if errors else "✅"
        lines = [f"{head} <b>{e(record['Документ'])}</b>"]
        details = []
        if p.number:
            details.append(f"№ {e(p.number)}")
        if p.issue:
            details.append(f"выдан {p.issue.strftime('%d.%m.%Y')}")
        if p.expiry:
            details.append(f"до {p.expiry.strftime('%d.%m.%Y')}")
        if p.categories:
            details.append("кат. " + e(", ".join(p.categories)))
        if p.tonnage:
            details.append(f"{e(p.tonnage)} т")
        if p.ownership:
            details.append(e(p.ownership.lower()))
        if details:
            lines.append(" · ".join(details))
        if p.kind_from == "файл":
            lines.append("<i>Тип понял по тексту файла — если не так, ответьте правильной подписью.</i>")
        if errors:
            lines.append("")
            lines.append("<b>Ошибки:</b>")
            lines += [f"❌ {x}" for x in errors]
        if warnings:
            lines.append("")
            lines += [f"⚠️ {x}" for x in warnings]
        if updated:
            lines.append("")
            lines.append("📒 Обновил: " + e(", ".join(updated)))
        lines.append("")
        if errors:
            lines.append("✏️ Исправьте <b>ответом на это сообщение</b>, например: <code>до 31.12.2027</code>. "
                         "Прислали по ошибке — ответьте <code>удалить</code>.")
        else:
            lines.append(f"Записал в «Документы» · {e(record['ID'])}")
        return "\n".join(lines)

    def correct(self, reply_to_id: str, correction: str, who: str) -> Optional[str]:
        """An employee replied to the bot's message (or to the file) with a fix: new values win."""
        base = self._base()
        row = None
        for r in base.records(DOC_SHEET):
            if reply_to_id in (r.get("Сообщение TG") or "").split("/"):
                row = r
        if row is None:
            return None
        if correction.strip().lower().rstrip(".!") in DELETE_WORDS:
            base.update_fields(DOC_SHEET, int(row["_row"]), {"Статус проверки": STATUS_DELETED, "Ошибки": ""})
            base.log(AGENT, "Документ удалён", f"{row.get('Документ')} — {who}", row.get("ID", ""))
            return f"🗑 Убрал из базы: {html.escape(row.get('Документ', ''))}. Напоминаний по нему не будет."
        old_caption = row.get("Заметки", "")
        p = parse_caption(old_caption)
        if p.kind.code == "form":
            return ("📄 Бланк ответом не исправить — поправьте файл и пришлите его заново "
                    "с подписью «заявка …». Бот проверит ещё раз.")
        n = parse_caption(correction, kind_hint=p.kind)
        if n.kind_from == "подпись":
            p.kind = n.kind
        for attr in ("number", "issue", "expiry", "year_only", "person", "partner", "ownership", "tonnage",
                     "model", "phone"):
            if getattr(n, attr):
                setattr(p, attr, getattr(n, attr))
        if n.expiry or n.issue or n.bad_dates:
            p.bad_dates = n.bad_dates
        if n.plates or n.bad_plates:
            p.plates, p.bad_plates = n.plates, n.bad_plates
        if n.categories:
            p.categories = n.categories
        p.caption = f"{old_caption} | испр.: {correction}".strip()
        errors, warnings = check_parsed(p, has_file=bool(row.get("Файл TG")), readable=True,
                                        warn_days=self.warn_days)
        fields = {
            "Документ": doc_title(p), "Тип": p.kind.title, "Номер": p.number,
            "Дата выдачи": fmt_date(p.issue), "Действует до": fmt_date(p.expiry),
            "Ответственный": p.kind.role, "Заметки": p.caption[:300],
            "Статус проверки": STATUS_ERR if errors else STATUS_FIXED, "Ошибки": "; ".join(errors)[:500],
        }
        base.update_fields(DOC_SHEET, int(row["_row"]), fields)
        record = dict(row, **fields)
        updated = self._update_registers(base, p, record)
        base.log(AGENT, "Документ исправлен", f"{fields['Документ']} — {who}: {correction}"[:900], row.get("ID", ""))
        return self._reply(p, record, errors, warnings, updated)

    # ---- albums: several photos sent at once (e.g. both sides of a techpassport) carry one caption
    def album_page(self, message: Dict[str, Any]) -> bool:
        """A photo of an album without its own caption: attach it to the album's document.
        Returns True when the message was taken care of (no reply needed)."""
        group = message.get("media_group_id")
        caption = (message.get("caption") or "").strip()
        f = message_file(message)
        if not group or caption or f is None:
            return False
        entry = self._albums.setdefault(str(group), {"doc_id": "", "pending": []})
        part = f"{f['file_id']}|{f['unique']}|{f['name']}"
        if entry["doc_id"]:
            self._attach(entry["doc_id"], [part])
        else:
            entry["pending"].append(part)
        return True

    def album_document(self, message: Dict[str, Any], doc_id: str) -> None:
        group = message.get("media_group_id")
        if not group:
            return
        entry = self._albums.setdefault(str(group), {"doc_id": "", "pending": []})
        entry["doc_id"] = doc_id
        if entry["pending"]:
            self._attach(doc_id, entry["pending"])
            entry["pending"] = []
        if len(self._albums) > 200:
            for key in list(self._albums)[:100]:
                self._albums.pop(key, None)

    def _attach(self, doc_id: str, parts: List[str]) -> None:
        base = self._base()
        row = base.find(DOC_SHEET, "ID", doc_id)
        if row:
            files = ";".join([x for x in [row.get("Файл TG", "")] + parts if x])
            base.update_fields(DOC_SHEET, int(row["_row"]), {"Файл TG": files})

    def register_reply(self, doc_id: str, bot_message_id: Any) -> None:
        base = self._base()
        row = base.find(DOC_SHEET, "ID", doc_id)
        if row:
            ids = (row.get("Сообщение TG") or "")
            base.update_fields(DOC_SHEET, int(row["_row"]), {"Сообщение TG": f"{ids}/{bot_message_id}"})

    def check_form_only(self, text_in_file: str) -> str:
        from .documents import requisites_dict, REQ_SHEET
        base = self._base()
        errors, warnings = check_form(text_in_file, requisites_dict(base.records(REQ_SHEET)))
        lines = ["🔍 <b>Проверка бланка</b>"]
        lines += [f"❌ {x}" for x in errors] + [f"⚠️ {x}" for x in warnings]
        if not errors and not warnings:
            lines.append("✅ Ошибок не нашёл: реквизиты наши, пустых полей нет. Подпись и печать проверьте сами.")
        return "\n".join(lines)

    # ---- summaries
    def fleet_text(self) -> str:
        return format_fleet(fleet_status(self._base().records(FLEET_SHEET)))

    def drivers_text(self) -> str:
        return format_drivers(driver_status(self._base().records(DRIVER_SHEET)))

    def archive(self, kinds: Optional[List[str]] = None) -> List[Tuple[str, str]]:
        """(file_id, file name) of all valid documents that came through Telegram."""
        out = []
        for row in self._base().records(DOC_SHEET):
            if not row.get("Файл TG") or not is_valid_doc(row):
                continue
            if kinds and row_kind(row) not in kinds:
                continue
            safe = re.sub(r"[^\w\- .]", "_", (row.get("Документ") or "документ"))[:70].strip()
            parts = [x for x in row["Файл TG"].split(";") if x.strip()]
            for i, part in enumerate(parts, start=1):
                file_id, _, rest = part.partition("|")
                name = rest.partition("|")[2] or "file"
                ext = name.rsplit(".", 1)[-1] if "." in name else "bin"
                page = f" стр{i}" if len(parts) > 1 else ""
                out.append((file_id, f"{safe} ({row.get('ID', '')}){page}.{ext}"))
        return out

    async def build_archive(self, kinds: Optional[List[str]] = None, max_bytes: int = 45 * 1024 * 1024
                            ) -> Tuple[bytes, int, List[str]]:
        items = await asyncio.to_thread(self.archive, kinds)
        buf = io.BytesIO()
        total, skipped = 0, []
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_id, name in items:
                try:
                    content = await self.telegram.download(file_id)
                except Exception as exc:
                    skipped.append(f"{name}: {exc}")
                    continue
                if total + len(content) > max_bytes:
                    skipped.append(f"{name}: архив больше 45 МБ")
                    continue
                zf.writestr(name, content)
                total += len(content)
        return buf.getvalue(), len(items) - len(skipped), skipped

    # ---- daily reminders
    def reminder_text(self, now: Optional[datetime] = None) -> str:
        now = now or now_local()
        base = self._base()
        staff = base.records(STAFF_SHEET)
        docs = base.records(DOC_SHEET)
        e = html.escape
        lines = [f"📌 <b>Документы — что сделать сегодня</b> · {now.strftime('%d.%m.%Y')}"]
        bad = [r for r in docs if r.get("Статус проверки") == STATUS_ERR]
        if bad:
            lines.append("")
            lines.append(f"<b>❌ Документы с ошибками ({len(bad)})</b> — исправьте ответом на сообщение бота:")
            for r in bad[:10]:
                who = r.get("Прислал") or self.mention(staff, r.get("Ответственный", ROLE_DOCS))
                link = r.get("Ссылка на файл", "")
                ref = f' <a href="{e(link)}">файл</a>' if link.startswith("http") else ""
                lines.append(f"• {e(r.get('Документ'))} — {e(r.get('Ошибки'))[:150]} · {e(who)}{ref}")
        expired, soon = [], []
        for r in docs:
            if r.get("Статус проверки") in (STATUS_ERR, STATUS_DELETED):
                continue
            until = parse_date(r.get("Действует до"))
            if until is None:
                continue
            left = (until.date() - now.date()).days
            if left < 0:
                expired.append((r, until))
            elif left <= self.warn_days:
                soon.append((r, until, left))
        if expired:
            lines.append("")
            lines.append("<b>⛔ Просрочены</b> — нужны новые:")
            lines += [f"• {e(r.get('Документ'))} (до {u.strftime('%d.%m.%Y')}) · "
                      f"{self.mention(staff, r.get('Ответственный') or ROLE_DOCS)}" for r, u in expired[:10]]
        if soon:
            lines.append("")
            lines.append(f"<b>⏳ Кончаются в ближайшие {self.warn_days} дней:</b>")
            lines += [f"• {e(r.get('Документ'))} — через {left} дн. · "
                      f"{self.mention(staff, r.get('Ответственный') or ROLE_DOCS)}" for r, u, left in soon[:10]]
        fs = fleet_status(base.records(FLEET_SHEET), now)
        ds = driver_status(base.records(DRIVER_SHEET), now)
        fleet_lines = []
        for key, title in (("no_osgo", "нет действующего ОСГО"), ("no_inspection", "нет техосмотра"),
                           ("no_gps", "нет GPS"), ("no_passport", "нет техпаспорта")):
            if fs[key]:
                fleet_lines.append(f"• {title}: {short_list(fs[key], 6)}")
        if ds["expired"]:
            fleet_lines.append(f"• права просрочены: {short_list(ds['expired'], 6)}")
        if fleet_lines:
            lines.append("")
            lines.append(f"<b>🚛 Машины и водители</b> · {self.mention(staff, ROLE_DISPATCH)}")
            lines += fleet_lines
        if self.tender_checker is not None:
            try:
                tender_lines = self.tender_checker.open_items_text(base, staff, now)
            except Exception:
                logger.exception("Tender re-check failed")
                tender_lines = []
            if tender_lines:
                lines.append("")
                lines += tender_lines
        if len(lines) == 1:
            return ""
        lines.append("")
        lines.append("Присылайте документы в эту группу с подписью. Подсказка: /pomosh")
        return "\n".join(lines)

    async def tick(self, force: bool = False) -> Dict[str, Any]:
        if not getattr(self.telegram, "configured", False):
            return {"skipped": "telegram_not_configured"}
        now = now_local()
        if not force and not (self.reminder_hour <= now.hour < 19):
            return {"skipped": "not_time"}
        if self._lock.locked():
            return {"skipped": "busy"}
        day = now.strftime('%Y-%m-%d')
        if not force and self._done_day == day:
            return {"skipped": "already_sent_today"}      # no Sheets read: Google allows ~60 reads a minute
        async with self._lock:
            key = f"doc_intake:reminder:{day}"
            registry = await asyncio.to_thread(self.registry_load)
            if not force and key in registry:
                self._done_day = day
                return {"skipped": "already_sent_today"}
            text = await asyncio.to_thread(self.reminder_text, now)
            if text:
                await self.telegram.send(text, chat_id=self.chat_id)
            await asyncio.to_thread(self.registry_save, key, "sent" if text else "empty",
                                    "Напоминание Документоведа")
            self._done_day = day
            self.last_result = {"time": stamp(), "sent": bool(text), "chars": len(text)}
            return self.last_result
