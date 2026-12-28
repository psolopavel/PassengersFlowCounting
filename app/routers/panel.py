"""Панель рахувальника: список машин, які треба порахувати за обраний день.

Доступна рахувальникам (бачать себе) і менеджерам (обирають рахувальника
у випадаючому списку). Підготовщик гібриду теж обирає рахувальника, але
працює лише з його днями гібриду (hybrid_prep_service). Менеджер гібрид
за рахувальника з count_after_check не готує і не розблоковує.
"""

import json
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Body, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.status import HTTP_303_SEE_OTHER

from app.database import get_db, get_gps_db, get_routes_db
from app.models import Car, User
from app.security import require_panel_access
from app.services import car_km_service
from app.services import car_service as car_svc
from app.services import counting_build_service
from app.services import counting_session_service as css
from app.services import hybrid_counting_service as hybrid_svc
from app.services import hybrid_prep_service as prep_svc
from app.services import manual_chronology_service as manual_svc
from app.services import panel_service as svc
from app.services import route_check_service
from app.services import routes_viewer_service
from app.services import run_edit_service as run_edit_svc
from app.services import summary_service
from app.services.counting_session_service import count_type_for_panel
from app.services.schedule_service import normalize_type
from app.templating import flash, render
from app.utils.debug_log import debug_exc
from app.utils.local_tz import local_today

router = APIRouter(prefix="/panel")


