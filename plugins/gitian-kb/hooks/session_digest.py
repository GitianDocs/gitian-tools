#!/usr/bin/env python3
"""session_digest.py -- SessionStart source-profile text for the gitian-kb plugin's nudge layer.

Invoked by session-context.sh as `python3 session_digest.py <source> <session_id> [<pr_url>]` on
every non-delegated SessionStart. Computes the source-profile-dependent text that isn't part of the
otherwise-static context session-context.sh already builds:

  - startup: nothing. The vocab digest that used to go here is retired:
    kb-scribe reads the vocabulary itself before it links or mints a topic, so injecting up to 25
    "- slug - description (degree N)" lines into the PRIMARY paid for a read the primary no longer
    makes. The lastSeenVocabRev stamping below is unaffected.
  - resume: zero, one, or both of -- (a) a line noting which KBs' vocab revisions moved past what
    this session last saw of each, pointing at a kb-librarian vocab-delta refresh before the next
    brief (the librarian, not the primary, is what reads the vocabulary now), and (b) a line
    noting the session record is stale (>STALE_SESSION_HOURS old), as a nudge that the journal
    is a per-day running record and a journal brief now likely starts a new day's entry.
  - resume / compact / clear, when the session's activity ledger (ledger.py) holds open qualifying
    activity that no KB write covers: that activity, as `- ...` lines under a source-specific
    head. resume asks for a brief from the list; compact asks to fold it into the handoff brief
    session-context.sh has just directed (this text lands after that directive); clear is the last
    place the work of the conversation /clear has emptied can be named, so it also hands
    over the transcript to brief from and then starts the ledger over (ledger.reset_for_clear). That
    ledger was the cleared session's: this one has a new id and takes the record over first
    (session_end.take_over). Each sets nudges.at, so the next checkpoint reports only what is new.
    Nothing open, nothing said.

Every source also puts the branch's open pull request (the optional third argument,
session-context.sh's `open_pr` URL) on the session's watch, why "branch", so a merge made on GitHub
long after the last local command is noticed by a later Stop checkpoint.

An unrecognized/missing source is treated like startup. Every source, after computing its text,
best-effort stamps sessions.<sid>.lastSeenVocabRev[server_key][kb_key] with the cache's current
vocabRev of that KB -- this session has now seen the digest/delta, so its notion of "vocab I've
seen" should track the cache. It does so for the connection's default KB and for each KB the
session already saw. Every KB counts its own vocabulary (state.py's kb_record), so a counter is
only ever compared with an earlier one of the same KB.

State is read via state.load() unlocked (a point-in-time read for display text needs no lock);
the vocab stamp goes through state.with_lock(), same read-modify-write shape as state.py's own
mutating subcommands (see _record_seen_vocab_revs), and everything the ledger pass does -- watch,
text, nudge mark, /clear reset -- is ONE ledger.mutate_session. The resume lines read the
unlocked snapshot taken before either write, since every write refreshes the `updatedAt` the
staleness line measures. The server's state key comes from server_url.py, the module every hook
learns its server from, so this lands on the key harvest.py wrote.

Output contract: a single already-JSON-escaped text fragment -- real newlines rendered as the
literal two-character `\\n` escape sequence, matching session-context.sh's own convention of
building its context string out of literal `\n` sequences rather than actual newline bytes --
ready for direct concatenation onto the additionalContext value session-context.sh is building.
Every line is escaped, ledger lines included: a commit subject or pull request title is text
somebody else chose and may carry a backslash. Empty stdout (no trailing newline of its own
either) when there is nothing to add.

Fail-open, silent-always: any exception anywhere is swallowed by the top-level guard in
`__main__` below and the process always exits 0 with no partial output -- session-context.sh's
own static context (RAG directive included) is built independently of this script and is never
affected by a failure here. A failure inside the ledger pass alone costs only its text and watch.

Run directly: python3 session_digest.py startup sess-123 [https://github.com/o/n/pull/7]
Tests: plugins/gitian-kb/hooks/tests/test_session_context.py (drives session-context.sh end to
end, which in turn shells out to this script).
"""

import json
import sys
from datetime import datetime, timezone

# session_digest.py always runs as a script file (never `python3 -c ...`), so Python has already
# put its own directory at sys.path[0] -- `import state` resolves state.py as a sibling module,
# same as harvest.py does (see its own docstring for the same note).
import ledger as ledger_mod
import plugin_update
import server_url
import session_end
import state as state_mod

STALE_SESSION_HOURS = 12
KNOWN_SOURCES = ("startup", "resume", "clear", "compact")
# The sources whose text is the ledger: a fresh startup has no work to carry over.
LEDGER_SOURCES = ("resume", "compact", "clear")


