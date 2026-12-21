"""Shared chart rendering for the TG bots (PNG, in-memory) — tg_common.tg_chart.

One place for «данные как картинка»: a bot builds (labels, values), calls
bar(), and sends the returned PNG bytes via its sendPhoto transport (each bot
has its own send_photo_bytes; nothing touches disk here).

Colors follow the dataviz reference palette (pre-validated default): a single
series wears exactly one hue (categorical slot 1 blue) on the light chart
surface; chrome/ink come from the palette's chart-chrome table. Method rules
baked in: recessive hairline grid + muted axis, selective direct labels (the
max mark + the last mark only — never a number on every mark; exact values
belong in the bot's text view), one axis, no legend for a single series (the
title names it).

matplotlib is imported lazily inside bar() so bot startup and test suites never
pay its import cost. Host bots reach this module through a local tg_chart.py
shim (same sys.modules pattern as tg_auth / tg_admin / tg_logredact).

Typical use: a monthly-totals bar chart rendered on demand from a chat menu.
"""
from __future__ import annotations

import io

SURFACE = "#fcfcfb"      # light chart surface
SERIES1 = "#2a78d6"      # categorical slot 1 (blue)
INK = "#0b0b0b"          # primary ink (title)
INK2 = "#52514e"         # secondary ink (subtitle, direct labels)
MUTED = "#898781"        # axis tick labels
BASELINE = "#c3c2b7"     # x baseline
GRID = "#e1e0d9"         # hairline gridlines


def _label(value: float) -> str:
    """The number written on a bar: as short as ``%g`` makes it, but never in
    exponent form - a total of a million reads 1 234 568, not 1.23457e+06
    (a whole number, its thousands set apart by a space)."""
    text = f"{value:g}"
    return f"{value:,.0f}".replace(",", " ") if "e" in text else text


def bar(labels: list[str], values: list[float], title: str,
        subtitle: str = "", *, color: str = SERIES1) -> bytes:
    """Vertical single-series bar chart -> PNG bytes (in memory).
    Raises ValueError on empty `values` — nothing to chart (the caller shows
    its own «нет данных» text instead)."""
    if not values:
        raise ValueError("bar(): empty values — nothing to chart")
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    matplotlib.rcParams["font.family"] = ["Segoe UI", "DejaVu Sans"]
    n = len(values)
    fig, ax = plt.subplots(figsize=(9, 5), dpi=110)
    try:
        fig.patch.set_facecolor(SURFACE)
        ax.set_facecolor(SURFACE)

        ax.bar(range(n), values, width=0.82, color=color, zorder=3)

        # recessive chrome: hairline y-grid, baseline-only spines, muted ticks
        ax.grid(axis="y", color=GRID, linewidth=0.8, zorder=0)
        ax.set_axisbelow(True)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(BASELINE)
        ax.tick_params(axis="x", colors=MUTED, labelsize=11, length=0)
        ax.tick_params(axis="y", colors=MUTED, labelsize=10, length=0)
        ax.set_xticks(range(n), labels)

        # selective direct labels: the max bar and the most recent one
        marked = {max(range(n), key=lambda i: values[i]), n - 1}
        pad = max(values) * 0.02 if max(values) > 0 else 0.5
        for i in marked:
            ax.annotate(_label(values[i]), (i, values[i] + pad),
                        ha="center", va="bottom", fontsize=11, color=INK2,
                        zorder=4)

        fig.suptitle(title, x=0.07, y=0.97, ha="left", fontsize=15,
                     fontweight="bold", color=INK)
        if subtitle:
            ax.set_title(subtitle, loc="left", fontsize=11, color=INK2, pad=12)
        fig.tight_layout(rect=(0.02, 0.02, 0.99, 0.93))

        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        return buf.getvalue()
    finally:
        plt.close(fig)
