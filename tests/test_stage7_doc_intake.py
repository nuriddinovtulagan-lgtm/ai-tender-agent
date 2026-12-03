"""Stage 7 (V45): documents from the Telegram group, mistakes, fleet/drivers, tender check, reminders."""

import asyncio
import io
from datetime import datetime

from trans_ocean.base import SCHEMA, TZ, Base
from trans_ocean.doc_intake import (DocIntake, check_form, check_parsed, fleet_status, parse_caption)
from trans_ocean.documents import DocumentAgent
from trans_ocean.tender_check import CHECK_SHEET, TenderChecker, evaluate, extract_requirements
from tests.test_stage0 import FakeSpreadsheet, FakeWorksheet

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=TZ)

TZ_TEXT = """
"O'zbektelekom" AK ehtiyojlari uchun xarid qilinadigan xizmatlarning texnik topshirig'i
Telekommunikatsiya qurilmalari, kabellar va boshqa TMBlarini tashish bo'yicha xizmatlar.
Xizmatlarni ko'rsatish manzili O'zbekiston Respublikasi bo'ylab.
Ijrochi tashkilot quyidagi majburiy talablarga javob berishi lozim:
- og'ir yuklarni, shuningdek, yirik hajmli yuklarni tashish uchun ruxsatnomaga ega bo'lishi kerak;
- yuk tashish transport vositalari 5 tonnadan 25 tonnagacha tashish imkoniyati bo'lishi kerak;
- GPS bo'lishi kerak;
- Ijrochining avtoparkida 20 tadan kam bo'lmagan yuk mashinalari (korxona balansi va hamkorlik
shartnomasi asosida) bo'lishi va ularning kamida 5 donasi korxona balansida bo'lishi shart;
- yuk transport haydovchilari maxsus toifali haydovchilik guvohnomasiga ega bo'lishi kerak;
- buyurtma ko'rsatmasiga ko'ra yuk mashinalari 24 soat ichida ko'rsatilgan manzilga yetkazilishi kerak;
- buyurtmani bajarish uchun zarur texnik, moliyaviy, moddiy, insoniy resurslarning mavjudligi.
Boshqa mijozlarning yuklarini transport vositalariga qo'shimcha yuklash taqiqlanadi.
Ijrochining tegishli sug'urtaga ega bo'lishi shart.
Tovar-transport hujjati (TTN) nusxasi; fotosuratlari; dalolatnoma; Hisob varaqasi.
2026 yilning yakuniga ko'ra. Jami: 2 539 650 000,00
"""


class FakeTelegram:
    configured = True
    chat_id = "-100500"

    def __init__(self):
        self.sent = []

    async def send(self, text, buttons=None, chat_id=None, reply_to=None):
        self.sent.append((chat_id, text))
        return {"message_id": 900 + len(self.sent)}


def make():
    old_docs = FakeWorksheet("Документы", [
        ["Документ", "Тип", "Номер", "Дата выдачи", "Действует до", "Ссылка на файл", "Ответственный", "Заметки"],
    ])
    base = Base(FakeSpreadsheet([old_docs]))
    report = base.ensure_sheets()
    DocumentAgent(lambda: base).setup(base)
    registry = {}
    intake = DocIntake(lambda: base, FakeTelegram(), docs_chat_id="-100777",
                       registry_load=lambda: registry,
                       registry_save=lambda k, v, d: registry.__setitem__(k, v))
    intake.setup(base)
    checker = TenderChecker(intake)
    intake.tender_checker = checker
    return base, intake, checker, report


def msg(caption, mid=1, file=True, username="karim"):
    m = {"message_id": mid, "chat": {"id": -100777}, "caption": caption,
         "from": {"first_name": "Карим", "username": username}}
    if file:
        m["document"] = {"file_id": f"F{mid}", "file_unique_id": f"U{mid}", "file_name": f"doc{mid}.pdf",
                         "mime_type": "application/pdf"}
    return m


def test_old_documents_sheet_gets_new_columns():
    base, _, _, report = make()
    assert report["Документы"].startswith("добавлены колонки")
    assert base.worksheet("Документы").row_values(1) == SCHEMA["Документы"]
    assert len(base.records("Документы")) == 6          # seed rows of the Document specialist still there


