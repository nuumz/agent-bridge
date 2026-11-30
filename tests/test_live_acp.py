"""bridge-live with `--agent copilot`: the broker speaks ACP to the stub `copilot --acp` (tests/fakebin). The peer is
`copilot@live:<peer>` on the board, its answer is the turn's text, a permission it asks for is refused and said once
without closing anyone's turn, its ledger row carries no price, and start refuses what an ACP peer cannot be."""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import threading
import time
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import boardlib
from bridgelib import ledger
from test_board_protocol import USER, Board, _load

FAKEBIN = Path(__file__).resolve().parent / "fakebin"


class LiveCopilot(Board):
    running = None

    def setUp(self):
        super().setUp()
        self.started: list = []

    def tearDown(self):
        # the broker thread must end while the temp state dir and board are still patched in
        try:
            if self.running and not self.running[1].is_set():
                boardlib.post(self.conn, self.running[0], USER, "[[STOP]]", "decision")
                self.assertTrue(self.running[1].wait(30), "the broker did not stop")
        finally:
            # newest first, and before Board's own: an env patch stopped after it would put the temp HOME back
            for p in reversed(self.started):
                p.stop()
            super().tearDown()

    def broker(
        self, mode: str = "answer", ask_user: bool = False, idle: int = 3, **env
    ):
        live = _load("bridge-live")
        self.argv_log = self.home / "argv.jsonl"
        for p in (
            mock.patch.object(live, "LIVE", self.home / "live"),
            mock.patch.object(
                live.ADAPTERS["copilot"],
                "resolve",
                return_value=str(FAKEBIN / "copilot"),
            ),
            mock.patch.object(live.signal, "signal"),
            mock.patch.dict(
                os.environ,
                {"FAKEBIN_ACP": mode, "FAKEBIN_LOG": str(self.argv_log), **env},
            ),
        ):
            p.start()
            self.started.append(p)
        (self.home / "live" / "p").mkdir(parents=True)
        tid, _ = boardlib.open_topic(self.conn, "live:r", USER, False)
        boardlib.member_add(self.conn, tid, live.identity("p", "copilot"), "member")
        o = argparse.Namespace(
            peer="p",
            room="r",
            agent="copilot",
            mode="ask",
            model="",
            add_dir=[],
            dir=str(self.home),
            role=None,
            max_turns=5,
            budget=None,
            ask_user=ask_user,
            idle=idle,
            turn_timeout=30,
            extend=10,
        )
        live.save_state(
            "p",
            {
                "status": "starting",
                "agent": "copilot",
                "turns": 0,
                "cost": 0.0,
                "spent": 0.0,
                "room": "r",
            },
        )
        done = threading.Event()
        self.running = (tid, done)

        def run() -> None:
            try:
                live.broker(o, 0, 0, None, 0.0)
            finally:
                done.set()

        threading.Thread(target=run, daemon=True).start()
        return live, tid, done

    def rows(self, tid):
        return [
            dict(r)
            for r in self.conn.execute(
                "SELECT seq, author, kind, reply_to, body FROM messages WHERE topic_id=? ORDER BY seq",
                (tid,),
            )
        ]

    def wait_for(self, cond, what: str, timeout: float = 20.0):
        end = time.time() + timeout
        while time.time() < end:
            got = cond()
            if got:
                return got
            time.sleep(0.1)
        self.fail(f"timed out waiting for {what}")

    def answers(self, tid):
        return [r for r in self.rows(tid) if r["kind"] == "answer"]

    def test_a_turn_is_answered_as_copilot_with_no_price(self):
        live, tid, done = self.broker(FAKEBIN_RESULT="src/retry.py:12 never backs off")
        self.assertEqual(live.identity("p"), "copilot@live:p")  # from the peer's state
        seq = boardlib.post(self.conn, tid, USER, "why does it retry forever?")
        got = self.wait_for(lambda: self.answers(tid), "the answer")[0]
        self.assertEqual(
            (got["author"], got["reply_to"], got["body"]),
            ("copilot@live:p", seq, "src/retry.py:12 never backs off"),
        )
        self.assertTrue(done.wait(15))  # idles out
        row = [json.loads(line) for line in ledger.LEDGER.read_text().splitlines()][-1]
        self.assertEqual(
            (
                row["peer"],
                row["cost"],
                row["cost_session"],
                row["tokens_out"],
                row["session"],
            ),
            ("copilot", None, None, 7, "acp-session-1"),
        )
        left = self.rows(tid)[-1]["body"]
        self.assertIn("p left:", left)
        self.assertNotIn("$", left)
        argv = json.loads(self.argv_log.read_text().splitlines()[0])["argv"]
        self.assertEqual(argv[0], "--acp")
        self.assertNotIn("--output-format", argv)
        for flag in (
            "--no-ask-user",
            "--deny-tool=write",
            "--deny-tool=shell(git push)",
            "--deny-tool=shell(git reset:*)",
        ):
            self.assertIn(flag, argv)

    def test_a_permission_it_asks_for_is_refused_and_said_once(self):
        live, tid, _ = self.broker("permission")
        seq = boardlib.post(self.conn, tid, USER, "create probe.txt")
        got = self.wait_for(lambda: self.answers(tid), "the answer")[0]
        self.assertEqual(got["body"], "the client chose reject_once")
        said = [
            r
            for r in self.rows(tid)
            if r["kind"] == "system" and "refused" in r["body"]
        ]
        self.assertEqual(len(said), 1)
        self.assertIn("`touch probe.txt`", said[0]["body"])
        self.assertIsNone(
            said[0]["reply_to"]
        )  # not a reply: `send` must not count it as the answer
        self.assertLess(said[0]["seq"], got["seq"])
        self.assertEqual(got["reply_to"], seq)

    def cards(self):
        return [c for c in boardlib.user_cards(self.conn) if "[[ALLOW]]" in c["body"]]

    def test_an_asked_permission_is_a_card_and_allow_runs_it_once(self):
        live, tid, _ = self.broker("permission", ask_user=True, idle=20)
        boardlib.post(self.conn, tid, USER, "create probe.txt")
        card = self.wait_for(self.cards, "the permission card")[0]
        self.assertEqual(card["author"], "copilot@live:p")
        self.assertIn("p asks to run: `touch probe.txt`", card["body"])
        self.assertEqual(self.answers(tid), [])  # the turn waits for the user
        boardlib.post(
            self.conn, tid, USER, "[[ALLOW]]", "decision"
        )  # not a reply to the card: allows nothing
        time.sleep(2.5)
        self.assertEqual(self.answers(tid), [])
        ruling = boardlib.post(
            self.conn, tid, USER, "[[ALLOW]]", "decision", reply_to=card["seq"]
        )
        got = self.wait_for(lambda: self.answers(tid), "the answer")[0]
        self.assertEqual(got["body"], "the client chose allow_once")
        # the bare ruling was an ordinary turn of its own (and asks again); the answered card is closed
        self.assertNotIn(card["seq"], [c["seq"] for c in self.cards()])
        said = [
            r
            for r in self.rows(tid)
            if r["kind"] == "system" and r["reply_to"] == ruling
        ]
        self.assertIn("allowed once: `touch probe.txt`", said[0]["body"])

    def test_a_stop_while_a_card_is_open_closes_it_and_a_late_allow_is_nothing(self):
        live, tid, done = self.broker("permission", ask_user=True, idle=20)
        boardlib.post(self.conn, tid, USER, "create probe.txt")
        card = self.wait_for(self.cards, "the permission card")[0]
        boardlib.post(self.conn, tid, USER, "[[STOP]]", "decision")
        self.assertTrue(done.wait(30))
        self.assertEqual(self.cards(), [])
        closed = [
            r
            for r in self.rows(tid)
            if r["kind"] == "done" and r["reply_to"] == card["seq"]
        ]
        self.assertIn("p left", closed[0]["body"])
        self.assertEqual(self.answers(tid), [])

    def test_a_late_word_on_an_answered_card_is_no_turn(self):
        live, tid, _ = self.broker("permission", ask_user=True, idle=20)
        boardlib.post(self.conn, tid, USER, "create probe.txt")
        card = self.wait_for(self.cards, "the permission card")[0]
        boardlib.post(
            self.conn, tid, USER, "[[DENY]]", "decision", reply_to=card["seq"]
        )
        self.wait_for(lambda: self.answers(tid), "the answer")
        boardlib.post(
            self.conn, tid, USER, "[[ALLOW]]", "decision", reply_to=card["seq"]
        )
        time.sleep(3)
        self.assertEqual(len(self.answers(tid)), 1)
        self.assertEqual(self.cards(), [])

    def test_a_stop_on_the_card_refuses_and_stops(self):
        live, tid, done = self.broker("permission", ask_user=True, idle=20)
        boardlib.post(self.conn, tid, USER, "create probe.txt")
        card = self.wait_for(self.cards, "the permission card")[0]
        boardlib.post(
            self.conn, tid, USER, "[[STOP]]", "decision", reply_to=card["seq"]
        )
        self.assertTrue(done.wait(30))
        self.assertEqual(self.cards(), [])
        self.assertIn("stopped by", self.rows(tid)[-1]["body"])

    def test_a_command_with_invisible_characters_is_never_asked(self):
        live, tid, _ = self.broker(
            "permission", ask_user=True, idle=20, FAKEBIN_ACP_COMMAND="rm x\u202etxt.y"
        )
        boardlib.post(self.conn, tid, USER, "run it")
        got = self.wait_for(lambda: self.answers(tid), "the answer")[0]
        self.assertEqual(got["body"], "the client chose reject_once")
        self.assertEqual(self.cards(), [])

    def test_any_other_word_on_the_card_refuses(self):
        live, tid, _ = self.broker("permission", ask_user=True, idle=20)
        boardlib.post(self.conn, tid, USER, "create probe.txt")
        card = self.wait_for(self.cards, "the permission card")[0]
        boardlib.post(self.conn, tid, USER, "not now", "decision", reply_to=card["seq"])
        got = self.wait_for(lambda: self.answers(tid), "the answer")[0]
        self.assertEqual(got["body"], "the client chose reject_once")

    def test_a_card_nobody_answers_is_refused_and_closed(self):
        live, tid, _ = self.broker("permission", ask_user=True, idle=2)
        boardlib.post(self.conn, tid, USER, "create probe.txt")
        card = self.wait_for(self.cards, "the permission card")[0]
        got = self.wait_for(lambda: self.answers(tid), "the answer")[0]
        self.assertEqual(got["body"], "the client chose reject_once")
        self.assertEqual(self.cards(), [])
        closed = [
            r
            for r in self.rows(tid)
            if r["kind"] == "done" and r["reply_to"] == card["seq"]
        ]
        self.assertIn("nobody answered within 2s", closed[0]["body"])

    def test_a_command_a_card_cannot_show_exactly_is_never_asked(self):
        live, tid, _ = self.broker(
            "permission", ask_user=True, idle=20, FAKEBIN_ACP_COMMAND="cat a | sh"
        )
        boardlib.post(self.conn, tid, USER, "run it")
        got = self.wait_for(lambda: self.answers(tid), "the answer")[0]
        self.assertEqual(got["body"], "the client chose reject_once")
        self.assertEqual(self.cards(), [])
        said = [
            r["body"]
            for r in self.rows(tid)
            if r["kind"] == "system" and "refused" in r["body"]
        ]
        self.assertIn("cannot be shown exactly", said[0])

    def test_a_command_the_bridge_denies_is_refused_before_any_card(self):
        # the real CLI asks about a --deny-tool command instead of refusing it: the broker is the one that refuses
        live, tid, _ = self.broker(
            "permission",
            ask_user=True,
            idle=20,
            FAKEBIN_ACP_COMMAND="sh -c 'git --no-pager commit -m x'",
        )
        boardlib.post(self.conn, tid, USER, "run it")
        got = self.wait_for(lambda: self.answers(tid), "the answer")[0]
        self.assertEqual(got["body"], "the client chose reject_once")
        self.assertEqual(self.cards(), [])
        said = [
            r["body"]
            for r in self.rows(tid)
            if r["kind"] == "system" and "refused" in r["body"]
        ]
        self.assertIn("never allowed a git", said[0])
        for denied in (
            "git push",
            "git  -C /x status",
            "cd /r && git merge x",
            "/usr/local/bin/ask-agent claude hi",
            "gh pr create",
            "git commit-tree HEAD^{tree}",
            "copilot -p hi",
            "bridge-work run x",
            "git-lfs push",
            "/x/libexec/git-core/git-receive-pack .",
            "npx @anthropic-ai/claude-code -p hi",
        ):
            self.assertTrue(live.DENIED_RE.search(denied), denied)
        for asked in (
            "touch probe.txt",
            "gitk",
            "mvn -q test",
            "cat commit.txt",
            "npm run build",
            "./gradlew push",
            "ls gh-pages legit",
        ):
            self.assertIsNone(live.DENIED_RE.search(asked), asked)

    def test_a_stop_on_the_card_in_any_closing_kind_stops_and_allows_nothing(self):
        live, tid, done = self.broker("permission", ask_user=True, idle=20)
        boardlib.post(self.conn, tid, USER, "create probe.txt")
        card = self.wait_for(self.cards, "the permission card")[0]
        boardlib.post(
            self.conn, tid, USER, "[[ALLOW]] [[STOP]]", "answer", reply_to=card["seq"]
        )
        self.assertTrue(done.wait(30))
        self.assertIn("stopped by", self.rows(tid)[-1]["body"])
        self.assertFalse([r for r in self.rows(tid) if "allowed once" in r["body"]])
        self.assertEqual(
            [r for r in self.answers(tid) if r["author"] != USER], []
        )  # the word was no turn

    def test_start_refuses_what_an_acp_peer_cannot_be(self):
        live = _load("bridge-live")
        base = dict(
            peer="p",
            room=None,
            agent="copilot",
            model="",
            add_dir=[],
            dir=str(self.home),
            role=None,
            max_turns=5,
            idle=3,
            turn_timeout=30,
            extend=10,
            fresh=False,
            ask_user=False,
        )
        for extra in (
            {"mode": "write", "budget": None},
            {"mode": "ask", "budget": 1.0},
        ):
            err = io.StringIO()
            with (
                mock.patch.object(live, "LIVE", self.home / "live"),
                redirect_stderr(err),
            ):
                self.assertEqual(live.start(argparse.Namespace(**base, **extra)), 2)
            self.assertIn("read-only", err.getvalue())
            self.assertFalse((self.home / "live" / "p").exists())
