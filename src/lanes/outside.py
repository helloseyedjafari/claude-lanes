"""The developer's own Claude sessions: finding them, pairing them with lanes, watching and closing
them, and reading how their conversation last ended.

Claude Code keeps one record per open session, `<claude dir>/sessions/<pid>.json`, and removes it
when the session exits. The record holds the session's id, folder, name and status, `procStart`,
the text `ps -o lstart=` prints for the process, and `startedAt`, when Claude Code started
(milliseconds since the epoch): a pid that has since been reused by another process matches
neither, so lanes never signals or trusts the wrong one. The conversation itself is a JSONL
transcript that ends with the last turn.

Nothing here talks to a session. lanes only reads these files and, to take a session over, ends it
and leaves the conversation, which is already on disk: an interactive session gets SIGTERM, which
Claude Code ends cleanly, and a background session (`"kind": "bg"`, which runs under Claude Code's
own service and has no terminal) is ended with `claude stop <jobId>`.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import signal
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO

from lanes.config import Config
from lanes.state import OutsideHold, OutsideStatus, SessionKind
from lanes.tmux import TMUX

# `last_turn` reads the transcript backwards in chunks this big, and gives up after this much.
# Transcripts run to tens of megabytes, and the last turn is at the end. `has_prompt` reads
# forwards in the same chunks, up to the same limit: the first prompt is near the start.
CHUNK_BYTES = 256 * 1024
SCAN_LIMIT_BYTES = 16 * 1024 * 1024

_RUN_TIMEOUT_SECONDS = 10
# `startedAt` is written a second or few after the process started (Claude Code starts up first),
# and `ps` has whole seconds: a start time this close to it is the same process.
_START_TIME_TOLERANCE_SECONDS = 10

ProcStart = Callable[[int], str | None]

# A session id as Claude Code writes it. It goes into a file pattern, so nothing else is looked up.
_SAFE_ID = re.compile(r"[A-Za-z0-9-]+")


@dataclass(frozen=True)
class OpenSession:
    pid: int
    proc_start: str  # whitespace-collapsed, as `proc_start` gives it
    session_id: str
    cwd: Path
    name: str  # "" when the record has none
    status: str  # Claude Code's own word: busy, shell, waiting, idle; "" when the record has none
    started_at: float = 0.0  # the record's `startedAt` in epoch seconds; 0.0 when it has none
    kind: SessionKind = SessionKind.INTERACTIVE
    job_id: str = ""  # a background session's job id, what `claude stop` takes; "" for the other


class TurnEnd(StrEnum):
    STOP = "STOP"  # the last assistant entry is an ordinary one
    FAILURE = "FAILURE"  # the last assistant entry is an API error
    UNANSWERED = "UNANSWERED"  # the conversation ends on a prompt that nothing answered
    NONE = "NONE"  # no assistant entry or prompt could be found


@dataclass(frozen=True)
class LastTurn:
    end: TurnEnd
    message: str = ""  # for UNANSWERED, the prompt
    error: str | None = None  # Claude Code's name for the API error, when it gave one


@dataclass(frozen=True)
class Watched:
    """What `watch` saw of a held session."""

    status: OutsideStatus
    label: str  # what it is doing, in words (`status_label`); "" when lanes cannot tell
    # The conversation the session has open now. A /clear or /resume in it changes this, and a
    # take-over resumes the conversation that is open at the end, not the one it had at start.
    session_id: str


@dataclass(frozen=True)
class Pairing:
    pairs: dict[str, OpenSession]  # lane id -> the session that holds its place
    unpaired: list[OpenSession]  # in a lane's repo, but no lane's: lanes leaves it alone


# --- running commands ---


def _run(argv: list[str]) -> str | None:
    """A command's stdout, or None when it cannot run, takes too long or exits non-zero."""
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=_RUN_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _collapsed(text: str) -> str:
    return " ".join(text.split())


