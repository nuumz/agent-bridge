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
from bridgelib import core, ledger, runner  # noqa: E402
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

    def test_work_that_already_crossed_or_was_sent_home_never_crosses_and_the_rest_may(self):
        board = _load("bridge-board")
        tid, _ = boardlib.open_topic(self.conn, "room:fed", USER, False)

        def add(requester: str, assignee: str = "any", peer: bool = False) -> int:
            return boardlib.task_add(self.conn, tid, f"from {requester}", "b", requester, peer, assignee=assignee)

        turn = add("a2a:bob")
        held = {
            "a turn that came over A2A": turn,
            "the same, naming a2a": add("a2a:bob", "a2a"),
            "a hop identity": add("claude@hop"),
            "a child of a run whose task crossed": add(f"claude:task{turn}"),
            "a child of a run whose task row is gone": add("claude:task999"),
            "sent home by the route check": add(USER),
        }
        self.conn.execute("UPDATE tasks SET route='local' WHERE id=?", (held["sent home by the route check"],))
        mine = add(USER)
        crossers = {"the user's": mine, "the primary's, naming a2a": add(CLAUDE, "a2a"),
                    "a peer's (judged in ask-agent)": add(CURSOR, peer=True),
                    "a child of the user's run": add(f"claude:task{mine}")}
        for why, task in held.items():
            self.assertEqual(self.conn.execute("SELECT route FROM tasks WHERE id=?", (task,)).fetchone()["route"],
                             "local" if why.startswith("sent home") else "hop", why)
        o = argparse.Namespace(max_agents=9, include_peer_tasks=True)
        busy = [{"family": "claude", "identity": "claude:task99", "task_id": None}]   # no local family free
        started = []
        with mock.patch.object(board.subprocess, "Popen"), \
                mock.patch.object(board.B, "live_workers", return_value=busy), \
                mock.patch.object(board, "quota_block", return_value=False), \
                mock.patch.dict(os.environ, {"AGENT_BRIDGE_A2A_URL": "http://127.0.0.1:1"}):   # one remote: node env
            for _ in range(len(held) + len(crossers)):                    # one a2a run per pass
                started += board.dispatch_once(self.conn, o, ["claude", "a2a"], [], "/bin/ask-agent")
        self.assertEqual(sorted(started), sorted(f"#{t}→a2a" for t in crossers.values()))
        status = {r["id"]: r["status"] for r in self.conn.execute("SELECT id, status FROM tasks")}
        for why, task in held.items():
            self.assertEqual(status[task], "queued", why)

    def test_an_any_task_never_falls_back_to_a_busy_remote_and_an_old_a2a_row_stays_home(self):
        board = _load("bridge-board")
        tid, _ = boardlib.open_topic(self.conn, "room:busy", USER, False)
        task = boardlib.task_add(self.conn, tid, "user asks", "b", USER, False, assignee="any")
        old = boardlib.task_add(self.conn, tid, "remote turn", "b", "a2a:bob", False, assignee="any")
        self.conn.execute("UPDATE tasks SET route=NULL WHERE id=?", (old,))        # a row from before the migration
        o = argparse.Namespace(max_agents=9, include_peer_tasks=True)
        busy = [{"family": "claude", "identity": "claude:task99", "task_id": None}]
        quota = self.home / ".agent-bridge" / "state" / "quota"
        with mock.patch.object(board.subprocess, "Popen"), mock.patch.object(board.B, "live_workers", return_value=busy), \
                mock.patch.dict(os.environ, {"AGENT_BRIDGE_A2A_URL": "http://127.0.0.1:1"}):
            for mark in (lambda: core.busy_mark("a2a@env", "refused"), lambda: core.quota_mark("a2a", "usage limit")):
                mark()                       # busy, or out of quota: not even the last-resort pick of an `any` task
                self.assertEqual(board.dispatch_once(self.conn, o, ["claude", "a2a"], [], "/bin/ask-agent"), [])
                for f in quota.glob("a2a*.json"):
                    f.unlink()
            self.assertEqual(board.dispatch_once(self.conn, o, ["claude", "a2a"], [], "/bin/ask-agent"),
                             [f"#{task}→a2a"], "the user's task crosses once the mark is gone")
            self.assertEqual(board.dispatch_once(self.conn, o, ["claude", "a2a"], [], "/bin/ask-agent"), [],
                             "alone in the queue, the pre-migration A2A row still never crosses")
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?", (old,)).fetchone()[0], "queued")

    def test_two_remotes_run_at_once_each_task_names_its_node_and_a_busy_node_is_skipped(self):
        board = _load("bridge-board")
        remotes = self.home / ".agent-bridge" / "state" / "a2a" / "remotes.json"
        self.enterContext(mock.patch.object(board.a2a, "REMOTES", remotes))
        board.a2a.save_remote("box-a", "http://127.0.0.1:1", ["copilot", "claude"])
        board.a2a.save_remote("box-b", "http://127.0.0.1:2", ["cursor"])
        board.a2a.save_remote("box-c", "http://127.0.0.1:3", ["claude"])     # no token in this shell: never a candidate
        self.enterContext(mock.patch.dict(os.environ, {"AGENT_BRIDGE_A2A_TOKEN_BOX_A": "SECRET-A",
                                                       "AGENT_BRIDGE_A2A_TOKEN_BOX_B": "SECRET-B"}))
        tid, _ = boardlib.open_topic(self.conn, "room:two", USER, False)
        tasks = [boardlib.task_add(self.conn, tid, f"review the retry loop {i}", "b", USER, False, assignee="a2a")
                 for i in range(3)]
        o = argparse.Namespace(max_agents=9, include_peer_tasks=True)
        core.busy_mark("a2a@box-a", "refused")                       # box-a refused a moment ago: box-b only
        with mock.patch.object(board.subprocess, "Popen") as popen, \
                mock.patch.object(board.B, "live_workers", return_value=[]):
            self.assertEqual(board.dispatch_once(self.conn, o, ["a2a"], [], "/bin/ask-agent"),
                             [f"#{tasks[0]}→a2a@box-b"])
            (self.home / ".agent-bridge" / "state" / "quota" / "a2a@box-a.busy.json").unlink()
            live = [{"family": "a2a", "identity": f"a2a:task{tasks[0]}", "task_id": tasks[0]}]
            with mock.patch.object(board.B, "live_workers", return_value=live):   # box-b has our run: box-a takes one
                self.assertEqual(board.dispatch_once(self.conn, o, ["a2a"], [], "/bin/ask-agent"),
                                 [f"#{tasks[1]}→a2a@box-a"])
        envs = [c.kwargs["env"] for c in popen.call_args_list]
        self.assertEqual([(e[core.A2A_NODE_VAR], e.get(core.A2A_TO_VAR)) for e in envs],
                         [("box-b", "cursor"), ("box-a", "claude")])           # a review prefers claude where offered
        nodes = {r["id"]: r["node"] for r in self.conn.execute("SELECT id, node FROM tasks")}
        self.assertEqual((nodes[tasks[0]], nodes[tasks[1]], nodes[tasks[2]]), ("box-b", "box-a", None))
        for call in popen.call_args_list:   # ask-agent (the bridge) inherits the shell's tokens; a peer never does
            self.assertNotIn("SECRET", " ".join(call.args[0]), "the token never reaches argv")

    def test_a_turn_to_a2a_sent_home_is_answered_and_closed_by_the_local_run_that_took_it(self):
        tid, _ = boardlib.open_topic(self.conn, "room:home", USER, False)
        seq = boardlib.post(self.conn, tid, USER, "shape: text\n\nReview it.", "request", to="a2a")
        task = self.conn.execute("SELECT id FROM tasks WHERE request_seq=?", (seq,)).fetchone()["id"]
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='a2a:task1' WHERE id=?", (task,))
        self.assertTrue(boardlib.requeue(self.conn, task, "a2a:task1", None, "local"))
        self.assertEqual(self.conn.execute("SELECT assignee FROM tasks WHERE id=?", (task,)).fetchone()[0], "any")
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by=? WHERE id=?", (f"claude:task{task}", task))
        boardlib.post(self.conn, tid, f"claude:task{task}", "Looks fine.", "answer", reply_to=seq)
        row = self.conn.execute("SELECT status, result FROM tasks WHERE id=?", (task,)).fetchone()
        self.assertEqual((row["status"], row["result"]), ("unverified", "Looks fine."),
                         "closed by its run (L0), not cancelled")

    def test_requeue_gives_back_only_the_callers_own_claim_and_posts_no_reply(self):
        tid, _ = boardlib.open_topic(self.conn, "room:rq", USER, False)
        boardlib.member_add(self.conn, tid, CLAUDE, "leader")
        seq = boardlib.post(self.conn, tid, CLAUDE, "shape: text\n\nReview it.", "request", to="a2a")
        task = self.conn.execute("SELECT id FROM tasks WHERE request_seq=?", (seq,)).fetchone()["id"]
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='a2a:task1' WHERE id=?", (task,))
        self.conn.execute("INSERT INTO workers(pid, identity, family, task_id) VALUES(4242, 'a2a:task1', 'a2a', ?)",
                          (task,))
        self.assertFalse(boardlib.requeue(self.conn, task, "a2a:task0", 4242, "local"), "a stale claim changes nothing")
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?", (task,)).fetchone()[0], "claimed")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM workers").fetchone()[0], 1, "nor the worker row")
        self.assertTrue(boardlib.requeue(self.conn, task, "a2a:task1", 4242, "local"))
        row = self.conn.execute("SELECT status, route, claimed_by FROM tasks WHERE id=?", (task,)).fetchone()
        self.assertEqual(tuple(row), ("queued", "local", None))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM workers").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages WHERE reply_to=?", (seq,)).fetchone()[0], 0,
                         "no reply: the request stays open")
        self.assertEqual(boardlib.open_obligations(self.conn, tid)[0]["seq"], seq)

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
