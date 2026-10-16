"""Tests for tg_common.tg_util.strip_button_prefix: a first token made of
digits and signs (an IP address, a number, a date, a phone number) is content
and stays; only a token without any letter or digit - an emoji - is dropped;
a keycap (1️⃣ - a digit, # or * drawn with U+20E3) is an emoji and is dropped
too; the plain emoji cases and the commands_only rule are unchanged."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_util import strip_button_prefix

KEYCAP_1 = "1️⃣"       # 1️⃣
KEYCAP_HASH = "#️⃣"    # #️⃣
KEYCAP_2_BARE = "2⃣"        # 2⃣ (no variation selector)


# ---- a first token of digits and signs is content ----

def test_ip_like_first_token_is_kept():
    assert strip_button_prefix("10.0.0.1:8080 admin pw") == "10.0.0.1:8080 admin pw"


def test_leading_number_word_is_kept():
    assert strip_button_prefix("5 things to fix") == "5 things to fix"


def test_leading_date_is_kept():
    assert strip_button_prefix("2024-10-16 отчёт") == "2024-10-16 отчёт"


def test_single_digit_without_keycap_is_content():
    assert strip_button_prefix("1 пункт") == "1 пункт"


def test_leading_phone_number_is_kept():
    assert strip_button_prefix("+375291234567 позвонить") == "+375291234567 позвонить"


def test_leading_hash_number_is_kept():
    assert strip_button_prefix("#42 ticket") == "#42 ticket"


def test_leading_decimal_number_is_kept():
    assert strip_button_prefix("3.14 pi") == "3.14 pi"


def test_keycap_needs_a_single_base_character():
    # two digits under one U+20E3 are not a keycap sequence: digits stay content
    assert strip_button_prefix("12⃣ шаг") == "12⃣ шаг"


# ---- a keycap is an emoji, not a number ----

def test_keycap_digit_is_decoration():
    assert strip_button_prefix(KEYCAP_1 + " пункт") == "пункт"


def test_keycap_hash_is_decoration():
    assert strip_button_prefix(KEYCAP_HASH + " tag") == "tag"


def test_keycap_without_variation_selector_is_decoration():
    assert strip_button_prefix(KEYCAP_2_BARE + " шаг") == "шаг"


def test_lone_keycap_is_returned_as_is():
    assert strip_button_prefix(KEYCAP_1) == KEYCAP_1


# ---- emoji decoration and the commands_only rule are unchanged ----

def test_plain_emoji_decoration_is_still_dropped():
    assert strip_button_prefix("📁 /sources") == "/sources"
    assert strip_button_prefix("🏥 фарма") == "фарма"
    assert strip_button_prefix("🏗 /build") == "/build"
    assert strip_button_prefix("❗ важно") == "важно"
    assert strip_button_prefix("/plain") == "/plain"
    assert strip_button_prefix("hello there") == "hello there"
    assert strip_button_prefix("   ") == ""


def test_commands_only_rule_is_unchanged():
    assert strip_button_prefix("🆕 /new", commands_only=True) == "/new"
    assert strip_button_prefix("🏥 фарма", commands_only=True) == "🏥 фарма"
    assert strip_button_prefix("5 things to fix", commands_only=True) == "5 things to fix"
    assert strip_button_prefix("10.0.0.1:8080 /cmd", commands_only=True) == "10.0.0.1:8080 /cmd"
    assert strip_button_prefix("❗ важно", commands_only=True) == "❗ важно"
