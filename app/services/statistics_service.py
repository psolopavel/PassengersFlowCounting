"""Статистика підрахунків для менеджера (сторінка /admin/statistics).

Дані беруться з колонок `counting_sessions`; з JSON `data` читається лише `comment`
(нотатка рахувальника; для пропущених — причина пропуску),
з приєднанням `cars` / `users` для назв та фото. Два виміри:

  * by_counter (за замовчуванням) — обираємо рахувальника, у списку машини;
  * by_car — обираємо машину, у списку оператори (ім'я + фото).

Домовленості (узгоджено з користувачем):
  * «коли мав відбутися» = дедлайн = count_day + 1 день;
  * «коли відбувся» = updated_at (наближення, окремого поля немає);
  * над списком — зведення (ready / skipped / in_progress, сума часу, прострочено).

Підготовка гібриду (hybrid_prep_service): день, який підготовщик дорахував сам
(counted_by), зараховується йому, а не власнику сесії — одним рядком підрахунку.
Підготовлені для інших дні входять у список окремими рядками типу
«розблокування» зі статусом розблоковано / не розблоковано / пропущено
і часом prep_time_sec. Пропущений підготовщиком день показує причину з data.comment.
Цей час у суму «Витрачено часу» не входить — лише в зведення підготовки.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.models import Car, CountingSession, User
from app.services.counting_session_service import comment_from_data
from app.utils.local_tz import LOCAL_TZ, local_today

DIMENSIONS = ("counter", "car")
DIMENSION_LABELS = {"counter": "За рахувальником", "car": "За машиною"}

PREP_KIND = "unlock"
PREP_STATUS_UNLOCKED = "unlocked"
PREP_STATUS_LOCKED = "locked"

KIND_LABELS = {
    "city": "Місто",
    "intercity": "Міжмісто",
    "final_stop": "Кінцеві зупинки",
    PREP_KIND: "розблокування",
}
STATUS_LABELS = {
    "in_progress": "в процесі",
    "ready": "підраховано",
    "skipped": "пропущено",
    PREP_STATUS_UNLOCKED: "розблоковано",
    PREP_STATUS_LOCKED: "не розблоковано",
}
_DONE_STATUSES = frozenset({"ready", "skipped"})


# ── списки сутностей для вибору ───────────────────────────────────────

def list_counters(db: Session) -> list[User]:
    return list(
        db.execute(
            select(User)
            .where(User.role == "counter")
            .order_by(User.name, User.id)
        ).scalars()
    )


def list_cars(db: Session) -> list[Car]:
    return list(
        db.execute(
            select(Car).order_by(Car.name, Car.imei)
        ).scalars()
    )


# ── допоміжні ─────────────────────────────────────────────────────────

def _to_local(dt: datetime | None) -> datetime | None:
    """Привести UTC-datetime із БД до локального часу (Europe/Kyiv)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ).replace(tzinfo=None)


def _deadline(count_day: date) -> date:
    return count_day + timedelta(days=1)


def monday_of_week(day: date) -> date:
    return day - timedelta(days=day.weekday())


def default_date_range(today: date) -> tuple[date, date]:
    """Понеділок поточного тижня — сьогодні."""
    return monday_of_week(today), today


def preset_date_range(preset: str, today: date) -> tuple[date, date] | None:
    if preset == "week":
        return monday_of_week(today), today
    if preset == "2weeks":
        return monday_of_week(today) - timedelta(days=7), today
    if preset == "month":
        return today.replace(day=1), today
    return None


def _parse_session_data(raw) -> dict:
    if not raw:
        return {}
    try:
        return json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}


def _session_kind_key(session: CountingSession) -> str:
    """Ключ для фільтра «Тип» у таблиці статистики."""
    count_type = getattr(session, "count_type", None) or "full_day"
    if count_type == "finish_stops" or session.kind == "final_stop":
        return "final_stop"
    return session.kind or "city"


def _session_kind_label(session: CountingSession) -> str:
    return KIND_LABELS.get(_session_kind_key(session), session.kind or "—")


