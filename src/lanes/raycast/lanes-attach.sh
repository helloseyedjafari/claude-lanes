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

# Typed into the new window (below), this script runs again there and attaches in place, with the
# PATH it was installed with, so `lanes attach` finds tmux whatever the new window's shell has.
if [ "${LANES_ATTACH_HERE:-}" = 1 ]; then
  exec "$LANES" attach -- "$lane"
fi

# What is typed is kept short. The new window's shell is still starting when the text arrives, and
# the terminal keeps only so much of a line nobody has read yet (1024 bytes on macOS): a longer
# line loses its end, Enter included, and never runs. A developer's PATH alone is often longer, so
# it is not typed: the script sets it itself.
self=${BASH_SOURCE[0]}
case "$self" in
  /*) ;;
  *) self=$PWD/$self ;;
esac
case "$self" in
  *[[:cntrl:]]*)
    echo 'lanes attach: the path of this script has a control character'
    exit 1
    ;;
esac
cmd="env LANES_ATTACH_HERE=1 /bin/bash $(sq "$self") $(sq "$lane")"
if [ "$(LC_ALL=C; printf '%s' "${#cmd}")" -gt 1000 ]; then
  echo 'lanes attach: the lane name or the path of this script is too long to type into a terminal'
  exit 1
fi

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
