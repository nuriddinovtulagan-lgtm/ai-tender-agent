"""Stage 9 (V46.2): price analysis of a lot from the market rates of the freight Telegram groups."""

from datetime import datetime, timedelta

from trans_ocean.base import TZ, Base
from trans_ocean.economist import Economist
from trans_ocean.price_analyst import PriceAnalyst, lot_route, stats, recent_rates
from tests.test_stage0 import FakeSpreadsheet

NOW = datetime(2026, 12, 3, 20, 0, tzinfo=TZ)


def make(rates):
    base = Base(FakeSpreadsheet([]))
    base.ensure_sheets()
    Economist(lambda: base).setup(base)
    base.append_many("Ставки рынка", rates)
    return base, PriceAnalyst(lambda: base, Economist(lambda: base))


def rate(o, d, value, days_ago, vehicle="Тент 20 т"):
    return {"Дата": (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M"), "Откуда": o, "Куда": d,
            "Тип машины": vehicle, "Ставка": value, "Валюта": "UZS", "Источник": "Yuk Markazi"}


def test_route_from_lot():
    assert lot_route({"title": "Toshkentdan Buxoroga yuk tashish"})[:2] == ("Ташкент", "Бухара")
    o, d, src = lot_route({"title": "Юк ташиш хизмати", "customer": "Гиждувон", "region": "Бухоро вилояти"})
    assert (o, d, src) == ("Бухара", "", "регион заказчика")
    o, d, src = lot_route({"title": "Юк ташиш"}, "Yuk Samarqanddan Toshkentga tashiladi")
    assert (o, d, src) == ("Самарканд", "Ташкент", "ТЗ")


def test_stats_and_trend():
    rows = recent_rates([rate("Ташкент", "Бухара", 4_000_000 + i * 100_000, 20 - i) for i in range(10)]
                        + [rate("Ташкент", "Бухара", 6_000_000, 2), rate("Ташкент", "Бухара", 6_200_000, 1),
                           rate("Ташкент", "Бухара", 6_100_000, 3)], NOW, 60)
    s = stats(rows, NOW)
    assert s["count"] == 13 and s["min"] == 4_000_000 and s["max"] == 6_200_000
    assert s["trend"] > 10                                           # last week clearly higher


def test_report_for_lot():
    rates = [rate("Ташкент", "Бухара", v, d) for v, d in
             [(4_500_000, 3), (4_800_000, 5), (5_000_000, 10), (4_700_000, 12), (5_200_000, 20)]]
    base, analyst = make(rates)
    lot = {"lot_id": "1", "title": "Toshkentdan Buxoroga yuk tashish xizmati", "amount": "9 800 000",
           "currency": "UZS"}
    text = analyst.report(lot, who="@price_man", now=NOW)
    assert "Ташкент → Бухара" in text and "медиана за рейс" in text and "4 800 000 сум" in text
    assert "≈ <b>2.0</b> рейса" in text and "@price_man" in text
    assert "Наша цена" in text                                       # economist with the market average
    assert len(base.records("Расчёты цены")) == 0                    # analysis does not save drafts


def test_no_rates_and_no_route():
    _, analyst = make([])
    text = analyst.report({"title": "Yuk tashish"}, now=NOW)
    assert "Маршрут из лота не понял" in text
    assert "/cena Ташкент Бухара" in analyst.answer("/cena")
