"""Install the manager skill and the Raycast scripts, and register the daemon to start at login.

The generators (`launchd_plist`, `systemd_unit`) are pure. `install_agent` writes their output
and tells launchd or systemd about it; the home folder, the environment and the command runner
are parameters, so tests never touch the real ones.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from importlib import resources
from pathlib import Path

from lanes import daemon, paths

LAUNCHD_LABEL = "dev.lanes.daemon"
SYSTEMD_UNIT = "lanes.service"

# Variables that decide where lanes finds its config, keeps its state and looks for the records of
# the developer's own Claude sessions. A launchd agent or a systemd user unit starts with none of
# the installing shell's environment, so when one of these is set there, the agent gets it too:
# it reads the config the person tested, and looks for open sessions in the folder `lanes start`
# does (with another one it would find no record, read that as "closed" and start next to them).
PASS_THROUGH = (
    "LANES_CONFIG",
    "LANES_STATE_DIR",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "CLAUDE_CONFIG_DIR",
)

Runner = Callable[..., subprocess.CompletedProcess]
Sleeper = Callable[[float], None]

# How long `install-agent` waits, after `launchctl bootout`, for the old daemon to let go of its
# lock. A daemon ends within one step of its loop after SIGTERM; one still holding the lock after
# this was started by `lanes start`, not by launchd.
LOCK_WAIT_SECONDS = 5.0
_LOCK_POLL_SECONDS = 0.05

# launchd can still be tearing the old job down when `launchctl bootstrap` follows the bootout,
# and then refuses ("Input/output error"). One more try a moment later loads it.
BOOTSTRAP_RETRY_SECONDS = 1.0


# The Raycast scripts: packaged as `lanes/raycast/lanes-*.sh`, with `@@PATH@@` and `@@LANES@@`
# standing where `install_raycast` writes the install-time PATH and the path of `lanes`, and a line
# of `@@ENV@@` that becomes one `export` line for each of `PASS_THROUGH` that is set (or no line).
# The file names say which scripts are lanes' own: a re-install replaces them all and touches
# nothing else.
RAYCAST_PREFIX = "lanes-"
RAYCAST_SUFFIX = ".sh"
_RAYCAST_PLACEHOLDER = re.compile(r"^@@ENV@@\n|@@(PATH|LANES)@@", re.MULTILINE)


class InstallError(Exception):
    """An install step cannot go ahead. The message says what to do about it."""


# --- the skill ---------------------------------------------------------------------------


def install_skill(dest_root: Path | None = None) -> Path:
    """Copy the packaged SKILL.md to `<dest_root>/lanes/SKILL.md`, replacing any copy there.

    `dest_root` is `~/.claude/skills` unless given. Returns the path written.
    """
    root = Path.home() / ".claude" / "skills" if dest_root is None else Path(dest_root)
    text = (resources.files("lanes") / "skill" / "SKILL.md").read_text(encoding="utf-8")
    target = root / "lanes" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


# --- the Raycast scripts -----------------------------------------------------------------


def install_raycast(
    dest: Path | None = None, environ: Mapping[str, str] = os.environ
) -> list[Path]:
    """Write the Raycast script commands into `dest`, replacing the ones a former run wrote.

    `dest` is `raycast` next to the config file unless given. Raycast runs a script with next to
    no PATH, and the daemon `lanes start` launches inherits it, so each script sets the PATH of
    `environ` (the shell this runs from) and calls the `lanes` found on it by its absolute path,
    the way `install_agent` builds its agent file. Raycast sets none of the variables that say
    where lanes keeps its config and state (or where Claude keeps its session records) either, so
    each script also exports those of `PASS_THROUGH` that are set in `environ`, as `install_agent`
    does for its agent: without them a script would reach a different daemon than the shell that
    tested the config. Every value
    goes in quoted, so a space or a quote in it cannot split or run anything. Every `lanes-*.sh`
    in `dest` that is not one of the packaged scripts is deleted; any other file stays. Returns
    the paths written, sorted. Raises `InstallError` when lanes is not installed as a command.
    """
    path_env = environ.get("PATH", "")
    lanes_exe = shutil.which("lanes", path=path_env)
    if lanes_exe is None:
        raise InstallError(
            "lanes is not installed as a command, and the Raycast scripts need one. "
            "Run `uv tool install .` in the lanes folder first."
        )
    values = {
        "PATH": shlex.quote(path_env),
        # not resolved: a symlink survives a reinstall
        "LANES": shlex.quote(os.path.abspath(lanes_exe)),
    }
    # one `export` line each, in the order of `PASS_THROUGH`; none at all when none is set
    env_lines = "".join(
        f"export {name}={shlex.quote(value)}\n" for name, value in _passed_through(environ).items()
    )
    chosen = paths.config_path().parent / "raycast" if dest is None else Path(dest)
    folder = Path(os.path.abspath(os.path.expanduser(chosen)))

    packaged = sorted(
        (
            entry
            for entry in (resources.files("lanes") / "raycast").iterdir()
            if _is_raycast_script(entry.name)
        ),
        key=lambda entry: entry.name,
    )
    folder.mkdir(parents=True, exist_ok=True)
    written = []
    for entry in packaged:
        # One pass, so a value that happens to contain a placeholder is not filled in again.
        text = _RAYCAST_PLACEHOLDER.sub(
            lambda match: env_lines if match.group(1) is None else values[match.group(1)],
            entry.read_text(encoding="utf-8"),
        )
        target = folder / entry.name
        if target.is_symlink():
            target.unlink()  # write a file of our own, never through a link to someone else's
        target.write_text(text, encoding="utf-8")
        target.chmod(0o755)
        written.append(target)
    ours = {target.name for target in written}
    for old in folder.iterdir():
        if _is_raycast_script(old.name) and old.name not in ours and not old.is_dir():
            old.unlink()  # a symlink goes, not what it points at
    return sorted(written)


def _is_raycast_script(name: str) -> bool:
    return name.startswith(RAYCAST_PREFIX) and name.endswith(RAYCAST_SUFFIX)


# --- the generated files -----------------------------------------------------------------


def launchd_plist(
    lanes_exe: str, path_env: str, log: Path, extra_env: Mapping[str, str] | None = None
) -> str:
    """The launchd agent that runs `lanes daemon` at login and again after a crash.

    `KeepAlive` with `SuccessfulExit` false restarts it only when it exits with an error, so
    `lanes stop` (a clean exit) stays stopped. A daemon that finds another one running exits 0
    too, so it is not restarted in a loop.
    """
    plist = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [lanes_exe, "daemon"],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        # The tmux server (and with it every lane) is started from the daemon. When the daemon
        # exits, launchd must not take its children down with it: lanes outlive a daemon restart.
        "AbandonProcessGroup": True,
        "EnvironmentVariables": {"PATH": path_env, **(extra_env or {})},
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }
    return plistlib.dumps(plist).decode("utf-8")


def _systemd_word(text: str, *, expand_variables: bool) -> str:
    """`text` as one word of a unit file line.

    systemd splits ExecStart and Environment on whitespace and honours quotes and backslashes,
    reads `%` as a specifier, and in ExecStart reads `$` as a variable. Quote what it would split,
    and double what it would expand.
    """
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("%", "%%")
    if expand_variables:
        escaped = escaped.replace("$", "$$")
    if re.search(r"""[\s"'\\]""", text):
        return f'"{escaped}"'
    return escaped


