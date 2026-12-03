"""V44: xarid.icppa.uz source, on real answers of the portal (3 Dec 2026). No network."""

import asyncio
import json

import httpx

import main_v2 as m


def status_steps(*pairs):
    return [{"name": "", "order": order, "isCompleted": done} for order, done in pairs]


OPEN = status_steps((1, True), (2, False), (3, False))
CONTRACT = status_steps((2, True), (3, False))


def row(lot_id, names, *, platform="xarid.uzex.uz", steps=OPEN, summa=9998842800,
        codes="49.41.19.900-00002", ptype="BEST_OFFER"):
    return {
        "lotId": lot_id, "organ": "\"MIRZACHO`L TUMAN YO`LLARDAN FOYDALANISH\" DM",
        "enktCodes": codes, "enktNames": names, "startSumma": summa,
        "startDate": "2026-12-03", "date": "2026-12-03", "platformName": platform,
        "purchaseType": ptype, "regionName": "Jizzax viloyati",
        "districtName": "Mirzacho'l tumani", "lotStatus": "IN_PROCESS", "lotStatuses": steps,
    }


ROWS = [
    # open freight lot on xt-xarid.uz -> accepted
    row(262110129979048, "Yuklarni tashish xizmati", platform="xt-xarid.uz"),
    # rental + freight in one lot -> accepted
    row(26110012528566, "Transport vositalari ijarasi\nYuklarni tashish xizmati",
        codes="77.12.19.000-00003\n49.41.19.900-00002", summa=12523085300),
    # freight, but the contract is already formed (e-shop deal) -> closed
    row(261191410152428, "Yuklarni tashish xizmati", steps=CONTRACT,
        ptype="OTHER_COMPETITIVE_METHODS"),
    # vehicle maintenance that mentions "yuk tashish" -> rejected
    row(261191400149905, "Elektr jihozlari, shinalar va kuzovlarni ta'mirlash xizmatidan "
        "tashqari engil avtomobil va engil yuk tashish avtotransport vositalariga texnik "
        "xizmat ko‘rsatish xizmati", codes="45.20.11.100-00001"),
    # found by "logistika" only through the customer name -> rejected
    row(26110012526255, "Yumshoq choyshab buyumlari\nChoyshab toʻplami",
        codes="13.92.24.119-00001"),
]

DETAIL = {
    "products": [{"code": "49.41.19.900-00002", "name": "Yuklarni tashish xizmati",
                  "nameRu": "Услуга по перевозке грузов"}],
    "orgInfo": {"address": "Мирзачул туман Гагарин шахри Пахтакор кучаси"},
}


