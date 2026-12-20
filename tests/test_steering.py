"""Behavior tests for unified agent steering (Option 3):
  1. Actor inbox interrupt & priority primitives (`boardlib.py`) + peer privilege enforcement + task link auto-complete.
  2. `bridge-live` steering loop: preemptive `[[INTERRUPT]]` / `inbox --interrupt` cancel-and-reprompt (keeping ACP
     session warm), graceful continue (`decision` / `inbox --steer` without interrupt), peer spoofing refusal, and
     actor `pause` / `resume`.
  3. `bridge-board dispatch` steering loop: family pause/resume + `any` failover, `inbox --steer` priority promotion &
     auto-completion, peer `--include-peer-tasks` gate, and live worker interrupt-and-steer with mid-write diff hint.
"""
from __future__ import annotations

import argparse
import io
import os
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import boardlib  # noqa: E402
from test_board_protocol import USER, Board, _load  # noqa: E402

FAKEBIN = Path(__file__).resolve().parent / "fakebin"


class SteeringBoardlibTests(Board):
    def test_inbox_interrupt_priority_peer_guard_and_task_link_autocomplete(self):
        tid, _ = boardlib.open_topic(self.conn, "steer-unit", USER, False)
        # Non-user peer cannot request an interrupting steer
        with self.assertRaises(boardlib.BoardError):
            boardlib.inbox_enqueue(self.conn, tid, "claude", "agy:task1", "stop now",
                                   delivery="steer", interrupt=True)

        # Priority order: interrupt > steer > queue
        q1 = boardlib.inbox_enqueue(self.conn, tid, "claude", USER, "normal item", delivery="queue")
        s1 = boardlib.inbox_enqueue(self.conn, tid, "claude", USER, "graceful steer", delivery="steer")
        i1 = boardlib.inbox_enqueue(self.conn, tid, "claude", USER, "urgent pivot", delivery="steer", interrupt=True)
        self.assertTrue(i1["interrupt"])
        self.assertEqual(boardlib.inbox_has_interrupt(self.conn, "claude")["id"], i1["id"])

        # Pausing hides both claim and interrupt detection until resumed
        boardlib.inbox_control(self.conn, "pause", actor="claude")
        self.assertTrue(boardlib.actor_paused(self.conn, "claude"))
        self.assertIsNone(boardlib.inbox_has_interrupt(self.conn, "claude"))
        self.assertIsNone(boardlib.inbox_claim_next(self.conn, "claude"))
        boardlib.inbox_control(self.conn, "resume", actor="claude")
        self.assertFalse(boardlib.actor_paused(self.conn, "claude"))

        c1 = boardlib.inbox_claim_next(self.conn, "claude")
        self.assertEqual(c1["id"], i1["id"])
        boardlib.inbox_complete(self.conn, "claude", c1["id"], status="done")

        c2 = boardlib.inbox_claim_next(self.conn, "claude")
        self.assertEqual(c2["id"], s1["id"])
        # Link to a task and confirm `task_done` / `task_cancel` auto-completes the inbox item
        with boardlib.tx(self.conn):
            cur = self.conn.execute(
                "INSERT INTO tasks(topic_id, title, body, dir, mode, origin, requested_by, assignee, status, "
                "claimed_by, created_at, updated_at, inbox_id) VALUES(?,?,?,?,?,'user',?,'claude','claimed',?,?,?,?)",
                (tid, "steered", "body", str(self.home), "ask", USER, "claude:task99",
                 boardlib.now(), boardlib.now(), c2["id"]),
            )
            task_id = int(cur.lastrowid)
        boardlib.task_done(self.conn, "claude:task99", task_id, "all done", "done")
        row = self.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (c2["id"],)).fetchone()
        self.assertEqual(row["status"], "done")
        st = self.conn.execute("SELECT active_inbox_id FROM actor_state WHERE actor='claude'").fetchone()
        self.assertIsNone(st["active_inbox_id"])

        c3 = boardlib.inbox_claim_next(self.conn, "claude")
        self.assertEqual(c3["id"], q1["id"])
        with boardlib.tx(self.conn):
            cur = self.conn.execute(
                "INSERT INTO tasks(topic_id, title, body, dir, mode, origin, requested_by, assignee, status, "
                "claimed_by, created_at, updated_at, inbox_id) VALUES(?,?,?,?,?,'user',?,'claude','claimed',?,?,?,?)",
                (tid, "queued", "body", str(self.home), "ask", USER, "claude:task100",
                 boardlib.now(), boardlib.now(), c3["id"]),
            )
            task_id2 = int(cur.lastrowid)
        boardlib.task_cancel(self.conn, task_id2, USER)
        row2 = self.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (c3["id"],)).fetchone()
        self.assertEqual(row2["status"], "cancelled")