def _credited_id(session: CountingSession) -> int | None:
    """Кому зараховано підрахунок: підготовщику, якщо дорахував він, інакше власнику."""
    return session.counted_by or session.counter_id


def _session_time(session: CountingSession) -> int:
    own = int(session.time_spent_sec or 0)
    if session.counted_by is not None:
        own += int(session.prep_time_sec or 0)
    return own


# ── основна вибірка ───────────────────────────────────────────────────

def analyze(
    db: Session,
    *,
    dimension: str,
    entity_id: int,
    from_day: date,
    to_day: date,
) -> dict:
    """Повертає рядки статистики + зведення за діапазон [from_day, to_day].

    dimension:
      * "counter" — entity_id = users.id рахувальника, у рядках дані машин;
      * "car"     — entity_id = cars.id машини, у рядках дані операторів.
    """
    if dimension not in DIMENSIONS:
        dimension = "counter"

    stmt = (
        select(CountingSession)
        .where(
            CountingSession.count_day >= from_day,
            CountingSession.count_day <= to_day,
        )
        .order_by(CountingSession.count_day.desc(), CountingSession.id.desc())
    )
    if dimension == "counter":
        stmt = stmt.where(or_(
            and_(CountingSession.counter_id == entity_id, CountingSession.counted_by.is_(None)),
            CountingSession.counted_by == entity_id,
        ))
    else:
        stmt = stmt.where(CountingSession.car_id == entity_id)

    sessions = list(db.execute(stmt).scalars())

    # Довантажуємо пов'язані сутності одним запитом.
    if dimension == "counter":
        related_ids = {s.car_id for s in sessions}
        related = {
            c.id: c
            for c in db.execute(
                select(Car).where(Car.id.in_(related_ids))
            ).scalars()
        } if related_ids else {}
    else:
        related_ids = {_credited_id(s) for s in sessions if _credited_id(s) is not None}
        related = {
            u.id: u
            for u in db.execute(
                select(User).where(User.id.in_(related_ids))
            ).scalars()
        } if related_ids else {}

    rows: list[dict] = []
    summary = {
        "total": 0,
        "ready": 0,
        "skipped": 0,
        "in_progress": 0,
        "overdue": 0,
        "time_spent_sec": 0,
        "prepared": 0,
        "prep_time_sec": 0,
    }

    for s in sessions:
        deadline = _deadline(s.count_day)
        done_at = _to_local(s.updated_at)
        overdue = _is_overdue(s.status, done_at, deadline)

        row = {
            "session_id": s.id,
            "count_day": s.count_day,
            "deadline": deadline,
            "done_at": done_at,
            "time_spent_sec": _session_time(s),
            "status": s.status,
            "status_label": STATUS_LABELS.get(s.status, s.status),
            "kind": _session_kind_key(s),
            "kind_label": _session_kind_label(s),
            "count_type": getattr(s, "count_type", None) or "full_day",
            "overdue": overdue,
            "comment": comment_from_data(_parse_session_data(s.data)),
        }

        if dimension == "counter":
            car = related.get(s.car_id)
            row["entity"] = {
                "id": s.car_id,
                "title": (car.name or car.imei) if car else f"#{s.car_id}",
                "subtitle": car.imei if car else "",
                "photo_url": None,
            }
        elif _credited_id(s) is None:
            row["entity"] = {
                "id": None,
                "title": "Видалений рахувальник",
                "subtitle": "",
                "photo_url": None,
            }
        else:
            op_id = _credited_id(s)
            op = related.get(op_id)
            row["entity"] = {
                "id": op_id,
                "title": (op.name or op.email) if op else f"#{op_id}",
                "subtitle": op.email if op else "",
                "photo_url": op.photo_url if op else None,
            }

        rows.append(row)

        summary["total"] += 1
        summary["time_spent_sec"] += row["time_spent_sec"]
        if s.status in summary:
            summary[s.status] += 1
        if overdue:
            summary["overdue"] += 1

    if dimension == "counter":
        prep_rows, prepared, prep_time_sec = _prep_rows(
            db, entity_id=entity_id, from_day=from_day, to_day=to_day,
        )
        rows.extend(prep_rows)
        rows.sort(key=lambda r: (r["count_day"], r["session_id"]), reverse=True)
        summary["prepared"] = prepared
        summary["prep_time_sec"] = prep_time_sec

    return {"rows": rows, "summary": summary}