def fake_client(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/lot/searchlots"):
            body = json.loads(request.content)
            assert body["lotStatus"] == "IN_PROCESS"
            assert request.url.params["size"] == "100"
            content = ROWS if body["search"] == m.ICPPA_SEARCH_TERMS[0] else ROWS[:1]
            return httpx.Response(200, json={"content": content, "last": True})
        if "/lot/public/" in request.url.path:
            return httpx.Response(200, json=DETAIL)
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_collect_filters_open_freight_lots_only():
    calls = []

    async def run():
        async with fake_client(calls) as client:
            return await m.collect_icppa_items(client)

    items, stats = asyncio.run(run())
    assert [i["lot_id"] for i in items] == ["262110129979048", "26110012528566"]
    assert stats == {"found": 5, "closed": 1, "rejected": 2, "accepted": 2}
    first = items[0]
    assert first["source"] == "xt-xarid.uz"
    assert first["stable_key"] == "icppa:262110129979048"
    assert first["amount"] == 99988428  # tiyin -> so'm
    assert first["url"] == "https://xarid.icppa.uz/lot-info/262110129979048"
    assert "Услуга по перевозке грузов" in first["description"]
    assert m.completeness_score(first) >= 3
    # repeats across search terms are not fetched twice
    details = [c for c in calls if "/lot/public/" in c.url.path]
    assert len(details) == 2


def test_stable_key_survives_the_scan_recompute_and_dedup_reads_it_back():
    item = m.parse_icppa_lot(ROWS[0], DETAIL)
    assert m.stable_key(item) == "icppa:262110129979048"
    # Google Sheets returns every cell as text.
    sheet = [m.SHEET_HEADERS, [str(v) for v in m.sheet_row({**item, "filter_reason": "accepted"})]]
    seen = m.seen_keys_from_values(sheet, ("Stable Key", "ID", "Номер лота", "Ссылка", "Хеш"))
    assert m.lot_aliases(item) & seen


def test_uzex_keys_unchanged():
    assert m.stable_key({"lot_id": "524525"}) == "uzex:524525"


def test_message_names_platform_and_has_no_fake_deadline():
    item = m.parse_icppa_lot(ROWS[0], DETAIL)
    text = m.icppa_message(item, m.ai_score(item))
    assert "Площадка: <b>xt-xarid.uz</b>" in text
    assert "99 988 428 UZS" in text
    assert "Срок подачи: смотрите на площадке" in text
    assert "Услуга по перевозке грузов" in text


def test_full_scan_sends_icppa_lots_once(monkeypatch):
    sheet, sent = [], []

    async def no_uzex(client):
        return []

    async def collect(client):
        return [m.parse_icppa_lot(ROWS[0], DETAIL) | {"filter_reason": "accepted"}], {
            "found": 5, "closed": 1, "rejected": 2, "accepted": 1}

    def seen():
        rows = [m.SHEET_HEADERS] + [[str(v) for v in r] for r in sheet]
        return m.seen_keys_from_values(rows, ("Stable Key", "ID", "Номер лота", "Ссылка", "Хеш"))

    def append(items):
        sheet.extend(m.sheet_row(i) for i in items)
        return len(items)

    async def send(client, item):
        sent.append(item["stable_key"])
        return True

    async def reminders(client):
        return {"errors": []}

    monkeypatch.setattr(m, "fetch_trade_list", no_uzex)
    monkeypatch.setattr(m, "ICPPA_ENABLED", True)
    monkeypatch.setattr(m, "collect_icppa_items", collect)
    monkeypatch.setattr(m, "load_permanent_seen_keys_sync", seen)
    monkeypatch.setattr(m, "load_local_seen_keys", lambda: set())
    monkeypatch.setattr(m, "save_local_seen_keys", lambda keys: None)
    monkeypatch.setattr(m, "append_items_sync", append)
    monkeypatch.setattr(m, "send_telegram", send)
    monkeypatch.setattr(m, "process_follow_up_reminders", reminders)

    first = asyncio.run(m.perform_scan("test"))
    second = asyncio.run(m.perform_scan("test"))
    assert first["status"] == "success", first["errors"]
    assert first["sources"] == {"UZEX": 0, "ICPPA": 5}
    assert first["new_total"] == 1 and first["telegram_sent"] == 1
    assert second["new_total"] == 0 and second["duplicates"] == 1
    assert sent == ["icppa:262110129979048"]


def test_icppa_failure_does_not_stop_uzex(monkeypatch):
    async def no_uzex(client):
        return []

    async def broken(client):
        raise RuntimeError("blocked")

    async def reminders(client):
        return {"errors": []}

    async def no_alert(result):
        return None

    monkeypatch.setattr(m, "fetch_trade_list", no_uzex)
    monkeypatch.setattr(m, "ICPPA_ENABLED", True)
    monkeypatch.setattr(m, "collect_icppa_items", broken)
    monkeypatch.setattr(m, "load_permanent_seen_keys_sync", lambda: set())
    monkeypatch.setattr(m, "process_follow_up_reminders", reminders)
    monkeypatch.setattr(m, "send_failure_alert", no_alert)
    result = asyncio.run(m.perform_scan("test"))
    assert result["status"] == "partial_success"
    assert result["errors"] == ["source:icppa:blocked"]
