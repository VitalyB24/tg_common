"""Tests for tg_common.tg_chart — shared PNG bar chart (matplotlib lazy)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_chart


def test_bar_renders_png():
    png = tg_chart.bar(["Сен 25", "Окт 25", "Ноя 25"], [100.0, 250.0, 50.0],
                       "Заголовок", "подзаголовок")
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) > 5000                       # не пустышка


def test_bar_single_value_and_zeroes():
    # одна колонка и нулевые значения не должны ронять рендер (pad-гард)
    assert tg_chart.bar(["Янв"], [0.0], "t")[:8] == b"\x89PNG\r\n\x1a\n"
