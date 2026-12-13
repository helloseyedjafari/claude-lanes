# Usage

## Running it

```sh
lanes start
```

`lanes start` starts the daemon in the background, which starts the manager session and every lane that is not paused or crashed, then prints `lanes status`. If the daemon is already running it starts the lanes that are stopped. The daemon's log is `daemon.log` in the state directory.

If one of your own Claude sessions is open in a lane's repo, `lanes start` asks what to do about it first. See [Sessions you already have open](#sessions-you-already-have-open).

The first run in each project folder, and the manager's own folder, stops at Claude Code's folder-trust prompt, see [Limits](how-it-works.md#limits).

## Commands

| Command | What it does |
|---|---|
| `lanes init [--force]` | Write an example config. |
| `lanes check-config` | Check the config and list its projects and lanes, and the folder the manager runs in. |
| `lanes start [--outside take-over\|alongside\|wait] [--dialog]` | Start the daemon, or the stopped lanes of a running one. During a `lanes stop` it calls the stop off: lanes still finishing a run carry on, and stopped lanes start. If you have your own Claude session open in a lane's repo it asks what to do about it; the flags answer that question. See [Sessions you already have open](#sessions-you-already-have-open). |
| `lanes stop [--now]` | Stop every lane after its current run (a lane waiting on a question waits for its answer), then end the manager and the daemon. The manager gets up to four minutes after the last lane has settled (or after lanes last typed to it) to be told about it and push it to your phone. `--now` kills the sessions at once, waits for nothing and loses unfinished runs; it also hurries a stop already in progress. While a stop is in progress `lanes resume` and `lanes restart` are refused. |
| `lanes status [--json]` | A summary line, then every lane and the manager: state, how long, how full the session's context is, when it last did anything, and a note. `--json` is for programs. See [`lanes status`](#lanes-status) below. |
| `lanes pause <lane-or-project>` | Pause after the current run. A lane that is between runs pauses at once. |
| `lanes resume <lane-or-project>` | Start a paused lane's next run, or cancel a pause that has not taken effect yet. A paused lane with a turn running in its session (you typed into it) is refused until the turn ends. |
| `lanes poke <lane>` | Start a new run in a lane that has nothing to do. |
| `lanes next <lane> <command…>` | Queue a one-off command for the lane's next run, in place of its usual one. It never interrupts the current run, and a lane that has nothing to do starts it now. |
| `lanes drop <lane> [--yes]` | End the run a lane is waiting on, unanswered. Without `--yes` it only explains what would happen. See below. |
| `lanes restart <lane>` | Start a crashed or stopped lane again. |
| `lanes reload` | Re-read the config. |
| `lanes reports <lane> [--last \| --list]` | Print the lane's newest saved report, or list the report files, newest first. |
| `lanes attach [<lane-or-manager>]` | Watch a session in tmux. Without a name, pick one from a list (↑/↓ and Enter). |
| `lanes install-skill` | Install the manager skill. |
| `lanes install-agent` | Start the daemon at login. |
| `lanes install-raycast [--dir DIR]` | Write the Raycast script commands. See [Raycast](raycast.md#script-commands). |

`pause` and `resume` take a lane or a project (every lane of it). `poke`, `next`, `drop` and `restart` take a lane id only: a project id is refused, and the reply lists the project's lanes.

`lanes drop` saves the run's last message as a `DROPPED` report, clears the lane and starts its next run. It works on a lane that is `WAITING_ON_YOU`, `LIMITED` or `RETRYING`. lanes touches no worktree or branch, so the dropped run may have left one behind, and the next run of "the next plan" may pick the same plan up again.

### `lanes status`

`lanes status` prints a summary line (`3 lanes: 2 running, 1 waiting on you · manager idle`), then every lane and the manager: state, how long (`FOR`), how full the session's context is (`CONTEXT`), when it last did anything (`ACTIVITY`: `2m ago`, or `⚠ quiet 18m` for a running lane with no change to its transcript or its subagents' for 15 minutes or more), and a note. The last line says whether the daemon is running. It only reads files, so it works with the daemon stopped.

A running lane's `asking: …` note, which lanes writes on a permission question, is shown only while Claude Code says the session is waiting: once you have answered it, the note is empty. A long note is cut with `...`; the whole of it is in `lanes status --json`.

`--json` is for programs: it has each lane's `name` as well as its id, `since` is epoch seconds, or null when unknown, and each lane and the manager also have `context` (percent, or null), `last_activity` (epoch seconds, or null), `activity` (`ACTIVE`, `QUIET`, `UNREAD` for a running lane whose transcript cannot be found, or `NOT_RUNNING`; the manager is always `NOT_RUNNING`) and `doing` (what Claude Code says the session is doing, or an empty string). `context` and `doing` are only given for a session that is open now (Claude Code's record for it exists and its process is alive), so a stopped or crashed lane shows neither.

## Sessions you already have open