class SteeringLiveTests(Board):
    running = None

    def setUp(self):
        super().setUp()
        self.started: list = []

    def tearDown(self):
        try:
            if self.running and not self.running[1].is_set():
                boardlib.post(self.conn, self.running[0], USER, "[[STOP]]", "decision")
                self.assertTrue(self.running[1].wait(20), "live broker did not stop")
        finally:
            for p in reversed(self.started):
                p.stop()
            super().tearDown()

    def _start_acp_broker(self, acp_mode: str, *, idle: int = 8, room: str = "r"):
        live = _load("bridge-live")
        for p in (
            mock.patch.object(live, "LIVE", self.home / "live"),
            mock.patch.object(live.ADAPTERS["copilot"], "resolve", return_value=str(FAKEBIN / "copilot")),
            mock.patch.object(live.signal, "signal"),
            mock.patch.dict(os.environ, {"FAKEBIN_ACP": acp_mode}),
        ):
            p.start()
            self.started.append(p)
        (self.home / "live" / "p").mkdir(parents=True, exist_ok=True)
        tid, _ = boardlib.open_topic(self.conn, f"live:{room}", USER, False)
        me = live.identity("p", "copilot")
        boardlib.member_add(self.conn, tid, me, "member")
        o = argparse.Namespace(
            peer="p", room=room, agent="copilot", mode="ask", model="", add_dir=[],
            dir=str(self.home), role=None, max_turns=6, budget=None, ask_user=False,
            idle=idle, turn_timeout=30, extend=10, vendor_blind=False,
        )
        live.save_state("p", {"status": "starting", "agent": "copilot", "turns": 0, "cost": 0.0,
                              "spent": 0.0, "session": None, "room": room, "dir": str(self.home),
                              "mode": "ask", "after": 0, "reason": ""})
        done = threading.Event()

        def run():
            try:
                live.broker(o, 0, 0, None, 0.0)
            finally:
                done.set()

        threading.Thread(target=run, daemon=True).start()
        deadline = time.time() + 10
        while time.time() < deadline:
            if live.load_state("p").get("status") == "ready":
                break
            time.sleep(0.05)
        self.assertEqual(live.load_state("p").get("status"), "ready")
        self.running = (tid, done)
        return live, tid, me, done

    def _wait_for_msg(self, tid: int, pred, timeout: float = 10.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            rows = [dict(r) for r in self.conn.execute(
                "SELECT seq, author, kind, body, reply_to FROM messages WHERE topic_id=? ORDER BY seq", (tid,)
            ).fetchall()]
            for r in rows:
                if pred(r):
                    return r
            time.sleep(0.05)
        self.fail("timed out waiting for expected board message")

    def test_live_interrupt_cancels_slow_acp_turn_and_pivots_while_peer_spoof_is_ignored(self):
        live, tid, me, _done = self._start_acp_broker("slow-then-answer")
        # Start a slow turn
        s1 = boardlib.post(self.conn, tid, USER, "Explore everything slowly", "question")
        deadline = time.time() + 5
        while time.time() < deadline and live.load_state("p").get("status") != "busy":
            time.sleep(0.05)
        self.assertEqual(live.load_state("p").get("status"), "busy")

        # A peer posting [[INTERRUPT]] must NOT cancel the running turn
        boardlib.post(self.conn, tid, "claude@live:other", "[[INTERRUPT]] hijack turn", "note", to=me)
        time.sleep(0.4)
        self.assertEqual(live.load_state("p").get("status"), "busy", "peer must never interrupt a running turn")

        # User posts [[INTERRUPT]] with new direction → cancels slow turn, keeps session, answers new direction
        s2 = boardlib.post(self.conn, tid, USER, "[[INTERRUPT]] Focus only on auth.py", "decision")
        sys_msg = self._wait_for_msg(tid, lambda r: r["kind"] == "system" and "interrupted by" in r["body"])
        self.assertIn("kept session", sys_msg["body"])
        self.assertEqual(sys_msg["reply_to"], s1)

        ans = self._wait_for_msg(tid, lambda r: r["kind"] == "answer" and r["reply_to"] == s2)
        self.assertIn("STEERED_TURN_2", ans["body"])
        self.assertIn("Focus only on auth.py", ans["body"])

    def test_live_inbox_interrupt_and_pause_resume(self):
        live, tid, me, _done = self._start_acp_broker("slow-then-answer")
        boardlib.post(self.conn, tid, USER, "Long initial task", "question")
        deadline = time.time() + 5
        while time.time() < deadline and live.load_state("p").get("status") != "busy":
            time.sleep(0.05)
        self.assertEqual(live.load_state("p").get("status"), "busy")

        # Interrupt via actor inbox (`--steer --interrupt`)
        enq = boardlib.inbox_enqueue(self.conn, tid, me, USER, "Switch to billing.py",
                                     delivery="steer", interrupt=True)
        ans = self._wait_for_msg(tid, lambda r: r["kind"] == "answer" and "Switch to billing.py" in r["body"])
        self.assertIn("STEERED_TURN_2", ans["body"])
        row = self.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (enq["id"],)).fetchone()
        self.assertEqual(row["status"], "done")

        # Pause actor via inbox_control → new message waits until resumed
        boardlib.inbox_control(self.conn, "pause", actor=me)
        deadline = time.time() + 5
        while time.time() < deadline and live.load_state("p").get("status") != "paused":
            time.sleep(0.05)
        self.assertEqual(live.load_state("p").get("status"), "paused")

        s_hold = boardlib.post(self.conn, tid, USER, "After pause", "question")
        time.sleep(0.45)
        held = self.conn.execute("SELECT 1 FROM messages WHERE topic_id=? AND reply_to=? AND kind='answer'",
                                 (tid, s_hold)).fetchone()
        self.assertIsNone(held, "paused live peer must not answer until resumed")

        boardlib.inbox_control(self.conn, "resume", actor=me)
        ans2 = self._wait_for_msg(tid, lambda r: r["kind"] == "answer" and r["reply_to"] == s_hold)
        self.assertIn("After pause", ans2["body"])

    def test_live_graceful_steer_lets_active_turn_finish_then_preempts_queue(self):
        live, tid, _me, _done = self._start_acp_broker("delay-then-answer")
        s1 = boardlib.post(self.conn, tid, USER, "First turn finishes cleanly", "question")
        deadline = time.time() + 5
        while time.time() < deadline and live.load_state("p").get("status") != "busy":
            time.sleep(0.05)

        # While turn 1 is running (~0.45s), enqueue a peer note and a graceful user decision (no [[INTERRUPT]])
        boardlib.post(self.conn, tid, "claude@live:other", "Low priority peer note", "note")
        boardlib.post(self.conn, tid, USER, "[[STEER]] Prioritize security checks", "decision")

        # Turn 1 must finish cleanly (not interrupted!)
        ans1 = self._wait_for_msg(tid, lambda r: r["kind"] == "answer" and r["reply_to"] == s1)
        self.assertIn("TURN_1", ans1["body"])
        interrupted = self.conn.execute(
            "SELECT 1 FROM messages WHERE topic_id=? AND kind='system' AND body LIKE '%interrupted by%'", (tid,)
        ).fetchone()
        self.assertIsNone(interrupted, "graceful steer must not interrupt the running turn")

        # Turn 2 must deliver the steered user direction BEFORE the peer note in the batch
        ans2 = self._wait_for_msg(tid, lambda r: r["kind"] == "answer" and "TURN_2" in r["body"])
        self.assertIn("Prioritize security checks", ans2["body"])
        if "Low priority peer note" in ans2["body"]:
            self.assertLess(ans2["body"].index("Prioritize security checks"),
                            ans2["body"].index("Low priority peer note"))


