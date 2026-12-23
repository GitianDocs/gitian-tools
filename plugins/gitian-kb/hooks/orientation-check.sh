#!/bin/sh
# orientation-check.sh -- PreToolUse hook for the gitian-kb plugin's nudge layer: advice before a
# session's first file mutation when it has made no gitian KB read yet, and the count of every edit
# in the session's activity ledger (see orientation_check.py for the rules). It never blocks: the
# advice travels as additionalContext, with no permission decision, and a subagent (`agent_id` in the
# payload) hears nothing.
#
# Registered with matcher "Edit|Write|NotebookEdit". Claude Code waits for this hook before EVERY
# edit, so all of its work happens in one python3 invocation. This script never reads stdin itself --
# it runs orientation_check.py as a child process (not `exec`, so this script's own `exit 0` below
# still runs after) with stdin passed straight through, unread and unmodified (mirrors harvest.sh).
#
# Fail-open: orientation_check.py never raises past its own top-level guard and always exits 0. This
# wrapper only needs its own guard around resolving its directory (to find the script); if that
# fails, or the script or python3 itself is missing, it still exits 0 silently.
set -u

# shellcheck disable=SC1007 # "CDPATH= cd" is a deliberate prefix assignment, not a typo.
d=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd) || exit 0
[ -f "$d/orientation_check.py" ] || exit 0

python3 "$d/orientation_check.py" 2>/dev/null
exit 0
