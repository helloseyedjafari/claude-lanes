"""The `lanes` command line: one subcommand each, a thin front end over the daemon's inbox.

Commands that act on lanes write a command file into the inbox and wait for the daemon's reply.
`status` and `reports` only read files, so they work with the daemon stopped.

`lanes hook` runs for every hook event of every lane, and `lanes statusline` for every refresh of
every lane's status line, so they must start fast: this module imports only what those paths need
at the top, and each other command imports the rest (the daemon, tmux, argparse) when it runs.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, assert_never

from lanes import inbox, paths
from lanes.config import EXAMPLE_CONFIG, Config, ConfigError, load_config

if TYPE_CHECKING:
    import argparse

    from lanes.state import LaneRecord, OutsideHold
    from lanes.tmux import Tmux

SOCKET_ENV = "LANES_TMUX_SOCKET"  # lets tests (and the curious) keep off the `lanes` tmux socket
NOT_RUNNING = "lanes daemon isn't running (lanes start)"
_START_WAIT_SECONDS = 10.0
_NOTE_WIDTH = 70
_STATUS_HEADER = ("LANE", "STATE", "FOR", "CONTEXT", "ACTIVITY", "NOTE")
_PICKER_HINT = "↑/↓ choose · enter attach · q cancel"
_ASKING_NOTE = "asking: "  # how the machine starts a lane's note for a permission question
# Lanes in these states have no session of lanes' own open, so `lanes status` shows no context figure
# and nothing it is doing for them, whatever session has their old id now.
_NO_SESSION_OF_ITS_OWN = frozenset({"STOPPED", "CRASHED", "OUTSIDE"})

_DROP_WARNING = (
    "lanes drop {lane} ends the run that is waiting on you without answering it. Its last "
    "message is saved as a DROPPED report, then the lane clears and starts its next run.\n"
    "The dropped run may have left a worktree or branch behind, and the next run of \"the next "
    "plan\" may pick the same plan up again.\n"
    "Run it again with --yes to do that."
)


# --- small helpers -----------------------------------------------------------------------


def lanes_command() -> list[str]:
    """How a hook or a detached daemon runs lanes: the installed executable, else this Python."""
    installed = shutil.which("lanes")
    return [installed] if installed else [sys.executable, "-m", "lanes"]


def _tmux_socket() -> str:
    from lanes.tmux import DEFAULT_SOCKET

    return os.environ.get(SOCKET_ENV) or DEFAULT_SOCKET


def make_tmux() -> Tmux:
    from lanes.tmux import Tmux

    return Tmux(_tmux_socket())


def humanise(seconds: float) -> str:
    """How long ago, in one unit: 45s, 3m, 2h, 4d."""
    whole = max(0, int(seconds))
    if whole < 60:
        return f"{whole}s"
    minutes = whole // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h" if hours < 24 else f"{hours // 24}d"


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _roundtrip(
    state_dir: Path, command: str, target: str | None, text: str | None
) -> dict[str, Any] | None:
    """Send a command to the daemon and wait for its reply. None (after saying so) if none came."""
    command_id = inbox.write_command(state_dir, command, target, text)
    reply = inbox.wait_reply(state_dir, command_id)
    if reply is None:
        _err(f"no reply from the lanes daemon (see {state_dir}/daemon.log)")
    return reply


def _show(reply: dict[str, Any]) -> int:
    """Print a daemon reply: to stdout when it is ok, to stderr (and exit 1) when it is not."""
    ok = reply.get("ok") is True
    print(reply.get("message", ""), file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def _send(command: str, target: str | None = None, text: str | None = None) -> int:
    from lanes import daemon

    state_dir = paths.state_dir()
    if not daemon.lock_held(state_dir):
        _err(NOT_RUNNING)
        return 1
    reply = _roundtrip(state_dir, command, target, text)
    return 1 if reply is None else _show(reply)


# --- init, check-config ------------------------------------------------------------------


def _cmd_init(args: argparse.Namespace) -> int:
    path = paths.config_path()
    if path.exists() and not args.force:
        _err(f"{path} already exists (use --force to overwrite it)")
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    print(f"wrote {path}\nEdit it, then check it with: lanes check-config")
    return 0


def _cmd_check_config(args: argparse.Namespace) -> int:
    path = paths.config_path()
    try:
        cfg = load_config(path)
    except ConfigError as exc:
        _err(f"error: {exc}")
        if not path.exists():
            _err("create an example config with: lanes init")
        return 1
    print(f"config OK: {path}")
    for project in cfg.projects:
        branch = f", branch {project.branch}" if project.branch else ""
        print(f"project {project.id}: {project.path}{branch}")
        for lane in project.lanes:
            print(f"  lane {lane.id}: {lane.name}: {lane.command}")
    if cfg.manager.cwd is None:
        where = f"lanes' own folder: {paths.state_dir() / 'manager'}"
    else:
        where = str(cfg.manager.cwd)
    print(f"manager: {cfg.manager.name} (in {where})")
    return 0


# --- status ------------------------------------------------------------------------------


def _snapshot(state_dir: Path) -> dict[str, Any]:
    """What `lanes status` shows: the configured lanes with their saved state, and for each lane
    and the manager what Claude Code's own files say about its session (see `lanes.overview`)."""
    from lanes import daemon, outside, overview
    from lanes.state import LaneState, ManagerState, StateStore

    state = StateStore(state_dir / daemon.STATE_FILE).load()
    cfg: Config | None
    try:
        cfg = load_config(paths.config_path())
    except ConfigError as exc:
        _err(f"warning: {exc}")
        cfg = None
    if cfg is not None:
        known = [(lane.id, lane.name, lane.project_id) for lane in cfg.lanes()]
    else:
        known = []
    listed = {lane_id for lane_id, _, _ in known}
    known += [(lane_id, lane_id, "") for lane_id in state.lanes if lane_id not in listed]

    now = time.time()
    claude_dir = outside.claude_sessions_dir().parent
    records = overview.session_records(claude_dir / "sessions")
    folders = overview.project_folders(claude_dir / "projects")  # listed once, for every session

    def session_view(owner: str, session_id: str | None) -> dict[str, Any]:
        """What is known of one session: the fields a lane's entry and the manager's share.

        The context figure and what the session is doing belong to a session that is open now:
        Claude Code's record for it exists and its process is alive. A record a crash left behind,
        or none because the session ended or was replaced, shows neither. `status` is the open
        record's status word ("" when it has none), and None when the session is not open."""
        record = records.get(session_id) if session_id else None
        pid = record.get("pid") if record is not None else None
        status: str | None = None
        if (
            record is not None
            and isinstance(pid, int)
            and not isinstance(pid, bool)
            and outside.pid_alive(pid)
        ):
            word = record.get("status")
            status = word if isinstance(word, str) else ""
        return {
            "context": (
                overview.context_percent(state_dir, owner, session_id)
                if status is not None
                else None
            ),
            "last_activity": (
                overview.last_activity(session_id, claude_dir / "projects", folders)
                if session_id
                else None
            ),
            "doing": outside.status_label(status) if status else "",
            "status": status,
        }

    lanes = []
    for lane_id, name, project in known:
        rec = state.lanes.get(lane_id)
        seen = session_view(lane_id, rec.session_id if rec else None)
        lane_state = str(rec.state) if rec else "STOPPED"
        if rec is None or rec.state in _NO_SESSION_OF_ITS_OWN:
            # An open session with the lane's old id is someone else's now (the developer reopened
            # the conversation with `claude --resume`): its figure and status are not the lane's.
            seen = {**seen, "context": None, "doing": "", "status": None}
        note = rec.note if rec else ""
        # The machine writes "asking: ..." on a permission or elicitation notification and nothing
        # clears it when the developer answers, so a note that has outlived its question would have
        # `lanes status` (and the manager that reads it) say a working lane is waiting. Claude
        # Code's own word settles it: an open session that is not "waiting" is not asking.
        if (
            note.startswith(_ASKING_NOTE)
            and lane_state in (LaneState.RUNNING, LaneState.STOPPING)
            and seen["status"] is not None
            and seen["status"] != "waiting"
        ):
            note = ""
        lanes.append(
            {
                "id": lane_id,
                "name": name,
                "project": project,
                "state": lane_state,
                "since": rec.since if rec else None,
                "note": note,
                "next_command": rec.next_command if rec else None,
                "context": seen["context"],
                "last_activity": seen["last_activity"],
                "activity": overview.activity(
                    lane_state, rec.run_state if rec else None, seen["last_activity"], now
                ).value,
                "doing": seen["doing"],
            }
        )
    manager = state.manager
    manager_note = ""
    if manager.state is ManagerState.RETRYING and manager.retry_at is not None:
        from lanes.machine import retry_note

        manager_note = retry_note(manager.failures, manager.retry_at)
    # The manager's saved state holds no session id: its own status line recorded it. A manager
    # that was never launched has no launch time to tell its file from an earlier session's.
    seen = session_view("manager", overview.manager_session(state_dir, manager.last_launch or None))
    if manager.state is ManagerState.STOPPED:
        seen = {**seen, "context": None, "doing": "", "status": None}
    return {
        "daemon": "running" if daemon.lock_held(state_dir) else "stopped",
        "lanes": lanes,
        "manager": {
            "name": cfg.manager.name if cfg else "session manager",
            "state": str(manager.state),
            "since": manager.since or None,
            "note": manager_note,
            "context": seen["context"],
            "last_activity": seen["last_activity"],
            "activity": overview.Activity.NOT_RUNNING.value,
            "doing": seen["doing"],
        },
    }


