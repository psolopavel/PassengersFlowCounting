"""Обрезка data сессии по выбранному интервалу from/to.

Окно дня (data.window) пересекается с запросом; в ответе остаются отрезки,
ходки и служебные интервалы, которые пересекают получившийся промежуток.
Город: пассажиры за день не режутся (в сессии одно число), окно и км — да.
"""

from __future__ import annotations

import copy
from datetime import datetime

from sqlalchemy.orm import Session

from app.services import track_service
from app.utils.debug_log import debug_exc


def overlaps(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    return start_a < end_b and end_a > start_b


def window_unix(data: dict | None) -> tuple[int, int] | None:
    window = (data or {}).get("window") or {}
    try:
        start = int(window.get("start_utc"))
        end = int(window.get("end_utc"))
    except (TypeError, ValueError):
        return None
    if end <= start:
        return None
    return start, end


def clip_bounds(
    data: dict, req_start: int, req_end: int
) -> tuple[int, int] | None:
    """Пересечение окна сессии с запросом. None — пересечения нет."""
    window = window_unix(data)
    if window is None:
        start, end = req_start, req_end
    else:
        start = max(window[0], req_start)
        end = min(window[1], req_end)
    if end <= start:
        return None
    return start, end


def _as_unix(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _span_overlaps(start, end, clip_start: int, clip_end: int) -> bool:
    s = _as_unix(start)
    e = _as_unix(end)
    if s is None and e is None:
        return True
    if s is None:
        s = e
    if e is None:
        e = s
    if e < s:
        s, e = e, s
    return overlaps(s, e, clip_start, clip_end)


def _segment_overlaps(seg: dict, clip_start: int, clip_end: int) -> bool:
    start = (
        seg.get("period_start_utc")
        or (seg.get("from_stop") or {}).get("departure_utc")
        or (seg.get("from_stop") or {}).get("arrival_utc")
    )
    end = (
        seg.get("period_end_utc")
        or (seg.get("to_stop") or {}).get("arrival_utc")
        or (seg.get("to_stop") or {}).get("departure_utc")
    )
    return _span_overlaps(start, end, clip_start, clip_end)


def _period_overlaps(period: dict, clip_start: int, clip_end: int) -> bool:
    return _span_overlaps(
        period.get("start_utc"), period.get("end_utc"), clip_start, clip_end
    )


def _trip_overlaps(trip: dict, clip_start: int, clip_end: int) -> bool:
    marks = [m for m in (trip.get("marks") or []) if isinstance(m, dict)]
    utcs = [_as_unix(m.get("utc")) for m in marks]
    utcs = [u for u in utcs if u is not None]
    if not utcs:
        return True
    return _span_overlaps(min(utcs), max(utcs), clip_start, clip_end)


def _sum_segment_km(segments: list[dict]) -> float:
    total = 0.0
    for seg in segments:
        try:
            total += float(seg.get("distance_km") or 0)
        except (TypeError, ValueError):
            continue
    return round(total, 2)


def _clip_city_km(
    data: dict,
    gps_db: Session | None,
    imei: str,
    clip_start: int,
    clip_end: int,
) -> None:
    if gps_db is None or not imei:
        return
    try:
        track, _source = track_service.get_day_track(
            gps_db, imei, clip_start, clip_end
        )
        km = track_service.track_distance_km(track)
    except Exception as exc:  # noqa: BLE001
        debug_exc(f"city clip km failed imei={imei}", tag="api", exc=exc)
        return
    data["distance_km"] = km
    track_meta = data.get("track")
    if isinstance(track_meta, dict):
        track_meta["distance_km"] = km
        track_meta["points"] = len(track.get("lat") or [])


def clip_session_data(
    data: dict,
    req_start: int,
    req_end: int,
    *,
    gps_db: Session | None = None,
    imei: str = "",
) -> dict | None:
    """Копия data, обрезанная по [req_start, req_end]. None — нет пересечения."""
    bounds = clip_bounds(data, req_start, req_end)
    if bounds is None:
        return None
    clip_start, clip_end = bounds
    clipped = copy.deepcopy(data)
    clipped["window"] = {"start_utc": clip_start, "end_utc": clip_end}

    kind = clipped.get("kind")
    if kind == "city":
        _clip_city_km(clipped, gps_db, imei, clip_start, clip_end)
        return clipped

    segments = [
        seg for seg in (clipped.get("segments") or [])
        if isinstance(seg, dict) and _segment_overlaps(seg, clip_start, clip_end)
    ]
    clipped["segments"] = segments

    if "route_periods" in clipped:
        clipped["route_periods"] = [
            p for p in (clipped.get("route_periods") or [])
            if isinstance(p, dict) and _period_overlaps(p, clip_start, clip_end)
        ]
    if "auto_blocks" in clipped:
        clipped["auto_blocks"] = [
            b for b in (clipped.get("auto_blocks") or [])
            if isinstance(b, dict) and _period_overlaps(b, clip_start, clip_end)
        ]
    if "auto_segments" in clipped:
        clipped["auto_segments"] = [
            s for s in (clipped.get("auto_segments") or [])
            if isinstance(s, dict) and _segment_overlaps(s, clip_start, clip_end)
        ]
    if "windows" in clipped:
        clipped["windows"] = [
            w for w in (clipped.get("windows") or [])
            if isinstance(w, dict) and _period_overlaps(w, clip_start, clip_end)
        ]
    if "route_overrides" in clipped:
        clipped["route_overrides"] = [
            o for o in (clipped.get("route_overrides") or [])
            if isinstance(o, dict) and _period_overlaps(o, clip_start, clip_end)
        ]
    if "chronology" in clipped:
        clipped["chronology"] = [
            t for t in (clipped.get("chronology") or [])
            if isinstance(t, dict) and _trip_overlaps(t, clip_start, clip_end)
        ]

    km = _sum_segment_km(segments)
    clipped["distance_km"] = km
    track_meta = clipped.get("track")
    if isinstance(track_meta, dict):
        track_meta["distance_km"] = km
    return clipped


def range_to_unix(start: datetime, end: datetime) -> tuple[int, int]:
    return int(start.timestamp()), int(end.timestamp())
