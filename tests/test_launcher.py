import datetime
import json
import re
import shlex
from dataclasses import replace
from pathlib import Path

from lanes import launcher
from lanes.config import Config, Lane, Manager, Project

STATE_DIR = Path("/tmp/lanes state")
SETTINGS = Path("/tmp/lanes state/hooks.json")


def make_lane(**overrides) -> Lane:
    fields = dict(
        id="app-impl",
        name="app impl",
        project_id="app",
        cwd=Path("/tmp/app"),
        command="/implement-and-ship the next plan",
    )
    fields.update(overrides)
    return Lane(**fields)


def make_cfg(*, claude: str = "claude", remote_control: bool = True, lane: Lane | None = None,
             manager_args: tuple[str, ...] = (), judge: bool = True,
             judge_model: str = "haiku") -> Config:
    lane = lane or make_lane()
    manager = Manager(
        name="session manager",
        cwd=Path("/tmp"),
        clear_at=datetime.time(4, 0),
        idle_minutes=30,
        claude_args=manager_args,
    )
    project = Project(id="app", path=Path("/tmp/app"), branch=None, lanes=(lane,))
    return Config(
        projects=(project,),
        manager=manager,
        claude=claude,
        keep_awake=True,
        remote_control=remote_control,
        poll_interval_seconds=300,
        judge=judge,
        judge_model=judge_model,
    )


# --- hooks settings ----------------------------------------------------------


def test_hook_events():
    assert launcher.HOOK_EVENTS == (
        "Stop", "StopFailure", "SessionStart", "UserPromptSubmit", "Notification",
    )


def test_hooks_settings_quotes_path_with_spaces():
    path = "/tmp/App Support/bin/lanes"
    settings = launcher.hooks_settings([path])

    assert set(settings["hooks"]) == set(launcher.HOOK_EVENTS)
    for event in launcher.HOOK_EVENTS:
        (group,) = settings["hooks"][event]
        (hook,) = group["hooks"]
        assert hook["type"] == "command"
        assert shlex.split(hook["command"]) == [path, "hook", event]


def test_only_the_stop_hook_gets_a_timeout_for_the_judge():
    settings = launcher.hooks_settings(["/usr/bin/lanes"])

    stop = settings["hooks"]["Stop"][0]["hooks"][0]
    assert stop["timeout"] == 120
    assert set(stop) == {"type", "command", "timeout"}
    for event in launcher.HOOK_EVENTS:
        if event != "Stop":
            assert set(settings["hooks"][event][0]["hooks"][0]) == {"type", "command"}


def test_hooks_settings_keeps_a_multi_word_lanes_command_apart():
    settings = launcher.hooks_settings(["/usr/bin/python3", "-m", "lanes"])
    command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert shlex.split(command) == ["/usr/bin/python3", "-m", "lanes", "hook", "Stop"]


def test_hooks_settings_sets_lanes_status_line():
    settings = launcher.hooks_settings(["/tmp/App Support/bin/lanes"])

    assert settings["statusLine"] == {
        "type": "command",
        "command": shlex.join(["/tmp/App Support/bin/lanes", "statusline"]),
        "padding": 0,
    }
    assert shlex.split(settings["statusLine"]["command"]) == [
        "/tmp/App Support/bin/lanes",
        "statusline",
    ]


def test_write_hooks_settings_writes_json_under_the_state_dir(tmp_path):
    state_dir = tmp_path / "new" / "state"  # does not exist yet
    path = launcher.write_hooks_settings(state_dir, ["/tmp/App Support/bin/lanes"])

    assert path == state_dir / "hooks.json"
    assert json.loads(path.read_text()) == launcher.hooks_settings(["/tmp/App Support/bin/lanes"])

    again = launcher.write_hooks_settings(state_dir, ["/other/lanes"])  # rewrite in place
    assert again == path
    assert json.loads(path.read_text()) == launcher.hooks_settings(["/other/lanes"])
    assert [p.name for p in state_dir.iterdir()] == ["hooks.json"]  # no temp files left behind


# --- lanes -------------------------------------------------------------------


def test_lane_argv_remote_control_toggle():
    lane = make_lane(name='shop "x" planner', claude_args=("--dangerously-skip-permissions",))

    on = launcher.lane_argv(make_cfg(remote_control=True, lane=lane), lane, SETTINGS)
    assert on == [
        "claude",
        "--dangerously-skip-permissions",
        "--name", 'shop "x" planner',
        "--remote-control", 'shop "x" planner',
        "--settings", str(SETTINGS),
    ]

    off = launcher.lane_argv(make_cfg(remote_control=False, lane=lane), lane, SETTINGS)
    assert off == [
        "claude",
        "--dangerously-skip-permissions",
        "--name", 'shop "x" planner',
        "--settings", str(SETTINGS),
    ]


def test_claude_command_is_split_like_a_shell_would():
    lane = make_lane()
    cfg = make_cfg(claude="'/tmp/App Support/claude' --verbose", remote_control=False, lane=lane)
    argv = launcher.lane_argv(cfg, lane, SETTINGS)
    assert argv[:2] == ["/tmp/App Support/claude", "--verbose"]
    assert argv[2:] == ["--name", "app impl", "--settings", str(SETTINGS)]

    cfg = make_cfg(claude="python tests/fake_claude.py", remote_control=False, lane=lane)
    assert launcher.lane_argv(cfg, lane, SETTINGS)[:2] == ["python", "tests/fake_claude.py"]
    assert launcher.manager_argv(cfg, SETTINGS)[:2] == ["python", "tests/fake_claude.py"]


