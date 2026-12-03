"""Start of tender preparation (V46): the owner says "участвуем", agents and employees start in parallel.

How it works
- Every new tender message and deadline alert in the tender group carries two buttons:
  "✅ Участвуем" and "❌ Не участвуем". The same can be said with a command in the tender,
  management or documents group: /uchastvuem 527521 (lot number or link).
- "Участвуем": the bot
  1) sets the tender's status to "Готовим заявку" in "Тендеры";
  2) creates a task for every role with a due date counted back from the deadline
     (lawyer, documents, dispatcher, accountant, owner's approval, submission on UZEX);
  3) posts the plan to the documents group, mentioning the employees from "Сотрудники",
     with a "✅ Сделано" button for every task;
  4) downloads the technical specification from UZEX when it can and checks it against the base
     (tender_check.py) — the gaps become tasks too and are reminded every day.
- "Не участвуем": status "Отказ (не участвуем)", deadline alerts stop.
- Employees press "✅ Сделано" under their task — the task is closed with their name; when all are
  done the bot says the application is ready for submission.
Nothing is submitted by the bot: it plans, reminds and checks; people decide and submit.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .base import Base, now_local, stamp
from .doc_intake import (ROLE_ACCOUNT, ROLE_DISPATCH, ROLE_DOCS, ROLE_OWNER, ROLE_PRICE, STAFF_SHEET, DocIntake)

AGENT = "Координатор"
STATUS_GO = "Готовим заявку"
STATUS_NO = "Отказ (не участвуем)"


@dataclass
class Step:
    key: str
    role: str
    title: str
    days_before: float          # how long before the deadline it must be done
    hint: str


STEPS: List[Step] = [
    Step("law", ROLE_OWNER, "Проверить условия и проект договора", 3,
         "Юрист: пришлите объявление PDF с подписью /analiz в группу управления"),
    Step("docs", ROLE_DOCS, "Собрать квалификационные документы по ТЗ", 2,
         "Документовед сверит с ТЗ; недостающее — в группу документов; архив — /arhiv"),
    Step("trucks", ROLE_DISPATCH, "Подобрать машины и перевозчиков по маршруту", 2,
         "/mashina маршрут — свободные машины; /mashiny — наш парк"),
    Step("price", ROLE_PRICE, "Рассчитать цену и подготовить ценовое предложение", 2,
         "Ценовой агент пришлёт анализ рынка по лоту; пересчитать: /cena № лота, /price Откуда Куда тент"),
    Step("approve", ROLE_OWNER, "Утвердить цену и пакет заявки", 1, "Владелец"),
    Step("submit", ROLE_DOCS, "Подать заявку на UZEX", 0.25, "Подпись ЭЦП, проверка всех файлов перед подачей"),
]


def plan(deadline: Optional[datetime], now: Optional[datetime] = None) -> List[Tuple[Step, datetime]]:
    """Due date of every step: counted back from the deadline, never earlier than now.
    With little time left the steps squeeze together, the order stays the same."""
    now = now or now_local()
    if deadline is None:
        deadline = now + timedelta(days=5)
    total = max((deadline - now).total_seconds(), 0)
    longest = max(s.days_before for s in STEPS) * 86400
    out = []
    for step in STEPS:
        before = step.days_before * 86400
        if total < longest + 86400:
            # Not enough time: keep the proportions inside the time that is left.
            before = total * (step.days_before * 86400 / (longest + 86400 * 0.5))
        due = max(deadline - timedelta(seconds=before), now)
        out.append((step, due))
    return out


def parse_lot_ref(text: str) -> str:
    """Lot id from "/uchastvuem 527521", a link ".../lot/527521" or a display number "26110012527521"."""
    m = re.search(r"/lot/(\d{4,})", text or "")
    if m:
        return m.group(1)
    m = re.search(r"\b(\d{14,15})\b", text or "")
    if m:
        return str(int(m.group(1)[-6:]))          # display_no ends with the lot id
    m = re.search(r"\b(\d{5,7})\b", text or "")
    return m.group(1) if m else ""


def buttons_for_lot(lot_id: str) -> List[List[Dict[str, str]]]:
    return [[{"text": "✅ Участвуем", "callback_data": f"t:go:{lot_id}"},
             {"text": "❌ Не участвуем", "callback_data": f"t:no:{lot_id}"}]]


def remove_lot_buttons(keyboard: List[List[Dict[str, str]]], lot_id: str) -> List[List[Dict[str, str]]]:
    """The keyboard without the "Участвуем / Не участвуем" buttons of one lot."""
    marks = {f"t:go:{lot_id}", f"t:no:{lot_id}"}
    out = []
    for row in keyboard or []:
        row = [b for b in row if b.get("callback_data") not in marks]
        if row:
            out.append(row)
    return out


def fmt_amount(value: Any) -> str:
    text = str(value or "").strip()
    digits = re.sub(r"[^\d.]", "", text.replace(",", "."))
    try:
        number = float(digits)
    except ValueError:
        return text
    return f"{number:,.0f}".replace(",", " ") if number >= 1000 else text


def parse_callback(data: str) -> Optional[Tuple[str, str]]:
    m = re.fullmatch(r"t:(go|no|done):([\w\-]{1,40})", data or "")
    return (m.group(1), m.group(2)) if m else None


def due_text(d: datetime, now: Optional[datetime] = None) -> str:
    now = now or now_local()
    if d.date() == now.date():
        return f"сегодня до {d.strftime('%H:%M')}"
    return d.strftime("%d.%m %H:%M")


class TenderStart:
    def __init__(self, intake: DocIntake):
        self.intake = intake

    def _base(self) -> Base:
        return self.intake._base()

    def start(self, lot: Dict[str, Any], who: str, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Create the tasks of the preparation. lot: lot_id, title, customer, amount, currency, deadline, url."""
        now = now or now_local()
        base = self._base()
        title = str(lot.get("title") or f"Лот {lot.get('lot_id')}")[:120]
        short = f"Лот {lot.get('lot_id')}"
        existing = {t.get("Задача", ""): t for t in base.records("Задачи")}
        tasks = []
        for step, due in plan(lot.get("deadline"), now):
            name = f"{short}: {step.title}"
            if name in existing and existing[name].get("Статус") not in ("Готово", "Отклонено"):
                tasks.append((step, due, existing[name].get("ID", "")))
                continue
            task_id = base.create_task(name, agent=AGENT, assignee=step.role, due=due.strftime("%Y-%m-%d %H:%M"),
                                       link=str(lot.get("url") or ""), notes=f"{title}. {step.hint}"[:480])
            tasks.append((step, due, task_id))
        base.log(AGENT, "Участвуем в тендере", f"{title} — решение: {who}", str(lot.get("lot_id", "")))
        return {"tasks": tasks, "title": title}

    def plan_message(self, lot: Dict[str, Any], tasks: List[Tuple[Step, datetime, str]], who: str
                     ) -> Tuple[str, List[List[Dict[str, str]]]]:
        base = self._base()
        staff = base.records(STAFF_SHEET)
        e = html.escape
        deadline = lot.get("deadline")
        lines = [
            "🚀 <b>НАЧИНАЕМ ПОДГОТОВКУ К ТЕНДЕРУ</b>",
            "",
            f"<b>{e(str(lot.get('title') or ''))}</b>",
            f"🏢 {e(str(lot.get('customer') or 'заказчик не указан'))}",
            f"💰 {e(fmt_amount(lot.get('amount')))} {e(str(lot.get('currency') or ''))}".rstrip(),
        ]
        if deadline:
            left = deadline - now_local()
            days = max(left.days, 0)
            lines.append(f"📅 Окончание подачи: <b>{deadline.strftime('%d.%m.%Y %H:%M')}</b>"
                         f" (осталось {days} дн. {max(left.seconds // 3600, 0)} ч.)")
        lines += ["", f"Решение: {e(who)}", "", "<b>Кто что делает:</b>"]
        buttons: List[List[Dict[str, str]]] = []
        for n, (step, due, task_id) in enumerate(tasks, start=1):
            lines.append(f"{n}. {e(step.title)} — {DocIntake.mention(staff, step.role)} · до {due_text(due)}")
            lines.append(f"    <i>{e(step.hint)}</i>")
            if task_id:
                buttons.append([{"text": f"✅ {n}. Сделано: {step.title[:30]}", "callback_data": f"t:done:{task_id}"}])
        lines += ["", "Когда задача выполнена — нажмите «Сделано» под ней. Бот напоминает каждый день.",
                  "ТЗ присылайте в группу документов — бот сам сверит требования с нашей базой."]
        if lot.get("url"):
            lines += ["", f"🔗 {e(str(lot['url']))}"]
        return "\n".join(lines), buttons

    def done(self, task_id: str, who: str) -> Tuple[Optional[Dict[str, str]], List[Dict[str, str]]]:
        """Close a task; returns (task, open tasks of the same lot)."""
        base = self._base()
        task = base.set_task_status(task_id, "Готово", who)
        if task is None:
            return None, []
        prefix = (task.get("Задача") or "").split(":", 1)[0] + ":"
        still = [t for t in base.records("Задачи")
                 if (t.get("Задача") or "").startswith(prefix) and t.get("ID") != task_id
                 and t.get("Статус", "Новая") not in ("Готово", "Отклонено", "Утверждено")]
        return task, still

    @staticmethod
    def done_text(task: Dict[str, str], still: List[Dict[str, str]], who: str) -> str:
        e = html.escape
        lines = [f"✅ <b>Сделано</b>: {e(task.get('Задача', ''))} · {e(who)} · {stamp()}"]
        if still:
            lines.append(f"Осталось задач по лоту: {len(still)}")
            lines += [f"• {e(t.get('Задача', '').split(':', 1)[-1].strip())} — {e(t.get('Ответственный', ''))}"
                      for t in still[:8]]
        else:
            lines.append("🎉 Все задачи по лоту выполнены — заявка готова к подаче. Проверьте файлы и подпишите ЭЦП.")
        return "\n".join(lines)


