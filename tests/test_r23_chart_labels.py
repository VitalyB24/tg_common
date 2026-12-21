"""Tests for the numbers `tg_chart.bar` writes on its bars: the text of a
label - short, and never in exponent form - and the point it is anchored at.
The labels are read off the `annotate` calls, so nothing here looks at pixels."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_chart


@pytest.fixture
def labels(monkeypatch):
    """bar() for the given values -> {label text: the point it is anchored at}."""
    import matplotlib.axes

    seen: dict = {}
    real = matplotlib.axes.Axes.annotate

    def annotate(self, text, xy, *a, **kw):
        seen[text] = tuple(xy)
        return real(self, text, xy, *a, **kw)

    monkeypatch.setattr(matplotlib.axes.Axes, "annotate", annotate)

    def run(values):
        seen.clear()
        png = tg_chart.bar([str(i) for i in range(len(values))], values, "title")
        assert png[:4] == b"\x89PNG"
        return dict(seen)

    return run


# ---- the text ----------------------------------------------------------------------------

@pytest.mark.parametrize("value, text", [(1234567.89, "1 234 568"), (999999.5, "1 000 000"), (2500000, "2 500 000"),
                                         (1234567890.4, "1 234 567 890")],
                         ids=["millions", "half-below-a-million", "whole", "billions"])
def test_a_label_of_a_million_or_more_is_written_out_in_full(labels, value, text):
    assert list(labels([10.0, value])) == [text]


@pytest.mark.parametrize("value, text", [(1250.5, "1250.5"), (123456.78, "123457"), (12, "12"), (0.25, "0.25")],
                         ids=["decimal", "six-digits", "whole", "fraction"])
def test_a_smaller_label_stays_as_short_as_it_was(labels, value, text):
    assert list(labels([value / 2, value])) == [text]


# ---- the place ---------------------------------------------------------------------------

def test_a_label_sits_two_percent_of_the_tallest_bar_above_its_own(labels):
    seen = labels([50.0, 200.0, 100.0])
    assert set(seen) == {"200", "100"}                       # the tallest bar and the last one
    assert seen["200"] == pytest.approx((1, 204.0)) and seen["100"] == pytest.approx((2, 104.0))


def test_a_label_over_a_chart_without_height_sits_half_a_unit_up(labels):
    assert labels([0.0]) == {"0": (0, 0.5)}