def test_parse_captions():
    p = parse_caption("полис ОСГО 01 А 123 ВС до 31.12.2027")
    assert p.kind.code == "osgo" and p.plates == ["01A123BC"] and p.expiry.strftime("%d.%m.%Y") == "31.12.2027"
    p = parse_caption("права Каримов Алишер CE до 12.05.2030")
    assert p.kind.code == "driver_license" and p.person == "Каримов Алишер" and p.categories == ["CE"]
    p = parse_caption("техпаспорт 10 123 ABC Isuzu NPR 20 т на балансе")
    assert p.plates == ["10123ABC"] and p.tonnage == "20" and p.ownership == "На балансе" and p.model == "Isuzu NPR"
    p = parse_caption("лицензия междугородние АТ № 2000764 от 10.05.2024")
    assert p.kind.code == "license" and p.number == "2000764" and p.issue.year == 2024
    p = parse_caption("справка налог 25.12.2026")                     # one date of a dated document = expiry
    assert p.expiry and p.expiry.day == 25


def test_mistakes_are_found():
    errors, _ = check_parsed(parse_caption("полис ОСГО"), True, False, now=NOW)
    assert any("срока действия" in e for e in errors) and any("госномер" in e for e in errors)
    errors, _ = check_parsed(parse_caption("ОСГО 99A123BC до 01.11.2026"), True, False, now=NOW)
    assert any("просрочен" in e for e in errors) and any("99A123BC" in e for e in errors)
    errors, _ = check_parsed(parse_caption("права Каримов до 31.02.2030"), True, False, now=NOW)
    assert any("неправильная дата" in e for e in errors) and any("категорий" in e for e in errors)
    errors, warnings = check_parsed(parse_caption("права Каримов B до 01.01.2030"), True, False, now=NOW)
    assert not errors and any("C или CE" in w for w in warnings)
    errors, _ = check_parsed(parse_caption(""), True, False, now=NOW)
    assert any("нет подписи" in e for e in errors)


def test_form_check():
    good = ("Taklif. «TRANS OCEAN LOGISTICS» MCHJ, STIR 303372643, h/r 20208000600477625001, MFO 00450. "
            "Direktor Nuriddinov T.A. Narx: 2 500 000 000 so'm. Muddat 31.12.2026.")
    req = {"СТИР": "303372643", "Расчётный счёт": "20208000600477625001", "МФО": "00450"}
    assert check_form(good, req) == ([], [])
    bad = good.replace("303372643", "301234567").replace("2 500 000 000", "________") + " [буюртмачи]"
    errors, _ = check_form(bad, req)
    assert any("ИНН" in e for e in errors) and any("не заполнено" in e for e in errors)


def test_intake_files_documents_and_updates_fleet():
    base, intake, _, _ = make()
    reply, info = intake.file_document(msg("техпаспорт 01A123BC Isuzu 20 т на балансе", 1), "")
    assert not info["errors"] and "✅" in reply
    reply, info = intake.file_document(msg("полис ОСГО 01A123BC до 31.12.2027", 2), "")
    assert not info["errors"]
    machines = base.records("Машины")
    assert len(machines) == 1
    m = machines[0]
    assert m["Грузоподъёмность (т)"] == "20" and m["ОСГО до"] == "2027-12-31" and m["Принадлежность"] == "На балансе"
    assert m["Техпаспорт"] == "https://t.me/c/777/1"
    intake.file_document(msg("права Каримов Алишер CE до 12.05.2030", 3), "")
    assert base.records("Водители")[0]["Категории"] == "CE"
    row = base.find("Документы", "ID", info["id"])
    assert row["Статус проверки"] == "Принят" and row["Прислал"] == "Карим (@karim)"


def test_correction_by_reply():
    base, intake, _, _ = make()
    reply, info = intake.file_document(msg("полис ОСГО 01A123BC", 5), "")
    assert info["errors"] and "Исправьте" in reply
    intake.register_reply(info["id"], 950)
    fixed = intake.correct("950", "до 31.12.2027", "Карим")
    assert "✅" in fixed
    row = base.find("Документы", "ID", info["id"])
    assert row["Статус проверки"] == "Исправлен" and row["Действует до"] == "2027-12-31" and row["Ошибки"] == ""
    assert base.records("Машины")[0]["ОСГО до"] == "2027-12-31"
    assert intake.correct("12345", "до 31.12.2027", "x") is None


