"""Tests for the small text helpers in tg_common.tg_util: esc, fill_bar,
strip_button_prefix, plural_ru, fmt_date_ru, SEP and the Russian tables. The
cases are the ones the bots' own suites pinned before the helpers moved here."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_util import (RU_MONTHS_GEN, RU_MONTHS_NOM, RU_MONTHS_SHORT,
                               RU_WEEKDAYS_FULL, RU_WEEKDAYS_SHORT, SEP, esc,
                               fill_bar, fmt_date_ru, plural_ru,
                               strip_button_prefix)


# ---- esc ----

def test_esc_escapes_the_three_telegram_chars_and_quotes_by_default():
    assert esc("a & b <c> d") == "a &amp; b &lt;c&gt; d"
    assert esc('"x"') == "&quot;x&quot;"
    assert esc(123) == "123"


def test_esc_none_policy_and_quote_off():
    assert esc(None) == ""
    assert esc(None, none="None") == "None"
    assert esc('"a" & <b>', quote=False) == '"a" &amp; &lt;b&gt;'


# ---- fill_bar ----

@pytest.mark.parametrize("pct,expected", [
    (0, "▱" * 12), (100, "▰" * 12), (50, "▰" * 6 + "▱" * 6),
    (-20, "▱" * 12), (250, "▰" * 12),
])
def test_fill_bar_defaults_and_clamping(pct, expected):
    assert fill_bar(pct) == expected


def test_fill_bar_custom_width_and_glyphs():
    assert fill_bar(50, width=8) == "▰▰▰▰▱▱▱▱"
    assert fill_bar(50.0, 12, filled="█", empty="░") == "██████░░░░░░"
    assert fill_bar(33, width=16, filled="█", empty="░") == "█████░░░░░░░░░░░"


# ---- strip_button_prefix ----

def test_strip_prefix_default_rule():
    assert strip_button_prefix("📁 /sources") == "/sources"
    assert strip_button_prefix("🏥 фарма") == "фарма"
    assert strip_button_prefix("🏗 /build") == "/build"
    assert strip_button_prefix("/plain") == "/plain"
    assert strip_button_prefix("hello there") == "hello there"
    assert strip_button_prefix("   ") == ""
    assert strip_button_prefix("5 things to fix") == "things to fix"   # digit token has no letter


def test_strip_prefix_commands_only_rule():
    assert strip_button_prefix("🆕 /new", commands_only=True) == "/new"
    assert strip_button_prefix("🏥 фарма", commands_only=True) == "🏥 фарма"
    assert strip_button_prefix("5 things to fix", commands_only=True) == "5 things to fix"
    assert strip_button_prefix("❗ важно", commands_only=True) == "❗ важно"
    assert strip_button_prefix("/plain", commands_only=True) == "/plain"


# ---- plural_ru ----

@pytest.mark.parametrize("n,expected", [
    (1, "день"), (2, "дня"), (4, "дня"), (5, "дней"), (11, "дней"), (12, "дней"),
    (14, "дней"), (21, "день"), (22, "дня"), (25, "дней"), (101, "день"),
    (111, "дней"), (0, "дней"), (-3, "дня"),
])
def test_plural_ru(n, expected):
    assert plural_ru(n, "день", "дня", "дней") == expected


# ---- fmt_date_ru ----

def test_fmt_date_ru():
    assert fmt_date_ru("2026-06-03") == "03.06.2026"
    assert fmt_date_ru(None) == "—"
    assert fmt_date_ru("") == "—"
    assert fmt_date_ru("", empty="") == ""
    assert fmt_date_ru("not-a-date") == "not-a-date"


# ---- tables and the separator ----

def test_tables_shape():
    assert SEP == "━" * 15
    assert len(RU_WEEKDAYS_SHORT) == len(RU_WEEKDAYS_FULL) == 7
    assert len(RU_MONTHS_SHORT) == len(RU_MONTHS_NOM) == len(RU_MONTHS_GEN) == 12
    assert RU_WEEKDAYS_SHORT[0] == "пн" and RU_WEEKDAYS_FULL[6] == "воскресенье"
    assert RU_MONTHS_SHORT[4] == "мая" and RU_MONTHS_NOM[0] == "Январь" and RU_MONTHS_GEN[5] == "июня"