# ---------------------------------------------------------------- control (V46.1)

def is_open_task(t: Dict[str, str]) -> bool:
    return t.get("Статус", "Новая") not in ("Готово", "Отклонено", "Утверждено")


def lot_tasks(tasks: List[Dict[str, str]]) -> List[Dict[str, str]]:
    return [t for t in tasks if (t.get("Задача") or "").startswith("Лот ") and is_open_task(t)]


def task_alerts(tasks: List[Dict[str, str]], sent: set, now: datetime, soon_hours: float = 3
                ) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], List[str]]:
    """(due soon, overdue, registry keys to remember). Due soon is told once, overdue once a day."""
    from .base import parse_date
    soon, late, keys = [], [], []
    for t in lot_tasks(tasks):
        due = parse_date(t.get("Срок"))
        if due is None:
            continue
        left = (due - now).total_seconds() / 3600
        if left < 0:
            key = f"task_late:{t.get('ID')}:{now.strftime('%Y-%m-%d')}"
            if key not in sent:
                late.append(t)
                keys.append(key)
        elif left <= soon_hours:
            key = f"task_soon:{t.get('ID')}"
            if key not in sent:
                soon.append(t)
                keys.append(key)
    return soon, late, keys


class TenderControl:
    """Keeps people from forgetting: decisions waiting for the owner, tasks due soon or late."""

    def __init__(self, intake: DocIntake, telegram: Any, tender_chat: str, team_chat: str,
                 pending_loader: Any, registry_load: Any, registry_save: Any,
                 decision_hours: Tuple[int, ...] = (9, 14), every_minutes: int = 30):
        self.intake = intake
        self.telegram = telegram
        self.tender_chat = tender_chat
        self.team_chat = team_chat
        self.pending_loader = pending_loader
        self.registry_load = registry_load
        self.registry_save = registry_save
        self.decision_hours = decision_hours
        self.every = timedelta(minutes=every_minutes)
        self._last: Optional[datetime] = None
        self._staff: Tuple[Optional[datetime], List[Dict[str, str]]] = (None, [])
        self.last_result: Dict[str, Any] = {}

    def staff(self, now: Optional[datetime] = None) -> List[Dict[str, str]]:
        now = now or now_local()
        at, rows = self._staff
        if at is None or now - at > timedelta(minutes=10):
            rows = self.intake._base().records(STAFF_SHEET)
            self._staff = (now, rows)
        return rows

    def new_lot_line(self) -> str:
        """Line under a new tender: who decides and who prepares."""
        staff = self.staff()
        return (f"👤 Решение: {DocIntake.mention(staff, ROLE_OWNER)} — нажмите «Участвуем» или «Не участвуем»\n"
                f"📋 Подготовка: {DocIntake.mention(staff, ROLE_DOCS)}")

    def decision_text(self, lots: List[Dict[str, Any]], now: datetime) -> Tuple[str, List[List[Dict[str, str]]]]:
        e = html.escape
        staff = self.staff(now)
        lines = [f"⏳ <b>Ждут решения: {len(lots)}</b> · {DocIntake.mention(staff, ROLE_OWNER)}", ""]
        buttons: List[List[Dict[str, str]]] = []
        for n, lot in enumerate(lots[:15], start=1):
            dl = lot.get("deadline")
            left = f" · осталось {(dl.date() - now.date()).days} дн." if dl else ""
            lines.append(f"{n}. <b>{e(str(lot.get('title') or ''))[:110]}</b>")
            lines.append(f"    🏢 {e(str(lot.get('customer') or 'заказчик не указан'))[:90]}")
            lines.append(f"    💰 {e(fmt_amount(lot.get('amount')))} {e(str(lot.get('currency') or ''))}"
                         f"{(' · до ' + dl.strftime('%d.%m %H:%M')) if dl else ''}{left}")
            if lot.get("lot_id"):
                buttons.append([{"text": f"✅ {n}. Участвуем", "callback_data": f"t:go:{lot['lot_id']}"},
                                {"text": f"❌ {n}. Нет", "callback_data": f"t:no:{lot['lot_id']}"}])
        if len(lots) > 15:
            lines.append(f"… и ещё {len(lots) - 15} — покажу в следующем списке или: /uchastvuem № лота")
        lines += ["", "Без решения сотрудники не начинают подготовку."]
        return "\n".join(lines), buttons

    def tasks_text(self, soon: List[Dict[str, str]], late: List[Dict[str, str]], now: datetime) -> str:
        from .base import parse_date
        e = html.escape
        staff = self.staff(now)
        lines = ["🔔 <b>Контроль подготовки заявок</b>"]
        if late:
            lines += ["", f"<b>⛔ Просрочено ({len(late)})</b> · {DocIntake.mention(staff, ROLE_OWNER)}"]
            for t in late[:10]:
                due = parse_date(t.get("Срок"))
                lines.append(f"• {e(t.get('Задача', ''))} — {DocIntake.mention(staff, t.get('Ответственный', ''))}"
                             f" (срок был {due.strftime('%d.%m %H:%M') if due else '?'})")
        if soon:
            lines += ["", f"<b>⏰ Срок через 3 часа или раньше ({len(soon)})</b>"]
            for t in soon[:10]:
                due = parse_date(t.get("Срок"))
                lines.append(f"• {e(t.get('Задача', ''))} — {DocIntake.mention(staff, t.get('Ответственный', ''))}"
                             f" · до {due.strftime('%H:%M') if due else '?'}")
        lines += ["", "Сделали — нажмите «✅ Сделано» под планом лота."]
        return "\n".join(lines)

    async def tick(self, force: bool = False) -> Dict[str, Any]:
        import asyncio
        if not getattr(self.telegram, "configured", False):
            return {"skipped": "telegram_not_configured"}
        now = now_local()
        if not force and self._last and now - self._last < self.every:
            return {"skipped": "not_yet"}
        if not force and not (8 <= now.hour < 21):
            return {"skipped": "night"}
        self._last = now
        result: Dict[str, Any] = {"time": stamp()}
        registry = await asyncio.to_thread(self.registry_load)
        sent = set(registry)
        # 1) decisions waiting for the owner, twice a day
        slot = max([h for h in self.decision_hours if h <= now.hour], default=None)
        key = f"decisions:{now.strftime('%Y-%m-%d')}:{slot}"
        if slot is not None and (force or key not in sent):
            lots = await asyncio.to_thread(self.pending_loader)
            if lots:
                text, buttons = await asyncio.to_thread(self.decision_text, lots, now)
                await self.telegram.send(text, buttons=buttons, chat_id=self.tender_chat)
            await asyncio.to_thread(self.registry_save, key, str(len(lots)), "Решения по тендерам")
            result["pending"] = len(lots)
        # 2) tasks of lots in preparation
        base = await asyncio.to_thread(self.intake._base)
        tasks = await asyncio.to_thread(base.records, "Задачи")
        soon, late, keys = task_alerts(tasks, sent, now)
        if soon or late:
            text = await asyncio.to_thread(self.tasks_text, soon, late, now)
            await self.telegram.send(text, chat_id=self.team_chat)
            for k in keys:
                await asyncio.to_thread(self.registry_save, k, "sent", "Контроль задач")
        result.update({"soon": len(soon), "late": len(late)})
        self.last_result = result
        return result
