"""The config file: TOML in, validated frozen dataclasses out."""

from __future__ import annotations

import datetime
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

RESERVED_ID = "manager"
_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]*")  # used with fullmatch, so a trailing newline is no match
_CLOCK_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")

DEFAULT_CLAUDE = "claude"
DEFAULT_JUDGE_MODEL = "haiku"
DEFAULT_POLL_INTERVAL_SECONDS = 300
DEFAULT_CLEAR_DELAY_SECONDS = 120
DEFAULT_LIMIT_RETRY_SECONDS = 3600
DEFAULT_START_TIMEOUT_SECONDS = 90
DEFAULT_MANAGER_NAME = "session manager"
DEFAULT_MANAGER_CWD = None  # unset: the manager runs in lanes' own folder, `<state dir>/manager`
DEFAULT_CLEAR_AT = "04:00"
DEFAULT_IDLE_MINUTES = 30


class ConfigError(Exception):
    """The config file is missing, unreadable or invalid. The message says what and where."""


@dataclass(frozen=True)
class Lane:
    id: str
    name: str
    project_id: str
    cwd: Path
    command: str
    done_pattern: re.Pattern | None = None
    wake_after: tuple[str, ...] = ()
    wake_on_commits: bool = True
    clear_delay_seconds: int = DEFAULT_CLEAR_DELAY_SECONDS
    limit_retry_seconds: int = DEFAULT_LIMIT_RETRY_SECONDS
    start_timeout_seconds: int = DEFAULT_START_TIMEOUT_SECONDS
    protocol: bool = True
    claude_args: tuple[str, ...] = ()
    retry_api_errors: bool = True  # type `try again` after an API error, with backoff


@dataclass(frozen=True)
class Project:
    id: str
    path: Path
    branch: str | None
    lanes: tuple[Lane, ...]


@dataclass(frozen=True)
class Manager:
    name: str
    cwd: Path | None  # None: lanes' own folder, `<state dir>/manager`, which the daemon creates
    clear_at: datetime.time
    idle_minutes: int
    claude_args: tuple[str, ...]
    retry_api_errors: bool = True  # follows [defaults]; it has no key of its own


@dataclass(frozen=True)
class Config:
    projects: tuple[Project, ...]
    manager: Manager
    claude: str
    keep_awake: bool
    remote_control: bool
    poll_interval_seconds: int
    judge: bool = True  # a model judges how each run ended; the LANES: markers are the fallback
    judge_model: str = DEFAULT_JUDGE_MODEL

    def lanes(self) -> list[Lane]:
        return [lane for project in self.projects for lane in project.lanes]

    def lane(self, id: str) -> Lane:
        for lane in self.lanes():
            if lane.id == id:
                return lane
        raise KeyError(id)

    def project(self, id: str) -> Project:
        for project in self.projects:
            if project.id == id:
                return project
        raise KeyError(id)


# --- reading values out of tables, with errors that say where ---------------

_REQUIRED = object()


def _check_keys(table: dict, allowed: set[str], where: str) -> None:
    for key in table:
        if key not in allowed:
            raise ConfigError(f"unknown key {key!r} in {where}")


