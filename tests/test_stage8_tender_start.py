"""Stage 8 (V46): "Участвуем" starts the preparation — tasks for every role, plan, "Сделано"."""

from datetime import datetime, timedelta

from trans_ocean.base import TZ
from trans_ocean.tender_start import STEPS, TenderStart, parse_callback, parse_lot_ref, plan
from tests.test_stage7_doc_intake import make

NOW = datetime(2026, 12, 3, 20, 0, tzinfo=TZ)


def test_lot_reference():
    assert parse_lot_ref("/uchastvuem 527521") == "527521"
    assert parse_lot_ref("/uchastvuem https://etender.uzex.uz/lot/525821") == "525821"
    assert parse_lot_ref("/uchastvuem 26110012527521") == "527521"
    assert parse_callback("t:go:527521") == ("go", "527521")
    assert parse_callback("t:done:T-261203-ab12") == ("done", "T-261203-ab12")
    assert parse_callback("l:x") is None


def test_plan_counts_back_from_deadline():
    deadline = NOW + timedelta(days=8)
    dues = {s.key: d for s, d in plan(deadline, NOW)}
    assert dues["law"] == deadline - timedelta(days=3)
    assert dues["approve"] == deadline - timedelta(days=1)
    assert dues["submit"] < deadline
    # one day left: everything squeezes in, order kept, nothing in the past
    short = plan(NOW + timedelta(hours=20), NOW)
    dates = [d for _, d in short]
    assert all(NOW <= d <= NOW + timedelta(hours=20) for d in dates)
    assert dates[0] <= dates[1] <= dates[4] <= dates[5]
    assert dates[5] - dates[0] > timedelta(hours=10)                    # really spread out, not all at the end
    mid = {s.key: d for s, d in plan(NOW + timedelta(days=3, hours=15), NOW)}
    assert mid["law"] < mid["docs"] < mid["approve"] < mid["submit"]


def test_start_creates_tasks_once_and_done_closes():
    base, intake, _, _ = make()
    starter = TenderStart(intake)
    lot = {"lot_id": "527521", "title": "Юк ташиш хизмати", "customer": "Гиждувон ТЙФ ДМ", "amount": "180 000 000",
           "currency": "UZS", "deadline": NOW + timedelta(days=4), "url": "https://etender.uzex.uz/lot/527521"}
    started = starter.start(lot, "Тулаган", NOW)
    assert len(started["tasks"]) == len(STEPS)
    text, buttons = starter.plan_message(lot, started["tasks"], "Тулаган")
    assert "НАЧИНАЕМ ПОДГОТОВКУ" in text and "@sev7371" not in text      # staff sheet has no usernames here
    assert len(buttons) == len(STEPS) and buttons[0][0]["callback_data"].startswith("t:done:")
    n = len(base.records("Задачи"))
    starter.start(lot, "Тулаган", NOW)                                  # pressed twice: no duplicates
    assert len(base.records("Задачи")) == n
    first_id = started["tasks"][0][2]
    task, still = starter.done(first_id, "Севара")
    assert task["Статус"] == "Готово" and len(still) == len(STEPS) - 1
    assert "Осталось задач по лоту: 5" in TenderStart.done_text(task, still, "Севара")
    for _, _, tid in started["tasks"][1:]:
        task, still = starter.done(tid, "x")
    assert "заявка готова к подаче" in TenderStart.done_text(task, still, "x")


def test_control_alerts_once():
    from trans_ocean.tender_start import task_alerts
    tasks = [
        {"ID": "T1", "Задача": "Лот 1: Рассчитать цену", "Срок": "2026-12-03 22:00", "Статус": "Новая",
         "Ответственный": "Бухгалтер"},
        {"ID": "T2", "Задача": "Лот 1: Подобрать машины", "Срок": "2026-12-03 10:00", "Статус": "Новая",
         "Ответственный": "Диспетчер"},
        {"ID": "T3", "Задача": "Лот 1: Утвердить", "Срок": "2026-12-03 10:00", "Статус": "Готово"},
        {"ID": "T4", "Задача": "Другая задача", "Срок": "2026-12-03 10:00", "Статус": "Новая"},
        {"ID": "T5", "Задача": "Лот 1: Подать", "Срок": "2026-12-05 10:00", "Статус": "Новая"},
    ]
    soon, late, keys = task_alerts(tasks, set(), NOW)
    assert [t["ID"] for t in soon] == ["T1"] and [t["ID"] for t in late] == ["T2"]
    soon, late, _ = task_alerts(tasks, set(keys), NOW)
    assert not soon and not late                                      # not repeated the same day


def test_control_texts_mention_people():
    from trans_ocean.tender_start import TenderControl
    base, intake, _, _ = make()
    rows = base.records("Сотрудники")
    for r in rows:
        tg = {"Владелец": "@ocean_lotgistics", "Бухгалтер": "@Iness_Shin", "Сотрудник по документам": "@sev7371"}
        if r["Роль"] in tg:
            base.update_fields("Сотрудники", int(r["_row"]), {"Telegram": tg[r["Роль"]]})
    control = TenderControl(intake, None, "-1", "-2", lambda: [], lambda: {}, lambda *a: None)
    assert "@ocean_lotgistics" in control.new_lot_line() and "@sev7371" in control.new_lot_line()
    lots = [{"lot_id": "527521", "title": "Юк ташиш хизмати", "amount": "180000000", "currency": "UZS",
             "deadline": NOW + timedelta(days=3)}]
    text, buttons = control.decision_text(lots, NOW)
    assert "Ждут решения: 1" in text and buttons[0][0]["callback_data"] == "t:go:527521"
    late = [{"ID": "T2", "Задача": "Лот 1: Рассчитать цену", "Срок": "2026-12-03 10:00", "Ответственный": "Бухгалтер"}]
    text = control.tasks_text([], late, NOW)
    assert "Просрочено" in text and "@Iness_Shin" in text and "@ocean_lotgistics" in text


def test_one_decision_keeps_other_buttons():
    from trans_ocean.tender_start import TenderControl, fmt_amount, remove_lot_buttons
    base, intake, _, _ = make()
    control = TenderControl(intake, None, "-1", "-2", lambda: [], lambda: {}, lambda *a: None)
    lots = [{"lot_id": str(500000 + i), "title": f"Лот {i}", "amount": "180000000", "currency": "So'm",
             "customer": "Гиждувон ТЙФ ДМ"} for i in range(12)]
    text, keyboard = control.decision_text(lots, NOW)
    assert "🏢 Гиждувон ТЙФ ДМ" in text
    assert len(keyboard) == 12 and "180 000 000" in text and "и ещё" not in text
    kept = remove_lot_buttons(keyboard, "500000")
    assert len(kept) == 11 and all("500000" not in b["callback_data"] for row in kept for b in row)
    assert remove_lot_buttons(kept, "999") == kept
    assert fmt_amount("3339") == "3 339" and fmt_amount("") == ""
