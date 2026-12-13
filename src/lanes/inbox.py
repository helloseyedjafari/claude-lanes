"""The file inbox: how hooks and the CLI talk to the daemon.

Hooks write event files and the CLI writes command files into `<state_dir>/inbox/`. The
daemon drains them. A command's reply comes back as `<state_dir>/replies/<id>.json`. Every
file is written to a `.tmp` name and renamed into place, so a reader never sees half a file.

Delivery is at-least-once. `drain` does not delete what it reads: it moves each file into
`inbox/processing/`, and the daemon calls `ack` once the state those items changed is saved. A
daemon that dies in between leaves the files there, and the next one reads them first with
`recover`.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from lanes.machine import Event

_POLL_SECONDS = 0.05
_PROCESSING = "processing"


def _write_atomic(path: Path, body: dict[str, Any]) -> None:
    """Write `body` as JSON to `path` via a `.tmp` sibling and `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(body), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _quarantine(path: Path) -> None:
    """Rename a file that cannot be used to `<name>.bad`; if even that fails, leave it."""
    try:
        os.replace(path, path.with_name(path.name + ".bad"))
    except OSError:
        pass


def _claim(path: Path) -> None:
    """Move a file that was read into `processing/`; if that fails, quarantine it instead."""
    folder = path.parent / _PROCESSING
    try:
        folder.mkdir(exist_ok=True)
        os.replace(path, folder / path.name)
    except OSError:
        _quarantine(path)


def _new_inbox_path(state_dir: Path) -> Path:
    name = f"{time.time_ns():020d}-{os.getpid()}-{uuid.uuid4().hex[:6]}.json"
    return state_dir / "inbox" / name


def write_event(state_dir: Path, ev: Event) -> Path:
    """Write the event as `{"type": "event", ...}` into the inbox. Returns the file's path."""
    path = _new_inbox_path(state_dir)
    _write_atomic(path, {"type": "event", **ev.to_json()})
    return path


def write_command(state_dir: Path, command: str, target: str | None, text: str | None) -> str:
    """Write a command file into the inbox. Returns the command id to wait a reply on."""
    command_id = uuid.uuid4().hex
    body = {
        "type": "command",
        "id": command_id,
        "command": command,
        "target": target,
        "text": text,
        "ts": time.time(),
    }
    _write_atomic(_new_inbox_path(state_dir), body)
    return command_id


def write_body(state_dir: Path, body: dict[str, Any]) -> Path:
    """Put an item that `drain` returned back into the inbox, as its own file.

    The body is written as it is (a command keeps its id, so the CLI waiting on it is still
    answered). The name is a fresh one, so items handed back in order drain in that order.
    """
    path = _new_inbox_path(state_dir)
    _write_atomic(path, body)
    return path


def _parse(raw: bytes) -> dict[str, Any] | None:
    """The JSON object in `raw`; None when it is anything else, or not JSON."""
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:  # a JSON error or invalid UTF-8
        return None
    return body if isinstance(body, dict) else None


def drain(state_dir: Path) -> list[dict[str, Any]]:
    """Read every complete inbox file, in file-name order, and move each into `processing/`.

    Nothing is deleted: `ack` does that once the caller has saved what the bodies changed. A file
    that is not a JSON object is renamed to `<name>.bad`, so it is kept for inspection and never
    read again. `*.tmp` files are writes still in flight and are left alone. A file that was read
    but cannot be moved is renamed to `.bad` as well; if even that fails, it stays, and its body
    is still returned.
    """
    inbox_dir = state_dir / "inbox"
    try:
        paths = sorted(inbox_dir.glob("*.json"))
    except OSError:
        return []
    drained: list[dict[str, Any]] = []
    for path in paths:
        try:
            raw = path.read_bytes()
        except OSError:
            continue  # taken by another drain, or not a readable file: leave it be
        body = _parse(raw)
        if body is None:
            _quarantine(path)
        else:
            drained.append(body)
            _claim(path)
    return drained


def recover(state_dir: Path) -> list[dict[str, Any]]:
    """What a daemon that died left in `processing/`, in file-name order. Nothing is moved.

    The new daemon applies these before anything `drain` returns, and `ack`s them after its first
    save. A file that is not a JSON object is renamed to `.bad`.
    """
    try:
        paths = sorted((state_dir / "inbox" / _PROCESSING).glob("*.json"))
    except OSError:
        return []
    found: list[dict[str, Any]] = []
    for path in paths:
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        body = _parse(raw)
        if body is None:
            _quarantine(path)
        else:
            found.append(body)
    return found


def ack(state_dir: Path) -> None:
    """Delete everything in `processing/`: the items drained so far are saved. Never raises."""
    folder = state_dir / "inbox" / _PROCESSING
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for path in entries:
        try:
            if path.is_file():
                path.unlink(missing_ok=True)
        except OSError:
            pass  # it is read again at the next start; applying an item twice beats losing it


def write_reply(state_dir: Path, id: str, ok: bool, message: str) -> None:
    """Answer command `id`: the CLI waiting on it picks the reply up."""
    _write_atomic(state_dir / "replies" / f"{id}.json", {"id": id, "ok": ok, "message": message})


def wait_reply(state_dir: Path, id: str, timeout: float = 10.0) -> dict[str, Any] | None:
    """Wait up to `timeout` seconds for the reply to command `id`; read and delete it.

    Returns None when no reply arrived in time. The reply file is checked at least once.
    """
    path = state_dir / "replies" / f"{id}.json"
    deadline = time.monotonic() + timeout
    while True:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        else:
            path.unlink(missing_ok=True)
            return json.loads(raw)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(_POLL_SECONDS, remaining))
