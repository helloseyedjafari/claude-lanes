"""A thin wrapper over tmux on a private socket.

Every lane, and the session manager, is a `claude` process in its own tmux session. lanes types
lines into them and reads their screens; nothing else about tmux is used.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path

TMUX = "tmux"
DEFAULT_SOCKET = "lanes"

# Pause between typing a line and pressing Enter, so the text lands before the submit key.
SUBMIT_DELAY_SECONDS = 0.3

# Variables a running Claude Code session puts in its environment, and every `LANES_*` variable.
# The tmux server keeps the environment of the first tmux command that started it and hands it to
# every session, so if `lanes start` is run from inside Claude Code, every lane's `claude` would
# see the first kind and behave as a nested session; and a daemon started from inside a lane would
# seed the server with that lane's own `LANES_*` values. What a lane needs is passed to `new` as
# `env`. fnmatch patterns, matched case-sensitively.
SCRUBBED_ENV = (
    "CLAUDECODE",
    "CLAUDE_PID",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SESSION*",
    "CLAUDE_CODE_BRIDGE*",
    "CLAUDE_CODE_MESSAGING*",
    "CLAUDE_CODE_CHILD*",
    "CLAUDE_CODE_STARTER*",
    "LANES_*",
)

# C0 controls, DEL and C1 controls. Typed into a session each of these is a key press (Ctrl-C,
# Ctrl-U, Escape, ...), not text.
CONTROL_CHARACTERS = re.compile("[\x00-\x1f\x7f-\x9f]")


# What tmux 3.8 says (on macOS and Linux) when the thing a command asks about is not there: no
# such session, no server, no socket file yet, or a server that is closing because its last
# session just ended ("server exited unexpectedly"). Any other failure is not "absent".
ABSENT_STDERR = (
    "can't find session",
    "no server running",
    "server exited",
    "(No such file or directory)",
)


class TmuxError(RuntimeError):
    """A tmux command that had to succeed did not. The message carries tmux's own words."""


def clean_env(environ: Mapping[str, str]) -> dict[str, str]:
    """A copy of `environ` without the variables of a running Claude Code session."""
    return {
        name: value
        for name, value in environ.items()
        if not any(fnmatch.fnmatchcase(name, pattern) for pattern in SCRUBBED_ENV)
    }


def _session(name: str) -> str:
    """A target tmux resolves by exact session name. A bare name is matched as a prefix."""
    return f"={name}"


def _pane(name: str) -> str:
    """The same exact match, for commands that take a window or pane. `=name` alone is not one:
    with `list-panes -s` it still prefix-matches another session."""
    return f"={name}:"


class Tmux:
    def __init__(self, socket: str = DEFAULT_SOCKET) -> None:
        self.socket = socket

    def _run(self, *args: str, absent_ok: bool = False) -> subprocess.CompletedProcess[str]:
        """Run one tmux command. A failure raises `TmuxError`, except, with `absent_ok`, a failure
        that only says the session or server is not there: that comes back for the caller to read."""
        # tmux reads an argument that ends in `;` as a command separator, which drops the `;` or
        # splits the command. A trailing `\;` is how it is told to keep a literal `;`.
        args = tuple(f"{arg[:-1]}\\;" if arg.endswith(";") else arg for arg in args)
        command = [TMUX, "-L", self.socket, *args]
        result = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=clean_env(os.environ),
        )
        if result.returncode != 0:
            if absent_ok and any(text in result.stderr for text in ABSENT_STDERR):
                return result
            raise TmuxError(f"{shlex.join(command)} failed: {result.stderr.strip()}")
        return result

    def has(self, name: str) -> bool:
        return self._run("has-session", "-t", _session(name), absent_ok=True).returncode == 0

    def sessions(self) -> set[str]:
        """Names of the running sessions. Empty when no server is running."""
        result = self._run("list-sessions", "-F", "#{session_name}", absent_ok=True)
        if result.returncode != 0:
            return set()
        return {line for line in result.stdout.splitlines() if line}

    def new(
        self,
        name: str,
        cwd: Path,
        argv: list[str],
        env: dict[str, str],
        width: int = 200,
        height: int = 50,
    ) -> None:
        # tmux falls back to $HOME, silently, for a directory that is missing or cannot be entered.
        if not Path(cwd).is_dir():
            raise TmuxError(f"working directory does not exist: {cwd}")
        if not os.access(cwd, os.X_OK):
            raise TmuxError(f"working directory cannot be entered: {cwd}")
        # tmux expands formats in the -c value (`#S`, `#{...}`), so a literal `#` is written `##`.
        start_dir = str(cwd).replace("#", "##")
        args = ["new-session", "-d", "-s", name, "-c", start_dir, "-x", str(width), "-y", str(height)]
        for key, value in env.items():
            args += ["-e", f"{key}={value}"]
        args.append(shlex.join(argv))
        self._run(*args)

    def _original_pane(self, name: str) -> str:
        """The id of the session's first pane, the one `claude` runs in. `=name:` would be the
        active pane, which is the developer's after they attach and split. Pane ids only grow, so
        the lowest number is the oldest pane."""
        result = self._run("list-panes", "-s", "-t", _pane(name), "-F", "#{pane_id}")
        ids = [line for line in result.stdout.split() if re.fullmatch(r"%\d+", line)]
        if not ids:
            raise TmuxError(f"session {name} has no panes")
        return min(ids, key=lambda pane_id: int(pane_id[1:]))

    def _leave_modes(self, pane: str) -> None:
        """A pane left in a mode (the developer scrolled into copy mode, opened the clock or the
        tree, then detached) feeds keys to the mode instead of the program, and `send-keys` can
        fail with "no current client".

        `copy-mode -q` leaves every mode of the pane, stacked ones included. `send-keys -X cancel`
        does not: it fails in clock and tree mode ("not in a mode"), and takes off one mode only.
        """
        if self._run("display-message", "-p", "-t", pane, "#{pane_in_mode}").stdout.strip() != "0":
            try:
                self._run("copy-mode", "-q", "-t", pane)
            except TmuxError:
                # tmux before 3.2 has no `copy-mode -q`; `cancel` still leaves copy mode there.
                self._run("send-keys", "-X", "-t", pane, "cancel")

    def type_line(self, name: str, text: str) -> None:
        """Type one line into the session and submit it.

        The text is typed as inert characters: control characters are dropped (a tab becomes a
        space), and so are trailing backslashes, which would turn Enter into a newline."""
        if "\n" in text or "\r" in text:
            raise ValueError("lanes only types single lines")
        text = CONTROL_CHARACTERS.sub("", text.replace("\t", " ")).rstrip("\\")
        pane = self._original_pane(name)
        self._leave_modes(pane)
        self._run("send-keys", "-t", pane, "-l", "--", text)
        time.sleep(SUBMIT_DELAY_SECONDS)
        self._leave_modes(pane)  # the developer may have scrolled during the pause
        self._run("send-keys", "-t", pane, "Enter")

    def capture(self, name: str) -> str:
        """The visible screen of the session's original pane as text."""
        return self._run("capture-pane", "-p", "-t", self._original_pane(name)).stdout

    def kill(self, name: str) -> None:
        """End the session. Does nothing when it is not there."""
        self._run("kill-session", "-t", _session(name), absent_ok=True)

    def kill_server(self) -> None:
        self._run("kill-server", absent_ok=True)

    def attach_argv(self, name: str) -> list[str]:
        """The command a person runs to look at the session."""
        return [TMUX, "-L", self.socket, "attach-session", "-t", _session(name)]
