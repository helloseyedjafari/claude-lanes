import datetime
import re
from pathlib import Path

import pytest

from lanes import paths
from lanes.config import EXAMPLE_CONFIG, ConfigError, load_config


def write_config(tmp_path: Path, body: str) -> Path:
    """Write `body` as a config; `@PROJ@` is replaced by an existing project dir."""
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    path = tmp_path / "config.toml"
    path.write_text(body.replace("@PROJ@", str(proj)))
    return path


def one_lane(extra: str = "", lane_id: str = "app-impl") -> str:
    return f"""
[[project]]
id = "app"
path = "@PROJ@"

  [[project.lane]]
  id = "{lane_id}"
  name = "app impl"
  command = "/implement-and-ship the next plan"
{extra}
"""


# --- the example file and defaults ---------------------------------------


def test_example_config_parses(tmp_path):
    app = tmp_path / "my-app"
    site = tmp_path / "my-site"
    app.mkdir()
    site.mkdir()
    text = EXAMPLE_CONFIG.replace("~/code/my-app", str(app)).replace("~/code/my-site", str(site))
    path = tmp_path / "config.toml"
    path.write_text(text)

    cfg = load_config(path)

    assert len(cfg.projects) == 2
    assert len(cfg.lanes()) == 3
    assert cfg.lane("app-implementer").wake_after == ("app-planner",)
    assert cfg.lane("app-planner").wake_on_commits is False
    assert cfg.lane("app-implementer").wake_on_commits is True
    assert cfg.lane("site-implementer").project_id == "site"
    assert cfg.project("app").path == app
    assert cfg.judge is True
    assert cfg.judge_model == "haiku"


def test_example_config_documents_the_judge_keys():
    assert (
        "# A Haiku model judges how each run ended; the LANES: markers are hints and the fallback.\n"
        "# Costs one short Haiku call per stop.\n"
        "judge = true\n"
    ) in EXAMPLE_CONFIG
    lines = EXAMPLE_CONFIG.splitlines()
    index = lines.index('judge_model = "haiku"')
    assert lines[index - 1].startswith("# ")  # a comment for each key


def test_example_config_runs_manager_in_lanes_own_folder_and_explains_why():
    lines = EXAMPLE_CONFIG.splitlines()

    assert not any(line.startswith("cwd") for line in lines)  # left unset
    index = lines.index('# cwd = "~/code"')
    block = []
    for line in reversed(lines[:index]):
        if not line.startswith("# "):
            break
        block.append(line)
    text = " ".join(reversed(block))
    assert "own folder" in text
    assert "home folder" in text
    assert "trust" in text
    assert "lanes attach manager" in text


def test_example_config_does_not_skip_permissions_by_default():
    lines = EXAMPLE_CONFIG.splitlines()

    assert "claude_args = []" in lines
    active = [line for line in lines if not line.lstrip().startswith("#")]
    assert not any("--dangerously-skip-permissions" in line for line in active)
    commented = [line for line in lines if "--dangerously-skip-permissions" in line]
    assert commented and all(line.startswith("# ") for line in commented)
    advice = "\n".join(lines)
    assert "--allowedTools" in advice
    assert "permission prompt" in advice


def test_defaults_applied(tmp_path):
    path = write_config(
        tmp_path,
        """
[defaults]
claude_args = ["--model", "x"]

[[project]]
id = "app"
path = "@PROJ@"

  [[project.lane]]
  id = "app-impl"
  name = "app impl"
  command = "/go"
""",
    )

    lane = load_config(path).lane("app-impl")

    assert lane.clear_delay_seconds == 120
    assert lane.limit_retry_seconds == 3600
    assert lane.start_timeout_seconds == 90
    assert lane.protocol is True
    assert lane.retry_api_errors is True
    assert lane.claude_args == ("--model", "x")
    assert lane.wake_after == ()
    assert lane.wake_on_commits is True
    assert lane.done_pattern is None


