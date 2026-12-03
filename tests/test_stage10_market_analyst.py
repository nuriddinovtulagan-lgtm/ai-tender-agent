"""Stage 10 (V47): weekly market review — cargo volumes, truck shortage/surplus, rates, fuel, news."""

from datetime import datetime, timedelta

from trans_ocean.base import TZ, Base
from trans_ocean.market_analyst import (MarketAnalyst, balance, fuel_signal, pick_news, rate_trends,
                                        volume_changes)
from trans_ocean.marketing import Lead
from tests.test_stage0 import FakeSpreadsheet

NOW = datetime(2026, 12, 7, 9, 30, tzinfo=TZ)


def d(days):
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%d %H:%M")


def ads():
    rows = []
    rows += [{"Дата": d(1 + i % 5), "Тип": "Груз", "Откуда": "Ташкент", "Куда": "Россия"} for i in range(12)]
    rows += [{"Дата": d(8 + i % 5), "Тип": "Груз", "Откуда": "Ташкент", "Куда": "Россия"} for i in range(6)]
    rows += [{"Дата": d(2), "Тип": "Груз", "Откуда": "Фергана", "Куда": "Ташкент"} for _ in range(4)]
    rows += [{"Дата": d(3), "Тип": "Машина", "Откуда": "Бухара", "Куда": ""} for _ in range(7)]
    return rows


def rates():
    rows = []
    rows += [{"Дата": d(1 + i), "Откуда": "Ташкент", "Куда": "Россия", "Ставка": 30_000_000, "Валюта": "UZS"}
             for i in range(4)]
    rows += [{"Дата": d(10 + i), "Откуда": "Ташкент", "Куда": "Россия", "Ставка": 25_000_000, "Валюта": "UZS"}
             for i in range(4)]
    rows += [{"Дата": d(1 + i), "Откуда": "Бухара", "Куда": "Ташкент", "Ставка": 4_000_000, "Валюта": "UZS"}
             for i in range(3)]
    rows += [{"Дата": d(12 + i), "Откуда": "Бухара", "Куда": "Ташкент", "Ставка": 5_000_000, "Валюта": "UZS"}
             for i in range(3)]
    return rows


def test_volume_and_trends():
    vol = volume_changes(ads(), NOW, "Откуда")
    assert vol[0] == ("Ташкент", 12, 6)
    trends = {p: (w, b) for p, w, b, _ in rate_trends(rates(), NOW)}
    assert trends["Ташкент"] == (30_000_000, 25_000_000) and trends["Бухара"] == (4_000_000, 5_000_000)
    short, surplus = balance(ads(), rates(), NOW)
    assert short and short[0].startswith("Ташкент") and "грузов +100 %" in short[0]
    assert any(s.startswith("Бухара") for s in surplus)


def test_news_and_fuel_signal():
    items = [Lead("Дизельное топливо подорожало на АЗС", "l1", "gazeta.uz", NOW - timedelta(days=1)),
             Lead("Новый транзитный коридор через Казахстан для фур", "l2", "kun.uz", NOW - timedelta(days=2)),
             Lead("ЦБ сохранил ставку, курс доллара", "l3", "spot.uz", NOW - timedelta(days=3)),
             Lead("Футбол", "l4", "kun.uz", NOW - timedelta(days=1)),
             Lead("Старое: бензин подешевел", "l5", "kun.uz", NOW - timedelta(days=30))]
    picked = pick_news(items, NOW)
    assert [n.link for n in picked["⛽ Топливо и газ"]] == ["l1"]
    assert [n.link for n in picked["🚚 Логистика"]] == ["l2"]
    assert [n.link for n in picked["💵 Финансы"]] == ["l3"]
    assert "подорожания" in fuel_signal(picked["⛽ Топливо и газ"])


def test_report():
    base = Base(FakeSpreadsheet([]))
    base.ensure_sheets()
    base.append_many("Объявления", ads())
    base.append_many("Ставки рынка", rates())
    analyst = MarketAnalyst(lambda: base, None, fetch=None, feeds=[])
    text = analyst.report([Lead("Дизель подорожал", "l1", "gazeta.uz", NOW)], [], NOW)
    assert "Где грузят больше всего" in text and "Ташкент: 12 грузов (+100 %" in text
    assert "Россия" in text and "Не хватает машин" in text and "Машин много" in text
    assert "признаки подорожания" in text and "Что это значит для нас" in text
