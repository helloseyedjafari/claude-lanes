"""The real boundary: lanes driving the real `claude` CLI (Haiku) in real tmux, with the real hooks
and the real Haiku judge. It runs only with `LANES_E2E_REAL_CLAUDE=1`, and costs a few Haiku calls.

One scratch git repo, one lane, one manager. The lane's command makes a counter folder grow one
numbered file per run, asks the developer before the second file, and has nothing to do once the
third exists. So the test sees, with the real thing: a run finish and the session clear, a run
stop at a question, the developer's answer typed into the session finish it, and a run that finds
nothing to do. The test process may itself run under Claude Code; the sessions must start clean.

Whatever the test starts is removed at the end, failure included: the tmux server, every process
that still has the scratch folders as its working directory or in its command line, and the
scratch folders (and the transcripts Claude Code kept for them).
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from lanes import outside
from lanes.daemon import Daemon
from lanes.reports import list_reports
from lanes.state import (
    LaneState,
    ManagerState,
    OutsideHold,
    OutsidePlan,
    SessionKind,
    StateStore,
)
from lanes.statusline import context_path
from lanes.tmux import Tmux, clean_env
from support import with_src_on_path, write_config

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("LANES_E2E_REAL_CLAUDE") != "1",
        reason="set LANES_E2E_REAL_CLAUDE=1 to run against the real claude (a few Haiku calls)",
    ),
    pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed"),
    pytest.mark.skipif(shutil.which("claude") is None, reason="claude is not installed"),
]

S = LaneState
LANE = "counter"
PROJECT = "scratch"
# The brief's command, reworded. Said the brief's way ("...Before creating 2.txt, ask me whether to
# continue"), Haiku read the whole command up front and asked in run 1, after 1.txt (twice: with
# and without "one file per run"). lanes handled that correctly (the judge called the run WAITING
# whatever its last line said), but the sequence this test is about needs the question to belong
# to run 2 alone. And it has to be a plain-text question: asked with Claude Code's question
# dialog it is a Notification, the lane stays RUNNING with an "asking:" note, and the run goes on
# when somebody picks an option, which is a different path from the one this test follows.
COMMAND = (
    "Look in counter/ and create the next numbered file N.txt (start at 1) and commit it with "
    "git on the current branch, in this folder; one file per run, then end the run without asking "
    "me anything. If counter/3.txt already exists there is nothing to do. The one exception: if "
    "the next file is 2.txt, do not create it yet; end the run with a plain-text question to me "
    "(no question tool or dialog) asking whether to continue, and create it only after I answer."
)
ANSWER = "yes, continue"
TOTAL_SECONDS = 360.0  # the whole test
STEP_SECONDS = 0.25
_counter = itertools.count()


class Unreadable(AssertionError):
    """A screen asks for something this test does not know how to answer."""


def accepting_keys(screen: str) -> list[str] | None:
    """The key presses that accept the confirmation prompt `screen` shows; None when it shows none.

    A confirmation lists its options above an "Enter to confirm" line, with a cursor on one of
    them, and the one that accepts ("Yes, I trust this folder", "Yes, I accept") is not always the
    one the cursor starts on (for the folder-trust question it starts on "No, exit"). The real
    screen has blank lines between its lines, so only the lines with text count. Raises
    `Unreadable` for a prompt with no accepting option.
    """
    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    # Claude Code has written the footer both as "Enter to confirm" and "enter to confirm".
    footer = next((i for i, line in enumerate(lines) if "enter to confirm" in line.lower()), None)
    if footer is None:
        return ["Enter"] if any("press enter to continue" in line.lower() for line in lines) else None
    cursor = next((i for i in range(footer - 1, -1, -1) if lines[i].startswith(("❯", ">"))), None)
    if cursor is None:
        raise Unreadable(f"a confirmation with no cursor I can find:\n{screen}")
    first = cursor  # the options above the cursor are short lines; the question is a long one
    while first > 0 and len(lines[first - 1]) <= 40:
        first -= 1
    names = [re.sub(r"^(?:[❯>]\s*)?(?:\d+[.)]\s*)?", "", text) for text in lines[first:footer]]
    accept = next((i for i, name in enumerate(names) if re.match(r"(?i)yes\b", name)), None)
    if accept is None:
        raise Unreadable(f"a confirmation with no accepting option I can find:\n{screen}")
    delta = accept - (cursor - first)
    return [*[("Down" if delta > 0 else "Up")] * abs(delta), "Enter"]


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def tail(path: Path, characters: int = 3000) -> str:
    return path.read_text(errors="replace")[-characters:] if path.exists() else "(none)"


class Rig:
    """A real daemon over real sessions, stepped from the test."""

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="lanes-real-")).resolve()
        self.repo = self.root / "repo"
        self.manager_dir = self.root / "manager"
        self.state_dir = self.root / "state"
        self.config = self.root / "config.toml"
        self.tmux = Tmux(socket=f"lanes-real-{os.getpid()}-{next(_counter)}")
        self.daemon: Daemon | None = None
        self.began = time.monotonic()
        self.deadline = self.began + TOTAL_SECONDS
        self.history: list[tuple[float, str]] = []  # (seconds, what changed)
        self.sessions: list[str] = []  # the lane's session ids, in the order they appeared
        self.answered: list[str] = []  # the confirmations the test answered, with the keys
        self._answered_at: dict[str, float] = {}
        self._prompt_seen_at: dict[str, float] = {}  # when a confirmation was first on screen
        self._last = {"lane": None, "manager": None}

    # -- setup

    def build(self, **lane: object) -> None:
        """The scratch repo and config. `lane` overrides the lane's config (its name, command)."""
        self.repo.mkdir()
        self.manager_dir.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        git(self.repo, "config", "user.name", "Lanes Test")
        git(self.repo, "config", "user.email", "lanes-test@example.invalid")
        git(self.repo, "config", "commit.gpgsign", "false")
        (self.repo / "README.md").write_text("A scratch folder for a lanes test.\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-q", "-m", "start")
        (self.repo / "counter").mkdir()  # empty: git has nothing to track in it yet
        write_config(
            self.config,
            project_path=self.repo,
            project_id=PROJECT,
            manager_cwd=self.manager_dir,
            lanes=[{"id": LANE, "command": COMMAND, "wake_on_commits": False, **lane}],
            claude="claude",
            defaults={
                "claude_args": '["--dangerously-skip-permissions", "--model", "haiku"]',
                "remote_control": "false",
                "keep_awake": "false",
                "clear_delay_seconds": "2",
                "poll_interval_seconds": "1",
                "start_timeout_seconds": "120",
            },
        )

    def start(self, holds=None) -> None:
        self.daemon = Daemon(
            self.config, self.state_dir, self.tmux, [sys.executable, "-m", "lanes"], holds=holds
        )
        self.daemon.startup()
        self.note("daemon started")

    # -- driving

    def note(self, what: str) -> None:
        self.history.append((round(time.monotonic() - self.began, 1), what))
        print(f"[{self.history[-1][0]:6.1f}s] {what}", flush=True)

    def state(self):
        return StateStore(self.state_dir / "state.json").load()

    def lane(self):
        return self.state().lanes[LANE]

    def tick(self) -> None:
        assert self.daemon is not None
        self.daemon.step()
        state = self.state()
        lane = state.lanes[LANE]
        for key, now in (("lane", f"{lane.state} runs={lane.runs}"), ("manager", state.manager.state)):
            if self._last[key] != now:
                self._last[key] = now
                self.note(f"{key}: {now}")
        if lane.session_id and lane.session_id not in self.sessions:
            self.sessions.append(lane.session_id)
            self.note(f"lane session {len(self.sessions)}: {lane.session_id}")
        starting = {
            LANE: lane.state is S.STARTING,
            "manager": state.manager.state is ManagerState.STARTING,
        }
        for name, is_starting in starting.items():
            if is_starting and name in self.tmux.sessions():
                self.answer_prompt(name)

    def answer_prompt(self, name: str, tmux: Tmux | None = None) -> None:
        """A session that is still starting may be at a first-run confirmation (the folder-trust
        question, for one): answer it the way a developer attaching to the session would. `tmux`
        is the server the session runs on, lanes' own by default."""
        tmux = tmux or self.tmux
        try:
            screen = tmux.capture(name)
        except Exception:  # the session may have just gone; the daemon deals with that
            return
        lowered = screen.lower()
        for sign in ("not logged in", "please run /login", "invalid api key"):
            if sign in lowered:
                raise Unreadable(f"{name} is not logged in to claude:\n{screen}")
        keys = accepting_keys(screen)
        if keys is None:
            self._prompt_seen_at.pop(name, None)
            return
        now = time.monotonic()
        # Claude Code draws a dialog a moment before it reads keys: a key sent at once is lost, and
        # Enter then picks the option the cursor started on ("No, exit" for the trust question).
        if now - self._prompt_seen_at.setdefault(name, now) < 1.5:
            return
        if now - self._answered_at.get(name, -10.0) < 3.0:
            return
        self._answered_at[name] = now
        pane = ["tmux", "-L", tmux.socket, "send-keys", "-t", f"={name}:"]
        for key in keys[:-1]:
            subprocess.run([*pane, key], check=True)
            time.sleep(0.3)
        # Press Enter only once the cursor is on the accepting option; otherwise try again later.
        for _ in range(10):
            try:
                if accepting_keys(tmux.capture(name)) == ["Enter"]:
                    break
            except Exception:
                return
            time.sleep(0.3)
        else:
            self.note(f"the cursor in {name} did not reach the accepting option; trying again")
            return
        subprocess.run([*pane, "Enter"], check=True)
        self.answered.append(f"{name}: {' '.join(keys)}")
        self.note(f"answered a confirmation in {name} with {' '.join(keys)}")

    def wait_for(self, predicate, what: str, timeout: float = TOTAL_SECONDS, fail_if=None) -> None:
        limit = min(self.deadline, time.monotonic() + timeout)
        self.note(f"waiting for {what}")
        while True:
            try:
                self.tick()
            except Unreadable as exc:
                raise AssertionError(f"while waiting for {what}: {exc}\n{self.diagnostics()}") from None
            if predicate():
                return
            if fail_if is not None and (problem := fail_if()):
                raise AssertionError(f"{problem} (waiting for {what})\n{self.diagnostics()}")
            if time.monotonic() > limit:
                raise AssertionError(f"timed out waiting for {what}\n{self.diagnostics()}")
            time.sleep(STEP_SECONDS)

    # -- reading

    def counter_files(self) -> list[str]:
        return sorted(path.name for path in (self.repo / "counter").glob("*"))

    def commits(self) -> list[str]:
        return git(self.repo, "log", "--format=%s").splitlines()

    def judged(self) -> list[str]:
        path = self.state_dir / "judge.log"
        return path.read_text().splitlines() if path.exists() else []

    def diagnostics(self) -> str:
        parts = [f"timeline: {self.history[-40:]}", f"state: {self.state()}"]
        parts.append(f"confirmations answered: {self.answered}")
        for name in (LANE, "manager"):
            try:
                parts.append(f"--- screen of {name} ---\n{self.tmux.capture(name)}")
            except Exception as exc:
                parts.append(f"--- screen of {name}: unavailable ({exc})")
        for name in ("daemon.log", "hook-errors.log", "judge.log"):
            parts.append(f"--- {name} (tail) ---\n{tail(self.state_dir / name)}")
        try:
            parts.append(f"--- git log ---\n{git(self.repo, 'log', '--oneline')}")
        except Exception as exc:
            parts.append(f"--- git log unavailable: {exc}")
        parts.append(f"--- counter/ ---\n{self.counter_files()}")
        return "\n".join(parts)

    # -- cleanup

    def _pids(self) -> set[int]:
        """Processes that belong to this test: the scratch folder is in their command line or is
        their working directory (Claude Code sessions, hook commands, the judge)."""
        found: set[int] = set()
        listed = subprocess.run(["pgrep", "-f", str(self.root)], capture_output=True, text=True)
        found.update(int(pid) for pid in listed.stdout.split())
        if shutil.which("lsof"):
            cwds = subprocess.run(
                ["lsof", "-d", "cwd", "-Fpn"], capture_output=True, text=True, errors="replace"
            )
            pid = None
            for line in cwds.stdout.splitlines():
                if line.startswith("p"):
                    pid = int(line[1:])
                elif line.startswith("n") and pid is not None and line[1:].startswith(str(self.root)):
                    found.add(pid)
        found.discard(os.getpid())
        return found

    def shutdown(self) -> set[int]:
        """Stop everything the test started. Returns the processes that would not go."""
        try:
            if self.daemon is not None:
                self.daemon.close()
        finally:
            self.tmux.kill_server()
            socket = Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}" / self.tmux.socket
            socket.unlink(missing_ok=True)
        deadline = time.monotonic() + 10
        while (left := self._pids()) and time.monotonic() < deadline:
            time.sleep(0.5)
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.5)
        left = self._pids()
        self.forget_transcripts()
        shutil.rmtree(self.root, ignore_errors=True)
        return left

    def forget_transcripts(self) -> None:
        """Claude Code keeps a transcript folder per working directory under its config folder.
        Remove the ones for the scratch folders this test made, and only those."""
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        for folder in (self.repo, self.manager_dir):
            name = re.sub(r"[^A-Za-z0-9]", "-", str(folder))
            # A background session also leaves an empty folder for a worktree it never made
            # (`<repo>/.claude/worktrees/...`): the folders that start with the repo's.
            for kept in (config / "projects").glob(f"{name}*"):
                if kept.is_dir() and "lanes-real-" in kept.name:
                    shutil.rmtree(kept, ignore_errors=True)


