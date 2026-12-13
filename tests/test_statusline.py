"""`lanes statusline`: the figure Claude Code feeds its status line, kept for `lanes status`."""

import json

from lanes.statusline import run_statusline

NOW = 1_797_183_000.5


def _env(tmp_path, **over):
    env = {"LANES_LANE": "shop-planner", "LANES_STATE_DIR": str(tmp_path)}
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


def _input(**fields):
    return json.dumps(
        {
            "session_id": "s1",
            "context_window": {"used_percentage": 33.6, "context_window_size": 200000},
            **fields,
        }
    )


def test_writes_context_file_and_prints_percent(tmp_path):
    shown = run_statusline(_input(), _env(tmp_path), NOW)

    assert shown == "lanes · shop-planner · context 34%"
    written = json.loads((tmp_path / "context" / "shop-planner.json").read_text())
    assert written == {
        "session_id": "s1",
        "used_percentage": 33.6,
        "context_window_size": 200000,
        "at": NOW,
    }
    # The file is replaced atomically: no temp file is left in the folder.
    assert [p.name for p in (tmp_path / "context").iterdir()] == ["shop-planner.json"]


def test_without_lane_env_writes_nothing(tmp_path):
    assert run_statusline(_input(), _env(tmp_path, LANES_LANE=None), NOW) == ""
    assert run_statusline(_input(), _env(tmp_path, LANES_STATE_DIR=None), NOW) == ""
    assert run_statusline(_input(), _env(tmp_path, LANES_LANE=""), NOW) == ""
    assert list(tmp_path.iterdir()) == []


def test_bad_json_returns_empty_and_does_not_raise(tmp_path):
    for garbage in ("", "not json", "[1, 2]", "null", '{"session_id": 5}'):
        assert run_statusline(garbage, _env(tmp_path), NOW) == ""
    assert list(tmp_path.iterdir()) == []


def test_missing_percentage_prints_lane_only(tmp_path):
    shown = run_statusline(
        json.dumps({"session_id": "s2", "context_window": {"used_percentage": None}}),
        _env(tmp_path),
        NOW,
    )

    assert shown == "lanes · shop-planner"
    # The file is still written, so the new session's id replaces the old session's figure.
    written = json.loads((tmp_path / "context" / "shop-planner.json").read_text())
    assert written == {
        "session_id": "s2",
        "used_percentage": None,
        "context_window_size": None,
        "at": NOW,
    }


def test_no_context_window_at_all_prints_lane_only(tmp_path):
    assert run_statusline(json.dumps({"session_id": "s2"}), _env(tmp_path), NOW) == (
        "lanes · shop-planner"
    )


def test_a_new_session_replaces_the_old_sessions_figure(tmp_path):
    run_statusline(_input(session_id="old"), _env(tmp_path), NOW)
    run_statusline(_input(session_id="new"), _env(tmp_path), NOW + 5)

    written = json.loads((tmp_path / "context" / "shop-planner.json").read_text())
    assert written["session_id"] == "new"
    assert written["at"] == NOW + 5


def test_a_state_folder_that_cannot_be_written_returns_empty(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")

    assert run_statusline(_input(), _env(tmp_path, LANES_STATE_DIR=str(blocker)), NOW) == ""


def test_a_lane_id_that_is_a_path_is_refused(tmp_path):
    assert run_statusline(_input(), _env(tmp_path, LANES_LANE="../escape"), NOW) == ""
    assert list(tmp_path.iterdir()) == []
