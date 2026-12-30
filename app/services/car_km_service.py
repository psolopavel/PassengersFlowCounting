"""Пробіг машини за вікно графіка для панелі рахувальника.

Рахуємо haversine по сирому GPS-треку в тому ж вікні, що й збірка підрахунку.
Поки вікно не закінчилось — щоразу з трекера. Після кінця вікна пишемо
в `car_daily_km` і далі віддаємо кеш: оператору потрібна оцінка «їздила / ні»,
а не ідеальна цифра після пізньої досилки точок.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.car import Car
from app.models.car_daily_km import CarDailyKm
from app.services.car_service import parse_schedule_to_local
from app.services import track_service
from app.utils.debug_log import debug_exc
from app.utils.local_tz import combine_local, local_today, parse_hhmm


def schedule_window_unix(car: Car, day: date) -> tuple[int, int]:
    """Вікно робочого дня в unix (UTC): місцеві години графіка, з overnight."""
    start_s, end_s = parse_schedule_to_local(car.schedule)
    start_dt = combine_local(day, parse_hhmm(start_s))
    end_dt = combine_local(day, parse_hhmm(end_s))
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    return int(start_dt.timestamp()), int(end_dt.timestamp())


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _cache_usable(row: CarDailyKm | None, window_start: int, window_end: int, now_unix: int) -> bool:
    # Пишемо кеш лише після кінця вікна, тож наявний рядок уже «заморожений».
    if row is None or now_unix < window_end:
        return False
    return int(row.window_start) == window_start and int(row.window_end) == window_end


def _measure_km(gps_db: Session, car: Car, window_start: int, window_end: int) -> float | None:
    """None — немає трекера або збій gps. 0.0 — трек порожній."""
    if not car.imei:
        return None
    try:
        track, source = track_service.get_day_track(
            gps_db, car.imei, window_start, window_end
        )
    except Exception as exc:  # noqa: BLE001
        gps_db.rollback()
        debug_exc(f"panel km failed car_id={car.id}", tag="panel", exc=exc)
        return None
    if source is None:
        return None
    return track_service.track_distance_km(track)


def _store_km(
    db: Session,
    car_id: int,
    day: date,
    km: float,
    window_start: int,
    window_end: int,
    computed_at: datetime,
) -> None:
    row = db.get(CarDailyKm, (car_id, day))
    if row is None:
        db.add(CarDailyKm(
            car_id=car_id,
            count_day=day,
            km=km,
            window_start=window_start,
            window_end=window_end,
            computed_at=computed_at,
        ))
        return
    row.km = km
    row.window_start = window_start
    row.window_end = window_end
    row.computed_at = computed_at


def km_for_cars(
    db: Session,
    gps_db: Session,
    cars: list[Car],
    day: date,
    *,
    now_utc: datetime | None = None,
) -> dict[int, float | None]:
    """car_id -> км за вікно графіка, або None якщо порахувати не можна."""
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    result: dict[int, float | None] = {}
    if not cars:
        return result
    if day > local_today(now_utc):
        return {int(car.id): None for car in cars}

    now_unix = int(now_utc.timestamp())
    car_ids = [int(car.id) for car in cars]
    cached: dict[int, CarDailyKm] = {}
    cache_ok = True
    try:
        cached = {
            int(row.car_id): row
            for row in db.execute(
                select(CarDailyKm).where(
                    CarDailyKm.car_id.in_(car_ids),
                    CarDailyKm.count_day == day,
                )
            ).scalars()
        }
    except Exception as exc:  # noqa: BLE001 — таблиці ще може не бути до міграції
        db.rollback()
        debug_exc("panel km cache read failed", tag="panel", exc=exc)
        cache_ok = False

    dirty = False
    computed_at = _utcnow_naive()
    for car in cars:
        car_id = int(car.id)
        window_start, window_end = schedule_window_unix(car, day)
        row = cached.get(car_id)
        if _cache_usable(row, window_start, window_end, now_unix):
            result[car_id] = float(row.km)
            continue

        km = _measure_km(gps_db, car, window_start, window_end)
        result[car_id] = km
        if km is None or now_unix < window_end or not cache_ok:
            continue
        _store_km(db, car_id, day, km, window_start, window_end, computed_at)
        dirty = True

    if dirty:
        try:
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            debug_exc("panel km cache write failed", tag="panel", exc=exc)
    return result
