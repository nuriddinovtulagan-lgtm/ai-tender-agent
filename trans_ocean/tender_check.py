"""Tender check (V45): the technical specification (ТЗ) against what the company has in the base.

/tender with the ТЗ (PDF or Word with text) in the management or documents group:
- finds the requirements in the text (Uzbek or Russian): licence, permit for heavy and oversized
  cargo, number of trucks and how many must be on the company's balance, tonnage, GPS, driver
  categories, insurance, tax/MIB certificates, financial statements, experience;
- checks each against "Документы", "Машины" and "Водители" (only valid documents count: not expired
  and without mistakes);
- writes the result to "Проверки тендеров" and creates a task in "Задачи" for every gap, assigned to
  the responsible employee (sheet "Сотрудники");
- the daily reminder of the Document specialist checks the gaps again: a gap closed by a new
  document is marked ✅ and its task is closed, the rest are reminded until done.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .base import OPEN_TASK_STATUSES, Base, new_id, now_local, parse_date, stamp
from .doc_intake import (DOC_SHEET, DRIVER_SHEET, FLEET_SHEET, ROLE_ACCOUNT, ROLE_DISPATCH, ROLE_DOCS,
                         STAFF_SHEET, DocIntake, driver_status, fleet_status, is_valid_doc, row_kind)

AGENT = "Документовед"
CHECK_SHEET = "Проверки тендеров"
OK, MISSING, INFO = "✅", "❌", "ℹ️"

INTERCITY_KEYS = ("междугород", "shaharlararo", "respublika", "республик", "международ", "xalqaro", "по узбекистан",
                  "viloyatlararo", "межобласт")


@dataclass
class Requirement:
    code: str
    title: str
    role: str = ROLE_DOCS


def clean(text: str) -> str:
    t = (text or "").lower()
    for ch in "‘’ʻʼ`´":
        t = t.replace(ch, "'")
    return re.sub(r"\s+", " ", t)


def _num(pattern: str, text: str) -> Optional[int]:
    m = re.search(pattern, text)
    if not m:
        return None
    for g in m.groups():
        if g and g.isdigit():
            return int(g)
    return None


def find_amount(text: str) -> str:
    """The largest sum in the text (the total of the annex), formatted with spaces."""
    best = 0.0
    for m in re.finditer(r"(?<![\d,.])(\d{1,3}(?:[  ]\d{3}){2,})(?:[.,](\d{2}))?(?!\d)", text or ""):
        value = float(re.sub(r"\D", "", m.group(1)))
        best = max(best, value)
    return f"{best:,.0f}".replace(",", " ") if best else ""


def extract_requirements(text: str) -> Tuple[List[Requirement], List[str]]:
    """(requirements checked against the base, conditions shown for information)."""
    t = clean(text)
    reqs: List[Requirement] = []
    info: List[str] = []
    countrywide = any(k in t for k in ("respublikasi bo'ylab", "республики узбекистан", "по всей", "viloyat",
                                       "область", "областям", "регионам", "filiallar"))
    if "litsenziya" in t or "лицензи" in t or countrywide or "tashish" in t or "перевоз" in t:
        reqs.append(Requirement("license_intercity" if countrywide else "license",
                                "Лицензия на междугородние перевозки грузов" if countrywide
                                else "Лицензия на перевозку грузов"))
    if any(k in t for k in ("og'ir yuk", "yirik hajmli", "тяжеловес", "крупногабарит", "негабарит")):
        reqs.append(Requirement("doc:permit_heavy", "Разрешение на тяжеловесные и крупногабаритные грузы"))
    total = _num(r"(\d+)\s*(?:tadan|ta)\s+kam\s+bo'lmagan\s+(?:yuk\s+)?(?:mashina|avtotransport|transport)", t) \
        or _num(r"(?:yuk\s+mashinalari|avtopark\w*)\D{0,60}?(\d+)\s*tadan\s+kam\s+bo'lmagan", t) \
        or _num(r"не\s+менее\s+(\d+)\s*(?:ед\w*|грузов\w*|автомоб\w*|машин\w*|транспорт\w*)", t)
    own = _num(r"kamida\s+(\d+)\s*(?:donasi|tasi|ta)\s+(?:korxona\s+)?balans", t) \
        or _num(r"(?:из\s+них\s+)?не\s+менее\s+(\d+)\D{0,40}на\s+балансе", t) \
        or _num(r"на\s+балансе\D{0,40}не\s+менее\s+(\d+)", t)
    if total or own:
        reqs.append(Requirement(f"fleet:{total or 0}:{own or 0}",
                                f"Не меньше {total or '?'} грузовиков" + (f", из них {own} на балансе" if own else ""),
                                ROLE_DISPATCH))
    lo_hi = re.search(r"(\d+)\s*tonnadan\s+(\d+)\s*tonnagacha", t) or \
        re.search(r"от\s+(\d+)\s*(?:т\b|тонн\w*)\s+до\s+(\d+)\s*(?:т\b|тонн\w*)", t)
    if lo_hi:
        reqs.append(Requirement(f"tonnage:{lo_hi.group(1)}:{lo_hi.group(2)}:{total or 0}",
                                f"Машины грузоподъёмностью {lo_hi.group(1)}–{lo_hi.group(2)} т", ROLE_DISPATCH))
    if "gps" in t or "жпс" in t or "спутников" in t:
        reqs.append(Requirement(f"gps:{total or 0}", "GPS на машинах", ROLE_DISPATCH))
    if any(k in t for k in ("toifali haydovchilik", "haydovchilik guvohnoma", "категори", "водительск")):
        reqs.append(Requirement(f"drivers:{own or 1}", "Водители с правами категории C/CE", ROLE_DISPATCH))
    if any(k in t for k in ("sug'urta", "страхов")):
        reqs.append(Requirement("doc:cargo_insurance", "Страхование грузов (полис)", ROLE_ACCOUNT))
        if "осго" in t or "osgo" in t or "avtotransport vositalari egalarining" in t:
            reqs.append(Requirement("doc:osgo", "Полисы ОСГО на машины", ROLE_DISPATCH))
    if any(k in t for k in ("soliq qarz", "налогов", "soliq to'lovlari")):
        reqs.append(Requirement("doc:tax", "Справка об отсутствии налоговой задолженности", ROLE_ACCOUNT))
    if any(k in t for k in ("mib", "majburiy ijro", "исполнительн")):
        reqs.append(Requirement("doc:mib", "Справка MIB (нет долгов)", ROLE_ACCOUNT))
    if any(k in t for k in ("moliyaviy", "финансов", "баланс", "balans")):
        reqs.append(Requirement("doc:balance", "Бухгалтерский баланс / финансовая отчётность", ROLE_ACCOUNT))
    if any(k in t for k in ("tajriba", "опыт", "референс", "tavsiya")):
        reqs.append(Requirement("doc:reference", "Подтверждение опыта (договоры, отзывы)", ROLE_DOCS))

    hours = _num(r"(\d+)\s*soat\s+ichida", t) or _num(r"в\s+течение\s+(\d+)\s*час", t)
    if hours:
        info.append(f"подача машины в течение {hours} часов по заявке заказчика")
    if "boshqa mijoz" in t or "других клиентов" in t or "догруз" in t:
        info.append("машина везёт только груз заказчика — догружать чужой груз нельзя")
    trip_docs = [name for keys, name in (
        (("ttn", "ттн", "tovar-transport"), "ТТН"),
        (("fotosurat", "videotasvir", "фото"), "фото/видео погрузки и разгрузки"),
        (("dalolatnoma", "акт "), "акт выполненных работ"),
        (("hisob varaq", "счёт-фактур", "счет-фактур", "hisob-faktura"), "счёт-фактура"),
    ) if any(k in t for k in keys)]
    if trip_docs:
        info.append("по каждому рейсу сдавать: " + ", ".join(trip_docs))
    amount = find_amount(text)
    if amount:
        info.insert(0, f"сумма по ТЗ: {amount} сум")
    m = re.search(r"(20\d{2})\s*yil\w*\s+yakuniga", t) or re.search(r"до\s+конца\s+(20\d{2})", t)
    if m:
        info.append(f"срок оказания услуг: до конца {m.group(1)} года")
    seen, unique = set(), []
    for r in reqs:
        if r.code not in seen:
            seen.add(r.code)
            unique.append(r)
    return unique, info


def evaluate(code: str, docs: List[Dict[str, str]], machines: List[Dict[str, str]], drivers: List[Dict[str, str]],
             now: Optional[datetime] = None) -> Tuple[bool, str, str]:
    """(satisfied, what the base has, what to do)."""
    now = now or now_local()
    parts = code.split(":")
    valid = [d for d in docs if is_valid_doc(d, now)]
    if parts[0] in ("license", "license_intercity"):
        lic = [d for d in valid if row_kind(d) == "license"]
        if parts[0] == "license_intercity":
            good = [d for d in lic if any(k in " ".join([d.get("Документ", ""), d.get("Заметки", ""), d.get("Тип", "")]).lower()
                                          for k in INTERCITY_KEYS)]
            if good:
                return True, f"есть: {good[0].get('Документ')} {good[0].get('Номер', '')}".strip(), ""
            if lic:
                return (False, "в базе только лицензия на городские и пригородные перевозки",
                        "прислать лицензию на междугородние перевозки с подписью «лицензия междугородние №… от …»")
            return False, "нет в базе", "прислать лицензию с подписью «лицензия междугородние №… от …»"
        if lic:
            return True, f"есть: {lic[0].get('Документ')}", ""
        return False, "нет в базе", "прислать лицензию в группу документов"
    if parts[0] == "doc":
        kind = parts[1]
        found = [d for d in valid if row_kind(d) == kind]
        if found:
            until = parse_date(found[0].get("Действует до"))
            return True, "есть" + (f", до {until.strftime('%d.%m.%Y')}" if until else ""), ""
        bad = [d for d in docs if row_kind(d) == kind]
        if bad:
            return False, "в базе есть, но просрочен или с ошибками", "прислать действующий документ"
        return False, "нет в базе", "прислать в группу документов с подписью"
    fs = fleet_status(machines, now)
    if parts[0] == "fleet":
        need, need_own = int(parts[1] or 0), int(parts[2] or 0)
        have = f"в базе {fs['total']} машин, на балансе {fs['own']}"
        todo = []
        if fs["total"] < need:
            todo.append(f"прислать техпаспорта / договоры сотрудничества ещё на {need - fs['total']} машин")
        if fs["own"] < need_own:
            todo.append(f"отметить свои машины («на балансе» в подписи техпаспорта) — не хватает {need_own - fs['own']}")
        return not todo, have, "; ".join(todo)
    if parts[0] == "tonnage":
        lo, hi, need = float(parts[1]), float(parts[2]), int(parts[3] or 0) or 1
        count = fs["in_range"](lo, hi)
        todo = f"указать грузоподъёмность в подписи техпаспорта (нет у: {', '.join(fs['no_tons'][:5])})" \
            if fs["no_tons"] else f"не хватает машин {parts[1]}–{parts[2]} т: {need - count}"
        return count >= need, f"{count} машин {parts[1]}–{parts[2]} т", "" if count >= need else todo
    if parts[0] == "gps":
        need = int(parts[1] or 0) or max(fs["total"], 1)
        ok = fs["gps"] >= need
        return ok, f"GPS у {fs['gps']} машин", "" if ok else \
            f"прислать договор GPS / список машин с трекерами (с госномерами); не хватает {need - fs['gps']}"
    if parts[0] == "drivers":
        ds = driver_status(drivers, now)
        need = max(int(parts[1] or 1), 1)
        ok = ds["truck_ok"] >= need
        return ok, f"{ds['truck_ok']} водителей с действующими правами C/CE", "" if ok else \
            f"прислать права водителей (ФИО, категория, срок); нужно ещё {need - ds['truck_ok']}"
    return False, "", ""


class TenderChecker:
    def __init__(self, intake: DocIntake):
        self.intake = intake

    def _data(self, base: Base) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], List[Dict[str, str]]]:
        return base.records(DOC_SHEET), base.records(FLEET_SHEET), base.records(DRIVER_SHEET)

    def check(self, text: str, tender_name: str, due: str = "") -> str:
        base = self.intake._base()
        if len(clean(text)) < 200:
            return ("⚠️ В файле почти нет текста (скан или фото). Пришлите ТЗ в PDF с текстом или Word — "
                    "или перешлите его Claude в чат проекта.")
        reqs, info = extract_requirements(text)
        if not reqs:
            return "⚠️ Не нашёл в файле требований к исполнителю. Это точно техническое задание?"
        docs, machines, drivers = self._data(base)
        staff = base.records(STAFF_SHEET)
        open_titles = {t.get("Задача", "") for t in base.records("Задачи")
                       if t.get("Статус", "Новая") in OPEN_TASK_STATUSES}
        check_id = new_id("TZ")
        e = html.escape
        lines = [f"🏷 <b>Проверка ТЗ: {e(tender_name)}</b>", ""]
        rows, ready, tasks = [], 0, 0
        for r in reqs:
            ok, have, todo = evaluate(r.code, docs, machines, drivers)
            task_id = ""
            if ok:
                ready += 1
                lines.append(f"{OK} {e(r.title)} — {e(have)}")
            else:
                who = DocIntake.mention(staff, r.role)
                lines.append(f"{MISSING} {e(r.title)} — {e(have)}\n      → {e(todo)} · {who}")
                title = f"{tender_name[:60]}: {r.title}"
                if title not in open_titles:
                    task_id = base.create_task(title, agent=AGENT, assignee=r.role, due=due,
                                               notes=f"Проверка ТЗ {check_id}. {todo}")
                    tasks += 1
            rows.append({"ID": check_id, "Дата": stamp(), "Тендер": tender_name, "Требование": r.title,
                         "Код": r.code, "Статус": OK if ok else MISSING, "Что сделать": todo,
                         "Ответственный": r.role, "Задача": task_id, "Проверено": stamp()})
        for x in info:
            rows.append({"ID": check_id, "Дата": stamp(), "Тендер": tender_name, "Требование": x, "Код": "info",
                         "Статус": INFO, "Проверено": stamp()})
        base.append_many(CHECK_SHEET, rows)
        if info:
            lines.append("")
            lines.append("<b>Условия ТЗ:</b>")
            lines += [f"{INFO} {e(x)}" for x in info]
        lines.append("")
        lines.append(f"<b>Готово {ready} из {len(reqs)}.</b>" +
                     (f" Задач создано: {tasks}. Напоминаю каждый день, пока не закроем." if ready < len(reqs) else
                      " Можно собирать пакет: /arhiv"))
        lines.append("<i>Список документов для участия будет в закупочной документации — пришлите её /tender, "
                     "когда объявят. Подпись, печать и цену проверяет человек.</i>")
        base.log(AGENT, "Проверка ТЗ", f"{tender_name}: готово {ready} из {len(reqs)}", check_id)
        return "\n".join(lines)

    def recheck(self, base: Base, now: Optional[datetime] = None) -> Dict[str, List[Dict[str, str]]]:
        """Evaluate every open gap again; closed ones are marked ✅ and their tasks closed."""
        now = now or now_local()
        rows = [r for r in base.records(CHECK_SHEET) if r.get("Статус") == MISSING]
        if not rows:
            return {}
        docs, machines, drivers = self._data(base)
        still: Dict[str, List[Dict[str, str]]] = {}
        for r in rows:
            ok, have, todo = evaluate(r.get("Код", ""), docs, machines, drivers, now)
            if ok:
                base.update_fields(CHECK_SHEET, int(r["_row"]), {"Статус": OK, "Что сделать": "",
                                                                 "Проверено": stamp()})
                if r.get("Задача"):
                    base.set_task_status(r["Задача"], "Готово", "Документовед (документ получен)")
                base.log(AGENT, "Требование ТЗ закрыто", f"{r.get('Тендер')}: {r.get('Требование')}", r.get("ID", ""))
            else:
                r["Что сделать"] = todo or r.get("Что сделать", "")
                still.setdefault(r.get("Тендер", ""), []).append(r)
        return still

    def open_items_text(self, base: Base, staff: List[Dict[str, str]], now: Optional[datetime] = None) -> List[str]:
        still = self.recheck(base, now)
        e = html.escape
        lines: List[str] = []
        for tender, items in still.items():
            lines.append(f"<b>🏷 {e(tender)} — не хватает ({len(items)}):</b>")
            for r in items[:10]:
                lines.append(f"• {e(r.get('Требование'))} → {e(r.get('Что сделать'))[:160]} · "
                             f"{DocIntake.mention(staff, r.get('Ответственный') or ROLE_DOCS)}")
        return lines

    def status_text(self) -> str:
        base = self.intake._base()
        lines = self.open_items_text(base, base.records(STAFF_SHEET))
        if not lines:
            return ("✅ По проверенным ТЗ всё есть (или проверок ещё не было).\n"
                    "Пришлите ТЗ файлом с подписью <code>/tender Название тендера</code>.")
        return "\n".join(["📋 <b>Чего не хватает для тендеров</b>", ""] + lines)