def test_lane_env_contents():
    pattern = re.compile(r"^Queue: started with \d+ open", re.MULTILINE)
    lane = make_lane(done_pattern=pattern)
    cfg = make_cfg(lane=lane)
    assert launcher.lane_env(cfg, lane, STATE_DIR) == {
        "LANES_LANE": "app-impl",
        "LANES_STATE_DIR": str(STATE_DIR),
        "LANES_PROTOCOL": "1",
        "LANES_DONE_PATTERN": r"^Queue: started with \d+ open",
        "LANES_JUDGE": "1",
        "LANES_JUDGE_MODEL": "haiku",
        "LANES_CLAUDE": "claude",
    }

    bare = make_lane(protocol=False)
    assert launcher.lane_env(make_cfg(lane=bare), bare, STATE_DIR) == {
        "LANES_LANE": "app-impl",
        "LANES_STATE_DIR": str(STATE_DIR),
        "LANES_PROTOCOL": "0",
        "LANES_JUDGE": "1",
        "LANES_JUDGE_MODEL": "haiku",
        "LANES_CLAUDE": "claude",
    }


def test_lane_env_judge_settings_follow_the_config():
    lane = make_lane()
    cfg = make_cfg(
        lane=lane,
        claude="'/tmp/App Support/claude' --verbose",
        judge=False,
        judge_model="claude-haiku-9",
    )

    env = launcher.lane_env(cfg, lane, STATE_DIR)

    assert env["LANES_JUDGE"] == "0"
    assert env["LANES_JUDGE_MODEL"] == "claude-haiku-9"
    assert env["LANES_CLAUDE"] == "'/tmp/App Support/claude' --verbose"  # the raw string
    assert shlex.split(env["LANES_CLAUDE"]) == ["/tmp/App Support/claude", "--verbose"]


# --- the manager -------------------------------------------------------------


def test_manager_argv_has_prompt():
    cfg = make_cfg(remote_control=True, manager_args=("--dangerously-skip-permissions",))
    assert launcher.manager_argv(cfg, SETTINGS) == [
        "claude",
        "--dangerously-skip-permissions",
        "--name", "session manager",
        "--remote-control", "session manager",
        "--settings", str(SETTINGS),
        "--append-system-prompt", launcher.MANAGER_PROMPT,
    ]

    cfg = replace(cfg, remote_control=False)
    argv = launcher.manager_argv(cfg, SETTINGS)
    assert "--remote-control" not in argv
    assert argv[-2:] == ["--append-system-prompt", launcher.MANAGER_PROMPT]


def test_manager_prompt_text():
    assert launcher.MANAGER_PROMPT == (
        "You are the lanes session manager. Use the lanes skill for every request about lanes, "
        "sessions, plans, status or notifications. Messages that start with (lanes) come from the "
        "lanes daemon, not from the developer; follow the lanes skill for them."
    )


def test_manager_env(monkeypatch):
    for name in ("LANES_CONFIG", "LANES_TMUX_SOCKET"):
        monkeypatch.delenv(name, raising=False)

    assert launcher.manager_env(STATE_DIR) == {
        "LANES_LANE": "manager",
        "LANES_STATE_DIR": str(STATE_DIR),
    }


def test_manager_env_passes_on_the_config_and_the_tmux_socket_the_daemon_runs_with(monkeypatch):
    monkeypatch.setenv("LANES_CONFIG", "/elsewhere/lanes.toml")
    monkeypatch.setenv("LANES_TMUX_SOCKET", "lanes-other")

    assert launcher.manager_env(STATE_DIR) == {
        "LANES_LANE": "manager",
        "LANES_STATE_DIR": str(STATE_DIR),
        "LANES_CONFIG": "/elsewhere/lanes.toml",
        "LANES_TMUX_SOCKET": "lanes-other",
    }


def test_manager_env_passes_on_only_what_is_set(monkeypatch):
    monkeypatch.setenv("LANES_CONFIG", "/elsewhere/lanes.toml")
    monkeypatch.delenv("LANES_TMUX_SOCKET", raising=False)

    env = launcher.manager_env(STATE_DIR)

    assert env["LANES_CONFIG"] == "/elsewhere/lanes.toml"
    assert "LANES_TMUX_SOCKET" not in env


def test_manager_env_ignores_variables_that_are_set_but_empty(monkeypatch):
    monkeypatch.setenv("LANES_CONFIG", "")
    monkeypatch.setenv("LANES_TMUX_SOCKET", "")

    assert set(launcher.manager_env(STATE_DIR)) == {"LANES_LANE", "LANES_STATE_DIR"}


def test_manager_env_takes_an_environment_to_read_from():
    env = launcher.manager_env(STATE_DIR, {"LANES_CONFIG": "/c.toml", "EDITOR": "vi"})

    assert env == {
        "LANES_LANE": "manager",
        "LANES_STATE_DIR": str(STATE_DIR),
        "LANES_CONFIG": "/c.toml",
    }
