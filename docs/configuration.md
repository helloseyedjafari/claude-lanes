# Configuration

The config file is `$LANES_CONFIG`, else `$XDG_CONFIG_HOME/lanes/config.toml`, else `~/.config/lanes/config.toml`. `lanes init` writes a commented example (`--force` overwrites an existing file). Unknown keys are errors, so a typo is caught by `lanes check-config` instead of being ignored.

A minimal config, with one project and two lanes, is in the [Quick start](../README.md#quick-start).

## Unattended runs and permission prompts

Lanes run unattended, so a permission prompt stops one: it stays `RUNNING` with the note `asking: …` until you answer it in the session. The example config therefore ships `claude_args = []` and leaves the choice to you. To let runs go on without asking, scope what is allowed, for example `claude_args = ["--allowedTools", "Bash(git *)", "Edit"]`, or skip every prompt with `claude_args = ["--dangerously-skip-permissions"]`. The second lets every session, the manager included, run anything without asking, so use it only on code you trust. (Give `[manager]` its own `claude_args` to treat the manager differently.)

## Reloading the config

`lanes reload` (or `kill -HUP` on the daemon) re-reads the file while lanes is running. A new lane starts at once, a removed lane stops after its current run, and an invalid file is refused with the old config left in force. A running session keeps what it was started with. These settings reach a session only when it starts, so after a reload they apply from that lane's next launch (`lanes restart` for a crashed or stopped lane, otherwise `lanes stop` and `lanes start`): `claude`, `claude_args`, `remote_control`, `protocol`, `done_pattern`, `judge`, `judge_model`, and the lane's `name`. (The note that `protocol` appends to a command follows a reloaded value from the next run; the Stop hook's side of it changes at launch.) The manager's `name`, `cwd` and `claude_args` apply when the manager session next starts. Everything else is read as it is needed.

## `[defaults]`

| Key | Default | Meaning |
|---|---|---|
| `claude` | `"claude"` | The executable. It is split like a shell command, so a wrapper and its script work, and a path with spaces must be quoted inside the string: `claude = "'/opt/my tools/claude'"`. |
| `claude_args` | `[]` | Extra arguments for every session, the manager included. A lane or the manager can set its own. |
| `keep_awake` | `false` | Keep the machine awake while lanes need it. Off by default: lanes leaves sleep to you. See [Keeping the machine awake](usage.md#keeping-the-machine-awake). |
| `remote_control` | `true` | Start each session with `--remote-control <name>`, so it appears in the Claude app under its name. Sessions also get `--name <name>`. |
| `poll_interval_seconds` | `300` | How often lanes checks each project's branch for new commits. A lane is woken at most once per interval. |
| `clear_delay_seconds` | `120` | Seconds between a finished run and the `/clear` that starts the next one. A new turn in the lane during this delay (you typed into it) cancels the clear. |
| `limit_retry_seconds` | `3600` | After a usage limit, how long to wait before typing `continue`. lanes does not read the reset time. If Claude Code resumes the turn itself first, the wait is cancelled. |
| `start_timeout_seconds` | `90` | How long a new session or a `/clear` has to report in before lanes sends you one notification that it is late, for example at a folder-trust prompt. The lane stays `STARTING`, and its run starts as soon as the session reports in. |
| `protocol` | `true` | Append the protocol note to each command, and have the Stop hook make a run say how it ended when it did not. See [Protocol](how-it-works.md#protocol). |
| `judge` | `true` | A Haiku model judges how each run ended; the `LANES:` markers are hints and the fallback. Costs one short Haiku call per stop. See [Protocol](how-it-works.md#protocol). |
| `judge_model` | `"haiku"` | The model that judges: any name or alias `claude --model` accepts. |
| `retry_api_errors` | `true` | When a session stops on a transient API error (the response stopped arriving, the connection dropped), type `try again` into it by itself, with backoff. The manager follows this value. See [When a session stops on an API error](how-it-works.md#when-a-session-stops-on-an-api-error). |

## `[manager]`

| Key | Default | Meaning |
|---|---|---|
| `name` | `"session manager"` | The manager session's name in the Claude app. Its tmux session is always called `manager`. |
| `cwd` | unset | The directory it starts in. Unset, it runs in lanes' own folder, `manager` inside the state directory, which you trust once with `lanes attach manager` (Claude Code never keeps trust for your home folder). `~` is expanded and a relative path is taken from the config file's folder. When set, it must exist (`lanes check-config` says if it does not, and prints the folder the manager will run in). |
| `clear_at` | `"04:00"` | Local time of day, `HH:MM`, after which an idle manager is sent `/clear`, once a day. A manager that has stopped on an API error 3 times in a row gets it too (see [When a session stops on an API error](how-it-works.md#when-a-session-stops-on-an-api-error)). |
| `idle_minutes` | `30` | How long the manager must have been idle before that `/clear`. A failing manager does not wait for it. |
| `claude_args` | `[defaults]` value | Extra arguments for the manager only. |

## `[[project]]`

| Key | Default | Meaning |
|---|---|---|
| `id` | required | Lowercase letters, digits and dashes. Project ids, lane ids and the reserved id `manager` share one namespace. |
| `path` | required | The project directory. `~` is expanded and a relative path is taken from the config file's folder. It must exist. Every lane of the project starts in it. |
| `branch` | `HEAD` | The branch whose new commits wake idle lanes. |
| `lane` | none | The project's `[[project.lane]]` tables. Write each one directly under its project: a `[[project.lane]]` block always belongs to the last `[[project]]` above it. |

## `[[project.lane]]`

| Key | Default | Meaning |
|---|---|---|
| `id` | required | Same pattern as a project id. |
| `name` | the `id` | The name in the Claude app, in `lanes status --json` and in notifications. The `lanes status` table shows ids. |
| `command` | required | The one line typed into the session at the start of every run. |
| `done_pattern` | none | A regular expression (Python `re`) matched against the run's final message, where `^` and `$` match at any line. A match means the run is done, unless the last line carries a marker saying otherwise. |
| `wake_after` | `[]` | Ids of lanes, in any project. When one of them finishes a run, this lane wakes if it has nothing to do. |
| `wake_on_commits` | `true` | Whether new commits on the project's branch wake this lane when it has nothing to do. |
| `clear_delay_seconds`, `limit_retry_seconds`, `start_timeout_seconds`, `protocol`, `claude_args`, `retry_api_errors` | the `[defaults]` value | Per-lane overrides. |

The other `[defaults]` keys (`claude`, `keep_awake`, `remote_control`, `poll_interval_seconds`, `judge`, `judge_model`) apply to everything and cannot be overridden per lane. `judge` and `judge_model` are fixed in a session's environment when it starts.
