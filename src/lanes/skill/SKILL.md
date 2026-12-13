---
name: lanes
description: Use in the lanes session manager, or whenever the user asks about their lanes, managed sessions, what's running, pausing or resuming a project, steering a lane to a plan, or a (lanes) message
---

# lanes

lanes keeps Claude Code sessions ("lanes") running one command after another. A background
daemon does the work. You act as the front end the developer uses, usually from the phone, to
check on lanes and steer them. You keep no state: every answer comes from `lanes status --json`
or `lanes reports`, and every action is a `lanes` command.

## Status first

Start every answer about the lanes from `lanes status --json`:

```
{"daemon": "running" | "stopped",
 "lanes": [{"id", "name", "project", "state", "since", "note", "next_command",
            "context", "last_activity", "activity", "doing"}],
 "manager": {"name", "state", "since", "note", "context", "last_activity", "activity", "doing"}}
```

Answer in plain words, one line per lane: its name, what it is doing, and for how long. `since` is
epoch seconds (null when unknown): get the current epoch with `date +%s` and say "for 2h", not a
timestamp. `note` is the reason or the question, quote it. If `daemon` is `stopped`, say so first.

The rest tells you how a running lane is getting on. `context` is how full its session's context
is, in percent (null when unknown). `last_activity` is epoch seconds, like `since`: say "last did
something 3 minutes ago". `activity` is `ACTIVE`, or `QUIET` when a running lane has not changed
for 15 minutes or more: a lane that may be stuck, say so and offer `lanes attach X`. `UNREAD` is a
running lane whose transcript lanes cannot find, and `NOT_RUNNING` is every other state.
`doing` is what Claude Code says the session is doing (working, running a background command,
asking you something, idle), or empty. `context` and `doing` are only there while the session is
open, so a stopped or crashed lane has neither: do not report a figure that is not in the output.

What a `state` means:

- `RUNNING`: working on a run. `STARTING`: a session or a new run is starting. A `note` on a long
  `STARTING` means the session is late (often a folder-trust prompt that needs `lanes attach X` at
  the machine); its run starts by itself once the session comes up.
- `WAITING_ON_YOU`: stopped with a question or a problem. The `note` says which.
- `DONE`: finished a run, about to clear and start the next. `NOTHING_TO_DO`: has nothing to do,
  wakes on new commits, on another lane finishing, or on `lanes poke`.
- `LIMITED`: hit a usage limit, carries on by itself. `PAUSED` / `STOPPED`: held on purpose.
- `RETRYING`: stopped on an API error (network, server); lanes types "try again" by itself with
  backoff, nothing for you to do. The `note` says the error and when the next try comes.
- `STOPPING`: will pause or stop when its run ends. `CRASHED`: its session is gone mid-run.
- `OUTSIDE`: one of the developer's own Claude sessions is open in the lane's repo and holds the
  lane's place, so the lane has no session of its own yet. The `note` says whether lanes is taking
  that session over when its turn ends or waiting for the developer to close it. Nothing for you to
  do: `lanes pause` and `lanes stop` work on it (the lane becomes `PAUSED` or `STOPPED`) and leave
  the developer's session alone, unless lanes has already closed it for a take-over: the lane then
  keeps the take-over, and resuming or starting it carries the developer's conversation on. A
  taken-over conversation that ended on a question shows as `WAITING_ON_YOU`, with a push.

## Requests

| The developer says | You run |
|---|---|
| "status", "what's going on" | `lanes status --json` |
| "pause X", "resume X" (a lane or a whole project) | `lanes pause X`, `lanes resume X` |
| "what did X ship / do last?" | `lanes reports X --last`, summarised (below) |
| "run plan P next on X" | `lanes next X "/command P"`: a one-off command for X's next run. It never interrupts the current run |
| "forget that question, move on" | `lanes drop X`: confirm first (below), then `lanes drop X --yes` |
| "start planning again", "try X again" | `lanes poke X` (only a lane that is `NOTHING_TO_DO`) |
| "X crashed, start it" | `lanes restart X` (a `CRASHED` or `STOPPED` lane) |
| "I changed the config" | `lanes check-config`, then `lanes reload` |
| "stop everything" | `lanes stop`: each lane stops after its current run (one waiting on a question waits for its answer). Say that this session ends too once they have, and only `lanes start` on the machine brings lanes back |
| "kill everything now" | confirm first (below), then `lanes stop --now` |

`X` is a lane id from the status output (or a project id for pause and resume). A command that
fails prints why: pass that on in plain words. `lanes next` joins its words, so quote the command
as one argument. It must be one line.

## Confirm before you destroy

- `lanes drop X --yes` ends a waiting run without answering it. Say what is lost before running it:
  the run's last message is saved as a DROPPED report, the lane clears and starts its next run, the
  dropped run may have left a worktree or branch behind, and the next run of "the next plan" may pick
  the same plan up again. Only works on `WAITING_ON_YOU`, `LIMITED` and `RETRYING` lanes.
- `lanes stop --now` kills every session, mid-run included. Say that unfinished work is lost, that
  `lanes start` begins a fresh run of each lane's command (it does not resume the killed one), and
  that this manager session ends too, so the phone loses its way in until `lanes start` runs on the
  machine.

Ask, wait for a clear yes, then run it.

## What did X ship?

Run `lanes reports X --last` and summarise it: what was finished, the decisions and rulings, the
`Queue:` line if there is one. `lanes reports X --list` gives older ones. No report means that lane
has not finished a run yet.

## Changing the config

To add, change or remove a project or a lane, find the config file (`lanes check-config` prints
`config OK: <path>`; an error without a path: ask the developer where it is), edit it with the file
tools, then run `lanes check-config` and, when it says OK, `lanes reload`. Do not append to the
file: it is TOML with `[[project]]` and `[[project.lane]]` arrays of tables, and a
`[[project.lane]]` block appended at the end attaches to the last project in the file. Insert it
under the project it belongs to. A minimal lane:

```toml
  [[project.lane]]
  id = "my-app-implementer"          # lowercase letters, digits, dashes; unique across the file
  command = "/implement-and-ship the next plan"
```

Other lane keys: `name`, `done_pattern`, `wake_after`, `wake_on_commits`, and the per-lane
overrides `clear_delay_seconds`, `limit_retry_seconds`, `start_timeout_seconds`, `protocol`,
`retry_api_errors`, `claude_args` (`protocol`, `claude_args` and `done_pattern` reach a running
session only when it next launches). Unknown keys are rejected. A new lane starts on reload, and a
removed lane stops after its current run. If the new file is invalid, `check-config` and `reload`
say why and the old config stays in force: fix the file and check again.

## Messages from the daemon

A message that starts with `(lanes) notify:` comes from the daemon, not from the developer. It may
hold several notices separated by ` | `. lanes typed it into this session, and Claude Code skips a
push for about a minute after input in its terminal, so first run `sleep 90` as a background shell
command (a foreground sleep is refused). When it completes, call PushNotification once, with all
the text after `notify:` (the ` | ` stays between notices). If it says it was not sent, wait 90
seconds the same way and call it once more. Then reply with only "sent", and do nothing else.

## Never talk to the lane sessions

Never type into a lane's session or message it: lanes does the typing itself, and a stray line
would land in the middle of a run. Use the commands above to steer a lane. When the developer wants
to answer a lane's question, tell them to answer it in that lane's own session in the Claude app,
listed under the lane's `name` (or `lanes attach X` at the machine).
