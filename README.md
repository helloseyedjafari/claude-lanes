# claude-lanes

Keeps Claude Code sessions running one command after another, and lets you drive them from your phone.

An unofficial community tool, not affiliated with or endorsed by Anthropic. The command is `lanes`.

## What it does

- **Lanes.** A lane is one long-lived, interactive Claude Code session that runs the same command over and over, for example `/implement-and-ship the next plan`. When a run finishes, lanes saves its final message, types `/clear` so the next run starts with a fresh context, and types the command again. When a run stops to ask you something, lanes leaves it alone until you answer.
- **No model in the loop while it waits.** lanes is a plain Python program (standard library only). Waiting costs no tokens. A short Haiku call at the end of each run says how it ended (see [Protocol](docs/how-it-works.md#protocol)), and `judge = false` turns it off.
- **Every lane is a normal tmux session.** You can watch it with `lanes attach`, and with `remote_control = true` it shows up in the Claude app under the lane's name, so you answer its questions from your phone.
- **A session manager for the phone.** One more Claude Code session is the chat front end. You ask it for status, tell it to pause a project, or steer a lane to a specific plan. See [From your phone](docs/phone.md).
- **It takes over sessions you already have open.** If one of your own Claude sessions is open in a lane's repo, `lanes start` asks whether to take it over (the same conversation carries on in the lane), start the lane next to it, or wait until you close it. See [Sessions you already have open](docs/usage.md#sessions-you-already-have-open).
- **A live overview.** `lanes status` shows every lane and the manager at a glance, and [Raycast](docs/raycast.md) shows the same as a live list.

```text
$ lanes status
3 lanes: 2 running, 1 nothing to do · manager idle
LANE              STATE          FOR  CONTEXT  ACTIVITY  NOTE
app-planner       RUNNING        6m   27%      1m ago
app-implementer   RUNNING        52m  58%      30s ago   asking: Run the migration against the staging database?
shop-implementer  NOTHING_TO_DO  2h   12%      -         no plan left to implement
manager           IDLE           5h   8%       -
daemon: running (pid 41207)
```

## Requirements

- macOS or Linux.
- Python 3.11 or newer, and [uv](https://docs.astral.sh/uv/) to install lanes. There are no other Python dependencies.
- tmux 3.0 or newer.
- Claude Code 2.1.326 or newer, logged in with a claude.ai account (Remote Control needs it, or set `remote_control = false`). Tested on 2.1.339.
- git, for waking lanes when new commits land.

## Install

```sh
uv tool install git+https://github.com/helloseyedjafari/claude-lanes   # puts the `lanes` command on your PATH
lanes init             # writes a commented example config
$EDITOR ~/.config/lanes/config.toml
lanes check-config     # reports every mistake, with where it is
lanes install-skill    # copies the manager skill to ~/.claude/skills/lanes
```

To upgrade, run `uv tool install --force git+https://github.com/helloseyedjafari/claude-lanes`, then `lanes install-skill` again (and `lanes install-raycast`, if you use Raycast): they are copies.

## Quick start

A config with one project and two lanes: a planner, and an implementer that wakes when the planner finishes a run.

```toml
[defaults]
claude_args = []          # permission prompts: see docs/configuration.md

[manager]
# cwd = "~/code"          # unset: the manager runs in lanes' own folder

[[project]]
id = "app"
path = "~/code/my-app"

  [[project.lane]]
  id = "app-planner"
  name = "app planner"
  command = "/spec-and-plan the next plan"
  wake_on_commits = false

  [[project.lane]]
  id = "app-implementer"
  name = "app implementer"
  command = "/implement-and-ship the next plan"
  done_pattern = '^Queue: started with \d+ open'
  wake_after = ["app-planner"]
```

```sh
lanes start               # starts the daemon, the manager and every lane
lanes status              # who is doing what
lanes attach app-planner  # watch a lane in tmux; detach with your tmux prefix, then d
```

The first run in each project folder stops at Claude Code's folder-trust prompt: run `lanes attach <lane>`, accept it and detach (see [Limits](docs/how-it-works.md#limits)). Lanes run unattended, so a permission prompt also stops a lane until you answer it in the session; [Configuration](docs/configuration.md#unattended-runs-and-permission-prompts) says how to let runs go on without asking.

## Everyday commands

| Command | What it does |
|---|---|
| `lanes start` | Start the daemon, the manager and every lane that is not paused or crashed. |
| `lanes status` | Every lane and the manager: state, how long, context, activity and a note. |
| `lanes attach [<lane-or-manager>]` | Watch a session in tmux. Without a name, pick one from a list (↑/↓ and Enter). |
| `lanes pause <lane-or-project>` | Pause after the current run. |
| `lanes resume <lane-or-project>` | Start a paused lane's next run. |
| `lanes next <lane> <command…>` | Queue a one-off command for the lane's next run, in place of its usual one. |
| `lanes stop` | Stop every lane after its current run, then end the manager and the daemon. |

The full list, with every flag, is in [Usage](docs/usage.md#commands).

## Documentation

- [Configuration](docs/configuration.md): the config file, and every key with its default.
- [Usage](docs/usage.md): running it, every command, `lanes status`, sessions you already have open, reports, starting at login, keeping the machine awake.
- [From your phone](docs/phone.md): the session manager, its notifications, and answering a lane's question.
- [Raycast](docs/raycast.md): the script commands, and the Lanes extension, a live list of your lanes.
- [How it works](docs/how-it-works.md): why not Claude Code background sessions, the protocol, the states, API-error retries, where things live, and limits.

## Development

```sh
uv run --with pytest pytest
```

The tests start real tmux sessions on throwaway sockets, so tmux has to be installed. A fake `claude` stands in for Claude Code. To run lanes from a clone instead of from GitHub, `uv tool install .` installs that checkout.

## Licence

MIT. See [LICENSE](LICENSE).
