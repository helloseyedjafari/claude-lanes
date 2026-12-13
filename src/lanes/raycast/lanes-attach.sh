#!/bin/bash
# @raycast.schemaVersion 1
# @raycast.title Lanes Attach
# @raycast.mode silent
# @raycast.packageName lanes
# @raycast.icon 🖥️
# @raycast.description Watch a lane (default: the manager) in iTerm, or Terminal if iTerm is not installed
# @raycast.argument1 { "type": "text", "placeholder": "lane (default manager)", "optional": true }
export PATH=@@PATH@@
@@ENV@@
LANES=@@LANES@@

# The shell in the new window (zsh, on a Mac) reads the command typed into it, so every word in it is
# single-quoted: nothing inside single quotes is expanded, by zsh or bash (`printf %q` leaves a
# leading `~` or `=` bare, and zsh expands those). A `'` in the word becomes `'\''`.
sq() {
  local escaped=${1//\'/\'\\\'\'}
  printf "'%s'" "$escaped"
}

lane=${1:-manager}
# The lane is typed into a shell, where a control character (a pasted newline, a Ctrl-C) would act
# before any quoting could help. No lane name has one, so such a name is refused.
case "$lane" in
  *[[:cntrl:]]*)
    echo 'lanes attach: a lane name has no control characters'
    exit 1
    ;;
esac
cmd="env PATH=$(sq "$PATH") $(sq "$LANES") attach -- $(sq "$lane")"

# Is iTerm installed? A test of the app's folder, because `open -Ra iTerm` would reveal the app
# in Finder. LANES_ITERM_APPS (colon-separated; Raycast never sets it) overrides where to look.
has_iterm() {
  local rest="${LANES_ITERM_APPS:-/Applications/iTerm.app:$HOME/Applications/iTerm.app}:" app
  while [ -n "$rest" ]; do
    app=${rest%%:*}
    rest=${rest#*:}
    if [ -n "$app" ] && [ -d "$app" ]; then
      return 0
    fi
  done
  return 1
}

# The command reaches AppleScript as an argument (item 1 of argv), never as script text.
in_iterm() {
  osascript - "$1" <<'APPLESCRIPT'
on run argv
  tell application "iTerm"
    activate
    set w to (create window with default profile)
    tell current session of w to write text (item 1 of argv)
  end tell
end run
APPLESCRIPT
}

in_terminal() {
  osascript - "$1" <<'APPLESCRIPT'
on run argv
  tell application "Terminal"
    activate
    do script (item 1 of argv)
  end tell
end run
APPLESCRIPT
}

if has_iterm; then
  opener=in_iterm
else
  opener=in_terminal
fi
if ! err=$("$opener" "$cmd" 2>&1); then
  printf 'could not open a terminal: %s\n' "$err"
  exit 1
fi
printf 'attached to %s\n' "$lane"
