# Raycast

lanes works with Raycast in two ways: script commands that run `lanes` commands, and an extension that shows your lanes as a live list.

## Script commands

```sh
lanes install-raycast
```

This writes seven [Raycast](https://www.raycast.com/) script commands into the `raycast` folder next to the config file (`~/.config/lanes/raycast` unless you moved the config), or into the folder you give with `--dir DIR`. It needs `lanes` installed as a command (see [Install](../README.md#install)), and it prints the one step left for you, once, in Raycast: Settings → Extensions → `+` → Add Script Directory, then choose that folder. Then give each lanes command a hotkey in the same list. Every command's title starts with `Lanes`, so typing `lanes` in Raycast lists them all.

| Command | Runs | What you see |
|---|---|---|
| Lanes Start | `lanes start --dialog` | A dialog for each lane that has one of your own Claude sessions open in its repo (see [Sessions you already have open](usage.md#sessions-you-already-have-open)), then a toast: `lanes started`, or `lanes start failed: <the reason>`. When a dialog failed or got no answer, the lane waits for your session, and the toast says `lanes started; a lane waits for your session (no answer): see Lanes Status`. |
| Lanes Stop | `lanes stop` | A toast: `lanes stopping: each lane stops after its current run`, or the reason it failed. |
| Lanes Stop Now | `lanes stop --now` | Raycast asks you to confirm, then a toast: `lanes stopped`. It kills the sessions and loses unfinished runs. |
| Lanes Status | `lanes status` | The whole table. |
| Lanes Attach | `lanes attach <lane>` in a new iTerm window, or in Terminal when there is no `iTerm.app` in `/Applications` or `~/Applications` | A short message: `attached to <lane>`. The lane is optional and defaults to `manager`. |
| Lanes Pause | `lanes pause <lane-or-project>` | A toast with lanes' reply. The lane or project is required. |
| Lanes Resume | `lanes resume <lane-or-project>` | A toast with lanes' reply. The lane or project is required. |

Raycast runs a script with next to no `PATH`, and the daemon that `lanes start` launches inherits it, so it would not find `tmux` or `claude`. Each script therefore sets the `PATH` of the shell you ran `lanes install-raycast` from, and calls the `lanes` found on it by its full path, as `lanes install-agent` does. Each script also sets `LANES_CONFIG`, `LANES_STATE_DIR`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME` and `CLAUDE_CONFIG_DIR` if they are set in that shell (as relative paths made absolute), because Raycast sets none of them. Without them a command would look for the daemon and the config in the default places and, with `LANES_STATE_DIR` set in your shell, `Lanes Start` would start a second daemon next to yours. With `CLAUDE_CONFIG_DIR` set, it would look for your open Claude sessions in `~/.claude` and ask about none. A variable that is not set is not written. Run `lanes install-raycast` again after moving lanes or changing your `PATH` or one of these variables. It replaces every `lanes-*.sh` in the folder, so a script of your own that starts with `lanes-` does not belong there, and it leaves every other file alone.

The text you give Lanes Attach, Lanes Pause or Lanes Resume is passed on as one word and never run as a command, whatever is in it. A word that starts with a dash, such as `-h`, is a lane name for lanes, not an option (the scripts put `--` before it). Lanes Attach types a command into a new terminal window: itself, run again to attach in place with the `PATH` above. The line is kept short on purpose: the window's shell is still starting when it arrives, and macOS keeps only 1024 bytes of a line typed before anything reads it, so a longer one (your whole `PATH`, say) would lose its end and never run. A lane name too long for that is refused. The shell there (zsh, on a Mac) reads the command, so every word in it is single-quoted and nothing in a lane name, not even a leading `~` or `=`, is expanded. A lane name with a control character in it (a pasted newline, say) is refused, because the shell would act on it before any quoting could help. Lanes Attach finds iTerm by looking for the app folder, `/Applications/iTerm.app` and then `~/Applications/iTerm.app`; it opens and reveals nothing to find out. It uses `osascript`, so it works on macOS only; the first time, macOS asks whether Raycast may control iTerm (or Terminal), and it needs a yes. The other commands are plain bash.

## The Lanes extension

The **Lanes** extension is one live list of every lane and the manager. Each row shows the lane's name and its note, a coloured state tag, how long it has been in that state, its context use, and a warning for a lane that has been quiet for 15 minutes or more. Enter opens the lane in iTerm (or Terminal, if iTerm is not installed), and you can pause and resume a lane from the list. It runs the script commands above, so run `lanes install-raycast` first.

How to load it into Raycast, its key bindings and its development commands are in [raycast-extension/README.md](../raycast-extension/README.md).