def _status_rows(snapshot: dict[str, Any]) -> list[tuple[str, ...]]:
    """The cells of the table `lanes status` shows: the header, a row for each lane in order, then
    the manager's. The first cell is the name of the session the row is about (`manager` for the
    manager), which is what `lanes attach` takes."""
    from lanes.overview import Activity

    now = time.time()

    def age(since: float | None) -> str:
        return "-" if since is None else humanise(now - since)

    def note(text: str) -> str:
        text = " ".join(text.split())
        return text if len(text) <= _NOTE_WIDTH else text[: _NOTE_WIDTH - 3] + "..."

    def context(item: dict[str, Any]) -> str:
        return "-" if item["context"] is None else f"{item['context']}%"

    def activity(item: dict[str, Any]) -> str:
        last = item["last_activity"]
        if last is None:
            return "-"
        match Activity(item["activity"]):
            case Activity.ACTIVE:
                return f"{humanise(now - last)} ago"
            case Activity.QUIET:
                return f"⚠ quiet {humanise(now - last)}"
            case Activity.UNREAD | Activity.NOT_RUNNING:
                # NOT_RUNNING has no run to report on. UNREAD (a running lane whose transcript
                # cannot be found) has no `last`, so it returned above: this arm completes the match.
                return "-"
            case never:
                assert_never(never)

    def row(name: str, item: dict[str, Any]) -> tuple[str, ...]:
        return (
            name,
            item["state"],
            age(item["since"]),
            context(item),
            activity(item),
            note(item["note"]),
        )

    rows: list[tuple[str, ...]] = [_STATUS_HEADER]
    rows += [row(lane["id"], lane) for lane in snapshot["lanes"]]
    rows.append(row("manager", snapshot["manager"]))
    return rows


