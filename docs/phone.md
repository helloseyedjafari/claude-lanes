# From your phone

The session manager is one more Claude Code session, named "session manager" by default. It is the chat front end for lanes: you ask it for status, tell it to pause a project, or steer a lane to a specific plan. It keeps no state: every answer comes from `lanes status` and every action is a `lanes` command, through the skill that `lanes install-skill` installs.

It runs in its own tmux session, `manager`, and with `remote_control = true` (the default) it shows up in the Claude app under its name, as every lane does. Its name, its folder and its nightly `/clear` are set under [`[manager]`](configuration.md#manager).

## Asking it

Open the "session manager" session in the Claude app. Ask it "status", "pause app", "what did the app implementer ship?", or "run docs/plans/next.md next on app-implementer". It answers from `lanes status --json` and runs the matching `lanes` command, and it asks you to confirm before `lanes drop` and `lanes stop --now`. To change the config it edits the file, runs `lanes check-config`, then `lanes reload`.

## Notifications

lanes also types one-line `(lanes) notify: …` messages into the manager, and the skill has the manager forward them as a push notification. They are for a lane that crashed, did not start, is late to start, stopped on an API error that a retry cannot fix, keeps stopping on one that lanes retries, or cannot be typed into (see [States](how-it-works.md#states)), for a run the judge thinks is waiting for you although its last line says `LANES: DONE` or `LANES: NOTHING TO DO` (the session did not think so, so it sent no push itself), and for a project that has run out of work. lanes types a message only when the manager is idle, never into the middle of its turn, and everything that is waiting goes in one line, `(lanes) notify: <a> | <b>`, which the manager turns into one push. Claude Code skips a push for about a minute after input in a session's terminal, and lanes' typing counts as input, so the skill has the manager wait 90 seconds (a background `sleep`) before it pushes: a notice reaches your phone about a minute and a half after the event. While the manager waits, its turn has ended with a background command still running, and `lanes status` shows it `WAITING`: lanes types nothing more into it and holds the nightly `/clear` and a stop, for up to four minutes after it last typed into it (the wait, one retry if the push was skipped again, and the turns around them). A notice that comes in meanwhile goes out after that push. After four minutes a `WAITING` manager counts as idle again, so a background job of your own in the manager (a `/loop`, a long command) does not hold notices for ever. A lane that stops to ask you something is asked, by the Stop hook, to send its own push notification; a run that asks within about a minute of lanes typing its command may have that push skipped the same way, and its question is still in the session.

## Answering a lane's question

To answer a lane's question, open that lane's own session in the Claude app (it is listed under the lane's name) and answer there. The manager never types into a lane.