def systemd_unit(
    lanes_exe: str, path_env: str, extra_env: Mapping[str, str] | None = None
) -> str:
    """The systemd user unit that runs `lanes daemon` from login on and after a crash.

    `KillMode=process` matters: by default systemd kills every process in the unit's cgroup when
    the daemon exits, and the tmux server holding every lane's session is one of them. Without it
    a crash of the daemon would take the lanes down with it, instead of the restarted daemon
    finding them still running.
    """
    environment = [
        f"Environment={_systemd_word(f'{name}={value}', expand_variables=False)}"
        for name, value in {"PATH": path_env, **(extra_env or {})}.items()
    ]
    lines = [
        "[Unit]",
        "Description=lanes: keeps Claude Code sessions running one command after another",
        "",
        "[Service]",
        f"ExecStart={_systemd_word(lanes_exe, expand_variables=True)} daemon",
        "Restart=on-failure",
        "KillMode=process",
        *environment,
        "",
        "[Install]",
        "WantedBy=default.target",
    ]
    return "\n".join(lines) + "\n"


# --- the agent ---------------------------------------------------------------------------


def _passed_through(environ: Mapping[str, str]) -> dict[str, str]:
    """The variables in `PASS_THROUGH` that are set, as absolute paths (the daemon starts in `/`)."""
    return {
        name: os.path.abspath(os.path.expanduser(environ[name]))
        for name in PASS_THROUGH
        if environ.get(name)
    }