def _parse_iso(value):
    """Best-effort ISO-8601 parse (accepts 'Z' or explicit offsets); None on anything unparsable.
    Mirrors state.py's own private _parse_iso -- duplicated rather than imported since it isn't
    part of state.py's documented importable surface."""
    if not isinstance(value, str) or not value:
        return None
    try:
        candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.fromisoformat(candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _as_number(value):
    """value if it's a real int/float (bool excluded), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _fmt_number(value):
    """Render a stored numeric field without a spurious '.0' when it's a whole float."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)


def _escape(text):
    """JSON-escape TEXT for direct embedding in a JSON string value -- real newlines become the
    literal two-char `\\n` escape, quotes/backslashes escaped, matching how session-context.sh's
    own json_escape() prepares dynamic values before interpolation."""
    return json.dumps(text)[1:-1]


def _seen_vocab_revs(session, server_key):
    """Read sessions.<sid>.lastSeenVocabRev[server_key] -- `{kb_key: vocab_rev}` (see state.py's
    _SESSION_DEFAULTS). Missing at any level -- never seen yet, or a legacy bare-scalar value
    written before this keying existed -- reads as no prior baseline for any KB."""
    last_seen = session.get("lastSeenVocabRev")
    bucket = last_seen.get(server_key) if isinstance(last_seen, dict) else None
    bucket = bucket if isinstance(bucket, dict) else {}
    return {kb: rev for kb, rev in bucket.items() if _as_number(rev) is not None}


def _cached_vocab_revs(server, kbs):
    """`{kb_key: vocab_rev}` for those of `kbs` whose counter the cache knows."""
    revs = {kb: _as_number(state_mod.kb_record(server, kb).get("vocabRev")) for kb in kbs}
    return {kb: rev for kb, rev in revs.items() if rev is not None}


def _resume_text(server, session, server_key):
    """Resume-only delta/staleness lines -- zero, one, or both, each independent of the other."""
    lines = []

    # Only the KBs this session has seen a vocab_rev of: for any other there is no prior baseline
    # to say it "moved" from, so stay silent rather than print a confusing "None -> 5".
    seen = _seen_vocab_revs(session, server_key)
    cached = _cached_vocab_revs(server, seen)
    default = state_mod.default_kb_key(server)
    moved = [
        "%svocab_rev %s -> %s"
        % ("" if kb == default else kb + " ", _fmt_number(seen[kb]), _fmt_number(cached[kb]))
        for kb in sorted(cached, key=lambda key: (key != default, key))
        if cached[kb] > seen[kb]
    ]
    if moved:
        lines.append(
            "KB vocabulary moved since you last looked (%s) -- dispatch kb-librarian for a "
            "vocab-delta refresh before your next brief." % "; ".join(moved)
        )

    updated_at = _parse_iso(session.get("updatedAt"))
    if updated_at is not None:
        age_hours = (datetime.now(timezone.utc) - updated_at).total_seconds() / 3600.0
        if age_hours > STALE_SESSION_HOURS:
            lines.append(
                "This session's KB activity is over %dh old -- the journal is a per-day "
                "running record, so a journal brief now likely starts a new day's entry."
                % STALE_SESSION_HOURS
            )

    if not lines:
        return None
    return "\n".join(lines)


def _record_seen_vocab_revs(sid, server_key, revs):
    """Best-effort: stamp sessions.<sid>.lastSeenVocabRev[server_key] with `revs`
    (`{kb_key: vocab_rev}`) under the state lock -- the same read-modify-write shape as state.py's
    own mutating subcommands. No-op without a sid or a known vocab_rev. A higher number in the
    session gives way too: harvest.py never leaves a session ahead of the cache, so that one was
    another KB's, from when a server had a single counter."""
    if not sid or not revs:
        return
    path = state_mod.state_path()

    def mutate():
        state = state_mod.load(path)
        sessions = state.setdefault("sessions", {})
        session = sessions.get(sid)
        if not isinstance(session, dict):
            session = {}
            sessions[sid] = session
        state_mod.ensure_session_shape(session)
        last_seen = session.get("lastSeenVocabRev")
        last_seen = last_seen if isinstance(last_seen, dict) else {}
        last_seen[server_key] = {**_seen_vocab_revs(session, server_key), **revs}
        session["lastSeenVocabRev"] = last_seen
        session["updatedAt"] = state_mod.now_iso()
        state_mod.save(path, state_mod.finalize(state))

    state_mod.with_lock(path, mutate)


def _ledger_block(source, session, now):
    """The open ledger activity as text, worded for the SessionStart source. Newline-joined and
    NOT yet escaped; the caller escapes the whole fragment."""
    since = ledger_mod.since_label(session, now)
    lines = ledger_mod.render_lines(session, now)
    if source == "resume":
        head = "gitian-kb: resumed with activity since %s that no KB write covers yet:" % since
        tail = "If any of it clears the bar, brief kb-scribe (background) from this list."
    elif source == "compact":
        head = (
            "Activity since %s that no KB write covers yet -- fold it into that handoff brief:"
            % since
        )
        tail = None
    else:
        head = (
            "gitian-kb: before /clear, this session left activity since %s that no KB write covers:"
            % since
        )
        transcript = ledger_mod.ledger_of(session).get("transcript")
        tail = "If any of it matters, brief kb-scribe (background)" + (
            " with the transcript %s." % transcript if transcript else "."
        )
    return "\n".join([head] + lines + ([tail] if tail else []))


def _ledger_pass(source, sid, pr_url, snapshot):
    """Everything this SessionStart does to the ledger, in ONE locked write: put the branch's open
    pull request on the watch, and -- on resume / compact / clear, with qualifying activity still
    open -- build the text, mark the ledger nudged and, for clear, start it over. Returns the text
    or None. No write at all when there is neither a pull request nor anything open to say,
    judged on the unlocked snapshot."""
    if not sid:
        return None
    repo, number = ledger_mod.parse_pr_url(pr_url) if pr_url else (None, None)
    now = ledger_mod.utcnow()
    speaks = source in LEDGER_SOURCES and ledger_mod.has_open_qualifying(snapshot, now)
    if repo is None and not speaks:
        return None

    def apply(session):
        if repo is not None:
            ledger_mod.add_watch(session, now, repo, number=number, why="branch")
        if not speaks or not ledger_mod.has_open_qualifying(session, now):
            return None
        text = _ledger_block(source, session, now)
        ledger_mod.mark_nudged(session, now)
        if source == "clear":
            ledger_mod.reset_for_clear(session, now)
        return text

    return ledger_mod.mutate_session(sid, apply)


def build(source, sid, pr_url=""):
    """Pure-ish: reads current state (no lock -- see module docstring) and returns the text to
    append, or None. The side effects (recording lastSeenVocabRev, and the ledger pass: watch, nudge
    mark, /clear reset) happen here too, since "has this session now seen the vocabulary's current
    revision / the ledger's open activity" is exactly what this function just decided."""
    if source not in KNOWN_SOURCES:
        source = "startup"

    server_key = server_url.server_key()
    if source == "clear":
        session_end.take_over(sid)
    state = state_mod.load()
    servers = state.get("servers")
    servers = servers if isinstance(servers, dict) else {}
    server = servers.get(server_key)
    server = server if isinstance(server, dict) else {}

    sessions = state.get("sessions")
    sessions = sessions if isinstance(sessions, dict) else {}
    session = sessions.get(sid) if sid else None
    session = session if isinstance(session, dict) else {}

    # Before either write below: every write refreshes the `updatedAt` the staleness line reads.
    text = _resume_text(server, session, server_key) if source == "resume" else None

    up_to_date = {state_mod.default_kb_key(server), *_seen_vocab_revs(session, server_key)}
    _record_seen_vocab_revs(sid, server_key, _cached_vocab_revs(server, up_to_date))

    try:
        ledger_text = _ledger_pass(source, sid, pr_url, session)
    except Exception:
        ledger_text = None  # the watch and the ledger text must never cost the lines below

    # The ledger text leads (on compact it must sit right after the handoff directive it refers
    # to), then the resume lines, then the plugin-update tail on EVERY source: the update nudge
    # from the version the server last advertised (cached by harvest.py -- no network here), then
    # the auto-update hint. Each is independently best-effort and independently bounded (once a day
    # / once a week, per machine); see plugin_update.py.
    lines = [part for part in (ledger_text, text) if part]
    for build_line in (
        lambda: plugin_update.nudge_for(server.get("pluginLatest")),
        plugin_update.autoupdate_hint,
    ):
        try:
            line = build_line()
        except Exception:
            line = None
        if line:
            lines.append(line)

    return "\n".join(lines) if lines else None


def main(argv):
    source = argv[0] if len(argv) > 0 else ""
    sid = argv[1] if len(argv) > 1 else ""
    pr_url = argv[2] if len(argv) > 2 else ""
    text = build(source, sid, pr_url)
    if text:
        # The leading blank-line separator must be the literal two-char `\n` escape sequence
        # TWICE (four characters: \, n, \, n) -- matching session-context.sh's own convention of
        # building its context out of literal `\n` sequences rather than real newline bytes (a
        # real newline byte embedded in a JSON string is invalid; the sh script relies on every
        # section separator already being pre-escaped text, not a control character).
        sys.stdout.write("\\n\\n" + _escape(text))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception:
        pass  # fail-open: never a traceback, never a non-zero exit, never partial output
    sys.exit(0)