If you run Claude sessions by hand in the same repos as your lanes, a lane started next to one would put two agents in one working tree. So `lanes start` looks first. For each lane it is about to start, it checks whether one of your own Claude sessions is open in that lane's repo, and if so it asks what to do. It finds your sessions through the records Claude Code keeps for them (in `$CLAUDE_CONFIG_DIR/sessions`, or `~/.claude/sessions`). It never offers one of lanes' own sessions, or one that another lane already holds. The daemon looks in the same folder, so `lanes install-agent` and `lanes install-raycast` pass `CLAUDE_CONFIG_DIR` on if it is set in your shell.

Background sessions (the ones `claude agents` lists, with `"kind": "bg"` in their record) count like any other, and the question says `background session`. A background session's own name is usually one Claude Code made up (`clear-conversation`); when it has one, lanes uses the conversation's custom title instead. A session whose conversation holds no prompt of yours (you cleared it, or typed nothing yet) is left out: it is not asked about, not listed, and does not stand between a lane and the one session that has the work.

A session counts when its folder is the project's folder: a subfolder or another worktree does not. It belongs to the lane whose name or id is the session's name (case and spacing do not matter). When a project has one lane and one session left over, they belong together. Any other session in the repo is listed as `also open in <repo>: "<name>"; lanes leaves it alone`, and nothing else happens to it.

For each pair you choose:

- **Take it over** (`take-over`, the default). The lane is `OUTSIDE`, with the note `taking over "<name>" when its turn ends (<what it is doing>)`. As soon as your session's turn has ended (it is idle), lanes ends it with SIGTERM, which Claude Code handles cleanly (a background session is ended with `claude stop <job id>` instead, using the `claude` command from the config), and notifies you. Then it starts the lane with `claude --resume <session id>`, so the same conversation carries on in the lane (`lanes attach <lane>` to watch). How that conversation last ended decides what happens next, as for any run: finished is `DONE`, a question for you is `WAITING_ON_YOU`, an API error is `RETRYING`, a usage limit is `LIMITED`. A conversation that ended on a question, whose last turn lanes cannot read, or whose last prompt got no answer is `WAITING_ON_YOU`, and you get a push. A session that is working, or asking you something, is not idle yet, so lanes waits. If it is still open 30 seconds later you get one notice to close it yourself (for a background session, with the `claude stop` command to use), and lanes keeps waiting. If you close it yourself first, lanes takes it over the same way. If the conversation holds no prompt of yours (you cleared the session and typed nothing, so there is nothing in it but the `/clear`), there is no conversation to carry on, and the lane starts fresh with its own command. If the conversation is open in another Claude session too (you reopened it with `claude -c`), lanes waits for that one to close as well, and never resumes a conversation that is open somewhere else.
- **Start new** (`alongside`). The lane starts now, next to your session. Two agents work in one repo.
- **Wait for me** (`wait`). The lane is `OUTSIDE`, with the note `waiting for you to close "<name>" (<what it is doing>)`. When you have closed your session, the lane starts as usual, with a new conversation.

How you are asked:

- **In the terminal**, one question per lane: `Take it over [t], start new alongside [n], or wait for me [w]? [T/n/w]`. Enter takes it over. Anything else asks again, and the end of input (Ctrl-D) waits.
- **`lanes start --dialog`** shows a macOS dialog per lane, with the buttons Wait for me, Start new and Take it over (the default). It uses `osascript`, so it works on macOS only. It gives up after 10 minutes, which means wait, and so does a dialog that cannot be shown; the output says so. The Raycast command Lanes Start runs `lanes start --dialog`.
- **`lanes start --outside take-over|alongside|wait`** answers every question at once.
- With none of these (no terminal, no flag) lanes waits. It never closes one of your sessions unless you chose to take it over, and never starts a lane next to a session it asked you about unless you chose that. A session listed as `also open in ...` was not asked about: the lane starts next to it, and the line is only a warning.

If you give more than one, `--outside` wins over `--dialog`, and `--dialog` over the terminal.

lanes looks only when you start, and only for the lanes that start launches: a lane that is running, paused, crashed or already `OUTSIDE` is not asked about. A session you open later is left alone. While a lane is `OUTSIDE`, `lanes pause` makes it `PAUSED` and `lanes stop` makes it `STOPPED`, and your session stays open. The exception is a take-over after the SIGTERM: your session is then closing, so the lane keeps the take-over, and the next `lanes resume` or `lanes start` carries the conversation on. A pause or stop of a lane that is starting up a take-over keeps it too. `lanes restart` always starts fresh. A restarted daemon keeps the lane `OUTSIDE` and does not ask again.

If the daemon is running and the config will not load, `lanes start` prints the config error, then `lanes start needs a config it can read to look for your open Claude sessions first; fix it (lanes check-config), then start again`, and starts nothing. After the start, lanes checks that the daemon held each lane you asked it to hold. If one was not held while your session is still open, because a daemon from an older version is running or the login agent's daemon got there first, the lane has started next to your session, and `lanes start` prints `warning: <lane> was not held for your session "<name>" (state <STATE>); a lanes daemon from an older version may be running: lanes stop, then lanes start`. Its exit status does not change.

