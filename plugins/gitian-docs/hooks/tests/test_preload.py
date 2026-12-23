#!/usr/bin/env python3
"""Unit tests for what the gitian-docs skill and /gitian-docs:instrument preload.

Claude Code runs the `!` lines of a skill or command before the model reads it, and puts their
output in their place. These tests do the same with the shipped markdown: they fill in the plugin's
path and the session id, run each line in the folder the shell stands in, and look at what the
model would read. A line that fails cancels the whole skill, so every one has to exit 0.

What the model reads must not contradict the hook that sent it there, so the answers are compared
with docs-context.sh, run for the same session.

Runnable directly: python3 plugins/gitian-docs/hooks/tests/test_preload.py
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent.parent
PLUGIN_DIR = HOOKS_DIR.parent
SKILL = PLUGIN_DIR / "skills" / "gitian-docs" / "SKILL.md"
COMMAND = PLUGIN_DIR / "commands" / "instrument.md"

# Global/system git config is neutralized so a developer's own settings can never change what a
# fixture repo tracks or what git prints about it.
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)


class PreloadTestCase(unittest.TestCase):
    def setUp(self):
        # realpath: git prints resolved paths, and macOS temp folders sit behind a symlink.
        self.tmpdir = os.path.realpath(tempfile.mkdtemp(prefix="gitian-docs-preload-test-"))
        self.env = dict(GIT_ENV, GITIAN_DOCS_STATE_DIR=os.path.join(self.tmpdir, "state"))
        for name in ("CLAUDE_PROJECT_DIR", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR"):
            self.env.pop(name, None)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def write(self, folder, files):
        for name, text in files.items():
            path = Path(folder) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def git(self, folder, *args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        proc = subprocess.run(
            ["git", *identity, *args],
            cwd=folder,
            env=GIT_ENV,
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def commit(self, folder, message="work"):
        self.git(folder, "add", "-A")
        self.git(folder, "commit", "-qm", message)

    def make_repo(self, name="proj", files=None):
        """A repo with one commit. By default it has a .gitian/ folder and no annotations."""
        repo = Path(self.tmpdir) / name
        repo.mkdir(parents=True)
        self.git(repo, "init", "-q")
        self.write(repo, files or {".gitian/config.yaml": "tags: {}\n", "src/old.ts": "1\n"})
        self.commit(repo, "first")
        return repo

    def hook_says(self, project, session_id="sess-1"):
        """The SessionStart hook's answer for a session opened in `project`: instrumented or not."""
        proc = subprocess.run(
            ["sh", str(HOOKS_DIR / "docs-context.sh")],
            input=json.dumps({"session_id": session_id, "source": "startup"}),
            env=dict(self.env, CLAUDE_PROJECT_DIR=str(project)),
            cwd=project,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return "is instrumented" in proc.stdout

    def preload(self, markdown, shell_in, session_id="sess-1"):
        """The `!` lines as the model reads them when its shell stands in `shell_in`."""
        read = []
        text = markdown.read_text(encoding="utf-8")
        for label, line in re.findall(r"^(.*?)!`([^`]+)`", text, re.MULTILINE):
            line = line.replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN_DIR))
            line = line.replace("${CLAUDE_SESSION_ID}", session_id)
            proc = subprocess.run(
                ["sh", "-c", line],
                cwd=shell_in,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(
                proc.returncode, 0, "cancels %s: %s%s" % (markdown.name, line, proc.stderr)
            )
            self.assertEqual(proc.stderr, "", "stray text in %s" % markdown.name)
            read.append(label + proc.stdout)
        return "\n".join(read)

    def both(self, shell_in, session_id="sess-1"):
        """The skill's text and the command's, each under its file name so a failure says which."""
        return [
            "[%s]\n%s" % (markdown.name, self.preload(markdown, shell_in, session_id))
            for markdown in (SKILL, COMMAND)
        ]


class WhatChanged(PreloadTestCase):
    """Each of these is a moment the PostToolUse hook sends the model to the skill."""

    def test_a_new_file_is_listed(self):
        repo = self.make_repo()
        self.write(repo, {"src/payments-api.ts": "export {};\n"})
        for text in self.both(repo):
            self.assertIn("src/payments-api.ts", text)

    def test_edited_and_deleted_files_are_listed(self):
        repo = self.make_repo(files={"src/edited.ts": "1\n", "src/gone.ts": "1\n"})
        self.write(repo, {"src/edited.ts": "2\n"})
        os.remove(repo / "src" / "gone.ts")
        for text in self.both(repo):
            self.assertRegex(text, r"M src/edited\.ts")
            self.assertRegex(text, r"D src/gone\.ts")

    def test_the_commit_just_made_is_listed_also_beside_an_unrelated_file(self):
        repo = self.make_repo()
        self.write(repo, {"src/billing.ts": "export {};\n"})
        self.commit(repo)
        for text in self.both(repo):
            self.assertIn("src/billing.ts", text)
        # A stray file must not stand in for the commit.
        self.write(repo, {"notes.txt": "mine\n"})
        for text in self.both(repo):
            self.assertIn("src/billing.ts", text)
            self.assertNotIn("src/old.ts", text, "a commit before the last one")

    def test_the_very_first_commit_is_listed(self):
        for text in self.both(self.make_repo()):
            self.assertIn("A src/old.ts", text)

    def test_a_repo_without_a_commit_is_read_like_any_other(self):
        repo = Path(self.tmpdir) / "fresh"
        self.write(repo, {".gitian/config.yaml": "tags: {}\n", "main.ts": "1\n"})
        self.git(repo, "init", "-q")
        for text in self.both(repo):
            self.assertIn("main.ts", text)

    def test_a_new_folder_cannot_push_the_other_files_out_of_the_list(self):
        repo = self.make_repo()
        self.write(repo, {"build/out-%02d.ts" % n: "1\n" for n in range(40)})
        self.write(repo, {"src/zebra.ts": "1\n"})
        for text in self.both(repo):
            self.assertIn("build/", text)
            self.assertIn("src/zebra.ts", text)

    def test_a_list_that_is_cut_says_how_much_is_missing(self):
        repo = self.make_repo()
        self.write(repo, {"src/new-%02d.ts" % n: "1\n" for n in range(25)})
        self.assertIn("(5 more)", self.preload(SKILL, repo))
        # The command goes over every file, so it gets them all.
        text = self.preload(COMMAND, repo)
        self.assertIn("src/new-24.ts", text)
        self.assertNotIn(" more)", text)


class NotKnown(PreloadTestCase):
    """What git cannot tell is said, never shown as an empty list or a `no`."""

    def test_outside_a_repository(self):
        folder = Path(self.tmpdir) / "plain"
        self.write(folder, {"a.ts": "// @gitian:todo x\n"})
        for text in self.both(folder):
            self.assertRegex(text, r"Instrumented: no\n")
            self.assertRegex(text, r"Changed files: not known, .*not a git repository")
            self.assertNotRegex(text, r"commit.*: none")

    def test_a_repository_git_cannot_read(self):
        repo = self.make_repo(files={"src/a.ts": "// @gitian:todo x\n"})
        (repo / ".git" / "index").write_bytes(b"not an index")
        for text in self.both(repo):
            self.assertIn("Instrumented: not known", text)
            self.assertIn("Changed files: not known", text)
            self.assertNotRegex(text, r"commit.*: none")

    def test_a_worktree_whose_repository_is_gone(self):
        # Git calls this one "not a git repository" as well, but it holds a checkout.
        folder = Path(self.tmpdir) / "worktree"
        link = "gitdir: %s/gone/.git/worktrees/worktree\n" % self.tmpdir
        self.write(folder, {".git": link, "src/a.ts": "1\n"})
        for text in self.both(folder):
            self.assertRegex(text, r"Instrumented[^:\n]*: not known")
            self.assertIn("Changed files: not known", text)

    def test_a_last_commit_git_cannot_compare(self):
        repo = self.make_repo()
        first = self.git(repo, "rev-parse", "HEAD^{tree}")
        self.write(repo, {"src/new.ts": "1\n"})
        self.commit(repo)
        (repo / ".git" / "objects" / first[:2] / first[2:]).unlink()
        for text in self.both(repo):
            self.assertRegex(text, r"Last commit[^:\n]*: not known")

    def test_a_last_commit_git_cannot_show(self):
        repo = self.make_repo()
        self.git(repo, "config", "log.date", "no-such-format")
        for text in self.both(repo):
            self.assertRegex(text, r"Last commit[^:\n]*: not known")

    def test_the_oldest_commit_of_a_shallow_clone(self):
        # Its parent is missing there, so git would show every file in the repo as new.
        origin = self.make_repo("origin")
        self.write(origin, {"src/last.ts": "1\n"})
        self.commit(origin)
        self.git(self.tmpdir, "clone", "-q", "--depth", "1", origin.as_uri(), "shallow")
        for text in self.both(Path(self.tmpdir) / "shallow"):
            self.assertNotIn("src/old.ts", text)
            self.assertRegex(text, r"Last commit[^:\n]*: not known")


class SameAnswerAsTheHook(PreloadTestCase):
    def answer(self, project, shell_in=None, session_id="sess-1"):
        """`yes` or `no`, once the hook, the skill and the command have all said the same."""
        said = "yes" if self.hook_says(project, session_id) else "no"
        for text in self.both(shell_in or project, session_id):
            self.assertRegex(text, r"Instrumented[^:\n]*: %s\b" % said)
        return said

    def test_for_every_kind_of_repo(self):
        tag = "// @gitian:todo x\n"
        kinds = {
            "gitian folder": ({".gitian/config.yaml": "tags: {}\n"}, "yes"),
            "annotations only": ({"src/a.ts": tag}, "yes"),
            "neither": ({"src/a.ts": "1\n", "README.md": tag}, "no"),
        }
        for number, (kind, (files, expected)) in enumerate(kinds.items()):
            with self.subTest(kind):
                repo = self.make_repo("kind-%d" % number, files)
                self.assertEqual(self.answer(repo, session_id="kind-%d" % number), expected)

    def test_when_the_shell_has_moved_inside_the_project(self):
        repo = self.make_repo()
        self.assertEqual(self.answer(repo, repo / "src"), "yes")

    def test_when_the_session_was_opened_below_the_top_of_the_repo(self):
        # The hooks ask about the folder the session was opened in, not the repo around it.
        files = {"apps/web/.gitian/config.yaml": "tags: {}\n", "apps/api/main.ts": "1\n"}
        repo = self.make_repo(files=files)
        web, api = repo / "apps" / "web", repo / "apps" / "api"
        self.assertEqual(self.answer(web, repo, "web"), "yes")
        self.assertEqual(self.answer(api, repo, "api"), "no")

    def test_after_the_last_annotation_was_removed(self):
        # The hooks keep their answer for the session, and may be the ones that sent the model.
        repo = self.make_repo(files={"src/a.ts": "// @gitian:todo x\n"})
        self.assertTrue(self.hook_says(repo))
        self.write(repo, {"src/a.ts": "1\n"})
        self.assertEqual(self.answer(repo), "yes")

    def test_after_the_first_annotation_was_written(self):
        # A stored "no" is looked at again, and from then on the hooks say yes as well.
        repo = self.make_repo(files={"src/a.ts": "1\n"})
        self.assertFalse(self.hook_says(repo))
        self.write(repo, {"src/a.ts": "// @gitian:todo x\n"})
        self.assertFalse(self.hook_says(repo), "control: the stored answer")
        for text in self.both(repo):
            self.assertRegex(text, r"Instrumented[^:\n]*: yes")
        self.assertTrue(self.hook_says(repo))

    def test_with_the_hooks_switched_off(self):
        repo = self.make_repo(files={"src/a.ts": "// @gitian:todo x\n", "lib/b.ts": "1\n"})
        for text in self.both(repo / "lib"):
            self.assertRegex(text, r"Instrumented[^:\n]*: yes")

    def test_with_the_hooks_switched_off_every_folder_gets_its_own_answer(self):
        (Path(self.tmpdir) / "one" / ".gitian").mkdir(parents=True)
        (Path(self.tmpdir) / "two").mkdir()
        for name, said in (("one", "yes"), ("two", "no")):
            for text in self.both(Path(self.tmpdir) / name):
                self.assertRegex(text, r"Instrumented[^:\n]*: %s\b" % said)

    def test_with_a_state_folder_that_cannot_be_written(self):
        # As in a sandboxed shell, whose complaint would land in the text the model reads.
        repo = self.make_repo(files={"src/a.ts": "// @gitian:todo x\n"})
        self.write(self.tmpdir, {"a-file": ""})
        self.env["GITIAN_DOCS_STATE_DIR"] = os.path.join(self.tmpdir, "a-file", "state")
        self.assertEqual(self.answer(repo), "yes")

    def test_when_the_shell_is_in_another_repo_that_one_is_meant_and_named(self):
        # A session opened in a plain folder of checkouts, working in one of them.
        checkout = self.make_repo("code/app")
        self.write(checkout, {"src/new.ts": "1\n"})
        self.assertFalse(self.hook_says(checkout.parent))
        for text in self.both(checkout / "src"):
            self.assertIn("Instrumented in %s: yes" % checkout, text)
            self.assertIn("src/new.ts", text)
        stored = Path(self.env["GITIAN_DOCS_STATE_DIR"]) / "probe-sess-1"
        self.assertEqual(stored.read_text(encoding="utf-8"), "\t%s\n" % checkout.parent)

    def test_in_a_folder_whose_name_means_something_to_the_shell(self):
        # Claude Code pastes ${CLAUDE_PROJECT_DIR} into a line as text, where the shell reads such a
        # name as code. So no line may carry the folder; the script finds it by the session id.
        repo = self.make_repo("it's a \"$5\" app (copy)")
        self.assertEqual(self.answer(repo), "yes")
        for markdown in (SKILL, COMMAND):
            for line in re.findall(r"!`([^`]+)`", markdown.read_text(encoding="utf-8")):
                self.assertNotIn("CLAUDE_PROJECT_DIR", line)


class ProjectConfig(PreloadTestCase):
    def test_the_command_reads_it_wherever_the_shell_stands_in_the_project(self):
        files = {".gitian/config.yaml": "tags:\n  ADR: {}\n", "src/a.ts": "1\n"}
        repo = self.make_repo(files=files)
        self.hook_says(repo)
        for shell_in in (repo, repo / "src"):
            self.assertRegex(self.preload(COMMAND, shell_in), r"tags:\n +ADR: \{\}")

    def test_the_command_says_when_there_is_none(self):
        repo = self.make_repo(files={"src/a.ts": "// @gitian:todo x\n"})
        self.assertRegex(self.preload(COMMAND, repo), r"config.*: none")


if __name__ == "__main__":
    unittest.main()