def test_tender_requirements_from_tz():
    reqs, info = extract_requirements(TZ_TEXT)
    codes = [r.code for r in reqs]
    assert {"license_intercity", "doc:permit_heavy", "fleet:20:5", "tonnage:5:25:20", "gps:20",
            "doc:cargo_insurance"} <= set(codes)
    assert any("24 часов" in x for x in info) and any("2 539 650 000" in x for x in info)
    assert any("только груз заказчика" in x for x in info)


def test_tender_check_tasks_and_recheck():
    base, intake, checker, _ = make()
    staff = base.records("Сотрудники")
    base.update_fields("Сотрудники", int([s for s in staff if s["Роль"] == "Бухгалтер"][0]["_row"]),
                       {"Telegram": "@buh_ali"})
    report = checker.check(TZ_TEXT, "Узбектелеком 2027", due="2026-12-20")
    assert "❌ Разрешение на тяжеловесные" in report and "@buh_ali" in report
    assert "в базе только лицензия на городские" in report
    tasks = base.records("Задачи")
    assert any("Страхование грузов" in t["Задача"] and t["Срок"] == "2026-12-20" for t in tasks)
    n_tasks = len(tasks)
    checker.check(TZ_TEXT, "Узбектелеком 2027")                     # same gaps: no duplicate tasks
    assert len(base.records("Задачи")) == n_tasks
    # The accountant brings the insurance policy -> the gap closes and its task is done.
    intake.file_document(msg("полис страхования грузов до 31.12.2027", 10), "")
    still = checker.recheck(base)
    assert all("Страхование" not in r["Требование"] for items in still.values() for r in items)
    task = [t for t in base.records("Задачи") if "Страхование грузов" in t["Задача"]][0]
    assert task["Статус"] == "Готово"
    closed = [r for r in base.records(CHECK_SHEET) if r["Код"] == "doc:cargo_insurance"]
    assert all(r["Статус"] == "✅" for r in closed)


def test_fleet_evaluation():
    machines = [{"Госномер": f"01A{100 + i}BC", "Грузоподъёмность (т)": "20", "GPS": "да",
                 "Принадлежность": "На балансе" if i < 5 else "По договору"} for i in range(20)]
    ok, have, _ = evaluate("fleet:20:5", [], machines, [], NOW)
    assert ok and "на балансе 5" in have
    ok, _, todo = evaluate("fleet:20:6", [], machines, [], NOW)
    assert not ok and "не хватает 1" in todo
    assert evaluate("gps:20", [], machines, [], NOW)[0]
    assert evaluate("tonnage:5:25:20", [], machines, [], NOW)[0]
    assert fleet_status(machines, NOW)["no_osgo"]                   # no OSGO dates yet


def test_daily_reminder_once_a_day():
    base, intake, checker, _ = make()
    intake.file_document(msg("полис ОСГО 01A123BC", 20), "")          # mistake: no expiry date
    checker.check(TZ_TEXT, "Узбектелеком 2027")
    text = intake.reminder_text(NOW)
    assert "Документы с ошибками" in text and "@karim" in text
    assert "Узбектелеком 2027 — не хватает" in text
    assert "Аренда стоянки" in text                                  # seed document ends 16.12.2026
    first = asyncio.run(intake.tick(force=True))
    assert first["sent"]
    intake.reminder_hour = 0
    assert asyncio.run(intake.tick())["skipped"] in {"already_sent_today", "not_time"}


def test_album_pages_join_one_document():
    base, intake, _, _ = make()
    page2 = msg("", 31)
    page2["media_group_id"] = "G1"
    assert intake.album_page(page2)                                   # arrives before the captioned photo
    first = msg("техпаспорт 01A123BC 20 т на балансе", 30)
    first["media_group_id"] = "G1"
    assert not intake.album_page(first)
    _, info = intake.file_document(first, "")
    intake.album_document(first, info["id"])
    page3 = msg("", 32)
    page3["media_group_id"] = "G1"
    assert intake.album_page(page3)
    row = base.find("Документы", "ID", info["id"])
    assert row["Файл TG"].count(";") == 2
    assert len(intake.archive()) == 3


