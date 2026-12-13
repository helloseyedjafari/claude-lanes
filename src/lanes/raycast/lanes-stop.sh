#!/bin/bash
# @raycast.schemaVersion 1
# @raycast.title Lanes Stop
# @raycast.mode compact
# @raycast.packageName lanes
# @raycast.icon ⏹️
# @raycast.description Stop every lane after its current run, then the manager and the daemon
export PATH=@@PATH@@
@@ENV@@
LANES=@@LANES@@

# Show what lanes said, then one line for Raycast's toast.
out=$("$LANES" stop 2>&1)
rc=$?
printf '%s\n' "$out"
if [ "$rc" -ne 0 ]; then
  last=$(printf '%s\n' "$out" | grep -v '^[[:space:]]*$' | tail -n 1)
  printf 'lanes stop failed: %s\n' "${last:-exit status $rc}"
  exit 1
fi
echo 'lanes stopping: each lane stops after its current run'
