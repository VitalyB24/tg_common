"""Page math and the navigation row for inline-keyboard lists (single source of truth).

Every bot pages its lists the same way - `total_pages = max(1, ceil(n / per))`,
the page clamped into range, one slice - and differs only in the navigation
row it draws under the list. Both halves live here:

  * paginate()            plain pages
  * paginate_fav_first()  favourites on their own first page, the rest in
                          chunks (the canon for lists with a star per row)
  * parse_page()          the page number out of callback data, default on junk
  * nav_row()             the navigation row in one of the shapes the bots use;
                          the callback format stays the caller's (`cb(page)`)

Row and grid construction stays with the caller: widths, labels and trailing
rows differ per list.
"""
from __future__ import annotations

from typing import Callable, Iterable, Sequence


def clamp_page(page: int, total_pages: int) -> int:
    """`page` pulled into 0..total_pages-1 - the value paginate() showed, for
    the buttons that carry the current page in their callback data."""
    return max(0, min(page, total_pages - 1))


def paginate(seq: Sequence, page: int, page_size: int) -> tuple[list, int]:
    """One page of `seq` and the number of pages (at least 1); `page` is clamped
    into range, so an overflowing page shows the last one (clamp_page() gives
    the page actually shown)."""
    total_pages = max(1, (len(seq) + page_size - 1) // page_size)
    page = clamp_page(page, total_pages)
    return list(seq[page * page_size:(page + 1) * page_size]), total_pages


def paginate_fav_first(items: Iterable, is_fav: Callable[[object], bool],
                       page: int, per: int) -> dict:
    """Favourites (is_fav(x) true) form page 0 on their own; the rest is chunked
    by `per` on the pages after it. Without favourites there is no favourites
    page. Returns {"page", "items", "total_pages", "on_fav", "n_fav"}; `page`
    comes back clamped into range."""
    items = list(items)
    favs = [x for x in items if is_fav(x)]
    rest = [x for x in items if not is_fav(x)]
    has_fav_page = len(favs) > 0
    rest_pages = (len(rest) + per - 1) // per
    total_pages = max(1, (1 if has_fav_page else 0) + rest_pages)
    page = max(0, min(page, total_pages - 1))
    on_fav = has_fav_page and page == 0
    if on_fav:
        slice_ = favs
    else:
        idx = page - (1 if has_fav_page else 0)
        slice_ = rest[idx * per: idx * per + per]
    return {"page": page, "items": slice_, "total_pages": total_pages,
            "on_fav": on_fav, "n_fav": len(favs)}


def parse_page(s, default: int = 0) -> int:
    """The page number out of a callback fragment; `default` for None or junk."""
    try:
        return int(s)
    except (TypeError, ValueError):
        return default


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


_NAV_STYLES = ("wrap", "edges", "arrows", "arrows_self", "arrows_inert", "chevrons", "labels")


def nav_row(page: int, total_pages: int, cb: Callable[[int], str], *,
            style: str = "wrap", noop_cb: str = "noop", on_fav: bool = False,
            prev_label: str = "", next_label: str = "") -> list[dict] | None:
    """The navigation row under a paged list, or None when there is one page.

    `cb(page)` builds the callback data of a page button, so each bot keeps its
    own callback format. Styles (each reproduces one of the bots' rows exactly):

      wrap         «◀ Назад» · «p/N» (or «⭐ p/N» when on_fav) · «Вперёд ▶», always
                   three cells, the edges wrap around; the counter is `noop_cb`
      edges        «◀ Назад» · «p/N» · «Дальше ▶», an edge button is dropped on
                   the first / last page; the counter is `noop_cb`
      arrows       «◀» · «p/N» · «▶», always three cells; an edge button becomes
                   a «·» placeholder; placeholders and the counter are `noop_cb`
      arrows_self  as arrows, but placeholders and the counter re-render the
                   current page (`cb(page)`) instead of `noop_cb`
      arrows_inert as arrows, but an edge button keeps its «◀» / «▶» glyph and
                   just points at `noop_cb`
      chevrons     «‹» · «›», only the applicable ones, no counter
      labels       `prev_label` · `next_label`, only the applicable ones, no
                   counter (e.g. «⏫ Newer» / «📥 Older ↓»)
    """
    if style not in _NAV_STYLES:
        raise ValueError(f"unknown nav_row style: {style!r}")
    if total_pages <= 1:
        return None
    counter = f"{page + 1}/{total_pages}"
    if style == "wrap":
        if on_fav:
            counter = "⭐ " + counter
        return [_btn("◀ Назад", cb((page - 1) % total_pages)),
                _btn(counter, noop_cb),
                _btn("Вперёд ▶", cb((page + 1) % total_pages))]
    has_prev = page > 0
    has_next = page < total_pages - 1
    if style == "edges":
        row = []
        if has_prev:
            row.append(_btn("◀ Назад", cb(page - 1)))
        row.append(_btn(counter, noop_cb))
        if has_next:
            row.append(_btn("Дальше ▶", cb(page + 1)))
        return row
    if style in ("arrows", "arrows_self", "arrows_inert"):
        inert = cb(page) if style == "arrows_self" else noop_cb
        prev_text, next_text = ("◀", "▶") if style == "arrows_inert" else ("·", "·")
        return [_btn("◀", cb(page - 1)) if has_prev else _btn(prev_text, inert),
                _btn(counter, inert),
                _btn("▶", cb(page + 1)) if has_next else _btn(next_text, inert)]
    if style in ("chevrons", "labels"):
        prev_text, next_text = ("‹", "›") if style == "chevrons" else (prev_label, next_label)
        row = []
        if has_prev:
            row.append(_btn(prev_text, cb(page - 1)))
        if has_next:
            row.append(_btn(next_text, cb(page + 1)))
        return row or None
    raise ValueError(f"unknown nav_row style: {style!r}")
