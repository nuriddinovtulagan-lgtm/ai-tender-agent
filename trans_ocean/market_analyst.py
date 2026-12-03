"""Market analyst (V47): what is happening on the freight market and around it, once a week and on /analitika.

Own data (the freight Telegram groups, read by the Price agent):
- where cargo volume grows: cargo ads by place of loading and of unloading (Uzbek regions and countries),
  last 7 days against the 7 days before;
- where trucks are short or in surplus: rate trend by place of loading (median of the last 7 days
  against the 3 weeks before) together with the cargo volume; free-truck ads by place;
News (the same RSS feeds as Marketing, MARKET_FEEDS to change): fuel and gas prices, logistics
(borders, customs, transit, rail, tariffs), finance (dollar rate, central bank rate, inflation, leasing),
with a signal when fuel news speak of a price rise.
It is not a prophecy: the "outlook" lines are drawn from the trend of our own data and the news of
the week, and say so. The report goes to the management group.
"""

from __future__ import annotations

import asyncio
import html
import re
import statistics
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from .base import Base, now_local, parse_date, stamp
from .freight_parser import KIND_CARGO, KIND_TRUCK

AGENT = "Аналитик рынка"
ADS_SHEET = "Объявления"
RATES_SHEET = "Ставки рынка"

NEWS_TOPICS: List[Tuple[str, str]] = [
    ("⛽ Топливо и газ", r"бензин|дизел|солярк|топлив|\bметан|пропан|\bагзс|\bазс|заправ|нефт|brent|"
                        r"yoqilg|benzin|dizel|metan|propan|neft|\bгсм\b|сжиженн"),
    ("🚚 Логистика", r"логист|грузоперевоз|перевозчик|фур[аыу]|транзит|границ|таможн|контейнер|"
                    r"железнодорож|\bжд\b|тариф|экспедит|yuk tashish|logist|chegara|bojxona|tranzit|"
                    r"temir yo'l|temiryo'l|коридор|автомобильн.{0,10}перевоз"),
    ("💵 Финансы", r"курс доллар|курс валют|доллар|ставк[аи] цб|центробанк|центральн.{0,6}банк|инфляц|"
                  r"кредит|лизинг|девальвац|dollar|kurs|inflyatsiya|markaziy bank"),
]
RISE_WORDS = r"подорож|повыш|рост цен|вырос|дорож|подним|увелич|qimmatla|oshdi|oshiril|ko'tarildi"
FALL_WORDS = r"подешев|снижен|снизил|упал|арзонла|pasaydi|tushdi"


def _value(row: Dict[str, str], key: str) -> Optional[float]:
    try:
        v = float(str(row.get(key, "")).replace(" ", "").replace(",", "."))
    except ValueError:
        return None
    return v if v >= 50_000 else None


def _in(row: Dict[str, str], now: datetime, start: int, end: int) -> bool:
    """Row dated between `end` and `start` days ago (start < end)."""
    when = parse_date(row.get("Дата"))
    if when is None:
        return False
    age = (now - when).total_seconds() / 86400
    return start <= age < end


def volume_changes(ads: List[Dict[str, str]], now: datetime, field: str) -> List[Tuple[str, int, int]]:
    """(place, cargo ads last 7 days, cargo ads the 7 days before), most active first."""
    week = Counter(a.get(field, "") for a in ads if a.get("Тип") == KIND_CARGO and a.get(field) and _in(a, now, 0, 7))
    prev = Counter(a.get(field, "") for a in ads if a.get("Тип") == KIND_CARGO and a.get(field) and _in(a, now, 7, 14))
    places = set(week) | set(prev)
    return sorted(((p, week[p], prev[p]) for p in places), key=lambda x: (-x[1], -x[2]))


def change_pct(now_n: float, before_n: float) -> Optional[float]:
    if before_n <= 0:
        return None
    return (now_n / before_n - 1) * 100


def rate_trends(rates: List[Dict[str, str]], now: datetime, min_n: int = 3) -> List[Tuple[str, float, float, int]]:
    """(place of loading, median last 7 days, median 7–28 days ago, number of rates this week)."""
    week: Dict[str, List[float]] = {}
    before: Dict[str, List[float]] = {}
    for r in rates:
        if (r.get("Валюта") or "UZS").strip().upper() not in ("", "UZS", "СУМ"):
            continue
        v = _value(r, "Ставка")
        place = (r.get("Откуда") or "").strip()
        if v is None or not place:
            continue
        if _in(r, now, 0, 7):
            week.setdefault(place, []).append(v)
        elif _in(r, now, 7, 28):
            before.setdefault(place, []).append(v)
    out = []
    for place in set(week) & set(before):
        if len(week[place]) >= min_n and len(before[place]) >= min_n:
            out.append((place, statistics.median(week[place]), statistics.median(before[place]), len(week[place])))
    return sorted(out, key=lambda x: -abs(x[1] / x[2] - 1))