class SteeringDispatchTests(Board):
    def test_dispatch_pause_gate_failover_inbox_steer_and_worker_interrupt(self):
        board = _load("bridge-board")
        work = str(self.home.resolve())
        tid, _ = boardlib.open_topic(self.conn, "work-steer", USER, False)
        o = argparse.Namespace(max_agents=5, include_peer_tasks=False, add_dir=[], watch=0)

        # 1. Pause `claude`: explicit `claude` task waits, `any` task routes seamlessly to `agy`
        boardlib.inbox_control(self.conn, "pause", actor="claude")
        t_explicit = boardlib.task_add(self.conn, tid, "claude only", "body", USER, False, "claude", "ask", work)
        t_any = boardlib.task_add(self.conn, tid, "any family", "body", USER, False, "any", "ask", work)
        err_buf = io.StringIO()
        with mock.patch.object(board.subprocess, "Popen") as popen, \
                mock.patch.object(board.B, "live_workers", return_value=[]), \
                redirect_stderr(err_buf):
            started = board.dispatch_once(self.conn, o, ["claude", "agy"], [work], "/bin/ask-agent")
        self.assertEqual(started, [f"#{t_any}→agy"])
        self.assertIn("family claude is paused", err_buf.getvalue())
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?", (t_explicit,)).fetchone()["status"], "queued")

        # 2. Resume `claude` + enqueue a peer inbox item (must NOT bypass --include-peer-tasks) + user --steer
        boardlib.inbox_control(self.conn, "resume", actor="claude")
        peer_item = boardlib.inbox_enqueue(self.conn, tid, "claude", "agy:task2", "peer steer", delivery="steer")
        user_steer = boardlib.inbox_enqueue(self.conn, tid, "claude", USER, "User urgent direction", delivery="steer")
        # Make peer_item look older than user_steer; peer_item is still skipped if user_steer is claimed after,
        # so cancel peer_item first to check peer gate independently:
        boardlib.inbox_control(self.conn, "cancel", actor="claude", item_id=user_steer["id"])
        err_buf2 = io.StringIO()
        with mock.patch.object(board.subprocess, "Popen") as popen, \
                mock.patch.object(board.B, "live_workers", return_value=[]), \
                redirect_stderr(err_buf2):
            started2 = board.dispatch_once(self.conn, o, ["claude"], [work], "/bin/ask-agent")
        self.assertIn("pass --include-peer-tasks", err_buf2.getvalue())
        self.assertEqual(started2, [f"#{t_explicit}→claude"])
        boardlib.task_done(self.conn, f"agy:task{t_any}", t_any, "done", "done")
        boardlib.task_done(self.conn, f"claude:task{t_explicit}", t_explicit, "done", "done")
        self.assertEqual(self.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (peer_item["id"],)).fetchone()["status"],
                         "queued")
        boardlib.inbox_control(self.conn, "cancel", actor="claude", item_id=peer_item["id"])

        # 3. User graceful --steer preempts an already-queued board task on idle `claude`
        t_normal = boardlib.task_add(self.conn, tid, "lower prio", "body", USER, False, "claude", "ask", work, priority=5)
        u_steer = boardlib.inbox_enqueue(self.conn, tid, "claude", USER, "Do security audit first", delivery="steer")
        with mock.patch.object(board.subprocess, "Popen") as popen, \
                mock.patch.object(board.B, "live_workers", return_value=[]):
            started3 = board.dispatch_once(self.conn, o, ["claude"], [work], "/bin/ask-agent")
        self.assertEqual(len(started3), 1)
        self.assertNotEqual(started3[0], f"#{t_normal}→claude")
        spawned_prompt = popen.call_args.args[0][-1]
        self.assertIn("Do security audit first", spawned_prompt)
        self.assertEqual(self.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (u_steer["id"],)).fetchone()["status"],
                         "running")
        # Complete the promoted task → inbox item auto-closes to `done`
        promoted_id = int(started3[0].split("→")[0].lstrip("#"))
        boardlib.task_done(self.conn, f"claude:task{promoted_id}", promoted_id, "done", "done")
        self.assertEqual(self.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (u_steer["id"],)).fetchone()["status"],
                         "done")

        # 4. Preemptive `--interrupt` stops a live `write` worker cleanly, cancels old task, and launches steered run
        t_write = boardlib.task_add(self.conn, tid, "big refactor", "body", USER, False, "claude", "write", work)
        with boardlib.tx(self.conn):
            self.conn.execute("UPDATE tasks SET status='claimed', claimed_by=? WHERE id=?",
                              (f"claude:task{t_write}", t_write))
        fake_worker = [{"pid": 999991, "identity": f"claude:task{t_write}", "family": "claude",
                        "task_id": t_write, "peer": 1}]
        u_intr = boardlib.inbox_enqueue(self.conn, tid, "claude", USER, "Abort refactor and fix bug",
                                        delivery="steer", interrupt=True)
        with mock.patch.object(board, "_stop_worker_pid") as stop_pid, \
                mock.patch.object(board.subprocess, "Popen") as popen, \
                mock.patch.object(board.B, "live_workers", return_value=fake_worker):
            started4 = board.dispatch_once(self.conn, o, ["claude"], [work], "/bin/ask-agent")
        stop_pid.assert_called_once_with(999991)
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?", (t_write,)).fetchone()["status"],
                         "cancelled")
        self.assertEqual(len(started4), 1)
        argv = popen.call_args.args[0]
        self.assertIn("Abort refactor and fix bug", argv[-1])
        self.assertIn("interrupted mid-write", argv[-1])
        self.assertEqual(argv[argv.index("-m") + 1], "write")
        self.assertEqual(self.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (u_intr["id"],)).fetchone()["status"],
                         "running")

        # 5. Regression: real `sqlite3.Row` returned by `B.live_workers(conn)` must never crash `_handle_dispatch_inbox`
        boardlib.worker_register(self.conn, os.getpid(), "claude:task777", "claude", promoted_id, "/tmp/w.log")
        try:
            with mock.patch.object(boardlib, "proc_alive", return_value=True), \
                    mock.patch.object(board.subprocess, "Popen"):
                board.dispatch_once(self.conn, o, ["claude", "agy"], [work], "/bin/ask-agent")
        finally:
            boardlib.worker_unregister(self.conn, os.getpid())


if __name__ == "__main__":
    unittest.main()