def _prep_rows(
    db: Session,
    *,
    entity_id: int,
    from_day: date,
    to_day: date,
) -> tuple[list[dict], int, int]:
    """Рядки днів гібриду, які цей рахувальник готував для інших.

    День, який підготовщик дорахував сам (counted_by), сюди не входить:
    він уже є в списку як звичайний підрахунок.
    """
    sessions = list(
        db.execute(
            select(CountingSession).where(
                CountingSession.count_day >= from_day,
                CountingSession.count_day <= to_day,
                CountingSession.prepared_by == entity_id,
                CountingSession.counted_by.is_distinct_from(entity_id),
            )
        ).scalars()
    )
    if not sessions:
        return [], 0, 0

    car_ids = {s.car_id for s in sessions}
    cars = {
        c.id: c
        for c in db.execute(select(Car).where(Car.id.in_(car_ids))).scalars()
    }
    owner_ids = {s.counter_id for s in sessions if s.counter_id is not None}
    owners = {
        u.id: u
        for u in db.execute(select(User).where(User.id.in_(owner_ids))).scalars()
    } if owner_ids else {}

    rows: list[dict] = []
    prep_time_sec = 0
    today_local = local_today()
    for s in sessions:
        skipped = s.status == "skipped"
        unlocked = s.unlocked_at is not None
        deadline = _deadline(s.count_day)
        if skipped:
            # Пропуск підготовщика знімає unlocked_at, тому дивимось на status.
            done_at = _to_local(s.updated_at)
            overdue = False
            status = "skipped"
            comment = comment_from_data(_parse_session_data(s.data))
        else:
            done_at = _to_local(s.unlocked_at) if unlocked else None
            overdue = (not unlocked) and today_local > deadline
            status = PREP_STATUS_UNLOCKED if unlocked else PREP_STATUS_LOCKED
            comment = None
        car = cars.get(s.car_id)
        owner = owners.get(s.counter_id) if s.counter_id is not None else None
        owner_name = (
            (owner.name or owner.email) if owner is not None
            else "Видалений рахувальник"
        )
        car_title = (car.name or car.imei) if car else f"#{s.car_id}"
        car_imei = car.imei if car else ""
        subtitle = " · ".join(part for part in (car_imei, owner_name) if part)
        sec = int(s.prep_time_sec or 0)
        prep_time_sec += sec
        rows.append({
            "session_id": s.id,
            "count_day": s.count_day,
            "deadline": deadline,
            "done_at": done_at,
            "time_spent_sec": sec,
            "status": status,
            "status_label": STATUS_LABELS[status],
            "kind": PREP_KIND,
            "kind_label": KIND_LABELS[PREP_KIND],
            "count_type": getattr(s, "count_type", None) or "full_day",
            "overdue": overdue,
            "comment": comment,
            "entity": {
                "id": s.car_id,
                "title": car_title,
                "subtitle": subtitle,
                "photo_url": None,
            },
        })
    return rows, len(rows), prep_time_sec


def _is_overdue(status: str, done_at: datetime | None, deadline: date) -> bool:
    """Прострочено, якщо підрахунок завершено пізніше дедлайну,
    або ще не завершено (in_progress) і сьогодні вже після дедлайну."""
    if status == "ready":
        return done_at is not None and done_at.date() > deadline
    if status in _DONE_STATUSES:  # skipped
        return False
    # in_progress / інше
    today_local = local_today()
    return today_local > deadline


def get_entity(db: Session, dimension: str, entity_id: int):
    """Обрана сутність (для заголовка сторінки результатів)."""
    if dimension == "car":
        return db.get(Car, entity_id)
    return db.get(User, entity_id)