def _run(runner: Runner, argv: list[str], *, must_succeed: bool = True) -> None:
    done = runner(argv, capture_output=True, text=True)
    if must_succeed and done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        raise InstallError(f"{shlex.join(argv)} failed" + (f": {detail}" if detail else ""))


def _succeeds(runner: Runner, argv: list[str]) -> bool:
    return runner(argv, capture_output=True, text=True).returncode == 0


def _wait_for_the_daemon_to_end(state_dir: Path, seconds: float) -> bool:
    """True when no daemon holds the lock, waiting up to `seconds` for one to let go."""
    deadline = time.monotonic() + seconds
    while daemon.lock_held(state_dir):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_LOCK_POLL_SECONDS)
    return True


def _daemon_running_advice(state_dir: Path, start_command: str) -> str:
    """What to tell the person when a daemon that `lanes start` began holds the lock.

    Starting the agent now would start a second daemon. It exits 0 on the lock and is not
    restarted, so the loaded agent would sit idle and never take over when the first daemon ends.
    So the agent is left unstarted until that daemon is gone. Ending it is safe: SIGTERM leaves
    the lanes' sessions running.
    """
    pid = daemon.read_pid(state_dir)
    if pid is None:
        who = (
            "a daemon started by `lanes start` is running "
            f"(its pid is not in {state_dir}/{daemon.PID_FILE})"
        )
        stop = "ending that process (the `lanes daemon` one in `ps`) stops only the daemon"
    else:
        who = f"a daemon started by `lanes start` is running (pid {pid})"
        stop = f"`kill {pid}` stops only the daemon"
    return (
        f"{who}.\n"
        f"{stop}; the lanes keep running. Then {start_command} starts the agent, "
        f"or it starts at the next login."
    )


def install_agent(
    *,
    platform: str = sys.platform,
    home: Path | None = None,
    state_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    runner: Runner = subprocess.run,
    lock_wait_seconds: float = LOCK_WAIT_SECONDS,
    sleep: Sleeper = time.sleep,
) -> str:
    """Make the daemon start at login: a launchd agent on macOS, a systemd user unit on Linux.

    Writes the agent file, loads it (replacing a loaded copy), and returns what it did. The agent
    runs the `lanes` found on the current PATH, with that PATH. When a daemon that `lanes start`
    began is running, the file is written but the agent is not started, and the result says how to
    end that daemon (the lanes keep running). A `launchctl bootstrap` that fails is tried once more
    after a second (`sleep` is how it waits). Raises `InstallError` when lanes is not installed as
    a command, the platform is neither, or launchctl or systemctl refuses.
    """
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else Path(home)
    lanes_exe = shutil.which("lanes", path=environ.get("PATH"))
    if lanes_exe is None:
        raise InstallError(
            "lanes is not installed as a command, and the agent needs one. "
            "Run `uv tool install .` in the lanes folder first."
        )
    lanes_exe = os.path.abspath(lanes_exe)  # not resolved: a symlink survives a reinstall
    path_env = environ.get("PATH", "")
    extra_env = _passed_through(environ)
    # The daemon starts in `/`, so the folder it logs to and locks in must not be relative.
    chosen = paths.state_dir() if state_dir is None else state_dir
    state = Path(os.path.abspath(os.path.expanduser(chosen)))

    if platform == "darwin":
        return _install_launchd(
            lanes_exe, path_env, extra_env, home, state, runner, lock_wait_seconds, sleep
        )
    if platform.startswith("linux"):
        return _install_systemd(lanes_exe, path_env, extra_env, home, state, environ, runner)
    raise InstallError(f"install-agent supports macOS and Linux, not {platform}")


