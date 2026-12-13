#!/bin/bash
# @raycast.schemaVersion 1
# @raycast.title Lanes Resume
# @raycast.mode compact
# @raycast.packageName lanes
# @raycast.icon ⏯️
# @raycast.description Resume a paused lane or project
# @raycast.argument1 { "type": "text", "placeholder": "lane or project" }
export PATH=@@PATH@@
@@ENV@@
LANES=@@LANES@@

# The argument is one word, whatever is in it: `--` keeps one that starts with a dash from being
# read as an option. Errors go to stdout too, for Raycast's toast.
out=$("$LANES" resume -- "$1" 2>&1)
rc=$?
printf '%s\n' "$out"
exit "$rc"
