"""Shared by the daemon, CLI and integration tests: a config writer."""

from __future__ import annotations

import json
import os
from pathlib import Path


SRC = Path(__file__).resolve().parent.parent / "src"


def with_src_on_path(environ: dict[str, str]) -> dict[str, str]:
    """A copy of `environ` where `python -m lanes` works even when lanes is not installed."""
    existing = environ.get("PYTHONPATH")
    return {**environ, "PYTHONPATH": f"{SRC}{os.pathsep}{existing}" if existing else str(SRC)}


def literal(value: str) -> str:
    """A TOML literal string: no escapes, so a path or a command goes in as it is."""
    assert "'" not in value and "\n" not in value
    return f"'{value}'"


def write_config(
    path: Path,
    *,
    project_path: Path,
    manager_cwd: Path,
    lanes: list[dict],
    claude: str = "claude",
    project_id: str = "p",
    branch: str | None = None,
    defaults: dict | None = None,
) -> Path:
    """Write a config with one project and the given lanes.

    A lane is a dict: `id` and `command` are needed, `name`, `wake_after` (list) and
    `wake_on_commits` (bool) are optional. Defaults make runs fast: no clear delay, a one second
    poll and limit retry, no keep-awake hold.
    """
    settings = {
        "claude": literal(claude),
        "claude_args": "[]",
        "keep_awake": "false",
        "poll_interval_seconds": "1",
        "clear_delay_seconds": "0",
        "limit_retry_seconds": "2",
    }
    for key, value in (defaults or {}).items():
        settings[key] = value
    text = "[defaults]\n" + "".join(f"{key} = {value}\n" for key, value in settings.items())
    text += f"\n[manager]\nname = 'session manager'\ncwd = {literal(str(manager_cwd))}\n"
    text += f"\n[[project]]\nid = {literal(project_id)}\npath = {literal(str(project_path))}\n"
    if branch:
        text += f"branch = {literal(branch)}\n"
    for lane in lanes:
        text += f"\n[[project.lane]]\nid = {literal(lane['id'])}\n"
        text += f"name = {json.dumps(lane.get('name', lane['id']))}\n"
        text += f"command = {literal(lane.get('command', '/work'))}\n"
        if "wake_on_commits" in lane:
            text += f"wake_on_commits = {'true' if lane['wake_on_commits'] else 'false'}\n"
        if lane.get("wake_after"):
            items = ", ".join(literal(name) for name in lane["wake_after"])
            text += f"wake_after = [{items}]\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path
