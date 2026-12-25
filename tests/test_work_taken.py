"""Whether a `bridge-work` change reached the repository: the blobs the run left, read against the repo's history."""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))

from bridgelib import ledger  # noqa: E402

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t"}


def git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *a], env=ENV, check=True, capture_output=True, text=True).stdout


class WorkTaken(unittest.TestCase):
    """A repo with a.txt and c.txt; the run's worktree edits a, adds b and deletes c — as bridge-work leaves it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("a0\n")
        (self.repo / "c.txt").write_text("c0\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD").strip()
        self.wt = Path(self.tmp.name) / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "bridge/x", str(self.wt), self.base)
        (self.wt / "a.txt").write_text("a1\n")
        (self.wt / "b c\u00e9.txt").write_text("b1\n")            # a space and a non-ASCII character in the name
        (self.wt / "c.txt").unlink()
        os.symlink("a.txt", self.wt / "link")
        self.files = _load("bridge-work").touched(self.wt, self.base)
        blobs = ledger.final_blobs(self.wt, self.files)
        self.row = {"type": "work", "name": "x", "ok": True, "repo": str(self.repo), "base": self.base,
                    "base_ref": "main", "worktree": str(self.wt), "blobs": blobs}

    def tearDown(self):
        self.tmp.cleanup()

    def commit_on_main(self, files: dict[str, str | None]) -> None:
        for f, text in files.items():
            if text is None:
                (self.repo / f).unlink()
            else:
                (self.repo / f).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "take")

    def test_the_blobs_name_every_touched_file_whole_a_deletion_as_none_and_leave_a_symlink_out(self):
        self.assertEqual(self.files, ["a.txt", "b c\u00e9.txt", "c.txt", "link"])
        self.assertEqual(set(self.row["blobs"]), {"a.txt", "b c\u00e9.txt", "c.txt"})
        self.assertIsNone(self.row["blobs"]["c.txt"])
        self.assertEqual(self.row["blobs"]["b c\u00e9.txt"], git(self.wt, "hash-object", "b c\u00e9.txt").strip())

    def test_a_change_committed_in_the_worktree_and_merged_has_landed(self):
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-q", "-m", "work")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "merge", "bridge/x")
        self.assertEqual(ledger.work_taken(self.row), "landed")

    def test_the_verdict_reads_the_branch_the_run_was_cut_from_whatever_the_checkout_is_on(self):
        self.commit_on_main({"a.txt": "a1\n", "b c\u00e9.txt": "b1\n", "c.txt": None})
        git(self.repo, "checkout", "-q", "-b", "other", self.base)
        self.assertEqual(ledger.work_taken(self.row), "landed")
        self.assertEqual(ledger.work_taken({**self.row, "base_ref": "gone"}), "pending")    # HEAD: other

    def test_a_file_taken_then_changed_on_the_branch_is_partly(self):
        self.commit_on_main({"a.txt": "a1\n", "b c\u00e9.txt": "b1\n", "c.txt": None})
        self.commit_on_main({"a.txt": "a2 a human fix\n"})
        self.assertEqual(ledger.work_taken(self.row), "partly")

    def test_the_same_content_copied_and_committed_on_main_has_landed(self):
        self.commit_on_main({"a.txt": "a1\n", "b c\u00e9.txt": "b1\n", "c.txt": None})
        self.assertEqual(ledger.work_taken(self.row), "landed")

    def test_some_files_taken_is_partly(self):
        self.commit_on_main({"b c\u00e9.txt": "b1\n"})
        self.assertEqual(ledger.work_taken(self.row), "partly")

    def test_a_file_edited_before_commit_did_not_land_as_the_run_left_it(self):
        self.commit_on_main({"a.txt": "a1 edited\n", "b c\u00e9.txt": "b1 edited\n", "c.txt": "c0 edited\n"})
        self.assertEqual(ledger.work_taken(self.row), "pending")

    def test_nothing_taken_is_pending_while_the_worktree_stays_and_dropped_once_it_is_gone(self):
        self.assertEqual(ledger.work_taken(self.row), "pending")
        git(self.repo, "worktree", "remove", "--force", str(self.wt))
        self.assertEqual(ledger.work_taken(self.row), "dropped")

    def test_a_row_from_before_the_record_or_a_repo_git_cannot_read_has_no_verdict(self):
        self.assertIsNone(ledger.work_taken({"type": "work", "name": "old", "ok": True}))
        self.assertIsNone(ledger.work_taken({**self.row, "base": "0" * 40}))


def _load(tool: str = "bridge-plan"):
    loader = importlib.machinery.SourceFileLoader(f"{tool.replace('-', '_')}_taken", str(BIN / tool))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class LearnPrintsTaken(unittest.TestCase):
    def learn(self, rows: list[dict], verdicts: dict[str, str]) -> str:
        plan = _load()
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(ledger, "LEDGER", Path(d) / "ledger.jsonl"), \
                mock.patch.object(ledger, "rows", lambda: rows), \
                mock.patch.object(ledger, "work_taken", lambda r: verdicts.get(r.get("v", r["name"]))), \
                mock.patch.dict(os.environ, {"BRIDGE_DOC_ROOTS": d}), redirect_stdout(out):
            plan.learn(argparse.Namespace(backfill=False, days=30, replay=False, team=False))
        return out.getvalue()

    @staticmethod
    def work(name: str, ok: bool = True, repo: str = "/r", v: str | None = None) -> dict:
        return {"type": "work", "ts": int(time.time()), "name": name, "ok": ok, "repo": repo, "rounds": 1,
                "v": v or name}

    def test_counts_ready_changes_by_what_became_of_them_and_suggests_below_half_landed(self):
        rows = [self.work(f"w{i}") for i in range(6)] + [self.work("red", ok=False)]
        got = self.learn(rows, {"w0": "landed", "w1": "landed", "w2": "dropped", "w3": "dropped", "w4": "partly",
                                "w5": "pending", "red": "dropped"})
        self.assertIn("taken (READY changes on the branch they were cut from, as the run left them): "
                      "landed=2 partly=1 dropped=2 pending=1", got)
        self.assertIn("implement: only 2/5 READY bridge-work changes landed unchanged", got)

    def test_a_retry_of_one_name_in_one_repo_counts_once_by_its_last_run(self):
        rows = [self.work("w", v="first"), self.work("w", v="last"), self.work("w", repo="/other", v="first")]
        got = self.learn(rows, {"first": "dropped", "last": "landed"})
        self.assertIn("as the run left them): landed=1 dropped=1\n", got)

    def test_a_ready_run_followed_by_a_failed_retry_is_not_counted(self):
        rows = [self.work("w", v="ready"), self.work("w", ok=False, v="failed"), self.work("u")]
        got = self.learn(rows, {"ready": "landed", "failed": "dropped", "u": "pending"})
        self.assertIn("as the run left them): pending=1\n", got)

    def test_runs_stopped_by_a_narrow_file_set_are_told_to_widen_it(self):
        rows = [{**self.work("a", ok=False), "needs_files": ["src/job.py"]}, {**self.work("b"), "needs_files": []},
                self.work("c")]                                                 # a row from before the field
        self.assertIn("1/3 bridge-work runs left the task open in files outside", self.learn(rows, {}))
        self.assertNotIn("left the task open", self.learn(rows[1:], {}))


if __name__ == "__main__":
    unittest.main()