def test_global_and_manager_defaults(tmp_path):
    path = write_config(tmp_path, "")

    cfg = load_config(path)

    assert cfg.projects == ()
    assert cfg.claude == "claude"
    assert cfg.keep_awake is False  # opt-in: lanes leaves sleep alone unless asked
    assert cfg.remote_control is True
    assert cfg.poll_interval_seconds == 300
    assert cfg.judge is True
    assert cfg.judge_model == "haiku"
    assert cfg.manager.name == "session manager"
    assert cfg.manager.cwd is None  # unset: the daemon runs the manager in its own folder
    assert cfg.manager.clear_at == datetime.time(4, 0)
    assert cfg.manager.idle_minutes == 30
    assert cfg.manager.claude_args == ()
    assert cfg.manager.retry_api_errors is True


def test_global_settings_and_manager_overrides(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "code").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    path = write_config(
        tmp_path,
        """
[defaults]
claude = "/opt/bin/claude"
claude_args = ["--a"]
keep_awake = false
remote_control = false
poll_interval_seconds = 60
clear_delay_seconds = 5
limit_retry_seconds = 10
start_timeout_seconds = 15
protocol = false
judge = false
judge_model = "claude-haiku-4-5"

[manager]
name = "boss"
cwd = "~/code"
clear_at = "23:45"
idle_minutes = 5
""" + one_lane(),
    )

    cfg = load_config(path)

    assert cfg.claude == "/opt/bin/claude"
    assert cfg.keep_awake is False
    assert cfg.remote_control is False
    assert cfg.poll_interval_seconds == 60
    assert cfg.judge is False
    assert cfg.judge_model == "claude-haiku-4-5"
    assert cfg.manager.name == "boss"
    assert cfg.manager.cwd == home / "code"
    assert cfg.manager.clear_at == datetime.time(23, 45)
    assert cfg.manager.idle_minutes == 5
    assert cfg.manager.claude_args == ("--a",)  # inherits [defaults]
    lane = cfg.lane("app-impl")
    assert (lane.clear_delay_seconds, lane.limit_retry_seconds, lane.start_timeout_seconds) == (5, 10, 15)
    assert lane.protocol is False


def test_manager_claude_args_can_differ_from_defaults(tmp_path):
    path = write_config(
        tmp_path,
        """
[defaults]
claude_args = ["--a"]

[manager]
claude_args = ["--b"]
""",
    )

    assert load_config(path).manager.claude_args == ("--b",)


def test_lane_overrides_defaults(tmp_path):
    path = write_config(
        tmp_path,
        """
[defaults]
claude_args = ["--a"]
""" + one_lane(
            """
  clear_delay_seconds = 1
  limit_retry_seconds = 2
  start_timeout_seconds = 3
  protocol = false
  claude_args = []
  wake_on_commits = false
  wake_after = ["app-impl"]
  done_pattern = '^Queue: started with \\d+ open'
"""
        ),
    )

    lane = load_config(path).lane("app-impl")

    assert (lane.clear_delay_seconds, lane.limit_retry_seconds, lane.start_timeout_seconds) == (1, 2, 3)
    assert lane.protocol is False
    assert lane.claude_args == ()  # its own empty list wins over [defaults]
    assert lane.wake_on_commits is False
    assert lane.wake_after == ("app-impl",)


def test_retry_api_errors_off_in_defaults_reaches_every_lane_and_the_manager(tmp_path):
    path = write_config(tmp_path, "[defaults]\nretry_api_errors = false\n" + one_lane())

    cfg = load_config(path)

    assert cfg.lane("app-impl").retry_api_errors is False
    assert cfg.manager.retry_api_errors is False


def test_a_lane_can_turn_retry_api_errors_back_on(tmp_path):
    path = write_config(
        tmp_path,
        """
[defaults]
retry_api_errors = false

[[project]]
id = "app"
path = "@PROJ@"

  [[project.lane]]
  id = "app-on"
  command = "/go"
  retry_api_errors = true

  [[project.lane]]
  id = "app-inherits"
  command = "/go"
""",
    )

    cfg = load_config(path)

    assert cfg.lane("app-on").retry_api_errors is True
    assert cfg.lane("app-inherits").retry_api_errors is False
    assert cfg.manager.retry_api_errors is False  # the manager follows [defaults] alone


def test_a_lane_can_turn_retry_api_errors_off(tmp_path):
    path = write_config(tmp_path, one_lane("  retry_api_errors = false\n"))

    cfg = load_config(path)

    assert cfg.lane("app-impl").retry_api_errors is False
    assert cfg.manager.retry_api_errors is True


