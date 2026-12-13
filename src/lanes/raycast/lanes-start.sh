#!/bin/bash
# @raycast.schemaVersion 1
# @raycast.title Lanes Start
# @raycast.mode compact
# @raycast.packageName lanes
# @raycast.icon ▶️
# @raycast.description Start the lanes daemon, or the stopped lanes of a running one (asks what to do with your open Claude sessions)
export PATH=@@PATH@@
@@ENV@@
LANES=@@LANES@@

# Raycast has no terminal to ask in, so `--dialog` has lanes ask in a macOS dialog what to do with
# your own Claude sessions that are open in a lane's repo. Show what lanes said, then one line for
# Raycast's toast. Raycast shows only that last line, so when a dialog failed or got no answer (the
# lane then waits for your session) the line says so.
out=$("$LANES" start --dialog 2>&1)
rc=$?
printf '%s\n' "$out"
if [ "$rc" -ne 0 ]; then
  last=$(printf '%s\n' "$out" | grep -v '^[[:space:]]*$' | tail -n 1)
  printf 'lanes start failed: %s\n' "${last:-exit status $rc}"
  exit 1
fi
if printf '%s\n' "$out" | grep -Eq ': (the dialog failed|no answer in 10 minutes); lanes waits'; then
  echo 'lanes started; a lane waits for your session (no answer): see Lanes Status'
else
  echo 'lanes started'
fi
