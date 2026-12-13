import itertools
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from lanes import tmux
from lanes.tmux import Tmux

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")

_counter = itertools.count()

# The program under test: appends each line it reads to the file named by its first argument.
ECHO_PROGRAM = (
    "import sys\n"
    "out = sys.argv[1]\n"
    "open(out, 'a').close()\n"
    "while True:\n"
    "    line = input()\n"
    "    with open(out, 'a') as handle:\n"
    "        handle.write(line + '\\n')\n"
)

# Writes its own argv and the environment variables the env tests care about, then waits.
REPORT_PROGRAM = (
    "import json, os, sys, time\n"
    "report = {'argv': sys.argv[2:], 'env': {k: os.environ.get(k) for k in "
    "('FOO', 'P', 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'LANES_LANE')}}\n"
    "open(sys.argv[1], 'w').write(json.dumps(report))\n"
    "time.sleep(60)\n"
)


def socket_file(socket: str) -> Path:
    return Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}" / socket


@pytest.fixture
def tmx():
    instance = Tmux(socket=f"lanes-test-{os.getpid()}-{next(_counter)}")
    yield instance
    instance.kill_server()
    socket_file(instance.socket).unlink(missing_ok=True)  # kill-server leaves the socket file behind


def wait_until(predicate, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


def read_lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def run_tmux(tmx: Tmux, *args: str) -> str:
    """A raw tmux command on the test's socket, the way a developer attached to a lane would type it."""
    result = subprocess.run(
        ["tmux", "-L", tmx.socket, *args],
        capture_output=True,
        encoding="utf-8",
        env=tmux.clean_env(os.environ),
        check=True,
    )
    return result.stdout


def pane_ids(tmx: Tmux, name: str) -> list[str]:
    return run_tmux(tmx, "list-panes", "-s", "-t", f"={name}", "-F", "#{pane_id}").split()


def in_mode(tmx: Tmux, pane: str) -> str:
    return run_tmux(tmx, "display-message", "-p", "-t", pane, "#{pane_in_mode}").strip()


def start_echo(tmx: Tmux, name: str, out: Path, cwd: Path) -> None:
    tmx.new(name, cwd, [sys.executable, "-c", ECHO_PROGRAM, str(out)], {})
    wait_until(out.exists)  # the program is running and about to read


def test_sessions_empty_without_server(tmx):
    assert tmx.sessions() == set()
    assert tmx.has("nothing") is False


def test_new_has_kill(tmx, tmp_path):
    out = tmp_path / "out.txt"
    start_echo(tmx, "one", out, tmp_path)
    assert tmx.has("one") is True
    assert tmx.has("two") is False
    assert tmx.sessions() == {"one"}

    tmx.kill("one")
    assert tmx.has("one") is False
    assert tmx.sessions() == set()


def test_kill_absent_is_a_noop(tmx, tmp_path):
    tmx.kill("ghost")  # no server at all
    start_echo(tmx, "one", tmp_path / "out.txt", tmp_path)
    tmx.kill("ghost")  # server up, no such session
    assert tmx.sessions() == {"one"}


def test_kill_server_without_server_is_a_noop(tmx):
    tmx.kill_server()


def test_session_targets_are_exact_not_prefixes(tmx, tmp_path):
    # tmux prefix-matches a bare `-t ab`. With only `ab-c` running, `ab` must not resolve to it.
    out = tmp_path / "out.txt"
    start_echo(tmx, "ab-c", out, tmp_path)
    assert tmx.has("ab") is False
    tmx.kill("ab")
    assert tmx.sessions() == {"ab-c"}
    assert tmx.attach_argv("ab")[-1] == "=ab"

    # The same goes for typing and capturing: they must not reach `ab-c` through `ab`.
    with pytest.raises(tmux.TmuxError):
        tmx.type_line("ab", "should not arrive")
    with pytest.raises(tmux.TmuxError):
        tmx.capture("ab")

    # Had either call reached `ab-c`, this line would arrive after the stray text.
    tmx.type_line("ab-c", "marker")
    assert wait_until(lambda: read_lines(out)) == ["marker"]


def test_type_line_delivers_exact_text(tmx, tmp_path):
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    text = 'say "hi" & $HOME; `x`'
    tmx.type_line("lane", text)
    assert wait_until(lambda: read_lines(out)) == [text]


@pytest.mark.parametrize("text", ["a;", ";", "a\\;", "a\\\\;", "a;b", "; a", "x ;", ";;"])
def test_type_line_semicolons_arrive_byte_for_byte(tmx, tmp_path, text):
    # tmux reads an argument that ends in `;` as a command separator.
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    tmx.type_line("lane", text)
    assert wait_until(lambda: read_lines(out)) == [text]


def test_type_line_leading_dash_is_text_not_a_flag(tmx, tmp_path):
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    tmx.type_line("lane", "-t foo")
    assert wait_until(lambda: read_lines(out)) == ["-t foo"]


@pytest.mark.parametrize("text", ["a\nb", "a\rb", "\n", "tail\n"])
def test_type_line_rejects_newline(tmx, tmp_path, text):
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    with pytest.raises(ValueError):
        tmx.type_line("lane", text)

    # Nothing of the rejected text was typed: the next line arrives alone.
    tmx.type_line("lane", "after")
    assert wait_until(lambda: read_lines(out)) == ["after"]


# Text typed into a lane is inert: no control character reaches the program as a key press.
@pytest.mark.parametrize(
    "text, arrives",
    [
        ("a\x03b", "ab"),  # Ctrl-C
        ("a\x15b", "ab"),  # Ctrl-U
        ("a\x1bb", "ab"),  # Escape
        ("a\x7fb", "ab"),  # DEL
        ("a\x00b", "ab"),  # NUL cannot even be passed to tmux
        ("a\x9bb", "ab"),  # C1 CSI
        ("\x03\x03/clear\x03", "/clear"),
        ("a\tb", "a b"),  # a tab would trigger completion
        ("say hi\\", "say hi"),  # a trailing backslash turns Enter into a newline in Claude Code
        ("say hi\\\\\\", "say hi"),
        ("a\\\x03", "a"),  # the backslash is trailing once the control character is gone
        ("\\", ""),
        ("a\\b", "a\\b"),  # a backslash inside the line is text
        ("C:\\dir\\ x", "C:\\dir\\ x"),
    ],
)
def test_type_line_text_is_inert(tmx, tmp_path, text, arrives):
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    tmx.type_line("lane", text)
    tmx.type_line("lane", "after")  # the program is still alive and reading
    assert wait_until(lambda: len(read_lines(out)) >= 2 and read_lines(out)) == [arrives, "after"]


@pytest.mark.parametrize("text", ["a\x03\nb", "\x15\r", "a\\\n", "\x00\n"])
def test_type_line_rejects_newline_before_stripping(tmx, tmp_path, text):
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    with pytest.raises(ValueError):
        tmx.type_line("lane", text)
    tmx.type_line("lane", "after")
    assert wait_until(lambda: read_lines(out)) == ["after"]


def test_type_line_leaves_copy_mode_first(tmx, tmp_path):
    # In copy mode send-keys feeds the text to copy mode's key bindings, not to the program.
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    pane = pane_ids(tmx, "lane")[0]
    run_tmux(tmx, "copy-mode", "-t", pane)
    assert in_mode(tmx, pane) == "1"

    tmx.type_line("lane", "hello there")

    assert wait_until(lambda: read_lines(out)) == ["hello there"]
    assert in_mode(tmx, pane) == "0"


def test_type_line_leaves_copy_mode_entered_before_the_submit_key(tmx, tmp_path, monkeypatch):
    # The developer scrolls between the text and Enter: Enter must still submit the line.
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    pane = pane_ids(tmx, "lane")[0]
    real_sleep = time.sleep

    def scroll_during_the_pause(seconds):
        monkeypatch.setattr(tmux.time, "sleep", real_sleep)  # once
        run_tmux(tmx, "copy-mode", "-t", pane)
        real_sleep(seconds)

    monkeypatch.setattr(tmux.time, "sleep", scroll_during_the_pause)
    tmx.type_line("lane", "hello there")
    assert wait_until(lambda: read_lines(out)) == ["hello there"]
    assert in_mode(tmx, pane) == "0"


def enter_modes(tmx: Tmux, pane: str, *modes: str) -> None:
    """Put the pane into these tmux modes, one on top of the other, as a developer could."""
    for mode in modes:
        run_tmux(tmx, mode, "-t", pane)


@pytest.mark.parametrize(
    ("modes", "depth"),
    [
        (("clock-mode",), "1"),
        (("copy-mode", "clock-mode"), "2"),
        (("copy-mode", "choose-tree"), "2"),
        (("copy-mode", "copy-mode"), "1"),  # a second copy-mode does not stack on the first
        (("choose-tree",), "1"),
    ],
)
def test_type_line_leaves_any_tmux_mode_first(tmx, tmp_path, modes, depth):
    # `send-keys -X cancel` fails in clock and tree mode ("not in a mode") and only pops one of
    # several stacked modes; `copy-mode -q` leaves all of them.
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    pane = pane_ids(tmx, "lane")[0]
    enter_modes(tmx, pane, *modes)
    assert in_mode(tmx, pane) == depth

    tmx.type_line("lane", "hello there")

    assert wait_until(lambda: read_lines(out)) == ["hello there"]
    assert in_mode(tmx, pane) == "0"


def test_type_line_leaves_a_mode_entered_before_the_submit_key(tmx, tmp_path, monkeypatch):
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    pane = pane_ids(tmx, "lane")[0]
    real_sleep = time.sleep

    def clock_during_the_pause(seconds):
        monkeypatch.setattr(tmux.time, "sleep", real_sleep)  # once
        enter_modes(tmx, pane, "copy-mode", "clock-mode")
        real_sleep(seconds)

    monkeypatch.setattr(tmux.time, "sleep", clock_during_the_pause)
    tmx.type_line("lane", "hello there")
    assert wait_until(lambda: read_lines(out)) == ["hello there"]
    assert in_mode(tmx, pane) == "0"


def test_leaving_modes_falls_back_to_cancel_where_copy_mode_has_no_q(monkeypatch):
    # tmux 3.0 and 3.1 reject `copy-mode -q`; there `send-keys -X cancel` still leaves copy mode.
    calls = []

    def fake_run(self, *args, absent_ok=False):
        calls.append(args)
        if args[0] == "display-message":
            return CompletedProcess(args, 0, stdout="1\n", stderr="")
        if args[0] == "copy-mode":
            raise tmux.TmuxError("usage: copy-mode [-Meu] [-t target-pane]")
        return CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(tmux.Tmux, "_run", fake_run)
    tmux.Tmux("lanes-test-unused")._leave_modes("%1")

    assert calls[-1] == ("send-keys", "-X", "-t", "%1", "cancel")


def test_type_line_does_not_touch_a_pane_that_is_not_in_a_mode(tmx, tmp_path):
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    tmx.type_line("lane", "one")
    tmx.type_line("lane", "two")
    assert wait_until(lambda: len(read_lines(out)) == 2 and read_lines(out)) == ["one", "two"]


def split_with_echo(tmx: Tmux, name: str, out: Path) -> str:
    """Split the session's window as a developer attached to it would. The new pane is active."""
    run_tmux(tmx, "split-window", "-t", f"={name}:", f"{shlex.quote(sys.executable)} -c "
             f"{shlex.quote(ECHO_PROGRAM)} {shlex.quote(str(out))}")
    wait_until(out.exists)
    return run_tmux(tmx, "display-message", "-p", "-t", f"={name}:", "#{pane_id}").strip()


def test_type_line_reaches_the_original_pane_when_the_developer_splits(tmx, tmp_path):
    original = tmp_path / "original.txt"
    splitted = tmp_path / "split.txt"
    start_echo(tmx, "lane", original, tmp_path)
    first = pane_ids(tmx, "lane")[0]

    active = split_with_echo(tmx, "lane", splitted)
    assert active != first  # the developer's pane is the one tmux would pick for `=lane:`

    tmx.type_line("lane", "for the lane")
    assert wait_until(lambda: read_lines(original)) == ["for the lane"]
    assert read_lines(splitted) == []


def test_type_line_leaves_copy_mode_of_the_original_pane_when_another_is_active(tmx, tmp_path):
    original = tmp_path / "original.txt"
    splitted = tmp_path / "split.txt"
    start_echo(tmx, "lane", original, tmp_path)
    first = pane_ids(tmx, "lane")[0]
    split_with_echo(tmx, "lane", splitted)
    run_tmux(tmx, "copy-mode", "-t", first)

    tmx.type_line("lane", "for the lane")

    assert wait_until(lambda: read_lines(original)) == ["for the lane"]
    assert in_mode(tmx, first) == "0"
    assert read_lines(splitted) == []


def test_capture_reads_the_original_pane_when_the_developer_splits(tmx, tmp_path):
    original = tmp_path / "original.txt"
    start_echo(tmx, "lane", original, tmp_path)
    tmx.type_line("lane", "marker-text-123")
    wait_until(lambda: "marker-text-123" in tmx.capture("lane"))

    split_with_echo(tmx, "lane", tmp_path / "split.txt")

    assert "marker-text-123" in tmx.capture("lane")


def test_the_original_pane_is_the_lowest_pane_number_not_the_first_in_text_order(tmx, tmp_path):
    # Pane ids only grow. %9 is the original and %10 the split: as text, "%10" sorts before "%9".
    # The server counts from %0 again once its last session is gone, so one session stays up.
    tmx.new("keeper", tmp_path, ["sleep", "60"], {})
    for index in range(8):
        tmx.new(f"burn-{index}", tmp_path, ["sleep", "60"], {})
    for index in range(8):
        tmx.kill(f"burn-{index}")
    original = tmp_path / "original.txt"
    splitted = tmp_path / "split.txt"
    start_echo(tmx, "lane", original, tmp_path)
    assert pane_ids(tmx, "lane") == ["%9"]
    assert split_with_echo(tmx, "lane", splitted) == "%10"

    tmx.type_line("lane", "for the lane")

    assert wait_until(lambda: read_lines(original)) == ["for the lane"]
    assert read_lines(splitted) == []


def test_capture_returns_the_screen(tmx, tmp_path):
    out = tmp_path / "out.txt"
    start_echo(tmx, "lane", out, tmp_path)
    tmx.type_line("lane", "marker-text-123")
    wait_until(lambda: "marker-text-123" in tmx.capture("lane"))


def test_env_reaches_process(tmx, tmp_path):
    report = tmp_path / "report.json"
    tmx.new(
        "lane",
        tmp_path,
        [sys.executable, "-c", REPORT_PROGRAM, str(report)],
        {"LANES_LANE": "lane-1", "FOO": "a b 'c' \"d\""},
    )
    seen = json.loads(wait_until(lambda: report.exists() and report.read_text()))
    assert seen["env"]["LANES_LANE"] == "lane-1"
    assert seen["env"]["FOO"] == "a b 'c' \"d\""


def test_env_value_ending_in_a_semicolon(tmx, tmp_path):
    report = tmp_path / "report.json"
    tmx.new("lane", tmp_path, [sys.executable, "-c", REPORT_PROGRAM, str(report)], {"P": "done;"})
    seen = json.loads(wait_until(lambda: report.exists() and report.read_text()))
    assert seen["env"]["P"] == "done;"


# tmux expands formats in the -c value, so `#S` and `#{pane_pid}` must reach the program as written.
@pytest.mark.parametrize("dirname", ["work dir", "semi;", "proj#S", "a##b", "x#{pane_pid}"])
def test_cwd_is_applied(tmx, tmp_path, dirname):
    workdir = tmp_path / dirname
    workdir.mkdir()
    out = tmp_path / "cwd.txt"
    program = "import os, sys, time\nopen(sys.argv[1], 'w').write(os.getcwd())\ntime.sleep(60)\n"
    tmx.new("lane", workdir, [sys.executable, "-c", program, str(out)], {})
    assert Path(wait_until(lambda: out.exists() and out.read_text())).resolve() == workdir.resolve()


def test_new_with_a_missing_cwd_raises_instead_of_starting_in_home(tmx, tmp_path):
    marker = tmp_path / "ran.txt"
    program = "import sys\nopen(sys.argv[1], 'w').write('ran')\n"
    argv = [sys.executable, "-c", program, str(marker)]

    with pytest.raises(tmux.TmuxError, match="working directory"):
        tmx.new("lane", tmp_path / "does-not-exist", argv, {})
    assert tmx.has("lane") is False

    a_file = tmp_path / "a-file"
    a_file.write_text("")
    with pytest.raises(tmux.TmuxError, match="working directory"):
        tmx.new("lane", a_file, argv, {})
    assert tmx.has("lane") is False
    assert not marker.exists()  # the program never ran, in $HOME or anywhere else


@pytest.mark.skipif(os.geteuid() == 0, reason="root can enter any directory")
def test_new_with_a_cwd_the_user_cannot_enter_raises(tmx, tmp_path):
    marker = tmp_path / "ran.txt"
    program = "import sys\nopen(sys.argv[1], 'w').write('ran')\n"
    closed = tmp_path / "closed"
    closed.mkdir()
    closed.chmod(0o600)  # listable, but not enterable
    try:
        with pytest.raises(tmux.TmuxError, match="working directory"):
            tmx.new("lane", closed, [sys.executable, "-c", program, str(marker)], {})
    finally:
        closed.chmod(0o700)
    assert tmx.has("lane") is False
    assert not marker.exists()  # not started in $HOME


def test_name_with_spaces_and_quotes_in_argv(tmx, tmp_path):
    report = tmp_path / "report.json"
    name = 'shop "x" planner'
    tmx.new(
        "lane",
        tmp_path,
        [sys.executable, "-c", REPORT_PROGRAM, str(report), "--name", name, "it's $HOME `x`", "ends;"],
        {},
    )
    seen = json.loads(wait_until(lambda: report.exists() and report.read_text()))
    assert seen["argv"] == ["--name", name, "it's $HOME `x`", "ends;"]


def test_lanes_run_with_a_clean_claude_environment(tmx, tmp_path, monkeypatch):
    # A fresh socket, so the tmux server starts under the patched environment.
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "x")
    monkeypatch.setenv("FOO", "bar")
    report = tmp_path / "report.json"
    tmx.new("lane", tmp_path, [sys.executable, "-c", REPORT_PROGRAM, str(report)], {})
    seen = json.loads(wait_until(lambda: report.exists() and report.read_text()))
    assert seen["env"]["FOO"] == "bar"
    assert seen["env"]["CLAUDECODE"] is None
    assert seen["env"]["CLAUDE_CODE_SESSION_ID"] is None