## Reports

Each run that ends `DONE` has its final message saved as `<state dir>/reports/<lane>/<YYYYmmdd-HHMMSS>-DONE.md`, so it survives the `/clear`. A dropped run is saved with `-DROPPED`. `lanes reports <lane>` prints the newest.

## Starting at login

```sh
lanes install-agent
```

This needs `lanes` installed as a command (see [Install](../README.md#install)), and it runs that `lanes`.

- **macOS:** writes `~/Library/LaunchAgents/dev.lanes.daemon.plist`, label `dev.lanes.daemon`, and loads it with `launchctl bootstrap` (tried once more after a second if the first try fails, which can happen right after the old agent was unloaded). It runs at login and again after a crash, but not after `lanes stop`. Output goes to `daemon.log` in the state directory. The agent sets `AbandonProcessGroup`, so launchd does not take the lanes' tmux server down with the daemon.
- **Linux:** writes `~/.config/systemd/user/lanes.service` (under `$XDG_CONFIG_HOME` if set), then runs `systemctl --user daemon-reload` and `systemctl --user enable --now lanes.service`. It restarts on failure, and logs go to `journalctl --user -u lanes.service` as well as `daemon.log`. The unit sets `KillMode=process`, so systemd does not take the lanes' tmux server down with the daemon. A user unit stops when you log out unless you run `loginctl enable-linger`. systemd looks for user units under its own `XDG_CONFIG_HOME`, so a value set only in your shell makes `enable` fail: unset it for the install, or set it for your whole login session.

The agent gets the `PATH` of the shell you ran `lanes install-agent` from, so `tmux`, `claude` and `git` have to be found from there. It also gets `LANES_CONFIG`, `LANES_STATE_DIR`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME` and `CLAUDE_CONFIG_DIR` if they are set in that shell, so it reads the config you tested and looks for your open Claude sessions where your shell does. Run `lanes install-agent` again after any of these change.

**Running `lanes install-agent` with a daemon already running** is safe: the lanes keep running, and the new daemon takes them over.

- **macOS:** a loaded agent is booted out first (its daemon ends, the lanes keep running) and the new one is loaded. If a daemon that `lanes start` began still holds the lock after five seconds, the agent file is written but not loaded: the command prints `kill <pid>` (that ends only the daemon), and you run `lanes install-agent` again.
- **Linux:** if the unit's own daemon is running, the unit is enabled and restarted to load the new file. If a daemon that `lanes start` began is running, the unit is enabled but not started: the command prints `kill <pid>` (that ends only the daemon), and then `systemctl --user start lanes.service` starts the agent. It is not started at once because that would only start a second daemon, which finds the lock taken and exits.

**Ending the daemon does not end the lanes.** SIGTERM, which is what `kill <pid>`, `launchctl bootout` and `systemctl stop` send, stops only the daemon. The step in progress finishes, nothing is typed, launched or killed on the way out, and the tmux server and every session keep running. The next daemon picks the sessions up again (see [States](how-it-works.md#states)). `lanes stop --now` is the explicit kill: a SIGTERM during `lanes stop` or `lanes stop --now` still ends only the daemon. A second daemon started while one is running prints `lanes daemon already running` and exits 0, so launchd and systemd do not restart it in a loop. A SIGHUP means `lanes reload`.

**Removing the agent:**

- **macOS:** `launchctl bootout gui/$(id -u)/dev.lanes.daemon`, then delete `~/Library/LaunchAgents/dev.lanes.daemon.plist`.
- **Linux:** `systemctl --user disable --now lanes.service`, then delete the unit file (`~/.config/systemd/user/lanes.service`, or under `$XDG_CONFIG_HOME` if it was set when you installed) and run `systemctl --user daemon-reload`.

Either one ends only the daemon, and the lanes keep running. Run `lanes stop` first if you want them stopped, or `lanes start` later to get a daemon back.

## Keeping the machine awake

`keep_awake` is off by default: lanes leaves sleep to you (your power settings, or an app such as Amphetamine on a Mac). With `keep_awake = true`, the daemon holds the machine awake with `caffeinate` on macOS or `systemd-inhibit` on Linux. On AC power it holds while any lane is not `PAUSED` or `STOPPED`, including lanes waiting for you, so you can still answer from your phone. On battery it only holds off idle sleep, and only while a lane is `RUNNING`, `STARTING`, `LIMITED`, `RETRYING`, `DONE` or `STOPPING`. lanes counts a charger as AC power: on macOS when `pmset -g batt` says `AC Power`, on Linux when a power supply of type `Mains`, `USB`, `USB_C` or `USB_PD` is online (so USB-C charging counts), or when the machine has no battery. If it cannot tell, it counts as AC. The hold ends when the daemon does.
