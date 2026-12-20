"""Behavior tests for `bridge-board` anti-duplicate-build, per-checkout serialization, lease integration, and CPU load
throttling:
  1. `task_add_dedup` & MCP `board_task_add`: coalesces duplicate open tasks in the same topic + checkout + mode.
  2. `dispatch_once`: serializes builds/writes (and `--max-per-repo 1` default) within one checkout while allowing
     parallel work across distinct checkouts/worktrees; auto-acquires & auto-releases `leases` rows.
  3. `task_claim` (`board_task_claim`): prevents two interactive/MCP agents from claiming concurrent builds/writes in
     the same checkout, skips to non-conflicting repos on auto-claim, and respects manual `lease_acquire`.
  4. `--max-load`: never starves the 1st local run, throttles 2nd+ parallel local workers when system load is high.
"""
from __future__ import annotations

import argparse
import io
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import boardlib  # noqa: E402
from test_board_protocol import USER, Board, _load  # noqa: E402


class BoardBuildConcurrencyTests(Board):
    def setUp(self):
        super().setUp()
        self.repo_a = self.home / "repo_a"
        self.repo_b = self.home / "repo_b"
        for r in (self.repo_a, self.repo_b):
            (r / ".git").mkdir(parents=True)
            (r / "src").mkdir()

    def test_task_add_dedup_coalesces_identical_open_tasks_until_closed(self):
        tid, _ = boardlib.open_topic(self.conn, "room:build-dedup", USER, False)
        t1, d1 = boardlib.task_add_dedup(self.conn, tid, "Run cargo build", "cargo build --release",
                                         USER, False, "any", "ask", str(self.repo_a))
        self.assertFalse(d1)
        # Same task (even with extra whitespace / message-id header) coalesces to t1
        t2, d2 = boardlib.task_add_dedup(self.conn, tid, "  run   cargo build ",
                                         "message-id: abc123\ncargo build --release",
                                         USER, False, "claude", "ask", str(self.repo_a / "src"))
        self.assertTrue(d2)
        self.assertEqual(t1, t2)

        # Explicit opt-out (`dedup=False` / `allow_duplicate=True`) creates a distinct row
        t3, d3 = boardlib.task_add_dedup(self.conn, tid, "Run cargo build", "cargo build --release",
                                         USER, False, "any", "ask", str(self.repo_a), dedup=False)
        self.assertFalse(d3)
        self.assertNotEqual(t1, t3)
        boardlib.task_cancel(self.conn, t3, USER)

        # Once t1 is cancelled/done, re-queuing creates a fresh task
        boardlib.task_cancel(self.conn, t1, USER)
        t4, d4 = boardlib.task_add_dedup(self.conn, tid, "Run cargo build", "cargo build --release",
                                         USER, False, "any", "ask", str(self.repo_a))
        self.assertFalse(d4)
        self.assertNotEqual(t1, t4)

    def test_dispatch_serializes_same_repo_builds_allows_other_repo_and_manages_auto_lease(self):
        board = _load("bridge-board")
        tid, _ = boardlib.open_topic(self.conn, "room:repo-mutex", USER, False)
        t_a1 = boardlib.task_add(self.conn, tid, "Build backend", "cargo build", USER, False,
                                 "claude", "ask", str(self.repo_a))
        t_a2 = boardlib.task_add(self.conn, tid, "Run unit tests", "cargo test", USER, False,
                                 "agy", "ask", str(self.repo_a / "src"))
        t_b1 = boardlib.task_add(self.conn, tid, "Build web", "bun run build", USER, False,
                                 "agy", "ask", str(self.repo_b))
        o = argparse.Namespace(max_agents=3, max_per_repo=1, max_load=0.0, include_peer_tasks=False,
                               add_dir=[], watch=0)
        err = io.StringIO()
        with mock.patch.object(board.subprocess, "Popen"), \
                mock.patch.object(board.B, "live_workers", return_value=[]), \
                redirect_stderr(err):
            started = board.dispatch_once(self.conn, o, ["claude", "agy"], [], "/bin/ask-agent")

        # repo_a starts ONLY t_a1 on claude; t_a2 in repo_a/src waits; t_b1 in repo_b starts on agy in parallel!
        self.assertEqual(started, [f"#{t_a1}→claude", f"#{t_b1}→agy"])
        self.assertIn(f"task #{t_a2}: repo", err.getvalue())
        self.assertIn("active build/write run", err.getvalue())

        # Active build auto-lease is visible to other holders on repo_a, and auto-releases when t_a1 finishes
        conflicts = boardlib.lease_check(self.conn, str(self.repo_a), ["src/main.rs"], "agy@primary", exclusive=True)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["holder"], f"claude:task{t_a1}")

        boardlib.task_done(self.conn, f"claude:task{t_a1}", t_a1, "built ok", "done")
        self.assertEqual(boardlib.lease_check(self.conn, str(self.repo_a), ["src/main.rs"], "agy@primary"), [])

        # Even with `--max-per-repo 2`, two concurrent BUILD tasks in the same repo stay serialized,
        # whereas two pure read-only non-build `ask` tasks may run in parallel when `--max-per-repo 2` is set
        boardlib.task_done(self.conn, f"agy:task{t_b1}", t_b1, "web ok", "done")
        t_a3 = boardlib.task_add(self.conn, tid, "gradle check", "./gradlew test", USER, False,
                                 "claude", "ask", str(self.repo_a))
        o_two = argparse.Namespace(max_agents=3, max_per_repo=2, max_load=0.0, include_peer_tasks=False,
                                   add_dir=[], watch=0)
        with mock.patch.object(board.subprocess, "Popen"), \
                mock.patch.object(board.B, "live_workers", return_value=[]), \
                redirect_stderr(io.StringIO()):
            started_builds = board.dispatch_once(self.conn, o_two, ["claude", "agy"], [], "/bin/ask-agent")
        self.assertEqual(started_builds, [f"#{t_a2}→agy"], "second build in same repo must still wait")
        boardlib.task_done(self.conn, f"agy:task{t_a2}", t_a2, "done", "done")
        boardlib.task_cancel(self.conn, t_a3, USER)

        r1 = boardlib.task_add(self.conn, tid, "Explain auth flow", "Read auth.py only", USER, False,
                               "claude", "ask", str(self.repo_a))
        r2 = boardlib.task_add(self.conn, tid, "Summarize routes", "Read routes.py only", USER, False,
                               "agy", "ask", str(self.repo_a))
        with mock.patch.object(board.subprocess, "Popen"), \
                mock.patch.object(board.B, "live_workers", return_value=[]):
            started_reads = board.dispatch_once(self.conn, o_two, ["claude", "agy"], [], "/bin/ask-agent")
        self.assertEqual(started_reads, [f"#{r1}→claude", f"#{r2}→agy"])

    def test_task_claim_blocks_concurrent_repo_builds_skips_to_free_repo_and_honors_manual_lease(self):
        tid, _ = boardlib.open_topic(self.conn, "room:claim-mutex", USER, False)
        # Manual lease by primary blocks heavy/build claim in repo_a
        boardlib.lease_acquire(self.conn, str(self.repo_a), ["src/**"], "user:owner", reason="manual build")
        b1 = boardlib.task_add(self.conn, tid, "mvn package", "mvn test", USER, False, "any", "ask", str(self.repo_a))
        with self.assertRaisesRegex(boardlib.BoardError, "locked by lease"):
            boardlib.task_claim(self.conn, "claude@primary", "claude", b1)
        boardlib.lease_release(self.conn, "user:owner", repo=str(self.repo_a))

        # Now claude@primary claims b1; agy@primary cannot claim b2 in repo_a, and auto-claim picks b3 in repo_b!
        b2 = boardlib.task_add(self.conn, tid, "mvn verify", "mvn test", USER, False, "any", "ask", str(self.repo_a))
        b3 = boardlib.task_add(self.conn, tid, "pytest suite", "pytest", USER, False, "any", "ask", str(self.repo_b))
        c1 = boardlib.task_claim(self.conn, "claude@primary", "claude", b1)
        self.assertEqual(c1["id"], b1)

        with self.assertRaisesRegex(boardlib.BoardError, "active build/write run"):
            boardlib.task_claim(self.conn, "agy@primary", "agy", b2)

        c_auto = boardlib.task_claim(self.conn, "agy@primary", "agy")
        self.assertEqual(c_auto["id"], b3, "auto-claim skips busy repo_a and takes free repo_b")

    def test_dispatch_max_load_allows_first_worker_and_throttles_additional_parallel_workers(self):
        board = _load("bridge-board")
        tid, _ = boardlib.open_topic(self.conn, "room:load-guard", USER, False)
        t1 = boardlib.task_add(self.conn, tid, "Build repo A", "cargo build", USER, False,
                               "claude", "ask", str(self.repo_a))
        t2 = boardlib.task_add(self.conn, tid, "Build repo B", "cargo build", USER, False,
                               "agy", "ask", str(self.repo_b))
        o = argparse.Namespace(max_agents=3, max_per_repo=1, max_load=8.0, include_peer_tasks=False,
                               add_dir=[], watch=0)
        err = io.StringIO()
        with mock.patch.object(board, "_system_load1", return_value=12.5), \
                mock.patch.object(board.subprocess, "Popen"), \
                mock.patch.object(board.B, "live_workers", return_value=[]), \
                redirect_stderr(err):
            started = board.dispatch_once(self.conn, o, ["claude", "agy"], [], "/bin/ask-agent")
        self.assertEqual(started, [f"#{t1}→claude"], "1st worker still runs; 2nd parallel worker throttled under load")
        self.assertIn("system load 12.5 >= --max-load 8.0", err.getvalue())


if __name__ == "__main__":
    unittest.main()
