"""Tests for tg_common.tg_paging: page math (plain and favourites-first), the
page parser and the navigation row in each of the shapes the bots draw."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_paging import (clamp_page, nav_row, paginate, paginate_fav_first,
                                 parse_page)


# ---- paginate ----

def test_clamp_page_matches_what_paginate_shows():
    assert clamp_page(99, 3) == 2 and clamp_page(-5, 3) == 0 and clamp_page(1, 3) == 1
    assert clamp_page(7, 1) == 0
    items = list(range(10))
    for page in (-5, 0, 2, 99):
        shown, total = paginate(items, page, 4)
        p = clamp_page(page, total)
        assert shown == items[p * 4:(p + 1) * 4]



def test_paginate_slices_and_counts():
    items = list(range(10))
    assert paginate(items, 0, 4) == ([0, 1, 2, 3], 3)
    assert paginate(items, 2, 4) == ([8, 9], 3)


def test_paginate_clamps_both_ends_and_handles_empty():
    items = list(range(10))
    assert paginate(items, 99, 4) == ([8, 9], 3)      # overflow -> last page
    assert paginate(items, -5, 4) == ([0, 1, 2, 3], 3)
    assert paginate([], 3, 4) == ([], 1)              # always at least one page


def test_paginate_accepts_any_sequence():
    assert paginate(tuple("abcde"), 1, 2) == (["c", "d"], 3)


# ---- paginate_fav_first (characterization of the math two bots shared) ----

def test_fav_first_no_favorites_first_chunk():
    info = paginate_fav_first(list(range(10)), lambda x: False, 0, 4)
    assert info == {"page": 0, "items": [0, 1, 2, 3], "total_pages": 3,
                    "on_fav": False, "n_fav": 0}


def test_fav_first_favorites_get_their_own_first_page():
    favs = {2, 7}
    info0 = paginate_fav_first(list(range(10)), favs.__contains__, 0, 4)
    assert info0["on_fav"] and info0["items"] == [2, 7] and info0["n_fav"] == 2
    assert info0["total_pages"] == 3                  # 1 fav page + ceil(8/4)
    info1 = paginate_fav_first(list(range(10)), favs.__contains__, 1, 4)
    assert not info1["on_fav"] and info1["items"] == [0, 1, 3, 4]


def test_fav_first_clamps_overflow_page():
    info = paginate_fav_first(list(range(10)), lambda x: x == 1, 42, 4)
    assert info["page"] == 3 and info["items"] == [9]


def test_fav_first_empty_list_is_one_empty_page():
    assert paginate_fav_first([], lambda x: True, 0, 4) == {
        "page": 0, "items": [], "total_pages": 1, "on_fav": False, "n_fav": 0}


# ---- parse_page ----

@pytest.mark.parametrize("raw,expected", [("3", 3), ("-1", -1), ("x", 0), ("", 0), (None, 0), ("2.5", 0)])
def test_parse_page(raw, expected):
    assert parse_page(raw) == expected


def test_parse_page_custom_default():
    assert parse_page("junk", default=7) == 7


# ---- nav_row ----

def _cb(p):
    return f"pg:{p}"


def test_nav_row_none_on_single_page():
    for style in ("wrap", "edges", "arrows", "arrows_self", "chevrons", "labels"):
        assert nav_row(0, 1, _cb, style=style) is None


def test_nav_wrap_matches_hosts_and_countries_rows():
    assert nav_row(0, 3, _cb) == [
        {"text": "◀ Назад", "callback_data": "pg:2"},
        {"text": "1/3", "callback_data": "noop"},
        {"text": "Вперёд ▶", "callback_data": "pg:1"},
    ]
    assert nav_row(2, 3, _cb, style="wrap")[2] == {"text": "Вперёд ▶", "callback_data": "pg:0"}
    assert nav_row(0, 3, _cb, on_fav=True)[1] == {"text": "⭐ 1/3", "callback_data": "noop"}


def test_nav_edges_drops_buttons_at_the_ends():
    assert nav_row(0, 3, _cb, style="edges") == [
        {"text": "1/3", "callback_data": "noop"},
        {"text": "Дальше ▶", "callback_data": "pg:1"},
    ]
    assert nav_row(1, 3, _cb, style="edges") == [
        {"text": "◀ Назад", "callback_data": "pg:0"},
        {"text": "2/3", "callback_data": "noop"},
        {"text": "Дальше ▶", "callback_data": "pg:2"},
    ]
    assert nav_row(2, 3, _cb, style="edges") == [
        {"text": "◀ Назад", "callback_data": "pg:1"},
        {"text": "3/3", "callback_data": "noop"},
    ]


def test_nav_arrows_placeholders_are_inert():
    assert nav_row(0, 2, _cb, style="arrows", noop_cb="rs:noop") == [
        {"text": "·", "callback_data": "rs:noop"},
        {"text": "1/2", "callback_data": "rs:noop"},
        {"text": "▶", "callback_data": "pg:1"},
    ]
    assert nav_row(1, 2, _cb, style="arrows", noop_cb="md:noop") == [
        {"text": "◀", "callback_data": "pg:0"},
        {"text": "2/2", "callback_data": "md:noop"},
        {"text": "·", "callback_data": "md:noop"},
    ]


def test_nav_arrows_inert_keeps_glyphs_on_the_edges():
    assert nav_row(0, 2, _cb, style="arrows_inert", noop_cb="md:noop") == [
        {"text": "◀", "callback_data": "md:noop"},
        {"text": "1/2", "callback_data": "md:noop"},
        {"text": "▶", "callback_data": "pg:1"},
    ]
    assert nav_row(1, 2, _cb, style="arrows_inert", noop_cb="md:noop") == [
        {"text": "◀", "callback_data": "pg:0"},
        {"text": "2/2", "callback_data": "md:noop"},
        {"text": "▶", "callback_data": "md:noop"},
    ]
    assert nav_row(1, 3, _cb, style="arrows_inert") == nav_row(1, 3, _cb, style="arrows")


def test_nav_arrows_self_re_renders_current_page():
    assert nav_row(0, 2, _cb, style="arrows_self") == [
        {"text": "·", "callback_data": "pg:0"},
        {"text": "1/2", "callback_data": "pg:0"},
        {"text": "▶", "callback_data": "pg:1"},
    ]


def test_nav_chevrons_only_applicable_no_counter():
    assert nav_row(0, 3, _cb, style="chevrons") == [{"text": "›", "callback_data": "pg:1"}]
    assert nav_row(1, 3, _cb, style="chevrons") == [
        {"text": "‹", "callback_data": "pg:0"}, {"text": "›", "callback_data": "pg:2"}]
    assert nav_row(2, 3, _cb, style="chevrons") == [{"text": "‹", "callback_data": "pg:1"}]


def test_nav_labels_use_callers_text():
    row = nav_row(1, 3, _cb, style="labels", prev_label="⏫ Newer", next_label="📥 Older ↓")
    assert row == [{"text": "⏫ Newer", "callback_data": "pg:0"},
                   {"text": "📥 Older ↓", "callback_data": "pg:2"}]


def test_nav_unknown_style_refuses():
    with pytest.raises(ValueError):
        nav_row(0, 2, _cb, style="spiral")