def test_real_claude_lane_runs_clears_waits_and_runs_dry(monkeypatch):
    for name in ("LANES_LANE", "LANES_CONFIG", "LANES_STATE_DIR", "LANES_TMUX_SOCKET", "TMUX"):
        monkeypatch.delenv(name, raising=False)
    # Run as if started from inside a Claude Code session, whether or not this is one: lanes has
    # to keep that out of the sessions it starts.
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("PYTHONPATH", with_src_on_path(dict(os.environ))["PYTHONPATH"])

    rig = Rig()
    try:
        rig.build()
        rig.start()

        # Run 1: the session starts (a folder-trust question may come first), the command runs,
        # the run ends DONE, and the session is cleared for the next run.
        rig.wait_for(
            lambda: len(list_reports(rig.state_dir, LANE)) >= 1,
            "run 1 to end DONE",
            fail_if=lambda: (
                "run 1 waited on a question instead of finishing"
                if rig.lane().state is S.WAITING_ON_YOU
                else None
            ),
        )
        assert rig.counter_files() == ["1.txt"], rig.diagnostics()
        assert [path.name for path in list_reports(rig.state_dir, LANE)][0].endswith("-DONE.md")
        commits = rig.commits()
        assert len(commits) == 2 and commits[-1] == "start", rig.diagnostics()
        assert git(rig.repo, "status", "--porcelain") == "", rig.diagnostics()
        rig.wait_for(lambda: len(rig.sessions) >= 2, "the session to be cleared for run 2")
        assert rig.sessions[0] != rig.sessions[1]

        # Run 2: asks before creating 2.txt, and waits.
        rig.wait_for(
            lambda: rig.lane().state is S.WAITING_ON_YOU or len(list_reports(rig.state_dir, LANE)) >= 2,
            "run 2 to ask its question",
            fail_if=lambda: (
                "run 2 asked with a dialog instead of a plain-text question"
                if rig.lane().state is S.RUNNING and rig.lane().note.startswith("asking:")
                else None
            ),
        )
        waiting = rig.lane()
        assert waiting.state is S.WAITING_ON_YOU, f"run 2 did not wait\n{rig.diagnostics()}"
        assert waiting.runs == 2 and waiting.note, rig.diagnostics()
        assert "2.txt" not in rig.counter_files(), rig.diagnostics()
        assert len(list_reports(rig.state_dir, LANE)) == 1  # a question is not a finished run

        # The developer answers in the session; the run goes on and ends DONE.
        rig.tmux.type_line(LANE, ANSWER)
        rig.note(f"typed {ANSWER!r} into the lane")
        rig.wait_for(lambda: rig.lane().state is S.RUNNING, "the answer to start a turn", 60.0)
        rig.wait_for(
            lambda: len(list_reports(rig.state_dir, LANE)) >= 2,
            "run 2 to finish after the answer",
            fail_if=lambda: "the lane asked again" if rig.lane().state is S.WAITING_ON_YOU else None,
        )
        assert "2.txt" in rig.counter_files(), rig.diagnostics()

        # Run 3 creates 3.txt; run 4 finds nothing to do.
        rig.wait_for(
            lambda: rig.lane().state is S.NOTHING_TO_DO and rig.lane().runs >= 4,
            "run 4 to find nothing to do",
            fail_if=lambda: (
                "the lane waited on a question" if rig.lane().state is S.WAITING_ON_YOU
                else "a fifth run started" if rig.lane().runs > 4
                else None
            ),
        )

        record = rig.lane()
        assert record.runs == 4, rig.diagnostics()
        assert record.note, rig.diagnostics()  # why there was nothing to do
        assert rig.counter_files() == ["1.txt", "2.txt", "3.txt"], rig.diagnostics()
        assert git(rig.repo, "ls-files", "counter").splitlines() == [
            "counter/1.txt", "counter/2.txt", "counter/3.txt",
        ], rig.diagnostics()
        assert git(rig.repo, "status", "--porcelain") == "", rig.diagnostics()
        assert len(rig.commits()) >= 4, rig.diagnostics()
        reports = list_reports(rig.state_dir, LANE)
        assert len(reports) == 3 and all(path.name.endswith("-DONE.md") for path in reports)
        assert len(set(rig.sessions)) >= 4  # a fresh session for every run

        # The judge: a line per stop (the run 2 question and its continuation, three DONEs, the
        # empty run), four fields each, and never UNJUDGED.
        verdicts = [line.split(" ", 3) for line in rig.judged()]
        assert verdicts and all(len(fields) == 4 for fields in verdicts), rig.diagnostics()
        said = {fields[2] for fields in verdicts}
        assert {"DONE", "WAITING", "NOTHING_TO_DO"} <= said, f"{said}\n{rig.diagnostics()}"
        assert "UNJUDGED" not in said, rig.diagnostics()
        assert "Traceback" not in tail(rig.state_dir / "hook-errors.log", 10_000), rig.diagnostics()
        assert "Traceback" not in tail(rig.state_dir / "daemon.log", 10_000), rig.diagnostics()

        # The manager came up, heard that the project ran out of work, and is idle again.
        rig.wait_for(
            lambda: rig.state().manager.state is ManagerState.IDLE
            and rig.state().pending_notifications == []
            and rig.state().idle_notified.get(PROJECT) is True,
            "the manager to be idle with nothing left to hear",
            timeout=120.0,
        )
    finally:
        left = rig.shutdown()
    assert not left, f"processes left behind: {sorted(left)}"


