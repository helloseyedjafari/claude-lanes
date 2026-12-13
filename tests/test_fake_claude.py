"""The stand-in `claude`, in print mode: the judge call that lanes' Stop hook makes."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

FAKE = Path(__file__).resolve().parent / "fake_claude.py"
ARGV = [sys.executable, str(FAKE), "-p", "--model", "haiku", "--output-format", "json"]


def ask(message: str, tmp_path: Path, **env) -> subprocess.CompletedProcess:
    return subprocess.run(
        ARGV,
        input=message,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", **env},
        cwd=tmp_path,
    )


def verdict_of(done: subprocess.CompletedProcess) -> str:
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)
    assert result["type"] == "result"
    assert result["subtype"] == "success"
    assert result["is_error"] is False
    assert result["structured_output"]["reason"] == "fake judge"
    return result["structured_output"]["verdict"]


@pytest.mark.parametrize(
    "message, expected",
    [
        ("built it\nLANES: DONE", "DONE"),
        ("nothing\nLANES: NOTHING TO DO\n", "NOTHING_TO_DO"),
        ("which?\nLANES: WAITING", "WAITING"),
        ("**LANES: DONE**", "DONE"),
        ("lanes: waiting.  ", "WAITING"),
        ("Committed 1.txt; all done.", "WAITING"),  # no marker
        ("", "WAITING"),
        ("LANES: DONE\nbut then more text", "WAITING"),  # only the last line counts
    ],
)
def test_the_verdict_comes_from_the_last_marker(tmp_path, message, expected):
    assert verdict_of(ask(message, tmp_path)) == expected


def test_a_set_verdict_wins_over_the_marker(tmp_path):
    done = ask("x\nLANES: WAITING", tmp_path, FAKE_JUDGE_VERDICT="DONE")

    assert verdict_of(done) == "DONE"


def test_fail_exits_1_with_no_output(tmp_path):
    done = ask("x\nLANES: DONE", tmp_path, FAKE_JUDGE="fail")

    assert done.returncode == 1
    assert done.stdout == ""


def test_each_verdict_is_logged_when_a_script_dir_is_set(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()

    ask("a\nLANES: DONE", tmp_path, FAKE_SCRIPT_DIR=str(scripts))
    ask("b\nLANES: WAITING", tmp_path, FAKE_SCRIPT_DIR=str(scripts))
    ask("c", tmp_path, FAKE_SCRIPT_DIR=str(scripts), FAKE_JUDGE_VERDICT="NOTHING_TO_DO")

    assert (scripts / "judge.log").read_text().splitlines() == ["DONE", "WAITING", "NOTHING_TO_DO"]


def test_nothing_is_logged_without_a_script_dir(tmp_path):
    ask("a\nLANES: DONE", tmp_path)

    assert list(tmp_path.iterdir()) == []


# --- the session side: what a block continuation looks like ---


def run_session(tmp_path: Path, replies: list, block: bool = True) -> list[dict]:
    """Drive the fake as a lane session with one typed line, and return the Stop payloads its
    hook command was given. The hook is a stand-in that blocks the first Stop (when `block`)."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "lane.json").write_text(json.dumps(replies))
    seen = tmp_path / "stops.jsonl"
    hook = tmp_path / "hook.py"
    hook.write_text(
        "import json, sys\n"
        "payload = json.load(sys.stdin)\n"
        f"open({str(seen)!r}, 'a').write(json.dumps(payload) + '\\n')\n"
        f"block = {block!r} and not payload['stop_hook_active']\n"
        "if block:\n"
        "    print(json.dumps({'decision': 'block', 'reason': 'lanes: end with a marker'}))\n"
    )
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": f"{sys.executable} {hook}"}]}]}})
    )
    done = subprocess.run(
        [sys.executable, str(FAKE), "--settings", str(settings)],
        input="go\n",
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "LANES_LANE": "lane", "FAKE_SCRIPT_DIR": str(scripts)},
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in seen.read_text().splitlines()]


def test_after_a_block_the_continuation_is_a_new_short_message_not_the_old_one_plus_a_marker(tmp_path):
    first, second = run_session(tmp_path, ["the whole report\nwith two lines"])

    assert first["last_assistant_message"] == "the whole report\nwith two lines"
    assert first["stop_hook_active"] is False
    assert second["last_assistant_message"] == "LANES: WAITING"
    assert second["stop_hook_active"] is True


def test_a_script_entry_with_two_messages_says_what_the_continuation_is(tmp_path):
    first, second = run_session(tmp_path, [["the whole report", "LANES: DONE"]])

    assert first["last_assistant_message"] == "the whole report"
    assert second["last_assistant_message"] == "LANES: DONE"
    assert second["stop_hook_active"] is True


def test_no_block_means_no_continuation(tmp_path):
    [only] = run_session(tmp_path, [["the whole report\nLANES: DONE", "LANES: WAITING"]], block=False)

    assert only["last_assistant_message"] == "the whole report\nLANES: DONE"
    assert only["stop_hook_active"] is False


# --- a session that comes up late ---


def session_start_times(tmp_path: Path, delay: str | None) -> tuple[float, float]:
    """Run the fake as a lane with no typed input; return when it was launched and when its
    SessionStart hook ran."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    if delay is not None:
        (scripts / "lane.start_delay").write_text(delay)
    hook = tmp_path / "hook.py"
    hook.write_text(
        f"import time\nopen({str(tmp_path / 'started')!r}, 'w').write(str(time.time()))\n"
    )
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": f"{sys.executable} {hook}"}]}]}}
        )
    )
    launched = time.time()
    done = subprocess.run(
        [sys.executable, str(FAKE), "--settings", str(settings)],
        input="",
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "LANES_LANE": "lane", "FAKE_SCRIPT_DIR": str(scripts)},
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr
    return launched, float((tmp_path / "started").read_text())


def test_a_start_delay_file_holds_back_the_first_session_start(tmp_path):
    launched, started = session_start_times(tmp_path, "1.5")

    assert started - launched >= 1.5


def test_without_a_start_delay_file_the_session_starts_at_once(tmp_path):
    launched, started = session_start_times(tmp_path, None)

    assert started - launched < 1.5