def test_lanes_run_without_the_lanes_variables_of_the_process_that_started_the_server(
    tmx, tmp_path, monkeypatch
):
    # A daemon started from inside a lane must not seed the tmux server with that lane's values.
    monkeypatch.setenv("LANES_LANE", "outer-lane")
    monkeypatch.setenv("LANES_STATE_DIR", str(tmp_path / "elsewhere"))
    first = tmp_path / "first.json"
    tmx.new("first", tmp_path, [sys.executable, "-c", REPORT_PROGRAM, str(first)], {})
    seen = json.loads(wait_until(lambda: first.exists() and first.read_text()))
    assert seen["env"]["LANES_LANE"] is None

    # What a lane is told explicitly still arrives.
    second = tmp_path / "second.json"
    tmx.new("second", tmp_path, [sys.executable, "-c", REPORT_PROGRAM, str(second)], {"LANES_LANE": "second"})
    seen = json.loads(wait_until(lambda: second.exists() and second.read_text()))
    assert seen["env"]["LANES_LANE"] == "second"


def test_clean_env_removes_exactly_the_claude_session_and_lanes_variables():
    scrubbed = [
        "CLAUDECODE",
        "CLAUDE_PID",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SSE_PORT",
        "CLAUDE_CODE_EXECPATH",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_SESSION",
        "CLAUDE_CODE_BRIDGE_URL",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_CHILD_PID",
        "CLAUDE_CODE_STARTER_X",
        "LANES_LANE",
        "LANES_STATE_DIR",
        "LANES_PROTOCOL",
        "LANES_TMUX_SOCKET",
    ]
    kept = [
        "PATH",
        "HOME",
        "FOO",
        "ANTHROPIC_API_KEY",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_USE_BEDROCK",
        "LANES",  # only the `LANES_` prefix
        "lanes_lane",  # names are case-sensitive
        "MY_LANES_X",
    ]
    environ = {name: "1" for name in scrubbed + kept}
    assert tmux.clean_env(environ) == {name: "1" for name in kept}
    assert environ == {name: "1" for name in scrubbed + kept}  # the input is not modified