def test_gps_contract_lists_trucks_from_file():
    base, intake, _, _ = make()
    text = "GPS monitoring shartnomasi. Avtomobillar: 01A123BC, 01 B 456 CD, 10 777 AAA"
    _, info = intake.file_document(msg("договор GPS", 40), text)
    assert {m["Госномер"] for m in base.records("Машины")} == {"01A123BC", "01B456CD", "10777AAA"}
    assert all(m["GPS"] == "да" for m in base.records("Машины"))


def test_mention_several_people():
    staff = [{"Роль": "Сотрудник по документам", "Имя": "Sevara", "Telegram": "@sev7371"},
             {"Роль": "Диспетчер", "Имя": "Nuriddin /Sevara /отабек", "Telegram": "Nuriddin /@sev7371"},
             {"Роль": "Бухгалтер", "Имя": "Инесса Шин", "Telegram": "@Iness_Shin/@other_acc"},
             {"Роль": "Сотрудник по документам", "Имя": "", "Telegram": "Nuriddin"},
             {"Роль": "Владелец", "Имя": "", "Telegram": ""}]
    assert DocIntake.mention(staff, "Сотрудник по документам") == "@sev7371, Nuriddin"
    assert DocIntake.mention(staff, "Диспетчер") == "Nuriddin, @sev7371"
    assert DocIntake.mention(staff, "Бухгалтер") == "@Iness_Shin, @other_acc"
    assert DocIntake.mention(staff, "Владелец") == "Владелец"


def test_big_file_without_caption_uses_file_name():
    base, intake, _, _ = make()
    m = msg("", 50)
    m["document"]["file_name"] = "опыт работы (6)_compressed (1)_compressed (1).pdf"
    m["document"]["file_size"] = 34_800_000
    reply, info = intake.file_document(m, "", too_big=True)
    assert info["kind"] == "reference" and not info["errors"]
    assert "больше 20 МБ" in reply and "по названию файла" in reply
    assert base.find("Документы", "ID", info["id"])["Тип"] == "Опыт работы / отзывы"


def test_latin_file_names_and_legacy_role():
    from trans_ocean.doc_intake import detect_kind
    assert detect_kind("prikaz direktor").code == "order"
    assert detect_kind("GPS dogovor").code == "gps"
    assert detect_kind("polis osgo 01A123BC").code == "osgo"
    assert detect_kind("spravka nalog").code == "tax"
    assert detect_kind("texpasport isuzu").code == "tech_passport"
    staff = [{"Роль": "Сотрудник по документам", "Telegram": "@sev7371"}]
    assert DocIntake.mention(staff, "Тендерный специалист") == "@sev7371"


def test_tz_detection_and_delete():
    from trans_ocean.doc_intake import is_tz
    assert is_tz("", "Texnik topshiriq_logistika 2026 (1) (1).pdf", "")
    assert is_tz("", "file.pdf", "O‘zbektelekom AK ... texnik topshirig‘i")
    assert not is_tz("полис ОСГО", "osgo.pdf", "polis")
    # a text with "ariza" is not taken for a filled form when the caption says nothing
    p = parse_caption("", "Buyurtmachidan tashish uchun ariza qabul qilingandan so'ng")
    assert p.kind.code != "form"
    base, intake, _, _ = make()
    _, info = intake.file_document(msg("", 60), "")
    intake.register_reply(info["id"], 960)
    assert "Убрал" in intake.correct("960", "удалить", "Карим")
    assert base.find("Документы", "ID", info["id"])["Статус проверки"] == "Удалён"
    assert "с ошибками" not in intake.reminder_text(NOW)


def test_role_written_in_own_words():
    staff = [{"Роль": "Расчитать Цену", "Имя": "Nuriddin", "Telegram": "@nurik6354"},
             {"Роль": "Расчитать Цену", "Имя": "Отабек", "Telegram": "@otabek123321"},
             {"Роль": "Сотрудник по документам", "Telegram": "@sev7371"},
             {"Роль": "Бухгалтер", "Telegram": "@Iness_Shin"}]
    assert DocIntake.mention(staff, "Экономист") == "@nurik6354, @otabek123321"
    assert DocIntake.mention(staff, "Бухгалтер") == "@Iness_Shin"
    assert DocIntake.mention(staff, "Сотрудник по документам") == "@sev7371"