@pytest.mark.parametrize("value", ['"yes"', "1", "0", "[true]"])
def test_a_non_bool_retry_api_errors_in_defaults_names_the_key(tmp_path, value):
    with pytest.raises(ConfigError) as err:
        load_config(write_config(tmp_path, f"[defaults]\nretry_api_errors = {value}\n"))
    assert "retry_api_errors" in str(err.value)
    assert "[defaults]" in str(err.value)


@pytest.mark.parametrize("value", ['"yes"', "1", "0"])
def test_a_non_bool_retry_api_errors_on_a_lane_names_the_lane_and_the_key(tmp_path, value):
    with pytest.raises(ConfigError) as err:
        load_config(write_config(tmp_path, one_lane(f"  retry_api_errors = {value}\n")))
    assert "app-impl" in str(err.value)
    assert "retry_api_errors" in str(err.value)


def test_retry_api_errors_is_not_a_manager_key(tmp_path):
    with pytest.raises(ConfigError, match="retry_api_errors"):
        load_config(write_config(tmp_path, "[manager]\nretry_api_errors = false\n"))


def test_example_config_documents_retry_api_errors():
    lines = EXAMPLE_CONFIG.splitlines()
    index = lines.index("retry_api_errors = true")
    assert lines[index - 1].startswith("# ")  # a comment for the key
    overrides = next(i for i, line in enumerate(lines) if "Per-lane overrides" in line)
    assert "retry_api_errors" in " ".join(lines[overrides : overrides + 2])


def test_done_pattern_matches_a_line_of_the_message(tmp_path):
    path = write_config(
        tmp_path, one_lane("  done_pattern = '^Queue: started with \\d+ open'\n")
    )

    pattern = load_config(path).lane("app-impl").done_pattern

    assert isinstance(pattern, re.Pattern)
    assert pattern.search("report\nQueue: started with 3 open, closed 1")
    assert not pattern.search("Not Queue: started with 3 open")


def test_lane_name_defaults_to_id_and_cwd_is_the_project_path(tmp_path):
    path = write_config(
        tmp_path,
        """
[[project]]
id = "app"
path = "@PROJ@"
branch = "develop"

  [[project.lane]]
  id = "app-impl"
  command = "/go"
""",
    )

    cfg = load_config(path)

    lane = cfg.lane("app-impl")
    assert lane.name == "app-impl"
    assert lane.cwd == tmp_path / "proj"
    assert lane.project_id == "app"
    assert cfg.project("app").branch == "develop"
    assert cfg.project("app").lanes == (lane,)


def test_project_branch_is_optional(tmp_path):
    cfg = load_config(write_config(tmp_path, one_lane()))

    assert cfg.project("app").branch is None


def test_tilde_is_expanded_in_project_paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "code" / "thing").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    path = tmp_path / "config.toml"
    path.write_text('[[project]]\nid = "thing"\npath = "~/code/thing"\n')

    assert load_config(path).project("thing").path == home / "code" / "thing"


def test_relative_project_paths_are_resolved_against_the_config_files_folder(tmp_path, monkeypatch):
    (tmp_path / "conf" / "work" / "thing").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # the daemon under launchd or systemd starts in `/`, not here
    path = tmp_path / "conf" / "config.toml"
    path.write_text('[[project]]\nid = "thing"\npath = "work/thing"\n')

    assert load_config(path).project("thing").path == tmp_path / "conf" / "work" / "thing"


def test_a_relative_config_path_gives_the_same_resolved_paths(tmp_path, monkeypatch):
    (tmp_path / "conf" / "proj").mkdir(parents=True)
    (tmp_path / "conf" / "config.toml").write_text('[[project]]\nid = "p"\npath = "../conf/proj"\n')
    monkeypatch.chdir(tmp_path)

    path = load_config(Path("conf") / "config.toml").project("p").path

    assert path == tmp_path / "conf" / "proj"  # absolute, with the `..` folded away


