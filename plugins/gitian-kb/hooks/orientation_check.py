#!/usr/bin/env python3
"""orientation_check.py -- PreToolUse hook: one line of advice before a session's first file edit,
and the count of every edit.

Invoked by orientation-check.sh on matcher "Edit|Write|NotebookEdit". Guards against a session's
first file mutation happening before any gitian KB read: if this session has zero gitianReads
recorded and the "orientation" flag hasn't fired yet, it adds advice once, pointing at a
kb-librarian dispatch (file_intents/search/neighbors) -- in-flight plans elsewhere may already claim
the paths about to be touched. A session that has done even one gitian read never sees this, from
the very first mutation onward -- and a BACKGROUND librarian's reads count, since harvest.py records
a subagent's MCP traffic under the parent's session id.

A write that is NOT the user's work is exempt entirely: scratch space (/tmp, $TMPDIR, the macOS
spellings under /private -- where Claude Code's own scratchpad lives) and Claude Code's EPHEMERAL
state -- <config>/projects/ (agent memory, transcripts) and <config>/plans/, where <config> is
$CLAUDE_CONFIG_DIR or ~/.claude. No in-flight plan can claim such a path, so nudging it taught
agents that the nudge is noise. It neither fires the flag nor counts as an edit (the activity ledger
counts edits, and three of them are enough for a checkpoint: a session that only drafted temp files
was being blocked at turn end over `/tmp (no GitHub remote): 3 file edits`), so the first REAL
mutation still gets the nudge. The list is ephemeral.py's, shared with the Bash hook, and an
allowlist on purpose: <config>/plugins, agents, skills and commands are AUTHORED source, and a
session whose whole task is editing a plugin there must still be nudged. A relative target is
resolved against the payload's cwd first; the match is lexical (`..` folded, symlinks not followed),
which is fine for an advisory nudge.

It NEVER BLOCKS. The advice is PreToolUse `hookSpecificOutput.additionalContext` with no
`permissionDecision`, so the edit proceeds through the normal permission flow and the advice lands
beside its result (it is never `allow`, which would skip the user's permission prompts). It used to
deny the first mutation once and rely on an identical re-send, which is the same "advisory check
that blocks" failure the publish lint had. The mutation it fires on therefore counts as an edit like
any other.

Every counted mutation is one edit in the activity ledger's per-minute bucket for the repo the
target lives in, plus the legacy `edits` counter (ledger.count_edit). The target is the resolved
absolute path, so a relative one counts where it really is, and a NotebookEdit's `notebook_path`
counts like an Edit's `file_path`.

Inside a DELEGATED session (the payload carries `agent_id`, set only when a hook fires inside a
subagent) it stays silent: the advice is "dispatch kb-librarian", which a subagent has no tool for.
The edit is still counted, and the flag is left unspent for the primary.

Cheap by design: Claude Code waits for this hook before EVERY edit, so all of it is one Python
process and one locked write of the state file. Git is asked for the repo the advice names only when
the advice fires, after the lock is released: the lock serializes every hook of every session on the
machine and must never wait on git.

Fail-open on every path: bad/garbage/empty stdin, a missing session_id or any state-substrate
failure (corrupt/unwritable state file) fall through to silence -- advice is only ever emitted when
this very call set the flag and the state file took it.

Run directly: python3 orientation_check.py < pre_tool_use_envelope.json
Tests: plugins/gitian-kb/hooks/tests/test_orientation.py (drives it via orientation-check.sh, end to
end).
"""

import json
import re
import subprocess
import sys

# orientation_check.py always runs as a script file (never `python3 -c ...`), so Python has already
# put its own directory at sys.path[0] -- the sibling imports resolve directly (the same convention
# harvest.py documents).
import ephemeral
import ledger as ledger_mod

ORIENTATION_FLAG = "orientation"
GIT_TIMEOUT_SECONDS = 2.0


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


def _text(fields, *names):
    """The first of `names` holding a non-empty string in `fields`, else ""."""
    for name in names:
        value = fields.get(name)
        if isinstance(value, str) and value:
            return value
    return ""


def _target(payload, cwd):
    """The file about to change, absolute (against the payload's cwd); "" for a malformed payload,
    which is still counted, just not attributed to a repo."""
    tool_input = payload.get("tool_input")
    target = _text(tool_input if isinstance(tool_input, dict) else {}, "file_path", "notebook_path")
    if target and not target.startswith("/"):
        target = (cwd[:-1] if cwd.endswith("/") else cwd) + "/" + target
    return target


def _spend_flag(session):
    """Set the orientation flag of a session with zero KB reads; True only when this call set it.
    Only an absent count or a plain 0 is zero reads: an odd one fails open, as already read."""
    reads = session["gitianReads"]
    flags = session["flags"]
    if reads is not None and (reads if isinstance(reads, str) else json.dumps(reads)) not in ("", "0"):
        return False
    if not isinstance(flags, dict) or flags.get(ORIENTATION_FLAG) is True:
        return False
    flags[ORIENTATION_FLAG] = True
    return True


def _origin_repo(cwd):
    """`owner/name` of the checkout at `cwd`, with session-context.sh's own reductions, so both name
    a repo the same way. "" unless it reduces to a clean single pair (subgroups and malformed URLs
    aren't safe to hand the model)."""
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "remote", "get-url", "origin"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except Exception:
        return ""
    candidate = re.sub(r"^git@([^:]+):", r"https://\1/", proc.stdout.rstrip("\n"))
    candidate = re.sub(r"\.git$", "", candidate)
    candidate = re.sub(r"^[a-z]+://[^/]+/", "", candidate)
    return candidate if candidate.count("/") == 1 else ""


def _advice(cwd):
    repo = _origin_repo(cwd)
    return (
        "gitian-kb orientation (advisory -- the call was not blocked): this was the session's first "
        "file mutation with zero gitian KB reads so far. In-flight plans elsewhere may already claim "
        "these paths; a background `kb-librarian` dispatch for an orientation digest (`file_intents`"
        + (" on " + repo if repo else "")
        + " plus `search`/`neighbors` for the task topic) would show them before further edits. Fires "
        "once per session."
    )


def main():
    payload = _parse_stdin()
    sid = _text(payload, "session_id")
    if not sid:
        return
    cwd = _text(payload, "cwd") or "."
    target = _target(payload, cwd)
    if target and ephemeral.is_ephemeral(target):
        return
    delegated = bool(_text(payload, "agent_id"))
    repo, where = ledger_mod.locate(target)
    now = ledger_mod.utcnow()

    def apply(session):
        fires = not delegated and _spend_flag(session)
        ledger_mod.count_edit(session, now, repo=repo, where=where)
        return fires

    if not ledger_mod.mutate_session(sid, apply):
        return
    # No permissionDecision: the edit is neither blocked nor pre-approved (see the docstring).
    output = {"hookEventName": "PreToolUse", "additionalContext": _advice(cwd)}
    sys.stdout.write(
        json.dumps({"hookSpecificOutput": output}, separators=(",", ":"), ensure_ascii=False)
    )
    sys.stdout.write("\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # fail-open: never a traceback, never a non-zero exit
    sys.exit(0)
