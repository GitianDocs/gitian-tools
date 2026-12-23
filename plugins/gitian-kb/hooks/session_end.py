#!/usr/bin/env python3
"""session_end.py -- how the work of a session that /clear ends reaches the session that follows it.

`/clear` empties the conversation, not the work it did, and everything this plugin remembers is keyed
by session id -- but Claude Code ends the session it clears and starts one with a NEW id. So the
activity ledger, the pull requests being watched for a merge and the times of the last nudges have to
be carried across, or nobody is told what the emptied conversation left unwritten and a merge that
lands later is never noticed. The two halves live here:

  leave      this hook, invoked by session-end.sh on SessionEnd with reason "clear": marks the
             session as the one this Claude Code process has just left (`sessions.<sid>.cleared`).
  take_over  session_digest.py, on the SessionStart with source "clear" that follows: moves that
             session's record to the new id. From there it is this session's own: the text names
             what is open once, the ledger starts over, the watch goes on (ledger.reset_for_clear).

The mark is matched by CLAUDE_PID, the Claude Code process that starts both hooks, and never by the
project: two sessions can be open in one project, and each has to get its own work back. It is good
for HANDOVER_WINDOW only, because the start follows the end at once and a process id is used again. A
Claude Code that does not name its process, no mark or an old one: nothing moves. MOVED, not copied,
so that going back to the old session does not list the same work a second time.

RECORD-ONLY: it prints nothing, ever, and a delegated session (`agent_id` / `agent_type` in the
payload) hands nothing over. Claude Code gives every SessionEnd hook together 1.5 s, which a plugin
cannot raise: one process, no question to git, at most one locked write.

Fail-open, always: bad stdin, a missing session id, a corrupt or unwritable state file or any other
error is swallowed by the top-level guard below and the process exits 0 having printed nothing.

Run directly: CLAUDE_PID=1 python3 session_end.py < session_end_envelope.json
Tests: plugins/gitian-kb/hooks/tests/test_session_end.py (drives both halves via hooks.json).
"""

import json
import os
import sys
from datetime import timedelta

# session_end.py always runs as a script file or is imported by a sibling hook script, so this
# directory is already on sys.path (the same convention harvest.py documents).
import ledger as ledger_mod
import state as state_mod

HANDOVER_WINDOW = timedelta(minutes=2)
CARRIED = ("ledger", "watch", "nudges")


def _parse_stdin():
    """Read the whole hook-input envelope. Unparsable/non-object stdin -> {}."""
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    return payload


def leave(sid):
    """Mark `sid` as the session this Claude Code process has just left, when it has something to
    hand over."""
    pid = os.environ.get("CLAUDE_PID")
    before = ledger_mod.read_session(sid)
    if not pid or not any(before.get(key) for key in CARRIED):
        return
    mark = {"pid": pid, "at": ledger_mod.iso(ledger_mod.utcnow())}
    ledger_mod.mutate_session(sid, lambda session: session.update(cleared=mark))


def _just_left(sessions, pid, now):
    """The id of the session the process `pid` has just left, or None: none is marked, the mark is
    another process's, or it is older than HANDOVER_WINDOW."""
    latest = None
    for sid, session in sessions.items():
        mark = session.get("cleared") if isinstance(session, dict) else None
        if not isinstance(mark, dict) or mark.get("pid") != pid:
            continue
        at = ledger_mod.parse_iso(mark.get("at"))
        if at is None or not timedelta(0) <= now - at <= HANDOVER_WINDOW:
            continue
        if latest is None or at > latest[0]:
            latest = (at, sid)
    return latest[1] if latest else None


def take_over(sid):
    """Move what the session this process has just left still has open to `sid`. Never raises."""
    pid = os.environ.get("CLAUDE_PID")
    if not sid or not pid:
        return
    path = state_mod.state_path()
    now = ledger_mod.utcnow()

    def mutate():
        state = state_mod.load(path)
        sessions = state["sessions"]
        left = _just_left(sessions, pid, now)
        if left is None or left == sid:
            return
        old = sessions[left]
        new = sessions.get(sid)
        new = sessions[sid] = state_mod.ensure_session_shape(new if isinstance(new, dict) else {})
        for key in CARRIED:
            if old.get(key) and not new.get(key):
                new[key] = old.pop(key)
        del old["cleared"]
        new["updatedAt"] = state_mod.now_iso()
        state_mod.save(path, state_mod.finalize(state))

    try:
        if _just_left(state_mod.load(path)["sessions"], pid, now):  # else no lock and no write
            state_mod.with_lock(path, mutate)
    except Exception:
        pass


def main():
    payload = _parse_stdin()
    if payload.get("reason") != "clear" or payload.get("agent_id") or payload.get("agent_type"):
        return
    leave(payload.get("session_id"))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # fail-open: never a traceback, never a non-zero exit, never output
    sys.exit(0)