def proc_start(pid: int, locale: str | None = None) -> str | None:
    """`ps -o lstart= -p PID`, whitespace-collapsed; None when there is no such process.

    `ps` prints the time in the locale's format ("Sat Dec  5 ..." in C and en_US, "Sat  5 Dec ..."
    in en_GB). Without `locale` it is read in the caller's own locale; with one, in that locale."""
    argv = ["ps", "-o", "lstart=", "-p", str(pid)]
    if locale is not None:
        argv = ["env", f"LC_ALL={locale}", *argv]
    started = _collapsed(_run(argv) or "")
    return started or None


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_LSTART = re.compile(
    r"[A-Z][a-z]{2} ([A-Z][a-z]{2}) (\d{1,2}) (\d\d):(\d\d):(\d\d) (\d{4})"
)  # "Sat Dec 5 09:23:37 2026": `ps -o lstart=` in the C locale, whitespace-collapsed


def _lstart_epoch(text: str) -> float | None:
    """When `ps -o lstart=` read in the C locale says a process started, as epoch seconds (the
    text is local time); None when `text` is not that format. The names are read from a fixed
    table, so nothing here depends on the locale lanes itself runs in."""
    found = _LSTART.fullmatch(_collapsed(text))
    if found is None or found[1] not in _MONTHS:
        return None
    month, day, hour, minute, second, year = found.groups()
    try:
        began = datetime.datetime(
            int(year), _MONTHS.index(month) + 1, int(day), int(hour), int(minute), int(second)
        )
    except ValueError:
        return None
    return began.timestamp()


def same_process(
    pid: int, started: str, ps: ProcStart = proc_start, started_at: float = 0.0
) -> bool:
    """The process `pid` is alive and started when `started` says: not a pid someone else reused.

    Claude Code wrote `started` in its own locale, which need not be this process's (a daemon that
    launchd started has none), so the real `ps` is also read in the C locale before giving up. If
    the text still does not match, the C-locale time is compared with `started_at`, when Claude
    Code started (epoch seconds; 0.0 when unknown): a time within a few seconds of it is the same
    process, whatever locale `started` is in. Only the real `ps` is asked for that; a stand-in is
    the whole answer."""
    want = _collapsed(started)
    now = ps(pid)
    if now is not None and _collapsed(now) == want:
        return True
    if ps is not proc_start:
        return False
    in_c = proc_start(pid, "C")
    if in_c is None:
        return False
    if in_c == want:
        return True
    began = _lstart_epoch(in_c)
    return (
        started_at > 0
        and began is not None
        and abs(began - started_at) <= _START_TIME_TOLERANCE_SECONDS
    )


