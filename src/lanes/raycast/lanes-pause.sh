#!/bin/bash
# @raycast.schemaVersion 1
# @raycast.title Lanes Pause
# @raycast.mode compact
# @raycast.packageName lanes
# @raycast.icon ⏸️
# @raycast.description Pause a lane or project after its current run
# @raycast.argument1 { "type": "text", "placeholder": "lane or project" }
export PATH=@@PATH@@
@@ENV@@
LANES=@@LANES@@

# The argument is one word, whatever is in it: `--` keeps one that starts with a dash from being
# read as an option. Errors go to stdout too, for Raycast's toast.
out=$("$LANES" pause -- "$1" 2>&1)
rc=$?
printf '%s\n' "$out"
exit "$rc"