def _aligned(rows: list[tuple[str, ...]]) -> list[str]:
    """One line for each row, the columns padded to the widest cell of any of the rows (the last
    column is not padded)."""
    widths = [max(len(row[i]) for row in rows) for i in range(len(_STATUS_HEADER) - 1)]
    return [
        "  ".join([*(row[i].ljust(widths[i]) for i in range(len(widths))), row[-1]]).rstrip()
        for row in rows
    ]


def _table(snapshot: dict[str, Any], state_dir: Path) -> str:
    """The text of `lanes status`: a summary line, a table of the lanes and the manager, and the
    daemon line."""
    from lanes import daemon

    def words(state: str) -> str:
        return state.lower().replace("_", " ")

    lanes = snapshot["lanes"]
    manager = snapshot["manager"]
    counts: dict[str, int] = {}
    for lane in lanes:
        counts[lane["state"]] = counts.get(lane["state"], 0) + 1  # in the order the table has them
    summary = f"{len(lanes)} {'lane' if len(lanes) == 1 else 'lanes'}"
    if counts:
        summary += ": " + ", ".join(f"{count} {words(state)}" for state, count in counts.items())

    lines = [f"{summary} · manager {words(manager['state'])}"]
    lines += _aligned(_status_rows(snapshot))
    if snapshot["daemon"] == "running":
        pid = daemon.read_pid(state_dir)
        lines.append(f"daemon: running (pid {pid})" if pid else "daemon: running")
    else:
        lines.append("daemon: stopped")
    return "\n".join(lines)


