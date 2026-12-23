#!/usr/bin/env python3
"""Unit tests for orientation_check.py, the gitian-kb nudge layer's PreToolUse orientation nudge.

Drives it end to end via `sh orientation-check.sh` (matching how hooks.json invokes it, on matcher
"Edit|Write|NotebookEdit"), with GITIAN_KB_STATE_FILE pointed at a fresh tempdir per test so runs
never touch a real ~/.claude/gitian-kb/state.json and never interfere with each other.

Runnable directly: python3 plugins/gitian-kb/hooks/tests/test_orientation.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from workdirs import make_work_dir  # a checkout outside scratch space: see workdirs.py

HOOKS_DIR = Path(__file__).resolve().parent.parent
ORIENTATION_SH = HOOKS_DIR / "orientation-check.sh"
STATE_PY = HOOKS_DIR / "state.py"


def envelope(tool_name="Edit", tool_input=None, session_id="sess-1", cwd="/tmp"):
    return {
        "session_id": session_id,
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": cwd,
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input if tool_input is not None else {"file_path": "/x"},
    }


class OrientationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="gks-orientation-test-")
        self.state_file = os.path.join(self.tmpdir, "nested", "state.json")
        self.env = dict(os.environ)
        self.env["GITIAN_KB_STATE_FILE"] = self.state_file

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def run_hook(self, payload):
        # payload's own "cwd" JSON field (not this process's real working directory) is what the
        # hook uses for `git -C <cwd> remote get-url origin` -- see RepoClause below.
        input_text = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run(
            ["sh", str(ORIENTATION_SH)],
            input=input_text,
            capture_output=True,
            text=True,
            env=self.env,
            timeout=10,
        )

    def run_state(self, *args, input_text=None):
        return subprocess.run(
            [sys.executable, str(STATE_PY), *args],
            input=input_text,
            capture_output=True,
            text=True,
            env=self.env,
            timeout=10,
        )

    def merge(self, doc):
        proc = self.run_state("merge", input_text=json.dumps(doc))
        self.assertEqual(proc.returncode, 0)
        return proc

    def dump_state(self):
        proc = self.run_state("dump")
        self.assertEqual(proc.returncode, 0)
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def assert_silent(self, proc):
        self.assertEqual(proc.returncode, 0, msg="stdout=%r stderr=%r" % (proc.stdout, proc.stderr))
        self.assertEqual(proc.stdout, "")

    def assert_advised(self, proc):
        """The hook's ONLY output shape: PreToolUse additionalContext and nothing that decides --
        no permissionDecision at all, neither "deny" (an advisory check must not block) nor
        "allow" (that would skip the user's own permission prompts)."""
        self.assertEqual(proc.returncode, 0, msg="stderr=%r" % proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(set(payload), {"hookSpecificOutput"})
        out = payload["hookSpecificOutput"]
        self.assertEqual(set(out), {"hookEventName", "additionalContext"})
        self.assertEqual(out["hookEventName"], "PreToolUse")
        return out["additionalContext"]


class DelegatedSession(OrientationTestCase):
    """Inside a subagent the payload carries `agent_id`. The advice's remedy is "dispatch
    kb-librarian", which a subagent has no tool for, so it stays silent there."""

    def test_a_delegated_sessions_first_mutation_passes_and_still_counts_as_an_edit(self):
        payload = envelope()
        payload["agent_id"] = "agent-123"
        self.assert_silent(self.run_hook(payload))

        session = self.dump_state()["sessions"]["sess-1"]
        self.assertEqual(session["edits"], 1)
        # The flag is left for the primary, whose own first zero-read mutation still gets it.
        self.assertNotIn("orientation", session.get("flags", {}))
        self.assert_advised(self.run_hook(envelope()))


class ZeroReadsFiresOnce(OrientationTestCase):
    def test_first_mutation_with_zero_reads_advises_without_blocking(self):
        proc = self.run_hook(envelope())
        reason = self.assert_advised(proc)
        self.assertIn("file_intents", reason)
        self.assertIn("search", reason)
        self.assertIn("neighbors", reason)
        self.assertIn("advisory", reason.lower())
        self.assertIn("not blocked", reason)
        # Nothing was refused, so there is no re-send to tell the model about.
        self.assertNotIn("re-send", reason.lower())
        # Orientation is a DISPATCH -- the librarian sweeps and hands back a digest; the primary
        # doesn't run the three reads itself.
        self.assertIn("kb-librarian", reason)

        state = self.dump_state()
        session = state["sessions"]["sess-1"]
        self.assertTrue(session["flags"]["orientation"])
        # The call went through, so it counts as an edit like any other.
        self.assertEqual(session.get("edits", 0), 1)

    def test_later_mutations_are_silent_and_every_one_counts(self):
        first = self.run_hook(envelope())
        self.assert_advised(first)

        second = self.run_hook(envelope())
        self.assert_silent(second)

        state = self.dump_state()
        self.assertEqual(state["sessions"]["sess-1"]["edits"], 2)

    def test_fires_at_most_once_across_many_calls(self):
        self.run_hook(envelope())
        for _ in range(3):
            proc = self.run_hook(envelope())
            self.assert_silent(proc)
        state = self.dump_state()
        self.assertEqual(state["sessions"]["sess-1"]["edits"], 4)


class RepoClause(OrientationTestCase):
    def test_derivable_repo_is_named_in_the_reason(self):
        repo_dir = tempfile.mkdtemp(prefix="gks-orientation-repo-")
        try:
            subprocess.run(["git", "init", "-q", repo_dir], check=True)
            subprocess.run(
                ["git", "-C", repo_dir, "remote", "add", "origin", "git@github.com:acme/widgets.git"],
                check=True,
            )
            proc = self.run_hook(envelope(cwd=repo_dir))
            reason = self.assert_advised(proc)
            self.assertIn("acme/widgets", reason)
        finally:
            shutil.rmtree(repo_dir, ignore_errors=True)

    def test_underivable_repo_omits_the_repo_clause(self):
        plain_dir = tempfile.mkdtemp(prefix="gks-orientation-plain-")
        try:
            proc = self.run_hook(envelope(cwd=plain_dir))
            reason = self.assert_advised(proc)
            self.assertIn("file_intents", reason)
            # The intents clause is the span between the dispatch line and the search/neighbors
            # half; with no derivable repo it must carry no "on <owner/name>" tail.
            intents_clause = reason.split("orientation digest (")[1].split(" plus ")[0]
            self.assertNotIn(" on ", intents_clause)
        finally:
            shutil.rmtree(plain_dir, ignore_errors=True)


class EditsLandInTheLedger(OrientationTestCase):
    """Every counted mutation is also an entry in the session's activity ledger, bucketed under the
    repo its TARGET lives in (ledger.count_edit), so the checkpoint nudges can
    name the repos whose edits no KB write covers. The legacy `edits` counter keeps moving with it.
    The session has KB reads recorded, so none of these calls prints any advice."""

    def setUp(self):
        super().setUp()
        self.merge({"sessions": {"sess-1": {"gitianReads": 3}}})

    def checkout(self, remote="git@github.com:acme/widgets.git"):
        # Outside scratch space: an edit under /tmp is not work (ScratchSpaceIsExempt below).
        directory = make_work_dir("gks-orientation-ledger-")
        self.addCleanup(shutil.rmtree, directory, True)
        subprocess.run(["git", "init", "-q", directory], check=True)
        if remote:
            subprocess.run(["git", "-C", directory, "remote", "add", "origin", remote], check=True)
        return directory

    def edit_in(self, directory, name="x", cwd=None, **extra):
        """An Edit envelope for the file `name` inside `directory` (cwd defaults to it)."""
        return envelope(
            tool_input={"file_path": os.path.join(directory, name)}, cwd=cwd or directory, **extra
        )

    def edits(self, sid="sess-1"):
        led = self.dump_state().get("sessions", {}).get(sid, {}).get("ledger", {})
        return [
            {k: v for k, v in bucket.items() if k not in ("min", "at")}
            for bucket in led.get("edits", [])
        ]

    def total(self, sid="sess-1"):
        return sum(bucket["n"] for bucket in self.edits(sid))

    def test_an_edit_is_bucketed_under_the_repo_its_target_lives_in(self):
        repo = self.checkout()
        # cwd is somewhere else entirely: it is the target that decides.
        proc = self.run_hook(
            envelope(tool_input={"file_path": os.path.join(repo, "src", "a.ts")}, cwd="/tmp")
        )
        self.assert_silent(proc)
        self.assertEqual(self.edits(), [{"repo": "acme/widgets", "n": 1}])
        self.assertEqual(self.dump_state()["sessions"]["sess-1"]["edits"], 1)

    def test_a_relative_target_counts_where_it_really_is(self):
        repo = self.checkout()
        self.assert_silent(self.run_hook(envelope(tool_input={"file_path": "src/a.ts"}, cwd=repo)))
        self.assertEqual(self.edits(), [{"repo": "acme/widgets", "n": 1}])

    def test_a_notebook_path_counts_like_a_file_path(self):
        repo = self.checkout()
        proc = self.run_hook(
            envelope(
                tool_name="NotebookEdit",
                tool_input={"notebook_path": os.path.join(repo, "analysis.ipynb")},
                cwd="/tmp",
            )
        )
        self.assert_silent(proc)
        self.assertEqual(self.edits(), [{"repo": "acme/widgets", "n": 1}])

    def test_every_edit_counts_in_the_ledger_and_in_the_legacy_counter(self):
        repo = self.checkout()
        for name in ("a.ts", "b.ts", "c.ts"):
            self.assert_silent(self.run_hook(self.edit_in(repo, name)))
        # A minute boundary may split the buckets; the count must not move.
        self.assertEqual(self.total(), 3)
        self.assertEqual({bucket["repo"] for bucket in self.edits()}, {"acme/widgets"})
        self.assertEqual(self.dump_state()["sessions"]["sess-1"]["edits"], 3)

    def test_edits_in_two_checkouts_are_kept_apart(self):
        widgets = self.checkout()
        gadgets = self.checkout(remote="https://github.com/acme/gadgets.git")
        for directory in (widgets, gadgets, gadgets):
            self.assert_silent(self.run_hook(self.edit_in(directory, cwd="/tmp")))
        counts = {}
        for bucket in self.edits():
            counts[bucket["repo"]] = counts.get(bucket["repo"], 0) + bucket["n"]
        self.assertEqual(counts, {"acme/widgets": 1, "acme/gadgets": 2})

    def test_a_checkout_without_a_remote_is_labelled_by_place_not_by_repo(self):
        plain = self.checkout(remote=None)
        self.assert_silent(self.run_hook(self.edit_in(plain)))
        buckets = self.edits()
        self.assertEqual(len(buckets), 1)
        self.assertNotIn("repo", buckets[0])
        self.assertTrue(buckets[0]["where"])
        self.assertEqual(buckets[0]["n"], 1)

    def test_a_delegated_edit_is_recorded_too(self):
        repo = self.checkout()
        payload = self.edit_in(repo)
        payload["agent_id"] = "agent-123"
        self.assert_silent(self.run_hook(payload))
        self.assertEqual(self.edits(), [{"repo": "acme/widgets", "n": 1}])

    def test_a_payload_without_a_target_is_still_counted_unattributed(self):
        self.assert_silent(self.run_hook(envelope(tool_input={}, cwd="/tmp")))
        self.assertEqual(self.total(), 1)
        self.assertEqual(self.dump_state()["sessions"]["sess-1"]["edits"], 1)

    def test_the_first_edit_of_a_session_with_no_reads_is_recorded_beside_its_advice(self):
        # The advice still fires once, and the edit it fired on is recorded like any other.
        repo = self.checkout()
        proc = self.run_hook(self.edit_in(repo, session_id="fresh"))
        self.assert_advised(proc)
        self.assertEqual(self.edits("fresh"), [{"repo": "acme/widgets", "n": 1}])


class ClaudeEphemeralStateIsExempt(OrientationTestCase):
    """A write into Claude Code's ephemeral state (<config>/projects -- agent memory, transcripts
    -- and <config>/plans) is a path no in-flight plan can claim: silent, flag NOT spent, NOT
    counted as an edit -- so the first real mutation afterwards still gets the nudge. AUTHORED
    source under the same config dir (plugins, agents, skills, commands) is NOT exempt. Scratch
    space is the other half of the same list: ScratchSpaceIsExempt below."""

    def setUp(self):
        super().setUp()
        # The fake home sits outside scratch space, so that what makes a path exempt here is the
        # config directory it is under and never the tempdir it happens to be in.
        self.work = make_work_dir("gks-orientation-home-")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.home = os.path.join(self.work, "home")
        self.config = os.path.join(self.home, ".claude")
        self.env["HOME"] = self.home
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    def test_memory_write_is_silent_and_the_next_real_edit_still_fires(self):
        memory = os.path.join(self.config, "projects", "p", "memory", "fact.md")
        proc = self.run_hook(envelope(tool_name="Write", tool_input={"file_path": memory}))
        self.assert_silent(proc)
        session = self.dump_state().get("sessions", {}).get("sess-1", {})
        self.assertEqual(session.get("edits", 0), 0)
        self.assertEqual(session.get("ledger", {}).get("edits", []), [])  # nor in the ledger
        self.assertNotEqual(session.get("flags", {}).get("orientation"), True)

        self.assert_advised(self.run_hook(envelope(tool_input={"file_path": "/repo/src/a.ts"})))
        session = self.dump_state()["sessions"]["sess-1"]
        self.assertEqual(sum(b["n"] for b in session["ledger"]["edits"]), 1)

    def test_plans_are_exempt_and_a_notebook_path_is_read_too(self):
        plan = os.path.join(self.config, "plans", "x.md")
        self.assert_silent(self.run_hook(envelope(tool_input={"file_path": plan})))
        notebook = os.path.join(self.config, "projects", "p", "scratch.ipynb")
        self.assert_silent(
            self.run_hook(envelope(tool_name="NotebookEdit", tool_input={"notebook_path": notebook}))
        )

    def test_a_relative_target_is_resolved_against_the_payload_cwd(self):
        proc = self.run_hook(
            envelope(tool_input={"file_path": "projects/p/memory/fact.md"}, cwd=self.config)
        )
        self.assert_silent(proc)
        # The same relative path from a repo cwd is an ordinary edit.
        self.assert_advised(
            self.run_hook(envelope(tool_input={"file_path": "projects/p/memory/fact.md"}, cwd="/repo"))
        )

    def test_authored_source_under_the_config_dir_is_not_exempt(self):
        for sub in ("plugins/cache/m/p/1.0.0/hooks/a.sh", "agents/x.md", "skills/s/SKILL.md", "settings.json"):
            with self.subTest(sub=sub):
                # fresh session per case: the advice fires once per session
                proc = self.run_hook(
                    envelope(tool_input={"file_path": os.path.join(self.config, sub)}, session_id=sub)
                )
                self.assert_advised(proc)

    def test_claude_config_dir_override_is_honored(self):
        self.env["CLAUDE_CONFIG_DIR"] = os.path.join(self.work, "cfg")
        inside = os.path.join(self.work, "cfg", "plans", "x.md")
        self.assert_silent(self.run_hook(envelope(tool_input={"file_path": inside})))
        # ...and the default location is then an ordinary path.
        self.assert_advised(
            self.run_hook(envelope(tool_input={"file_path": os.path.join(self.config, "plans", "a")}))
        )

    def test_a_sibling_directory_sharing_the_prefix_is_not_exempt(self):
        lookalike = os.path.join(self.home, ".claude-backup", "projects", "a.md")
        self.assert_advised(self.run_hook(envelope(tool_input={"file_path": lookalike})))


class ScratchSpaceIsExempt(OrientationTestCase):
    """A write into scratch space is not the user's work: silent, flag NOT spent, NOT counted as an
    edit. Three counted edits are enough for a turn-end checkpoint, so a session that only drafted
    temp files used to be blocked over `/tmp (no GitHub remote): 3 file edits` -- and on macOS,
    where every tool is handed the resolved `/private/...` spelling, the Bash hook's own scratch
    list missed it too. The list is ephemeral.py's, the one the Bash hook reads."""

    SCRATCH = (
        "/tmp/claude-1000/-home-me-repo/abc/scratchpad/notes.md",
        "/var/tmp/draft.md",
        "/private/tmp/claude-501/-Users-me-repo/abc/scratchpad/notes.md",
        "/private/var/folders/zz/abc123/T/draft.md",
        "/var/folders/zz/abc123/T/draft.md",
    )

    def session(self, sid="sess-1"):
        return self.dump_state().get("sessions", {}).get(sid, {})

    def assert_untouched(self, sid="sess-1"):
        session = self.session(sid)
        self.assertEqual(session.get("edits", 0), 0)
        self.assertEqual(session.get("ledger", {}).get("edits", []), [])
        self.assertNotEqual(session.get("flags", {}).get("orientation"), True)

    def test_a_scratch_write_is_silent_uncounted_and_leaves_the_nudge_for_real_work(self):
        for path in self.SCRATCH:
            with self.subTest(path=path):
                proc = self.run_hook(envelope(tool_name="Write", tool_input={"file_path": path}))
                self.assert_silent(proc)
                self.assert_untouched()
        # The first REAL mutation afterwards still gets the advice, and is the only edit on record.
        self.assert_advised(self.run_hook(envelope(tool_input={"file_path": "/repo/src/a.ts"})))
        self.assertEqual(sum(b["n"] for b in self.session()["ledger"]["edits"]), 1)

    def test_a_notebook_and_a_relative_target_in_scratch_space_are_exempt_too(self):
        notebook = {"notebook_path": "/tmp/analysis.ipynb"}
        self.assert_silent(self.run_hook(envelope(tool_name="NotebookEdit", tool_input=notebook)))
        relative = envelope(tool_input={"file_path": "out/draft.md"}, cwd="/private/tmp/work")
        self.assert_silent(self.run_hook(relative))
        self.assert_untouched()

    def test_tmpdir_names_scratch_space_too(self):
        self.env["TMPDIR"] = "/run/user/1000/scratch"
        inside = envelope(tool_input={"file_path": "/run/user/1000/scratch/draft.md"})
        self.assert_silent(self.run_hook(inside))
        self.assert_untouched()
        # Without it the same path is an ordinary one.
        del self.env["TMPDIR"]
        self.assert_advised(self.run_hook(inside))

    def test_a_path_that_only_looks_like_scratch_space_is_counted(self):
        for index, path in enumerate(("/tmpfile/a.ts", "/private/etc/a.conf", "/var/lib/app/a.ts")):
            with self.subTest(path=path):
                sid = "lookalike-%d" % index  # the advice fires once per session
                proc = self.run_hook(envelope(tool_input={"file_path": path}, session_id=sid))
                self.assert_advised(proc)
                self.assertEqual(self.session(sid)["edits"], 1)


class NonZeroReadsAlwaysSilent(OrientationTestCase):
    def test_never_denies_from_the_start_and_still_counts_edits(self):
        self.merge({"sessions": {"sess-1": {"gitianReads": 3}}})

        first = self.run_hook(envelope())
        self.assert_silent(first)
        second = self.run_hook(envelope())
        self.assert_silent(second)

        state = self.dump_state()
        session = state["sessions"]["sess-1"]
        self.assertEqual(session["edits"], 2)
        self.assertNotIn("orientation", session.get("flags", {}))


# `python3` that notes the start, then runs the real one: how the tests see what a call costs.
COUNTING_PYTHON = """#!/bin/sh
echo start >> "$GKS_STARTS"
exec "$GKS_REAL_PYTHON" "$@"
"""


class OneProcessPerEdit(OrientationTestCase):
    """Claude Code waits for this hook before EVERY edit, and starting Python is most of what it
    costs, so a call starts it once whatever it has to do."""

    def test_every_kind_of_call_starts_python_once(self):
        bin_dir = os.path.join(self.tmpdir, "bin")
        os.makedirs(bin_dir)
        stand_in = os.path.join(bin_dir, "python3")
        with open(stand_in, "w", encoding="utf-8") as fh:
            fh.write(COUNTING_PYTHON)
        os.chmod(stand_in, 0o755)
        starts = os.path.join(self.tmpdir, "starts")
        self.env.update(
            {
                "GKS_STARTS": starts,
                "GKS_REAL_PYTHON": sys.executable,
                "PATH": bin_dir + os.pathsep + os.environ.get("PATH", ""),
            }
        )
        delegated = dict(envelope(session_id="delegated"), agent_id="agent-123")
        calls = {
            "the one that advises": envelope(),
            "a later one": envelope(),
            "a subagent's": delegated,
            "a scratch file": envelope(tool_input={"file_path": "/tmp/draft.md"}),
            "nothing to read": "",
        }
        for label, payload in calls.items():
            with self.subTest(call=label):
                open(starts, "w", encoding="utf-8").close()
                self.assertEqual(self.run_hook(payload).returncode, 0)
                with open(starts, "r", encoding="utf-8") as fh:
                    self.assertEqual(len(fh.readlines()), 1)


class MissingSessionRecord(OrientationTestCase):
    def test_absent_session_behaves_as_zero_reads_and_fires(self):
        # A totally fresh sid, never touched in state before -- must be treated identically to
        # an explicit gitianReads=0, not silently skipped just because the key is absent.
        self.assertFalse(os.path.exists(self.state_file))
        proc = self.run_hook(envelope(session_id="brand-new-sid"))
        reason = self.assert_advised(proc)
        self.assertIn("file_intents", reason)

    def test_absent_session_among_other_tracked_sessions_still_fires(self):
        self.merge({"sessions": {"other-sid": {"gitianReads": 5}}})
        proc = self.run_hook(envelope(session_id="fresh-sid"))
        self.assert_advised(proc)


class EpochBumpRearms(OrientationTestCase):
    def test_epoch_bump_clears_the_flag_and_resets_reads_so_it_fires_again(self):
        first = self.run_hook(envelope())
        self.assert_advised(first)

        repeat = self.run_hook(envelope())
        self.assert_silent(repeat)

        bump = self.run_state("bump-epoch", "sess-1")
        self.assertEqual(bump.returncode, 0)

        state = self.dump_state()
        self.assertEqual(state["sessions"]["sess-1"]["flags"], {})
        self.assertEqual(state["sessions"]["sess-1"]["gitianReads"], 0)

        again = self.run_hook(envelope())
        self.assert_advised(again)


class GuardClause(OrientationTestCase):
    def test_empty_stdin_is_silent(self):
        proc = self.run_hook("")
        self.assert_silent(proc)
        self.assertFalse(os.path.exists(self.state_file))

    def test_garbage_stdin_is_silent(self):
        proc = self.run_hook("{not valid json ][ at all")
        self.assert_silent(proc)
        self.assertFalse(os.path.exists(self.state_file))

    def test_missing_session_id_is_silent(self):
        proc = self.run_hook({"cwd": "/tmp", "tool_name": "Edit"})
        self.assert_silent(proc)
        self.assertFalse(os.path.exists(self.state_file))

    def test_non_object_stdin_is_silent(self):
        proc = self.run_hook("[1, 2, 3]")
        self.assert_silent(proc)
        self.assertFalse(os.path.exists(self.state_file))


class CorruptStateFailOpen(OrientationTestCase):
    def test_unwritable_state_directory_is_silent(self):
        # A regular file occupies the path component the state dir would need to become --
        # os.makedirs() inside state.py can't create it, so the locked write fails and the hook
        # must stay silent end to end: advice whose flag was never saved would come back on
        # every edit.
        blocker = os.path.join(self.tmpdir, "blocker")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("not a directory")
        self.env["GITIAN_KB_STATE_FILE"] = os.path.join(blocker, "nested", "state.json")

        proc = self.run_hook(envelope(session_id="corrupt-sid"))
        self.assert_silent(proc)


if __name__ == "__main__":
    unittest.main()
