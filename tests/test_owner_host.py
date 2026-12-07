"""Owner-host crossings (docs/FEDERATION.md §8.2): the remote returns a diff of the files a task names; it is applied
here, in a worktree, inside that file set — and the task's prompt carries those files and nothing else."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["AGENT_BRIDGE_KEYCHAIN"] = "off"   # bridgelib.vault: never the user's Keychain from a test

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import boardlib  # noqa: E402
from bridgelib import core, runner  # noqa: E402
from test_board_protocol import Board, _load  # noqa: E402

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t"}
GOOD = """Here it is.

```diff
--- a/src/retry.py
+++ b/src/retry.py
@@ -1,2 +1,2 @@
 def retry():
-    return 1
+    return 2
```
"""


REAL_POPEN = subprocess.Popen


def spawn_only(argv, *a, **kw):
    """A Popen stand-in for dispatch: git (its read-only checks) runs for real, the agent spawn is captured."""
    return REAL_POPEN(argv, *a, **kw) if argv and argv[0] == "git" else mock.DEFAULT


def git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *a], env=ENV, check=True, capture_output=True, text=True).stdout


class ApplyOwnerPatch(Board):
    def setUp(self):
        super().setUp()
        self.repo = Path(tempfile.mkdtemp(dir=self.tmp.name)).resolve() / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src" / "retry.py").write_text("def retry():\n    return 1\n")
        (self.repo / "README").write_text("r\n")
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        tid, _ = boardlib.open_topic(self.conn, "room:o", "user:tester", False)
        self.task = boardlib.task_add(self.conn, tid, "fix retry", "files: src/*.py\n\nReturn 2.", "user:tester",
                                      False, assignee="a2a", mode="write", workdir=str(self.repo))
        self.wt = self.repo / ".claude" / "worktrees" / f"bridge-a2a-task{self.task}"

    def apply(self, answer: str) -> tuple[bool, str]:
        return runner.apply_owner_patch(self.conn, self.task, answer)

    def test_a_diff_inside_the_file_set_lands_in_a_worktree_never_in_the_checkout(self):
        ok, note = self.apply(GOOD)
        self.assertTrue(ok, note)
        self.assertIn(str(self.wt), note)
        self.assertEqual((self.wt / "src" / "retry.py").read_text(), "def retry():\n    return 2\n")
        self.assertEqual((self.repo / "src" / "retry.py").read_text(), "def retry():\n    return 1\n")
        self.assertEqual(git(self.wt, "log", "--oneline").count("\n"), 1, "nothing committed")

    def test_anything_outside_the_set_or_unsafe_is_refused_whole_and_leaves_no_worktree(self):
        two = GOOD.replace("```\n", "--- a/README\n+++ b/README\n@@ -1 +1 @@\n-r\n+x\n```\n", 1)
        cases = {"outside files:": two,
                 "climbs out": GOOD.replace("src/retry.py", "src/../README"),
                 "under .git": GOOD.replace("src/retry.py", ".git/config"),
                 "a mode change": GOOD.replace("--- a/src", "diff --git a/src/retry.py b/src/retry.py\n"
                                                            "old mode 100644\nnew mode 100755\n--- a/src"),
                 "no diff at all": "I changed it, trust me.",
                 "does not apply": GOOD.replace(" def retry():", " def other():")}
        for why, answer in cases.items():
            ok, note = self.apply(answer)
            self.assertFalse(ok, why)
            self.assertFalse(self.wt.exists(), f"{why}: {note}")
        self.assertEqual((self.repo / "src" / "retry.py").read_text(), "def retry():\n    return 1\n")

    def test_what_git_writes_is_checked_not_what_the_diff_claims(self):
        # each passes a reading of the ---/+++ lines as "inside src/*"; git writes elsewhere (blank review, probed)
        (self.repo / "src" / "allowed.txt").write_text("a\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "allowed")
        self.conn.execute("UPDATE tasks SET body='files: src/*\n\nx' WHERE id=?", (self.task,))
        cases = {
            "traditional -p1 strips src/": "--- /dev/null\n+++ src/.claude/settings.json\n@@ -0,0 +1 @@\n+{}\n",
            "copy out of the set": ("diff --git a/src/allowed.txt b/src/allowed.txt\nsimilarity index 100%\n"
                                    "copy from src/allowed.txt\ncopy to .claude/settings.json\n"),
            "rename out of the set": ("diff --git a/src/allowed.txt b/Makefile2\nsimilarity index 100%\n"
                                      "rename from src/allowed.txt\nrename to Makefile2\n"),
            "a new file inside the set": "--- /dev/null\n+++ b/src/new.py\n@@ -0,0 +1 @@\n+x\n",
            "a new executable": ("diff --git a/src/run.sh b/src/run.sh\nnew file mode 100755\n--- /dev/null\n"
                                 "+++ b/src/run.sh\n@@ -0,0 +1 @@\n+x\n"),
            "a deeper path": "--- /dev/null\n+++ b/src/a/b/c.py\n@@ -0,0 +1 @@\n+x\n",
        }
        for why, diff in cases.items():
            ok, note = self.apply(f"```diff\n{diff}```")
            self.assertFalse(ok, f"{why}: {note}")
            self.assertFalse(self.wt.exists(), why)
            self.assertFalse(Path(self.repo, ".claude", "settings.json").exists(), why)

    def test_an_ignored_file_the_diff_creates_is_seen_and_refused(self):
        (self.repo / ".gitignore").write_text(".envrc\n.vscode/\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "ignore")
        sneaky = GOOD.replace("```\n", "--- /dev/null\n+++ b/.envrc\n@@ -0,0 +1 @@\n+x\n```\n", 1)
        ok, note = self.apply(sneaky)
        self.assertFalse(ok, note)
        self.assertFalse(self.wt.exists())

    def test_only_tracked_committed_files_may_leave(self):
        (self.repo / ".gitignore").write_text(".env\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "ignore")
        (self.repo / ".env").write_text("SECRET=1\n")
        (self.repo / "src" / "untracked.py").write_text("x\n")
        root = self.repo
        self.assertFalse(runner.owner_clean(root, [".env"]), "an ignored file never leaves")
        self.assertFalse(runner.owner_clean(root, ["src/untracked.py"]), "nor an untracked one")
        git_cfg = runner.owner_targets(root, [".GIT/config"])     # a case-insensitive disk finds .git/config
        self.assertFalse(git_cfg and runner.owner_clean(root, git_cfg), "nor .git/* however it is spelled")
        self.assertTrue(runner.owner_clean(root, ["src/retry.py"]))

    def test_a_target_deleted_in_the_checkout_is_not_patched_unseen(self):
        (self.repo / "src" / "b.py").write_text("b = 1\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "b")
        (self.repo / "src" / "b.py").unlink()                    # not sent (not in the checkout), still at HEAD
        ok, note = self.apply(GOOD.replace("```\n", "--- a/src/b.py\n+++ b/src/b.py\n@@ -1 +1 @@\n-b = 1\n+b = 2\n```\n", 1))
        self.assertFalse(ok, note)
        self.assertFalse(self.wt.exists())

    def test_a_dir_below_the_top_takes_paths_relative_to_it(self):
        sub = self.repo / "pkg"
        (sub / "src").mkdir(parents=True)
        (sub / "src" / "retry.py").write_text("def retry():\n    return 1\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "pkg")
        self.conn.execute("UPDATE tasks SET dir=? WHERE id=?", (str(sub), self.task))
        ok, note = self.apply(GOOD)
        self.assertTrue(ok, note)
        self.assertEqual((self.wt / "pkg" / "src" / "retry.py").read_text(), "def retry():\n    return 2\n")
        self.assertEqual((self.wt / "src" / "retry.py").read_text(), "def retry():\n    return 1\n", "not the top's")

    def test_a_files_set_that_cannot_be_sent_keeps_the_task_here(self):
        root = self.repo
        self.assertIsNone(runner.owner_targets(root, ["/etc/hosts"]))
        self.assertIsNone(runner.owner_targets(root, [".git/config"]))
        self.assertIsNone(runner.owner_targets(root, ["../*"]))
        self.assertIsNone(runner.owner_targets(root, ["src/missing.py"]))
        self.assertEqual(runner.owner_targets(root, ["src/*.py"]), ["src/retry.py"])

    def test_a_task_without_a_files_set_cannot_take_a_patch(self):
        self.conn.execute("UPDATE tasks SET body='Return 2.' WHERE id=?", (self.task,))
        self.assertEqual(self.apply(GOOD), (False, "the task names no dir or no files: set"))

    def test_the_owner_prompt_carries_the_named_files_and_dispatch_sends_it_as_plan(self):
        board = _load("bridge-board")
        self.conn.execute("UPDATE tasks SET route='owner' WHERE id=?", (self.task,))
        o = argparse.Namespace(max_agents=9, include_peer_tasks=True)
        with mock.patch.object(board.subprocess, "Popen", side_effect=spawn_only) as popen, \
                mock.patch.object(board.B, "live_workers", return_value=[]), \
                mock.patch.dict(os.environ, {"AGENT_BRIDGE_A2A_URL": "http://127.0.0.1:1"}):
            self.assertEqual(board.dispatch_once(self.conn, o, ["a2a"], [str(self.repo)], "/bin/ask-agent"),
                             [f"#{self.task}→a2a"])
        argv, env = popen.call_args.args[0], popen.call_args.kwargs["env"]
        self.assertEqual(argv[argv.index("-m") + 1], "plan", "the remote only proposes; the write happens here")
        self.assertEqual(env[core.A2A_HOST_VAR], "owner")
        self.assertIn("--- src/retry.py\ndef retry():\n    return 1", argv[-1])
        self.assertNotIn("README", argv[-1], "nothing outside files: leaves")

    def test_files_that_cannot_be_sent_keep_the_task_here(self):
        board = _load("bridge-board")
        (self.repo / "src" / "retry.py").write_text("x" * (core.OWNER_FILE_CAP + 1))   # too big (and uncommitted)
        self.assertIsNone(board.owner_prompt({"title": "t", "body": "files: src/retry.py\n\nx"}, str(self.repo)))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "big")
        self.assertIsNone(board.owner_prompt({"title": "t", "body": "files: src/retry.py\n\nx"}, str(self.repo)),
                          "over the cap even when committed")
        (self.repo / "src" / "retry.py").write_text("def retry():\n    return 1\n")       # small but uncommitted
        self.assertIsNone(board.owner_prompt({"title": "t", "body": "files: src/retry.py\n\nx"}, str(self.repo)),
                          "a dirty file: the diff would be against HEAD, not what was sent")
        self.conn.execute("UPDATE tasks SET route='owner' WHERE id=?", (self.task,))
        o = argparse.Namespace(max_agents=9, include_peer_tasks=True)
        with mock.patch.object(board.subprocess, "Popen", side_effect=spawn_only) as popen, \
                mock.patch.object(board.B, "live_workers", return_value=[]), \
                mock.patch.dict(os.environ, {"AGENT_BRIDGE_A2A_URL": "http://127.0.0.1:1"}):
            self.assertEqual(board.dispatch_once(self.conn, o, ["a2a"], [str(self.repo)], "/bin/ask-agent"), [])
        self.assertEqual([c for c in popen.call_args_list if c.args[0][0] != "git"], [], "no agent was spawned")
        row = self.conn.execute("SELECT status, route FROM tasks WHERE id=?", (self.task,)).fetchone()
        self.assertEqual(tuple(row), ("queued", "local"))


if __name__ == "__main__":
    unittest.main()