def test_nothing_running_is_absent_not_an_error(tmx, tmp_path):
    # Never started: the socket file does not exist.
    tmx.kill("ghost")
    tmx.kill_server()
    assert tmx.has("ghost") is False
    assert tmx.sessions() == set()

    # Started and stopped: tmux leaves a stale socket file behind and says "no server running".
    start_echo(tmx, "one", tmp_path / "out.txt", tmp_path)
    tmx.kill_server()
    assert socket_file(tmx.socket).exists()
    assert tmx.has("one") is False
    assert tmx.sessions() == set()
    tmx.kill("one")
    tmx.kill_server()


def test_a_tmux_failure_that_is_not_absence_raises(tmx, tmp_path, monkeypatch):
    # tmux refuses a socket directory that other users can reach, whatever the platform.
    unsafe = tmp_path / "tmpdir" / f"tmux-{os.getuid()}"
    unsafe.mkdir(parents=True)
    unsafe.chmod(0o777)
    monkeypatch.setenv("TMUX_TMPDIR", str(unsafe.parent))

    with pytest.raises(tmux.TmuxError):
        tmx.has("lane")
    with pytest.raises(tmux.TmuxError):
        tmx.sessions()
    with pytest.raises(tmux.TmuxError):
        tmx.kill("lane")
    with pytest.raises(tmux.TmuxError):
        tmx.kill_server()


