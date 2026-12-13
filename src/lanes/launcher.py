"""What lanes starts inside tmux: the `claude` command line and environment for a lane and for the
session manager, and the settings file that wires Claude Code's hooks to `lanes hook` and its
status line to `lanes statusline`."""

from __future__ import annotations

import json
import os
import shlex
import tempfile
from collections.abc import Mapping
from pathlib import Path

from lanes.config import Config, Lane

HOOK_EVENTS = ("Stop", "StopFailure", "SessionStart", "UserPromptSubmit", "Notification")

HOOKS_FILE = "hooks.json"

# Seconds Claude Code lets the Stop hook run: it waits for the judge, which has its own timeout.
STOP_HOOK_TIMEOUT_SECONDS = 120

MANAGER_PROMPT = (
    "You are the lanes session manager. Use the lanes skill for every request about lanes, "
    "sessions, plans, status or notifications. Messages that start with (lanes) come from the "
    "lanes daemon, not from the developer; follow the lanes skill for them."
)


def hooks_settings(lanes_cmd: list[str]) -> dict:
    """A Claude Code settings document that runs `<lanes_cmd> hook <Event>` for each hook event,
    and `<lanes_cmd> statusline` as the status line.

    The status line is how Claude Code tells lanes how full a session's context is (`lanes
    status` shows it). These settings only apply to the sessions lanes starts, so the developer's
    other sessions are left alone; in lanes' own sessions this status line takes the place of any
    status line of theirs.

    Each command is one shell string, so every part of `lanes_cmd` is quoted: the executable may
    live under a path with spaces."""
    return {
        "statusLine": {
            "type": "command",
            "command": shlex.join([*lanes_cmd, "statusline"]),
            "padding": 0,
        },
        "hooks": {
            event: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": shlex.join([*lanes_cmd, "hook", event]),
                            **({"timeout": STOP_HOOK_TIMEOUT_SECONDS} if event == "Stop" else {}),
                        }
                    ]
                }
            ]
            for event in HOOK_EVENTS
        }
    }


def write_hooks_settings(state_dir: Path, lanes_cmd: list[str]) -> Path:
    """Write the hooks settings to `<state_dir>/hooks.json` and return that path.

    Replaced atomically: a session starting while the file is rewritten never reads half of it."""
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / HOOKS_FILE
    fd, tmp_name = tempfile.mkstemp(dir=state_dir, prefix=f".{HOOKS_FILE}.")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(hooks_settings(lanes_cmd), handle, indent=2)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path


def _claude_command(cfg: Config) -> list[str]:
    """`cfg.claude` may be more than one word (a wrapper and its script, or a quoted path)."""
    return shlex.split(cfg.claude)


def _session_flags(cfg: Config, name: str, settings: Path) -> list[str]:
    return [
        "--name", name,
        *(["--remote-control", name] if cfg.remote_control else []),
        "--settings", str(settings),
    ]


def lane_argv(cfg: Config, lane: Lane, settings: Path) -> list[str]:
    return [*_claude_command(cfg), *lane.claude_args, *_session_flags(cfg, lane.name, settings)]


def lane_env(cfg: Config, lane: Lane, state_dir: Path) -> dict[str, str]:
    env = {
        "LANES_LANE": lane.id,
        "LANES_STATE_DIR": str(state_dir),
        "LANES_PROTOCOL": "1" if lane.protocol else "0",
        "LANES_JUDGE": "1" if cfg.judge else "0",
        "LANES_JUDGE_MODEL": cfg.judge_model,
        "LANES_CLAUDE": cfg.claude,  # the raw string: the hook splits it like `_claude_command`
    }
    if lane.done_pattern is not None:
        env["LANES_DONE_PATTERN"] = lane.done_pattern.pattern
    return env


def manager_argv(cfg: Config, settings: Path) -> list[str]:
    return [
        *_claude_command(cfg),
        *cfg.manager.claude_args,
        *_session_flags(cfg, cfg.manager.name, settings),
        "--append-system-prompt", MANAGER_PROMPT,
    ]


# What the manager's own `lanes` commands need to find the daemon they belong to. tmux does not
# hand the daemon's `LANES_*` variables on to the sessions it starts, so these are set explicitly.
_MANAGER_PASSES_ON = ("LANES_CONFIG", "LANES_TMUX_SOCKET")


def manager_env(state_dir: Path, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The manager's environment: its lane id and state folder, and the config file and tmux
    socket the daemon itself runs with, when it was told them (an empty value is not told)."""
    source = os.environ if environ is None else environ
    env = {"LANES_LANE": "manager", "LANES_STATE_DIR": str(state_dir)}
    for name in _MANAGER_PASSES_ON:
        if value := source.get(name):
            env[name] = value
    return env