def _print_status(state_dir: Path, as_json: bool = False) -> None:
    snapshot = _snapshot(state_dir)
    print(json.dumps(snapshot, indent=2) if as_json else _table(snapshot, state_dir))


def _cmd_status(args: argparse.Namespace) -> int:
    _print_status(paths.state_dir(), as_json=args.json)
    return 0


# --- start, stop and the lane commands ---------------------------------------------------


def _cmd_start(args: argparse.Namespace) -> int:
    import subprocess

    from lanes import daemon
    from lanes.state import holds_to_json

    state_dir = paths.state_dir()
    running = daemon.lock_held(state_dir)
    try:
        # A broken config is reported here, not in daemon.log or by a daemon that starts blind.
        cfg = load_config(paths.config_path())
    except ConfigError as exc:
        if not running:
            raise  # `main` reports it
        # The running daemon has its own copy of the config and could still launch its stopped
        # lanes, but without this one there is no way to look for the developer's open sessions,
        # and a lane started next to one is what the looking is for.
        _err(f"error: {exc}")
        _err(
            "lanes start needs a config it can read to look for your open Claude sessions "
            "first; fix it (lanes check-config), then start again"
        )
        return 1
    try:
        holds = _ask_about_open_sessions(args, cfg, state_dir, running)
    except KeyboardInterrupt:
        _err("lanes start cancelled")
        return 130
    holds_text = holds_to_json(holds) if holds else None

    if running:
        reply = _roundtrip(state_dir, "start", None, holds_text)
        if reply is None:
            return 1
        code = _show(reply)
        _print_status(state_dir)
        if code == 0:
            _warn_about_holds_not_kept(holds, state_dir)
        elif holds and "hold for" in str(reply.get("message", "")):
            # A daemon from before background sessions knows only the old keys of a hold.
            _err("a lanes daemon from an older version may be running: lanes stop, then lanes start")
        return code

    command = [*lanes_command(), "daemon"]
    if holds_text is not None:
        command += ["--holds", holds_text]
    log = open(state_dir / daemon.LOG_FILE, "ab")
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    finally:
        log.close()
    deadline = time.monotonic() + _START_WAIT_SECONDS
    while not daemon.lock_held(state_dir):
        if process.poll() is not None or time.monotonic() > deadline:
            _err(f"the lanes daemon did not start (see {state_dir}/daemon.log)")
            return 1
        time.sleep(0.05)
    if _roundtrip(state_dir, "status-ping", None, None) is None:  # answered once it has started up
        return 1
    _print_status(state_dir)
    _warn_about_holds_not_kept(holds, state_dir)
    return 0


