"""The manager skill, the install commands, and the README: what they write, and that they stay true."""

from __future__ import annotations

import argparse
import dataclasses
import fcntl
import json
import os
import plistlib
import pty
import re
import select
import shlex
import shutil
import stat
import subprocess
import threading
import time
import tomllib
from collections.abc import Callable, Mapping
from importlib import resources
from pathlib import Path

import pytest

from lanes import asking, cli, config, install, outside, protocol
from lanes.state import LaneState
from support import write_config

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
DOCS = ROOT / "docs"
# The documentation is the README and the pages directly in docs/ (not the folders under it).
PAGES = [README, *sorted(DOCS.glob("*.md"))]
# The one deliberate public link to the project's home, which the personal-name check lets through.
PUBLIC_HANDLE = "hello" + "se" + "yedjafari"
PUBLIC_REPO_URL = f"https://github.com/{PUBLIC_HANDLE}/claude-lanes"

SKILL_DESCRIPTION = (
    "Use in the lanes session manager, or whenever the user asks about their lanes, managed "
    "sessions, what's running, pausing or resuming a project, steering a lane to a plan, or a "
    "(lanes) message"
)


def packaged_skill() -> str:
    return (resources.files("lanes") / "skill" / "SKILL.md").read_text(encoding="utf-8")


# --- install-skill -----------------------------------------------------------------------


def test_install_skill_copies_and_overwrites(tmp_path):
    root = tmp_path / "skills"

    path = install.install_skill(root)

    assert path == root / "lanes" / "SKILL.md"
    assert path.read_text(encoding="utf-8") == packaged_skill()

    path.write_text("edited by hand", encoding="utf-8")
    assert install.install_skill(root) == path
    assert path.read_text(encoding="utf-8") == packaged_skill()


def test_install_skill_defaults_to_the_claude_skills_folder_of_the_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    path = install.install_skill()

    assert path == tmp_path / ".claude" / "skills" / "lanes" / "SKILL.md"
    assert path.is_file()


def test_the_install_skill_command_prints_the_path_it_wrote(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))

    assert cli.main(["install-skill"]) == 0

    written = tmp_path / ".claude" / "skills" / "lanes" / "SKILL.md"
    assert capsys.readouterr().out.strip() == str(written)
    assert written.is_file()


# --- the skill itself --------------------------------------------------------------------


def frontmatter(text: str) -> dict[str, str]:
    assert text.startswith("---\n")
    head, _, _ = text[4:].partition("\n---\n")
    fields = {}
    for line in head.splitlines():
        key, _, value = line.partition(": ")
        fields[key] = value
    return fields


def test_skill_frontmatter_has_name_and_description():
    fields = frontmatter(packaged_skill())

    assert fields["name"] == "lanes"
    assert fields["description"] == SKILL_DESCRIPTION


def subcommands() -> set[str]:
    for action in cli.build_parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices)
    raise AssertionError("the parser has no subcommands")


def test_skill_only_names_commands_that_exist():
    mentioned = set(re.findall(r"`lanes ([a-z][a-z-]*)", packaged_skill()))

    assert mentioned, "the skill names no lanes commands at all"
    assert mentioned <= subcommands(), mentioned - subcommands()


def test_skill_covers_every_request_the_manager_gets():
    skill = packaged_skill()

    for needle in (
        "lanes status --json",
        "lanes pause",
        "lanes resume",
        "lanes reports",
        "--last",
        "lanes next",
        "lanes drop",
        "--yes",
        "lanes poke",
        "lanes restart",
        "lanes reload",
        "lanes check-config",
        "lanes stop",
        "--now",
        "(lanes) notify:",
        "PushNotification",
        "epoch",
        "config OK",
        "Claude app",
    ):
        assert needle in skill, needle


def test_skill_explains_the_outside_state_and_that_pause_and_stop_work_on_it():
    skill = packaged_skill()
    line = next(line for line in skill.splitlines() if "`OUTSIDE`" in line)
    block = " ".join(skill[skill.index(line) :].split("\n\n", 1)[0].split())  # unwrapped

    assert "own Claude session" in block
    assert "`lanes pause`" in block and "`lanes stop`" in block
    assert "leave the developer's session alone" in block
    assert "already closed it for a take-over" in block and "keeps the take-over" in block
    assert "`WAITING_ON_YOU`" in block


def test_skill_finds_the_config_file_through_check_config_not_a_fixed_path():
    skill = packaged_skill()

    assert "config.toml" not in skill
    assert "LANES_CONFIG" not in skill


def test_skill_lists_every_lane_key_the_manager_may_write():
    skill = packaged_skill()

    keys = config._LANE_KEYS - {"id", "command"}  # those two are in the minimal lane
    missing = sorted(key for key in keys if f"`{key}`" not in skill)

    assert not missing, missing