@pytest.mark.parametrize(
    "stderr",
    [
        "can't find session: lane\n",
        "no server running on /tmp/tmux-1000/lanes\n",
        "server exited unexpectedly\n",
        "error connecting to /private/tmp/tmux-501/lanes (No such file or directory)\n",
    ],
)
def test_tmux_wordings_for_absence(tmx, monkeypatch, stderr):
    monkeypatch.setattr(tmux.subprocess, "run", lambda command, **_: CompletedProcess(command, 1, "", stderr))
    assert tmx.has("lane") is False
    assert tmx.sessions() == set()
    tmx.kill("lane")
    tmx.kill_server()


@pytest.mark.parametrize(
    "stderr",
    [
        "error connecting to /tmp/tmux-1000/lanes (Permission denied)\n",
        "error connecting to /tmp/tmux-1000/lanes (Socket operation on non-socket)\n",
        "protocol version mismatch (client 8, server 9)\n",
        "",
    ],
)
def test_other_tmux_failures_are_errors(tmx, monkeypatch, stderr):
    monkeypatch.setattr(tmux.subprocess, "run", lambda command, **_: CompletedProcess(command, 1, "", stderr))
    with pytest.raises(tmux.TmuxError):
        tmx.has("lane")
    with pytest.raises(tmux.TmuxError):
        tmx.sessions()
    with pytest.raises(tmux.TmuxError):
        tmx.kill("lane")
    with pytest.raises(tmux.TmuxError):
        tmx.kill_server()


def test_attach_argv_targets_the_exact_session_on_the_private_socket(tmx):
    assert tmx.attach_argv("lane") == ["tmux", "-L", tmx.socket, "attach-session", "-t", "=lane"]