def _warn_about_holds_not_kept(holds: dict[str, OutsideHold], state_dir: Path) -> None:
    """Say so for each lane that was held but is not OUTSIDE in what the daemon saved.

    A daemon answers only after saving its state, so this is what it did with the holds. One from
    before holds existed ignores them and launches the lane next to the session; so does a daemon
    that launchd or systemd started first (the one `lanes start` made then exits on the lock).
    Nothing is said when the state cannot be read: there is nothing to compare."""
    from lanes import outside
    from lanes.state import LaneState

    records = _saved_lanes(state_dir)
    for lane_id, hold in holds.items():
        rec = records.get(lane_id)
        if rec is None or rec.state is LaneState.OUTSIDE:
            continue
        # A session that closed while lanes was asking lets the held lane start at once: that is
        # the hold working, not a daemon that ignored it.
        if outside.pid_alive(hold.pid):
            _err(
                f'warning: {lane_id} was not held for your session "{hold.name}" '
                f"(state {rec.state}); a lanes daemon from an older version may be running: "
                "lanes stop, then lanes start"
            )


def _saved_lanes(state_dir: Path) -> dict[str, LaneRecord]:
    """The lane records the daemon last saved: none when the file is missing or unreadable (a state
    file the daemon cannot read is the daemon's to report)."""
    from lanes import daemon
    from lanes.state import StateStore

    try:
        return StateStore(state_dir / daemon.STATE_FILE).load().lanes
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _lanes_to_launch(cfg: Config, state_dir: Path, daemon_running: bool) -> list[str]:
    """The ids of the lanes this `lanes start` launches, from what the daemon last saved.

    A running daemon starts the lanes that are STOPPED. A new one launches every lane that has no
    tmux session and is not mid-run, paused or crashed, one with no record yet included."""
    from lanes.state import LaneState
    from lanes.tmux import TmuxError

    records = _saved_lanes(state_dir)
    if daemon_running:
        return [
            lane.id
            for lane in cfg.lanes()
            if lane.id in records and records[lane.id].state is LaneState.STOPPED
        ]
    try:
        alive = make_tmux().sessions()
    except (TmuxError, OSError):
        alive = set()  # no way to tell: ask about every lane a new daemon could launch
    # What `Daemon._reconcile` launches. The other states are mid-run, paused, crashed, or already
    # held for one of the developer's sessions.
    launched = {LaneState.STOPPED, LaneState.STARTING, LaneState.DONE, LaneState.NOTHING_TO_DO}
    return [
        lane.id
        for lane in cfg.lanes()
        if lane.id not in alive
        and (lane.id not in records or records[lane.id].state in launched)
    ]


def _ask_about_open_sessions(
    args: argparse.Namespace, cfg: Config, state_dir: Path, daemon_running: bool
) -> dict[str, OutsideHold]:
    """Find the developer's own sessions (interactive and background, with something in them) in the
    repos of the lanes about to launch, ask what to do with each (`--outside`, else `--dialog`,
    else the terminal, else wait), say what lanes will do, and return the holds the daemon is
    given. Nothing is printed when there are none to ask about."""
    from lanes import asking, outside
    from lanes.state import LaneState

    ids = _lanes_to_launch(cfg, state_dir, daemon_running)
    if not ids:
        return {}
    # A session an OUTSIDE lane already waits for is that lane's: offered to a second one, both
    # would close it and resume the same conversation.
    held = {
        rec.hold.pid
        for rec in _saved_lanes(state_dir).values()
        if rec.state is LaneState.OUTSIDE and rec.hold is not None
    }
    sessions_dir = outside.claude_sessions_dir()
    sessions = outside.open_sessions(sessions_dir, outside.lanes_pids(_tmux_socket()) | held)
    # A session whose conversation holds no prompt (a /clear, or nothing typed yet) has nothing to
    # take over or wait for: it is left out, so it neither gets a question nor stands between a
    # lane and the one session that has the work.
    sessions = [s for s in sessions if outside.has_prompt(s.session_id, sessions_dir)]
    found = outside.pair(cfg, ids, sessions)
    if args.outside is not None:
        choices = {lane_id: asking.Choice(args.outside) for lane_id in found.pairs}
    elif not found.pairs:
        choices = {}
    elif args.dialog:
        choices = asking.ask_dialog(found.pairs, cfg)
    elif sys.stdin is not None and sys.stdin.isatty():
        choices = asking.ask_tty(found.pairs, cfg)
    else:
        # Nobody can be asked, and closing a session or starting next to one unasked is worse than
        # waiting for it to end.
        choices = {lane_id: asking.Choice.WAIT for lane_id in found.pairs}
    for line in asking.summary(cfg, found.pairs, choices, found.unpaired):
        print(line)
    return asking.holds_for(found.pairs, choices)


