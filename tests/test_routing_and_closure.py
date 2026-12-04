"""Unit tests for audience/listener awareness, handoff pairing, specialist task dispatch, and closure readiness."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import boardlib  # noqa: E402
from bridgelib import ledger, runner  # noqa: E402
from test_board_protocol import Board, _load  # noqa: E402

USER = "user:tester"
CLAUDE = "claude@primary"
CURSOR = "cursor@live:dev"
AGY = "agy@live:web"


class TestRoutingAndClosure(Board):
    def test_missing_role_listener_rejected_and_handoff_requires_owner(self):
        tid, _ = boardlib.open_topic(self.conn, "room:mesh", USER, False)
        boardlib.member_add(self.conn, tid, CLAUDE, "leader")

        # Posting a request or handoff to an unheld @role in a topic with members fails fast
        for kind, body in (
            ("request", "shape: file:line\n\nAudit retry."),
            ("handoff", "expect: tests passing\n\nTake over auth."),
        ):
            with self.assertRaisesRegex(boardlib.BoardError, "no active member holds @nonexistent"):
                boardlib.post(self.conn, tid, USER, body, kind, to="@nonexistent")

        # Handoff without a target receiver is refused
        with self.assertRaisesRegex(boardlib.BoardError, "kind=handoff needs to="):
            boardlib.post(self.conn, tid, USER, "unowned work", "handoff")

    def test_board_post_delivery_warnings_and_obligation_tracking(self):
        board = _load("bridge-board")
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_AGENT": "claude", "AGENT_BRIDGE_USER": "tester"}):
            lead = board.Server()
            self.addCleanup(lead.conn.close)
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_IDENTITY": CURSOR, "AGENT_BRIDGE_HOP": "1"}):
            peer = board.Server()
            self.addCleanup(peer.conn.close)

        lead.call("board_open", {"name": "room:pair"})
        lead.call("board_join", {"topic": "room:pair", "agent": CURSOR, "role": "root-cause"})

        # Posting a handoff to @root-cause resolves concrete listener and tracks open obligation
        res = json.loads(
            lead.call(
                "board_post",
                {
                    "topic": "room:pair",
                    "body": "expect: root cause file:line\n\nTrace retry timeout.",
                    "kind": "handoff",
                    "to": "@root-cause",
                },
            )["content"][0]["text"]
        )
        seq = res["seq"]
        self.assertEqual(res["delivered_to"], [CURSOR])
        self.assertTrue(res["awaiting_reply"])
        self.assertEqual(res["expected"], "root cause file:line")

        # Unreachable explicit target gets an explicit warning
        warn_res = json.loads(
            lead.call(
                "board_post",
                {"topic": "room:pair", "body": "ping?", "kind": "question", "to": "codex#99"},
            )["content"][0]["text"]
        )
        self.assertTrue(warn_res.get("warnings"))

        # Status reflects obligations owed by cursor and awaited by claude
        st_peer = peer.board_status()["topics"][0]
        self.assertEqual(st_peer["open_handoffs_to_me"], 1)
        self.assertEqual(st_peer["obligations_to_me"][0]["seq"], seq)

        st_lead = [t for t in lead.board_status()["topics"] if t["name"] == "room:pair"][0]
        self.assertEqual(st_lead["awaiting_from_others"][0]["to"], "@root-cause")
        self.assertFalse(st_lead["closure"]["ready"])
        self.assertIn("@root-cause", st_lead["closure"]["owners"])

        # Third-party reply gets a mismatch warning and does NOT clear @root-cause obligation
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_IDENTITY": AGY, "AGENT_BRIDGE_HOP": "1"}):
            third = board.Server()
            self.addCleanup(third.conn.close)
        seq_req = json.loads(
            lead.call(
                "board_post",
                {"topic": "room:pair", "body": "shape: summary\n\nNeed review", "kind": "request", "to": "@root-cause"},
            )["content"][0]["text"]
        )["seq"]
        bystander = json.loads(
            third.call(
                "board_post",
                {"topic": "room:pair", "body": "here is my guess", "kind": "answer", "reply_to": seq_req},
            )["content"][0]["text"]
        )
        self.assertTrue(any("addressed to @root-cause" in w for w in bystander.get("warnings", [])))
        self.assertEqual(len(boardlib.open_obligations(self.conn, boardlib.topic_id(self.conn, "room:pair", None))), 2)

        # Receiver answering closes both obligations -> needs summary -> ready -> closed
        peer.call(
            "board_post",
            {"topic": "room:pair", "body": "Traced retry timeout at bin/a.py:10", "kind": "done", "reply_to": seq},
        )
        peer.call(
            "board_post",
            {"topic": "room:pair", "body": "Checked retry loop at bin/a.py:10", "kind": "done", "reply_to": seq_req},
        )
        readiness = boardlib.closure_readiness(self.conn, "room:pair")
        self.assertFalse(readiness["ready"])
        self.assertTrue(readiness["needs_summary"])

        lead.call("board_post", {"topic": "room:pair", "body": "All closed: retry checked.", "kind": "done", "to": "*"})
        self.assertTrue(boardlib.closure_readiness(self.conn, "room:pair")["ready"])
        self.assertFalse(lead.call("board_close", {"topic": "room:pair"})["isError"])

    def test_dispatch_routes_any_tasks_to_specialist_and_blocks_close_with_open_tasks(self):
        board = _load("bridge-board")
        tid, _ = boardlib.open_topic(self.conn, "room:work", USER, False)
        boardlib.member_add(self.conn, tid, AGY, "web-researcher")
        # Task with assignee='any' about web docs should route to agy, NOT first-listed codex!
        task_id = boardlib.task_add(
            self.conn,
            tid,
            "Look up official SSE A2A spec URL",
            "search web documentation for latest A2A streaming spec",
            USER,
            False,
            assignee="any",
            mode="ask",
        )
        # Cannot close topic while queued task is still open
        boardlib.post(self.conn, tid, USER, "closing attempt", "done", to="*")
        with self.assertRaisesRegex(boardlib.BoardError, "open tasks"):
            boardlib.close_topic_as(self.conn, "room:work", USER)

        o = argparse.Namespace(max_agents=2, include_peer_tasks=False)
        with mock.patch.object(board.subprocess, "Popen") as popen, \
             mock.patch.object(board.B, "live_workers", return_value=[]):
            started = board.dispatch_once(self.conn, o, ["codex", "agy", "claude"], [], "/bin/ask-agent")
        self.assertEqual(started, [f"#{task_id}→agy"])
        prompt = popen.call_args.args[0][-1]
        self.assertIn("Topic listeners:", prompt)
        self.assertIn(f"{AGY}(@web-researcher)", prompt)
        self.assertIn(f"board_task_done({task_id}", prompt)

        # Cancel task -> closure becomes ready cleanly
        boardlib.task_cancel(self.conn, task_id, USER)
        self.assertTrue(boardlib.closure_readiness(self.conn, "room:work")["ready"])

    def test_live_roster_injected_and_updated_on_join(self):
        live = _load("bridge-live")
        tid, _ = boardlib.open_topic(self.conn, "live:panel", USER, False)
        boardlib.member_add(self.conn, tid, "claude@live:a", "leader")
        boardlib.member_add(self.conn, tid, "cursor@live:critic", "design-critic")
        roster = live.room_roster_summary(self.conn, tid, "panel", "claude@live:a")
        self.assertIn("cursor@live:critic (@design-critic)", roster)
        self.assertNotIn("claude@live:a", roster)
        intro_text = live.intro("a", "panel", "", roster=roster)
        self.assertIn("Current room listeners: cursor@live:critic (@design-critic)", intro_text)
        remote_text = live.remote_intro("r", "panel", "", roster=roster)
        self.assertIn("Room counterparts: cursor@live:critic (@design-critic)", remote_text)
        # Reply target pairs handoffs as well as requests
        self.assertEqual(
            live.reply_target([{"seq": 2, "kind": "handoff"}, {"seq": 3, "kind": "note"}]),
            2,
        )

    def test_legacy_null_handoff_ignored_as_obligation(self):
        tid, _ = boardlib.open_topic(self.conn, "room:legacy", USER, False)
        boardlib.member_add(self.conn, tid, CLAUDE, "leader")
        # Legacy DB row from before `handoff` required `to`: addressee IS NULL
        boardlib.insert_message(self.conn, tid, CURSOR, "handoff", "legacy to-less handoff", None, None)
        self.assertEqual(boardlib.open_obligations(self.conn, tid), [])
        boardlib.post(self.conn, tid, USER, "Legacy summary.", "done", to="*")
        self.assertTrue(boardlib.closure_readiness(self.conn, "room:legacy")["ready"])

    def test_empty_dispatched_turn_posts_blocked_not_answer(self):
        tid, _ = boardlib.open_topic(self.conn, "room:disp", USER, False)
        req_seq = boardlib.post(
            self.conn, tid, USER, "shape: bullets\nmode: ask\n\ncheck retry", "request", to="claude",
        )
        task_id = self.conn.execute("SELECT id FROM tasks WHERE request_seq=?", (req_seq,)).fetchone()[0]
        br = runner.BoardRun.__new__(runner.BoardRun)
        br.board = self.conn
        br.task_id = task_id
        br.identity = f"claude:task{task_id}"
        br._reply(True, 0, "   ")
        row = self.conn.execute(
            "SELECT kind, body, reply_to FROM messages WHERE topic_id=? AND reply_to=?", (tid, req_seq),
        ).fetchone()
        self.assertEqual(row["kind"], "blocked")
        self.assertIn("missing:", row["body"])
        task_row = self.conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        self.assertEqual(task_row["status"], "failed")