def _parse_day(value: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _today_local() -> date:
    return local_today()


MODE_MANAGER = "manager"
MODE_SELF = "self"
MODE_PREP = "prep"

# Що можна робити з сесією (_session_rule).
RULE_EDIT = "edit"
RULE_COUNTS = "counts"  # лише кількість людей: розмітка гібриду зафіксована
RULE_VIEW = "view"
RULE_DENY = "deny"


class _Access:
    """Хто працює на сторінці і за кого: target_id — власник сесій (counter_id)."""

    def __init__(
        self, user: User, target_id: int, mode: str, owner: User | None = None,
    ) -> None:
        self.user = user
        self.target_id = target_id
        self.mode = mode
        self.owner = owner

    @property
    def is_prep(self) -> bool:
        return self.mode == MODE_PREP

    @property
    def manager_check(self) -> bool:
        """Менеджер за рахувальника, чий гібрид готує підготовщик."""
        return (
            self.mode == MODE_MANAGER
            and self.owner is not None
            and self.owner.counts_after_check
        )

    @property
    def acting_for_other(self) -> bool:
        return self.target_id != int(self.user.id)


def _parse_counter_id(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _access(db: Session, user: User, counter_id) -> _Access | None:
    """Рахувальник — за себе; менеджер — за будь-кого; підготовщик — за рахувальника
    з count_after_check. None — чужий counter_id, до якого доступу немає."""
    cid = _parse_counter_id(counter_id)
    if user.is_manager:
        target_id = cid or int(user.id)
        owner = user if target_id == int(user.id) else db.get(User, target_id)
        return _Access(user, target_id, MODE_MANAGER, owner)
    if cid and cid != int(user.id):
        if not user.is_hybrid_preparer or not prep_svc.is_prep_target(db.get(User, cid)):
            return None
        return _Access(user, cid, MODE_PREP)
    return _Access(user, int(user.id), MODE_SELF)


def _is_hybrid_day(car, session, data: dict | None, panel_type: str, route_kind: str | None) -> bool:
    if panel_type == "final_stops" or (session is not None and session.kind == css.FINAL_STOP_KIND):
        return False
    if data and data.get("kind"):
        return prep_svc.is_hybrid_data(data)
    return prep_svc.is_hybrid_car(car, route_kind or (data or {}).get("route_kind_choice"))


def _session_rule(
    acc: _Access, car, session, panel_type: str, route_kind: str | None = None,
) -> str:
    """Доступ до дня: session=None — сесії ще немає (route_kind — обраний тип).

    Менеджер за рахувальника з count_after_check не готує гібрид і не
    розблоковує день: до розблокування доступу до підрахунку немає,
    після — дорахунок чисел.
    """
    data = css.load_data(session) if session is not None else None
    hybrid = car is not None and _is_hybrid_day(car, session, data, panel_type, route_kind)
    if acc.mode == MODE_MANAGER:
        if acc.manager_check and hybrid:
            if session is None or not prep_svc.is_unlocked(session):
                if session is not None and session.status == "ready":
                    return RULE_VIEW
                return RULE_DENY
            if session.status == "ready":
                return RULE_VIEW
            return RULE_COUNTS
        return RULE_EDIT
    if acc.is_prep:
        if not hybrid:
            return RULE_DENY
        if session is not None and (session.status == "ready" or prep_svc.is_unlocked(session)):
            return RULE_VIEW
        return RULE_EDIT
    if not hybrid or not acc.user.counts_after_check:
        return RULE_EDIT
    if prep_svc.is_unlocked(session):
        return RULE_COUNTS
    if session is not None and session.status == "ready":
        return RULE_VIEW
    return RULE_DENY


def _can_rebuild(acc: _Access, rule: str, session=None) -> bool:
    """Пересбор дня («Перерахувати» з треку, «Перезібрати»).

    Підготовщику — у будь-якому дні гібриду, зокрема розблокованому й завершеному
    (для нього там RULE_VIEW). Менеджеру за рахувальника з count_after_check —
    лише після розблокування. Рахувальнику з RULE_COUNTS — ні: розмітка зафіксована.
    """
    if rule == RULE_EDIT or (acc.is_prep and rule == RULE_VIEW):
        return True
    return (
        acc.manager_check
        and prep_svc.is_unlocked(session)
        and rule in (RULE_VIEW, RULE_COUNTS)
    )


def _can_skip(acc: _Access, rule: str, session) -> bool:
    """«Пропустити». Підготовщику — і в розблокованому дні гібриду, поки той не завершено.

    Менеджеру за рахувальника з count_after_check — лише після розблокування.
    """
    if rule in (RULE_EDIT, RULE_COUNTS):
        return True
    return (
        acc.is_prep
        and rule == RULE_VIEW
        and session is not None
        and session.status == "in_progress"
    )


def _deny_message(acc: _Access | None) -> str:
    if acc is not None and acc.is_prep:
        return "Підготовщику доступні лише дні гібриду, які ще не розблоковано"
    if acc is not None and acc.manager_check:
        return "Цей день гібриду ще не розблоковано — його готує підготовщик"
    if acc is not None and acc.user.counts_after_check:
        return "Цей день гібриду ще готує підготовщик — підрахунок відкриється після розблокування"
    return "Немає доступу до цього підрахунку"


def _denied_json() -> JSONResponse:
    return JSONResponse({"ok": False, "error": "access_denied"}, status_code=403)


def _deny_redirect(request: Request, acc: _Access | None, ref_day: date, type_qs: str):
    flash(request, _deny_message(acc), "error")
    url = f"/panel/?day={ref_day.isoformat()}{type_qs}"
    if acc is not None:
        url += _counter_qs(acc)
    return RedirectResponse(url, status_code=HTTP_303_SEE_OTHER)


def _own_time(acc: _Access, body: dict) -> int:
    """add_time_sec у time_spent_sec власника; час підготовщика йде в prep_time_sec."""
    return 0 if acc.is_prep else int(body.get("add_time_sec") or 0)


def _track_prep_time(db: Session, acc: _Access, session, body: dict) -> None:
    if acc.is_prep:
        prep_svc.add_prep_time(db, session, acc.user, int(body.get("add_time_sec") or 0))


def _save_hybrid_body(db: Session, acc: _Access, rule: str, session, body: dict) -> None:
    """Автосейв / збереження гібриду з браузера.

    RULE_COUNTS: розмітка лишається збереженою, приймаються лише кількості людей;
    перша зміна чисел фіксує count_started_at (далі заблокувати день не можна).
    """
    counts, chronology = body.get("counts"), body.get("chronology")
    dismissals = body.get("dismissals") if isinstance(body.get("dismissals"), list) else None
    run_edits = body.get("run_edits") if isinstance(body.get("run_edits"), list) else None
    before = None
    if rule == RULE_COUNTS:
        data = css.load_data(session) or {}
        before = prep_svc.counts_fingerprint(data)
        chronology = prep_svc.counts_only_chronology(data.get("chronology"), chronology)
        dismissals = run_edits = None
    css.save_hybrid(
        db, session,
        counts=counts,
        chronology=chronology,
        dismissals=dismissals,
        run_edits=run_edits,
        add_time_sec=_own_time(acc, body),
    )
    _track_prep_time(db, acc, session, body)
    if before is not None and prep_svc.counts_fingerprint(css.load_data(session)) != before:
        prep_svc.mark_count_started(db, session)


def _parse_route_kind(value: str) -> str | None:
    value = (value or "").strip()
    return value if value in ("city", "intercity") else None


def _parse_panel_type(value: str) -> str:
    return normalize_type(value or "whole_day")


def _other_panel_type(panel_type: str) -> str:
    return "final_stops" if panel_type == "whole_day" else "whole_day"


def _panel_type_qs(panel_type: str) -> str:
    return f"&type={panel_type}" if panel_type != "whole_day" else ""


@router.get("/")
def cars_view(
    request: Request,
    day: str = "",
    type: str = "whole_day",
    # str, не int: «Мій розклад» раніше слав counter_id= (порожній рядок) і FastAPI
    # відповідав 422 ще до відкриття власного розкладу.
    counter_id: str | None = None,
    db: Session = Depends(get_db),
    gps_db: Session = Depends(get_gps_db),
    user: User = Depends(require_panel_access),
):
    today_local = _today_local()
    ref_day = _parse_day(day) or today_local
    counter_id = _parse_counter_id(counter_id)

    counters: list[User] = []
    viewer = svc.VIEWER_DEFAULT
    if user.is_manager:
        counters = svc.list_counters(db)
        target_id = counter_id
    elif user.is_hybrid_preparer:
        counters = prep_svc.list_prep_targets(db)
        target_id = int(user.id)
        if counter_id and int(counter_id) != int(user.id):
            if not any(int(c.id) == int(counter_id) for c in counters):
                flash(request, "Цей рахувальник недоступний для підготовки", "error")
                return RedirectResponse(f"/panel/?day={ref_day.isoformat()}", status_code=HTTP_303_SEE_OTHER)
            target_id = int(counter_id)
            viewer = svc.VIEWER_PREP
    else:
        target_id = int(user.id)
        if user.counts_after_check:
            viewer = svc.VIEWER_CHECK
    prep_view = viewer == svc.VIEWER_PREP

    # Гібрид буває лише в режимі «Цілий день».
    panel_type = "whole_day" if prep_view else _parse_panel_type(type)
    other_type = _other_panel_type(panel_type)
    type_qs = _panel_type_qs(panel_type)

    common = {
        "current_user": user,
        "active_page": "cars",
        "is_manager_view": user.is_manager,
        "can_pick_counter": user.is_manager or user.is_hybrid_preparer,
        "prep_view": prep_view,
        "counters": counters,
        "selected_counter_id": target_id,
        "ref_day": ref_day,
        "prev_day": ref_day - timedelta(days=1),
        "next_day": ref_day + timedelta(days=1),
        "today_local": today_local,
        "is_today": ref_day == today_local,
        "route_kind_labels": svc.ROUTE_KIND_LABELS,
        "panel_type": panel_type,
        "other_panel_type": other_type,
        "panel_mode_label": svc.PANEL_TYPE_LABELS.get(panel_type, ""),
        "other_mode_label": svc.PANEL_TYPE_LABELS.get(other_type, ""),
        "type_qs": type_qs,
    }

    # Менеджер ещё не выбрал рахувальника — показываем только селектор.
    if target_id is None:
        return render(
            request, "panel/cars.html",
            counter=None, view=None, other_pending_count=0,
            pending_days=[], flexible_weeks=[], **common,
        )

    selected = user if target_id == int(user.id) else db.get(User, target_id)
    if user.is_manager and selected is not None and selected.counts_after_check:
        viewer = svc.VIEWER_MANAGER_CHECK
    pending_days = svc.get_pending_days_summary(
        db, counter_id=target_id, schedule_type=panel_type, only_hybrid=prep_view,
    )
    flexible_weeks = svc.get_flexible_weeks_summary(
        db, counter_id=target_id, schedule_type=panel_type, only_hybrid=prep_view,
    )
    view = svc.get_panel_view(
        db, gps_db, counter_id=target_id, ref_day=ref_day,
        schedule_type=panel_type, viewer=viewer,
    )
    other_pending_count = 0
    if not prep_view:
        other_view = svc.get_panel_view(
            db, gps_db, counter_id=target_id, ref_day=ref_day,
            schedule_type=other_type, viewer=viewer,
        )
        other_pending_count = other_view["pending_count"]
    return render(
        request, "panel/cars.html",
        counter=selected, view=view, pending_days=pending_days,
        flexible_weeks=flexible_weeks,
        other_pending_count=other_pending_count,
        **common,
    )


def _cars_list_scope(
    db: Session, user: User, counter_id, panel_type_raw: str,
) -> tuple[int, str, str] | None:
    """Той самий відбір рахувальника / viewer / type, що й на сторінці списку машин.

    None — доступу немає або менеджер ще не обрав рахувальника.
    """
    cid = _parse_counter_id(counter_id)
    viewer = svc.VIEWER_DEFAULT
    if user.is_manager:
        if cid is None:
            return None
        target_id = cid
        selected = user if target_id == int(user.id) else db.get(User, target_id)
        if selected is None:
            return None
        if selected.counts_after_check:
            viewer = svc.VIEWER_MANAGER_CHECK
    elif user.is_hybrid_preparer:
        target_id = int(user.id)
        if cid and cid != int(user.id):
            if not any(int(c.id) == cid for c in prep_svc.list_prep_targets(db)):
                return None
            target_id = cid
            viewer = svc.VIEWER_PREP
    else:
        target_id = int(user.id)
        if user.counts_after_check:
            viewer = svc.VIEWER_CHECK

    panel_type = "whole_day" if viewer == svc.VIEWER_PREP else _parse_panel_type(panel_type_raw)
    return target_id, viewer, panel_type


@router.get("/km")
def cars_km(
    day: str = "",
    type: str = "whole_day",
    counter_id: str | None = None,
    db: Session = Depends(get_db),
    gps_db: Session = Depends(get_gps_db),
    user: User = Depends(require_panel_access),
):
    """Кілометраж машин поточного списку. Окремий запит після відмальовки таблиці."""
    ref_day = _parse_day(day) or _today_local()
    scope = _cars_list_scope(db, user, counter_id, type)
    if scope is None:
        if user.is_manager and _parse_counter_id(counter_id) is None:
            return JSONResponse({"ok": True, "km": {}})
        return _denied_json()

    target_id, viewer, panel_type = scope
    view = svc.get_panel_view(
        db, gps_db, counter_id=target_id, ref_day=ref_day,
        schedule_type=panel_type, viewer=viewer,
    )
    cars = [row["car"] for row in view["rows"]] + [row["car"] for row in view["flexible_rows"]]
    km_map = car_km_service.km_for_cars(db, gps_db, cars, ref_day)
    return JSONResponse({
        "ok": True,
        "km": {str(car_id): km for car_id, km in km_map.items()},
    })


def _counter_qs(acc: _Access) -> str:
    """Хвост &counter_id= для менеджера / підготовщика, який працює за рахувальника."""
    return f"&counter_id={acc.target_id}" if acc.acting_for_other else ""


def _count_qs(acc: _Access, panel_type: str) -> str:
    qs = _counter_qs(acc)
    if panel_type != "whole_day":
        qs += f"&type={panel_type}"
    return qs


def _prep_controls(db: Session, gps_db: Session, acc: _Access, car, session, data: dict) -> dict | None:
    """Кнопки «Розблокувати» / «Заблокувати» на сторінці гібриду.

    Лише підготовщику, який працює за рахувальника. Менеджер день не розблоковує.
    """
    if not acc.is_prep or session.status != "in_progress":
        return None
    unlocked = prep_svc.is_unlocked(session)
    started = prep_svc.count_started(session)
    warning = None
    if not unlocked:
        imei = svc._normalize_imei(car.imei) if car.imei else ""
        ls_map, _err, _found = svc._last_seen_map(gps_db, {imei} if imei else set())
        warning = prep_svc.tracker_warning(data, ls_map.get(imei))
    return {
        "unlocked": unlocked,
        "countStarted": started,
        "canRelock": prep_svc.can_relock(session),
        "stateLabel": prep_svc.state_label_for(unlocked, started),
        "unlockUrl": f"/panel/count/{car.id}/unlock",
        "lockUrl": f"/panel/count/{car.id}/lock",
        "trackerWarning": warning,
    }


def _hybrid_state(data: dict) -> dict:
    """Дані дня гібриду, які сторінка підрахунку може замінити без перезавантаження."""
    return {
        "routesCatalog": data.get("routes_catalog") or [],
        "autoBlocks": data.get("auto_blocks") or [],
        "autoSegments": data.get("auto_segments") or [],
        "windows": data.get("windows") or [],
        "chronology": data.get("chronology") or [],
        "blockDismissals": data.get("block_dismissals") or [],
        "runEdits": data.get("run_edits") or [],
        "routeOverrides": data.get("route_overrides") or [],
        "dataEndUtc": data.get("data_end_utc"),
        "trackStartUtc": data.get("track_start_utc"),
        "trackEndUtc": data.get("track_end_utc"),
    }


@router.get("/count/{car_id}")
def count_view(
    car_id: int,
    request: Request,
    day: str = "",
    type: str = "whole_day",
    counter_id: int | None = None,
    mode: str = "",
    db: Session = Depends(get_db),
    gps_db: Session = Depends(get_gps_db),
    routes_db: Session = Depends(get_routes_db),
    user: User = Depends(require_panel_access),
):
    """Платформа підрахунку: місто / міжмісто / final_stop — повний UI.

    mode=view — лише перегляд: поля вимкнені, без збереження й автосейву
    (не змінює ні чисел, ні статусу, ні time_spent_sec).

    Незавершена сесія (in_progress) при відкритті звіряє GPS за день. Якщо трек
    змінився, відрізки пересобираются, уже введені числа лишаються на тих самих
    часових інтервалах. Розблокований день гібриду не пересобирається.
    """
    car = db.get(Car, car_id)
    ref_day = _parse_day(day) or _today_local()
    panel_type = _parse_panel_type(type)
    count_type = count_type_for_panel(panel_type)
    acc = _access(db, user, counter_id)
    if acc is None:
        return _deny_redirect(request, None, ref_day, _panel_type_qs(panel_type))
    target_id = acc.target_id
    read_only = mode == "view"

    session = None
    data = None
    if car is not None:
        session = css.get_session(db, target_id, car_id, ref_day, count_type=count_type)
        data = css.load_data(session) if session else None
        rule = _session_rule(acc, car, session, panel_type)
        if rule == RULE_DENY:
            return _deny_redirect(request, acc, ref_day, _panel_type_qs(panel_type))
        if rule == RULE_VIEW:
            read_only = True
        structure_locked = read_only or rule == RULE_COUNTS

    if (
        car is not None
        and session is not None
        and data is not None
        and not read_only
        and session.status == "in_progress"
        and data.get("kind") != "city"
        and not prep_svc.is_unlocked(session)
    ):
        css.refresh_session_if_track_changed(
            db, gps_db, routes_db, session, car,
        )
        data = css.load_data(session)

    if car is not None and data is not None and data.get("kind") in (
        "city", "intercity", "final_stop"
    ):
        qs = _count_qs(acc, panel_type)
        panel_mode_label = svc.PANEL_TYPE_LABELS.get(panel_type, "")
        routes_viewer_href = (
            f"/panel/count/{car.id}/routes-viewer?day={ref_day.isoformat()}{qs}"
            if routes_viewer_service.is_enabled() else None
        )
        config = {
            "carId": car.id,
            "imei": car.imei,
            "dayIso": ref_day.isoformat(),
            "counterId": target_id if acc.acting_for_other else None,
            "panelType": panel_type,
            "cameras": car.cameras or [],
            "source": car.count_source,
            "sourcePriority": getattr(car, "source_priority", None) or "video",
            "window": data.get("window") or {},
            "status": session.status,
            "mediaUrl": f"/panel/count/{car.id}/media?day={ref_day.isoformat()}{qs}",
            "autosaveUrl": None if read_only else f"/panel/count/{car.id}/save",
            "readOnly": read_only,
        }
        if data.get("kind") == "city":
            total = (data.get("result") or {}).get("in_salon_total")
            config["total"] = total
            config["saveUrl"] = f"/panel/count/{car.id}/city-save"
            return render(
                request, "panel/count_city.html",
                current_user=user, car=car, ref_day=ref_day, session=session,
                total=total, counter_id=target_id,
                panel_mode_label=panel_mode_label,
                read_only=read_only,
                routes_viewer_href=routes_viewer_href,
                config_json=json.dumps(config, ensure_ascii=False),
                active_page="count",
            )

        if data.get("kind") == "intercity" and manual_svc.is_manual(data):
            route_notices: list[str] = []
            if not read_only and session.status == "in_progress":
                route_notices = css.sync_manual_routes(db, routes_db, session, car)
                if route_notices:
                    data = css.load_data(session)
            config["kind"] = "intercity"
            config["mode"] = manual_svc.MODE_MANUAL
            config["maxPeopleCountInCar"] = car_svc.max_people_for_car(car)
            config["saveUrl"] = f"/panel/count/{car.id}/intercity-save"
            config["routeCheckUrl"] = f"/panel/count/{car.id}/route-check"
            config["routesCatalog"] = data.get("routes_catalog") or []
            config["chronology"] = manual_svc.sanitize_chronology(data.get("chronology") or [])
            return render(
                request, "panel/count_intercity_manual.html",
                current_user=user, car=car, ref_day=ref_day, session=session,
                counter_id=target_id,
                panel_mode_label=panel_mode_label,
                read_only=read_only,
                routes_viewer_href=routes_viewer_href,
                warnings=route_notices + (data.get("warnings") or []),
                config_json=json.dumps(config, ensure_ascii=False),
                active_page="count",
            )

        if data.get("kind") == "intercity" and hybrid_svc.is_hybrid(data):
            config["kind"] = "intercity"
            config["mode"] = hybrid_svc.MODE_HYBRID
            config["maxPeopleCountInCar"] = car_svc.max_people_for_car(car)
            config["saveUrl"] = f"/panel/count/{car.id}/intercity-save"
            config.update(_hybrid_state(data))
            config["runEditTolSec"] = run_edit_svc.EDIT_TOL_SEC
            config["routeOverrideUrl"] = f"/panel/count/{car.id}/route-override"
            config["structureLocked"] = structure_locked
            prep = _prep_controls(db, gps_db, acc, car, session, data)
            config["prep"] = prep
            return render(
                request, "panel/count_intercity_hybrid.html",
                current_user=user, car=car, ref_day=ref_day, session=session,
                counter_id=target_id,
                panel_mode_label=panel_mode_label,
                read_only=read_only,
                structure_locked=structure_locked,
                prep=prep,
                routes_viewer_href=routes_viewer_href,
                warnings=data.get("warnings") or [],
                config_json=json.dumps(config, ensure_ascii=False),
                active_page="count",
            )

        config["segments"] = data.get("segments") or []
        if data.get("kind") == "final_stop":
            config["kind"] = "final_stop"
            config["saveUrl"] = f"/panel/count/{car.id}/final-stop-save"
            filled = css.final_stop_filled_count(data)
            is_final_stop = True
        else:
            config["kind"] = "intercity"
            config["maxPeopleCountInCar"] = car_svc.max_people_for_car(car)
            config["saveUrl"] = f"/panel/count/{car.id}/intercity-save"
            filled = sum(1 for s in config["segments"] if s.get("count") is not None)
            is_final_stop = False
        return render(
            request, "panel/count_intercity.html",
            current_user=user, car=car, ref_day=ref_day, session=session,
            segments=config["segments"], filled=filled,
            counter_id=target_id,
            is_final_stop=is_final_stop,
            panel_mode_label=panel_mode_label,
            read_only=read_only,
            routes_viewer_href=routes_viewer_href,
            warnings=data.get("warnings") or [],
            config_json=json.dumps(config, ensure_ascii=False),
            active_page="count",
        )

    return render(
        request, "panel/count_placeholder.html",
        current_user=user, car=car, ref_day=ref_day,
        session=session, data=data, counter_id=target_id, active_page="count",
        panel_type=panel_type,
        panel_mode_label=svc.PANEL_TYPE_LABELS.get(panel_type, ""),
        default_route_kind=svc._car_route_kind(car) or "city",
        route_kind_chose=bool(car and getattr(car, "route_kind_chose", False)),
    )


@router.post("/car/{car_id}/comment")
async def car_comment_save(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """Збереження коментаря про машину (рахувальник або менеджер у режимі перегляду)."""
    body = await request.json()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()

    car = db.get(Car, car_id)
    if car is None:
        return JSONResponse({"ok": False, "error": "car_not_found"}, status_code=404)
    if not svc.counter_has_car(db, acc.target_id, car_id):
        return JSONResponse({"ok": False, "error": "access_denied"}, status_code=403)

    comment = (body.get("comment") or "").strip()
    car = car_svc.update_car_comment(db, car, comment or None)
    return JSONResponse({"ok": True, "comment": car.comment or ""})


@router.get("/count/{car_id}/routes-viewer")
def count_routes_viewer(
    car_id: int,
    request: Request,
    day: str = "",
    type: str = "whole_day",
    counter_id: int | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """Перехід у RoutesAndAdvert: маршрути і трек машини лише для перегляду.

    Посилання підписується в момент кліку, тож строк дії рахується від відкриття.
    """
    car = db.get(Car, car_id)
    if car is None or not routes_viewer_service.is_enabled():
        return JSONResponse({"error": "not_available"}, status_code=404)
    acc = _access(db, user, counter_id)
    if acc is None or (not user.is_manager and not svc.counter_has_car(
        db, acc.target_id, car_id, schedule_type=_parse_panel_type(type)
    )):
        return JSONResponse({"error": "access_denied"}, status_code=403)
    ref_day = _parse_day(day)
    return RedirectResponse(
        routes_viewer_service.viewer_url(car.imei, int(user.id), ref_day),
        status_code=HTTP_303_SEE_OTHER,
    )


@router.get("/count/{car_id}/media")
def count_media(
    car_id: int,
    day: str = "",
    counter_id: int | None = None,
    db: Session = Depends(get_db),
    gps_db: Session = Depends(get_gps_db),
    user: User = Depends(require_panel_access),
):
    """Медіа (відео/фото) + ряд швидкості за день — тягнеться на льоту, не з data."""
    car = db.get(Car, car_id)
    if car is None:
        return JSONResponse({"error": "car_not_found"}, status_code=404)
    ref_day = _parse_day(day) or _today_local()
    try:
        payload = counting_build_service.fetch_city_media(car, ref_day, gps_db)
    except Exception as exc:  # noqa: BLE001 — плеер ждёт JSON, а не трейс
        debug_exc(f"[media] car={car_id} day={ref_day}: fetch_city_media упал", tag="media", exc=exc)
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
    return JSONResponse(payload)


@router.post("/count/{car_id}/city-save")
async def count_city_save(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """Збереження міського підрахунку: {day, counter_id?, total, add_time_sec?}.

    Пише result.in_salon_total і завершує сесію (status=ready).
    """
    body = await request.json()
    ref_day = _parse_day(body.get("day", "")) or _today_local()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()
    panel_type = _parse_panel_type(body.get("panelType") or "whole_day")
    count_type = count_type_for_panel(panel_type)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)
    if session is None:
        return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
    if _session_rule(acc, db.get(Car, car_id), session, panel_type) != RULE_EDIT:
        return _denied_json()

    css.save_city_fields(
        db, session,
        total=body.get("total"),
        add_time_sec=int(body.get("add_time_sec") or 0),
    )
    css.set_status(db, session, "ready")
    summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
    return JSONResponse({"ok": True})


@router.post("/count/{car_id}/intercity-save")
async def count_intercity_save(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """Фінальне збереження міжміста: {day, counter_id?, counts, add_time_sec?}.

    Пише segments[].count і завершує сесію лише коли всі відрізки заповнені.
    """
    body = await request.json()
    ref_day = _parse_day(body.get("day", "")) or _today_local()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()
    panel_type = _parse_panel_type(body.get("panelType") or "whole_day")
    count_type = count_type_for_panel(panel_type)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)
    if session is None:
        return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)

    car = db.get(Car, car_id)
    rule = _session_rule(acc, car, session, panel_type)
    if rule not in (RULE_EDIT, RULE_COUNTS):
        return _denied_json()
    max_people = car_svc.max_people_for_car(car)

    if hybrid_svc.is_hybrid(css.load_data(session)):
        counts, chronology = body.get("counts"), body.get("chronology")
        if hybrid_svc.counts_exceed_max(counts, chronology, max_people):
            return JSONResponse(
                {"ok": False, "error": "count_too_high", "max": max_people},
                status_code=400,
            )
        _save_hybrid_body(db, acc, rule, session, body)
        errors = hybrid_svc.validate_for_ready(css.load_data(session), max_people)
        if errors:
            return JSONResponse(
                {"ok": False, "error": "invalid_hybrid", "errors": errors},
                status_code=400,
            )
        css.set_status(db, session, "ready")
        if acc.is_prep:
            prep_svc.mark_counted_by(db, session, user)
        elif acc.mode == MODE_SELF and session.counted_by is not None:
            prep_svc.mark_counted_by(db, session, None)
        summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
        return JSONResponse({"ok": True})

    if manual_svc.is_manual(css.load_data(session)):
        css.save_manual_chronology(
            db, session,
            chronology=body.get("chronology"),
            add_time_sec=int(body.get("add_time_sec") or 0),
        )
        errors = manual_svc.validate_for_ready(css.load_data(session), max_people)
        if errors:
            return JSONResponse(
                {"ok": False, "error": "invalid_chronology", "errors": errors},
                status_code=400,
            )
        css.set_status(db, session, "ready")
        summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
        return JSONResponse({"ok": True})

    counts = body.get("counts") or {}
    if css.intercity_counts_exceed_max(counts, max_people):
        return JSONResponse(
            {"ok": False, "error": "count_too_high", "max": max_people},
            status_code=400,
        )

    css.save_intercity_fields(
        db, session,
        counts=counts,
        add_time_sec=int(body.get("add_time_sec") or 0),
    )
    data = css.load_data(session)
    missing = css.intercity_unfilled(data)
    if not (data or {}).get("segments"):
        return JSONResponse(
            {"ok": False, "error": "no_segments", "missing": 0},
            status_code=400,
        )
    if missing:
        return JSONResponse(
            {
                "ok": False,
                "error": "incomplete",
                "missing": len(missing),
            },
            status_code=400,
        )
    css.set_status(db, session, "ready")
    summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
    return JSONResponse({"ok": True})


@router.post("/count/{car_id}/final-stop-save")
async def count_final_stop_save(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """Фінальне збереження final_stop: {day, counter_id?, counts, add_time_sec?, allow_empty?}.

    allow_empty=true — рахувальник підтвердив пропуск порожніх полів (лишаються null).
    """
    body = await request.json()
    ref_day = _parse_day(body.get("day", "")) or _today_local()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()
    panel_type = _parse_panel_type(body.get("panelType") or "final_stops")
    count_type = count_type_for_panel(panel_type)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)
    if session is None:
        return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
    if _session_rule(acc, db.get(Car, car_id), session, panel_type) != RULE_EDIT:
        return _denied_json()

    css.save_final_stop_fields(
        db, session,
        counts=body.get("counts") or {},
        add_time_sec=int(body.get("add_time_sec") or 0),
    )
    data = css.load_data(session)
    missing = css.final_stop_unfilled(data)
    if not (data or {}).get("segments"):
        return JSONResponse(
            {"ok": False, "error": "no_segments", "missing": 0},
            status_code=400,
        )
    if missing and body.get("allow_empty") is not True:
        return JSONResponse(
            {"ok": False, "error": "incomplete", "missing": len(missing)},
            status_code=400,
        )
    css.set_status(db, session, "ready")
    summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
    return JSONResponse({"ok": True})


@router.post("/count/{car_id}/start")
def count_start(
    car_id: int,
    request: Request,
    day: str = Form(""),
    type: str = Form("whole_day"),
    counter_id: int | None = Form(None),
    route_kind: str = Form(""),
    db: Session = Depends(get_db),
    gps_db: Session = Depends(get_gps_db),
    routes_db: Session = Depends(get_routes_db),
    user: User = Depends(require_panel_access),
):
    """«Почати підрахунок»: створює сесію і синхронно збирає data.

    Підготовщик завжди збирає міжмісто (гібрид), навіть якщо авто дозволяє вибір типу.
    """
    car = db.get(Car, car_id)
    ref_day = _parse_day(day) or _today_local()
    panel_type = _parse_panel_type(type)
    type_qs = _panel_type_qs(panel_type)
    acc = _access(db, user, counter_id)
    if acc is None:
        return _deny_redirect(request, None, ref_day, type_qs)
    target_id = acc.target_id
    if acc.is_prep:
        route_kind = "intercity"

    if car is None:
        flash(request, "Машину не знайдено", "error")
        return RedirectResponse("/panel/", status_code=HTTP_303_SEE_OTHER)

    existing = css.get_session(
        db, target_id, car_id, ref_day, count_type=count_type_for_panel(panel_type),
    )
    if _session_rule(acc, car, existing, panel_type, _parse_route_kind(route_kind)) not in (
        RULE_EDIT, RULE_COUNTS,
    ):
        return _deny_redirect(request, acc, ref_day, type_qs)

    now_utc = datetime.now(timezone.utc)
    if not svc._is_day_countable(ref_day, car, now_utc):
        flash(request, "Підрахунок за цей день ще недоступний", "error")
        return RedirectResponse(
            f"/panel/?day={ref_day.isoformat()}{type_qs}",
            status_code=HTTP_303_SEE_OTHER,
        )

    flexible = svc.is_flexible_pick(
        db, target_id, car_id, ref_day, schedule_type=panel_type,
    )
    try:
        session = css.start_or_get(
            db, gps_db, routes_db,
            counter_id=target_id, car=car, day=ref_day, flexible=flexible,
            route_kind=_parse_route_kind(route_kind),
            panel_type=panel_type,
        )
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        flash(request, f"Не вдалося підготувати дані: {exc}", "error")
        return RedirectResponse(
            f"/panel/?day={ref_day.isoformat()}{type_qs}{_counter_qs(acc)}",
            status_code=HTTP_303_SEE_OTHER,
        )
    if acc.is_prep:
        prep_svc.add_prep_time(db, session, user, 0)

    count_type = count_type_for_panel(panel_type)
    summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
    url = f"/panel/count/{car_id}?day={ref_day.isoformat()}{type_qs}{_counter_qs(acc)}"
    return RedirectResponse(url, status_code=HTTP_303_SEE_OTHER)


@router.post("/count/{car_id}/skip")
def count_skip(
    car_id: int,
    request: Request,
    day: str = Form(""),
    type: str = Form("whole_day"),
    counter_id: int | None = Form(None),
    route_kind: str = Form(""),
    comment: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """«Пропустити»: створює або оновлює сесію зі status=skipped.

    Підготовщик може пропустити й розблокований день гібриду (рахувальник уже
    рахує); пропущений ним день повертається йому — продовжити можна «Підготувати».
    """
    car = db.get(Car, car_id)
    ref_day = _parse_day(day) or _today_local()
    panel_type = _parse_panel_type(type)
    type_qs = _panel_type_qs(panel_type)
    acc = _access(db, user, counter_id)
    if acc is None:
        return _deny_redirect(request, None, ref_day, type_qs)
    target_id = acc.target_id
    if acc.is_prep:
        route_kind = "intercity"
    existing = css.get_session(
        db, target_id, car_id, ref_day, count_type=count_type_for_panel(panel_type),
    ) if car else None

    if car is None:
        flash(request, "Машину не знайдено", "error")
    elif not _can_skip(acc, _session_rule(acc, car, existing, panel_type, _parse_route_kind(route_kind)), existing):
        return _deny_redirect(request, acc, ref_day, type_qs)
    else:
        now_utc = datetime.now(timezone.utc)
        if not svc._is_day_countable(ref_day, car, now_utc):
            flash(request, "Підрахунок за цей день ще недоступний", "error")
        else:
            flexible = svc.is_flexible_pick(
                db, target_id, car_id, ref_day, schedule_type=panel_type,
            )
            skipped = css.skip_session(
                db, counter_id=target_id, car_id=car_id, day=ref_day,
                car=car, flexible=flexible,
                route_kind=_parse_route_kind(route_kind),
                comment=comment.strip() or None,
                panel_type=panel_type,
            )
            if acc.is_prep:
                prep_svc.return_to_prep(db, skipped)
                prep_svc.add_prep_time(db, skipped, user, 0)
            count_type = count_type_for_panel(panel_type)
            summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
            flash(request, "Підрахунок пропущено", "info")

    url = f"/panel/?day={ref_day.isoformat()}{type_qs}{_counter_qs(acc)}"
    return RedirectResponse(url, status_code=HTTP_303_SEE_OTHER)


@router.post("/count/{car_id}/comment")
async def count_comment_update(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """Нотатка рахувальника до сесії (будь-який статус): {day, comment, panelType?, counter_id?}."""
    body = await request.json()
    ref_day = _parse_day(body.get("day", "")) or _today_local()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()

    panel_type = _parse_panel_type(body.get("panelType") or "whole_day")
    count_type = count_type_for_panel(panel_type)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)
    if session is None:
        return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
    if _session_rule(acc, db.get(Car, car_id), session, panel_type) == RULE_DENY:
        return _denied_json()

    css.update_comment(db, session, body.get("comment"))
    summary_service.safe_sync_comment(db, session)

    comment = css.comment_from_data(css.load_data(session)) or ""
    return JSONResponse({"ok": True, "comment": comment})


@router.post("/count/{car_id}/dismiss-warning")
async def count_dismiss_warning(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """Закриття системного повідомлення на сторінці підрахунку: {day, text, panelType?, counter_id?}."""
    body = await request.json()
    ref_day = _parse_day(body.get("day", "")) or _today_local()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()
    panel_type = _parse_panel_type(body.get("panelType") or "whole_day")
    count_type = count_type_for_panel(panel_type)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)
    if session is None:
        return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
    if _session_rule(acc, db.get(Car, car_id), session, panel_type) == RULE_DENY:
        return _denied_json()
    css.dismiss_warning(db, session, str(body.get("text") or ""))
    return JSONResponse({"ok": True})


@router.post("/count/{car_id}/route-override")
async def count_route_override(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    gps_db: Session = Depends(get_gps_db),
    routes_db: Session = Depends(get_routes_db),
    user: User = Depends(require_panel_access),
):
    """Зміна маршруту ходки гібриду: {day, start_utc, end_utc, route_id|null, panelType?,
    counter_id?, counts, chronology, dismissals, run_edits}.

    Спершу зберігає поточну розмітку з браузера, потім пересобирає день.
    -> {ok, state, warnings}: нові дані дня для сторінки (без перезавантаження).
    """
    body = await request.json()
    ref_day = _parse_day(body.get("day", "")) or _today_local()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()
    panel_type = _parse_panel_type(body.get("panelType") or "whole_day")
    count_type = count_type_for_panel(panel_type)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)
    if session is None:
        return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
    car = db.get(Car, car_id)
    if _session_rule(acc, car, session, panel_type) != RULE_EDIT:
        return JSONResponse({"ok": False, "error": "not_editable"}, status_code=403)
    if session.status != "in_progress" or not hybrid_svc.is_hybrid(css.load_data(session)):
        return JSONResponse({"ok": False, "error": "not_editable"}, status_code=400)
    try:
        start_utc, end_utc = int(body.get("start_utc")), int(body.get("end_utc"))
        route_id = None if body.get("route_id") is None else int(body.get("route_id"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)
    if end_utc <= start_utc:
        return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)

    counts, chronology = body.get("counts"), body.get("chronology")
    if hybrid_svc.counts_exceed_max(counts, chronology, car_svc.max_people_for_car(car)):
        return JSONResponse({"ok": False, "error": "count_too_high"}, status_code=400)
    _save_hybrid_body(db, acc, RULE_EDIT, session, body)
    try:
        session = css.set_route_override(
            db, gps_db, routes_db, session, car,
            start_utc=start_utc, end_utc=end_utc, route_id=route_id,
        )
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    data = css.load_data(session) or {}
    return JSONResponse({
        "ok": True,
        "state": _hybrid_state(data),
        "warnings": data.get("warnings") or [],
    })


@router.post("/count/{car_id}/delete")
def count_delete(
    car_id: int,
    request: Request,
    day: str = Form(""),
    type: str = Form("whole_day"),
    counter_id: int | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """«Видалити запис»: прибирає сесію дня (для довільного розкладу — щоб обрати інший день)."""
    ref_day = _parse_day(day) or _today_local()
    panel_type = _parse_panel_type(type)
    type_qs = _panel_type_qs(panel_type)
    count_type = count_type_for_panel(panel_type)
    acc = _access(db, user, counter_id)
    if acc is None or acc.is_prep:
        return _deny_redirect(request, acc, ref_day, type_qs)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)

    if session is None:
        flash(request, "Сесію не знайдено", "error")
    elif _session_rule(acc, db.get(Car, car_id), session, panel_type) != RULE_EDIT:
        return _deny_redirect(request, acc, ref_day, type_qs)
    else:
        css.delete_session(db, session)
        summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
        flash(request, "Запис видалено", "info")

    url = f"/panel/?day={ref_day.isoformat()}{type_qs}{_counter_qs(acc)}"
    return RedirectResponse(url, status_code=HTTP_303_SEE_OTHER)


@router.post("/count/{car_id}/rebuild")
def count_rebuild(
    car_id: int,
    request: Request,
    day: str = Form(""),
    type: str = Form("whole_day"),
    counter_id: int | None = Form(None),
    route_kind: str = Form(""),
    db: Session = Depends(get_db),
    gps_db: Session = Depends(get_gps_db),
    routes_db: Session = Depends(get_routes_db),
    user: User = Depends(require_panel_access),
):
    """«Перезібрати» (міжмісто): видаляє сесію і збирає нову з нуля.

    Тип нової сесії — обраний рахувальником (route_kind, якщо авто це дозволяє);
    інакше зберігається поточний тип сесії.
    """
    car = db.get(Car, car_id)
    ref_day = _parse_day(day) or _today_local()
    panel_type = _parse_panel_type(type)
    type_qs = _panel_type_qs(panel_type)
    count_type = count_type_for_panel(panel_type)
    acc = _access(db, user, counter_id)
    if acc is None:
        return _deny_redirect(request, None, ref_day, type_qs)
    target_id = acc.target_id
    session = css.get_session(db, target_id, car_id, ref_day, count_type=count_type) if car else None

    if car is None or session is None:
        flash(request, "Сесію не знайдено", "error")
        return RedirectResponse(
            f"/panel/?day={ref_day.isoformat()}{type_qs}{_counter_qs(acc)}",
            status_code=HTTP_303_SEE_OTHER,
        )
    if not _can_rebuild(acc, _session_rule(acc, car, session, panel_type), session):
        return _deny_redirect(request, acc, ref_day, type_qs)
    if acc.is_prep:
        route_kind = "intercity"

    if panel_type == "final_stops":
        chosen_kind = None
    else:
        current_kind = (
            session.kind if session.kind in ("city", "intercity")
            else svc._car_route_kind(car)
        )
        chose_enabled = bool(getattr(car, "route_kind_chose", False))
        if current_kind != "intercity" and not chose_enabled:
            flash(request, "Перезібрати доступно лише для міжміського транспорту", "error")
            return RedirectResponse(
                f"/panel/?day={ref_day.isoformat()}{type_qs}",
                status_code=HTTP_303_SEE_OTHER,
            )
        chosen_kind = _parse_route_kind(route_kind) or current_kind

    old_data = css.load_data(session) or {}
    was_flexible = bool(old_data.get("counter_choice"))
    old_comment = css.comment_from_data(old_data)

    css.delete_session(db, session)
    try:
        new_session = css.start_or_get(
            db, gps_db, routes_db,
            counter_id=target_id, car=car, day=ref_day, flexible=was_flexible,
            route_kind=chosen_kind,
            panel_type=panel_type,
        )
        if old_comment:
            css.update_comment(db, new_session, old_comment)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        flash(request, f"Не вдалося перезібрати дані: {exc}", "error")
        return RedirectResponse(
            f"/panel/?day={ref_day.isoformat()}{type_qs}{_counter_qs(acc)}",
            status_code=HTTP_303_SEE_OTHER,
        )
    if acc.is_prep:
        prep_svc.add_prep_time(db, new_session, user, 0)
    summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
    flash(request, "Сесію перезібрано", "info")

    url = f"/panel/count/{car_id}?day={ref_day.isoformat()}{type_qs}{_counter_qs(acc)}"
    return RedirectResponse(url, status_code=HTTP_303_SEE_OTHER)


@router.post("/count/{car_id}/reset")
def count_reset(
    car_id: int,
    request: Request,
    day: str = Form(""),
    type: str = Form("whole_day"),
    counter_id: int | None = Form(None),
    route_kind: str = Form(""),
    db: Session = Depends(get_db),
    gps_db: Session = Depends(get_gps_db),
    routes_db: Session = Depends(get_routes_db),
    user: User = Depends(require_panel_access),
):
    """«Перерахувати»: пересбор data зі збереженням введених чисел.

    Менеджер так само підхоплює догружений трек і в розблокованому дні гібриду,
    день лишається розблокованим. Підготовщик після пересбору отримує день
    назад на розмітку (не розблоковано). Рахувальник з RULE_COUNTS лише знову
    відкриває завершений день — без пересбору.
    """
    car = db.get(Car, car_id)
    ref_day = _parse_day(day) or _today_local()
    panel_type = _parse_panel_type(type)
    type_qs = _panel_type_qs(panel_type)
    count_type = count_type_for_panel(panel_type)
    acc = _access(db, user, counter_id)
    if acc is None:
        return _deny_redirect(request, None, ref_day, type_qs)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type) if car else None

    rule = _session_rule(acc, car, session, panel_type) if session is not None else RULE_DENY
    if car is None or session is None:
        flash(request, "Сесію не знайдено", "error")
    elif rule == RULE_COUNTS and not acc.manager_check:
        if session.status == "ready":
            css.set_status(db, session, "in_progress")
            summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
            flash(request, "Підрахунок знову відкрито — можна виправити кількість людей", "info")
    elif not _can_rebuild(acc, rule, session):
        return _deny_redirect(request, acc, ref_day, type_qs)
    else:
        try:
            css.reset_session(
                db, gps_db, routes_db, session, car,
                route_kind=None if acc.is_prep else _parse_route_kind(route_kind),
            )
            if acc.is_prep:
                prep_svc.return_to_prep(db, session)
                prep_svc.add_prep_time(db, session, user, 0)
            summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
            flash(request, "Дані підрахунку перезібрано", "info")
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            flash(request, f"Не вдалося перезібрати дані: {exc}", "error")

    url = f"/panel/count/{car_id}?day={ref_day.isoformat()}{type_qs}{_counter_qs(acc)}"
    return RedirectResponse(url, status_code=HTTP_303_SEE_OTHER)


@router.post("/count/{car_id}/ready")
def count_ready(
    car_id: int,
    request: Request,
    day: str = Form(""),
    type: str = Form("whole_day"),
    counter_id: int | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """Завершення підрахунку: status -> ready."""
    ref_day = _parse_day(day) or _today_local()
    panel_type = _parse_panel_type(type)
    type_qs = _panel_type_qs(panel_type)
    count_type = count_type_for_panel(panel_type)
    acc = _access(db, user, counter_id)
    if acc is None or acc.is_prep:
        return _deny_redirect(request, acc, ref_day, type_qs)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)
    if session is None:
        flash(request, "Сесію не знайдено", "error")
    elif _session_rule(acc, db.get(Car, car_id), session, panel_type) != RULE_EDIT:
        return _deny_redirect(request, acc, ref_day, type_qs)
    else:
        css.set_status(db, session, "ready")
        summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
        flash(request, "Підрахунок завершено", "success")
    url = f"/panel/?day={ref_day.isoformat()}{type_qs}{_counter_qs(acc)}"
    return RedirectResponse(url, status_code=HTTP_303_SEE_OTHER)


@router.post("/count/{car_id}/route-check")
def count_route_check(
    car_id: int,
    body: dict = Body(...),
    db: Session = Depends(get_db),
    gps_db: Session = Depends(get_gps_db),
    routes_db: Session = Depends(get_routes_db),
    user: User = Depends(require_panel_access),
):
    """Перевірка маршруту завершеної ручної ходки за GPS-треком (нічого не змінює).

    JSON {day, counter_id?, panelType?, route_id, start_utc, end_utc}.
    """
    ref_day = _parse_day(body.get("day", "")) or _today_local()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()
    panel_type = _parse_panel_type(body.get("panelType") or "whole_day")
    count_type = count_type_for_panel(panel_type)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)
    if session is None:
        return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
    if _session_rule(acc, db.get(Car, car_id), session, panel_type) == RULE_DENY:
        return _denied_json()
    data = css.load_data(session)
    if not manual_svc.is_manual(data):
        return JSONResponse({"ok": False, "error": "not_manual"}, status_code=400)
    try:
        route_id = int(body.get("route_id"))
        start_utc = int(body.get("start_utc"))
        end_utc = int(body.get("end_utc"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)
    if not 0 < end_utc - start_utc <= 86400:
        return JSONResponse({"ok": False, "error": "bad_interval"}, status_code=400)

    car = db.get(Car, car_id)
    result = route_check_service.check_trip_route(
        gps_db, routes_db, car.imei, data.get("routes_catalog") or [],
        route_id, start_utc, end_utc,
    )
    return JSONResponse({"ok": True, **result})


@router.post("/count/{car_id}/save")
async def count_save(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """Автозбереження: JSON {day, counter_id?, total? | counts?, add_time_sec?}."""
    body = await request.json()
    ref_day = _parse_day(body.get("day", "")) or _today_local()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()
    panel_type = _parse_panel_type(body.get("panelType") or "whole_day")
    count_type = count_type_for_panel(panel_type)
    session = css.get_session(db, acc.target_id, car_id, ref_day, count_type=count_type)
    if session is None:
        return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
    rule = _session_rule(acc, db.get(Car, car_id), session, panel_type)
    if rule not in (RULE_EDIT, RULE_COUNTS):
        return _denied_json()

    data = css.load_data(session)
    kind = (data or {}).get("kind")
    if kind == "city":
        css.save_city_fields(
            db, session,
            total=body.get("total"),
            add_time_sec=int(body.get("add_time_sec") or 0),
        )
    elif kind == "intercity" and hybrid_svc.is_hybrid(data):
        car = db.get(Car, car_id)
        max_people = car_svc.max_people_for_car(car)
        counts, chronology = body.get("counts"), body.get("chronology")
        if hybrid_svc.counts_exceed_max(counts, chronology, max_people):
            return JSONResponse(
                {"ok": False, "error": "count_too_high", "max": max_people},
                status_code=400,
            )
        _save_hybrid_body(db, acc, rule, session, body)
    elif kind == "intercity" and manual_svc.is_manual(data):
        car = db.get(Car, car_id)
        max_people = car_svc.max_people_for_car(car)
        chronology = body.get("chronology")
        if isinstance(chronology, list) and manual_svc.chronology_exceeds_max(
            chronology, max_people
        ):
            return JSONResponse(
                {"ok": False, "error": "count_too_high", "max": max_people},
                status_code=400,
            )
        css.save_manual_chronology(
            db, session,
            chronology=chronology,
            add_time_sec=int(body.get("add_time_sec") or 0),
        )
    elif kind == "intercity":
        car = db.get(Car, car_id)
        max_people = car_svc.max_people_for_car(car)
        counts = body.get("counts")
        if isinstance(counts, dict) and css.intercity_counts_exceed_max(counts, max_people):
            return JSONResponse(
                {"ok": False, "error": "count_too_high", "max": max_people},
                status_code=400,
            )
        css.save_intercity_fields(
            db, session,
            counts=counts,
            add_time_sec=int(body.get("add_time_sec") or 0),
        )
    elif kind == "final_stop":
        css.save_final_stop_fields(
            db, session,
            counts=body.get("counts"),
            add_time_sec=int(body.get("add_time_sec") or 0),
        )
    else:
        css.save_progress(
            db, session,
            data=body.get("data"),
            add_time_sec=int(body.get("add_time_sec") or 0),
        )
    # Пересобираем агрегат, лише коли сесія вже завершена (ready) — під час
    # активного підрахунку рядка немає, зайвих запитів не робимо.
    if session.status == "ready":
        summary_service.safe_materialize_day(db, car_id, ref_day, count_type=count_type)
    return JSONResponse({"ok": True})


def _prep_session(db: Session, acc: _Access, car_id: int, body: dict):
    """Сесія гібриду для «Розблокувати» / «Заблокувати»: (session, None) або (None, відповідь)."""
    if not acc.is_prep:
        return None, _denied_json()
    ref_day = _parse_day(body.get("day", "")) or _today_local()
    panel_type = _parse_panel_type(body.get("panelType") or "whole_day")
    session = css.get_session(
        db, acc.target_id, car_id, ref_day, count_type=count_type_for_panel(panel_type),
    )
    if session is None:
        return None, JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
    if not hybrid_svc.is_hybrid(css.load_data(session)) or session.status != "in_progress":
        return None, JSONResponse({"ok": False, "error": "not_editable"}, status_code=400)
    return session, None


@router.post("/count/{car_id}/unlock")
async def count_unlock(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """«Розблокувати» (гібрид): зберігає розмітку з браузера і відкриває день рахувальнику.

    JSON як у intercity-save. Кількості людей не перевіряються — їх вводитиме
    рахувальник; розмітка має бути завершеною (validate_for_ready без відрізків).
    -> {ok} | {ok: false, error: "invalid_structure", errors}.
    """
    body = await request.json()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()
    session, error = _prep_session(db, acc, car_id, body)
    if error is not None:
        return error
    if prep_svc.is_unlocked(session):
        return JSONResponse({"ok": False, "error": "already_unlocked"}, status_code=400)

    car = db.get(Car, car_id)
    max_people = car_svc.max_people_for_car(car)
    if hybrid_svc.counts_exceed_max(body.get("counts"), body.get("chronology"), max_people):
        return JSONResponse(
            {"ok": False, "error": "count_too_high", "max": max_people},
            status_code=400,
        )
    _save_hybrid_body(db, acc, RULE_EDIT, session, body)
    errors = prep_svc.structure_errors(css.load_data(session), max_people)
    if errors:
        return JSONResponse(
            {"ok": False, "error": "invalid_structure", "errors": errors},
            status_code=400,
        )
    prep_svc.unlock(db, session, user)
    return JSONResponse({"ok": True})


@router.post("/count/{car_id}/lock")
async def count_lock(
    car_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_panel_access),
):
    """«Заблокувати» розблокований день гібриду: {day, counter_id, panelType?}.

    Лише поки рахувальник не змінив жодного числа. Після цього при відкритті
    день знову звіряє трек і доступний підготовщику для правок.
    """
    body = await request.json()
    acc = _access(db, user, body.get("counter_id"))
    if acc is None:
        return _denied_json()
    session, error = _prep_session(db, acc, car_id, body)
    if error is not None:
        return error
    if not prep_svc.can_relock(session):
        return JSONResponse({"ok": False, "error": "cannot_relock"}, status_code=400)
    prep_svc.lock(db, session)
    return JSONResponse({"ok": True})