def test_a_relative_project_path_that_is_missing_is_an_error_naming_the_resolved_path(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[[project]]\nid = "p"\npath = "nope"\n')

    with pytest.raises(ConfigError, match=re.escape(str(tmp_path / "nope"))):
        load_config(path)


def test_tilde_is_expanded_before_a_path_counts_as_relative(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "thing").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    (tmp_path / "conf").mkdir()
    path = tmp_path / "conf" / "config.toml"
    path.write_text('[[project]]\nid = "p"\npath = "~/thing"\n')

    assert load_config(path).project("p").path == home / "thing"


def test_manager_cwd_defaults_to_unset(tmp_path):
    assert load_config(write_config(tmp_path, "[manager]\nname = \"boss\"\n")).manager.cwd is None


def test_a_relative_manager_cwd_is_resolved_against_the_config_files_folder(tmp_path, monkeypatch):
    (tmp_path / "conf" / "mgr").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "conf" / "config.toml"
    path.write_text('[manager]\ncwd = "mgr"\n')

    assert load_config(path).manager.cwd == tmp_path / "conf" / "mgr"


def test_manager_cwd_must_exist(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(f'[manager]\ncwd = "{tmp_path / "nope"}"\n')

    with pytest.raises(ConfigError, match=r"\[manager\] cwd .*nope.*does not exist or is not a directory"):
        load_config(path)


def test_manager_cwd_must_be_a_directory(tmp_path):
    (tmp_path / "file").write_text("x")
    path = tmp_path / "config.toml"
    path.write_text(f'[manager]\ncwd = "{tmp_path / "file"}"\n')

    with pytest.raises(ConfigError, match=r"\[manager\] cwd .*not a directory"):
        load_config(path)


def test_lookups(tmp_path):
    cfg = load_config(write_config(tmp_path, one_lane()))

    assert [lane.id for lane in cfg.lanes()] == ["app-impl"]
    assert cfg.lane("app-impl").command == "/implement-and-ship the next plan"
    with pytest.raises(KeyError):
        cfg.lane("nope")
    with pytest.raises(KeyError):
        cfg.project("nope")


# --- rejected configs -----------------------------------------------------


def test_duplicate_lane_id_rejected(tmp_path):
    body = one_lane() + """
  [[project.lane]]
  id = "app-impl"
  command = "/again"
"""
    with pytest.raises(ConfigError, match="app-impl"):
        load_config(write_config(tmp_path, body))


def test_duplicate_lane_id_across_projects_rejected(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    body = one_lane() + f"""
[[project]]
id = "site"
path = "{other}"

  [[project.lane]]
  id = "app-impl"
  command = "/again"
"""
    with pytest.raises(ConfigError, match="app-impl"):
        load_config(write_config(tmp_path, body))


def test_unknown_wake_after_rejected(tmp_path):
    body = one_lane('  wake_after = ["ghost-lane"]\n')
    with pytest.raises(ConfigError) as err:
        load_config(write_config(tmp_path, body))
    assert "app-impl" in str(err.value)
    assert "ghost-lane" in str(err.value)


def test_wake_after_may_name_a_lane_of_another_project(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    body = one_lane('  wake_after = ["site-planner"]\n') + f"""
[[project]]
id = "site"
path = "{other}"

  [[project.lane]]
  id = "site-planner"
  command = "/plan"
"""
    cfg = load_config(write_config(tmp_path, body))

    assert cfg.lane("app-impl").wake_after == ("site-planner",)


def test_reserved_lane_id_manager_rejected(tmp_path):
    with pytest.raises(ConfigError, match="manager"):
        load_config(write_config(tmp_path, one_lane(lane_id="manager")))


def test_reserved_project_id_manager_rejected(tmp_path):
    path = write_config(tmp_path, '[[project]]\nid = "manager"\npath = "@PROJ@"\n')
    with pytest.raises(ConfigError, match="manager"):
        load_config(path)


@pytest.mark.parametrize("bad", ["Bad_Lane", "-lead", "has space", "UPPER", "", "dot.ted", "trailing-newline\n"])
def test_bad_lane_id_rejected(tmp_path, bad):
    body = one_lane(lane_id=bad.replace("\n", "\\n"))
    with pytest.raises(ConfigError) as err:
        load_config(write_config(tmp_path, body))
    assert "id" in str(err.value)


def test_bad_lane_id_message_names_the_lane(tmp_path):
    with pytest.raises(ConfigError, match="Bad_Lane"):
        load_config(write_config(tmp_path, one_lane(lane_id="Bad_Lane")))


def test_bad_project_id_rejected(tmp_path):
    path = write_config(tmp_path, '[[project]]\nid = "My App"\npath = "@PROJ@"\n')
    with pytest.raises(ConfigError, match="My App"):
        load_config(path)


def test_project_id_colliding_with_a_lane_id_rejected(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    body = one_lane() + f"""
[[project]]
id = "app-impl"
path = "{other}"
"""
    with pytest.raises(ConfigError, match="app-impl"):
        load_config(write_config(tmp_path, body))


def test_duplicate_project_id_rejected(tmp_path):
    body = '[[project]]\nid = "app"\npath = "@PROJ@"\n[[project]]\nid = "app"\npath = "@PROJ@"\n'
    with pytest.raises(ConfigError, match="app"):
        load_config(write_config(tmp_path, body))


def test_missing_project_path_rejected(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[[project]]\nid = "ghost-app"\npath = "' + str(tmp_path / "nope") + '"\n')
    with pytest.raises(ConfigError, match="ghost-app"):
        load_config(path)


def test_project_path_that_is_a_file_rejected(tmp_path):
    a_file = tmp_path / "file.txt"
    a_file.write_text("x")
    path = tmp_path / "config.toml"
    path.write_text(f'[[project]]\nid = "app"\npath = "{a_file}"\n')
    with pytest.raises(ConfigError, match="app"):
        load_config(path)


def test_bad_done_pattern_rejected(tmp_path):
    body = one_lane("  done_pattern = '(unclosed'\n")
    with pytest.raises(ConfigError, match="app-impl"):
        load_config(write_config(tmp_path, body))


def test_empty_done_pattern_rejected(tmp_path):
    with pytest.raises(ConfigError, match="app-impl"):
        load_config(write_config(tmp_path, one_lane("  done_pattern = ''\n")))


def test_multi_line_command_rejected(tmp_path):
    body = """
[[project]]
id = "app"
path = "@PROJ@"

  [[project.lane]]
  id = "app-impl"
  command = \"\"\"first
second\"\"\"
"""
    with pytest.raises(ConfigError, match="app-impl"):
        load_config(write_config(tmp_path, body))


def test_missing_command_rejected(tmp_path):
    body = '[[project]]\nid = "app"\npath = "@PROJ@"\n[[project.lane]]\nid = "app-impl"\n'
    with pytest.raises(ConfigError, match="command"):
        load_config(write_config(tmp_path, body))


def test_missing_project_id_rejected(tmp_path):
    with pytest.raises(ConfigError, match="id"):
        load_config(write_config(tmp_path, '[[project]]\npath = "@PROJ@"\n'))


@pytest.mark.parametrize(
    "body, key, where",
    [
        ('[defaults]\nclaud = "x"\n', "claud", "[defaults]"),
        ('[manager]\nclear_after = "04:00"\n', "clear_after", "[manager]"),
        ('[wat]\nx = 1\n', "wat", "top level"),
        ('[[project]]\nid = "app"\npath = "@PROJ@"\nbranches = "x"\n', "branches", "project 'app'"),
        (one_lane("  wake_on_commit = true\n"), "wake_on_commit", "lane 'app-impl'"),
        # global-only keys do not belong to a lane, and lane-only keys do not belong to [defaults]
        (one_lane("  keep_awake = true\n"), "keep_awake", "lane 'app-impl'"),
        (one_lane("  judge = false\n"), "judge", "lane 'app-impl'"),
        ('[manager]\njudge_model = "haiku"\n', "judge_model", "[manager]"),
        ('[defaults]\njudges = true\n', "judges", "[defaults]"),
        ('[defaults]\ndone_pattern = "x"\n', "done_pattern", "[defaults]"),
        ('[defaults]\nwake_after = []\n', "wake_after", "[defaults]"),
    ],
)
def test_unknown_key_rejected_with_its_location(tmp_path, body, key, where):
    with pytest.raises(ConfigError) as err:
        load_config(write_config(tmp_path, body))
    assert repr(key) in str(err.value)
    assert where in str(err.value)


@pytest.mark.parametrize(
    "body",
    [
        '[defaults]\nclear_delay_seconds = "120"\n',
        "[defaults]\nclear_delay_seconds = true\n",
        "[defaults]\npoll_interval_seconds = 0\n",
        "[defaults]\nlimit_retry_seconds = 0\n",
        "[defaults]\nclear_delay_seconds = -1\n",
        '[defaults]\nkeep_awake = "yes"\n',
        '[defaults]\njudge = "yes"\n',
        "[defaults]\njudge = 1\n",
        "[defaults]\njudge_model = 3\n",
        '[defaults]\njudge_model = ""\n',
        '[defaults]\njudge_model = "  "\n',
        '[defaults]\njudge_model = ["haiku"]\n',
        '[defaults]\nclaude_args = "--x"\n',
        "[defaults]\nclaude_args = [1]\n",
        '[defaults]\nclaude = ""\n',
        '[manager]\nclear_at = "4am"\n',
        '[manager]\nclear_at = "24:00"\n',
        "[manager]\nidle_minutes = -5\n",
        '[manager]\nname = ""\n',
        "project = 3\n",
        "defaults = 3\n",
        '[project]\nid = "app"\n',  # a table, not an array of tables
    ],
)
def test_wrongly_typed_or_out_of_range_values_rejected(tmp_path, body):
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, body))


def test_wrongly_typed_lane_value_names_the_lane(tmp_path):
    with pytest.raises(ConfigError) as err:
        load_config(write_config(tmp_path, one_lane("  protocol = 1\n")))
    assert "app-impl" in str(err.value)
    assert "protocol" in str(err.value)


def test_wake_after_must_be_a_list_of_strings(tmp_path):
    with pytest.raises(ConfigError, match="wake_after"):
        load_config(write_config(tmp_path, one_lane('  wake_after = "app-planner"\n')))


def test_missing_config_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "absent.toml")


def test_invalid_toml(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("this is = = not toml")
    with pytest.raises(ConfigError, match="TOML"):
        load_config(path)


# --- paths ------------------------------------------------------------------


def test_paths_honour_env(tmp_path, monkeypatch):
    cfg_file = tmp_path / "somewhere" / "my.toml"
    state_root = tmp_path / "state-root"
    monkeypatch.setenv("LANES_CONFIG", str(cfg_file))
    monkeypatch.setenv("LANES_STATE_DIR", str(state_root))

    assert paths.config_path() == cfg_file
    assert paths.state_dir() == state_root
    for sub in ("inbox", "replies", "reports"):
        assert (state_root / sub).is_dir()


def test_paths_fall_back_to_xdg(tmp_path, monkeypatch):
    monkeypatch.delenv("LANES_CONFIG", raising=False)
    monkeypatch.delenv("LANES_STATE_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))

    assert paths.config_path() == tmp_path / "xdg-config" / "lanes" / "config.toml"
    assert paths.state_dir() == tmp_path / "xdg-state" / "lanes"
    assert (tmp_path / "xdg-state" / "lanes" / "inbox").is_dir()


def test_paths_fall_back_to_home(tmp_path, monkeypatch):
    for var in ("LANES_CONFIG", "LANES_STATE_DIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert paths.config_path() == tmp_path / ".config" / "lanes" / "config.toml"
    assert paths.state_dir() == tmp_path / ".local" / "state" / "lanes"


def test_empty_env_values_count_as_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("LANES_CONFIG", "")
    monkeypatch.setenv("LANES_STATE_DIR", "")
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.setenv("XDG_STATE_HOME", "")
    monkeypatch.setenv("HOME", str(tmp_path))

    assert paths.config_path() == tmp_path / ".config" / "lanes" / "config.toml"
    assert paths.state_dir() == tmp_path / ".local" / "state" / "lanes"


def test_state_dir_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("LANES_STATE_DIR", str(tmp_path / "s"))

    first = paths.state_dir()
    (first / "inbox" / "keep.json").write_text("{}")

    assert paths.state_dir() == first
    assert (first / "inbox" / "keep.json").exists()
