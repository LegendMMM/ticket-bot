from __future__ import annotations

import pytest

from ticket_bot.miramar_takeover.seats import plan_seats


def seat(
    row: str,
    number: int,
    *,
    grid_row: int = 0,
    grid_col: int | None = None,
    x: float | None = None,
    y: float | None = None,
    area: str = "main",
    available: bool = True,
    selected: bool = False,
) -> dict:
    col = number if grid_col is None else grid_col
    return {
        "key": f"{area}|{row}|{number}",
        "label": f"{row}{number}",
        "row": row,
        "number": number,
        "x": col * 20 if x is None else x,
        "y": grid_row * 20 if y is None else y,
        "grid_row": grid_row,
        "grid_col": col,
        "area": area,
        "available": available,
        "selected": selected,
    }


def test_center_uses_full_theater_geometry_including_sold_seats():
    seats = [
        seat("A", 1, grid_row=0, available=False),
        seat("G", 1, grid_row=6),
        seat("H", 1, grid_row=7),
        seat("M", 1, grid_row=12, available=False),
    ]
    assert plan_seats(seats, 1) == ["main|G|1"]


def test_first_uses_visual_top_right_not_backend_rowindex_or_row_alphabet():
    seats = [seat("G", 1, grid_row=0), seat("G", 2, grid_row=0)]
    seats += [seat("A", 1, grid_row=1), seat("A", 2, grid_row=1)]
    for item in seats:
        item["rowindex"] = 99 - item["grid_row"]
    assert plan_seats(list(reversed(seats)), 2, mode="first") == [
        "main|G|2", "main|G|1",
    ]


def test_same_backend_seatid_in_different_rows_keeps_full_keys():
    seats = [seat("A", 1, grid_row=0), seat("B", 1, grid_row=1)]
    for item in seats:
        item["seatid"] = 1
    assert plan_seats(seats, 2) == ["main|A|1", "main|B|1"]


def test_transparent_aisle_cells_break_contiguity_even_if_numbers_consecutive():
    seats = [seat("G", 11, grid_col=0), seat("G", 12, grid_col=2)]
    assert plan_seats(seats, 2, allow_split=False) == []
    assert plan_seats(seats, 2) == ["main|G|11", "main|G|12"]


def test_contiguous_group_is_preferred_over_nearer_split_seats():
    seats = [
        seat("G", 10, grid_row=5, grid_col=1),
        seat("G", 12, grid_row=5, grid_col=3),
        seat("A", 1, grid_row=0, grid_col=1),
        seat("A", 2, grid_row=0, grid_col=2),
    ]
    assert plan_seats(seats, 2, mode="anchor", anchor="G10") == [
        "main|A|1", "main|A|2",
    ]


def test_adjacent_cells_with_alternating_seat_numbers_can_be_contiguous():
    seats = [seat("G", 11, grid_col=1), seat("G", 13, grid_col=2)]
    assert plan_seats(seats, 2, allow_split=False) == ["main|G|11", "main|G|13"]


def test_same_row_in_different_areas_is_not_one_contiguous_group():
    seats = [
        seat("G", 11, grid_col=1, area="left"),
        seat("G", 12, grid_col=2, area="right"),
    ]
    assert plan_seats(seats, 2, allow_split=False) == []


def test_sold_and_unknown_availability_are_never_selected():
    sold = seat("G", 1, available=False)
    unknown = seat("G", 2)
    unknown.pop("available")
    truthy = seat("G", 3)
    truthy["available"] = "true"
    assert plan_seats([sold, unknown, truthy, seat("G", 4)], 1) == ["main|G|4"]
    assert plan_seats([sold, unknown, truthy, seat("G", 4)], 2) == []


def test_selected_seat_is_retained_when_dom_no_longer_marks_it_available():
    seats = [seat("G", number) for number in range(1, 8)]
    seats[0].update(available=False, selected=True)
    assert plan_seats(seats, 2) == ["main|G|1", "main|G|2"]


def test_existing_scattered_selection_is_not_silently_moved():
    seats = [seat("G", number) for number in range(1, 8)]
    seats[0]["selected"] = True
    seats[-1]["selected"] = True
    assert plan_seats(seats, 2) == ["main|G|1", "main|G|7"]
    assert plan_seats(seats, 2, allow_split=False) == []
    assert plan_seats(seats, 1) == []


def test_anchor_matches_normalized_label_and_can_be_sold():
    seats = [seat("G", number) for number in range(10, 15)]
    seats[2]["available"] = False
    assert plan_seats(seats, 1, mode="anchor", anchor=" g-012 ") == ["main|G|11"]


def test_ambiguous_anchor_requires_full_area_key():
    seats = [seat("G", 12, area="left"), seat("G", 12, area="right", x=500)]
    with pytest.raises(ValueError, match="ambiguous"):
        plan_seats(seats, 1, mode="anchor", anchor="G12")
    assert plan_seats(seats, 1, mode="anchor", anchor="right|G|12") == ["right|G|12"]


@pytest.mark.parametrize("anchor", ["", "G99", "invalid"])
def test_missing_anchor_never_silently_falls_back(anchor):
    with pytest.raises(ValueError, match="Anchor"):
        plan_seats([seat("G", 12)], 1, mode="anchor", anchor=anchor)


@pytest.mark.parametrize("count", [0, -1, 7, 1.5, True, "2"])
def test_invalid_ticket_count_fails_closed(count):
    with pytest.raises(ValueError, match="count"):
        plan_seats([seat("G", 1)], count)


@pytest.mark.parametrize("count", range(1, 7))
def test_plan_is_complete_and_deterministic_regardless_of_input_order(count):
    seats = [seat("G", number) for number in range(1, 9)]
    expected = plan_seats(seats, count)
    assert len(expected) == count
    assert len(set(expected)) == count
    assert plan_seats(list(reversed(seats)), count) == expected


def test_duplicate_key_is_rejected_even_when_one_copy_is_sold():
    first = seat("G", 1)
    second = seat("H", 1, grid_row=1, available=False)
    second["key"] = first["key"]
    with pytest.raises(ValueError, match="Duplicate seat key"):
        plan_seats([first, second], 1)


def test_duplicate_physical_seat_with_different_keys_is_rejected():
    first = seat("G", 1)
    second = dict(first, key="another-key")
    with pytest.raises(ValueError, match="Duplicate physical seat"):
        plan_seats([first, second], 1)


@pytest.mark.parametrize("field,value", [
    ("key", ""), ("row", ""), ("x", float("nan")),
    ("y", float("inf")), ("grid_col", -1), ("grid_row", None),
    ("number", 0), ("area", None),
])
def test_malformed_identity_or_geometry_fails_closed(field, value):
    item = seat("G", 1)
    item[field] = value
    with pytest.raises(ValueError):
        plan_seats([item], 1)


def test_unknown_mode_and_nonboolean_split_option_fail_closed():
    with pytest.raises(ValueError, match="mode"):
        plan_seats([seat("G", 1)], 1, mode="random")
    with pytest.raises(ValueError, match="boolean"):
        plan_seats([seat("G", 1)], 1, allow_split="false")


def test_empty_map_cannot_produce_a_plan():
    assert plan_seats([], 1) == []
    with pytest.raises(ValueError, match="Anchor"):
        plan_seats([], 1, mode="anchor", anchor="G12")
