"""Підготовка гібриду: підготовщик розмічає день за рахувальника, той лише рахує людей.

Ролі (counters):
  * can_prepare_hybrid — підготовщик: обирає рахувальника з count_after_check
    і працює в його сесіях гібриду (counter_id сесії лишається власником
    розкладу). Інші сесії (місто, авто, ручна хронологія) йому закриті;
  * count_after_check  — рахувальник відкриває день гібриду лише після
    розблокування підготовщиком. Обидва прапорці разом неможливі.

Стан дня гібриду (counting_sessions):
  * unlocked_at IS NULL — день у підготовщика: він розмічає маршрути й ходки
    і може сам дорахувати день («Зберегти»);
  * unlocked_at задано  — «Розблокувати»: структура дня зафіксована, трек більше
    не пересобирається, рахувальник вводить лише кількість людей;
  * count_started_at    — рахувальник уже змінив числа: заблокувати день
    назад підготовщик більше не може.

«Перерахувати» на розблокованому дні:
  * рахувальник — завершений день знову в роботі, розмітка не змінюється;
  * підготовщик — пересбор з треку зі збереженням чисел, день повертається
    йому (не розблоковано). «Перезібрати» — нова сесія з нуля.

Час підготовщика йде в prep_time_sec, а не в time_spent_sec власника сесії.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.models import CountingSession, User
from app.services import car_service
from app.services import counting_session_service as css
from app.services import hybrid_counting_service as hybrid_svc
from app.utils.local_tz import unix_to_local

UNLOCKED_LABEL = "розблоковано"
LOCKED_LABEL = "не розблоковано"
COUNTING_LABEL = "розблоковано · рахується"
WAITING_LABEL = "очікує підготовки"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── ролі ─────────────────────────────────────────────────────────────

def is_prep_target(user: User | None) -> bool:
    """За кого підготовщик може працювати: лише рахувальник з count_after_check."""
    return user is not None and user.counts_after_check


def list_prep_targets(db: Session) -> list[User]:
    users = db.execute(
        select(User)
        .where(User.role == "counter")
        .options(joinedload(User.counter))
        .order_by(User.name, User.id)
    ).scalars()
    return [u for u in users if is_prep_target(u)]


# ── стан дня ─────────────────────────────────────────────────────────

def is_hybrid_car(car, route_kind: str | None = None) -> bool:
    """Чи збереться день цієї машини гібридом (ще до створення сесії)."""
    if car is None:
        return False
    if car_service.count_optimization(car) != car_service.OPTIMIZATION_HYBRID:
        return False
    return css._resolve_kind(car, route_kind) == "intercity"


def is_hybrid_data(data: dict | None) -> bool:
    return hybrid_svc.is_hybrid(data)


def is_unlocked(session: CountingSession | None) -> bool:
    return session is not None and session.unlocked_at is not None


def count_started(session: CountingSession | None) -> bool:
    return session is not None and session.count_started_at is not None


def can_relock(session: CountingSession | None) -> bool:
    return (
        is_unlocked(session)
        and not count_started(session)
        and session.status == "in_progress"
    )


def state_label_for(unlocked: bool, started: bool) -> str:
    if started:
        return COUNTING_LABEL
    if unlocked:
        return UNLOCKED_LABEL
    return LOCKED_LABEL


# ── дії ──────────────────────────────────────────────────────────────

def add_prep_time(db: Session, session: CountingSession, user: User, sec: int) -> None:
    session.prepared_by = int(user.id)
    if sec > 0:
        session.prep_time_sec = int(session.prep_time_sec or 0) + int(sec)
    db.commit()


def structure_errors(data: dict | None, max_people: int) -> list[dict]:
    """Помилки розмітки, без яких рахувальник не зможе завершити день.

    Незаповнені й завеликі кількості людей сюди не входять (у них є seg_key):
    їх і має ввести рахувальник.
    """
    return [e for e in hybrid_svc.validate_for_ready(data, max_people) if not e.get("seg_key")]


def unlock(db: Session, session: CountingSession, user: User) -> None:
    session.unlocked_at = _now()
    session.prepared_by = int(user.id)
    db.commit()


def lock(db: Session, session: CountingSession) -> None:
    session.unlocked_at = None
    db.commit()


def return_to_prep(db: Session, session: CountingSession) -> None:
    """Після «Перерахувати» підготовщиком: день знову в нього на розмітці.

    Введені числа лишаються в data; після нового розблокування рахувальник
    продовжить з ними.
    """
    session.unlocked_at = None
    session.count_started_at = None
    session.counted_by = None
    db.commit()


def mark_counted_by(db: Session, session: CountingSession, user: User | None) -> None:
    """user=None — день дорахував сам власник сесії."""
    session.counted_by = int(user.id) if user is not None else None
    db.commit()


def counts_fingerprint(data: dict | None) -> dict:
    """Лише введені кількості людей — щоб помітити, що рахувальник почав рахувати."""
    data = data or {}
    autos = {s.get("seg_key"): s.get("count") for s in data.get("auto_segments") or []}
    marks = {
        m.get("uid"): m.get("count_after")
        for t in data.get("chronology") or []
        for m in t.get("marks") or []
    }
    return {"auto": autos, "marks": marks}


def mark_count_started(db: Session, session: CountingSession) -> None:
    if session.count_started_at is None:
        session.count_started_at = _now()
        db.commit()


def counts_only_chronology(stored: list | None, incoming) -> list:
    """Ходки — як збережено; з браузера беруться лише count_after відміток.

    Так рахувальник після розблокування не змінить розмітку навіть
    підробленим запитом.
    """
    counts: dict[str, object] = {}
    for trip in incoming if isinstance(incoming, list) else []:
        if not isinstance(trip, dict):
            continue
        for mark in trip.get("marks") or []:
            if isinstance(mark, dict) and mark.get("uid") is not None:
                counts[str(mark["uid"])] = mark.get("count_after")
    out = copy.deepcopy(stored or [])
    for trip in out:
        for mark in trip.get("marks") or []:
            uid = str(mark.get("uid"))
            if uid in counts:
                mark["count_after"] = counts[uid]
    return out


def tracker_warning(data: dict | None, last_seen: int | None) -> str | None:
    """Попередження перед «Розблокувати»: трекер ще не виходив на зв'язок після кінця дня.

    Тоді трек ще може догрузитися, а після розблокування його вже не підхопить
    ніхто, крім менеджера («Скинути»).
    """
    window = (data or {}).get("window") or {}
    end_utc = window.get("end_utc")
    if end_utc is None:
        return None
    if last_seen is None:
        return ("Немає даних, коли трекер востаннє виходив на зв'язок — "
                "трек за день ще може догрузитися.")
    if int(last_seen) > int(end_utc):
        return None
    seen = unix_to_local(int(last_seen)).strftime("%d.%m.%Y %H:%M")
    return (f"Трекер востаннє виходив на зв'язок {seen} — ще до кінця робочого дня. "
            "Трек за день ще може догрузитися, а після розблокування він уже не оновиться.")
