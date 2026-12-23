#!/usr/bin/env python3
"""Unit tests for session_end.py: how the work of a session that /clear ends reaches the session
Claude Code starts in its place.

`/clear` is two hook events from one Claude Code process: SessionEnd (reason "clear") for the session
it leaves, then SessionStart (source "clear") for a new one with a NEW id. These drive both the way
Claude Code does, through whatever hooks.json registers for the event, with GITIAN_KB_STATE_FILE
pointed at a fresh tempdir per test. What the text says is test_session_context.py's; that a merge
is still noticed after a /clear is test_invariant.py's.

Runnable directly: python3 plugins/gitian-kb/hooks/tests/test_session_end.py
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent.parent
SESSION_END_SH = HOOKS_DIR / "session-end.sh"

PID = "4242"  # the Claude Code process: the same one before and after a /clear
TRANSCRIPT = "/tmp/first-conversation.jsonl"


def ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def worked(text="Settle the retry policy", number=7):
    """A session with one unwritten commit, one pull request being watched, and a live scribe."""
    return {
        "ledger": {
            "events": [
                {
                    "at": ago(minutes=180),
                    "kind": "commit",
                    "repo": "acme/api",
                    "ref": "abc1234",
                    "text": text,
                }
            ],
            "edits": [],
            "transcript": TRANSCRIPT,
            "scribeIds": ["scribe-1"],
        },
        "watch": [
            {"repo": "acme/web", "number": number, "why": "opened", "addedAt": ago(hours=1)}
        ],
        "nudges": {"at": ago(hours=5)},
        "updatedAt": ago(minutes=1),
    }


class SessionEndTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="gks-session-end-test-")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.state_file = os.path.join(self.tmpdir, "nested", "state.json")
        self.env = dict(os.environ)
        self.env.pop("GITIAN_KB_URL", None)
        self.env.update(
            {
                "GITIAN_KB_STATE_FILE": self.state_file,
                "CLAUDE_PLUGIN_ROOT": str(HOOKS_DIR.parent),
                "CLAUDE_PROJECT_DIR": self.tmpdir,  # not a git repo: no `gh` question either
                "CLAUDE_PID": PID,
                "GITIAN_KB_MARKETPLACES_FILE": os.path.join(self.tmpdir, "no-such-file.json"),
            }
        )

    def seed(self, **sessions):
        os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump({"schemaVersion": 1, "servers": {}, "sessions": sessions}, fh)

    def state(self):
        with open(self.state_file, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def session(self, sid):
        return self.state()["sessions"].get(sid, {})

    def watched(self, sid):
        return [(w["repo"], w["number"]) for w in self.session(sid).get("watch", [])]

    def events(self, sid):
        return [e["text"] for e in self.session(sid).get("ledger", {}).get("events", [])]

    def run_registered(self, event, value, payload, pid=PID):
        """Run what hooks.json has Claude Code run for this event; what each printed."""
        with open(HOOKS_DIR / "hooks.json", "r", encoding="utf-8") as fh:
            groups = json.load(fh)["hooks"].get(event, [])
        env = dict(self.env, CLAUDE_PID=pid)
        if pid is None:
            del env["CLAUDE_PID"]
        printed = []
        for group in groups:
            if group.get("matcher", "*") not in ("*", value):
                continue
            for hook in group["hooks"]:
                proc = subprocess.run(
                    ["sh", "-c", hook["command"]],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=20,
                )
                self.assertEqual((proc.returncode, proc.stderr), (0, ""))
                printed.append(proc.stdout)
        return printed

    def end(self, sid, reason="clear", pid=PID, **who):
        payload = {
            "session_id": sid,
            "transcript_path": TRANSCRIPT,
            "cwd": self.tmpdir,
            "hook_event_name": "SessionEnd",
            "reason": reason,
        }
        payload.update(who)
        for printed in self.run_registered("SessionEnd", reason, payload, pid):
            self.assertEqual(printed, "")

    def start(self, sid, source="clear", pid=PID, **who):
        payload = {
            "session_id": sid,
            "cwd": self.tmpdir,
            "hook_event_name": "SessionStart",
            "source": source,
        }
        payload.update(who)
        (printed,) = self.run_registered("SessionStart", source, payload, pid)
        return json.loads(printed)["hookSpecificOutput"]["additionalContext"]

    def clear(self, old, new, pid=PID):
        self.end(old, pid=pid)
        return self.start(new, pid=pid)


class ClearHandsOver(SessionEndTestCase):
    def test_what_the_cleared_session_left_is_named_once_and_its_watch_goes_on(self):
        self.seed(old=worked())
        context = self.clear("old", "new")
        self.assertIn("before /clear, this session left activity since ", context)
        self.assertIn("Settle the retry policy", context)
        self.assertIn("with the transcript %s." % TRANSCRIPT, context)

        # From here on it is the new session's record: the ledger started over, the pull request
        # still watched, the scribe still known.
        self.assertEqual(self.watched("new"), [("acme/web", 7)])
        self.assertEqual(self.events("new"), [])
        self.assertEqual(self.session("new")["ledger"]["scribeIds"], ["scribe-1"])

        # Once: neither a second /clear nor a return to the old session lists it again.
        self.assertNotIn("no KB write covers", self.clear("new", "newer"))
        self.assertEqual(self.watched("newer"), [("acme/web", 7)])
        self.assertNotIn("no KB write covers", self.start("old", "resume"))
        self.assertEqual(self.watched("old"), [])

    def test_a_record_with_nothing_to_say_yet_moves_in_silence(self):
        quiet = worked()
        quiet["ledger"]["events"][0]["kind"] = "ruling"  # listed at a checkpoint, never its cause
        self.seed(old=quiet)
        self.assertNotIn("before /clear", self.clear("old", "new"))
        self.assertEqual(self.events("new"), ["Settle the retry policy"])
        self.assertEqual(self.watched("new"), [("acme/web", 7)])
        self.assertEqual(self.session("new")["nudges"], quiet["nudges"])

    def test_two_sessions_of_one_project_each_get_their_own_work_back(self):
        self.seed(one=worked("The first terminal", 1), two=worked("The second terminal", 2))
        self.end("one", pid="100")
        self.end("two", pid="200")
        context = self.start("two-again", pid="200")
        self.assertIn("The second terminal", context)
        self.assertNotIn("The first terminal", context)
        context = self.start("one-again", pid="100")
        self.assertIn("The first terminal", context)
        self.assertEqual((self.watched("one-again"), self.watched("two-again")),
                         ([("acme/web", 1)], [("acme/web", 2)]))


class NothingMoves(SessionEndTestCase):
    def assert_left_alone(self, context):
        self.assertNotIn("before /clear", context)
        self.assertEqual(self.watched("new"), [])
        self.assertEqual(self.events("new"), [])
        self.assertEqual(self.watched("old"), [("acme/web", 7)])
        self.assertEqual(self.events("old"), ["Settle the retry policy"])

    def test_for_another_process_or_for_one_that_does_not_say_which_it_is(self):
        for ended, started in ((PID, "4243"), (PID, None), (None, PID), (None, None), ("", "")):
            with self.subTest(ended=ended, started=started):
                self.seed(old=worked())
                self.end("old", pid=ended)
                self.assert_left_alone(self.start("new", pid=started))

    def test_once_the_note_is_old(self):
        # A process id is used again: a start that does not follow the end at once is another's.
        self.seed(old=worked())
        self.end("old")
        state = self.state()
        note = state["sessions"]["old"]["cleared"]
        for at in (ago(minutes=5), "2099-01-01T00:00:00Z", "yesterday", None):
            with self.subTest(at=at):
                state["sessions"]["old"]["cleared"] = dict(note, at=at)
                self.seed(**state["sessions"])
                self.assert_left_alone(self.start("new"))

    def test_when_the_session_ended_for_any_other_reason(self):
        for reason in ("logout", "prompt_input_exit", "resume", "other", "", None):
            with self.subTest(reason=reason):
                self.seed(old=worked())
                before = self.state()
                # Past the matcher too: the script itself reads the reason.
                payload = {"session_id": "old", "hook_event_name": "SessionEnd", "reason": reason}
                self.run_script(payload)
                self.assertEqual(self.state(), before)
                self.assert_left_alone(self.start("new"))

    def test_for_a_delegated_session(self):
        for who in ({"agent_id": "agent-1"}, {"agent_type": "kb-scribe"}):
            with self.subTest(who=who):
                self.seed(old=worked())
                before = self.state()
                self.end("old", **who)
                self.assertEqual(self.state(), before)
                # Nor is a delegated start told what the primary left.
                self.end("old")
                self.assertNotIn("before /clear", self.start("new", **who))
                self.assertEqual(self.watched("old"), [("acme/web", 7)])

    def test_when_there_is_nothing_to_hand_over_nothing_is_written(self):
        self.end("never-seen")
        self.assertFalse(os.path.exists(self.state_file))
        self.seed(old={"ledger": {}, "watch": [], "nudges": {}, "updatedAt": ago(minutes=1)})
        before = self.state()
        self.end("old")
        self.assertEqual(self.state(), before)

    def test_odd_input_is_silent_and_writes_nothing(self):
        for payload in ("", "not json", "[1]", "{}", {"reason": "clear"},
                        {"reason": "clear", "session_id": 5}):
            with self.subTest(payload=payload):
                self.run_script(payload)
                self.assertFalse(os.path.exists(self.state_file))

    def run_script(self, payload):
        proc = subprocess.run(
            ["sh", str(SESSION_END_SH)],
            input=payload if isinstance(payload, str) else json.dumps(payload),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=20,
        )
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