def _cmd_stop(args: argparse.Namespace) -> int:
    return _send("stop_now" if args.now else "stop")


def _lane_command(command: str) -> Callable[[argparse.Namespace], int]:
    return lambda args: _send(command, args.target)


def _cmd_next(args: argparse.Namespace) -> int:
    return _send("next", args.target, " ".join(args.text))


def _cmd_drop(args: argparse.Namespace) -> int:
    if not args.yes:
        print(_DROP_WARNING.format(lane=args.target))
        return 1
    return _send("drop", args.target)


def _cmd_reload(args: argparse.Namespace) -> int:
    return _send("reload")


# --- install-skill, install-agent, install-raycast ---------------------------------------


def _cmd_install_skill(args: argparse.Namespace) -> int:
    from lanes import install

    try:
        print(install.install_skill())
    except OSError as exc:
        _err(f"error: {exc}")
        return 1
    return 0


def _cmd_install_agent(args: argparse.Namespace) -> int:
    from lanes import install

    try:
        print(install.install_agent())
    except (install.InstallError, OSError) as exc:
        _err(f"error: {exc}")
        return 1
    return 0


def _cmd_install_raycast(args: argparse.Namespace) -> int:
    from lanes import install

    try:
        scripts = install.install_raycast(args.dir)
    except (install.InstallError, OSError) as exc:
        _err(f"error: {exc}")
        return 1
    folder = scripts[0].parent
    print(folder)
    print(
        f"In Raycast: Settings → Extensions → + → Add Script Directory → {folder}. "
        "Then give each lanes command a hotkey."
    )
    print("Re-run this after moving lanes or changing PATH.")
    return 0


# --- reports, attach, daemon, hook -------------------------------------------------------


def _cmd_reports(args: argparse.Namespace) -> int:
    from lanes.reports import list_reports

    found = list_reports(paths.state_dir(), args.lane)
    if args.list:
        for path in found:
            print(path)
        return 0
    if not found:
        _err(f"no reports for {args.lane}")
        return 1
    text = found[0].read_text(encoding="utf-8")
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0


def _attach(tmux: Tmux, name: str) -> int:
    # Inside the developer's own tmux, TMUX would make the nested attach refuse.
    os.environ.pop("TMUX", None)
    argv = tmux.attach_argv(name)
    os.execvp(argv[0], argv)
    return 0  # only reached when exec is replaced, as in tests