def balance(ads: List[Dict[str, str]], rates: List[Dict[str, str]], now: datetime
            ) -> Tuple[List[str], List[str]]:
    """(places short of trucks, places with surplus of trucks) with the reason."""
    vol = {p: (w, b) for p, w, b in volume_changes(ads, now, "Откуда")}
    trucks = Counter(a.get("Откуда", "") for a in ads if a.get("Тип") == KIND_TRUCK and _in(a, now, 0, 7))
    short, surplus = [], []
    for place, week_med, before_med, n in rate_trends(rates, now):
        ch = (week_med / before_med - 1) * 100
        w, b = vol.get(place, (0, 0))
        vch = change_pct(w, b)
        reason = f"ставки {ch:+.0f} %"
        if vch is not None:
            reason += f", грузов {vch:+.0f} %"
        if ch >= 7 and (vch is None or vch >= -10):
            short.append(f"{place} — {reason}")
        elif ch <= -7:
            surplus.append(f"{place} — {reason}")
    for place, n in trucks.most_common(5):
        if place and n >= 5 and not any(s.startswith(place) for s in surplus):
            cargo = vol.get(place, (0, 0))[0]
            if n >= cargo:
                surplus.append(f"{place} — свободных машин {n}, грузов {cargo} за неделю")
    return short, surplus


def pick_news(items: List[Any], now: datetime, days: int = 7, per_topic: int = 5) -> Dict[str, List[Any]]:
    out: Dict[str, List[Any]] = {}
    seen = set()
    for topic, pattern in NEWS_TOPICS:
        rx = re.compile(pattern, re.I)
        chosen = []
        for item in items:
            published = getattr(item, "published", None)
            if published is not None and (now - published).days > days:
                continue
            blob = f"{item.title} {getattr(item, 'text', '')}"
            if item.link in seen or not rx.search(blob):
                continue
            chosen.append(item)
            seen.add(item.link)
        out[topic] = chosen[:per_topic]
    return out


def fuel_signal(fuel_news: List[Any]) -> str:
    rise = sum(1 for n in fuel_news if re.search(RISE_WORDS, f"{n.title} {getattr(n, 'text', '')}", re.I))
    fall = sum(1 for n in fuel_news if re.search(FALL_WORDS, f"{n.title} {getattr(n, 'text', '')}", re.I))
    if rise > fall and rise:
        return f"⚠️ В новостях о топливе за неделю — признаки подорожания ({rise}). Закладывайте запас в цену."
    if fall > rise and fall:
        return f"📉 В новостях о топливе — признаки снижения цен ({fall})."
    return "Новостей о резком изменении цен на топливо за неделю нет."


