"""Жизненный цикл сессии подсчёта (таблица counting_sessions).

Кнопки в панели:
  * «Почати підрахунок» — start_or_get: создаёт сессию и синхронно собирает data;
  * «Дорахувати»        — продолжение (сессия уже in_progress или skipped);
                          відкриття сторінки звіряє трек дня і, якщо GPS
                          змінився, пересобирает data зі збереженням чисел;
  * «Пропустити»        — skip_session: создаёт/обновляет сессию со status=skipped;
  * «Перерахувати»/«Скинути» — reset: пересобирает data, но переносит уже
     введённые count туда, где отрезок не изменился (умное скидання);
  * «Перезібрати» (міжмісто) — delete_session + start_or_get с нуля;
  * автосейв             — save_progress (data + time_spent_sec);
  * завершение           — set_status(ready).
"""

from __future__ import annotations

import json
from datetime import date

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import CountingSession
from app.services import counting_build_service
from app.services import hybrid_counting_service as hybrid_svc
from app.services import manual_chronology_service as manual_svc
from app.services import run_edit_service as run_edit_svc
from app.services import track_service
from app.utils.debug_log import debug_log

# Допуск сдвига границ отрезка (сек) для переноса count при скиданні.
_SEG_TIME_TOL = 60
_MISSING = object()

WHOLE_DAY_KINDS = ("city", "intercity")
FINAL_STOP_KIND = "final_stop"
COUNT_TYPE_FULL_DAY = "full_day"
COUNT_TYPE_FINISH_STOPS = "finish_stops"

# Нотатка рахувальника до сесії (будь-який статус) — data.comment.
# skip_comment — стара назва ключа (лише причина пропуску), читається як запасна.
COMMENT_KEY = "comment"
_LEGACY_COMMENT_KEY = "skip_comment"
COMMENT_MAX_LEN = 2000


def count_type_for_panel(panel_type: str) -> str:
    """Тип панелі (schedules.type) → count_type сесії/summary."""
    if panel_type == "final_stops":
        return COUNT_TYPE_FINISH_STOPS
    return COUNT_TYPE_FULL_DAY


def get_session(
    db: Session,
    counter_id: int,
    car_id: int,
    day: date,
    *,
    count_type: str = COUNT_TYPE_FULL_DAY,
) -> CountingSession | None:
    stmt = (
        select(CountingSession)
        .where(
            CountingSession.counter_id == counter_id,
            CountingSession.car_id == car_id,
            CountingSession.count_day == day,
            CountingSession.count_type == count_type,
        )
        .order_by(CountingSession.updated_at.desc())
        .limit(1)
    )
    return db.execute(stmt).scalar_one_or_none()


def load_data(session: CountingSession) -> dict | None:
    if not session.data:
        return None
    try:
        return json.loads(session.data)
    except (json.JSONDecodeError, TypeError):
        return None


def _dump(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False)


def _preserve_counter_choice(session: CountingSession, data: dict) -> dict:
    """Не втрачати позначку довільного дня рахувальника при оновленні data."""
    prev = load_data(session) or {}
    if prev.get("counter_choice"):
        data["counter_choice"] = True
    return data


def _preserve_route_kind_choice(session: CountingSession, data: dict) -> dict:
    prev = load_data(session) or {}
    if prev.get("route_kind_choice") in ("city", "intercity"):
        data["route_kind_choice"] = prev["route_kind_choice"]
    return data


def _preserve_comment(session: CountingSession, data: dict) -> dict:
    """Коментар редагується лише окремою модалкою — джерело правди в БД."""
    return _apply_comment(data, comment_from_data(load_data(session)))


def _preserve_session_flags(session: CountingSession, data: dict) -> dict:
    data = _preserve_counter_choice(session, data)
    data = _preserve_route_kind_choice(session, data)
    return _preserve_comment(session, data)


def _default_kind_for_car(car) -> str:
    if car and car.route_kind and "intercity" in car.route_kind:
        return "intercity"
    return "city"


def _resolve_kind(car, route_kind: str | None = None) -> str:
    """Тип сесії: дефолт з cars.route_kind або вибір рахувальника."""
    default = _default_kind_for_car(car)
    if getattr(car, "route_kind_chose", False) and route_kind in ("city", "intercity"):
        return route_kind
    return default