# The developer's own session, started by hand outside lanes, in the lane's repo and named like
# the lane. Its one turn ends with the DONE marker, so the take-over's replay of that turn has a
# clear answer.
TAKEN_NAME = "taken lane"
# The background session's turn uses no tools. It runs under the developer's own settings, whose
# instructions can send a model that edits or commits into a worktree of its own and on to asking
# them a question; a reply alone always ends the turn.
BACKGROUND_PROMPT = (
    "Do not use any tools. Reply with one short sentence, and on the last line exactly: LANES: DONE"
)
DEV_PROMPT = (
    "Create the file counter/1.txt containing the text 1 and commit it with git on the current "
    "branch, in this folder. Then reply with one short sentence, and on the last line exactly: "
    "LANES: DONE"
)


def test_real_claude_takes_over_an_open_session(monkeypatch):
    """A session the developer opened by hand is taken over: lanes closes it once its turn has
    ended, resumes the same conversation in the lane, and classifies the turn it ended on."""
    for name in ("LANES_LANE", "LANES_CONFIG", "LANES_STATE_DIR", "LANES_TMUX_SOCKET", "TMUX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("PYTHONPATH", with_src_on_path(dict(os.environ))["PYTHONPATH"])

    rig = Rig()
    dev = Tmux(socket=f"lanes-dev-{os.getpid()}-{next(_counter)}")
    try:
        # The lane's own command only runs if the take-over goes wrong (a fresh start).
        rig.build(name=TAKEN_NAME, command="Reply with one line: wrong start. LANES: NOTHING TO DO")
        argv = ["claude", "--dangerously-skip-permissions", "--model", "haiku", "--name", TAKEN_NAME]
        dev.new("dev", rig.repo, argv, {})
        rig.note("the developer's session started")

        mine = []

        def dev_session():
            mine[:] = [
                s for s in outside.open_sessions(outside.claude_sessions_dir())
                if s.cwd.resolve() == rig.repo and s.name == TAKEN_NAME
            ]
            return mine[0] if mine else None

        def dev_ready() -> bool:
            rig.answer_prompt("dev", dev)
            session = dev_session()
            return session is not None and session.status == "idle" and "dev" in dev.sessions()

        _wait(rig, dev_ready, "the developer's session to be ready", 120.0)
        time.sleep(2)  # the prompt box takes keys a moment after the record says idle
        dev.type_line("dev", DEV_PROMPT)
        rig.note("typed the developer's prompt")
        _wait(
            rig,
            lambda: rig.counter_files() == ["1.txt"]
            and (s := dev_session()) is not None
            and s.status == "idle",
            "the developer's turn to end",
            180.0,
        )
        session = dev_session()
        assert session is not None

        hold = OutsideHold(
            plan=OutsidePlan.TAKE_OVER,
            pid=session.pid,
            proc_start=session.proc_start,
            session_id=session.session_id,
            name=session.name,
            started_at=session.started_at,
        )
        rig.start(holds={LANE: hold})
        assert rig.lane().state is S.OUTSIDE, rig.diagnostics()

        rig.wait_for(
            lambda: not outside.pid_alive(session.pid),
            "lanes to close the developer's session",
            60.0,
        )
        rig.wait_for(
            lambda: len(list_reports(rig.state_dir, LANE)) >= 1,
            "the taken-over turn to be classified DONE",
            180.0,
            fail_if=lambda: (
                "the lane started fresh instead of resuming"
                if rig.sessions and rig.sessions[0] != session.session_id
                else "the lane waits on the developer" if rig.lane().state is S.WAITING_ON_YOU
                else None
            ),
        )
        assert rig.sessions[0] == session.session_id, rig.diagnostics()
        report = list_reports(rig.state_dir, LANE)[0]
        assert report.name.endswith("-DONE.md"), rig.diagnostics()
        assert "LANES: DONE" in report.read_text(), rig.diagnostics()
        assert rig.lane().runs == 1, rig.diagnostics()
        assert any(what.startswith("lane: DONE") for _, what in rig.history), rig.diagnostics()
    finally:
        dev.kill_server()
        left = rig.shutdown()
        assert not left, f"processes left behind: {left}"


def _wait(rig: Rig, predicate, what: str, timeout: float) -> None:
    """Wait for something before lanes runs (no daemon to step yet)."""
    limit = time.monotonic() + timeout
    rig.note(f"waiting for {what}")
    while not predicate():
        if time.monotonic() > limit:
            raise AssertionError(f"timed out waiting for {what}\n{rig.diagnostics()}")
        time.sleep(STEP_SECONDS)


def claude_cli(*args: str, cwd: Path | None = None, timeout: float = 90.0):
    """Run `claude <args>` the way a developer's shell does (not as a child of a Claude Code
    session: this test process may be one). The finished process, or None when it cannot run or
    takes too long."""
    try:
        return subprocess.run(
            ["claude", *args],
            check=False,
            cwd=cwd,
            env=clean_env(os.environ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def trust_the_folder(rig: Rig, dev: Tmux) -> None:
    """`claude --bg` refuses a folder that was never trusted, and has no dialog to ask in. Open
    an ordinary session in the repo, accept the trust question the way a developer would, wait
    until it is idle, and close it again: the folder stays trusted."""

    def mine() -> list[outside.OpenSession]:
        return [
            s for s in outside.open_sessions(outside.claude_sessions_dir())
            if s.cwd.resolve() == rig.repo
        ]

    dev.new(
        "dev", rig.repo,
        ["claude", "--dangerously-skip-permissions", "--model", "haiku"], {},
    )
    rig.note("a session to trust the folder started")

    def ready() -> bool:
        rig.answer_prompt("dev", dev)
        return any(s.status == "idle" for s in mine())

    _wait(rig, ready, "the folder to be trusted and the session idle", 120.0)
    pids = [s.pid for s in mine()]
    dev.kill("dev")
    _wait(rig, lambda: not any(outside.pid_alive(pid) for pid in pids), "that session to end", 30.0)


def test_real_claude_takes_over_a_background_session(monkeypatch):
    """A background session (`claude --bg`) the developer has working in the lane's repo is taken
    over: lanes waits until it is idle, ends it with `claude stop <job id>`, resumes the same
    conversation in the lane, and classifies the turn it ended on."""
    for name in ("LANES_LANE", "LANES_CONFIG", "LANES_STATE_DIR", "LANES_TMUX_SOCKET", "TMUX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("PYTHONPATH", with_src_on_path(dict(os.environ))["PYTHONPATH"])

    rig = Rig()
    dev = Tmux(socket=f"lanes-dev-{os.getpid()}-{next(_counter)}")
    job_id = ""
    try:
        # The lane's own command only runs if the take-over goes wrong (a fresh start).
        rig.build(name=TAKEN_NAME, command="Reply with one line: wrong start. LANES: NOTHING TO DO")
        trust_the_folder(rig, dev)

        started = claude_cli(
            "--bg", "--model", "haiku", "--dangerously-skip-permissions", BACKGROUND_PROMPT,
            cwd=rig.repo,
        )
        assert started is not None, "claude --bg did not return"
        found = re.search(r"backgrounded\s*\S*\s*([0-9a-f]{8})\b", started.stdout)
        assert found, f"claude --bg printed no job id: {started.stdout!r} {started.stderr!r}"
        job_id = found[1]
        rig.note(f"the developer's background session {job_id} started")

        def background_session():
            return next(
                (
                    s for s in outside.open_sessions(outside.claude_sessions_dir())
                    if s.kind is SessionKind.BACKGROUND and s.job_id == job_id
                ),
                None,
            )

        def turn_ended() -> bool:
            # Its turn has ended when it is idle and its transcript ends on its own answer.
            s = background_session()
            if s is None or s.status != "idle":
                return False
            projects = outside.claude_sessions_dir().parent / "projects"
            return any(
                outside.last_turn(path).end is outside.TurnEnd.STOP
                for path in projects.glob(f"*/{s.session_id}.jsonl")
            )

        _wait(rig, turn_ended, "the background session's turn to end", 180.0)
        session = background_session()
        assert session is not None
        assert session.cwd.resolve() == rig.repo, rig.diagnostics()
        record = outside.claude_sessions_dir() / f"{session.pid}.json"
        assert record.exists()

        hold = OutsideHold(
            plan=OutsidePlan.TAKE_OVER,
            pid=session.pid,
            proc_start=session.proc_start,
            session_id=session.session_id,
            name=session.name,
            started_at=session.started_at,
            kind=SessionKind.BACKGROUND,
            job_id=session.job_id,
        )
        rig.start(holds={LANE: hold})
        assert rig.lane().state is S.OUTSIDE, rig.diagnostics()

        rig.wait_for(
            lambda: not outside.pid_alive(session.pid),
            "lanes to stop the background session",
            60.0,
        )
        assert not record.exists(), "the stopped session's record is still there"
        rig.wait_for(
            lambda: len(list_reports(rig.state_dir, LANE)) >= 1,
            "the taken-over turn to be classified DONE",
            180.0,
            fail_if=lambda: (
                "the lane started fresh instead of resuming"
                if rig.sessions and rig.sessions[0] != session.session_id
                else "the lane waits on the developer" if rig.lane().state is S.WAITING_ON_YOU
                else None
            ),
        )
        assert rig.sessions[0] == session.session_id, rig.diagnostics()
        report = list_reports(rig.state_dir, LANE)[0]
        assert report.name.endswith("-DONE.md"), rig.diagnostics()
        assert "LANES: DONE" in report.read_text(), rig.diagnostics()
        assert rig.lane().runs == 1, rig.diagnostics()
        assert any(what.startswith("lane: DONE") for _, what in rig.history), rig.diagnostics()
    finally:
        dev.kill_server()
        if job_id:
            claude_cli("stop", job_id, timeout=30.0)  # a no-op once lanes has stopped it
        left = rig.shutdown()
        if job_id:
            # `claude stop` keeps the job's folder under `~/.claude/jobs` (and out of `claude
            # agents`); `claude rm` is what removes it.
            claude_cli("rm", job_id, timeout=30.0)
        assert not left, f"processes left behind: {left}"


def test_real_claude_status_line_reports_context(monkeypatch):
    """A lane's real session draws lanes' status line, Claude Code hands it the context window's
    figure, and `lanes status` shows that figure for the lane."""
    for name in ("LANES_LANE", "LANES_CONFIG", "LANES_STATE_DIR", "LANES_TMUX_SOCKET", "TMUX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("PYTHONPATH", with_src_on_path(dict(os.environ))["PYTHONPATH"])

    rig = Rig()
    try:
        # A run that has nothing to do ends NOTHING_TO_DO and leaves the session open.
        rig.build(command="Reply with one line saying there is nothing to do. LANES: NOTHING TO DO")
        rig.start()
        rig.wait_for(
            lambda: rig.lane().state is S.NOTHING_TO_DO,
            "the run to end with nothing to do",
            fail_if=lambda: "the lane waited on a question" if rig.lane().state is S.WAITING_ON_YOU else None,
        )
        session_id = rig.lane().session_id
        assert session_id, rig.diagnostics()

        figure_file = context_path(rig.state_dir, LANE)

        def figure() -> float | None:
            """The percentage the status line recorded for the lane's current session."""
            try:
                record = json.loads(figure_file.read_text())
            except (OSError, ValueError):
                return None
            used = record.get("used_percentage") if isinstance(record, dict) else None
            if (
                not isinstance(record, dict)
                or record.get("session_id") != session_id
                or isinstance(used, bool)
                or not isinstance(used, int | float)
            ):
                return None
            return float(used)

        rig.wait_for(lambda: figure() is not None, "the status line to record a context figure", 120.0)
        recorded = figure()
        assert recorded is not None and 0 <= recorded <= 100, rig.diagnostics()
        rig.note(f"the status line recorded {recorded}% of the context for session {session_id}")

        # `lanes status`, as a developer runs it, with this rig's config and state folder.
        env = {**clean_env(os.environ), "LANES_CONFIG": str(rig.config), "LANES_STATE_DIR": str(rig.state_dir)}

        def status(*args: str) -> str:
            done = subprocess.run(
                [sys.executable, "-m", "lanes", "status", *args],
                env=env, capture_output=True, text=True, timeout=60, check=True,
            )
            return done.stdout

        snapshot = json.loads(status("--json"))
        lane = next(item for item in snapshot["lanes"] if item["id"] == LANE)
        context = lane["context"]
        assert isinstance(context, int) and not isinstance(context, bool), (lane, rig.diagnostics())
        assert 0 <= context <= 100, (lane, rig.diagnostics())
        rig.note(f"lanes status shows {context}% for the lane")
        assert abs(context - (figure() or 0)) <= 1, (context, recorded, rig.diagnostics())
        row = next(line for line in status().splitlines() if line.startswith(LANE))
        assert f"{context}%" in row, (row, rig.diagnostics())
    finally:
        left = rig.shutdown()
    assert not left, f"processes left behind: {sorted(left)}"