def skill_section(heading: str) -> str:
    """The skill text under `## heading`, up to the next `##` heading."""
    skill = packaged_skill()
    start = skill.index(f"## {heading}\n")
    rest = skill[start + len(heading) + 4 :]
    end = re.search(r"^## ", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def test_skill_handles_several_notices_in_one_notify_message():
    section = skill_section("Messages from the daemon")

    assert "(lanes) notify:" in section
    assert "` | `" in section  # the separator between notices in one line
    assert "once" in section  # one push for the whole line
    assert "sent" in section


def test_skill_names_the_commands_that_take_a_project_and_only_those():
    skill = packaged_skill()
    line = next(line for line in skill.splitlines() if "project id for" in line)
    takes_project = set()
    takes_lane_only = set()
    for action in cli.build_parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                for positional in sub._positionals._group_actions:
                    if positional.dest == "target":
                        (takes_project if positional.metavar == "lane-or-project" else takes_lane_only).add(name)

    assert takes_project == {"pause", "resume"}
    for name in takes_project:
        assert name in line, name
    for name in takes_lane_only:
        assert f"`lanes {name}" not in line, name


# --- the generated agent files -----------------------------------------------------------


def test_launchd_plist_is_valid_xml_with_args():
    log = Path("/var/log/lanes/daemon.log")

    text = install.launchd_plist("/usr/local/bin/lanes", "/usr/bin:/bin", log)

    assert text.startswith("<?xml")
    plist = plistlib.loads(text.encode("utf-8"))
    assert plist["Label"] == "dev.lanes.daemon"
    assert plist["ProgramArguments"] == ["/usr/local/bin/lanes", "daemon"]
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["AbandonProcessGroup"] is True
    assert plist["EnvironmentVariables"] == {"PATH": "/usr/bin:/bin"}
    assert plist["StandardOutPath"] == str(log)
    assert plist["StandardErrorPath"] == str(log)


def test_launchd_plist_survives_spaces_and_markup_in_values():
    exe = "/opt/Application Support/bin/lanes"
    path_env = "/opt/a&b:/opt/<c>"

    plist = plistlib.loads(
        install.launchd_plist(exe, path_env, Path("/tmp/a b/daemon.log")).encode("utf-8")
    )

    assert plist["ProgramArguments"] == [exe, "daemon"]
    assert plist["EnvironmentVariables"]["PATH"] == path_env
    assert plist["StandardOutPath"] == "/tmp/a b/daemon.log"


def test_launchd_plist_passes_extra_environment_through():
    extra = {"LANES_CONFIG": "/srv/lanes.toml", "LANES_STATE_DIR": "/srv/state"}

    plist = plistlib.loads(
        install.launchd_plist("/bin/lanes", "/bin", Path("/tmp/log"), extra).encode("utf-8")
    )

    assert plist["EnvironmentVariables"] == {"PATH": "/bin", **extra}


def test_systemd_unit_fields():
    unit = install.systemd_unit("/usr/local/bin/lanes", "/usr/bin:/bin")

    lines = unit.splitlines()
    assert "[Unit]" in lines and "[Service]" in lines and "[Install]" in lines
    assert "ExecStart=/usr/local/bin/lanes daemon" in lines
    assert "Restart=on-failure" in lines
    assert "Environment=PATH=/usr/bin:/bin" in lines
    assert "WantedBy=default.target" in lines
    assert lines.index("[Install]") < lines.index("WantedBy=default.target")
    assert lines.index("[Service]") < lines.index("ExecStart=/usr/local/bin/lanes daemon")


def test_systemd_unit_leaves_the_tmux_server_running_when_the_daemon_dies():
    # With the default KillMode, systemd kills every process in the unit's cgroup when the daemon
    # exits, and the tmux server (with every lane's session) is one of them.
    assert "KillMode=process" in install.systemd_unit("/bin/lanes", "/bin").splitlines()


def test_systemd_unit_quotes_what_systemd_would_split_or_expand():
    unit = install.systemd_unit(
        "/opt/my tools/100%/lanes",
        "/usr/bin:/opt/my bin",
        {"LANES_CONFIG": "/srv/my configs/lanes.toml"},
    )

    lines = unit.splitlines()
    assert 'ExecStart="/opt/my tools/100%%/lanes" daemon' in lines
    assert 'Environment="PATH=/usr/bin:/opt/my bin"' in lines
    assert 'Environment="LANES_CONFIG=/srv/my configs/lanes.toml"' in lines


def test_systemd_unit_does_not_expand_dollars_in_the_executable():
    unit = install.systemd_unit("/opt/$tools/lanes", "/bin")

    assert "ExecStart=/opt/$$tools/lanes daemon" in unit.splitlines()


# --- install-agent -----------------------------------------------------------------------


class Env:
    """A home directory, a PATH holding a `lanes` executable, and a runner that records."""

    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.state_dir = tmp_path / "state"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.home.mkdir()
        self.exe = self.bin / "lanes"
        self.exe.write_text("#!/bin/sh\n")
        self.exe.chmod(0o755)
        self.environ = {"PATH": f"{self.bin}{os.pathsep}/usr/bin"}
        self.calls: list[list[str]] = []
        self.codes: dict[str, int] = {}  # a command's first words -> its exit code
        self.after: dict[str, Callable[[], None]] = {}  # a command's first words -> what it does
        self.stderr = ""
        self.lock_fd: int | None = None
        self.sleeps: list[float] = []  # what install_agent asked to wait, never actually waited

    def runner(self, argv, **kwargs):
        self.calls.append(list(argv))
        line = " ".join(argv)
        for prefix, action in self.after.items():
            if line.startswith(prefix):
                action()
        code = next((c for prefix, c in self.codes.items() if line.startswith(prefix)), 0)
        return subprocess.CompletedProcess(argv, code, "", self.stderr if code else "")

    def install(self, platform: str, **kwargs):
        kwargs.setdefault("state_dir", self.state_dir)
        kwargs.setdefault("lock_wait_seconds", 0.2)  # never the real 5 s
        kwargs.setdefault("sleep", self.sleeps.append)  # never the real 1 s
        return install.install_agent(
            platform=platform,
            home=self.home,
            environ=self.environ,
            runner=self.runner,
            **kwargs,
        )

    def hold_the_lock(self, pid: int | None = 4321, state_dir: Path | None = None) -> None:
        """Be a running daemon: hold its lock (and, with a pid, its pid file)."""
        folder = self.state_dir if state_dir is None else state_dir
        folder.mkdir(parents=True, exist_ok=True)
        self.lock_fd = os.open(folder / "daemon.lock", os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if pid is not None:
            (folder / "daemon.pid").write_text(f"{pid}\n")

    def release_the_lock(self) -> None:
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None


@pytest.fixture
def agent(tmp_path):
    made = Env(tmp_path)
    yield made
    made.release_the_lock()


def test_install_agent_on_macos_writes_the_plist_then_reloads_it(agent):
    said = agent.install("darwin")

    plist_path = agent.home / "Library" / "LaunchAgents" / "dev.lanes.daemon.plist"
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["ProgramArguments"] == [str(agent.exe), "daemon"]
    assert plist["EnvironmentVariables"] == {"PATH": agent.environ["PATH"]}
    assert plist["StandardOutPath"] == str(agent.state_dir / "daemon.log")
    uid = os.getuid()
    assert agent.calls == [
        ["launchctl", "bootout", f"gui/{uid}/dev.lanes.daemon"],
        ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
    ]
    assert str(plist_path) in said


def test_install_agent_on_macos_creates_the_log_folder(agent):
    agent.install("darwin")

    assert agent.state_dir.is_dir()


def test_install_agent_on_macos_ignores_a_bootout_that_finds_nothing_loaded(agent):
    agent.codes["launchctl bootout"] = 3
    agent.stderr = "Boot-out failed: 3: No such process"

    agent.install("darwin")

    assert agent.calls[-1][1] == "bootstrap"


def test_install_agent_on_macos_reports_a_bootstrap_failure(agent):
    agent.codes["launchctl bootstrap"] = 5
    agent.stderr = "Bootstrap failed: 5: Input/output error"

    with pytest.raises(install.InstallError, match="Input/output error"):
        agent.install("darwin")


def test_install_agent_on_macos_retries_a_bootstrap_that_fails_right_after_the_bootout(agent):
    # launchd can still be tearing the old job down when the bootstrap comes: it fails with
    # "Input/output error" once and works a moment later.
    results = iter([5, 0])
    agent.after["launchctl bootstrap"] = lambda: agent.codes.update(
        {"launchctl bootstrap": next(results)}
    )
    agent.stderr = "Bootstrap failed: 5: Input/output error"

    said = agent.install("darwin")

    assert [call[1] for call in agent.calls] == ["bootout", "bootstrap", "bootstrap"]
    assert agent.sleeps == [1.0]
    assert "loaded it with launchctl" in said


def test_install_agent_on_macos_does_not_sleep_when_the_bootstrap_works_first_time(agent):
    agent.install("darwin")

    assert [call[1] for call in agent.calls] == ["bootout", "bootstrap"]
    assert agent.sleeps == []


def test_install_agent_on_macos_gives_up_after_one_retry_with_the_last_error(agent):
    agent.codes["launchctl bootstrap"] = 5
    agent.stderr = "Bootstrap failed: 5: Input/output error"

    with pytest.raises(install.InstallError, match="Input/output error"):
        agent.install("darwin")

    assert [call[1] for call in agent.calls] == ["bootout", "bootstrap", "bootstrap"]
    assert agent.sleeps == [1.0]


def test_install_agent_on_linux_never_sleeps(agent):
    agent.install("linux")

    assert agent.sleeps == []


def test_install_agent_on_linux_writes_the_unit_then_enables_it(agent):
    said = agent.install("linux")

    unit_path = agent.home / ".config" / "systemd" / "user" / "lanes.service"
    unit = unit_path.read_text(encoding="utf-8")
    assert f"ExecStart={agent.exe} daemon" in unit.splitlines()
    assert agent.calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "lanes.service"],
    ]
    assert str(unit_path) in said


def test_install_agent_on_linux_honours_xdg_config_home(agent, tmp_path):
    agent.environ["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")

    agent.install("linux")

    assert (tmp_path / "xdg" / "systemd" / "user" / "lanes.service").is_file()
    assert not (agent.home / ".config").exists()


def test_install_agent_on_linux_reports_a_systemctl_failure(agent):
    agent.codes["systemctl --user enable"] = 1
    agent.stderr = "Failed to connect to bus"

    with pytest.raises(install.InstallError, match="Failed to connect to bus"):
        agent.install("linux")


# A daemon already runs (started by `lanes start`): bootstrapping the agent would start a second
# daemon, which exits 0 on the lock and is not restarted. The loaded agent would then sit idle and
# never take over when the first daemon ends, so the agent is left unloaded until it is installed
# again (or the next login).


def test_install_agent_on_macos_does_not_bootstrap_while_a_lanes_start_daemon_runs(agent):
    agent.hold_the_lock(pid=4321)

    said = agent.install("darwin")

    plist_path = agent.home / "Library" / "LaunchAgents" / "dev.lanes.daemon.plist"
    assert plist_path.is_file()  # the file is there for the next login
    assert agent.calls == [["launchctl", "bootout", f"gui/{os.getuid()}/dev.lanes.daemon"]]
    assert "started by `lanes start`" in said
    assert "pid 4321" in said
    assert "kill 4321" in said
    assert "lanes keep running" in said
    assert "lanes install-agent" in said and "next login" in said
    assert "the daemon is running now" not in said


def test_install_agent_on_macos_bootstraps_when_the_lock_clears_after_the_bootout(agent):
    agent.hold_the_lock()
    agent.after["launchctl bootout"] = agent.release_the_lock  # the launchd-run daemon ends

    said = agent.install("darwin")

    assert [call[1] for call in agent.calls] == ["bootout", "bootstrap"]
    assert "started by `lanes start`" not in said
    assert "loaded it with launchctl" in said


def test_install_agent_on_macos_waits_for_a_daemon_that_is_still_ending(agent):
    agent.hold_the_lock()
    timer = threading.Timer(0.15, agent.release_the_lock)  # a daemon finishing its step
    timer.start()
    try:
        said = agent.install("darwin", lock_wait_seconds=5.0)
    finally:
        timer.join()

    assert [call[1] for call in agent.calls] == ["bootout", "bootstrap"]
    assert "loaded it with launchctl" in said


def test_install_agent_on_macos_says_so_when_the_daemon_has_no_pid_file(agent):
    agent.hold_the_lock(pid=None)

    said = agent.install("darwin")

    assert [call[1] for call in agent.calls] == ["bootout"]
    assert "started by `lanes start`" in said
    assert "kill" not in said  # there is no pid to put after it
    assert f"{agent.state_dir}/daemon.pid" in said
    assert "the lanes keep running" in said


def test_install_agent_on_linux_enables_but_does_not_start_while_a_daemon_runs(agent):
    agent.hold_the_lock(pid=4321)
    agent.codes["systemctl --user is-active"] = 3  # the unit is not what holds the lock

    said = agent.install("linux")

    unit_path = agent.home / ".config" / "systemd" / "user" / "lanes.service"
    assert unit_path.is_file()
    assert agent.calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "is-active", "--quiet", "lanes.service"],
        ["systemctl", "--user", "enable", "lanes.service"],
    ]
    assert "started by `lanes start`" in said
    assert "pid 4321" in said and "kill 4321" in said
    assert "lanes keep running" in said
    assert "systemctl --user start lanes.service" in said
    assert "next login" in said


def test_install_agent_on_linux_restarts_the_unit_when_the_service_itself_holds_the_lock(agent):
    agent.hold_the_lock(pid=4321)  # the daemon is the one systemd runs; is-active exits 0

    said = agent.install("linux")

    assert agent.calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "is-active", "--quiet", "lanes.service"],
        ["systemctl", "--user", "enable", "lanes.service"],
        ["systemctl", "--user", "restart", "lanes.service"],
    ]
    assert "restarted lanes.service" in said
    assert "lanes keep running" in said
    assert "started by `lanes start`" not in said and "kill" not in said