def _apply_route_kind_choice(data: dict, car, kind: str) -> dict:
    default = _default_kind_for_car(car)
    if getattr(car, "route_kind_chose", False) and kind != default:
        data["route_kind_choice"] = kind
    elif "route_kind_choice" in data and kind == default:
        data.pop("route_kind_choice", None)
    return data


def comment_from_data(data: dict | None) -> str | None:
    if not data:
        return None
    text = (data.get(COMMENT_KEY) or data.get(_LEGACY_COMMENT_KEY) or "").strip()
    return text or None


def _apply_comment(data: dict, comment: str | None) -> dict:
    data.pop(_LEGACY_COMMENT_KEY, None)
    text = (comment or "").strip()[:COMMENT_MAX_LEN]
    if text:
        data[COMMENT_KEY] = text
    else:
        data.pop(COMMENT_KEY, None)
    return data


def _session_kind_for_car(car, route_kind: str | None = None) -> str:
    return _resolve_kind(car, route_kind)


def _build_kind_for_panel(car, panel_type: str, route_kind: str | None = None) -> str:
    if panel_type == "final_stops":
        return FINAL_STOP_KIND
    return _resolve_kind(car, route_kind)


def start_or_get(
    db: Session,
    gps_db: Session,
    routes_db: Session,
    *,
    counter_id: int,
    car,
    day: date,
    flexible: bool = False,
    route_kind: str | None = None,
    panel_type: str = "whole_day",
) -> CountingSession:
    """Возвращает существующую сессию или создаёт новую со свежесобранной data.

    flexible=True — день обран рахувальником довільно (розклад «на розсуд»).
    panel_type — режим панелі (whole_day / final_stops), визначає kind і count_type.
    """
    session_count_type = count_type_for_panel(panel_type)
    existing = get_session(db, counter_id, car.id, day, count_type=session_count_type)
    if existing is not None:
        if existing.status == "skipped":
            data = load_data(existing) or {}
            was_flexible = bool(data.get("counter_choice"))
            if existing.kind == FINAL_STOP_KIND:
                build_kind = FINAL_STOP_KIND
            else:
                stored_kind = data.get("route_kind_choice")
                build_kind = _resolve_kind(car, route_kind or stored_kind)
            if not data.get("kind"):
                built = counting_build_service.build_data(
                    db, gps_db, routes_db, car, day, kind=build_kind
                )
                if was_flexible or flexible:
                    built["counter_choice"] = True
                if build_kind != FINAL_STOP_KIND:
                    built = _apply_route_kind_choice(built, car, build_kind)
                data = built
            elif flexible or was_flexible:
                data["counter_choice"] = True
            if build_kind != FINAL_STOP_KIND:
                data = _apply_route_kind_choice(data, car, build_kind)
            data = _preserve_comment(existing, data)
            existing.data = _dump(data)
            existing.kind = build_kind
            existing.count_type = session_count_type
            existing.status = "in_progress"
            db.commit()
            db.refresh(existing)
        return existing

    effective_kind = _build_kind_for_panel(car, panel_type, route_kind)
    data = counting_build_service.build_data(
        db, gps_db, routes_db, car, day, kind=effective_kind
    )
    if flexible:
        data["counter_choice"] = True
    if effective_kind != FINAL_STOP_KIND:
        data = _apply_route_kind_choice(data, car, effective_kind)
    session = CountingSession(
        counter_id=counter_id,
        car_id=car.id,
        count_day=day,
        status="in_progress",
        kind=effective_kind,
        count_type=session_count_type,
        time_spent_sec=0,
        data=_dump(data),
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


def skip_session(
    db: Session,
    *,
    counter_id: int,
    car_id: int,
    day: date,
    car=None,
    flexible: bool = False,
    route_kind: str | None = None,
    comment: str | None = None,
    panel_type: str = "whole_day",
) -> CountingSession:
    """Пропуск подсчёта: создаёт пустую сессию или меняет статус существующей.

    flexible=True — день обран рахувальником довільно; позначка йде в data.
    comment — причина пропуску, зберігається в data.comment. Порожній comment
    не стирає вже залишену нотатку.
    """
    session_count_type = count_type_for_panel(panel_type)
    session_kind = _build_kind_for_panel(car, panel_type, route_kind)
    existing = get_session(db, counter_id, car_id, day, count_type=session_count_type)
    if existing is not None:
        existing.status = "skipped"
        data = load_data(existing) or {}
        if flexible:
            data["counter_choice"] = True
        if session_kind != FINAL_STOP_KIND:
            data = _apply_route_kind_choice(data, car, session_kind)
        if (comment or "").strip():
            data = _apply_comment(data, comment)
        existing.data = _dump(data) if data else None
        existing.kind = session_kind
        existing.count_type = session_count_type
        db.commit()
        db.refresh(existing)
        return existing

    payload: dict = {}
    if flexible:
        payload["counter_choice"] = True
    if session_kind != FINAL_STOP_KIND:
        payload = _apply_route_kind_choice(payload, car, session_kind)
    payload = _apply_comment(payload, comment)
    session = CountingSession(
        counter_id=counter_id,
        car_id=car_id,
        count_day=day,
        status="skipped",
        kind=session_kind,
        count_type=session_count_type,
        time_spent_sec=0,
        data=_dump(payload) if payload else None,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


def update_comment(
    db: Session,
    session: CountingSession,
    comment: str | None,
) -> CountingSession:
    """Оновлює нотатку рахувальника (data.comment) для сесії з будь-яким статусом."""
    data = load_data(session) or {}
    data = _apply_comment(data, comment)
    # updated_at = собі: інакше ON UPDATE зсуне «коли відбувся» у статистиці,
    # прострочку та вибір канонічної ready-сесії для агрегату.
    db.execute(
        update(CountingSession)
        .where(CountingSession.id == session.id)
        .values(
            data=_dump(data) if data else None,
            updated_at=CountingSession.updated_at,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    db.refresh(session)
    return session


def delete_session(db: Session, session: CountingSession) -> None:
    db.delete(session)
    db.commit()


def _parse_city_total(raw) -> float | None:
    if raw in (None, ""):
        return None
    try:
        n = float(raw)
        if n < 0:
            return None
        return n
    except (TypeError, ValueError):
        return None


def save_city_fields(
    db: Session,
    session: CountingSession,
    *,
    total=_MISSING,
    add_time_sec: int = 0,
) -> CountingSession:
    """Автосейв / фінальне збереження міста: total + time_spent."""
    data = load_data(session) or {}
    if total is not _MISSING:
        data.setdefault("result", {})["in_salon_total"] = _parse_city_total(total)
    data = _preserve_session_flags(session, data)
    return save_progress(db, session, data=data, add_time_sec=add_time_sec)


def save_intercity_fields(
    db: Session,
    session: CountingSession,
    *,
    counts=_MISSING,
    add_time_sec: int = 0,
) -> CountingSession:
    """Автосейв / фінальне збереження міжміста: counts по seg_key + time_spent.

    counts — dict {seg_key: int|null}. Оновлюються лише відомі відрізки.
    """
    data = load_data(session) or {}
    if counts is not _MISSING and isinstance(counts, dict):
        by_key = {s.get("seg_key"): s for s in data.get("segments") or []}
        for key, raw in counts.items():
            seg = by_key.get(str(key)) or by_key.get(key)
            if seg is None:
                continue
            seg["count"] = _parse_city_total(raw)
    data = _preserve_session_flags(session, data)
    return save_progress(db, session, data=data, add_time_sec=add_time_sec)


def save_manual_chronology(
    db: Session,
    session: CountingSession,
    *,
    chronology: list | None = None,
    add_time_sec: int = 0,
) -> CountingSession:
    """Автосейв / фінальне збереження ручної хронології міжміста + time_spent.

    chronology=None (лише час) — хронологія не змінюється.
    """
    data = load_data(session) or {}
    if isinstance(chronology, list):
        data = manual_svc.apply_chronology(
            data, manual_svc.sanitize_chronology(chronology)
        )
    data = _preserve_session_flags(session, data)
    return save_progress(db, session, data=data, add_time_sec=add_time_sec)


def save_hybrid(
    db: Session,
    session: CountingSession,
    *,
    counts=None,
    chronology: list | None = None,
    dismissals: list | None = None,
    run_edits: list | None = None,
    add_time_sec: int = 0,
) -> CountingSession:
    """Автосейв / фінальне збереження гібриду: count авто-відрізків + ходки вікон.

    counts / chronology = None — відповідна частина не змінюється.
    dismissals — які порожні проїзди не розрізають день (None — не чіпати).
    run_edits — об'єднання / розрізи ходок (None — не чіпати).
    """
    data = load_data(session) or {}
    if (counts is not None or isinstance(chronology, list) or isinstance(dismissals, list)
            or isinstance(run_edits, list)):
        if counts is not None:
            hybrid_svc.apply_counts(data, counts)
        if isinstance(run_edits, list):
            data["run_edits"] = run_edit_svc.sanitize_edits(run_edits)
        if isinstance(chronology, list):
            chronology = list(chronology)
        else:
            chronology = list(data.get("chronology") or [])
        if isinstance(dismissals, list):
            hybrid_svc.sync_block_dismissals(data, dismissals, chronology)
        trips = hybrid_svc.sanitize_chronology(
            chronology, data.get("windows") or [], data.get("routes_catalog") or []
        )
        data = hybrid_svc.apply_chronology(data, trips)
    data = _preserve_session_flags(session, data)
    return save_progress(db, session, data=data, add_time_sec=add_time_sec)


def dismiss_warning(db: Session, session: CountingSession, text: str) -> None:
    """Прибирає закрите рахувальником системне повідомлення з data.warnings."""
    raw = (text or "").strip()
    if not raw:
        return
    data = load_data(session) or {}
    warnings = [w for w in (data.get("warnings") or []) if str(w).strip() != raw]
    if warnings == (data.get("warnings") or []):
        return
    data["warnings"] = warnings
    save_progress(db, session, data=data)


def sync_manual_routes(
    db: Session, routes_db: Session, session: CountingSession, car
) -> list[str]:
    """Звіряє маршрути ручної хронології з all_car_routes при відкритті панелі.

    Хронологія зберігається; змінений знімок маршрутів записується одразу.
    -> повідомлення для рахувальника (порожньо — нічого не змінилось).
    """
    data = load_data(session)
    if not manual_svc.is_manual(data):
        return []
    try:
        fresh = manual_svc.load_route_catalog(routes_db, car.imei)
    except Exception as exc:
        debug_log("sync_manual_routes: load failed", tag="intercity",
                  data={"imei": car.imei, "error": str(exc)})
        return []
    diff = manual_svc.sync_route_catalog(data, fresh)
    if not diff["changed"]:
        return []
    data = manual_svc.apply_chronology(
        data, manual_svc.sanitize_chronology(data.get("chronology") or [])
    )
    save_progress(db, session, data=data)
    notices = []
    if diff["added"]:
        notices.append("Додано маршрути: " + ", ".join(diff["added"]))
    if diff["removed"]:
        notices.append("Прибрано відв'язані маршрути: " + ", ".join(diff["removed"]))
    if diff["unbound"]:
        notices.append("Відв'язано від машини, але є ходки — змініть їм маршрут: "
                       + ", ".join(diff["unbound"]))
    return notices


def intercity_unfilled(data: dict | None) -> list[str]:
    """seg_key відрізків без count. Порожній список — усе заповнено."""
    segs = (data or {}).get("segments") or []
    return [s.get("seg_key") or "" for s in segs if s.get("count") is None]


def intercity_counts_exceed_max(counts: dict | None, max_people: int) -> bool:
    if not counts or max_people < 0:
        return False
    for raw in counts.values():
        n = _parse_city_total(raw)
        if n is not None and n > max_people:
            return True
    return False


def save_final_stop_fields(
    db: Session,
    session: CountingSession,
    *,
    counts=_MISSING,
    add_time_sec: int = 0,
) -> CountingSession:
    """Автосейв / фінальне збереження final_stop: entered/exited по seg_key."""
    data = load_data(session) or {}
    if counts is not _MISSING and isinstance(counts, dict):
        by_key = {s.get("seg_key"): s for s in data.get("segments") or []}
        for key, raw in counts.items():
            seg = by_key.get(str(key)) or by_key.get(key)
            if seg is None or not isinstance(raw, dict):
                continue
            seg["entered"] = _parse_city_total(raw.get("entered"))
            seg["exited"] = _parse_city_total(raw.get("exited"))
    data = _preserve_session_flags(session, data)
    return save_progress(db, session, data=data, add_time_sec=add_time_sec)


def final_stop_unfilled(data: dict | None) -> list[str]:
    segs = (data or {}).get("segments") or []
    out: list[str] = []
    for s in segs:
        if s.get("entered") is None or s.get("exited") is None:
            out.append(s.get("seg_key") or "")
    return out


def final_stop_filled_count(data: dict | None) -> int:
    segs = (data or {}).get("segments") or []
    return sum(
        1 for s in segs
        if s.get("entered") is not None and s.get("exited") is not None
    )


def save_progress(
    db: Session,
    session: CountingSession,
    *,
    data: dict | None = None,
    add_time_sec: int = 0,
) -> CountingSession:
    if data is not None:
        data = _preserve_session_flags(session, data)
        session.data = _dump(data)
    if add_time_sec:
        session.time_spent_sec = int(session.time_spent_sec or 0) + int(add_time_sec)
    db.commit()
    db.refresh(session)
    return session


def set_status(db: Session, session: CountingSession, status: str) -> CountingSession:
    if status not in ("in_progress", "ready", "skipped"):
        raise ValueError(f"invalid status: {status!r}")
    session.status = status
    db.commit()
    db.refresh(session)
    return session


def _copy_old_meta(old: dict, new: dict) -> None:
    """Переносит служебную мету, не затирая отпечаток нового трека."""
    old_meta = old.get("meta") or {}
    if not old_meta:
        return
    meta = new.setdefault("meta", {})
    fresh_fp = meta.get("track_fp")
    for key, value in old_meta.items():
        if key in ("track_fp", "rebuild_count"):
            continue
        meta[key] = value
    if fresh_fp is not None:
        meta["track_fp"] = fresh_fp


def _remember_sync(new: dict, stats: dict) -> None:
    new["_sync_stats"] = {
        "kept": int(stats.get("kept") or 0),
        "dropped": int(stats.get("dropped") or 0),
        "warnings": list(stats.get("warnings") or []),
    }


def _merge_counts(old: dict | None, new: dict) -> dict:
    """Переносит введённые числа из старой data в новую.

    Совпадение ищется по паре остановок и времени интервала, не только по
    seg_key: ночные точки часто меняют порядковый номер и время в ключе.
    """
    if not old:
        return new

    _copy_old_meta(old, new)

    if old.get("counter_choice"):
        new["counter_choice"] = True

    if hybrid_svc.is_hybrid(new):
        _remember_sync(new, hybrid_svc.transfer_segment_values(
            old.get("auto_segments"), new.get("auto_segments"), ("count",),
        ))
        return hybrid_svc.merge_rebuild(old, new, _SEG_TIME_TOL)

    if manual_svc.is_manual(new):
        # Хронологію будує рахувальник — пересбор лише оновлює трек і маршрути.
        chronology = old.get("chronology") if manual_svc.is_manual(old) else None
        return manual_svc.apply_chronology(
            new, manual_svc.sanitize_chronology(chronology or [])
        )

    if new.get("kind") == "city":
        old_val = (old.get("result") or {}).get("in_salon_total")
        new.setdefault("result", {})["in_salon_total"] = old_val
        return new

    if new.get("kind") == FINAL_STOP_KIND:
        _remember_sync(new, hybrid_svc.transfer_segment_values(
            old.get("segments"), new.get("segments"), ("entered", "exited"),
        ))
        return new

    _remember_sync(new, hybrid_svc.transfer_segment_values(
        old.get("segments"), new.get("segments"), ("count",),
    ))
    return new


def _take_sync_stats(merged: dict) -> dict:
    stats = merged.pop("_sync_stats", None) or {}
    return {
        "kept": int(stats.get("kept") or 0),
        "dropped": int(stats.get("dropped") or 0),
        "warnings": list(stats.get("warnings") or []),
    }


def _unfilled_segments(data: dict) -> int:
    if (data or {}).get("kind") == FINAL_STOP_KIND:
        return len(final_stop_unfilled(data))
    return sum(1 for seg in (data or {}).get("segments") or [] if seg.get("count") is None)


def _track_sync_summary(stats: dict, unfilled: int) -> str:
    text = f"Трек за день оновився. Збережено відрізків: {stats.get('kept', 0)}."
    if unfilled:
        text += f" Незаповнених: {unfilled}."
    dropped = stats.get("dropped") or 0
    if dropped:
        text += f" Не перенесено: {dropped}."
    return text


def _apply_sync_warnings(merged: dict, stats: dict, *, announce: bool) -> None:
    head: list[str] = []
    if announce:
        head.append(_track_sync_summary(stats, _unfilled_segments(merged)))
    head.extend(stats.get("warnings") or [])
    if not head:
        return
    merged["warnings"] = head + list(merged.get("warnings") or [])


def _prepare_rebuild(
    db: Session,
    gps_db: Session,
    routes_db: Session,
    session: CountingSession,
    car,
    route_kind: str | None = None,
    *,
    announce: bool = False,
) -> tuple[dict, str]:
    """Собирает новую data и переносит числа. Сессию не записывает."""
    old = load_data(session)
    if session.kind == FINAL_STOP_KIND:
        prev_kind = FINAL_STOP_KIND
        build_kind = FINAL_STOP_KIND
    else:
        prev_kind = (
            session.kind if session.kind in WHOLE_DAY_KINDS
            else _default_kind_for_car(car)
        )
        build_kind = _resolve_kind(car, route_kind) if route_kind is not None else prev_kind
    kind_changed = build_kind != prev_kind

    # Режим міжміста (авто / ручна хронологія / гібрид) фіксується в сесії: скидання його
    # не змінює, навіть якщо в машини вже інша оптимізація. Новий режим — «Перезібрати».
    build_mode = None
    if build_kind == "intercity" and not kind_changed and old:
        build_mode = old.get("mode") or manual_svc.MODE_AUTO

    new = counting_build_service.build_data(
        db, gps_db, routes_db, car, session.count_day,
        kind=build_kind, mode=build_mode,
        route_overrides=(old or {}).get("route_overrides") if build_mode else None,
    )
    # Переносимо введені числа лише коли тип не змінився — інакше структура несумісна.
    merged = new if kind_changed else _merge_counts(old, new)
    stats = _take_sync_stats(merged)
    merged = _preserve_counter_choice(session, merged)
    merged = _preserve_comment(session, merged)
    if build_kind != FINAL_STOP_KIND:
        merged = _apply_route_kind_choice(merged, car, build_kind)
    prev = (old or {}).get("meta", {}).get("rebuild_count", 0)
    merged.setdefault("meta", {})["rebuild_count"] = prev + 1
    _apply_sync_warnings(merged, stats, announce=announce)
    return merged, build_kind


def _store_rebuilt(
    db: Session, session: CountingSession, merged: dict, build_kind: str,
) -> CountingSession:
    session.data = _dump(merged)
    session.kind = build_kind
    session.status = "in_progress"
    db.commit()
    db.refresh(session)
    return session


def reset_session(
    db: Session,
    gps_db: Session,
    routes_db: Session,
    session: CountingSession,
    car,
    route_kind: str | None = None,
) -> CountingSession:
    """Пересобирает data, сохраняя уже введённые count на тех же временных отрезках.

    route_kind (для авто з route_kind_chose) — новий тип підрахунку. Якщо він
    відрізняється від поточного, вже введені числа не переносяться (структура data
    інша: місто ↔ міжмісто).
    """
    merged, build_kind = _prepare_rebuild(
        db, gps_db, routes_db, session, car, route_kind,
    )
    return _store_rebuilt(db, session, merged, build_kind)


def set_route_override(
    db: Session,
    gps_db: Session,
    routes_db: Session,
    session: CountingSession,
    car,
    *,
    start_utc: int,
    end_utc: int,
    route_id: int | None,
) -> CountingSession:
    """Маршрут ходки гібриду на [start_utc, end_utc], вибраний рахувальником.

    route_id=None — повернути автоматичне визначення. Перекриті інтервали
    замінюються. Блоки будуються з треку, тож day пересобирається з переносом чисел.
    """
    data = load_data(session) or {}
    overrides = [
        o for o in data.get("route_overrides") or []
        if o.get("end_utc", 0) < start_utc or o.get("start_utc", 0) > end_utc
    ]
    if route_id is not None:
        overrides.append({"route_id": int(route_id), "start_utc": int(start_utc), "end_utc": int(end_utc)})
    data["route_overrides"] = hybrid_svc.sanitize_route_overrides(overrides)
    save_progress(db, session, data=data)
    merged, build_kind = _prepare_rebuild(db, gps_db, routes_db, session, car)
    debug_log(
        "set_route_override",
        tag="intercity",
        data={"session_id": session.id, "route_overrides": merged.get("route_overrides")},
    )
    return _store_rebuilt(db, session, merged, build_kind)


def _track_window(data: dict, car, day: date) -> tuple[int, int]:
    window = data.get("window") or {}
    if window.get("start_utc") is not None and window.get("end_utc") is not None:
        return int(window["start_utc"]), int(window["end_utc"])
    return counting_build_service._window_unix(car, day)


def _legacy_track_same(data: dict, fp: dict) -> bool:
    """Сессия без отпечатка: то же число точек и тот же конец трека — GPS не менялся."""
    points = (data.get("track") or {}).get("points")
    if points is None:
        return False
    try:
        if int(points) != int(fp.get("n") or 0):
            return False
    except (TypeError, ValueError):
        return False
    end = data.get("track_end_utc")
    if end is not None and fp.get("t1") is not None:
        try:
            if int(end) != int(fp["t1"]):
                return False
        except (TypeError, ValueError):
            return False
    return True


def _refresh_manual_track(
    db: Session,
    session: CountingSession,
    data: dict,
    track: dict,
    source: str | None,
    fp: dict,
) -> None:
    """Ручная хронология принадлежит оператору: обновляется только пробег трека."""
    distance = track_service.track_distance_km(track)
    data["distance_km"] = distance
    prev = data.get("track") if isinstance(data.get("track"), dict) else {}
    data["track"] = {
        **prev,
        "points": len(track.get("lat") or []),
        "distance_km": distance,
        "source": f"gps.{source}" if source else prev.get("source"),
    }
    data.setdefault("meta", {})["track_fp"] = fp
    notice = (
        f"Трек за день оновився (пробіг {distance:g} км). "
        "Уже позначені ходки не змінювались."
    )
    warnings = [
        w for w in (data.get("warnings") or [])
        if not str(w).startswith("Трек за день оновився")
    ]
    data["warnings"] = [notice, *warnings]
    save_progress(db, session, data=data)


def refresh_session_if_track_changed(
    db: Session,
    gps_db: Session,
    routes_db: Session,
    session: CountingSession,
    car,
) -> None:
    """Если GPS за день подсчёта изменился — пересобрать сессию, сохранив числа.

    Город не трогает: там одно число на день. Пустой ответ GPS при уже
    сохранённом треке не затирает сессию (обрыв связи, а не правка координат).
    """
    if session.status != "in_progress":
        return
    data = load_data(session) or {}
    kind = data.get("kind") or session.kind
    if kind == "city" or not getattr(car, "imei", None):
        return
    try:
        start, end = _track_window(data, car, session.count_day)
        track, source = track_service.get_day_track(gps_db, car.imei, start, end)
        fp = track_service.track_fingerprint(track)
    except Exception as exc:  # noqa: BLE001
        debug_log(
            "track refresh: fingerprint failed",
            tag="intercity",
            data={"car_id": getattr(car, "id", None), "error": str(exc)},
        )
        return

    stored = (data.get("meta") or {}).get("track_fp")
    if stored == fp:
        return

    stored_points = (data.get("track") or {}).get("points") or 0
    try:
        had_points = int(stored_points) > 0
    except (TypeError, ValueError):
        had_points = False
    if fp.get("n") == 0 and had_points:
        debug_log(
            "track refresh skipped: empty track",
            tag="intercity",
            data={"car_id": car.id, "stored_points": stored_points},
        )
        return

    if stored is None and _legacy_track_same(data, fp):
        data.setdefault("meta", {})["track_fp"] = fp
        save_progress(db, session, data=data)
        return

    if manual_svc.is_manual(data):
        _refresh_manual_track(db, session, data, track, source, fp)
        return

    try:
        merged, build_kind = _prepare_rebuild(
            db, gps_db, routes_db, session, car, announce=True,
        )
        _store_rebuilt(db, session, merged, build_kind)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        debug_log(
            "track refresh: rebuild failed",
            tag="intercity",
            data={"car_id": car.id, "error": str(exc)},
        )