class MarketAnalyst:
    def __init__(self, base_factory: Callable[[], Optional[Base]], telegram: Any, fetch: Callable, feeds: List[str],
                 registry_load: Callable = lambda: {}, registry_save: Callable = lambda *a: None,
                 weekday: int = 0, hour: int = 9):
        self.base_factory = base_factory
        self.telegram = telegram
        self.fetch = fetch
        self.feeds = feeds
        self.registry_load = registry_load
        self.registry_save = registry_save
        self.weekday, self.hour = weekday, hour
        self.last_result: Dict[str, Any] = {}
        self._done_week = ""

    def _base(self) -> Base:
        base = self.base_factory()
        if base is None:
            raise RuntimeError("Google Sheets не настроен")
        return base

    async def news(self) -> Tuple[List[Any], List[str]]:
        from .marketing import parse_feed
        items, errors = [], []
        for url in self.feeds:
            name = re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
            try:
                items += parse_feed(await self.fetch(url), name)
            except Exception as exc:
                errors.append(f"{name}: {str(exc)[:60]}")
        return items, errors

    def fuel_cost_line(self, base: Base) -> str:
        prices = []
        for row in base.records("Параметры машин"):
            try:
                prices.append(float(str(row.get("Цена топлива (сум/л)", "")).replace(" ", "").replace(",", ".")))
            except ValueError:
                pass
        if not prices:
            return "Цена топлива в «Параметры машин» не заполнена — Экономист считает без неё."
        return (f"В расчётах Экономиста топливо: {statistics.median(prices):,.0f} сум/л. "
                "Если цена на заправке другая — обновите лист «Параметры машин».").replace(",", " ")

    def report(self, news_items: List[Any], news_errors: List[str], now: Optional[datetime] = None) -> str:
        now = now or now_local()
        base = self._base()
        ads = base.records(ADS_SHEET)
        rates = base.records(RATES_SHEET)
        e = html.escape
        lines = [f"🌐 <b>Обзор рынка</b> · неделя до {now.strftime('%d.%m.%Y')}", ""]
        week_ads = [a for a in ads if _in(a, now, 0, 7)]
        lines.append(f"Прочитано объявлений за неделю: {len(week_ads)} "
                     f"(грузов {sum(1 for a in week_ads if a.get('Тип') == KIND_CARGO)}, "
                     f"свободных машин {sum(1 for a in week_ads if a.get('Тип') == KIND_TRUCK)})")

        def growth_lines(field: str, title: str) -> List[str]:
            rows = [r for r in volume_changes(ads, now, field) if r[1] >= 3][:7]
            if not rows:
                return []
            out = ["", f"<b>{title}</b>"]
            for place, w, b in rows:
                ch = change_pct(w, b)
                out.append(f"• {e(place)}: {w} грузов" + (f" ({ch:+.0f} % к прошлой неделе)" if ch is not None else " (новое)"))
            return out

        lines += growth_lines("Откуда", "📦 Где грузят больше всего (откуда)")
        lines += growth_lines("Куда", "🎯 Куда везут больше всего (регионы и страны)")
        short, surplus = balance(ads, rates, now)
        if short:
            lines += ["", "<b>🔺 Не хватает машин</b> (ставки растут):"] + [f"• {e(s)}" for s in short[:6]]
        if surplus:
            lines += ["", "<b>🔻 Машин много</b> (ставки падают или много свободных):"] + [f"• {e(s)}" for s in surplus[:6]]
        trends = rate_trends(rates, now)
        if trends:
            lines += ["", "<b>💹 Ставки за рейс</b> (медиана недели к трём прошлым):"]
            for place, w, b, n in trends[:6]:
                amount = f"{w:,.0f}".replace(",", " ")
                lines.append(f"• из {e(place)}: {amount} сум ({(w / b - 1) * 100:+.0f} %, ставок {n})")
        if not (short or surplus or trends):
            lines += ["", "Ставок пока мало для выводов о дефиците и избытке машин (нужно ≥3 за неделю по месту)."]

        picked = pick_news(news_items, now)
        fuel = picked.get(NEWS_TOPICS[0][0], [])
        lines += ["", "<b>⛽ Топливо — прогноз</b>", fuel_signal(fuel), self.fuel_cost_line(base)]
        for topic, items in picked.items():
            if not items:
                continue
            lines += ["", f"<b>{topic}</b>"]
            for n in items:
                lines.append(f'• <a href="{e(n.link)}">{e(n.title[:140])}</a> · {e(n.source)}')
        if news_errors:
            lines += ["", "Не открылись: " + e("; ".join(news_errors))[:300]]
        lines += ["", "<b>Что это значит для нас</b>"]
        if short:
            lines.append(f"• Где ставки растут ({e(', '.join(s.split(' —')[0] for s in short[:3]))}) — "
                         "в тендерах закладывайте больше на наём машин.")
        if surplus:
            lines.append(f"• Где машин много ({e(', '.join(s.split(' —')[0] for s in surplus[:3]))}) — "
                         "наём дешевле, можно предлагать цену ниже.")
        lines.append("• Прогноз построен на динамике наших данных из групп и новостях недели, это не гарантия.")
        return "\n".join(lines)

    async def post(self, chat_id: Optional[str] = None) -> Dict[str, Any]:
        items, errors = await self.news()
        text = await asyncio.to_thread(self.report, items, errors)
        await self.telegram.send(text, chat_id=chat_id)
        self.last_result = {"time": stamp(), "news": len(items), "errors": errors}
        return self.last_result

    async def tick(self) -> Dict[str, Any]:
        if not getattr(self.telegram, "configured", False):
            return {"skipped": "telegram_not_configured"}
        now = now_local()
        if now.weekday() != self.weekday or now.hour < self.hour:
            return {"skipped": "not_time"}
        week = now.strftime("%G-W%V")
        if self._done_week == week:
            return {"skipped": "already_this_week"}
        key = f"market_analyst:{week}"
        if key in await asyncio.to_thread(self.registry_load):
            self._done_week = week
            return {"skipped": "already_this_week"}
        result = await self.post()
        self._done_week = week
        await asyncio.to_thread(self.registry_save, key, "sent", "Обзор рынка за неделю")
        return result