def test_install_agent_on_linux_reports_a_restart_that_fails(agent):
    agent.hold_the_lock()
    agent.codes["systemctl --user restart"] = 1
    agent.stderr = "Job failed"

    with pytest.raises(install.InstallError, match="Job failed"):
        agent.install("linux")


def test_install_agent_on_linux_with_no_daemon_enables_and_starts_it(agent):
    agent.state_dir.mkdir()
    (agent.state_dir / "daemon.lock").write_text("")  # a stale lock file nobody holds
    (agent.state_dir / "daemon.pid").write_text("99999\n")

    said = agent.install("linux")

    assert agent.calls[-1] == ["systemctl", "--user", "enable", "--now", "lanes.service"]
    assert "started by `lanes start`" not in said


def test_install_agent_uses_the_state_folder_from_the_environment_when_none_is_given(
    agent, tmp_path, monkeypatch
):
    other = tmp_path / "elsewhere"
    monkeypatch.setenv("LANES_STATE_DIR", str(other))
    agent.hold_the_lock(state_dir=other)
    agent.codes["systemctl --user is-active"] = 3  # a `lanes start` daemon, not the unit

    said = agent.install("linux", state_dir=None)

    assert agent.calls[-1] == ["systemctl", "--user", "enable", "lanes.service"]
    assert "started by `lanes start`" in said


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_install_agent_makes_a_relative_state_folder_absolute(
    agent, platform, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    asked: list[Path] = []

    def lock_held(state_dir):
        asked.append(state_dir)
        return True

    monkeypatch.setattr(install.daemon, "lock_held", lock_held)
    agent.codes["systemctl --user is-active"] = 3  # a `lanes start` daemon, not the unit

    said = agent.install(platform, state_dir=Path("rel/state"))

    # The lock check was given the absolute folder (the daemon starts in `/`), as is the log path.
    assert asked and set(asked) == {tmp_path / "rel" / "state"}
    assert all(folder.is_absolute() for folder in asked)
    assert "started by `lanes start`" in said
    if platform == "darwin":
        assert f"log: {tmp_path / 'rel' / 'state' / 'daemon.log'}" in said
        path = agent.home / "Library" / "LaunchAgents" / "dev.lanes.daemon.plist"
        plist = plistlib.loads(path.read_bytes())
        assert plist["StandardOutPath"] == str(tmp_path / "rel" / "state" / "daemon.log")
        assert plist["StandardErrorPath"] == plist["StandardOutPath"]


def test_install_agent_makes_a_relative_state_folder_from_the_environment_absolute(
    agent, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LANES_STATE_DIR", "rel/state")

    agent.install("darwin", state_dir=None)

    path = agent.home / "Library" / "LaunchAgents" / "dev.lanes.daemon.plist"
    plist = plistlib.loads(path.read_bytes())
    assert plist["StandardOutPath"] == str(tmp_path / "rel" / "state" / "daemon.log")


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_install_agent_passes_the_config_and_state_locations_through(agent, platform, tmp_path):
    agent.environ["LANES_CONFIG"] = str(tmp_path / "my lanes.toml")
    agent.environ["LANES_STATE_DIR"] = str(agent.state_dir)
    agent.environ["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")

    agent.install(platform)

    if platform == "darwin":
        path = agent.home / "Library" / "LaunchAgents" / "dev.lanes.daemon.plist"
        env = plistlib.loads(path.read_bytes())["EnvironmentVariables"]
        assert env["LANES_CONFIG"] == str(tmp_path / "my lanes.toml")
        assert env["LANES_STATE_DIR"] == str(agent.state_dir)
        assert env["XDG_CONFIG_HOME"] == str(tmp_path / "xdg")
    else:
        unit = (tmp_path / "xdg" / "systemd" / "user" / "lanes.service").read_text()
        assert f'Environment="LANES_CONFIG={tmp_path / "my lanes.toml"}"' in unit.splitlines()
        assert f"Environment=LANES_STATE_DIR={agent.state_dir}" in unit.splitlines()


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_install_agent_passes_the_claude_folder_through(agent, platform, tmp_path):
    # The daemon looks for the developer's open Claude sessions in the same folder `lanes start`
    # does; without this the agent would look in `~/.claude` and find no record of them.
    agent.environ["CLAUDE_CONFIG_DIR"] = str(tmp_path / "my claude")

    agent.install(platform)

    if platform == "darwin":
        path = agent.home / "Library" / "LaunchAgents" / "dev.lanes.daemon.plist"
        env = plistlib.loads(path.read_bytes())["EnvironmentVariables"]
        assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "my claude")
    else:
        unit = (agent.home / ".config" / "systemd" / "user" / "lanes.service").read_text()
        assert f'Environment="CLAUDE_CONFIG_DIR={tmp_path / "my claude"}"' in unit.splitlines()


def test_install_agent_passes_nothing_through_when_the_variables_are_unset(agent):
    agent.install("darwin")

    path = agent.home / "Library" / "LaunchAgents" / "dev.lanes.daemon.plist"
    assert list(plistlib.loads(path.read_bytes())["EnvironmentVariables"]) == ["PATH"]


def test_install_agent_makes_relative_locations_absolute(agent, tmp_path, monkeypatch):
    # launchd and systemd start the daemon in `/`, so a relative path would point nowhere.
    monkeypatch.chdir(tmp_path)
    agent.environ["LANES_CONFIG"] = "conf/lanes.toml"

    agent.install("darwin")

    path = agent.home / "Library" / "LaunchAgents" / "dev.lanes.daemon.plist"
    env = plistlib.loads(path.read_bytes())["EnvironmentVariables"]
    assert env["LANES_CONFIG"] == str(tmp_path / "conf" / "lanes.toml")


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_install_agent_needs_lanes_on_the_path(agent, platform):
    agent.exe.unlink()

    with pytest.raises(install.InstallError, match=r"uv tool install \."):
        agent.install(platform)

    assert agent.calls == []
    assert list(agent.home.iterdir()) == []


def test_install_agent_refuses_other_platforms(agent):
    with pytest.raises(install.InstallError, match="macOS and Linux"):
        agent.install("win32")

    assert agent.calls == []


def test_the_install_agent_command_says_how_to_install_lanes_first(tmp_path, monkeypatch, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("HOME", str(tmp_path))

    assert cli.main(["install-agent"]) == 1

    assert "uv tool install ." in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [empty]


def test_the_install_agent_command_prints_what_it_did(monkeypatch, capsys):
    monkeypatch.setattr(install, "install_agent", lambda: "wrote the file\nloaded it")

    assert cli.main(["install-agent"]) == 0

    assert capsys.readouterr().out == "wrote the file\nloaded it\n"


# --- install-raycast ---------------------------------------------------------------------

RAYCAST_SCRIPTS = sorted(
    f"lanes-{name}.sh"
    for name in ("start", "stop", "stop-now", "status", "attach", "pause", "resume")
)


def fake_executable(path: Path, body: str) -> Path:
    """An executable bash script at `path`, in a folder made for it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def run_as_raycast(
    script: Path, *args: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess:
    """Run `script` with an empty environment, as Raycast does (it has no PATH worth the name).

    `env` adds variables to that empty environment, for what a test needs Raycast not to set.
    """
    assignments = [f"{name}={value}" for name, value in (env or {}).items()]
    return subprocess.run(
        ["/usr/bin/env", "-i", *assignments, str(script), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def raycast_metadata(script: Path) -> dict[str, str]:
    """The `# @raycast.<key> <value>` lines of a script."""
    found = re.findall(r"^# @raycast\.(\w+) (.*)$", script.read_text(encoding="utf-8"), re.MULTILINE)
    return dict(found)


def recorded_args(log: Path) -> list[str]:
    """The arguments a fake wrote to `log`, one NUL after each."""
    return log.read_bytes().decode("utf-8").split("\0")[:-1]


@pytest.fixture
def raycast(tmp_path):
    """Scripts installed with a fake `lanes` on their PATH: `.install(...)` returns them by name.

    The fake `lanes` writes its arguments to `.log` (NUL-separated), prints `.output` to stdout,
    `.error` to stderr and exits with `.status`.
    """

    class Setup:
        bin = tmp_path / "bin"
        dest = tmp_path / "raycast"
        log = tmp_path / "lanes-args"
        output = ""
        error = ""
        status = 0

        def install(self, bin_dir: Path | None = None, path_tail: str = "/usr/bin:/bin"):
            bin_dir = self.bin if bin_dir is None else bin_dir
            fake_executable(
                bin_dir / "lanes",
                f"printf '%s\\0' \"$@\" > {shlex.quote(str(self.log))}\n"
                f"printf '%s' {shlex.quote(self.output)}\n"
                f"printf '%s' {shlex.quote(self.error)} >&2\n"
                f"exit {self.status}\n",
            )
            self.path = f"{bin_dir}:{path_tail}"
            written = install.install_raycast(self.dest, {"PATH": self.path})
            return {script.name: script for script in written}

    return Setup()


def test_install_raycast_writes_every_script(tmp_path):
    lanes = fake_executable(tmp_path / "bin" / "lanes", "exit 0\n")
    path_env = f"{lanes.parent}:/usr/bin:/bin"
    dest = tmp_path / "raycast"

    written = install.install_raycast(dest, {"PATH": path_env})

    assert [script.name for script in written] == RAYCAST_SCRIPTS
    for script in written:
        text = script.read_text(encoding="utf-8")
        assert script.parent == dest
        assert os.access(script, os.X_OK)
        assert stat.S_IMODE(script.stat().st_mode) == 0o755
        assert text.startswith("#!/bin/bash\n")
        assert "# @raycast.schemaVersion 1\n" in text
        assert "# @raycast.packageName lanes\n" in text
        assert f"\nexport PATH={shlex.quote(path_env)}\n" in text
        assert f"\nLANES={shlex.quote(str(lanes))}\n" in text
        assert "@@" not in text
        assert subprocess.run(["bash", "-n", str(script)]).returncode == 0


def test_raycast_scripts_declare_their_title_mode_and_arguments(tmp_path):
    lanes = fake_executable(tmp_path / "bin" / "lanes", "exit 0\n")
    scripts = {
        script.name: raycast_metadata(script)
        for script in install.install_raycast(tmp_path / "raycast", {"PATH": str(lanes.parent)})
    }

    assert {name: (meta["title"], meta["mode"]) for name, meta in scripts.items()} == {
        "lanes-start.sh": ("Lanes Start", "compact"),
        "lanes-stop.sh": ("Lanes Stop", "compact"),
        "lanes-stop-now.sh": ("Lanes Stop Now", "compact"),
        "lanes-status.sh": ("Lanes Status", "fullOutput"),
        "lanes-attach.sh": ("Lanes Attach", "silent"),
        "lanes-pause.sh": ("Lanes Pause", "compact"),
        "lanes-resume.sh": ("Lanes Resume", "compact"),
    }
    for name, meta in scripts.items():
        assert meta["schemaVersion"] == "1", name
        assert meta["packageName"] == "lanes", name
        assert meta["icon"] and meta["description"], name
        assert ("needsConfirmation" in meta) == (name == "lanes-stop-now.sh"), name
        assert ("argument1" in meta) == (name in {"lanes-attach.sh", "lanes-pause.sh", "lanes-resume.sh"})
        assert "argument2" not in meta, name
    assert scripts["lanes-stop-now.sh"]["needsConfirmation"] == "true"
    pause = json.loads(scripts["lanes-pause.sh"]["argument1"])
    resume = json.loads(scripts["lanes-resume.sh"]["argument1"])
    attach = json.loads(scripts["lanes-attach.sh"]["argument1"])
    assert pause == {"type": "text", "placeholder": "lane or project"}
    assert resume == pause
    assert attach == {"type": "text", "placeholder": "lane (default manager)", "optional": True}


def test_install_raycast_replaces_its_own_and_keeps_others(raycast):
    raycast.dest.mkdir()
    (raycast.dest / "lanes-old.sh").write_text("stale", encoding="utf-8")
    (raycast.dest / "lanes-start.sh").write_text("edited by hand", encoding="utf-8")
    (raycast.dest / "other.sh").write_text("mine", encoding="utf-8")
    (raycast.dest / "lanes-notes.txt").write_text("mine too", encoding="utf-8")
    (raycast.dest / "lanes-folder.sh").mkdir()

    scripts = raycast.install()

    assert sorted(entry.name for entry in raycast.dest.iterdir()) == sorted(
        [*RAYCAST_SCRIPTS, "other.sh", "lanes-notes.txt", "lanes-folder.sh"]
    )
    assert (raycast.dest / "other.sh").read_text(encoding="utf-8") == "mine"
    assert (raycast.dest / "lanes-notes.txt").read_text(encoding="utf-8") == "mine too"
    assert "edited by hand" not in scripts["lanes-start.sh"].read_text(encoding="utf-8")


def test_install_raycast_replaces_a_symlinked_script_and_leaves_its_target(raycast, tmp_path):
    raycast.dest.mkdir()
    elsewhere = tmp_path / "someone-elses.sh"
    elsewhere.write_text("not lanes", encoding="utf-8")
    (raycast.dest / "lanes-start.sh").symlink_to(elsewhere)

    scripts = raycast.install()

    assert elsewhere.read_text(encoding="utf-8") == "not lanes"
    assert not scripts["lanes-start.sh"].is_symlink()
    assert "@raycast.schemaVersion 1" in scripts["lanes-start.sh"].read_text(encoding="utf-8")

    assert list(raycast.install()) == RAYCAST_SCRIPTS  # a second run changes nothing it should not


def test_install_raycast_removes_a_stale_symlink_not_what_it_points_at(raycast):
    raycast.dest.mkdir()
    target = raycast.dest.parent / "elsewhere.sh"
    target.write_text("keep me", encoding="utf-8")
    (raycast.dest / "lanes-old.sh").symlink_to(target)

    raycast.install()

    assert not (raycast.dest / "lanes-old.sh").exists()
    assert target.read_text(encoding="utf-8") == "keep me"


def test_install_raycast_quotes_an_awkward_path(tmp_path):
    bin_dir = tmp_path / "a b" / "it's"
    fake_executable(bin_dir / "lanes", 'echo "$*"\necho "$PATH"\n')
    path_env = f"{bin_dir}:/usr/bin:/bin"
    scripts = {
        script.name: script
        for script in install.install_raycast(tmp_path / "raycast", {"PATH": path_env})
    }

    done = run_as_raycast(scripts["lanes-status.sh"])

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["status", path_env]


def test_install_raycast_fills_placeholders_in_one_pass(tmp_path):
    bin_dir = tmp_path / "@@LANES@@"
    lanes = fake_executable(bin_dir / "lanes", "exit 0\n")
    path_env = f"{bin_dir}:/usr/bin:/bin"

    scripts = install.install_raycast(tmp_path / "raycast", {"PATH": path_env})

    for script in scripts:
        text = script.read_text(encoding="utf-8")
        assert f"\nexport PATH={shlex.quote(path_env)}\n" in text
        assert f"\nLANES={shlex.quote(str(lanes))}\n" in text


# A `lanes` that says what it sees of each variable that decides where lanes keeps its things.
SEES_THE_LOCATION_VARIABLES = (
    "for name in LANES_CONFIG LANES_STATE_DIR XDG_CONFIG_HOME XDG_STATE_HOME CLAUDE_CONFIG_DIR; do\n"
    "  printf '%s=%s\\n' \"$name\" \"${!name-<unset>}\"\n"
    "done\n"
)


def test_install_raycast_carries_the_location_variables_that_are_set(tmp_path):
    lanes = fake_executable(tmp_path / "bin" / "lanes", SEES_THE_LOCATION_VARIABLES)
    path_env = f"{lanes.parent}:/usr/bin:/bin"
    config_path = "/a dir/it's/config.toml"
    environ = {
        "PATH": path_env,
        "LANES_CONFIG": config_path,
        "XDG_STATE_HOME": "/state home",
        "LANES_STATE_DIR": "",  # set but empty counts as not set
        "HOME": "/not/a/lanes/variable",
    }

    scripts = {
        script.name: script for script in install.install_raycast(tmp_path / "raycast", environ)
    }

    assert sorted(scripts) == RAYCAST_SCRIPTS
    for script in scripts.values():
        text = script.read_text(encoding="utf-8")
        assert (
            f"\nexport PATH={shlex.quote(path_env)}\n"
            f"export LANES_CONFIG={shlex.quote(config_path)}\n"
            f"export XDG_STATE_HOME={shlex.quote('/state home')}\n"
            f"LANES={shlex.quote(str(lanes))}\n"
        ) in text, script.name
        assert "export HOME" not in text and "@@" not in text, script.name
        assert subprocess.run(["bash", "-n", str(script)]).returncode == 0, script.name
    done = run_as_raycast(scripts["lanes-status.sh"])
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        f"LANES_CONFIG={config_path}",
        "LANES_STATE_DIR=<unset>",
        "XDG_CONFIG_HOME=<unset>",
        "XDG_STATE_HOME=/state home",
        "CLAUDE_CONFIG_DIR=<unset>",
    ]


def test_install_raycast_carries_every_variable_install_agent_does(tmp_path):
    lanes = fake_executable(tmp_path / "bin" / "lanes", SEES_THE_LOCATION_VARIABLES)
    values = {name: f"/where/{name.lower()}" for name in install.PASS_THROUGH}
    environ = {"PATH": str(lanes.parent), **values}

    scripts = {
        script.name: script for script in install.install_raycast(tmp_path / "raycast", environ)
    }

    done = run_as_raycast(scripts["lanes-status.sh"])
    assert done.stdout.splitlines() == [f"{name}={value}" for name, value in values.items()]


def test_install_raycast_makes_a_carried_path_absolute_as_install_agent_does(tmp_path, monkeypatch):
    lanes = fake_executable(tmp_path / "bin" / "lanes", SEES_THE_LOCATION_VARIABLES)
    monkeypatch.chdir(tmp_path)
    environ = {"PATH": str(lanes.parent), "LANES_STATE_DIR": "relative/state"}

    scripts = {
        script.name: script for script in install.install_raycast(tmp_path / "raycast", environ)
    }

    done = run_as_raycast(scripts["lanes-status.sh"])
    assert f"LANES_STATE_DIR={Path.cwd() / 'relative' / 'state'}" in done.stdout.splitlines()


def test_install_raycast_writes_no_location_variable_when_none_is_set(tmp_path):
    lanes = fake_executable(tmp_path / "bin" / "lanes", SEES_THE_LOCATION_VARIABLES)
    path_env = f"{lanes.parent}:/usr/bin:/bin"

    scripts = {
        script.name: script
        for script in install.install_raycast(tmp_path / "raycast", {"PATH": path_env})
    }

    for script in scripts.values():
        text = script.read_text(encoding="utf-8")
        # the placeholder line goes away whole, leaving no blank line behind
        assert f"\nexport PATH={shlex.quote(path_env)}\nLANES={shlex.quote(str(lanes))}\n" in text
        assert "LANES_CONFIG" not in text and "XDG_" not in text and "@@" not in text
        assert "CLAUDE_CONFIG_DIR" not in text
    done = run_as_raycast(scripts["lanes-status.sh"])
    assert done.stdout.splitlines() == [f"{name}=<unset>" for name in install.PASS_THROUGH]


def test_install_raycast_needs_lanes_on_the_path(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    dest = tmp_path / "raycast"

    for environ in ({"PATH": str(empty)}, {"PATH": ""}, {}):
        with pytest.raises(install.InstallError, match="uv tool install ."):
            install.install_raycast(dest, environ)

    assert not dest.exists()


def test_install_raycast_defaults_to_a_raycast_folder_next_to_the_config(tmp_path, monkeypatch):
    lanes = fake_executable(tmp_path / "bin" / "lanes", "exit 0\n")
    monkeypatch.setenv("LANES_CONFIG", str(tmp_path / "config" / "config.toml"))

    written = install.install_raycast(environ={"PATH": str(lanes.parent)})

    assert {script.parent for script in written} == {tmp_path / "config" / "raycast"}


def test_install_raycast_makes_the_folder_absolute(tmp_path, monkeypatch):
    fake_executable(tmp_path / "bin" / "lanes", "exit 0\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    environ = {"PATH": str(tmp_path / "bin")}

    home_scripts = install.install_raycast(Path("~/rc"), environ)
    relative_scripts = install.install_raycast(Path("here"), environ)

    assert {script.parent for script in home_scripts} == {tmp_path / "home" / "rc"}
    assert {script.parent for script in relative_scripts} == {tmp_path / "here"}


@pytest.mark.parametrize(
    ("script", "arguments", "success", "failure"),
    [
        ("lanes-start.sh", "start --dialog", "lanes started", "lanes start failed: boom"),
        (
            "lanes-stop.sh",
            "stop",
            "lanes stopping: each lane stops after its current run",
            "lanes stop failed: boom",
        ),
        ("lanes-stop-now.sh", "stop --now", "lanes stopped", "lanes stop --now failed: boom"),
    ],
)
def test_raycast_script_runs_with_an_empty_environment(raycast, script, arguments, success, failure):
    raycast.output = "lane  state\napp   RUNNING\n"
    scripts = raycast.install()

    done = run_as_raycast(scripts[script])

    assert done.returncode == 0, done.stderr
    assert recorded_args(raycast.log) == arguments.split()
    assert done.stdout.splitlines() == ["lane  state", "app   RUNNING", success]

    # The last line that is not blank is the one the failure line quotes.
    raycast.output, raycast.error, raycast.status = "", "warming up\nboom\n  \n", 1
    scripts = raycast.install()

    done = run_as_raycast(scripts[script])

    assert done.returncode == 1
    assert done.stdout.splitlines() == ["warming up", "boom", "  ", failure]


def test_raycast_start_asks_about_open_sessions_in_a_dialog(raycast):
    scripts = raycast.install()

    run_as_raycast(scripts["lanes-start.sh"])

    # Raycast has no terminal to ask in, so the question comes as a macOS dialog.
    assert recorded_args(raycast.log) == ["start", "--dialog"]
    assert '"$LANES" start --dialog' in scripts["lanes-start.sh"].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "line",
    [
        'the planner: the dialog failed; lanes waits for you to close "the planner"',
        'the planner: no answer in 10 minutes; lanes waits for you to close "the planner"',
    ],
)
def test_raycast_start_says_when_a_lane_waits_because_its_dialog_got_no_answer(raycast, line):
    # Raycast shows only the last line, so a line that scrolled past would never be seen.
    raycast.output = f"{line}\ndaemon: running (pid 4242)\n"
    scripts = raycast.install()

    done = run_as_raycast(scripts["lanes-start.sh"])

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[:-1] == [line, "daemon: running (pid 4242)"]
    assert done.stdout.splitlines()[-1] == (
        "lanes started; a lane waits for your session (no answer): see Lanes Status"
    )


def test_raycast_start_recognises_the_lines_the_dialog_really_prints(raycast, tmp_path):
    # The script greps for what `asking.ask_dialog` says; if that wording moves, this fails.
    (tmp_path / "proj").mkdir()
    (tmp_path / "mgr").mkdir()
    write_config(
        tmp_path / "lanes.toml",
        project_path=tmp_path / "proj",
        manager_cwd=tmp_path / "mgr",
        lanes=[{"id": "p-plan", "name": "the planner"}, {"id": "p-impl", "name": "the builder"}],
    )
    cfg = config.load_config(tmp_path / "lanes.toml")
    pairs = {
        lane_id: outside.OpenSession(
            pid=pid,
            proc_start="Sat Dec 5 09:23:37 2026",
            session_id=f"sid-{pid}",
            cwd=tmp_path / "proj",
            name=lane_id,
            status="idle",
        )
        for lane_id, pid in (("p-plan", 7), ("p-impl", 8))
    }
    answers = iter([None, 'button returned:, gave up:true\n'])
    said: list[str] = []
    asking.ask_dialog(pairs, cfg, lambda argv: next(answers), said.append)
    assert len(said) == 2

    for line in said:
        raycast.output = line + "\n"
        scripts = raycast.install()

        done = run_as_raycast(scripts["lanes-start.sh"])

        assert done.stdout.splitlines()[-1].startswith("lanes started; a lane waits"), line


def test_raycast_start_says_plain_started_when_every_dialog_was_answered(raycast):
    raycast.output = (
        'the planner: taking over your session "the planner" as soon as its turn ends\n'
        'the implementer: waiting for you to close "the implementer"\n'
        'also open in proj: "scratch"; lanes leaves it alone\n'
    )
    scripts = raycast.install()

    done = run_as_raycast(scripts["lanes-start.sh"])

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == "lanes started"


def test_raycast_start_that_fails_keeps_its_failure_line_whatever_the_dialogs_said(raycast):
    raycast.output = 'the planner: the dialog failed; lanes waits for you to close "x"\n'
    raycast.error = "the lanes daemon did not start (see daemon.log)\n"
    raycast.status = 1
    scripts = raycast.install()

    done = run_as_raycast(scripts["lanes-start.sh"])

    assert done.returncode == 1
    assert done.stdout.splitlines()[-1] == (
        "lanes start failed: the lanes daemon did not start (see daemon.log)"
    )


def test_raycast_script_says_so_when_lanes_fails_without_a_word(raycast):
    raycast.status = 3
    scripts = raycast.install()

    done = run_as_raycast(scripts["lanes-start.sh"])

    assert done.returncode == 1
    assert done.stdout.splitlines()[-1] == "lanes start failed: exit status 3"


def test_raycast_script_finds_what_lanes_starts_through_the_baked_path(tmp_path):
    # `lanes start` runs the daemon, which has to find tmux and claude on the PATH the script sets.
    tools = tmp_path / "tools"
    fake_executable(tools / "tmux", "echo fake tmux\n")
    fake_executable(tmp_path / "bin" / "lanes", "tmux\n")
    path_env = f"{tmp_path / 'bin'}:{tools}:/usr/bin:/bin"
    scripts = {
        script.name: script
        for script in install.install_raycast(tmp_path / "raycast", {"PATH": path_env})
    }

    done = run_as_raycast(scripts["lanes-start.sh"])

    assert done.stdout.splitlines() == ["fake tmux", "lanes started"]


def test_raycast_status_shows_the_whole_table(raycast):
    raycast.output = "lane  state\napp   RUNNING\n"
    scripts = raycast.install()

    done = run_as_raycast(scripts["lanes-status.sh"])

    assert recorded_args(raycast.log) == ["status"]
    assert done.stdout == "lane  state\napp   RUNNING\n"


def test_raycast_status_passes_its_arguments_on(raycast):
    # The Raycast extension reads the list through `lanes-status.sh --json`.
    raycast.output = '{"daemon": "running"}\n'
    scripts = raycast.install()

    done = run_as_raycast(scripts["lanes-status.sh"], "--json")

    assert recorded_args(raycast.log) == ["status", "--json"]
    assert done.stdout == '{"daemon": "running"}\n'


@pytest.mark.parametrize("command", ["pause", "resume"])
def test_raycast_pause_passes_its_argument_as_one_word(raycast, tmp_path, command):
    marker = tmp_path / "ran"
    scripts = raycast.install()

    for word in ("a b; rm -rf x", f"$(touch {marker}) `touch {marker}` 'q' \"d\" * ~ -x", ""):
        done = run_as_raycast(scripts[f"lanes-{command}.sh"], word)

        assert done.returncode == 0, done.stderr
        assert recorded_args(raycast.log) == [command, "--", word]
    assert not marker.exists()


@pytest.mark.parametrize("command", ["pause", "resume"])
def test_raycast_pause_ends_option_parsing_before_its_argument(raycast, command):
    scripts = raycast.install()

    for word in ("-h", "--help", "-x", "--"):
        done = run_as_raycast(scripts[f"lanes-{command}.sh"], word)

        assert done.returncode == 0, done.stderr
        assert recorded_args(raycast.log) == [command, "--", word]


@pytest.mark.parametrize("command", ["pause", "resume"])
def test_raycast_pause_shows_the_reply_and_keeps_the_exit_code(raycast, command):
    raycast.output = f"{command}d app\n"
    scripts = raycast.install()

    done = run_as_raycast(scripts[f"lanes-{command}.sh"], "app")

    assert (done.returncode, done.stdout) == (0, f"{command}d app\n")

    raycast.output, raycast.error, raycast.status = "", "no lane or project named nope\n", 1
    scripts = raycast.install()

    done = run_as_raycast(scripts[f"lanes-{command}.sh"], "nope")

    assert done.returncode == 1
    assert done.stdout.splitlines()[-1] == "no lane or project named nope"


class Terminals:
    """Fakes for `osascript` and `lanes`, and a tripwire `open`, first on the PATH a script bakes in.

    They record what they are given and open nothing. `.iterm_apps` is the `LANES_ITERM_APPS` a
    run gets: by default a folder that exists, so iTerm counts as installed. `.osascript_status`
    and `.osascript_error` are how `osascript` ends. A call to `open` is recorded in `.open_log`
    and fails: Attach must not need `open` (`open -Ra` reveals the app in Finder). The fake `lanes`
    writes its arguments to `.lanes_log` and the PATH it was given to `.path_log`. `.extra_path`
    goes on the baked PATH after the fakes, as a developer's long PATH would.
    """

    def __init__(self, root: Path) -> None:
        self.bin = root / "fake bin"  # a space, so the baked PATH needs its quoting
        self.argv_log = root / "osascript-argv"
        self.script_log = root / "osascript-script"
        self.open_log = root / "open-argv"
        self.lanes_log = root / "lanes-argv"
        self.path_log = root / "lanes-path"
        self.extra_path = ""
        self.iterm_app = root / "apps" / "iTerm.app"
        self.iterm_app.mkdir(parents=True)
        self.iterm_apps = str(self.iterm_app)
        self.osascript_status = 0
        self.osascript_error = ""
        self.dest = root / "raycast"

    def install(self) -> Path:
        fake_executable(
            self.bin / "open",
            f"printf '%s\\0' \"$@\" >> {shlex.quote(str(self.open_log))}\nexit 99\n",
        )
        fake_executable(
            self.bin / "osascript",
            f"printf '%s\\0' \"$@\" > {shlex.quote(str(self.argv_log))}\n"
            f"/bin/cat > {shlex.quote(str(self.script_log))}\n"
            f"printf '%s' {shlex.quote(self.osascript_error)} >&2\n"
            f"exit {self.osascript_status}\n",
        )
        fake_executable(
            self.bin / "lanes",
            f"printf '%s\\0' \"$@\" > {shlex.quote(str(self.lanes_log))}\n"
            f"printf '%s' \"$PATH\" > {shlex.quote(str(self.path_log))}\n",
        )
        # Only the fakes are on the PATH (and folders that do not exist), so nothing real could
        # open a window.
        path = str(self.bin) + (f":{self.extra_path}" if self.extra_path else "")
        written = install.install_raycast(self.dest, {"PATH": path})
        return next(script for script in written if script.name == "lanes-attach.sh")

    def run(self, script: Path, *args: str, **kwargs) -> subprocess.CompletedProcess:
        env = {"LANES_ITERM_APPS": self.iterm_apps, **kwargs.pop("env", {})}
        return run_as_raycast(script, *args, env=env, **kwargs)

    @property
    def command(self) -> str:
        """The command line osascript was asked to type: the last word it was given."""
        return recorded_args(self.argv_log)[-1]


@pytest.fixture
def terminals(tmp_path):
    return Terminals(tmp_path)


def run_typed(terminals: Terminals) -> list[str]:
    """Run the command the terminal was asked to type, as a shell in the new window would (with
    none of the developer's startup files), and return what the fake `lanes` was given."""
    terminals.lanes_log.unlink(missing_ok=True)
    ran = subprocess.run(
        ["/bin/bash", "--norc", "--noprofile", "-c", terminals.command],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ran.returncode == 0, ran.stderr
    return recorded_args(terminals.lanes_log)


def test_raycast_attach_builds_a_quoted_command(terminals):
    script = terminals.install()

    done = terminals.run(script, "a b")

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == "attached to a b"
    assert not terminals.open_log.exists()
    # The window is sent this script again, to attach in place: a short line, PATH not in it.
    assert terminals.command == f"env LANES_ATTACH_HERE=1 /bin/bash '{script}' 'a b'"
    assert run_typed(terminals) == ["attach", "--", "a b"]
    applescript = terminals.script_log.read_text(encoding="utf-8")
    assert "on run argv" in applescript
    assert "item 1 of argv" in applescript
    assert 'tell application "iTerm"' in applescript
    assert "Terminal" not in applescript


def test_raycast_attach_defaults_to_the_manager(terminals):
    script = terminals.install()

    for arguments in ([], [""]):
        done = terminals.run(script, *arguments)

        assert done.returncode == 0, done.stderr
        assert done.stdout.splitlines()[-1] == "attached to manager"
        assert run_typed(terminals) == ["attach", "--", "manager"]


def test_raycast_attach_never_puts_the_lane_in_the_applescript(terminals):
    script = terminals.install()
    lane = "x\" & (do shell script \"touch /tmp/pwned\") & \"y' $(id) `id`"

    done = terminals.run(script, lane)

    assert done.returncode == 0, done.stderr
    assert shlex.split(terminals.command)[-1] == lane
    assert lane not in terminals.script_log.read_text(encoding="utf-8")


@pytest.mark.parametrize("lane", ["x\x03touch pwned\n", "a\tb", "a\nb", "\x1b[2J"])
def test_raycast_attach_refuses_a_lane_with_a_control_character(terminals, lane):
    script = terminals.install()

    done = terminals.run(script, lane)

    assert done.returncode == 1
    assert done.stdout.splitlines()[-1] == "lanes attach: a lane name has no control characters"
    assert not terminals.argv_log.exists()  # no terminal was asked to type anything


def test_raycast_attach_ends_option_parsing_before_the_lane(terminals):
    script = terminals.install()

    done = terminals.run(script, "-h")

    assert done.returncode == 0, done.stderr
    assert run_typed(terminals) == ["attach", "--", "-h"]


def test_raycast_attach_uses_iterm_when_its_app_is_there_and_opens_nothing(terminals):
    # The second entry is the one that exists, as `$HOME/Applications/iTerm.app` would.
    terminals.iterm_apps = f"{terminals.bin / 'no iTerm.app'}::{terminals.iterm_app}"
    script = terminals.install()

    done = terminals.run(script, "app")

    assert done.returncode == 0, done.stderr
    applescript = terminals.script_log.read_text(encoding="utf-8")
    assert 'tell application "iTerm"' in applescript
    assert "Terminal" not in applescript
    assert not terminals.open_log.exists()


def test_raycast_attach_uses_terminal_when_iterm_is_missing(terminals):
    terminals.iterm_apps = str(terminals.bin / "no iTerm.app")
    script = terminals.install()

    done = terminals.run(script, "app")

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == "attached to app"
    applescript = terminals.script_log.read_text(encoding="utf-8")
    assert 'tell application "Terminal"' in applescript
    assert "iTerm" not in applescript
    assert "do script (item 1 of argv)" in applescript
    assert run_typed(terminals) == ["attach", "--", "app"]
    assert not terminals.open_log.exists()


def test_raycast_attach_looks_in_home_applications_by_default(terminals, tmp_path):
    (tmp_path / "my home" / "Applications" / "iTerm.app").mkdir(parents=True)
    script = terminals.install()

    done = run_as_raycast(script, "app", env={"HOME": str(tmp_path / "my home")})

    assert done.returncode == 0, done.stderr
    assert 'tell application "iTerm"' in terminals.script_log.read_text(encoding="utf-8")
    assert not terminals.open_log.exists()


@pytest.mark.skipif(
    os.path.isdir("/Applications/iTerm.app"), reason="iTerm is installed on this machine"
)
def test_raycast_attach_uses_terminal_by_default_without_iterm_app(terminals, tmp_path):
    (tmp_path / "my home").mkdir()
    script = terminals.install()

    done = run_as_raycast(script, "app", env={"HOME": str(tmp_path / "my home")})

    assert done.returncode == 0, done.stderr
    assert 'tell application "Terminal"' in terminals.script_log.read_text(encoding="utf-8")
    assert not terminals.open_log.exists()


def test_raycast_attach_reports_a_terminal_it_could_not_open(terminals):
    terminals.osascript_status = 1
    terminals.osascript_error = "not allowed to send keystrokes\n"
    script = terminals.install()

    done = terminals.run(script, "app")

    assert done.returncode == 1
    assert done.stdout.splitlines()[-1] == "could not open a terminal: not allowed to send keystrokes"


# What the shell that reads the typed command must hand `lanes attach`, whatever the lane says.
# zsh, the macOS login shell, expands a bare leading `~` or `=` that bash 3.2's `printf %q` leaves.
AWKWARD_LANES = ["~root", "=ls", "a b", "it's", "$(touch x)", "-x", "a'b'c", "`id`", "\\", "*", "!x"]


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_raycast_attach_command_reaches_lanes_unchanged_in_the_shell_that_reads_it(
    terminals, tmp_path, shell
):
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is not installed")
    script = terminals.install()
    work = tmp_path / "cwd"
    work.mkdir()

    for lane in AWKWARD_LANES:
        done = terminals.run(script, lane)
        assert done.returncode == 0, done.stderr
        terminals.lanes_log.unlink(missing_ok=True)

        # `-f` / `--norc`: nothing from the developer's own startup files
        ran = subprocess.run(
            [shell, "-f" if shell == "zsh" else "--norc", "-c", terminals.command],
            cwd=work,
            capture_output=True,
            text=True,
            timeout=30,
        )

        assert ran.returncode == 0, (lane, ran.stderr)
        assert recorded_args(terminals.lanes_log) == ["attach", "--", lane], lane
    assert list(work.iterdir()) == []  # `$(touch x)` ran nothing


# A PATH much longer than any terminal keeps of a line typed ahead (1024 bytes on macOS, 4096 on
# Linux): a developer's PATH with a few tool managers in it is easily 1700.
LONG_PATH = ":".join(f"/nowhere/{'tool' * 10}/{n}/bin" for n in range(120))


def type_ahead_and_run(command: str, cwd: Path, wait_for: Path) -> bool:
    """Type `command` and Enter into a new terminal before its shell has started, as iTerm's
    `write text` does into a window that just opened, then start bash on it. True when bash ran
    the command (`wait_for` appeared) within 20 seconds.

    The terminal holds the typed line for whoever reads first, in its line-editing (canonical)
    mode, and keeps only so many bytes of it: a longer line loses its end, Enter included, so the
    shell never gets a command to run. bash runs non-interactively (its stderr is not the
    terminal), so it reads the line exactly as the terminal hands it over."""
    master, slave = pty.openpty()
    try:
        os.set_blocking(master, False)
        os.write(master, (command + "\n").encode("utf-8"))
        shell = subprocess.Popen(
            ["/bin/bash", "--norc", "--noprofile"],
            stdin=slave,
            stdout=slave,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and not wait_for.exists():
                # Read what the terminal echoes, so it can never fill up and stall the shell.
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        os.read(master, 65536)
                    except OSError:
                        pass
            return wait_for.exists()
        finally:
            shell.kill()
            shell.wait(timeout=10)
    finally:
        os.close(master)
        os.close(slave)


def test_raycast_attach_command_runs_when_typed_before_the_shell_starts(terminals, tmp_path):
    terminals.extra_path = LONG_PATH
    script = terminals.install()
    work = tmp_path / "cwd"
    work.mkdir()

    done = terminals.run(script, "app")

    assert done.returncode == 0, done.stderr
    assert len(terminals.command.encode("utf-8")) <= 1000
    assert type_ahead_and_run(terminals.command, work, terminals.lanes_log), len(terminals.command)
    assert recorded_args(terminals.lanes_log) == ["attach", "--", "app"]
    # `lanes attach` still gets the PATH the script was installed with, so it finds tmux.
    assert terminals.path_log.read_text(encoding="utf-8") == f"{terminals.bin}:{LONG_PATH}"


def test_raycast_attach_types_the_scripts_full_path_when_run_by_a_relative_one(terminals):
    script = terminals.install()

    done = subprocess.run(
        ["/usr/bin/env", "-i", f"LANES_ITERM_APPS={terminals.iterm_apps}", "/bin/bash",
         script.name, "app"],
        cwd=script.parent,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert done.returncode == 0, done.stderr
    assert shlex.split(terminals.command)[3] == str(script)
    assert run_typed(terminals) == ["attach", "--", "app"]


def test_raycast_attach_refuses_what_is_too_long_to_type(terminals):
    script = terminals.install()

    done = terminals.run(script, "a" * 1000)

    assert done.returncode == 1
    assert done.stdout.splitlines()[-1] == (
        "lanes attach: the lane name or the path of this script is too long to type into a terminal"
    )
    assert not terminals.argv_log.exists()  # no terminal was asked to type anything


def test_raycast_attach_in_place_refuses_a_lane_with_a_control_character(terminals):
    script = terminals.install()

    done = terminals.run(script, "a\nb", env={"LANES_ATTACH_HERE": "1"})

    assert done.returncode == 1
    assert done.stdout.splitlines()[-1] == "lanes attach: a lane name has no control characters"
    assert not terminals.lanes_log.exists()


def test_the_raycast_scripts_are_packaged_with_lanes():
    packaged = resources.files("lanes") / "raycast"

    names = sorted(entry.name for entry in packaged.iterdir() if entry.name.endswith(".sh"))

    assert names == RAYCAST_SCRIPTS


# --- the README and the docs pages -------------------------------------------------------


def docs_text() -> str:
    """Every documentation page, the README first."""
    return "\n\n".join(page.read_text(encoding="utf-8") for page in PAGES)


def text_files(*roots: Path):
    for root in roots:
        for path in sorted(root.rglob("*")):
            # Build output and installed packages are not the repo's own text.
            skipped = {"__pycache__", "node_modules", "dist"}
            if skipped.intersection(path.parts) or not path.is_file():
                continue
            try:
                yield path, path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue  # not a text file


def test_readme_has_no_personal_paths():
    # Built from pieces so that this file does not contain what it forbids.
    forbidden = ["/" + "Users/", "/" + "home/", "se" + "yed"]

    pages = [(page, page.read_text(encoding="utf-8")) for page in PAGES]
    files = [*pages, *text_files(ROOT / "src", ROOT / "tests", ROOT / "raycast-extension")]

    assert len(files) > 20
    for path, text in files:
        # The public repo's URL, and the extension's author (the same GitHub handle), are public.
        lowered = text.replace(PUBLIC_REPO_URL, "").replace(PUBLIC_HANDLE, "").lower()
        for needle in forbidden:
            assert needle.lower() not in lowered, f"{needle!r} in {path}"


def test_readme_documents_every_config_key():
    readme = docs_text()
    keys = (
        config._DEFAULTS_KEYS
        | config._MANAGER_KEYS
        | config._PROJECT_KEYS
        | config._LANE_KEYS
    )

    missing = sorted(key for key in keys if f"`{key}`" not in readme)

    assert not missing, missing


def test_readme_quotes_the_protocol_exactly():
    readme = docs_text()

    for text in (
        protocol.PROTOCOL_NOTE,
        protocol.BLOCK_REASON,
        protocol.JUDGED_BLOCK_REASON,
        protocol.DONE,
        protocol.NOTHING,
        protocol.WAITING,
    ):
        assert text in readme, text


def readme_section(heading: str) -> str:
    """The documentation text under `heading`, up to the next heading of the same or a higher level.

    The heading is found on whichever page has it, at whatever level it has there."""
    title = heading.lstrip("#").strip()
    for page in PAGES:
        readme = page.read_text(encoding="utf-8")
        found = re.search(rf"^(#+) {re.escape(title)}$", readme, re.MULTILINE)
        if found:
            break
    else:
        raise AssertionError(f"no page has the heading {title!r}")
    level = len(found[1])
    rest = readme[found.end() :]
    # A `# comment` line inside a code fence is not a heading.
    fenced = [match.span() for match in re.finditer(r"^```.*?^```", rest, re.MULTILINE | re.DOTALL)]
    for end in re.finditer(rf"^#{{1,{level}}} ", rest, re.MULTILINE):
        if not any(a <= end.start() < b for a, b in fenced):
            return rest[: end.start()]
    return rest


def readme_defaults(heading: str) -> dict[str, str]:
    """The Default column of a table in the README, for the rows that describe a single key."""
    rows = re.findall(
        r"^\| `(\w+)` \| (.+?) \|", readme_section(heading), re.MULTILINE
    )
    return {key: cell.strip("`") for key, cell in rows}


def toml_literal(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_literal(item) for item in value) + "]"
    return str(value)


def test_readme_defaults_are_the_defaults_of_the_config():
    actual = config._parse_defaults({})
    shown = readme_defaults("### `[defaults]`")

    assert set(shown) == config._DEFAULTS_KEYS
    for key in config._DEFAULTS_KEYS:
        assert shown[key] == toml_literal(getattr(actual, key)), key


def test_readme_manager_and_lane_defaults_are_the_defaults_of_the_config():
    manager = {
        "name": toml_literal(config.DEFAULT_MANAGER_NAME),
        # unset (None) means lanes' own folder, which the README shows as the word "unset"
        "cwd": "unset" if config.DEFAULT_MANAGER_CWD is None else toml_literal(config.DEFAULT_MANAGER_CWD),
        "clear_at": toml_literal(config.DEFAULT_CLEAR_AT),
        "idle_minutes": toml_literal(config.DEFAULT_IDLE_MINUTES),
    }
    shown = readme_defaults("### `[manager]`")
    for key, value in manager.items():
        assert shown[key] == value, key

    lane_fields = {field.name: field.default for field in dataclasses.fields(config.Lane)}
    shown = readme_defaults("### `[[project.lane]]`")
    for key in ("wake_after", "wake_on_commits"):
        assert shown[key] == toml_literal(lane_fields[key]), key


def test_readme_names_the_keys_a_lane_cannot_override():
    section = readme_section("### `[[project.lane]]`")
    global_only = config._DEFAULTS_KEYS - config._LANE_KEYS
    sentence = next(line for line in section.splitlines() if "cannot be overridden" in line)

    assert {"judge", "judge_model", "keep_awake"} <= global_only
    for key in global_only:
        assert f"`{key}`" in sentence, key
    for key in config._DEFAULTS_KEYS & config._LANE_KEYS:
        assert f"`{key}`" not in sentence, key


def test_readme_names_the_keys_a_lane_can_override():
    section = readme_section("### `[[project.lane]]`")
    row = next(line for line in section.splitlines() if "Per-lane overrides" in line)

    for key in config._DEFAULTS_KEYS & config._LANE_KEYS:
        assert f"`{key}`" in row, key


def test_readme_names_every_command_and_every_state():
    readme = docs_text()
    internal = {"daemon", "hook"}

    for name in sorted(subcommands() - internal):
        assert f"lanes {name}" in readme, name
    for state in LaneState:
        assert f"`{state}`" in readme, state


def test_readme_states_the_limits_and_requirements():
    readme = docs_text()

    for needle in (
        "tmux 3.0",
        "Claude Code 2.1.326",
        "Python 3.11",
        "closed lid",
        "lanes attach",
        "half-typed",
        "claude.ai",
        "~/.tmux.conf",
        "--remote-control",
        "uv tool install .",
        "lanes init",
        "lanes install-skill",
        "lanes install-agent",
        "lanes start",
        "judge.log",
        "/login",
        "lanes daemon already running",
        "kill <pid>",
        "launchctl bootout gui/$(id -u)/dev.lanes.daemon",
        "dev.lanes.daemon.plist",
        "systemctl --user disable --now lanes.service",
        "XDG_CONFIG_HOME",
    ):
        assert needle in readme, needle


def test_readme_example_config_matches_the_one_lanes_init_writes():
    block = re.search(r"```toml\n(.*?)```", docs_text(), re.DOTALL)
    assert block is not None
    shown = tomllib.loads(block[1])
    shipped = tomllib.loads(config.EXAMPLE_CONFIG)

    # No permission bypass by default, and the manager's folder unset.
    assert shown["defaults"]["claude_args"] == shipped["defaults"]["claude_args"] == []
    assert "cwd" not in shown["manager"]
    assert "cwd" not in shipped["manager"]


def test_readme_explains_the_raycast_commands_and_the_one_time_step():
    section = readme_section("## Script commands")

    assert "lanes install-raycast" in section
    assert "--dir" in section
    assert "Settings → Extensions → `+` → Add Script Directory" in section
    assert "hotkey" in section
    for command in ("Lanes Start", "Lanes Stop", "Lanes Stop Now", "Lanes Status", "Lanes Attach", "Lanes Pause", "Lanes Resume"):
        assert f"| {command} |" in section, command
    assert "manager" in section  # Attach defaults to it
    assert "PATH" in section
    assert "lanes install-raycast` again" in section


def test_readme_explains_what_start_does_with_sessions_you_already_have_open():
    section = readme_section("### Sessions you already have open")

    for needle in (
        "Take it over",
        "Start new",
        "Wait for me",
        "`OUTSIDE`",
        "`lanes start --outside",
        "`--dialog`",
        "Raycast",
        "SIGTERM",
        "claude --resume",
        "never closes",
    ):
        assert needle in section, needle
    for choice in asking.Choice:
        assert f"`{choice}`" in section, choice
    # The Raycast table says Lanes Start asks in a dialog.
    raycast_row = next(line for line in readme_section("## Script commands").splitlines() if "| Lanes Start |" in line)
    assert "`lanes start --dialog`" in raycast_row
    # The commands table shows the flags.
    start_row = next(
        line for line in (DOCS / "usage.md").read_text(encoding="utf-8").splitlines() if line.startswith("| `lanes start")
    )
    assert "--outside" in start_row and "--dialog" in start_row


def test_readme_says_where_the_agent_and_raycast_get_every_passed_through_variable():
    agent = readme_section("### Starting at login")
    raycast = readme_section("## Script commands")

    for name in install.PASS_THROUGH:
        assert f"`{name}`" in agent, name
        assert f"`{name}`" in raycast, name


def test_readme_describes_what_happens_to_a_taken_over_conversation_and_its_edges():
    section = " ".join(readme_section("### Sessions you already have open").split())

    # how a taken-over conversation ends, and the push
    assert "ended on a question, whose last turn lanes cannot read, or whose last prompt got no answer" in section
    assert "is `WAITING_ON_YOU`, and you get a push" in section
    # a conversation that was never written, and one open somewhere else
    assert "the lane starts fresh" in section
    assert "`claude -c`" in section and "never resumes a conversation that is open somewhere else" in section
    # pause and stop: your session stays open, except once the SIGTERM went out
    assert "The exception is a take-over after the SIGTERM" in section
    assert "keeps the take-over" in section and "`lanes restart` always starts fresh" in section
    # only the sessions lanes asked about are protected; the rest only get the warning
    assert "never starts a lane next to a session it asked you about unless you chose that" in section
    assert "`also open in ...`" in section and "only a warning" in section
    # an unreadable config, and a daemon that did not hold
    assert "needs a config it can read to look for your open Claude sessions first" in section
    assert "starts nothing" in section
    assert "was not held for your session" in section and "lanes stop, then lanes start" in section
    # the folder it looks in
    assert "`CLAUDE_CONFIG_DIR`" in section


def test_readme_says_what_raycast_shows_when_a_dialog_got_no_answer():
    row = next(line for line in readme_section("## Script commands").splitlines() if "| Lanes Start |" in line)

    assert "lanes started; a lane waits for your session (no answer): see Lanes Status" in row


def test_readme_says_where_claude_codes_session_records_are_looked_for():
    where = readme_section("## Where things live")

    assert "`$CLAUDE_CONFIG_DIR/sessions`" in where and "`~/.claude/sessions`" in where


def test_readme_states_table_says_how_an_outside_lane_ends():
    row = next(
        line for line in readme_section("## States").splitlines() if line.startswith("| `OUTSIDE` |")
    )

    assert "`lanes pause`" in row and "`lanes stop`" in row
    assert "already sent the SIGTERM" in row and "keeps the take-over" in row


def test_readme_explains_the_api_error_retry():
    section = readme_section("### When a session stops on an API error")

    assert "`try again`" in section
    assert "1, 2, 5, 10 and 15 min" in section
    assert "every 30 min" in section
    assert "10 minutes of normal work" in section
    assert "3rd failure in a row" in section
    assert "Login, billing and invalid-request errors still wait for you" in section
    assert "Usage limits are unchanged" in section
    assert "manager retries too" in section
    assert "`retry_api_errors = false`" in section
    assert "`[defaults]`" in section


def test_readme_explains_how_to_let_unattended_runs_past_permission_prompts():
    readme = docs_text()
    prose = readme_section("## Configuration")

    assert "as in the example" not in prose
    assert "--allowedTools" in prose
    assert "--dangerously-skip-permissions" in prose
    assert "claude_args = []" in prose or "`claude_args = []`" in prose
    assert "permission prompt" in readme


def test_readme_says_where_the_manager_runs_and_how_to_trust_it():
    manager = readme_section("### `[manager]`")

    check_config = next(
        line
        for line in (DOCS / "usage.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("| `lanes check-config`")
    )

    assert "`manager` inside the state directory" in manager
    assert "lanes attach manager" in manager
    assert "relative path is taken from the config file's folder" in manager
    assert "folder the manager runs in" in check_config


def test_readme_lists_the_state_folders_and_files_it_depends_on():
    where = readme_section("## Where things live")

    for needle in (
        "blocked/",
        "inbox/processing/",
        "manager/",
        "reports/",
        "inbox/",
        "replies/",
        "hooks.json",
        "judge.log",
        "hook-errors.log",
        "daemon.log",
        "state.json",
    ):
        assert needle in where, needle


def test_readme_shows_how_notifications_reach_the_manager():
    readme = docs_text()

    assert "(lanes) notify: <a> | <b>" in readme
    assert "idle" in readme_section("### From your phone")


def test_readme_gives_each_command_the_target_the_parser_takes():
    readme = docs_text()

    for action in cli.build_parser()._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name, sub in action.choices.items():
            for positional in sub._positionals._group_actions:
                if positional.dest == "target":
                    assert f"lanes {name} <{positional.metavar}>" in readme, name


def test_readme_says_a_stop_that_is_not_the_end_of_a_run_includes_scheduled_crons():
    protocol_text = readme_section("## Protocol")

    assert "ScheduleWakeup" in protocol_text
    assert "blocked/" in protocol_text


def test_the_manager_waits_out_claude_codes_activity_window_before_pushing_and_a_stop_waits_for_it():
    # Claude Code skips a push for about a minute after input in the terminal, and lanes' own
    # typing is input: the skill makes the manager wait before pushing, and a stop must outlast it.
    from importlib import resources

    from lanes.daemon import _STOP_GRACE_SECONDS

    skill = (resources.files("lanes") / "skill" / "SKILL.md").read_text(encoding="utf-8")
    assert "sleep 90" in skill and "background" in skill
    assert _STOP_GRACE_SECONDS >= 2 * 90 + 30  # the wait, a retry, and the turns around them
