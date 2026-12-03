"""Price analyst (V46.2): what the market pays, from the freight Telegram groups, for a tender's route.

Data: "Ставки рынка" — rates the Price agent (dispatcher.py) reads every 15 minutes from the freight
groups (route, truck type, rate, date, group), plus rates written by hand with /rate.
For a lot it:
- finds the route in the title, routes, description and technical specification
  (Uzbek / Russian city names, freight_parser.find_places);
- gathers the market rates: the route itself, otherwise every rate from or to the region;
- gives median, middle half (25–75 %), min–max, the main truck types and the trend
  (last 7 days against the 30 days before);
- asks the Economist for the cost and the minimum price (margin, VAT) when the route is known;
- compares with the lot's starting price and gives a price corridor for one trip.
The report goes to the documents group to the people with the role "Экономист".
The final price is always decided by a person.
"""

from __future__ import annotations

import html
import re
import statistics
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .base import Base, now_local, parse_date
from .freight_parser import find_places, order_route

RATES_SHEET = "Ставки рынка"
UZS = {"", "uzs", "сум", "so'm", "som", "sum"}


def money(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ") + " сум"


def _rate(row: Dict[str, str]) -> Optional[float]:
    try:
        value = float(str(row.get("Ставка", "")).replace(" ", "").replace(",", "."))
    except ValueError:
        return None
    return value if value >= 50_000 else None          # below that it is not a trip price


def _same(a: str, b: str) -> bool:
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return bool(a and b) and (a == b or a[:5] == b[:5])


def recent_rates(rows: List[Dict[str, str]], now: datetime, days: int) -> List[Dict[str, Any]]:
    out = []
    for row in rows:
        when = parse_date(row.get("Дата"))
        if when is None or (now - when).days > days:
            continue
        if (row.get("Валюта") or "").strip().lower() not in UZS:
            continue
        value = _rate(row)
        if value:
            out.append(dict(row, _value=value, _when=when))
    return out


def stats(rows: List[Dict[str, Any]], now: datetime) -> Dict[str, Any]:
    values = sorted(r["_value"] for r in rows)
    if not values:
        return {"count": 0}
    q = statistics.quantiles(values, n=4) if len(values) >= 4 else [values[0], statistics.median(values), values[-1]]
    week = [r["_value"] for r in rows if (now - r["_when"]).days <= 7]
    before = [r["_value"] for r in rows if 7 < (now - r["_when"]).days <= 30]
    trend = None
    if len(week) >= 3 and len(before) >= 3:
        trend = (statistics.median(week) / statistics.median(before) - 1) * 100
    types: Dict[str, List[float]] = {}
    for r in rows:
        types.setdefault((r.get("Тип машины") or "не указан").strip(), []).append(r["_value"])
    by_type = sorted(((t, len(v), statistics.median(v)) for t, v in types.items()), key=lambda x: -x[1])[:4]
    return {"count": len(values), "median": statistics.median(values), "p25": q[0], "p75": q[-1],
            "min": values[0], "max": values[-1], "trend": trend, "by_type": by_type}


def lot_route(lot: Dict[str, Any], extra: str = "") -> Tuple[str, str, str]:
    """(origin, destination, where it came from). Title and routes first, then the specification."""
    for source, text in (("название", " ".join(str(lot.get(k) or "") for k in ("title", "routes"))),
                         ("описание", str(lot.get("description") or "")),
                         ("ТЗ", (extra or "")[:20000])):
        places = find_places(text)
        if len(places) >= 2:
            o, d = order_route(places, text)
            return o, d, source
    region = find_places(" ".join(str(lot.get(k) or "") for k in ("title", "region", "customer", "routes")))
    if region:
        return region[0][0], "", "регион заказчика"
    return "", "", ""


def amount_uzs(lot: Dict[str, Any]) -> Optional[float]:
    if (str(lot.get("currency") or "UZS")).strip().lower() not in UZS | {"so'm"}:
        return None
    try:
        return float(re.sub(r"[^\d.]", "", str(lot.get("amount") or "").replace(",", ".")) or "x")
    except ValueError:
        return None


class PriceAnalyst:
    def __init__(self, base_factory, economist: Any = None, market_days: int = 60):
        self.base_factory = base_factory
        self.economist = economist
        self.market_days = market_days

    def _base(self) -> Base:
        base = self.base_factory()
        if base is None:
            raise RuntimeError("Google Sheets не настроен")
        return base

    def analyze(self, lot: Dict[str, Any], extra: str = "", now: Optional[datetime] = None) -> Dict[str, Any]:
        now = now or now_local()
        base = self._base()
        rows = recent_rates(base.records(RATES_SHEET), now, self.market_days)
        origin, destination, route_from = lot_route(lot, extra)
        exact = [r for r in rows if _same(r.get("Откуда"), origin) and _same(r.get("Куда"), destination)] \
            if origin and destination else []
        reverse = [r for r in rows if _same(r.get("Откуда"), destination) and _same(r.get("Куда"), origin)] \
            if origin and destination else []
        region = [r for r in rows if origin and (_same(r.get("Откуда"), origin) or _same(r.get("Куда"), origin))]
        main = exact or reverse or region
        scope = ("маршрут" if exact else "обратный маршрут" if reverse else
                 f"все рейсы из/в {origin}" if region else "")
        result: Dict[str, Any] = {"origin": origin, "destination": destination, "route_from": route_from,
                                  "scope": scope, "market": stats(main, now), "total_rates": len(rows),
                                  "amount": amount_uzs(lot), "calc": None, "calc_error": ""}
        if self.economist is not None and origin and destination:
            try:
                calc = self.economist.calculate(origin, destination, "тент", purpose=f"лот {lot.get('lot_id', '')}",
                                                save=False)
                result["calc"] = calc
            except Exception as exc:                       # no distance / no rates / no parameters
                result["calc_error"] = str(exc)[:200]
        return result

    def report(self, lot: Dict[str, Any], extra: str = "", who: str = "", now: Optional[datetime] = None) -> str:
        a = self.analyze(lot, extra, now)
        e = html.escape
        m = a["market"]
        lines = [f"💹 <b>Анализ цены</b> · {e(str(lot.get('title') or ''))[:120]}"]
        if who:
            lines.append(f"Для: {who}")
        lines.append("")
        if a["origin"]:
            route = f"{a['origin']} → {a['destination']}" if a["destination"] else f"{a['origin']} (маршрут не указан)"
            lines.append(f"🛣 Маршрут: <b>{e(route)}</b> <i>(понял из: {e(a['route_from'])})</i>")
        else:
            lines.append("🛣 Маршрут из лота не понял — пришлите ТЗ или напишите: <code>/cena Ташкент Бухара</code>")
        if m["count"]:
            lines += ["", f"<b>Рынок</b> ({e(a['scope'])}, Telegram-группы за {self.market_days} дн., ставок: {m['count']}):",
                      f"• медиана за рейс: <b>{money(m['median'])}</b>",
                      f"• обычно: {money(m['p25'])} — {money(m['p75'])}",
                      f"• разброс: {money(m['min'])} — {money(m['max'])}"]
            if m["trend"] is not None:
                arrow = "📈 растут" if m["trend"] > 2 else "📉 падают" if m["trend"] < -2 else "➡️ стоят"
                lines.append(f"• за неделю ставки {arrow} ({m['trend']:+.0f} %)")
            if m["by_type"]:
                lines.append("• по машинам: " + "; ".join(f"{e(t)} {money(v)} ({n})" for t, n, v in m["by_type"]))
        elif a["origin"]:
            lines += ["", f"<b>Рынок:</b> по {e(a['origin'])} ставок за {self.market_days} дн. нет "
                          f"(всего в базе за период: {a['total_rates']}). Диспетчер может записать: "
                          "<code>/rate Ташкент Бухара тент 4500000</code>"]
        calc = a["calc"]
        if calc is not None:
            lines += ["", "<b>Наша цена</b> (Экономист):",
                      f"• себестоимость рейса: {money(calc.cost)}"
                      + (f" ({e(calc.hired_source)})" if getattr(calc, "hired_source", "") else ""),
                      f"• минимальная цена: <b>{money(calc.min_price)}</b> без НДС, {money(calc.min_price_vat)} с НДС"]
            if calc.cost and getattr(calc, "fuel", 0):
                lines.append(f"• топливо — {calc.fuel / calc.cost * 100:.0f} % себестоимости: "
                             f"+10 % к цене топлива = +{calc.fuel / calc.cost * 10:.1f} % к себестоимости")
        elif a["calc_error"]:
            lines += ["", f"<b>Наша цена:</b> не посчитать — {e(a['calc_error'])}"]
        amount = a["amount"]
        if amount:
            lines += ["", f"<b>Стартовая цена лота:</b> {money(amount)}"]
            if m["count"] and m["median"]:
                trips = amount / m["median"]
                lines.append(f"• это ≈ <b>{trips:.1f}</b> рейса по медиане рынка"
                             + (" — проверьте в ТЗ число рейсов и тоннаж" if trips >= 1.5 else ""))
            floor = calc.min_price_vat if calc is not None else None
            if m["count"] and amount <= (m["p75"] * 1.5):
                low = max(floor or 0, m["p25"])
                high = min(amount, m["p75"])
                if low <= high:
                    lines.append(f"• коридор за рейс: <b>{money(low)} — {money(high)}</b> "
                                 "(не ниже нашей минимальной, не выше стартовой и рынка)")
                elif floor and floor > amount:
                    lines.append(f"⚠️ наша минимальная цена {money(floor)} выше стартовой — участие в убыток")
        lines += ["", "<i>С 01.03.2026 портал сравнивает цену со среднерыночной. Окончательную цену утверждает "
                      "владелец.</i>", "Подробнее: <code>/stavka Откуда Куда</code>, <code>/price Откуда Куда тент</code>"]
        return "\n".join(lines)

    def answer(self, text: str, lot: Optional[Dict[str, Any]] = None) -> str:
        """/cena Ташкент Бухара [тент] — or /cena 527521 with the lot loaded by the caller."""
        if lot is not None:
            return self.report(lot)
        body = re.sub(r"^/cena(@\w+)?", "", text or "", flags=re.I).strip()
        places = find_places(body)
        if not places:
            return ("💹 Анализ цены: <code>/cena Ташкент Бухара</code> — по маршруту, "
                    "<code>/cena 527521</code> — по лоту UZEX.")
        return self.report({"title": body, "routes": body})
