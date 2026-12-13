"""A full-screen list to choose one line from, with the arrow keys: what `lanes attach` shows
when it is not told which session to attach to.

Standard library only (`curses`). The key handling is `step`, a pure function; `pick` is a thin
loop that draws and feeds it keys.
"""

from __future__ import annotations

import curses
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, assert_never

ESCAPE = 27  # a lone Escape key press
_ESC_DELAY_MS = 25  # how long curses waits after Escape for the rest of an arrow key's bytes
_CHROME_LINES = 3  # the header, the blank line and the hint


class Outcome(StrEnum):
    MOVE = "MOVE"  # the selection is now `Step.index` (which may be where it was)
    CHOOSE = "CHOOSE"  # the row at `Step.index` was chosen
    CANCEL = "CANCEL"  # nothing was chosen


@dataclass(frozen=True)
class Step:
    outcome: Outcome
    index: int


def step(index: int, count: int, key: int) -> Step:
    """What a key press does to a list of `count` rows with row `index` selected. Moves stop at
    the ends (no wrap-around), and a key that means nothing leaves the selection where it was."""
    last = max(count - 1, 0)
    index = min(max(index, 0), last)
    if key in (curses.KEY_DOWN, ord("j")):
        return Step(Outcome.MOVE, min(index + 1, last))
    if key in (curses.KEY_UP, ord("k")):
        return Step(Outcome.MOVE, max(index - 1, 0))
    if key == curses.KEY_HOME:
        return Step(Outcome.MOVE, 0)
    if key == curses.KEY_END:
        return Step(Outcome.MOVE, last)
    if key in (ord("\n"), ord("\r"), curses.KEY_ENTER):
        return Step(Outcome.CHOOSE, index)
    if key in (ord("q"), ESCAPE):
        return Step(Outcome.CANCEL, index)
    return Step(Outcome.MOVE, index)


def first_visible(top: int, index: int, visible: int, count: int) -> int:
    """The first row to draw when `visible` of `count` rows fit and row `index` is selected: `top`
    (where the last draw started) unless that hides the selection or leaves blank lines under the
    last row."""
    visible = max(visible, 1)
    if index < top:
        top = index
    elif index >= top + visible:
        top = index - visible + 1
    return max(0, min(top, count - visible))


def _cells(char: str) -> int:
    """How many terminal cells a character takes: none for a combining one, two for a wide one."""
    if unicodedata.combining(char) or unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _width(text: str) -> int:
    return sum(_cells(char) for char in text)


def fit(text: str, width: int) -> str:
    """`text` cut so that it takes no more than `width` cells."""
    used = 0
    kept = []
    for char in text:
        cells = _cells(char)
        if used + cells > width:
            break
        kept.append(char)
        used += cells
    return "".join(kept)


def _draw(
    screen: Any, header: str, rows: Sequence[str], hint: str, index: int, top: int
) -> int:
    """Draw the list and give back the row it starts at. A line that does not fit on the screen
    is cut, and one below the screen is left out: a screen too small to draw on draws nothing."""
    height, width = screen.getmaxyx()
    # The last cell of the last line cannot be written to, so every line stops a cell short.
    room = max(width - 1, 0)
    visible = min(len(rows), max(height - _CHROME_LINES, 1))
    top = first_visible(top, index, visible, len(rows))

    def put(line: int, text: str, attribute: int = 0, *, fill: bool = False) -> None:
        if not 0 <= line < height:
            return
        cut = fit(text, room)
        if fill:
            cut += " " * (room - _width(cut))
        try:
            screen.addstr(line, 0, cut, attribute)
        except curses.error:
            pass

    try:
        screen.erase()
    except curses.error:
        pass
    put(0, header, curses.A_BOLD)
    for line, row in enumerate(rows[top : top + visible], start=1):
        selected = top + line - 1 == index
        put(line, row, curses.A_REVERSE if selected else 0, fill=selected)
    put(visible + 2, hint, curses.A_DIM)
    try:
        screen.refresh()
    except curses.error:
        pass
    return top


def _choose(screen: Any, header: str, rows: Sequence[str], hint: str) -> int | None:
    try:
        curses.curs_set(0)
    except curses.error:  # a terminal that cannot hide the cursor
        pass
    index = 0
    top = 0
    while True:
        top = _draw(screen, header, rows, hint, index, top)
        taken = step(index, len(rows), screen.getch())
        match taken.outcome:
            case Outcome.MOVE:
                index = taken.index
            case Outcome.CHOOSE:
                return taken.index
            case Outcome.CANCEL:
                return None
            case never:
                assert_never(never)


def pick(header: str, rows: Sequence[str], hint: str) -> int | None:
    """Show `header`, the `rows` and `hint` full screen and let the user choose a row with the
    arrow keys and Enter. Gives back the chosen row's index, or None when they cancelled (q, Esc
    or Ctrl-C) or there is nothing to choose from. The screen is restored before it returns."""
    if not rows:
        return None
    curses.set_escdelay(_ESC_DELAY_MS)
    try:
        return curses.wrapper(lambda screen: _choose(screen, header, rows, hint))
    except KeyboardInterrupt:
        return None
