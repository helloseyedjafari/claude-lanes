"""The session picker: the key handling without a terminal, and the whole thing under a pty."""

from __future__ import annotations

import ast
import curses
import fcntl
import os
import select
import shutil
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

from lanes import picker
from lanes.picker import Outcome, Step
from support import with_src_on_path


# --- the key handling --------------------------------------------------------------------


def move(index: int) -> Step:
    return Step(Outcome.MOVE, index)


@pytest.mark.parametrize("key", [curses.KEY_DOWN, ord("j")])
def test_down_moves_to_the_next_row(key):
    assert picker.step(0, 3, key) == move(1)
    assert picker.step(1, 3, key) == move(2)


@pytest.mark.parametrize("key", [curses.KEY_UP, ord("k")])
def test_up_moves_to_the_previous_row(key):
    assert picker.step(2, 3, key) == move(1)
    assert picker.step(1, 3, key) == move(0)


def test_down_stays_on_the_last_row_and_up_on_the_first():
    assert picker.step(2, 3, curses.KEY_DOWN) == move(2)  # no wrap-around
    assert picker.step(0, 3, curses.KEY_UP) == move(0)
    assert picker.step(0, 1, curses.KEY_DOWN) == move(0)
    assert picker.step(0, 1, curses.KEY_UP) == move(0)


def test_home_and_end_jump_to_the_first_and_last_row():
    assert picker.step(1, 5, curses.KEY_HOME) == move(0)
    assert picker.step(1, 5, curses.KEY_END) == move(4)


@pytest.mark.parametrize("key", [ord("\n"), ord("\r"), curses.KEY_ENTER])
def test_enter_chooses_the_selected_row(key):
    assert picker.step(1, 3, key) == Step(Outcome.CHOOSE, 1)


@pytest.mark.parametrize("key", [ord("q"), 27])
def test_q_and_escape_cancel(key):
    assert picker.step(1, 3, key).outcome is Outcome.CANCEL


@pytest.mark.parametrize("key", [ord("x"), ord(" "), curses.KEY_LEFT, curses.KEY_RESIZE, -1])
def test_any_other_key_leaves_the_selection_where_it_was(key):
    assert picker.step(1, 3, key) == move(1)


def test_a_selection_past_the_end_is_pulled_back_onto_a_row():
    assert picker.step(7, 3, ord("x")) == move(2)  # the list got shorter under it
    assert picker.step(0, 0, curses.KEY_DOWN) == move(0)  # nothing to choose from


# --- scrolling and cutting lines ---------------------------------------------------------


def test_the_window_stays_put_while_the_selection_is_inside_it():
    assert picker.first_visible(top=2, index=3, visible=4, count=10) == 2
    assert picker.first_visible(top=2, index=5, visible=4, count=10) == 2


def test_the_window_follows_the_selection_down_and_up():
    # The row is the last one shown, then the first one shown.
    assert picker.first_visible(top=0, index=6, visible=4, count=10) == 3
    assert picker.first_visible(top=5, index=2, visible=4, count=10) == 2


def test_the_window_always_shows_at_least_one_row():
    assert picker.first_visible(top=0, index=4, visible=0, count=10) == 4


def test_the_window_does_not_leave_blank_lines_below_the_last_row():
    # The screen grew (or the list shrank) while the window was scrolled down.
    assert picker.first_visible(top=3, index=3, visible=10, count=4) == 0
    assert picker.first_visible(top=6, index=9, visible=4, count=10) == 6


def test_fit_cuts_a_line_to_the_width():
    assert picker.fit("abcdef", 4) == "abcd"
    assert picker.fit("abc", 4) == "abc"
    assert picker.fit("abc", 0) == ""


def test_fit_counts_a_wide_character_as_two_cells_and_a_combining_one_as_none():
    assert picker.fit("日本語", 4) == "日本"
    assert picker.fit("日本語", 5) == "日本"  # the third would need cells 5 and 6
    assert picker.fit("ééé", 2) == "éé"


def test_fit_keeps_the_symbols_the_status_table_uses():
    assert picker.fit("⚠ quiet 18m · ↑/↓", 20) == "⚠ quiet 18m · ↑/↓"


# --- pick without a real terminal --------------------------------------------------------


def test_pick_with_nothing_to_choose_from_opens_no_screen(monkeypatch):
    monkeypatch.setattr(curses, "wrapper", lambda *a, **k: pytest.fail("must not draw"))

    assert picker.pick("HEAD", [], "hint") is None


def test_ctrl_c_cancels_without_a_traceback(monkeypatch):
    def interrupted(function, *args):
        raise KeyboardInterrupt

    monkeypatch.setattr(curses, "wrapper", interrupted)

    assert picker.pick("HEAD", ["a", "b"], "hint") is None


# --- the whole picker under a pseudo-terminal --------------------------------------------

TIMEOUT_SECONDS = 15.0

CHILD = """
import sys
from lanes import picker

rows = ["alpha", "bravo", "charlie", "delta"]
result = picker.pick("HEAD", rows, "↑/↓ choose · enter attach · q cancel")
with open(sys.argv[1], "w", encoding="utf-8") as out:
    out.write(repr(result))
"""

DOWN = b"\x1bOB"  # what a terminal sends for the down arrow once curses has switched on keypad mode
UP = b"\x1bOA"


