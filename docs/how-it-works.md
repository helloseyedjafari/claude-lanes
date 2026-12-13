# How it works

## Why not Claude Code background sessions?

Claude Code's built-in background sessions (`claude --bg`) are the other way to keep sessions going without a terminal. lanes does not use them, because, as documented when lanes was written:

- nothing says they appear in the Claude app, and lanes is built around answering from the phone;
- they run in their own git worktree by default, which clashes with skills that manage their own worktrees and commits;
- idle ones are stopped after about an hour, and a lane that is waiting for you is idle.

A lane is an ordinary interactive session in a tmux session instead, so everything that works in your terminal works in it. lanes only types a few lines into it (see [Protocol](#protocol)).

lanes does recognise your own background sessions at `lanes start`, though: one that is open in a lane's repo is asked about like any other session of yours (see [Sessions you already have open](usage.md#sessions-you-already-have-open)).

## Protocol

lanes has to know how a run ended: finished, nothing to do, or waiting for you. A small model judges that, and the run is asked to say it too.

**The judge.** When a lane's turn ends, the Stop hook runs `claude -p --model <judge_model>` (Haiku by default) and asks whether the run is `DONE`, `NOTHING_TO_DO` or `WAITING`, giving it the end of the run's final message. The call has no tools and saves no session. It uses the lane's `claude` command and your login, and runs from the state directory, so no project instructions reach it. It costs one short Haiku call per stop, and the stop waits for the answer for up to 60 seconds. A run is not judged while subagents, background tasks or scheduled session crons (`ScheduleWakeup`, `/loop`, `CronCreate`) are still pending, because the run has not ended. The manager is never judged, and `judge = false` turns the judge off. If the call fails, times out or answers something unreadable, that stop is classified by the markers below, and the cause goes to `hook-errors.log`.

**The note.** After every command it types, lanes appends this note (unless `protocol = false`):

```
(lanes: when this run is completely finished, make the last line of your final message "LANES: DONE". If there is nothing for you to do, answer with one line saying why and the last line "LANES: NOTHING TO DO".)
```

Skills take free text after the command, so the note reaches them without any change to them.

**The markers.** The last line of a run's final message is one of:

- `LANES: DONE`: the run is completely finished.
- `LANES: NOTHING TO DO`: there was nothing to do. The line above it says why, and `lanes status` shows that reason.
- `LANES: WAITING`: the run is waiting for you.

They are hints in the judge's prompt, and what decides a stop when the judge is off or fails. Matching ignores case, markdown emphasis, backticks, quotes, a trailing full stop, a leading list bullet, quote or heading mark, and blank lines or a closing code fence after the marker. `**LANES: DONE**` and `lanes: done.` both count.

**The Stop hook.** lanes installs hooks into its own sessions only, through `claude --settings <state dir>/hooks.json`, and never touches your global settings. The same file gives those sessions a status line, `lanes statusline` (it prints `lanes · <lane> · context 34%`), which is how `lanes status` learns how full a session's context is: Claude Code hands it that figure, and it keeps it in `<state dir>/context/<lane>.json`. It replaces a status line of your own only inside lanes' sessions. When the judge says a run is waiting for you but its last line is not `LANES: WAITING`, the hook blocks the stop once with this reason, which makes Claude continue the turn and send its own push notification:

> lanes: this run looks like it is waiting for the developer. If it is, send one PushNotification saying in one line what you need, then end your message with the line LANES: WAITING. If the run is completely finished, end with the line LANES: DONE. If there was nothing to do, end with the line LANES: NOTHING TO DO.

When the judge is off or did not answer, and the turn ends with no marker (and no `done_pattern` match), the hook blocks the stop once with this reason instead:

> lanes: you stopped without a lanes marker. If you are waiting for the developer (a question, a decision, an approval, or a failure you can't resolve), send one PushNotification saying in one line what you need, then end your message with the line LANES: WAITING. If the run is completely finished, end with the line LANES: DONE. If there was nothing to do, end with the line LANES: NOTHING TO DO.

This costs one short extra turn, and only when a run ends in a way that needs saying. The hook does not block when `protocol = false`, when the stop is already the result of a block, when the judge says `DONE` or `NOTHING_TO_DO`, or when the run still has background tasks (subagents) or scheduled session crons pending, since that is not the end of the run.

The continuation after a block is usually a short message of its own, so the hook keeps the blocked message in `<state dir>/blocked/<lane>.md` and puts it in front of the continuation's message. The report, the lane's note and the judge then see the run's real final message, not just the line after the block. The file is deleted when the run continues; one left behind by a session that never continued is deleted at that lane's next stop.

**What a stop means.** The first row that matches wins:

| What happened | The lane goes to |
|---|---|
| A usage-limit failure | `LIMITED` |
| A transient API failure, with `retry_api_errors` on (see [When a session stops on an API error](#when-a-session-stops-on-an-api-error)) | `RETRYING` |
| Any other API failure | `WAITING_ON_YOU`, and the manager is told |
| The judge says `WAITING` | `WAITING_ON_YOU` |
| The last line is `LANES: DONE` | `DONE` |
| The last line is `LANES: NOTHING TO DO` | `NOTHING_TO_DO` |
| The last line is `LANES: WAITING` | `WAITING_ON_YOU` |
| The judge says `DONE` | `DONE` |
| The judge says `NOTHING_TO_DO` | `NOTHING_TO_DO` |
| Not judged, and `done_pattern` matches a line of the message | `DONE` |
| Anything else | `WAITING_ON_YOU` |

Against a marker on the last line the judge can only turn a stop into `WAITING_ON_YOU`: a question labelled `LANES: DONE` is still a question, but a judge's mistake never overrides `LANES: DONE`, `LANES: NOTHING TO DO` or `LANES: WAITING`. When the judge says `WAITING` against a `LANES: DONE` or `LANES: NOTHING TO DO` line, the session believed it was finished and sent no push of its own, so lanes tells the manager (`<lane name>: waiting on you`, with the lane's note), which pushes it to you. With no marker the judge decides, ahead of `done_pattern`. `done_pattern` decides only when the judge did not answer.

With `protocol = false` there is no note and no block. The judge, if on, still decides (its prompt does not mention markers). With the judge off too, a run is `DONE` only when `done_pattern` matches (or the model writes a marker anyway), and every other stop is `WAITING_ON_YOU`.

Every stop the judge was asked about is appended to `judge.log` in the state directory: the time, the lane, the verdict and the judge's one-line reason. A stop it could not answer is logged with the verdict `UNJUDGED`.

The hook never breaks a session: any error is appended to `hook-errors.log` in the state directory and the hook exits 0 with no output.

## States

A lane is always in exactly one of these. `lanes status` shows the state, how long the lane has been in it, and a note.

| State | Meaning | It leaves when |
|---|---|---|
| `STOPPED` | No session. | `lanes start`, `lanes restart`, or the daemon starting up. |
| `STARTING` | The session is starting, or `/clear` was typed and not yet confirmed. | The session reports in and the command is typed: `RUNNING`. After `start_timeout_seconds` the lane stays `STARTING` with a note, and you get one notification; a session that reports in later still starts the run. If the session is gone: `CRASHED`. |
| `RUNNING` | A run is in progress, including one blocked on a permission prompt or a question you have not answered, or one waiting for its subagents, background tasks or scheduled crons. | A stop is classified (see [Protocol](#protocol)). Or you type `/clear` into the session: the next run starts, and nothing is saved for the abandoned one. |
| `WAITING_ON_YOU` | The run stopped with a question or a problem. The note says which. | You answer in the session (a new turn starts: `RUNNING`), you type `/clear` there (the next run starts, with no report for the abandoned one), or `lanes drop`. |
| `DONE` | The run finished and its report is saved. | After `clear_delay_seconds` lanes types `/clear`: `STARTING`. A new turn in the session before that cancels the clear: `RUNNING`. |
| `NOTHING_TO_DO` | The run said there is nothing to do. | A wake: new commits on the project's branch (`wake_on_commits`), a lane in `wake_after` finishing a run, `lanes poke`, or `lanes next`. At most one wake per lane per `poll_interval_seconds`. |
| `LIMITED` | Stopped on a usage limit. | Claude Code resumes the turn itself (`RUNNING`), after `limit_retry_seconds` lanes types `continue` (`RUNNING`), or you type `/clear` there (the next run starts). |
| `RETRYING` | Stopped on a transient API error. The note names the error and when lanes will try again. | After the delay lanes types `try again` (`RUNNING`), you type into the session (`RUNNING`), or you type `/clear` there (the next run starts). See [When a session stops on an API error](#when-a-session-stops-on-an-api-error). |
| `OUTSIDE` | One of your own Claude sessions holds the lane's place, so the lane has no session of its own yet. The note names your session and what it is doing. See [Sessions you already have open](usage.md#sessions-you-already-have-open). | lanes takes your session over when its turn ends (`STARTING`: the same conversation carries on in the lane), or, when you chose to wait, you close your session and the lane starts. `lanes pause` makes it `PAUSED` and `lanes stop` makes it `STOPPED`; your session is left open, unless lanes has already sent the SIGTERM for a take-over: then the lane keeps the take-over, and the next `lanes resume` or `lanes start` carries your conversation on. |
| `PAUSED` | You paused it. It finishes nothing and starts nothing. | `lanes resume`, which is refused while a turn is running in the paused session (you typed into it): run it again when the turn ends. |
| `STOPPING` | A pause, stop or removal was asked for in the middle of a run. | The run ends: `PAUSED`, `STOPPED` or removed. `lanes resume` cancels a pending pause. If you type `/clear` into the session, the run ends there as the pause or stop says, with no report. A pausing or stopping lane that hit a usage limit still gets its `continue` after `limit_retry_seconds`, and one that hit an API error lanes retries still gets its `try again`, so its run can end. |
| `CRASHED` | The session disappeared in the middle of a run, or never started. | `lanes restart`. This is never automatic: a rerun of "the next plan" after a crash could step on a half-merged branch. |

lanes types into a lane only in these cases: `/clear` after `DONE`, `NOTHING_TO_DO`, a resume from `PAUSED` or a drop; the command, right after its own `SessionStart`; `continue` from `LIMITED`, and `try again` from `RETRYING`. It never types into a lane that is `RUNNING`, `WAITING_ON_YOU` or `STOPPING`, with one exception: a lane that is pausing or stopping on a usage limit or an API error has no turn left, so it still gets its `continue` or `try again`, which is the only way its run can end.

lanes types into a session's original pane, the one `claude` runs in, so a pane you split off is left alone. It first leaves tmux copy mode if you left the pane in it, and it strips control characters from what it types. When it cannot type into a lane (the pane or session is gone, or tmux refuses), the lane is put back as it was, you get one notification (once, however long it keeps failing), and what lanes was about to type (a `/clear`, the command, a `continue`) is tried again a second later. A command whose typing failed, such as `lanes poke`, answers with the error instead of saying it worked, and is not retried.

When the daemon starts again, for example after a SIGTERM or a crash, it picks up the sessions that are still running and handles the hook events written while it was down, in order. Events and commands are delivered at least once: the daemon keeps what it has read in `inbox/processing/` until the state it changed is saved, so a crash in between replays the item instead of losing it. A lane whose session is gone in the middle of a run becomes `CRASHED`. A session found for a lane recorded as stopped shows as `WAITING_ON_YOU` with the note `found a running session; state unknown`.

### When a session stops on an API error

A session often stops on a transient API error: a response that stopped arriving, a connection lost mid-response, an overloaded API. lanes types `try again` into the session by itself. The lane shows as `RETRYING`, and its note names the error and when the next try comes, for example `retry 2 at 14:32 · API error (server_error): The response stopped arriving. The response above may be incomplete.`. The next try comes first, because `lanes status` cuts a long note.

- **Which errors.** `server_error`, `overloaded`, `max_output_tokens`, `unknown`, and a stop that names no error. Login, billing and invalid-request errors still wait for you as `WAITING_ON_YOU`, with a notice, because a retry cannot fix them. Usage limits are unchanged (`LIMITED`, then `continue` after `limit_retry_seconds`).
- **The delays.** 1, 2, 5, 10 and 15 min between tries, then every 30 min, without end: lanes keeps trying for as long as the errors last. The delay depends on how many failures came in a row.
- **The count starts again** after 10 minutes of normal work: a failure that comes more than 10 minutes after the last try is the first of a new row of failures. A turn that ends without an error, and the start of a new run, start it again too.
- **A notice on the 3rd failure in a row**, one per row of failures: `<lane>: keeps stopping on API errors (<error>); lanes keeps retrying, next try in N min`. It reaches you through the manager, like any other notice.
- **The manager retries too.** When its own turn stops on one of these errors, lanes types `try again` into it with the same delays, and `lanes status` shows it as `RETRYING`. It gets no notice for a row of failures, because it would have to deliver that notice itself. Notices for you wait until it is idle again. A manager that has failed 3 times in a row also gets the nightly `/clear`, as soon as `clear_at` has passed (once a day, without waiting for `idle_minutes`), in case the error comes from its own conversation.
- **Pausing or stopping** a lane that is waiting to retry still gets it its `try again`, so that its run can end.
- **To turn it off,** set `retry_api_errors = false` in `[defaults]`, or on one lane. These errors then stop the lane as `WAITING_ON_YOU`, with a notice, as before. The manager follows `[defaults]`.

## Where things live

| What | Where |
|---|---|
| Config | `$LANES_CONFIG`, else `$XDG_CONFIG_HOME/lanes/config.toml`, else `~/.config/lanes/config.toml` |
| State directory | `$LANES_STATE_DIR`, else `$XDG_STATE_HOME/lanes`, else `~/.local/state/lanes` |
| tmux socket | `lanes`, or the name in `$LANES_TMUX_SOCKET` |
| Claude Code's records of your open sessions | `$CLAUDE_CONFIG_DIR/sessions`, else `~/.claude/sessions` |

The state directory holds `state.json` (the daemon's record of every lane), `daemon.log`, `hook-errors.log`, `judge.log` (one line per judged stop: time, lane, verdict, reason), `hooks.json`, `context/<lane>.json` (the context figure each session's status line last recorded), `reports/<lane>/`, `blocked/<lane>.md` (the message of a stop the hook blocked, until the run continues), `manager/` (the manager session's folder when `[manager] cwd` is unset), and the `inbox/` and `replies/` folders through which hooks and commands talk to the daemon. `inbox/processing/` holds the items the daemon has read but not yet saved; after a crash the next daemon reads them first.

## Limits

- **A closed lid still sleeps.** Even with `keep_awake = true`, a laptop sleeps when its lid is closed, unless it is in clamshell mode with power and an external display. A sleeping machine does nothing and cannot take your replies.
- **Folder trust has to be accepted once by hand.** A folder Claude Code has not trusted yet stops at a trust prompt, and lanes cannot answer it. After `start_timeout_seconds` the lane stays `STARTING` and you get one notification saying to `lanes attach <lane>` and accept a folder-trust prompt (or type `/clear` there). Run `lanes attach <lane>`, accept the prompt, and detach: the run starts by itself. The manager's own folder (`manager` in the state directory, unless `[manager] cwd` is set) needs the same once: until then `lanes status` shows the manager as `STARTING`, and `daemon.log` says so after 90 seconds. Run `lanes attach manager`, accept the prompt and detach.
- **A half-typed draft gets merged.** If you leave unsent text in a lane's input box, what lanes types is added to it. Attach, clear the box and detach before leaving a lane to lanes.
- **An expired claude.ai login stops the lanes that hit it.** Such a lane stops on an API error and waits as `WAITING_ON_YOU`, with the note `API error: …` in `lanes status`. You get no notification on your phone, because the manager and its push notifications use the same login. After you log in again (`/login` in any session), send `continue` in each of those lanes, from the Claude app or in `lanes attach <lane>`. Logging in alone does not restart them.
- **Remote control needs a claude.ai login.** With `remote_control = true` each session starts with `--remote-control <name>`, so it appears in the Claude app. Set it to `false` to keep sessions out of the app; you then answer a lane with `lanes attach <lane>`.
- **lanes runs its own tmux server.** It uses the tmux socket `lanes`, so your own tmux sessions are untouched. `lanes attach <lane>` opens a session on it, and you detach with your tmux prefix, then `d`. That server reads your `~/.tmux.conf`, so your key bindings apply.
- **Lanes of one project share its working tree.** lanes starts every lane in the project's `path` and does not isolate them, so the commands you run have to cope with that.
