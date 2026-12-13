"""A stand-in for `claude`, for the integration tests.

It does what lanes can see of Claude Code and nothing else: it runs the hook commands listed in
the `--settings` file, with JSON on stdin and the environment it was started with, and reads one
typed line at a time. Per lane, `$FAKE_SCRIPT_DIR/<lane>.json` holds the replies it gives, in
order. Which reply is next is kept in `<lane>.pos` beside it, so it survives `/clear` and a
restart of the process. Every typed line is appended to `<lane>.input.log`, and every hook's
output to `<lane>.hooks.log`.

A reply is the turn's final message, or one of these:

    !limit   a usage-limit StopFailure
    !crash   the process exits with status 1
    !ask     an elicitation Notification; the next typed line is the answer, and the reply after
             that one is the turn's final message
    !hang    the turn never ends (no Stop). `/clear` still works.
    [a, b]   the turn's final message is `a`; if lanes' Stop hook blocks it, the continued turn's
             final message is `b`. Without `b` the continuation is `LANES: WAITING`.

When the Stop hook blocks a stop, the continued turn is a new, short assistant message, as in
Claude Code: its `last_assistant_message` is only the marker line the block asked for, not the
blocked message again. The hook is what puts the two back together.

With no reply left (or no script, as for the manager), a typed line gets `sent` as a manager, and
`script exhausted` plus a `LANES: NOTHING TO DO` marker as a lane.

If `$FAKE_SCRIPT_DIR/<lane>.start_delay` exists, it holds a number of seconds the process waits
before its first SessionStart: a session that comes up late, as one stuck at a folder-trust prompt
does until somebody accepts it.

Called with `-p` (print mode), it is the judge that lanes' Stop hook runs: it reads the message on
stdin and prints one `result` JSON object. The verdict is `$FAKE_JUDGE_VERDICT` when that is set,
else the message's last marker (no marker: WAITING). `FAKE_JUDGE=fail` makes it exit 1. If
`$FAKE_SCRIPT_DIR` is set, each verdict is appended to `$FAKE_SCRIPT_DIR/judge.log`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

CONTINUATION = "LANES: WAITING"  # what a blocked turn says when it goes on, unless the script says
LANE = os.environ.get("LANES_LANE", "")
SCRIPT_DIR = Path(os.environ.get("FAKE_SCRIPT_DIR", "."))


def settings_path(argv: list[str]) -> Path | None:
    if "--settings" in argv:
        index = argv.index("--settings")
        if index + 1 < len(argv):
            return Path(argv[index + 1])
    return None


def hook_commands(settings: Path | None, event: str) -> list[str]:
    if settings is None:
        return []
    groups = json.loads(settings.read_text()).get("hooks", {}).get(event, [])
    return [hook["command"] for group in groups for hook in group.get("hooks", [])]


def append(name: str, text: str) -> None:
    with (SCRIPT_DIR / f"{LANE}.{name}.log").open("a") as handle:
        handle.write(text + "\n")


def next_reply() -> str | list[str]:
    script = SCRIPT_DIR / f"{LANE}.json"
    if script.exists():
        replies = json.loads(script.read_text())
        position_file = SCRIPT_DIR / f"{LANE}.pos"
        position = int(position_file.read_text()) if position_file.exists() else 0
        if position < len(replies):
            position_file.write_text(str(position + 1))
            return replies[position]
    return "sent" if LANE == "manager" else "script exhausted\nLANES: NOTHING TO DO"


class Session:
    def __init__(self, settings: Path | None) -> None:
        self.settings = settings
        self.session_id = str(uuid.uuid4())

    def fire(self, event: str, payload: dict) -> str:
        """Run every hook command for `event`. Returns what they printed."""
        payload = {"session_id": self.session_id, **payload}
        printed = []
        for command in hook_commands(self.settings, event):
            done = subprocess.run(
                command,
                shell=True,
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=os.environ,
            )
            append("hooks", f"{event}: {done.stdout.strip()} {done.stderr.strip()}".rstrip())
            printed.append(done.stdout)
        return "".join(printed)

    def start(self, source: str) -> None:
        self.fire("SessionStart", {"source": source})

    def clear(self) -> None:
        self.session_id = str(uuid.uuid4())
        self.start("clear")

    def turn(self, reply: str) -> None:
        if reply == "!limit":
            self.fire("StopFailure", {"error": "rate_limit"})
        elif reply == "!crash":
            sys.exit(1)
        elif reply == "!hang":
            return
        elif reply == "!ask":
            self.fire(
                "Notification",
                {"message": "needs your input: pick one", "notification_type": "elicitation_dialog"},
            )
            append("input", input())  # the answer is not a prompt: no UserPromptSubmit
            self.turn(next_reply())
        elif isinstance(reply, list):
            self.stop(*reply[:2])
        else:
            self.stop(reply)

    def stop(self, message: str, continuation: str = CONTINUATION) -> None:
        printed = self.fire(
            "Stop",
            {
                "last_assistant_message": message,
                "stop_hook_active": False,
                "background_tasks": [],
                "session_crons": [],
            },
        )
        if is_block(printed):
            # The continued turn is a new, short message: just the marker line the block asked for.
            self.fire(
                "Stop",
                {
                    "last_assistant_message": continuation,
                    "stop_hook_active": True,
                    "background_tasks": [],
                    "session_crons": [],
                },
            )


def is_block(printed: str) -> bool:
    try:
        decision = json.loads(printed)
    except ValueError:
        return False
    return isinstance(decision, dict) and decision.get("decision") == "block"


_MARKERS = {
    "lanes: done": "DONE",
    "lanes: nothing to do": "NOTHING_TO_DO",
    "lanes: waiting": "WAITING",
}


def last_marker_verdict(message: str) -> str:
    """The verdict the last content line's marker names; WAITING when it is not a marker."""
    for line in reversed(message.splitlines()):
        line = " ".join(line.split()).strip("*`_\"'").rstrip(".").casefold()
        if line:
            return _MARKERS.get(line, "WAITING")
    return "WAITING"


def judge(argv: list[str]) -> int:
    """`claude -p ...`: answer the judge's call. The message is on stdin."""
    message = sys.stdin.read()
    if os.environ.get("FAKE_JUDGE") == "fail":
        print("fake judge: failing on purpose", file=sys.stderr)
        return 1
    verdict = os.environ.get("FAKE_JUDGE_VERDICT") or last_marker_verdict(message)
    log_dir = os.environ.get("FAKE_SCRIPT_DIR")
    if log_dir:
        with (Path(log_dir) / "judge.log").open("a") as handle:
            handle.write(verdict + "\n")
    print(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "structured_output": {"verdict": verdict, "reason": "fake judge"},
            }
        )
    )
    return 0


def start_delay() -> float:
    """Seconds to wait before the first SessionStart: `<lane>.start_delay`, or 0."""
    path = SCRIPT_DIR / f"{LANE}.start_delay"
    return float(path.read_text()) if path.exists() else 0.0


def main(argv: list[str]) -> int:
    if "-p" in argv:
        return judge(argv)
    session = Session(settings_path(argv))
    time.sleep(start_delay())
    session.start("startup")
    while True:
        try:
            line = input()
        except EOFError:
            return 0
        append("input", line)
        if line.strip() == "/clear":
            session.clear()
            continue
        session.fire("UserPromptSubmit", {"prompt": line})
        session.turn(next_reply())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
