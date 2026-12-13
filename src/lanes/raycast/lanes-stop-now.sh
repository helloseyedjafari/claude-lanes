#!/bin/bash
# @raycast.schemaVersion 1
# @raycast.title Lanes Stop Now
# @raycast.mode compact
# @raycast.packageName lanes
# @raycast.icon 🛑
# @raycast.description Kill every lane's session at once; unfinished runs are lost
# @raycast.needsConfirmation true
export PATH=@@PATH@@
@@ENV@@
LANES=@@LANES@@

# Show what lanes said, then one line for Raycast's toast.
out=$("$LANES" stop --now 2>&1)
rc=$?
printf '%s\n' "$out"
if [ "$rc" -ne 0 ]; then
  last=$(printf '%s\n' "$out" | grep -v '^[[:space:]]*$' | tail -n 1)
  printf 'lanes stop --now failed: %s\n' "${last:-exit status $rc}"
  exit 1
fi
echo 'lanes stopped'
