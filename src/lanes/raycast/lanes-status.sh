#!/bin/bash
# @raycast.schemaVersion 1
# @raycast.title Lanes Status
# @raycast.mode fullOutput
# @raycast.packageName lanes
# @raycast.icon 📋
# @raycast.description Every lane and the manager: state, how long, a note
export PATH=@@PATH@@
@@ENV@@
LANES=@@LANES@@

exec "$LANES" status "$@"
