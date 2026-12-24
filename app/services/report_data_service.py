"""Данные клиентского отчёта о подсчёте (город / межгород) и общего отчёта за период.

Превращает data ready-сессии в плоский DTO, который без разбора JSON рисуют
report_xlsx_service и шаблоны письма. Не ходит в БД: тарифы приходят через
колбэк tariff_for_route (см. report_delivery_service).

Время — локальное (Europe/Kiev) и naive: Excel не поддерживает datetime с
часовым поясом.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Callable

from app.services import revenue_service as rev
from app.utils.local_tz import LOCAL_TZ, unix_to_local_naive

KIND_LABELS = {
    "city": "Міський маршрут",
    "intercity": "Міжміський маршрут",
}
KIND_SHORT_LABELS = {
    "city": "Місто",
    "intercity": "Міжмісто",
}
SOURCE_LABELS = {
    "photo": "фото з камер салону",
    "video": "відеозаписи з камер салону",
    "photoAndVideo": "фото та відеозаписи з камер салону",
}


# ── DTO ──────────────────────────────────────────────────────────────

@dataclass
class RouteTariff:
    name: str
    pairs: dict | None


TariffLookup = Callable[[int], "RouteTariff | None"]


@dataclass
class ReportHeader:
    car_name: str
    imei: str
    company: str
    day: date
    kind: str
    version: int
    previous_sent_at: datetime | None
    generated_at: datetime
    source_label: str
    revenue_method: str = rev.METHOD_FIFO

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    @property
    def is_update(self) -> bool:
        return self.version > 1

    @property
    def counted_description(self) -> str:
        """Що саме підраховано — однаково для листа і xlsx."""
        if self.kind == "intercity":
            principle = (
                "«хто пізніше сів — той раніше вийшов»"
                if self.revenue_method == rev.METHOD_LIFO
                else "«хто раніше сів — той раніше вийшов»"
            )
            return (
                "Для кожної ходки підраховано кількість пасажирів у салоні на кожному "
                f"відрізку між зупинками (за матеріалами: {self.source_label}). "
                "Посадки та висадки визначено за зміною кількості пасажирів між "
                f"відрізками за принципом {principle}."
            )
        return (
            "Підраховано загальну кількість пасажирів, які увійшли до салону "
            "транспортного засобу протягом робочого дня "
            f"(за матеріалами: {self.source_label})."
        )

    @property
    def update_note(self) -> str:
        if not self.is_update:
            return ""
        note = (
            f"Це оновлена версія звіту (версія {self.version}): дані за цей день "
            "було перераховано. Вона замінює всі попередні версії"
        )
        if self.previous_sent_at:
            note += f", остання з яких надіслана {fmt_datetime(self.previous_sent_at)}"
        return note + "."


REVENUE_DESCRIPTION = (
    "Виручку розраховано за тарифом, чинним на дату підрахунку: кількість "
    "пасажирів × вартість проїзду між зупинкою посадки та зупинкою висадки. "
    "Розрахунок є оціночним і базується на підрахунку пасажирів."
)


@dataclass
class CityReport:
    header: ReportHeader
    passengers: float
    distance_km: float
    window_start: datetime | None
    window_end: datetime | None


@dataclass
class SegmentRow:
    run_number: int
    route_name: str
    occurrence: int | None
    departure: datetime | None
    arrival: datetime | None
    from_name: str
    to_name: str
    distance_km: float | None
    count: int | None
    delta: int


@dataclass
class TripRow:
    run_number: int
    route_name: str
    occurrence: int | None
    from_name: str
    to_name: str
    pax: int
    price: float | None
    subtotal: float | None


@dataclass
class RunRow:
    number: int
    route_id: int | None
    route_name: str
    occurrence: int | None
    start: datetime | None
    end: datetime | None
    duration_sec: int
    distance_km: float
    boardings: int
    revenue: float | None  # None — для маршруту немає тарифу
    tariff_name: str | None


@dataclass
class TariffRow:
    route_name: str
    tariff_name: str | None


@dataclass
class RevenueCalcLine:
    """Один рядок колонки «Розрахунок»: хто скільки проїхав і за яку суму."""
    lead: str
    route: str
    amount: str | None
    warn: str | None


@dataclass
class RevenueDetailRow:
    """Один рядок таблиці виручки — частини окремо, щоб xlsx міг їх розфарбувати."""
    time_from: str
    time_to: str
    duration: str
    stop_from: str
    stop_to: str
    distance_km: float | None
    count_text: str
    delta: int
    chain: str | None
    calcs: list[RevenueCalcLine] = field(default_factory=list)


@dataclass
class RevenueSheetRun:
    """Ходка в таблиці виручки: рядки відрізків і сума за ходку."""
    title: str
    rows: list[RevenueDetailRow] = field(default_factory=list)
    total: float | None = None  # None — були виходи без ціни тарифу, грошей немає


@dataclass
class IntercityReport:
    header: ReportHeader
    passengers: float
    distance_km: float
    work_sec: int
    revenue: float
    unpriced_pax: int
    runs: list[RunRow] = field(default_factory=list)
    trips: list[TripRow] = field(default_factory=list)
    segments: list[SegmentRow] = field(default_factory=list)
    tariffs: list[TariffRow] = field(default_factory=list)
    detail_runs: list[RevenueSheetRun] = field(default_factory=list)

    @property
    def run_count(self) -> int:
        return len(self.runs)


@dataclass
class OverviewDay:
    day: date
    kind: str
    distance_km: float
    passengers: float
    revenue: float | None  # None — місто (гроші не рахуємо)

    @property
    def kind_label(self) -> str:
        return KIND_SHORT_LABELS.get(self.kind, self.kind)


@dataclass
class OverviewCar:
    imei: str
    name: str
    days: list[OverviewDay] = field(default_factory=list)

    @property
    def passengers(self) -> float:
        return sum(d.passengers for d in self.days)

    @property
    def revenue(self) -> float | None:
        values = [d.revenue for d in self.days if d.revenue is not None]
        return round(sum(values), 2) if values else None


@dataclass
class OverviewReport:
    """Загальний звіт за період: машини акаунта × дні (як на екрані «Виручка 4»)."""
    title: str
    from_day: date
    to_day: date
    generated_at: datetime
    cars: list[OverviewCar] = field(default_factory=list)
    missing: list[OverviewCar] = field(default_factory=list)

    @property
    def passengers(self) -> float:
        return sum(c.passengers for c in self.cars)

    @property
    def revenue(self) -> float | None:
        values = [c.revenue for c in self.cars if c.revenue is not None]
        return round(sum(values), 2) if values else None


# ── утилиты ──────────────────────────────────────────────────────────

def local_dt(ts) -> datetime | None:
    """Unix UTC -> naive локальное время (Europe/Kiev)."""
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return unix_to_local_naive(ts)


def now_local() -> datetime:
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value) -> int | None:
    f = _float(value)
    return None if f is None else int(round(f))


def fmt_num(value, decimals: int = 2, *, keep_zeros: bool = False) -> str:
    """1234.5 -> '1 234,5' (украинский формат; хвостовые нули убираются)."""
    f = _float(value)
    if f is None:
        return "—"
    text = f"{f:,.{decimals}f}".replace(",", "\u00a0").replace(".", ",")
    if "," in text and not keep_zeros:
        text = text.rstrip("0").rstrip(",")
    return text


def fmt_money(value) -> str:
    """1234 -> '1 234 ₴', 1234.5 -> '1 234,50 ₴'."""
    f = _float(value)
    if f is None:
        return "—"
    if f.is_integer():
        return f"{fmt_num(f, 0)} ₴"
    return f"{fmt_num(f, 2, keep_zeros=True)} ₴"


def fmt_date(value: date | datetime | None) -> str:
    return value.strftime("%d.%m.%Y") if value else "—"


def fmt_datetime(value: datetime | None) -> str:
    return value.strftime("%d.%m.%Y %H:%M") if value else "—"


def fmt_duration(seconds) -> str:
    sec = _int(seconds) or 0
    if sec <= 0:
        return "0 хв"
    h, m = sec // 3600, (sec % 3600) // 60
    if h and m:
        return f"{h} год {m} хв"
    if h:
        return f"{h} год"
    return f"{m} хв" if m else "< 1 хв"


# ── отпечаток данных ─────────────────────────────────────────────────

def data_fingerprint(data: dict) -> str:
    """sha256 значимой для клиента части data.

    Служебные поля (generated_at, meta, warnings, флаги выбора) не входят —
    «Перерахувати» без изменения чисел не порождает новую версию отчёта.
    """
    segments = []
    for s in data.get("segments") or []:
        segments.append([
            s.get("seg_key"),
            _float(s.get("count")),
            _float(s.get("distance_km")),
            (s.get("from_stop") or {}).get("id"),
            (s.get("to_stop") or {}).get("id"),
            s.get("period_start_utc"),
            s.get("period_end_utc"),
        ])
    payload = {
        "kind": data.get("kind"),
        "distance_km": _float(data.get("distance_km")),
        "in_salon_total": _float((data.get("result") or {}).get("in_salon_total")),
        "segments": segments,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ── сборка отчёта ────────────────────────────────────────────────────

def build_header(
    *,
    car,
    data: dict,
    day: date,
    kind: str,
    version: int,
    previous_sent_at: datetime | None = None,
) -> ReportHeader:
    source = data.get("source_used") or getattr(car, "count_source", "") or ""
    return ReportHeader(
        car_name=(getattr(car, "name", "") or "").strip() or str(getattr(car, "imei", "")),
        imei=str(getattr(car, "imei", "") or ""),
        company=(getattr(car, "company_name", "") or "").strip(),
        day=day,
        kind=kind,
        version=max(1, int(version)),
        previous_sent_at=previous_sent_at,
        generated_at=now_local(),
        source_label=SOURCE_LABELS.get(source, "записи з камер салону"),
        revenue_method=rev.car_revenue_method(car),
    )


def build_city_report(header: ReportHeader, data: dict) -> CityReport:
    window = data.get("window") or {}
    return CityReport(
        header=header,
        passengers=rev.city_passengers(data),
        distance_km=_float(data.get("distance_km")) or 0.0,
        window_start=local_dt(window.get("start_utc")),
        window_end=local_dt(window.get("end_utc")),
    )


def _stop_names(segments: list[dict]) -> dict[int, str]:
    names: dict[int, str] = {}
    for seg in segments:
        for side in ("from_stop", "to_stop"):
            stop = seg.get(side) or {}
            sid = _int(stop.get("id"))
            if sid is not None:
                names[sid] = stop.get("name") or str(sid)
    return names


def _segment_stop_name(stop: dict | None) -> str:
    """Назва зупинки відрізка; обчислена за часом (ручна розмітка) — з «≈»."""
    stop = stop or {}
    name = stop.get("name") or "—"
    return f"≈ {name}" if stop.get("estimated") else name


def _catalog_stops(catalog: list[dict], route_id) -> list[dict]:
    """Зупинки маршруту в порядку проходження — як Revenue4._catalogStops."""
    rid = _int(route_id)
    route = next((r for r in catalog or [] if _int(r.get("id")) == rid), None)
    stops = list((route or {}).get("stops") or [])
    if any(s.get("km") is None for s in stops):
        return [
            {"id": _int(s.get("id")), "name": s.get("name") or "—", "km": None, "pos": i}
            for i, s in enumerate(stops)
        ]
    out = []
    for s in stops:
        km = float(s["km"])
        out.append({
            "id": _int(s.get("id")), "name": s.get("name") or "—",
            "km": km, "pos": km, "order": s.get("order") or 0,
        })
    out.sort(key=lambda s: (s["pos"], s.get("order", 0), s["id"] or 0))
    return out


def _display_count(seg: dict) -> int:
    value = _int(seg.get("count"))
    return 0 if value is None else value


def _stop_side_id(stop: dict | None) -> int | None:
    return _int((stop or {}).get("id"))


def _names_from_segments(segments: list[dict]) -> dict[int, str]:
    names: dict[int, str] = {}
    for seg in segments:
        for side in ("from_stop", "to_stop"):
            stop = seg.get(side) or {}
            sid = _stop_side_id(stop)
            if sid is not None:
                names[sid] = stop.get("name") or str(sid)
    return names


def _exit_record(pax: int, from_id: int, to_id: int, names: dict[int, str], pairs) -> dict:
    price = None
    if pairs:
        raw, _key = rev.pair_price(pairs, from_id, to_id)
        price = _float(raw)
    return {
        "pax": pax,
        "from_id": from_id,
        "to_id": to_id,
        "from_name": names.get(from_id) or str(from_id),
        "to_name": names.get(to_id) or str(to_id),
        "price": price,
        "subtotal": round(pax * price, 2) if price is not None else None,
    }


def _exits_by_index(segments: list[dict], pairs, names: dict[int, str], method: str) -> list[list[dict]]:
    """Виходи пасажирів на кожному відрізку ходки — як Revenue4._computeRunExits."""
    exits: list[list[dict]] = [[] for _ in segments]
    prev = 0
    queue: list[list[int]] = []
    for i, seg in enumerate(segments):
        count = _display_count(seg)
        delta = count - prev
        if delta > 0:
            from_id = _stop_side_id(seg.get("from_stop"))
            if from_id is not None:
                queue.append([from_id, delta])
        elif delta < 0:
            need = -delta
            drop_id = _stop_side_id(seg.get("from_stop"))
            for idx in rev._exit_order(queue, drop_id, method):
                if need <= 0:
                    break
                board_id, cnt = queue[idx]
                take = min(cnt, need)
                if drop_id is not None and board_id != drop_id:
                    exits[i].append(_exit_record(take, board_id, drop_id, names, pairs))
                queue[idx][1] = cnt - take
                need -= take
            queue = [entry for entry in queue if entry[1] > 0]
        prev = count
    if segments:
        last = len(segments) - 1
        last_to = _stop_side_id(segments[last].get("to_stop"))
        for board_id, cnt in queue:
            if last_to is not None and board_id != last_to:
                exits[last].append(_exit_record(cnt, board_id, last_to, names, pairs))
    return exits


def _group_exits(exits: list[dict]) -> list[dict]:
    """Однакові пари зупинок і ціна — одним рядком розрахунку."""
    grouped: dict[tuple, dict] = {}
    order: list[dict] = []
    for ex in exits:
        key = (ex["from_id"], ex["to_id"], ex["price"])
        item = grouped.get(key)
        if item is None:
            item = {**ex, "pax": 0, "subtotal": 0.0 if ex["price"] is not None else None}
            grouped[key] = item
            order.append(item)
        item["pax"] += ex["pax"]
        if item["subtotal"] is not None:
            item["subtotal"] = round(item["subtotal"] + (ex["subtotal"] or 0), 2)
    return order


def _clock(ts, approx: bool) -> str:
    moment = local_dt(ts)
    if moment is None:
        return "—"
    text = moment.strftime("%H:%M")
    return f"≈ {text}" if approx else text


def _period_parts(dep, dep_approx: bool, arr, arr_approx: bool) -> tuple[str, str, str]:
    try:
        seconds = max(0, int(arr) - int(dep))
    except (TypeError, ValueError):
        seconds = 0
    return _clock(dep, dep_approx), _clock(arr, arr_approx), fmt_duration(seconds)


def _calc_lines(exits: list[dict]) -> list[RevenueCalcLine]:
    lines = []
    for ex in _group_exits(exits):
        route = f"({ex['from_name']} → {ex['to_name']})"
        if ex["price"] is None:
            lines.append(RevenueCalcLine(
                lead=f"{fmt_num(ex['pax'], 0)} пас. ",
                route=route,
                amount=None,
                warn="тариф не знайдено",
            ))
        else:
            lines.append(RevenueCalcLine(
                lead=f"{fmt_num(ex['pax'], 0)} × {fmt_num(ex['price'])} ₴ ",
                route=route,
                amount=fmt_money(ex["subtotal"]),
                warn=None,
            ))
    return lines


def _detail_row(
    dep, dep_approx: bool, arr, arr_approx: bool,
    stop_from: str, stop_to: str, distance_km: float | None,
    count: int, delta: int, chain: list[int] | None, exits: list[dict],
) -> RevenueDetailRow:
    time_from, time_to, duration = _period_parts(dep, dep_approx, arr, arr_approx)
    return RevenueDetailRow(
        time_from=time_from,
        time_to=time_to,
        duration=duration,
        stop_from=stop_from,
        stop_to=stop_to,
        distance_km=distance_km,
        count_text=fmt_num(count, 0),
        delta=delta,
        chain=" → ".join(fmt_num(c, 0) for c in chain) if chain else None,
        calcs=_calc_lines(exits),
    )


def _money_total(exits_lists: list[list[dict]]) -> float | None:
    """Сума грошей ходки. None — виходи були, але ціни тарифу для них немає."""
    total = 0.0
    priced = False
    unpriced = False
    for exits in exits_lists:
        for ex in exits:
            if ex["subtotal"] is None:
                unpriced = True
            else:
                total += ex["subtotal"]
                priced = True
    if priced:
        return round(total, 2)
    return None if unpriced else 0.0


def _segment_detail_rows(segments: list[dict], exits: list[list[dict]]) -> tuple[list[RevenueDetailRow], float | None]:
    rows: list[RevenueDetailRow] = []
    prev = 0
    for seg, seg_exits in zip(segments, exits):
        count = _display_count(seg)
        departure = (seg.get("from_stop") or {}).get("departure_utc")
        arrival = (seg.get("to_stop") or {}).get("arrival_utc")
        rows.append(_detail_row(
            departure, False, arrival, False,
            (seg.get("from_stop") or {}).get("name") or "—",
            (seg.get("to_stop") or {}).get("name") or "—",
            _float(seg.get("distance_km")),
            count, count - prev, None, seg_exits,
        ))
        prev = count
    return rows, _money_total(exits)


def _manual_detail_rows(
    segments: list[dict], exits: list[list[dict]], catalog: list[dict],
) -> tuple[list[RevenueDetailRow], float | None]:
    """Рядки ручної / гібридної ходки — як Revenue4._manualRunRows."""
    visits: list[dict] = []

    def add_mark(stop, utc, count, seg_exits, raw_km):
        sid = _stop_side_id(stop)
        visit = visits[-1] if visits else None
        if visit is None or visit["id"] != sid:
            visit = {
                "id": sid, "name": (stop or {}).get("name") or "—",
                "arr": utc, "dep": utc, "counts": [], "exits": [], "raw_km": 0.0, "approx": False,
            }
            visits.append(visit)
        visit["dep"] = utc
        if count is not None:
            visit["counts"].append(count)
        visit["exits"].extend(seg_exits or [])
        visit["raw_km"] += raw_km or 0.0

    for seg, seg_exits in zip(segments, exits):
        add_mark(
            seg.get("from_stop"),
            (seg.get("from_stop") or {}).get("departure_utc"),
            _display_count(seg),
            seg_exits,
            _float(seg.get("distance_km")) or 0.0,
        )
    last = segments[-1]
    add_mark(last.get("to_stop"), (last.get("to_stop") or {}).get("arrival_utc"), None, [], 0.0)
    if len(visits) < 2:
        return _segment_detail_rows(segments, exits)

    catalog_stops = _catalog_stops(catalog, segments[0].get("route_id"))
    index_by_id = {s["id"]: i for i, s in enumerate(catalog_stops) if s["id"] is not None}
    full = [visits[0]]
    for prev_visit, visit in zip(visits, visits[1:]):
        ia, ib = index_by_id.get(prev_visit["id"]), index_by_id.get(visit["id"])
        if ia is not None and ib is not None and ib - ia > 1:
            pos_a, pos_b = catalog_stops[ia]["pos"], catalog_stops[ib]["pos"]
            for j in range(ia + 1, ib):
                stop = catalog_stops[j]
                if pos_b > pos_a:
                    frac = (stop["pos"] - pos_a) / (pos_b - pos_a)
                else:
                    frac = (j - ia) / (ib - ia)
                when = None
                start, end = prev_visit.get("dep"), visit.get("arr")
                if start is not None and end is not None:
                    when = int(round(start + frac * (end - start)))
                full.append({
                    "id": stop["id"], "name": stop["name"], "arr": when,
                    "counts": [], "exits": [], "raw_km": 0.0, "approx": True,
                })
        full.append(visit)

    def km_of(visit) -> float | None:
        idx = index_by_id.get(visit["id"])
        if idx is None:
            return None
        return catalog_stops[idx]["km"]

    rows: list[RevenueDetailRow] = []
    used: list[list[dict]] = []
    count = 0
    for origin, dest in zip(full, full[1:]):
        prev_count = count
        if origin["counts"]:
            count = origin["counts"][-1]
        km_a, km_b = km_of(origin), km_of(dest)
        if km_a is not None and km_b is not None:
            distance = round(max(0.0, km_b - km_a), 2)
        else:
            distance = round(origin["raw_km"], 2)
        chain = origin["counts"] if len(origin["counts"]) > 1 else None
        rows.append(_detail_row(
            origin["arr"], origin["approx"], dest["arr"], dest["approx"],
            origin["name"], dest["name"], distance,
            count, count - prev_count, chain, origin["exits"],
        ))
        used.append(origin["exits"])
    tail = full[-1]["exits"]
    if tail and rows:
        last = rows[-1]
        rows[-1] = RevenueDetailRow(
            time_from=last.time_from,
            time_to=last.time_to,
            duration=last.duration,
            stop_from=last.stop_from,
            stop_to=last.stop_to,
            distance_km=last.distance_km,
            count_text=last.count_text,
            delta=last.delta,
            chain=last.chain,
            calcs=_calc_lines(used[-1] + tail),
        )
        used[-1] = used[-1] + tail
    return rows, _money_total(used)


def _revenue_sheet_run(
    segments: list[dict], route_name: str, occurrence, pairs, catalog, manual: bool, method: str,
) -> RevenueSheetRun:
    names = _names_from_segments(segments)
    for stop in _catalog_stops(catalog, segments[0].get("route_id") if segments else None):
        if stop["id"] is not None and stop["id"] not in names:
            names[stop["id"]] = stop["name"]
    exits = _exits_by_index(segments, pairs, names, method)
    if manual:
        rows, total = _manual_detail_rows(segments, exits, catalog)
    else:
        rows, total = _segment_detail_rows(segments, exits)
    title = route_name if occurrence is None else f"{route_name}  #{occurrence}"
    return RevenueSheetRun(title=title, rows=rows, total=total)


def build_intercity_report(
    header: ReportHeader,
    data: dict,
    tariff_for_route: TariffLookup,
) -> IntercityReport:
    """Ходки, поездки с ценой по актуальному тарифу и отрезки межгорода.

    Разбор — rev.intercity_runs способом header.revenue_method (тот же, что в
    API выручки), цена поездки —
    пара «остановка посадки — остановка высадки» тарифа маршрута.
    """
    stop_names = _stop_names(data.get("segments") or [])
    periods = {
        (p.get("route_id"), p.get("occurrence")): p
        for p in data.get("route_periods") or []
    }
    tariff_cache: dict[int, RouteTariff | None] = {}

    def tariff(route_id) -> RouteTariff | None:
        rid = _int(route_id)
        if rid is None:
            return None
        if rid not in tariff_cache:
            tariff_cache[rid] = tariff_for_route(rid)
        return tariff_cache[rid]

    report = IntercityReport(
        header=header,
        passengers=0.0,
        distance_km=_float(data.get("distance_km")) or 0.0,
        work_sec=0,
        revenue=0.0,
        unpriced_pax=0,
    )
    seen_routes: set = set()
    manual = data.get("mode") in ("manual_chronology", "hybrid")
    catalog = data.get("routes_catalog") or []

    for number, run in enumerate(rev.intercity_runs(data, header.revenue_method), start=1):
        segs = run["segments"]
        route_id = run["route_id"]
        occurrence = _int(run["occurrence"])
        route_name = segs[0].get("route_name") or f"Маршрут {route_id}"
        # Ходки розмітки: номер у гібриді може повторитися, час — з її відрізків.
        period = {} if run.get("trip_uid") else periods.get((route_id, run["occurrence"])) or {}
        start_ts = period.get("start_utc") or segs[0].get("period_start_utc")
        end_ts = period.get("end_utc") or segs[-1].get("period_end_utc")
        duration = max(0, (_int(end_ts) or 0) - (_int(start_ts) or 0))
        run_tariff = tariff(route_id)
        pairs = run_tariff.pairs if run_tariff else None

        run_revenue = 0.0
        for trip in run["trips"]:
            price = None
            if pairs:
                raw_price, _key = rev.pair_price(pairs, trip["from_id"], trip["to_id"])
                price = _float(raw_price)
            pax = int(trip["pax"])
            subtotal = round(pax * price, 2) if price is not None else None
            if subtotal is None:
                report.unpriced_pax += pax
            else:
                run_revenue += subtotal
            report.trips.append(TripRow(
                run_number=number,
                route_name=route_name,
                occurrence=occurrence,
                from_name=stop_names.get(trip["from_id"], str(trip["from_id"])),
                to_name=stop_names.get(trip["to_id"], str(trip["to_id"])),
                pax=pax,
                price=price,
                subtotal=subtotal,
            ))

        prev = 0
        run_km = 0.0
        for seg in segs:
            count = _int(seg.get("count"))
            km = _float(seg.get("distance_km"))
            run_km += km or 0.0
            report.segments.append(SegmentRow(
                run_number=number,
                route_name=route_name,
                occurrence=occurrence,
                departure=local_dt((seg.get("from_stop") or {}).get("departure_utc")
                                   or seg.get("period_start_utc")),
                arrival=local_dt((seg.get("to_stop") or {}).get("arrival_utc")
                                 or seg.get("period_end_utc")),
                from_name=_segment_stop_name(seg.get("from_stop")),
                to_name=_segment_stop_name(seg.get("to_stop")),
                distance_km=km,
                count=count,
                delta=(count or 0) - prev,
            ))
            prev = count or 0

        report.runs.append(RunRow(
            number=number,
            route_id=_int(route_id),
            route_name=route_name,
            occurrence=occurrence,
            start=local_dt(start_ts),
            end=local_dt(end_ts),
            duration_sec=duration,
            distance_km=round(run_km, 2),
            boardings=int(run["boardings"]),
            revenue=round(run_revenue, 2) if pairs else None,
            tariff_name=run_tariff.name if run_tariff else None,
        ))
        report.detail_runs.append(_revenue_sheet_run(
            segs, route_name, occurrence, pairs, catalog, manual, header.revenue_method,
        ))
        report.passengers += run["boardings"]
        report.work_sec += duration
        report.revenue += run_revenue

        if route_id not in seen_routes:
            seen_routes.add(route_id)
            report.tariffs.append(TariffRow(
                route_name=route_name,
                tariff_name=run_tariff.name if run_tariff else None,
            ))

    report.revenue = round(report.revenue, 2)
    return report


def build_overview_report(
    *,
    title: str,
    from_day: date,
    to_day: date,
    imeis: list[str],
    days: list[dict],
    missing_imeis: list[str],
    names: dict[str, str],
) -> OverviewReport:
    """days — рядки відповіді POST /api/v1/revenue.

    Порядок машин — як в imeis (клієнт передає їх у порядку екрана),
    дні всередині машини — за датою. Пропущені дні (status=skipped) у звіт
    не потрапляють: чисел у них немає.
    """
    cars: dict[str, OverviewCar] = {}
    for item in days:
        if (item.get("status") or "ready") != "ready":
            continue
        imei = str(item.get("imei"))
        car = cars.setdefault(imei, OverviewCar(imei=imei, name=names.get(imei) or imei))
        car.days.append(OverviewDay(
            day=date.fromisoformat(item["day"]),
            kind=item.get("kind") or "",
            distance_km=_float(item.get("distance_km")) or 0.0,
            passengers=_float(item.get("passengers")) or 0.0,
            revenue=_float(item.get("revenue_uah")),
        ))
    for car in cars.values():
        car.days.sort(key=lambda d: d.day)

    order = {imei: idx for idx, imei in enumerate(imeis)}
    return OverviewReport(
        title=title,
        from_day=from_day,
        to_day=to_day,
        generated_at=now_local(),
        cars=sorted(cars.values(), key=lambda c: order.get(c.imei, len(order))),
        missing=[OverviewCar(imei=i, name=names.get(i) or i) for i in missing_imeis],
    )