class PtyRun:
    """A child that runs `picker.pick` on a pseudo-terminal the test types into."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        argv: list[str] | None = None,
        env: dict[str, str] | None = None,
        rows: int = 24,
        columns: int = 80,
    ) -> None:
        self.result_file = tmp_path / "result.txt"
        self.seen = b""
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
        self.master = master
        child_env = with_src_on_path(
            {**os.environ, "TERM": "xterm-256color", "LC_ALL": "en_US.UTF-8", **(env or {})}
        )
        child_env.pop("ESCDELAY", None)
        try:
            self.child = subprocess.Popen(
                argv or [sys.executable, "-c", CHILD, str(self.result_file)],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=child_env,
                close_fds=True,
            )
        finally:
            os.close(slave)

    def read_until(self, text: bytes) -> None:
        """Drain what the child drew until `text` appears: the picker is up and takes keys."""
        deadline = time.monotonic() + TIMEOUT_SECONDS
        while text not in self.seen:
            if time.monotonic() > deadline:
                pytest.fail(f"the picker never drew {text!r}; it drew {self.seen!r}")
            self.drain(0.1)

    def drain(self, wait: float) -> None:
        ready, _, _ = select.select([self.master], [], [], wait)
        if ready:
            try:
                self.seen += os.read(self.master, 65536)
            except OSError:  # the child closed its end
                pass

    def type(self, data: bytes) -> None:
        os.write(self.master, data)

    def wait(self) -> int:
        """Wait for the child to exit and give back its exit status."""
        deadline = time.monotonic() + TIMEOUT_SECONDS
        while self.child.poll() is None:
            if time.monotonic() > deadline:
                pytest.fail(f"the child did not exit; it drew {self.seen!r}")
            self.drain(0.05)
        return self.child.returncode

    def finish(self) -> object:
        """Wait for the child to exit and give back what `picker.pick` returned in it."""
        assert self.wait() == 0, self.seen
        return ast.literal_eval(self.result_file.read_text(encoding="utf-8"))

    def close(self) -> None:
        if self.child.poll() is None:
            self.child.kill()
            self.child.wait()
        os.close(self.master)


@pytest.fixture
def pty_run(tmp_path):
    runs: list[PtyRun] = []

    def start(**kwargs) -> PtyRun:
        runs.append(PtyRun(tmp_path, **kwargs))
        return runs[-1]

    yield start
    for run in runs:
        run.close()


def test_down_down_enter_chooses_the_third_row(pty_run):
    run = pty_run()
    run.read_until(b"cancel")

    run.type(DOWN + DOWN + b"\r")

    assert run.finish() == 2


def test_the_screen_shows_the_header_the_rows_and_the_hint(pty_run):
    run = pty_run()
    run.read_until(b"cancel")

    run.type(b"q")
    run.finish()

    drawn = run.seen.decode("utf-8", errors="replace")
    hint = "↑/↓ choose · enter attach · q cancel"
    for text in ("HEAD", "alpha", "bravo", "charlie", "delta", hint):
        assert text in drawn


def test_j_and_k_move_and_enter_chooses(pty_run):
    run = pty_run()
    run.read_until(b"cancel")

    run.type(b"jjjk\r")

    assert run.finish() == 2


def test_up_at_the_top_stays_on_the_first_row(pty_run):
    run = pty_run()
    run.read_until(b"cancel")

    run.type(UP + UP + b"\r")

    assert run.finish() == 0


def test_q_cancels(pty_run):
    run = pty_run()
    run.read_until(b"cancel")

    run.type(b"q")

    assert run.finish() is None


def test_escape_cancels_at_once(pty_run):
    run = pty_run()
    run.read_until(b"cancel")
    started = time.monotonic()

    run.type(b"\x1b")

    assert run.finish() is None
    assert time.monotonic() - started < 0.9  # curses' own wait for more of a key is a second


def test_a_screen_too_small_to_draw_on_does_not_crash_and_still_takes_keys(pty_run):
    run = pty_run(rows=2, columns=8)
    run.drain(0.5)

    run.type(DOWN + DOWN + b"\r")

    assert run.finish() == 2


def test_more_rows_than_lines_scroll_to_keep_the_selection_in_view(pty_run):
    run = pty_run(rows=5)  # a header, two rows, a blank line and the hint
    run.read_until(b"cancel")

    run.type(DOWN + DOWN + DOWN)
    run.drain(0.5)
    run.type(b"\r")

    assert run.finish() == 3
    assert b"delta" in run.seen  # the last row was scrolled into view


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
def test_lanes_attach_without_a_name_attaches_to_the_session_that_was_picked(pty_run, tmp_path):
    # On a tmux socket of its own: the developer's lanes are never touched.
    socket = f"lanes-picker-test-{os.getpid()}"

    def tmux(*args: str) -> None:
        subprocess.run(["tmux", "-L", socket, *args], check=True, capture_output=True)

    try:
        tmux("-f", "/dev/null", "new-session", "-d", "-s", "alpha", "sleep 120")
        tmux("new-session", "-d", "-s", "bravo", "echo hello-from-bravo; sleep 120")
        run = pty_run(
            argv=[sys.executable, "-m", "lanes", "attach"],
            env={
                "LANES_TMUX_SOCKET": socket,
                "LANES_CONFIG": str(tmp_path / "config.toml"),
                "LANES_STATE_DIR": str(tmp_path / "state"),
                "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
            },
        )
        run.read_until(b"cancel")

        run.type(DOWN + b"\r")  # the sessions are listed by name: alpha, bravo

        run.read_until(b"hello-from-bravo")  # the picker is gone and tmux shows bravo
        run.type(b"\x02d")  # tmux's prefix key, then d: detach
        assert run.wait() == 0
        assert b"[detached (from session bravo)]" in run.seen
    finally:
        subprocess.run(["tmux", "-L", socket, "kill-server"], capture_output=True)
        folder = Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"
        (folder / socket).unlink(missing_ok=True)
