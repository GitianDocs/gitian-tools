#!/usr/bin/env python3
"""End-to-end tests for what the gitian-kb nudge layer keeps of each KB (state.py's `kbs` records).

One server holds several KBs, and each has its own vocabulary and counts its own changes to it. The
three hooks that share the cache are driven the way hooks.json runs them -- harvest.sh fills it,
session-context.sh compares counters on resume, publish-lint.sh compares topic slugs -- and judged
mostly on what they print, so a KB is only ever held against itself however the cache is laid out.

Runnable directly: python3 plugins/gitian-kb/hooks/tests/test_each_kb.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent.parent
SERVER_KEY = "https://gitian.dev/api/mcp/kb"  # default GITIAN_KB_URL, per the state contract
KB = "mcp__plugin_gitian-kb_gitian-kb__"
MOVED = "KB vocabulary moved"


def bare_list(payload):
    """The shape Claude Code hands a PostToolUse hook for an MCP call (harvest.py::_text_blocks)."""
    return [{"type": "text", "text": json.dumps(payload)}]


class EachKbTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="gks-each-kb-test-")
        self.state_file = os.path.join(self.tmpdir, "state.json")
        self.env = dict(os.environ)
        self.env["GITIAN_KB_STATE_FILE"] = self.state_file
        self.env["HOME"] = self.tmpdir  # the auto-update hint reads the user's own plugin settings
        self.env.pop("GITIAN_KB_URL", None)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def run_hook(self, script, payload):
        proc = subprocess.run(
            ["sh", str(HOOKS_DIR / script)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=self.env,
            cwd=self.tmpdir,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, msg="stderr=%r" % proc.stderr)
        self.assertEqual(proc.stderr, "")
        if not proc.stdout.strip():
            return ""
        return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]

    def call(self, sid, tool, tool_input, answer):
        """One KB tool call of session `sid`, answered with `answer`."""
        return self.run_hook(
            "harvest.sh",
            {
                "session_id": sid,
                "cwd": self.tmpdir,
                "hook_event_name": "PostToolUse",
                "tool_name": KB + tool,
                "tool_input": tool_input,
                "tool_response": bare_list(answer),
            },
        )

    def search(self, sid, rev, **tool_input):
        self.call(sid, "search", {"query": "x", **tool_input}, {"results": [], "vocab_rev": rev})

    def write(self, sid, rev, landed_in, tool="publish_doc", **tool_input):
        answer = {"slug": "a-doc", "rev": 1, "landed_in": landed_in, "vocab_rev": rev}
        self.call(sid, tool, {"slug": "a-doc", **tool_input}, answer)

    def batch(self, sid, rev, *landings):
        """A `batch_write` with one operation for each of `landings`: the KB it landed in, or None
        for one that was refused."""
        results = []
        for index, landed_in in enumerate(landings):
            if landed_in is None:
                result = {"ok": False, "error": {"error": "rev_conflict", "message": "x"}}
            else:
                result = {"ok": True, "slug": "doc-%d" % index, "rev": 1, "landed_in": landed_in}
            results.append({"index": index, **result})
        landed = sum(result["ok"] for result in results)
        answer = {"results": results, "succeeded": landed, "failed": len(results) - landed}
        self.call(sid, "batch_write", {"operations": []}, {**answer, "vocab_rev": rev})

    def read_vocab(self, sid, kb, slugs, rev, default="home", asked=None):
        """The `read_resource` read of `kb`'s vocabulary, by a connection whose default is `default`:
        the call names it, as `asked` when that is given, unless it is that default."""
        document = {
            "kb": kb,
            "default_kb": {"kb": default, "source": "home" if default == "home" else "connection"},
            "topics": [{"slug": slug, "description": "d", "degree": 1} for slug in slugs],
        }
        resource = {
            "uri": "gitian-kb://vocab",
            "mimeType": "application/json",
            "text": json.dumps(document),
            "vocab_rev": rev,
        }
        named = {} if kb == default else {"kb": asked or kb}
        self.call(sid, "read_resource", {"uri": "gitian-kb://vocab", **named}, resource)

    def resume(self, sid):
        """The vocabulary line a resumed session is given, or "" when it is given none."""
        text = self.run_hook(
            "session-context.sh",
            {
                "session_id": sid,
                "cwd": self.tmpdir,
                "hook_event_name": "SessionStart",
                "source": "resume",
            },
        )
        lines = [line for line in text.split("\n") if MOVED in line]
        self.assertLessEqual(len(lines), 1, msg=text)
        return lines[0] if lines else ""

    def lint(self, tool, tool_input, sid="writer"):
        """The advice a write is given before it runs, or "". A session is told once per epoch, so
        each check uses a session of its own unless it names one."""
        self.lints = getattr(self, "lints", 0) + 1
        return self.run_hook(
            "publish-lint.sh",
            {
                "session_id": "%s-%d" % (sid, self.lints),
                "cwd": self.tmpdir,
                "hook_event_name": "PreToolUse",
                "tool_name": KB + tool,
                "tool_input": tool_input,
            },
        )

    def state(self):
        with open(self.state_file, encoding="utf-8") as fh:
            return json.load(fh)

    def kbs(self):
        return self.state()["servers"][SERVER_KEY]["kbs"]


class Counters(EachKbTestCase):
    """`vocab_rev` on resume: "moved" is said of a KB only when that KB's own counter moved past what
    this session saw of it."""

    def test_another_kbs_counter_is_never_reported_as_this_ones(self):
        self.search("a", 40)
        self.write("b", 300, "acme/team", repo="acme/api")
        self.assertEqual(self.resume("a"), "")
        self.search("b", 55)
        self.assertIn("(vocab_rev 40 -> 55)", self.resume("a"))

    def test_a_session_that_saw_two_kbs_is_told_which_one_moved(self):
        self.search("a", 40)
        self.search("a", 300, kb="acme/team")
        self.assertEqual(self.resume("a"), "")
        self.write("b", 310, "acme/team", repo="acme/api")
        line = self.resume("a")
        self.assertIn("(acme/team vocab_rev 300 -> 310)", line)
        self.assertIn("kb-librarian", line)
        self.search("b", 41)
        self.assertIn("(vocab_rev 40 -> 41)", self.resume("a"))

    def test_two_kbs_that_moved_share_one_line_the_default_first(self):
        self.search("a", 40)
        self.search("a", 300, kb="acme/team")
        self.write("b", 41, "home", tool="publish_memory")
        self.write("b", 310, "acme/team", repo="acme/api")
        self.assertIn("(vocab_rev 40 -> 41; acme/team vocab_rev 300 -> 310)", self.resume("a"))
        self.assertEqual(self.resume("a"), "")  # said once

    def test_a_kb_this_session_never_saw_is_not_mentioned(self):
        self.search("a", 40)
        self.search("b", 300, kb="acme/team")
        self.search("b", 310, kb="acme/team")
        self.assertEqual(self.resume("a"), "")

    def test_a_read_without_kb_counts_for_the_default_whichever_kb_the_item_is_in(self):
        # The server labels an item with the KB that holds it and stamps the default KB's counter.
        self.search("a", 3, kb="acme/team")
        self.call(
            "b", "get", {"slug": "x"}, {"slug": "x", "body": "", "kb": "acme/team", "vocab_rev": 40}
        )
        self.assertEqual(self.resume("a"), "")

    def test_a_batch_that_landed_in_one_kb_counts_there(self):
        self.search("a", 40)
        self.search("a", 299, kb="acme/team")
        self.batch("b", 300, "acme/team", "acme/team")
        self.assertIn("(acme/team vocab_rev 299 -> 300)", self.resume("a"))

    def test_a_batch_that_wrote_nothing_counts_for_the_default(self):
        self.search("a", 40)
        self.batch("b", 41, None, None)
        self.assertIn("(vocab_rev 40 -> 41)", self.resume("a"))

    def test_a_batch_that_did_not_all_land_in_one_kb_is_not_counted(self):
        # A batch has one counter, 40 here: the default KB's. A server gives that of the first KB it
        # wrote to. The local node sends each write to the server it is for and gives that of a KB
        # on this machine, whatever landed elsewhere, and the answer does not say which it is.
        # These three are the node's answers; it calls a KB on another server by its full address.
        for kb, landings in (
            ("acme@gitian.dev/team", ("acme@gitian.dev/team", "home")),
            ("beta@gitian.dev/team", ("beta@gitian.dev/team", None)),
            ("notes", ("notes", None, None)),
        ):
            with self.subTest(landings=landings):
                self.write("a", 12, kb)
                self.batch("b", 40, *landings)
                self.assertEqual(self.resume("a"), "")
                self.write("b", 15, kb)
                self.assertIn("(%s vocab_rev 12 -> 15)" % kb, self.resume("a"))

    def test_a_format_doc_counts_for_the_default_whatever_kb_says(self):
        self.search("a", 3, kb="acme/team")
        self.call(
            "b",
            "read_resource",
            {"uri": "gitian-kb://format/doc", "kb": "acme/team"},
            {"uri": "gitian-kb://format/doc", "text": "# Doc", "vocab_rev": 40},
        )
        self.assertEqual(self.resume("a"), "")

    def test_a_kb_named_by_its_address_is_not_counted(self):
        # `owner@server/kb` can be a KB on another server, answered with the default KB's counter
        # here, or one on this server, answered with its own. The call does not say which.
        self.search("a", 40)
        self.search("b", 900, kb="kai@notes.example/home")
        self.assertEqual(self.resume("a"), "")
        self.assertEqual(list(self.kbs()), ["home"])

    def test_the_owner_is_matched_in_any_case(self):
        self.search("a", 300, kb="Acme/team")
        self.write("b", 301, "acme/team", repo="acme/api")
        self.assertIn("(acme/team vocab_rev 300 -> 301)", self.resume("a"))

    def test_the_default_is_the_one_the_connection_names(self):
        self.read_vocab("a", "acme/team", ["auth"], 300, default="acme/team")
        self.search("b", 301)
        self.assertIn("(vocab_rev 300 -> 301)", self.resume("a"))
        self.assertEqual(list(self.kbs()), ["acme/team"])

    def test_what_was_counted_under_the_wrong_default_is_dropped_when_it_is_named(self):
        self.search("a", 40, kb="home")
        self.search("b", 300)  # nothing has said yet that this connection's default is acme/team
        self.read_vocab("b", "acme/team", ["auth"], 300, default="acme/team")
        self.assertEqual(self.resume("a"), "")
        self.search("b", 41, kb="home")
        self.assertIn("(home vocab_rev 40 -> 41)", self.resume("a"))

    def test_a_number_from_when_every_kb_shared_one_is_replaced_not_trusted(self):
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "schemaVersion": 1,
                    "servers": {SERVER_KEY: {"vocabRev": 300, "topics": [{"slug": "auth"}]}},
                    "sessions": {"a": {"lastSeenVocabRev": {SERVER_KEY: {"home": 300}}}},
                },
                fh,
            )
        self.search("b", 40)
        self.assertEqual(self.resume("a"), "")
        self.assertNotIn("vocabRev", self.state()["servers"][SERVER_KEY])
        self.assertNotIn("topics", self.state()["servers"][SERVER_KEY])
        self.search("b", 41)
        self.assertIn("(vocab_rev 40 -> 41)", self.resume("a"))


class Vocabularies(EachKbTestCase):
    """The publish lint: a slug is compared with the topics of the KB the write goes to."""

    def setUp(self):
        super().setUp()
        self.read_vocab("reader", "home", ["oauth", "kb-discipline"], 40)
        # Read last: the vocabulary every later write used to be compared with.
        self.read_vocab("reader", "acme/team", ["auth", "rostering"], 300)

    def test_a_topic_of_this_kb_is_not_a_typo_of_another_kbs(self):
        self.assertEqual(self.lint("publish_memory", {"topics": ["oauth"]}), "")
        self.assertEqual(self.lint("publish_doc", {"topics": ["oauth"], "kb": "home"}), "")
        self.assertEqual(self.lint("publish_doc", {"topics": ["auth"], "kb": "Acme/team"}), "")

    def test_a_typo_is_matched_with_the_kb_the_call_names(self):
        advice = self.lint("publish_doc", {"topics": ["rosterng"], "kb": "acme/team"})
        self.assertIn('"rosterng" -- did you mean "rostering"?', advice)
        advice = self.lint("publish_memory", {"topics": ["kb-disciplne"]})
        self.assertIn('"kb-disciplne" -- did you mean "kb-discipline"?', advice)

    def test_a_doc_is_compared_with_the_kb_its_repo_is_routed_to(self):
        for tool in ("publish_doc", "publish_entry", "append_entry"):
            with self.subTest(tool=tool):
                advice = self.lint(tool, {"topics": ["rosterng"], "repo": "Acme/api"})
                self.assertIn('did you mean "rostering"?', advice)
        # A memory is never routed: it goes to the default, which has nothing like it.
        self.assertEqual(self.lint("publish_memory", {"topics": ["rosterng"], "repo": "Acme/api"}), "")
        # An owner whose KB this machine has not met: the default.
        advice = self.lint("publish_doc", {"topics": ["kb-disciplne"], "repo": "me/notes"})
        self.assertIn('did you mean "kb-discipline"?', advice)

    def test_a_call_that_names_no_kb_is_not_told_to_change_a_topic_another_kb_knows(self):
        # `patch_doc` without `kb` also finds a doc in a KB that repos are routed to.
        self.assertEqual(self.lint("patch_doc", {"slug": "x", "topics": ["auth"]}), "")

    def test_each_operation_of_a_batch_is_compared_with_its_own_kb(self):
        operations = [
            {"tool": "publish_memory", "args": {"topics": ["oauth"]}},
            {"tool": "publish_doc", "args": {"topics": ["auth"], "kb": "acme/team"}},
        ]
        self.assertEqual(self.lint("batch_write", {"operations": operations}), "")
        operations.append({"tool": "publish_doc", "args": {"topics": ["rosterng"], "kb": "acme/team"}})
        operations.append({"tool": "publish_memory", "args": {"topics": ["oaut"]}})
        advice = self.lint("batch_write", {"operations": operations})
        self.assertIn('"rosterng" -- did you mean "rostering"?', advice)
        self.assertIn('"oaut" -- did you mean "oauth"?', advice)

    def test_a_vocabulary_is_filed_under_the_kb_it_says_it_is_from(self):
        # A call may use another name for a KB: its slug alone, or its address.
        for asked in ("support", "beta@gitian.dev/support"):
            with self.subTest(asked=asked):
                self.read_vocab("reader", "beta/support", ["zendesk"], 7, asked=asked)
                advice = self.lint("publish_doc", {"topics": ["zendsk"], "kb": "beta/support"})
                self.assertIn('did you mean "zendesk"?', advice)
        self.assertEqual(sorted(self.kbs()), ["acme/team", "beta/support", "home"])

    def test_a_kb_whose_vocabulary_was_never_read_is_not_linted(self):
        self.assertEqual(self.lint("publish_doc", {"topics": ["oaut"], "kb": "support"}), "")

    def test_a_new_stub_is_listed_under_the_kb_it_landed_in(self):
        def minted(index, slug, landed_in):
            note = "auto-minted as organic, live immediately: " + slug
            warning = {"code": "organic_topics_minted", "path": "topics", "note": note}
            return {
                "index": index,
                "ok": True,
                "slug": "x",
                "rev": 1,
                "landed_in": landed_in,
                "warnings": [warning],
            }

        results = [minted(0, "clever", "acme/team"), minted(1, "retries", "home")]
        said = self.call(
            "b",
            "batch_write",
            {"operations": []},
            {"results": results, "succeeded": 2, "failed": 0, "vocab_rev": 301},
        )
        self.assertIn("topics clever, retries were auto-minted", said)
        self.assertEqual(self.kbs()["acme/team"]["undescribedTopics"], ["clever"])
        self.assertEqual(self.kbs()["home"]["undescribedTopics"], ["retries"])

    def test_the_vocabularies_read_longest_ago_are_dropped_past_the_cap(self):
        # Every hook call reads and rewrites the file, so it must not grow with each KB ever read.
        with open(self.state_file, encoding="utf-8") as fh:
            state = json.load(fh)
        kbs = state["servers"][SERVER_KEY]["kbs"]
        kbs["home"]["vocabFetchedAt"] = "2026-01-02T00:00:00Z"
        kbs["acme/team"]["vocabFetchedAt"] = "2026-01-01T00:00:00Z"
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        for n in range(7):
            self.read_vocab("reader", "org%d/team" % n, ["auth"], 5)
        kbs = self.kbs()
        self.assertEqual(sum(1 for record in kbs.values() if "topics" in record), 8)
        self.assertNotIn("topics", kbs["acme/team"])
        self.assertEqual(kbs["acme/team"]["vocabRev"], 300)  # the counter costs nothing to keep


if __name__ == "__main__":
    unittest.main()