def pid_alive(pid: int) -> bool:
    """Some process has this pid (perhaps not the one lanes means: see `same_process`)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # it exists but belongs to someone else
        return True
    return True


# --- finding the open sessions ---


def claude_sessions_dir(environ: Mapping[str, str] = os.environ) -> Path:
    """Where Claude Code keeps its session records: `$CLAUDE_CONFIG_DIR/sessions` when that is set
    and not empty, else `~/.claude/sessions`."""
    config_dir = environ.get("CLAUDE_CONFIG_DIR")
    base = Path(config_dir) if config_dir else Path.home() / ".claude"
    return base / "sessions"


def open_sessions(
    sessions_dir: Path,
    excluded_pids: frozenset[int] = frozenset(),
    ps: ProcStart = proc_start,
) -> list[OpenSession]:
    """The live sessions of the developer's in `sessions_dir`, by pid.

    A record counts when it parses with a pid, session id, folder and `procStart`, its `kind` is
    `interactive` or `bg` (a background session; not a `claude -p` run), and the process is still
    the one that wrote it. A background record also needs its `jobId`, which `claude stop` takes:
    without it lanes could not end the session, so it is not offered. The folder also holds
    `<pid>.<hex>.key` files; they are not records and are left alone. A session whose pid is in
    `excluded_pids` (lanes' own) is left out."""
    try:
        paths = sorted(sessions_dir.glob("*.json"))
    except OSError:
        return []
    found = []
    for path in paths:
        session = _session_of(path, ps)
        if session is not None and session.pid not in excluded_pids:
            found.append(session)
    return sorted(found, key=lambda s: s.pid)


def _read_record(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _started_at_of(record: dict | None) -> float:
    """The record's `startedAt` in epoch seconds; 0.0 when there is none or it is not a time."""
    started = record.get("startedAt") if record is not None else None
    if isinstance(started, bool) or not isinstance(started, int | float) or started <= 0:
        return 0.0
    return started / 1000


def _session_of(path: Path, ps: ProcStart) -> OpenSession | None:
    record = _read_record(path)
    if record is None:
        return None
    try:
        kind = SessionKind(record.get("kind"))
    except ValueError:  # a `claude -p` run ("print"), or a kind lanes does not know
        return None
    job_id = record.get("jobId")
    if kind is SessionKind.BACKGROUND:
        # The job id goes to `claude stop` as an argument: one that is not letters, digits and
        # dashes, or that starts with a dash (an option), is not Claude Code's and is not offered.
        if not isinstance(job_id, str) or not _SAFE_ID.fullmatch(job_id) or job_id.startswith("-"):
            return None
    else:
        job_id = ""
    pid = record.get("pid")
    session_id = record.get("sessionId")
    cwd = record.get("cwd")
    started = record.get("procStart")
    started_at = _started_at_of(record)
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or not isinstance(session_id, str)
        or not isinstance(cwd, str)
        or not isinstance(started, str)
        or not same_process(pid, started, ps, started_at)
    ):
        return None
    name = record.get("name")
    status = record.get("status")
    return OpenSession(
        pid=pid,
        proc_start=_collapsed(started),
        session_id=session_id,
        cwd=Path(cwd),
        name=_name_of(record, session_id, path.parent),
        status=status if isinstance(status, str) else "",
        started_at=started_at,
        kind=kind,
        job_id=job_id,
    )


def _name_of(record: dict, session_id: str, sessions_dir: Path) -> str:
    """The session's name: the record's own, or "" when it has none.

    Claude Code makes up a name for a session the developer never named (`"nameSource": "auto"`,
    "clear-conversation" for a background session that began with a /clear), and a name that only
    describes how the session began pairs with nothing. When the conversation has a custom title,
    the one the developer gave it before it moved on, that is the name."""
    name = record.get("name")
    name = name if isinstance(name, str) else ""
    if record.get("nameSource") != "auto":
        return name
    return _custom_title(session_id, sessions_dir) or name


def _custom_title(session_id: str, sessions_dir: Path) -> str:
    """The conversation's custom title (`<claude dir>/projects/<folder>/<session id>/
    custom-title.json`, key `customTitle`); "" when there is none, or it cannot be read."""
    if not _SAFE_ID.fullmatch(session_id):
        return ""
    try:
        paths = sorted((sessions_dir.parent / "projects").glob(f"*/{session_id}/custom-title.json"))
    except OSError:
        return ""
    for path in paths:
        title = _read_record(path)
        title = title.get("customTitle") if title is not None else None
        if isinstance(title, str) and title.strip():
            return title.strip()
    return ""


def open_elsewhere(
    session_id: str,
    sessions_dir: Path,
    exclude_pid: int | None = None,
    ps: ProcStart = proc_start,
) -> OpenSession | None:
    """A live session (interactive or background), other than the one with pid `exclude_pid`, that
    has this conversation open. Resuming a conversation that another session has open puts two
    writers on one transcript."""
    for session in open_sessions(sessions_dir, ps=ps):
        if session.session_id == session_id and session.pid != exclude_pid:
            return session
    return None


def lanes_pids(tmux_socket: str, run: Callable[[list[str]], str | None] = _run) -> frozenset[int]:
    """The pid of lanes' tmux server and of everything below it: lanes' own sessions, which are
    never the developer's. Empty when no server is running."""
    out = run([TMUX, "-L", tmux_socket, "display-message", "-p", "#{pid}"])
    try:
        server = int((out or "").strip())
    except ValueError:
        return frozenset()
    children: dict[int, list[int]] = {}
    for line in (run(["ps", "-A", "-o", "pid=,ppid="]) or "").splitlines():
        fields = line.split()
        if len(fields) == 2 and all(f.isdigit() for f in fields):
            children.setdefault(int(fields[1]), []).append(int(fields[0]))
    below = {server}
    queue = [server]
    while queue:
        for child in children.get(queue.pop(), ()):
            if child not in below:
                below.add(child)
                queue.append(child)
    return frozenset(below)


# --- pairing with the lanes ---


def _name_key(text: str) -> str:
    return _collapsed(text).casefold()


def _resolved(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):  # RuntimeError: a symlink loop
        return Path(path)


def pair(cfg: Config, lane_ids: Iterable[str], sessions: Iterable[OpenSession]) -> Pairing:
    """Which open session holds which lane's place, among the lanes in `lane_ids` (the ones this
    start will launch).

    Only projects with a lane in `lane_ids` are looked at. A session belongs to a project when its
    folder is the project's folder (both resolved: subfolders and other worktrees do not count).
    It pairs with the lane whose name or id equals its own name, ignoring case and spacing. Of
    what is left in a project, exactly one lane and exactly one session pair with each other. A
    session named for any other lane of the project, launching now or not, is never that left-over
    session: it is that lane's, not a stranger's (a second window named for the planner is not the
    implementer's). Every other session in the project is `unpaired`. A session outside these
    projects is neither."""
    wanted = set(lane_ids)
    sessions = list(sessions)
    folders = [_resolved(s.cwd) for s in sessions]
    pairs: dict[str, OpenSession] = {}
    taken: set[int] = set()
    in_a_project: set[int] = set()
    for project in cfg.projects:
        free = [lane for lane in project.lanes if lane.id in wanted]
        if not free:
            continue
        folder = _resolved(project.path)
        mine = [i for i, where in enumerate(folders) if where == folder and i not in taken]
        in_a_project.update(mine)
        for i in mine:
            key = _name_key(sessions[i].name)
            for lane in free:
                if key in (_name_key(lane.name), _name_key(lane.id)):
                    pairs[lane.id] = sessions[i]
                    taken.add(i)
                    free.remove(lane)
                    break
        if len(free) != 1:
            continue
        # Every other lane of the project, starting now or not, owns the sessions named for it.
        others = {
            _name_key(text)
            for lane in project.lanes
            if lane.id != free[0].id
            for text in (lane.name, lane.id)
        }
        left = [i for i in mine if i not in taken and _name_key(sessions[i].name) not in others]
        if len(left) == 1:
            pairs[free[0].id] = sessions[left[0]]
            taken.add(left[0])
    unpaired = [s for i, s in enumerate(sessions) if i in in_a_project and i not in taken]
    return Pairing(pairs=pairs, unpaired=unpaired)


# --- what a session is doing ---

_STATUS_LABELS = {
    "busy": "working",
    "shell": "running a background command",
    "waiting": "asking you something",
    "idle": "idle",
}


def status_label(status: str) -> str:
    """Claude Code's status word as lanes says it to the developer; an unknown word as it is."""
    return _STATUS_LABELS.get(status, status)


def watch(
    hold: OutsideHold,
    sessions_dir: Path,
    ps: ProcStart = proc_start,
    alive: Callable[[int], bool] = pid_alive,
) -> Watched:
    """How the held session is, what it is doing in words (`status_label`), and which
    conversation it has open.

    GONE only when its process has certainly gone: no process has its pid any more (a crash
    leaves the record behind), or its record is gone (Claude Code removes it on exit) and the pid
    is another process now. A record that is gone while the very process is alive means it is
    exiting, or lanes looks in the wrong folder for its records. Anything else lanes cannot be
    sure of is BUSY with no label too: a record caught mid-write, or a live pid whose start time
    does not read the same. Taking a conversation over while it is still open would put two
    sessions on one conversation, so lanes waits instead, and `close` refuses to signal such a
    process."""
    path = sessions_dir / f"{hold.pid}.json"
    gone = Watched(OutsideStatus.GONE, "", hold.session_id)
    unsure = Watched(OutsideStatus.BUSY, "", hold.session_id)
    if not alive(hold.pid):
        return gone
    record = _read_record(path)
    started_at = _started_at_of(record) or hold.started_at
    same = same_process(hold.pid, hold.proc_start, ps, started_at)
    if not path.exists():
        return unsure if same else gone
    if not same or record is None:
        return unsure
    session_id = record.get("sessionId")
    session_id = session_id if isinstance(session_id, str) and session_id else hold.session_id
    status = record.get("status")
    status = status if isinstance(status, str) else ""
    kind = OutsideStatus.IDLE if status == "idle" else OutsideStatus.BUSY
    return Watched(kind, status_label(status), session_id)


def claude_stop(claude: list[str], job_id: str) -> bool:
    """Run `claude stop <job_id>`, the way Claude Code ends a background session: it removes the
    session's record, ends its process and leaves the transcript. True when it exits 0 (it prints
    `stopped <job id>`); False when it fails, cannot run or takes too long."""
    return _run([*claude, "stop", job_id]) is not None


def close(
    pid: int,
    started: str,
    ps: ProcStart = proc_start,
    kill: Callable[[int, int], None] = os.kill,
    started_at: float = 0.0,
    kind: SessionKind = SessionKind.INTERACTIVE,
    job_id: str = "",
    stop: Callable[[str], bool] | None = None,
) -> bool:
    """End the session, but only when `pid` is still the process that started at `started` (or at
    `started_at`, see `same_process`): a reused pid is someone else's, and is never signalled nor
    stopped.

    An interactive session gets SIGTERM; True when it was sent. A background session is ended by
    `stop(job_id)` (see `claude_stop`) and the result is its answer; without a `stop` or a job id
    lanes has no way to end it, and does nothing. A background session is never signalled: its
    process belongs to Claude Code's service, which `claude stop` tells first."""
    if not same_process(pid, started, ps, started_at):
        return False
    if kind is SessionKind.BACKGROUND:
        if stop is None or not job_id:
            return False
        return stop(job_id)
    try:
        kill(pid, signal.SIGTERM)
    except OSError:  # it exited between the check and the signal
        return False
    return True


def resumable(session_id: str, sessions_dir: Path) -> bool:
    """`claude --resume <session_id>` has a conversation to carry on: its transcript is on disk
    and holds a prompt (`has_prompt`).

    A conversation that was never written to has no transcript, and resuming it fails. One that
    was only /clear'd has one, but nothing in it: resuming it opens an empty conversation, and the
    lane would be left with nothing to work from."""
    return has_prompt(session_id, sessions_dir)


def has_prompt(session_id: str, sessions_dir: Path) -> bool:
    """The conversation holds something the developer started: a prompt of theirs, as `_turn_of`
    reads one, or an answer to one.

    Transcripts live in `<claude dir>/projects/<folder>/<session id>.jsonl`, next to the
    `sessions` folder. One that holds only a /clear and its housekeeping (the command's caveat
    and echo, a pointer to where the work carried on, titles) has no prompt: there is nothing to
    take over, wait for or resume. An answer counts too, because a slash command such as
    `/implement-and-ship plan.md` is the developer's prompt, whose text `_turn_of` does not read
    as one, yet the model answered it.

    It reads forwards and stops at the first prompt, and reads at most `SCAN_LIMIT_BYTES` of a
    transcript, since a prompt is near the start. False when there is no transcript, when the id
    is not letters, digits and dashes, and when a transcript cannot be read."""
    if not _SAFE_ID.fullmatch(session_id):
        return False
    try:
        transcripts = sorted((sessions_dir.parent / "projects").glob(f"*/{session_id}.jsonl"))
    except OSError:
        return False
    for transcript in transcripts:
        try:
            with open(transcript, "rb") as f:
                if _scan_forwards(f):
                    return True
        except OSError:
            continue
    return False


def _scan_forwards(f: BinaryIO) -> bool:
    """True at the first line that is a developer's prompt or an answer to one."""
    carry = b""  # the start of the line that the last chunk cut in two
    scanned = 0
    while scanned < SCAN_LIMIT_BYTES:
        chunk = f.read(CHUNK_BYTES)
        if not chunk:
            break
        scanned += len(chunk)
        *lines, carry = (carry + chunk).split(b"\n")
        if any(_turn_of(raw) is not None for raw in lines):
            return True
    return _turn_of(carry) is not None  # the last line, when the file does not end in a newline


# --- the last turn of a transcript ---


def last_turn(transcript: Path) -> LastTurn:
    """How the conversation's last turn ended: the text of the last assistant entry (an API error
    is its own kind), UNANSWERED when the developer's prompt came after it (or there is no answer
    at all), or NONE when there is neither to find.

    Only the end of the file is read, backwards, and at most `SCAN_LIMIT_BYTES` of it: a
    transcript runs to tens of megabytes and parsing it whole to find its last turn would be slow.
    Entries a subagent wrote (`isSidechain`) and entries that are no conversation (titles, cost
    records, ...) are skipped, and so are a user entry that only carries tool results, one Claude
    Code wrote itself (a skill's instructions, a compaction summary, a slash command's output) and
    an empty one. A last line cut off mid-write is skipped too."""
    try:
        with open(transcript, "rb") as f:
            return _scan_backwards(f)
    except OSError:
        return LastTurn(end=TurnEnd.NONE)


def _scan_backwards(f) -> LastTurn:
    pos = f.seek(0, os.SEEK_END)
    carry = b""  # the start of the line that a later chunk cut in two, up to its newline
    scanned = 0
    while pos > 0 and scanned < SCAN_LIMIT_BYTES:
        start = max(0, pos - CHUNK_BYTES)
        f.seek(start)
        chunk = f.read(pos - start)
        scanned += pos - start
        pos = start
        head = b""  # the end of a line that began in an earlier chunk
        if pos > 0:
            newline = chunk.find(b"\n")
            if newline == -1:
                carry = chunk + carry
                continue
            chunk, head = chunk[newline + 1 :], chunk[:newline]
        for raw in reversed((chunk + carry).split(b"\n")):
            turn = _turn_of(raw)
            if turn is not None:
                return turn
        carry = head
    return LastTurn(end=TurnEnd.NONE)


def _turn_of(raw: bytes) -> LastTurn | None:
    """The turn a transcript line ends, or None when the line is neither a real assistant entry
    nor the developer's prompt."""
    if b'"assistant"' not in raw and b'"user"' not in raw:
        return None
    try:
        entry = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(entry, dict) or entry.get("isSidechain"):
        return None
    message = entry.get("message")
    text = _text_of(message.get("content") if isinstance(message, dict) else None)
    if entry.get("type") == "user":
        prompt = text.strip()
        if entry.get("isMeta") or entry.get("isCompactSummary") or _is_command_echo(prompt):
            return None
        return LastTurn(end=TurnEnd.UNANSWERED, message=prompt) if prompt else None
    if entry.get("type") != "assistant":
        return None
    if entry.get("isApiErrorMessage") is True:
        error = entry.get("error")
        return LastTurn(
            end=TurnEnd.FAILURE, message=text, error=error if isinstance(error, str) else None
        )
    return LastTurn(end=TurnEnd.STOP, message=text)


def _is_command_echo(text: str) -> bool:
    """A user entry that is not something the developer asked the model: a slash command or its
    output, a `!` shell command or its output, or a background task's notice."""
    return text.startswith(("<command-", "<local-command", "<bash-", "<task-notification"))


def _text_of(content: object) -> str:
    """A message's text: a string as it is, a list of blocks as its text blocks, one per line."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(b["text"] for b in blocks if isinstance(b.get("text"), str))
