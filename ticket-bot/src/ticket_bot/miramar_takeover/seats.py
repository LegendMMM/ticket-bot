"""Plan Miramar seats from visible geometry without booking or mutating a page."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any


@dataclass(frozen=True)
class _Seat:
    key: str
    label: str
    row: str
    number: int
    x: float
    y: float
    grid_row: int
    grid_col: int
    area: str
    available: bool
    selected: bool


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"Seat {name} must be an integer >= {minimum}")
    return value


def _coordinate(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Seat {name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"Seat {name} must be a finite number")
    return result


def _read_seats(seats: list[dict[str, Any]]) -> list[_Seat]:
    result: list[_Seat] = []
    keys: set[str] = set()
    cells: set[tuple[str, int, int]] = set()
    identities: set[tuple[str, str, int]] = set()
    for item in seats:
        if not isinstance(item, dict):
            raise ValueError("Every seat must be a dictionary")
        key = item.get("key")
        row = item.get("row")
        area = item.get("area", "")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Every seat must have a non-empty unique key")
        if key in keys:
            raise ValueError(f"Duplicate seat key: {key}")
        if not isinstance(row, str) or not row.strip():
            raise ValueError(f"Seat {key} has no visible row label")
        if not isinstance(area, str):
            raise ValueError(f"Seat {key} has an invalid area")
        row = row.strip().upper()
        number = _integer(item.get("number"), "number", 1)
        grid_row = _integer(item.get("grid_row"), "grid_row")
        grid_col = _integer(item.get("grid_col"), "grid_col")
        cell = (area, grid_row, grid_col)
        identity = (area, row, number)
        if cell in cells or identity in identities:
            raise ValueError(f"Duplicate physical seat: {key}")
        label = item.get("label", f"{row}{number}")
        if not isinstance(label, str):
            raise ValueError(f"Seat {key} has an invalid label")
        result.append(_Seat(
            key=key,
            label=label,
            row=row,
            number=number,
            x=_coordinate(item.get("x"), "x"),
            y=_coordinate(item.get("y"), "y"),
            grid_row=grid_row,
            grid_col=grid_col,
            area=area,
            available=item.get("available") is True,
            selected=item.get("selected") is True,
        ))
        keys.add(key)
        cells.add(cell)
        identities.add(identity)
    return result


def _label(value: str) -> str:
    compact = re.sub(r"\s+", "", value).upper()
    match = re.fullmatch(r"([A-Z]+)[-_]?(\d+)", compact)
    if match:
        return f"{match.group(1)}{int(match.group(2))}"
    return compact


def plan_seats(
    seats: list[dict[str, Any]],
    count: int,
    mode: str = "center",
    anchor: str = "",
    allow_split: bool = True,
) -> list[str]:
    """Return a complete seat plan, or ``[]`` when it cannot be fulfilled.

    ``key`` identifies the full area/row/number, never just a backend seat ID.
    Coordinates describe visible seat centers; ``grid_col`` includes aisle cells.
    The center target uses the complete theater's geometry, including sold seats.
    Existing selected seats are retained in every returned plan. ``first`` scans
    from the top right, while ``anchor`` requires an unambiguous visible seat label
    (for example G12) or exact key. An anchor may be sold; its position still
    determines the nearest available group. Consecutive seats in one visual row
    and area always take priority over split seating.

    Invalid identity/geometry, unsupported options, and missing or ambiguous
    anchors raise ``ValueError`` rather than silently choosing another strategy.
    Unknown availability is never treated as available.
    """
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 6:
        raise ValueError("Ticket count must be an integer between 1 and 6")
    if mode not in {"center", "first", "anchor"}:
        raise ValueError(f"Unsupported seat mode: {mode}")
    if not isinstance(allow_split, bool):
        raise ValueError("allow_split must be a boolean")
    parsed = _read_seats(seats)
    target: tuple[float, float] = (0.0, 0.0)
    if mode == "anchor":
        if not isinstance(anchor, str) or not anchor.strip():
            raise ValueError("Anchor seat must be specified")
        matches = [seat for seat in parsed if seat.key == anchor]
        if not matches:
            normalized = _label(anchor)
            matches = [
                seat for seat in parsed
                if normalized in {_label(seat.label), _label(f"{seat.row}{seat.number}")}
            ]
        if len(matches) != 1:
            raise ValueError("Anchor seat is missing or ambiguous")
        target = (matches[0].x, matches[0].y)
    elif parsed:
        target = (
            (min(seat.x for seat in parsed) + max(seat.x for seat in parsed)) / 2,
            (min(seat.y for seat in parsed) + max(seat.y for seat in parsed)) / 2,
        )

    candidates = [seat for seat in parsed if seat.available or seat.selected]
    selected = {seat.key for seat in candidates if seat.selected}
    if len(candidates) < count or len(selected) > count:
        return []

    def visual_order(seat: _Seat) -> tuple[float, float, str]:
        return (seat.y, -seat.x if mode == "first" else seat.x, seat.key)

    def distance(seat: _Seat) -> float:
        return (seat.x - target[0]) ** 2 + (seat.y - target[1]) ** 2

    def seat_score(seat: _Seat) -> tuple:
        if mode == "first":
            return visual_order(seat)
        return (distance(seat), *visual_order(seat))

    def group_score(group: list[_Seat]) -> tuple:
        order = tuple(visual_order(seat) for seat in sorted(group, key=visual_order))
        if mode == "first":
            return order
        return (sum(distance(seat) for seat in group), order)

    groups: dict[tuple[str, str, int], list[_Seat]] = {}
    for seat in candidates:
        groups.setdefault((seat.area, seat.row, seat.grid_row), []).append(seat)

    windows: list[list[_Seat]] = []
    for row in groups.values():
        row.sort(key=lambda seat: seat.grid_col)
        for start in range(len(row) - count + 1):
            window = row[start:start + count]
            if any(
                right.grid_col != left.grid_col + 1
                for left, right in zip(window, window[1:])
            ):
                continue
            if not selected.issubset({seat.key for seat in window}):
                continue
            windows.append(window)

    if windows:
        chosen = min(windows, key=group_score)
    elif allow_split:
        chosen = [seat for seat in candidates if seat.selected]
        remaining = sorted(
            (seat for seat in candidates if not seat.selected), key=seat_score,
        )
        chosen.extend(remaining[:count - len(chosen)])
    else:
        return []
    return [seat.key for seat in sorted(chosen, key=visual_order)]