def _on_a_terminal() -> bool:
    """Whether there is a person to ask: input and output are both a terminal."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _pick_and_attach(tmux: Tmux) -> int:
    """`lanes attach` without a name: list the running sessions the way `lanes status` does, in the
    same order (the lanes, the manager, then any other session of the lanes tmux), and attach to
    the one chosen. Nothing chosen is not an error."""
    running = tmux.sessions()
    if not running:
        _err("no lanes are running (lanes status shows what is)")
        return 1
    rows = _status_rows(_snapshot(paths.state_dir()))
    header, known = rows[0], rows[1:]
    known_names = {row[0] for row in known}
    listed = [row for row in known if row[0] in running]
    listed += [
        (name, *("-" for _ in header[1:])) for name in sorted(running) if name not in known_names
    ]
    if not _on_a_terminal():
        _err("name the session to attach to: lanes attach <name>")
        for row in listed:
            _err(f"  {row[0]}")
        return 1
    from lanes import picker

    lines = _aligned([header, *listed])
    chosen = picker.pick(lines[0], lines[1:], _PICKER_HINT)
    return 0 if chosen is None else _attach(tmux, listed[chosen][0])


def _cmd_attach(args: argparse.Namespace) -> int:
    from lanes.tmux import TmuxError

    tmux = make_tmux()
    try:
        if args.name is None:
            return _pick_and_attach(tmux)
        running = tmux.has(args.name)
    except TmuxError as exc:
        _err(f"error: {exc}")
        return 1
    if not running:
        _err(f"no session named {args.name} is running (lanes status shows what is)")
        return 1
    return _attach(tmux, args.name)


def _cmd_daemon(args: argparse.Namespace) -> int:
    from lanes import daemon
    from lanes.state import holds_from_json

    extra: dict[str, Any] = {}
    if args.holds is not None:
        try:
            extra["holds"] = holds_from_json(args.holds)
        except ValueError as exc:
            # `lanes start` made this text; one that does not read is not something to guess at.
            _err(f"error: --holds: {exc}")
            return 1
    runner = daemon.Daemon(
        paths.config_path(), paths.state_dir(), make_tmux(), lanes_command(), **extra
    )
    try:
        runner.startup()
    except daemon.AlreadyRunning as exc:
        # Exit 0: launchd (`SuccessfulExit: false`) and systemd (`Restart=on-failure`) restart a
        # daemon that fails, and a second daemon would fail on the lock again and again.
        _err(str(exc))
        return 0
    return runner.run_forever()


def _cmd_hook(args: argparse.Namespace) -> int:
    return _run_hook(args.event)


def _run_hook(event: str) -> int:
    """`lanes hook <EventName>`: record the event, and print Claude Code's block decision if any.

    It never breaks a session: whatever fails, even the imports, goes to hook-errors.log and the
    exit status is 0 with nothing printed.
    """
    try:
        from lanes.hook import run_hook

        try:
            stdin_text = sys.stdin.read()
        except Exception:
            stdin_text = ""
        code, output = run_hook(event, stdin_text, os.environ)
    except Exception:
        _log_hook_failure(event)
        return 0
    if output:
        sys.stdout.write(output)
        sys.stdout.flush()
    return code


def _cmd_statusline(args: argparse.Namespace) -> int:
    return _run_statusline()


def _run_statusline() -> int:
    """`lanes statusline`: record Claude Code's context figure for this session, and print the
    status line.

    It never breaks a session: whatever fails, even the import, prints nothing and the exit status
    is 0. Unlike a hook failure it is not logged: it runs after nearly every message, and a log
    line for each would fill the disk."""
    try:
        from lanes.statusline import run_statusline

        try:
            stdin_text = sys.stdin.read()
        except Exception:
            stdin_text = ""
        line = run_statusline(stdin_text, os.environ, time.time())
        if line:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
    except Exception:
        pass
    return 0


def _log_hook_failure(event: str) -> None:
    try:
        import traceback

        root = Path(os.environ.get("LANES_STATE_DIR") or paths.state_dir()).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        # The same file lanes.hook writes to; that module is the one that may have failed to import.
        with open(root / "hook-errors.log", "a", encoding="utf-8") as log:
            log.write(f"{event}: the hook failed to start\n{traceback.format_exc()}\n")
    except Exception:
        pass


# --- the parser --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    import argparse

    parser = argparse.ArgumentParser(
        prog="lanes", description="Keeps Claude Code sessions running one command after another."
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name: str, help: str, handler: Callable[[argparse.Namespace], int]):
        sub = commands.add_parser(name, help=help, description=help)
        sub.set_defaults(handler=handler)
        return sub

    sub = add("init", "write an example config file", _cmd_init)
    sub.add_argument("--force", action="store_true", help="overwrite an existing config")

    add("check-config", "check the config file and list its projects and lanes", _cmd_check_config)
    from lanes.asking import Choice

    sub = add(
        "start",
        "start the daemon, or the stopped lanes of a running one (and call off a stop in progress)",
        _cmd_start,
    )
    sub.add_argument(
        "--outside",
        choices=[choice.value for choice in Choice],
        help="what to do about your own Claude session in a lane's repo, for every lane: "
        "take-over closes it when its turn ends and carries on its conversation in the lane, "
        "alongside starts the lane next to it, wait starts the lane after you close it. "
        "Without it lanes asks, and waits when it cannot ask",
    )
    sub.add_argument(
        "--dialog",
        action="store_true",
        help="ask in a macOS dialog instead of the terminal (what the Raycast command does)",
    )

    sub = add("stop", "stop every lane after its current run", _cmd_stop)
    sub.add_argument("--now", action="store_true", help="kill the sessions without waiting")

    sub = add("status", "show every lane and the manager", _cmd_status)
    sub.add_argument("--json", action="store_true", help="machine-readable output")

    for name, help in (
        ("pause", "pause a lane or project after its current run"),
        ("resume", "resume a paused lane or project"),
    ):
        sub = add(name, help, _lane_command(name))
        sub.add_argument("target", metavar="lane-or-project")

    sub = add("poke", "start a new run in a lane that has nothing to do", _lane_command("poke"))
    sub.add_argument("target", metavar="lane")

    sub = add("next", "queue a one-off command for a lane's next run", _cmd_next)
    sub.add_argument("target", metavar="lane")
    sub.add_argument("text", nargs="+", metavar="command", help="the words are joined with spaces")

    sub = add("drop", "end the run a lane is waiting on, unanswered", _cmd_drop)
    sub.add_argument("target", metavar="lane")
    sub.add_argument("--yes", action="store_true", help="really do it")

    sub = add("restart", "restart a crashed or stopped lane", _lane_command("restart"))
    sub.add_argument("target", metavar="lane")

    add("reload", "re-read the config file", _cmd_reload)

    sub = add("reports", "show a lane's saved reports", _cmd_reports)
    sub.add_argument("lane")
    which = sub.add_mutually_exclusive_group()
    which.add_argument("--last", action="store_true", help="print the newest report (default)")
    which.add_argument("--list", action="store_true", help="print the report paths, newest first")

    sub = add(
        "attach",
        "watch a lane (or the manager) in tmux; without a name, pick one from a list",
        _cmd_attach,
    )
    sub.add_argument("name", nargs="?", metavar="lane-or-manager")

    add("install-skill", "copy the manager skill to ~/.claude/skills/lanes", _cmd_install_skill)
    add(
        "install-agent",
        "start the daemon at login (a launchd agent on macOS, a systemd user unit on Linux)",
        _cmd_install_agent,
    )

    sub = add(
        "install-raycast",
        "write Raycast script commands that start, stop and watch lanes",
        _cmd_install_raycast,
    )
    sub.add_argument(
        "--dir",
        type=Path,
        metavar="DIR",
        help="the folder to write them to (default: a raycast folder next to the config file)",
    )

    sub = add(
        "daemon", "run the daemon in the foreground (lanes start does this for you)", _cmd_daemon
    )
    sub.add_argument(
        "--holds",
        metavar="JSON",
        help="the open sessions of yours that hold lanes (made by lanes start, not by hand)",
    )

    sub = add("hook", "Claude Code hook entry (not for people)", _cmd_hook)
    sub.add_argument("event", metavar="EventName")

    add("statusline", "Claude Code status line (not for people)", _cmd_statusline)
    return parser


def main(argv: list[str] | None = None) -> int:
    words = sys.argv[1:] if argv is None else list(argv)
    if words[:1] == ["hook"]:  # before anything is imported or parsed
        return _run_hook(words[1] if len(words) > 1 else "")
    if words[:1] == ["statusline"]:  # likewise: it runs on every refresh of every status line
        return _run_statusline()
    args = build_parser().parse_args(words)
    try:
        return args.handler(args)
    except ConfigError as exc:
        _err(f"error: {exc}")
        return 1