def _install_launchd(
    lanes_exe: str,
    path_env: str,
    extra_env: dict[str, str],
    home: Path,
    state_dir: Path,
    runner: Runner,
    lock_wait_seconds: float,
    sleep: Sleeper,
) -> str:
    log = state_dir / daemon.LOG_FILE
    log.parent.mkdir(parents=True, exist_ok=True)  # launchd does not create the folder
    plist_path = home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_text(launchd_plist(lanes_exe, path_env, log, extra_env), encoding="utf-8")

    domain = f"gui/{os.getuid()}"
    # Not loaded the first time, so a failure here is expected. When it was loaded, this ends the
    # old daemon (its lanes keep running) so that the new file is the one that runs.
    _run(runner, ["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"], must_succeed=False)
    if not _wait_for_the_daemon_to_end(state_dir, lock_wait_seconds):
        advice = _daemon_running_advice(state_dir, "running `lanes install-agent` again")
        return f"wrote {plist_path}\nnot loaded: {advice}\nlog: {log}"
    bootstrap = ["launchctl", "bootstrap", domain, str(plist_path)]
    if not _succeeds(runner, bootstrap):
        sleep(BOOTSTRAP_RETRY_SECONDS)
        _run(runner, bootstrap)
    return (
        f"wrote {plist_path}\n"
        f"loaded it with launchctl as {LAUNCHD_LABEL}: the daemon is running now and starts at "
        f"every login\n"
        f"log: {log}"
    )


def _install_systemd(
    lanes_exe: str,
    path_env: str,
    extra_env: dict[str, str],
    home: Path,
    state_dir: Path,
    environ: Mapping[str, str],
    runner: Runner,
) -> str:
    config_home = Path(environ.get("XDG_CONFIG_HOME") or home / ".config")
    unit_path = config_home / "systemd" / "user" / SYSTEMD_UNIT
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(systemd_unit(lanes_exe, path_env, extra_env), encoding="utf-8")

    _run(runner, ["systemctl", "--user", "daemon-reload"])
    if daemon.lock_held(state_dir):
        if _succeeds(runner, ["systemctl", "--user", "is-active", "--quiet", SYSTEMD_UNIT]):
            # The lock is the unit's own daemon (an earlier install). Restarting it loads the new
            # unit file; SIGTERM ends only the daemon and KillMode=process spares the tmux server,
            # so the lanes keep running and the new daemon re-attaches to them.
            _run(runner, ["systemctl", "--user", "enable", SYSTEMD_UNIT])
            _run(runner, ["systemctl", "--user", "restart", SYSTEMD_UNIT])
            return (
                f"wrote {unit_path}\n"
                f"enabled and restarted {SYSTEMD_UNIT} with systemctl --user: the daemon ended and "
                f"a new one took over, and the lanes keep running; it starts at every login\n"
                f"log: journalctl --user -u {SYSTEMD_UNIT}"
            )
        _run(runner, ["systemctl", "--user", "enable", SYSTEMD_UNIT])
        advice = _daemon_running_advice(state_dir, f"`systemctl --user start {SYSTEMD_UNIT}`")
        return (
            f"wrote {unit_path}\n"
            f"enabled {SYSTEMD_UNIT} with systemctl --user but did not start it: {advice}\n"
            f"log: journalctl --user -u {SYSTEMD_UNIT}"
        )
    _run(runner, ["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT])
    return (
        f"wrote {unit_path}\n"
        f"enabled and started {SYSTEMD_UNIT} with systemctl --user: the daemon is running now "
        f"and starts at every login\n"
        f"log: journalctl --user -u {SYSTEMD_UNIT}"
    )
