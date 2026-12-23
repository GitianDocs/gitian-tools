#!/bin/sh
# session-end.sh -- SessionEnd hook for the gitian-kb plugin: when /clear ends a session, mark it so
# that the session Claude Code starts in its place, under a NEW id, takes over its unwritten activity
# and the pull requests it watches (see session_end.py). RECORD-ONLY: it prints nothing, ever.
#
# Registered with matcher "clear", but that matcher is only a coarse pre-filter -- session_end.py
# re-checks the reason itself. All JSON handling happens in one python3 invocation; this script never
# reads stdin itself -- it runs session_end.py as a child process (not `exec`, so this script's own
# `exit 0` below still runs after) with stdin passed straight through, unread and unmodified (mirrors
# harvest.sh).
#
# Fail-open: session_end.py never raises past its own top-level guard and always exits 0. This
# wrapper only needs its own guard around resolving its directory (to find the script); if that
# fails, or the script or python3 itself is missing, it still exits 0 silently.
set -u

# shellcheck disable=SC1007 # "CDPATH= cd" is a deliberate prefix assignment, not a typo.
d=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd) || exit 0
[ -f "$d/session_end.py" ] || exit 0

python3 "$d/session_end.py" 2>/dev/null
exit 0
