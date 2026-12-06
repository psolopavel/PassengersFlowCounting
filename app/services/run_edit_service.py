"""Правки ходок рахувальником: об'єднати сусідні ходки одного маршруту або
розділити ходку.

Ходка у звіті й виручці — група відрізків (route_id, occurrence); у кінці ходки
всі пасажири виходять, тож розрізаний рейс занижує виручку, а склеєний —
завищує. Правка прив'язана до часу, а не до ключа відрізка, щоб пережити
пересбор трека:
  join  — ходка того ж маршруту, що почалася в utc, продовжує попередню;
  split — з відрізка, що почався в utc, починається нова ходка.
"""

from __future__ import annotations

ACTION_JOIN = "join"
ACTION_SPLIT = "split"
ACTIONS = (ACTION_JOIN, ACTION_SPLIT)

# Наскільки може зсунутися початок ходки / відрізка після пересбору трека.
EDIT_TOL_SEC = 300


def sanitize_edits(raw) -> list[dict]:
    """Правки з браузера → [{action, route_id, utc}] без дублів, за часом."""
    out: list[dict] = []
    seen: set[tuple] = set()
    for edit in raw if isinstance(raw, list) else []:
        if not isinstance(edit, dict) or edit.get("action") not in ACTIONS:
            continue
        try:
            route_id = int(edit.get("route_id"))
            utc = int(edit.get("utc"))
        except (TypeError, ValueError):
            continue
        key = (edit["action"], route_id, utc)
        if key in seen:
            continue
        seen.add(key)
        out.append({"action": edit["action"], "route_id": route_id, "utc": utc})
    out.sort(key=lambda e: e["utc"])
    return out


def _start(run: dict) -> int:
    return run["segs"][0]["period_start_utc"]


def _nearest(items: list, utc: int, at) -> int | None:
    best = min(range(len(items)), key=lambda k: abs(at(items[k]) - utc), default=None)
    if best is None or abs(at(items[best]) - utc) > EDIT_TOL_SEC:
        return None
    return best


def _split(run: dict, edits: list[dict]) -> list[dict]:
    segs = run["segs"]
    cuts: set[int] = set()
    for edit in edits:
        if edit["action"] != ACTION_SPLIT or edit["route_id"] != run["route_id"]:
            continue
        k = _nearest(segs, edit["utc"], lambda s: s["period_start_utc"])
        if k:
            cuts.add(k)
    if not cuts:
        return [run]
    bounds = [0, *sorted(cuts), len(segs)]
    return [{**run, "segs": segs[a:b]} for a, b in zip(bounds, bounds[1:])]


def apply_edits(runs: list[dict], edits: list[dict]) -> list[dict]:
    """runs — [{route_id, segs, ...}], segs кожної ходки за часом.

    Спершу розрізи, потім об'єднання: join з'єднує ходку лише з безпосередньо
    попередньою ходкою дня і лише того ж маршруту.
    -> нові ходки за часом початку.
    """
    if not edits:
        return runs
    pieces = [p for run in runs if run["segs"] for p in _split(run, edits)]
    pieces.sort(key=_start)
    joined: set[int] = set()
    for edit in edits:
        if edit["action"] != ACTION_JOIN:
            continue
        same = [k for k, p in enumerate(pieces) if p["route_id"] == edit["route_id"]]
        k = _nearest(same, edit["utc"], lambda idx: _start(pieces[idx]))
        if k is not None:
            joined.add(same[k])
    out: list[dict] = []
    for k, piece in enumerate(pieces):
        prev = out[-1] if out else None
        if k in joined and prev is not None and prev["route_id"] == piece["route_id"]:
            out[-1] = {**prev, "segs": prev["segs"] + piece["segs"]}
        else:
            out.append(piece)
    return out