def _string(table: dict, key: str, where: str, default=_REQUIRED) -> str:
    if key not in table:
        if default is _REQUIRED:
            raise ConfigError(f"{where}: missing required key {key!r}")
        return default
    value = table[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: {key!r} must be a non-empty string")
    return value


def _bool(table: dict, key: str, where: str, default: bool) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: {key!r} must be true or false")
    return value


def _int(table: dict, key: str, where: str, default: int, minimum: int) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{where}: {key!r} must be an integer of at least {minimum}")
    return value


def _strings(table: dict, key: str, where: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = table.get(key, default)
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ConfigError(f"{where}: {key!r} must be a list of strings")
    if not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{where}: {key!r} must be a list of strings")
    return tuple(value)


def _table(raw: dict, key: str, where: str) -> dict:
    value = raw.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be a table")
    return value


def _tables(raw: dict, key: str, where: str, example: str) -> list[dict]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ConfigError(f"{where} must be an array of tables, written {example}")
    return value


def _expand(path: str, where: str, base: Path) -> Path:
    """`path` with `~` expanded; a relative one is taken from `base`, the config file's folder.

    The daemon runs in `/` under launchd and systemd, so a path left relative to the process
    would mean one folder to `lanes check-config` and another to the daemon.
    """
    try:
        expanded = Path(path).expanduser()
    except RuntimeError as exc:
        raise ConfigError(f"{where}: cannot expand {path!r}: {exc}") from exc
    if expanded.is_absolute():
        return expanded
    return Path(os.path.normpath(base / expanded))


# --- sections ------------------------------------------------------------------


@dataclass(frozen=True)
class _Defaults:
    claude: str
    claude_args: tuple[str, ...]
    keep_awake: bool
    remote_control: bool
    poll_interval_seconds: int
    clear_delay_seconds: int
    limit_retry_seconds: int
    start_timeout_seconds: int
    protocol: bool
    judge: bool
    judge_model: str
    retry_api_errors: bool


_DEFAULTS_KEYS = set(_Defaults.__dataclass_fields__)
_MANAGER_KEYS = {"name", "cwd", "clear_at", "idle_minutes", "claude_args"}
_PROJECT_KEYS = {"id", "path", "branch", "lane"}
_LANE_KEYS = {
    "id", "name", "command", "done_pattern", "wake_after", "wake_on_commits",
    "clear_delay_seconds", "limit_retry_seconds", "start_timeout_seconds",
    "protocol", "claude_args", "retry_api_errors",
}
_TOP_KEYS = {"defaults", "manager", "project"}


def _parse_defaults(raw: dict) -> _Defaults:
    table = _table(raw, "defaults", "[defaults]")
    where = "[defaults]"
    _check_keys(table, _DEFAULTS_KEYS, where)
    return _Defaults(
        claude=_string(table, "claude", where, DEFAULT_CLAUDE),
        claude_args=_strings(table, "claude_args", where, ()),
        keep_awake=_bool(table, "keep_awake", where, False),
        remote_control=_bool(table, "remote_control", where, True),
        poll_interval_seconds=_int(
            table, "poll_interval_seconds", where, DEFAULT_POLL_INTERVAL_SECONDS, 1
        ),
        clear_delay_seconds=_int(
            table, "clear_delay_seconds", where, DEFAULT_CLEAR_DELAY_SECONDS, 0
        ),
        limit_retry_seconds=_int(
            table, "limit_retry_seconds", where, DEFAULT_LIMIT_RETRY_SECONDS, 1
        ),
        start_timeout_seconds=_int(
            table, "start_timeout_seconds", where, DEFAULT_START_TIMEOUT_SECONDS, 1
        ),
        protocol=_bool(table, "protocol", where, True),
        judge=_bool(table, "judge", where, True),
        judge_model=_string(table, "judge_model", where, DEFAULT_JUDGE_MODEL),
        retry_api_errors=_bool(table, "retry_api_errors", where, True),
    )


def _parse_manager(raw: dict, defaults: _Defaults, base: Path) -> Manager:
    table = _table(raw, "manager", "[manager]")
    where = "[manager]"
    _check_keys(table, _MANAGER_KEYS, where)
    clear_at = _string(table, "clear_at", where, DEFAULT_CLEAR_AT)
    clock = _CLOCK_RE.fullmatch(clear_at)
    if clock is None:
        raise ConfigError(f"{where}: 'clear_at' must be a time of day written HH:MM, got {clear_at!r}")
    cwd = None
    if "cwd" in table:
        cwd = _expand(_string(table, "cwd", where), where, base)
        if not cwd.is_dir():
            raise ConfigError(f"{where} cwd {str(cwd)!r} does not exist or is not a directory")
    return Manager(
        name=_string(table, "name", where, DEFAULT_MANAGER_NAME),
        cwd=cwd,
        clear_at=datetime.time(int(clock[1]), int(clock[2])),
        idle_minutes=_int(table, "idle_minutes", where, DEFAULT_IDLE_MINUTES, 0),
        claude_args=_strings(table, "claude_args", where, defaults.claude_args),
        retry_api_errors=defaults.retry_api_errors,
    )


def _claim_id(owners: dict[str, str], id: str, owner: str) -> None:
    """Project ids, lane ids and the reserved `manager` share one namespace."""
    if _ID_RE.fullmatch(id) is None:
        raise ConfigError(f"{owner}: id {id!r} must match ^[a-z0-9][a-z0-9-]*$")
    if id == RESERVED_ID:
        raise ConfigError(f"{owner}: id {id!r} is reserved for the session manager")
    if id in owners:
        raise ConfigError(f"duplicate id {id!r}: used by {owners[id]} and again by {owner}")
    owners[id] = owner


def _parse_lane(
    table: dict,
    project_id: str,
    project_path: Path,
    index: int,
    defaults: _Defaults,
    owners: dict[str, str],
) -> Lane:
    raw_id = table.get("id")
    where = f"lane {raw_id!r} (project {project_id!r})" if isinstance(raw_id, str) else (
        f"lane #{index + 1} of project {project_id!r}"
    )
    _check_keys(table, _LANE_KEYS, where)
    lane_id = _string(table, "id", where)
    _claim_id(owners, lane_id, where)

    command = _string(table, "command", where)
    if "\n" in command or "\r" in command:
        raise ConfigError(f"{where}: 'command' must be a single line")

    done_pattern = None
    if "done_pattern" in table:
        source = _string(table, "done_pattern", where)
        try:
            done_pattern = re.compile(source, re.MULTILINE)
        except re.error as exc:
            raise ConfigError(f"{where}: 'done_pattern' is not a valid regular expression: {exc}") from exc

    return Lane(
        id=lane_id,
        name=_string(table, "name", where, lane_id),
        project_id=project_id,
        cwd=project_path,
        command=command,
        done_pattern=done_pattern,
        wake_after=_strings(table, "wake_after", where, ()),
        wake_on_commits=_bool(table, "wake_on_commits", where, True),
        clear_delay_seconds=_int(
            table, "clear_delay_seconds", where, defaults.clear_delay_seconds, 0
        ),
        limit_retry_seconds=_int(
            table, "limit_retry_seconds", where, defaults.limit_retry_seconds, 1
        ),
        start_timeout_seconds=_int(
            table, "start_timeout_seconds", where, defaults.start_timeout_seconds, 1
        ),
        protocol=_bool(table, "protocol", where, defaults.protocol),
        claude_args=_strings(table, "claude_args", where, defaults.claude_args),
        retry_api_errors=_bool(table, "retry_api_errors", where, defaults.retry_api_errors),
    )


def _parse_project(
    table: dict, index: int, defaults: _Defaults, owners: dict[str, str], base: Path
) -> Project:
    raw_id = table.get("id")
    where = f"project {raw_id!r}" if isinstance(raw_id, str) else f"project #{index + 1}"
    _check_keys(table, _PROJECT_KEYS, where)
    project_id = _string(table, "id", where)
    _claim_id(owners, project_id, where)

    path = _expand(_string(table, "path", where), where, base)
    if not path.is_dir():
        raise ConfigError(f"{where}: path {str(path)!r} does not exist or is not a directory")

    branch = _string(table, "branch", where, None)
    lane_tables = _tables(table, "lane", f"{where}: 'lane'", "[[project.lane]]")
    lanes = tuple(
        _parse_lane(lane_table, project_id, path, i, defaults, owners)
        for i, lane_table in enumerate(lane_tables)
    )
    return Project(id=project_id, path=path, branch=branch, lanes=lanes)


def load_config(path: Path) -> Config:
    """Read and validate the config file. Raises `ConfigError`, never anything else."""
    path = Path(path)
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from exc
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from exc

    _check_keys(raw, _TOP_KEYS, "the top level of the config")
    base = Path(os.path.abspath(path)).parent  # not resolved: a symlinked config reads as it is seen
    defaults = _parse_defaults(raw)
    manager = _parse_manager(raw, defaults, base)

    owners: dict[str, str] = {}
    project_tables = _tables(raw, "project", "'project'", "[[project]]")
    projects = tuple(
        _parse_project(table, i, defaults, owners, base)
        for i, table in enumerate(project_tables)
    )

    lane_ids = {lane.id for project in projects for lane in project.lanes}
    for project in projects:
        for lane in project.lanes:
            for target in lane.wake_after:
                if target not in lane_ids:
                    raise ConfigError(
                        f"lane {lane.id!r} (project {project.id!r}): "
                        f"'wake_after' names {target!r}, which is not a configured lane"
                    )

    return Config(
        projects=projects,
        manager=manager,
        claude=defaults.claude,
        keep_awake=defaults.keep_awake,
        remote_control=defaults.remote_control,
        poll_interval_seconds=defaults.poll_interval_seconds,
        judge=defaults.judge,
        judge_model=defaults.judge_model,
    )


EXAMPLE_CONFIG = r"""# lanes configuration. Copy to ~/.config/lanes/config.toml (or set LANES_CONFIG).
# Run `lanes check-config` after editing, then `lanes reload` to apply it.

[defaults]
# The claude executable.
claude = "claude"
# Extra arguments for every claude session (lanes and manager). Lanes run unattended, and a
# permission prompt stops a lane until you answer it. To let runs go on without asking, scope
# what is allowed, for example:
#   claude_args = ["--allowedTools", "Bash(git *)", "Edit"]
# or skip every permission prompt, which lets every session run anything without asking, so
# use it only on code you trust:
#   claude_args = ["--dangerously-skip-permissions"]
claude_args = []
# Off: lanes leaves sleep to you (Amphetamine, power settings). On: the daemon keeps the machine
# awake while lanes are active (caffeinate on macOS, systemd-inhibit on Linux).
keep_awake = false
# Start each session with Remote Control, so it shows up in the Claude app under the lane's name.
remote_control = true
# How often, in seconds, lanes checks each project's branch for new commits. A lane is woken
# at most once per interval.
poll_interval_seconds = 300
# Seconds between a finished run and the /clear that starts the next one. A new turn in the
# lane during this delay (you typed something) cancels the clear.
clear_delay_seconds = 120
# Seconds to wait before typing `continue` into a lane that hit a usage limit. lanes does not read
# the reset time. If Claude Code resumes the turn by itself first, the wait is cancelled.
limit_retry_seconds = 3600
# Seconds to wait for a new session (or a /clear) to report in before you get one notification
# that it is late, for example at a folder-trust prompt. The lane stays STARTING and starts its
# run once the session reports in.
start_timeout_seconds = 90
# Append the "LANES: DONE" protocol note to each command, so the run says how it ended.
protocol = true
# A Haiku model judges how each run ended; the LANES: markers are hints and the fallback.
# Costs one short Haiku call per stop.
judge = true
# The model that judges: any name or alias `claude --model` accepts.
judge_model = "haiku"
# When a session stops on an API error (the connection dropped, the response stopped arriving),
# type `try again` into it by itself, after a wait that grows from 1 to 30 minutes. false: such a
# lane waits for you, as it does for a login or billing error. The manager follows this setting.
retry_api_errors = true

[manager]
# The session you talk to from the Claude app to check on lanes (pause, resume, status).
name = "session manager"
# Directory the manager session starts in. Leave it unset to use lanes' own folder (a folder
# called "manager" in lanes' state folder). Claude Code never keeps its trust answer for your
# home folder, so a manager started there would stop at the trust prompt at every start. In
# lanes' own folder you answer it once: run `lanes attach manager` and accept it.
# "~" is expanded, and a relative path is taken from this file's folder. It must exist.
# cwd = "~/code"
# Time of day (HH:MM, local) for the nightly /clear of the manager, when it is idle.
clear_at = "04:00"
# Minutes the manager must have been idle before that /clear.
idle_minutes = 30
# claude_args = []   # Optional. Inherits [defaults] claude_args when left out.

[[project]]
# Short id: lowercase letters, digits and dashes. Lane ids, project ids and "manager" share
# one namespace, and "manager" is reserved.
id = "app"
# The project directory. "~" is expanded, and a relative path is taken from this file's folder.
# It must exist.
path = "~/code/my-app"
# branch = "main"   # Optional. The branch whose new commits wake idle lanes. Default: HEAD.

  [[project.lane]]
  # Unique lane id (same pattern as the project id).
  id = "app-planner"
  # Name shown in the Claude app and in `lanes status`. Defaults to the id.
  name = "app planner"
  # The one-line command typed into the session at the start of every run.
  command = "/spec-and-plan the next plan"
  # The next plan waits for you or for `lanes poke`, never for new commits.
  wake_on_commits = false

  [[project.lane]]
  id = "app-implementer"
  name = "app implementer"
  command = "/implement-and-ship the next plan"
  # Extra DONE signal: a regular expression matched against each line of the run's final message.
  done_pattern = '^Queue: started with \d+ open'
  # Wake this lane when one of these lanes finishes a run (ids of any project's lanes).
  wake_after = ["app-planner"]
  # Per-lane overrides of [defaults] are allowed for: clear_delay_seconds, limit_retry_seconds,
  # start_timeout_seconds, protocol, claude_args and retry_api_errors.

[[project]]
id = "site"
path = "~/code/my-site"

  [[project.lane]]
  id = "site-implementer"
  name = "site implementer"
  command = "/implement-and-ship the next plan"
  done_pattern = '^Queue: started with \d+ open'
  # wake_on_commits = true   # Default: new commits on the project's branch wake an idle lane.
"""
