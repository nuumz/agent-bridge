"""P4 — a peer that is not running joins a room by the turn: a `request` addressed to its family (claude | cursor |
copilot) is queued as a task in that topic, `bridge-board dispatch` starts one run, the run reads what reaches its
family and answers with reply_to — which closes the request and the task together."""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import io
from contextlib import redirect_stderr
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["AGENT_BRIDGE_KEYCHAIN"] = "off"   # bridgelib.vault: never the user's Keychain from a test

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))

import boardlib
from bridgelib import a2a, core, ledger, policy, runner
from bridgelib.adapters import ADAPTERS, Parsed
from bridgelib.runner import BoardRun

USER, PRIMARY, CURSOR_RUN, LIVE = "user:tester", "claude@primary", "cursor:task1", "claude@live:p"
REQUEST = "shape: table file:line · claim · evidence\n\nList every caller of post()."
TABLE = "| file:line | claim | evidence |\n|---|---|---|\n| bin/boardlib.py:1 | one | read it |"


def _load():
    loader = importlib.machinery.SourceFileLoader("bridge_board_mod", str(BIN / "bridge-board"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Turns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        board_dir = home / ".agent-bridge" / "state" / "board"
        self.patches = [mock.patch.object(boardlib, "BOARD_DIR", board_dir),
                        mock.patch.object(boardlib, "DB_PATH", board_dir / "board.db"),
                        mock.patch.object(ledger, "LEDGER", board_dir / "ledger.jsonl"),   # _score_reply logs here
                        # _execute checks policy.json before anything else: never the user's real one
                        mock.patch.object(policy, "POLICY_PATH", home / ".agent-bridge" / "policy.json"),
                        # dispatch reads remotes, quota and busy marks: never the user's real ones
                        mock.patch.object(a2a, "REMOTES", home / ".agent-bridge" / "state" / "a2a" / "remotes.json"),
                        mock.patch.object(core, "QUOTA_DIR", home / ".agent-bridge" / "state" / "quota"),
                        mock.patch.dict(os.environ, {"HOME": str(home), "USER": "tester"})]
        for p in self.patches:
            p.start()
        for var in ("AGENT_BRIDGE_HOP", "AGENT_BRIDGE_IDENTITY", "AGENT_BRIDGE_AGENT", "AGENT_BRIDGE_TASK"):
            os.environ.pop(var, None)
        self.conn = boardlib.connect()
        self.tid, _ = boardlib.open_topic(self.conn, "room:r", USER, False)
        boardlib.member_add(self.conn, self.tid, LIVE, "design-critic")

    def tearDown(self):
        self.conn.close()
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def tasks(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM tasks ORDER BY id")]

    def test_a_request_to_a_family_is_a_queued_task_with_the_request_seq(self):
        seq = boardlib.post(self.conn, self.tid, USER, f"dir: {self.tmp.name}\nmode: plan\n{REQUEST}", "request",
                            to="cursor")
        (t,) = self.tasks()
        resolved = str(Path(self.tmp.name).resolve())                 # macOS: /var/… is a link to /private/var/…
        self.assertEqual((t["assignee"], t["mode"], t["dir"], t["origin"], t["request_seq"], t["status"]),
                         ("cursor", "plan", resolved, "user", seq, "queued"))
        self.assertEqual(t["title"], "List every caller of post().")                   # the first non-header line
        self.assertIn(f"request seq {seq}", self.conn.execute("SELECT body FROM messages WHERE kind='task'").fetchone()[0])
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, CURSOR_RUN), 1)   # the run sees it as its own
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, "copilot:task9"), 0)
        self.assertEqual([x["name"] for x in boardlib.status(self.conn, CURSOR_RUN)["topics"]], ["room:r"])
        self.assertEqual(boardlib.status(self.conn, "copilot:task9")["topics"], [])     # not a member, nothing owed
        top = self.conn.execute("SELECT MAX(seq) FROM messages").fetchone()[0]
        fed = boardlib.reaching(self.conn, self.tid, CURSOR_RUN, 0, top)
        self.assertEqual([m["kind"] for m in fed], ["request"])

    def test_who_may_call_a_turn(self):
        for who in (USER, PRIMARY):
            boardlib.post(self.conn, self.tid, who, REQUEST, "request", to="copilot")
        boardlib.member_add(self.conn, self.tid, "cursor#7", "leader")
        boardlib.post(self.conn, self.tid, "cursor#7", REQUEST, "request", to="claude")   # a leader may
        with self.assertRaisesRegex(boardlib.BoardError, "leader may call"):
            boardlib.post(self.conn, self.tid, LIVE, REQUEST, "request", to="cursor")     # a member may not
        self.assertEqual([t["origin"] for t in self.tasks()], ["user", "user", "user"])   # a leader's turn runs
        with self.assertRaisesRegex(boardlib.BoardError, "mode must be one of"):
            boardlib.post(self.conn, self.tid, USER, f"mode: fly\n{REQUEST}", "request", to="cursor")
        with self.assertRaisesRegex(boardlib.BoardError, "does not exist"):
            boardlib.post(self.conn, self.tid, USER, f"dir: /no/such/dir\n{REQUEST}", "request", to="cursor")
        self.assertEqual(len(self.tasks()), 3)                                           # a refused turn queues nothing
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages WHERE kind='request'").fetchone()[0], 3)

    def test_the_runs_reply_closes_request_and_task(self):
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")
        (t,) = self.tasks()
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by=? WHERE id=?", (CURSOR_RUN, t["id"]))
        with self.assertRaises(boardlib.BoardError):                                      # shape still applies
            boardlib.post(self.conn, self.tid, CURSOR_RUN, "three callers", "done", reply_to=seq)
        boardlib.post(self.conn, self.tid, "copilot:task3", TABLE, "done", reply_to=seq)   # the wrong family: no
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, CURSOR_RUN), 1)
        self.assertEqual(self.tasks()[0]["status"], "claimed")
        boardlib.post(self.conn, self.tid, CURSOR_RUN, TABLE, "done", reply_to=seq, to=USER)
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, CURSOR_RUN), 0)
        self.assertEqual((self.tasks()[0]["status"], self.tasks()[0]["result"]), ("unverified", TABLE))  # L0
        self.assertIn("answered request seq", self.conn.execute(
            "SELECT body FROM messages WHERE kind='task' ORDER BY seq DESC LIMIT 1").fetchone()[0])
        seq2 = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")  # a queued turn, answered
        boardlib.post(self.conn, self.tid, "cursor#88", "missing: the repo path\nno tree here", "blocked", reply_to=seq2)
        self.assertEqual(self.tasks()[1]["status"], "failed")                             # by hand, blocked → failed
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, "cursor#88"), 0)
        seq3 = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")
        boardlib.post(self.conn, self.tid, USER, "never mind", "done", reply_to=seq3)       # the requester withdraws
        self.assertEqual(self.tasks()[2]["status"], "cancelled")                            # nothing left to dispatch
        self.assertIn("cancelled: request seq", self.conn.execute(
            "SELECT body FROM messages WHERE kind='task' ORDER BY seq DESC LIMIT 1").fetchone()[0])

    def test_a_family_whose_name_carries_a_digit_is_still_a_turn(self):
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="a2a")
        (t,) = self.tasks()
        self.assertEqual((t["assignee"], t["status"]), ("a2a", "queued"))
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by=? WHERE id=?", ("a2a:task1", t["id"]))
        self.assertTrue(boardlib.is_turn_run("a2a:task1"))
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, "a2a:task1"), 1)   # the run sees its turn
        boardlib.post(self.conn, self.tid, "a2a:task1", TABLE, "done", reply_to=seq, to=USER)
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, "a2a:task1"), 0)
        self.assertEqual((self.tasks()[0]["status"], self.tasks()[0]["result"]), ("unverified", TABLE))  # L0

    def run_of(self, identity: str, task_id: int) -> BoardRun:
        """What ask-agent builds under dispatch: the identity and task id come from the environment."""
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by=? WHERE id=?", (identity, task_id))
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_IDENTITY": identity, "AGENT_BRIDGE_TASK": str(task_id)}):
            return BoardRun(ADAPTERS[boardlib.family(identity)], True, Path(self.tmp.name) / "run.json", 60)

    def replies(self, seq: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT author, kind, body, addressee FROM messages WHERE "
                                                   "reply_to=? ORDER BY seq", (seq,))]

    def test_a_card_left_open_by_an_ended_run_is_withdrawn_to_its_caller(self):
        ask = boardlib.card("fact", [("which env?", "-", "-", "uat")])
        mine = boardlib.post(self.conn, self.tid, CURSOR_RUN, ask, "request", to=USER)
        other = boardlib.post(self.conn, self.tid, "claude#1", ask, "request", to=USER)   # another run: untouched
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_IDENTITY": CURSOR_RUN}):
            run = BoardRun(ADAPTERS["cursor"], True, Path(self.tmp.name) / "run.json", 60)
        err = io.StringIO()
        with redirect_stderr(err):
            run.finish(0, Parsed("[[ASK]] which env?"))           # an [[ASK]] reply ends with status 0 here
        self.assertEqual([c["seq"] for c in boardlib.user_cards(self.conn)], [other])
        (r,) = self.replies(mine)
        self.assertEqual((r["author"], r["kind"]), (CURSOR_RUN, "done"))
        self.assertIn("which env?", err.getvalue())                       # the caller sees what was asked
        plain = boardlib.post(self.conn, self.tid, CURSOR_RUN, "shape: fact\n\nwhich branch?", "request", to=USER)
        err = io.StringIO()
        with redirect_stderr(err):
            run.finish(143, None)                                    # not a card() table, no [[ASK]]
        self.assertEqual(self.replies(plain)[0]["kind"], "done")
        self.assertIn("it asked: which branch?", err.getvalue())
        boardlib.post(self.conn, self.tid, CURSOR_RUN, "Question: which tag?\nshape: fact", "request", to=USER)
        err = io.StringIO()
        with redirect_stderr(err):
            run.finish(1, None)                                      # every line reads as a header
        self.assertIn("it asked: Question: which tag?", err.getvalue())

    def test_a_signalled_run_still_ends_on_the_board(self):
        agent = mock.Mock(remote=False, env_keep=(), recovery=False)
        agent.name = "cursor"
        agent.preamble.return_value, agent.prepare.return_value = "", []
        agent.resolve.return_value, agent.argv.return_value = "/bin/true", []
        agent.run_env.return_value = {}
        board = mock.Mock(env={})
        o = argparse.Namespace(ignore_quota=True, depth="standard", dir=self.tmp.name, board=True, timeout=5)
        with mock.patch.object(runner, "RUNS", Path(self.tmp.name) / "runs"), \
                mock.patch.object(runner, "BoardRun", return_value=board), \
                mock.patch.object(runner, "run", side_effect=SystemExit(143)), self.assertRaises(SystemExit):
            runner._execute(agent, o, "q", None, None)
        board.finish.assert_called_once_with(143, None)
        board.finish.side_effect = RuntimeError("database is locked")      # the signal's code survives it
        with mock.patch.object(runner, "RUNS", Path(self.tmp.name) / "runs"), \
                mock.patch.object(runner, "BoardRun", return_value=board), \
                mock.patch.object(runner, "run", side_effect=SystemExit(143)), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            runner._execute(agent, o, "q", None, None)
        self.assertEqual(raised.exception.code, 143)

    def test_the_bridge_answers_a_turn_whose_run_did_not(self):
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")     # the run answered: as is
        self.run_of(CURSOR_RUN, 1).finish(0, Parsed(TABLE))
        self.assertEqual(self.replies(seq), [{"author": CURSOR_RUN, "kind": "answer", "body": TABLE, "addressee": USER}])
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, CURSOR_RUN), 0)
        self.assertEqual((self.tasks()[0]["status"], self.tasks()[0]["result"]), ("unverified", TABLE))  # L0
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")     # off shape: blocked
        self.run_of("cursor:task2", 2).finish(0, Parsed("three callers, trust me"))
        (r,) = self.replies(seq)
        self.assertEqual((r["author"], r["kind"]), ("cursor:task2", "blocked"))
        self.assertIn("missing: an answer in the request's shape", r["body"])
        self.assertIn("three callers, trust me", r["body"])
        self.assertEqual(self.tasks()[1]["status"], "failed")
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="a2a")        # the run failed: blocked
        self.run_of("a2a:task3", 3).finish(1, Parsed("A2A task failed: missing: the build log", is_error=True))
        (r,) = self.replies(seq)
        self.assertEqual((r["author"], r["kind"]), ("a2a:task3", "blocked"))
        self.assertIn("missing: an answer — the run ended with exit 1", r["body"])
        self.assertIn("A2A task failed: missing: the build log", r["body"])
        self.assertEqual(self.tasks()[2]["status"], "failed")
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, "a2a:task3"), 0)
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="a2a")        # no text at all
        self.run_of("a2a:task4", 4).finish(143, None)
        (r,) = self.replies(seq)
        self.assertEqual(r["kind"], "blocked")
        self.assertIn("exit 143", r["body"])
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="a2a")        # withdrawn: nothing to say
        run = self.run_of("a2a:task5", 5)
        boardlib.post(self.conn, self.tid, USER, "never mind", "done", reply_to=seq)
        run.finish(0, Parsed(TABLE))
        self.assertEqual([r["author"] for r in self.replies(seq)], [USER])
        self.assertEqual(self.tasks()[4]["status"], "cancelled")
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")     # the run posted itself
        run = self.run_of("cursor:task6", 6)
        boardlib.post(self.conn, self.tid, "cursor:task6", TABLE, "done", reply_to=seq, to=USER)
        run.finish(0, Parsed(TABLE))
        self.assertEqual(len(self.replies(seq)), 1)
        self.assertEqual(self.tasks()[5]["status"], "unverified")

    def test_an_asked_back_or_empty_reply_never_closes_a_task_done(self):
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")     # a turn that asks back
        with redirect_stderr(io.StringIO()):
            self.run_of(CURSOR_RUN, 1).finish(0, Parsed(f"{TABLE}\n\n[[ASK]] which env?"))
        (r,) = self.replies(seq)
        self.assertEqual(r["kind"], "blocked")
        self.assertIn("missing: an answer — the run asked back: which env?", r["body"])
        self.assertEqual((self.tasks()[0]["status"], self.tasks()[0]["result"]), ("asked", "asked: which env?"))
        for n, text in ((2, "[[ASK]] which branch?"), (3, ""), (4, "   \n")):            # plain tasks: no request
            boardlib.task_add(self.conn, self.tid, f"t{n}", "", USER, False)
            with redirect_stderr(io.StringIO()):
                self.run_of(f"claude:task{n}", n).finish(0, Parsed(text))
            task = self.tasks()[n - 1]
            self.assertEqual(task["status"], "asked" if text.strip() else "failed", text)
            self.assertIn("which branch?" if text.strip() else "peer exited 0", task["result"])

    def test_an_answer_closes_done_only_when_its_citations_resolve(self):
        src = Path(self.tmp.name) / "src"
        src.mkdir()
        (src / "x.py").write_text("".join(f"line {i}\n" for i in range(1, 21)))
        cases = [("ask", "`src/x.py:12` holds the retry loop.", "done"),               # L1: checked here
                 ("ask", "`src/x.py:99` holds it.", "unverified"),                     # past the file's end
                 ("ask", "`src/x.py:12` and `src/y.py:3`.", "unverified"),             # one does not resolve
                 ("ask", "It is the retry loop, trust me.", "unverified"),             # nothing to check: L0
                 ("write", "Changed `src/x.py:12`.", "unverified")]                    # a change: no review here
        for n, (mode, answer, want) in enumerate(cases, 1):
            seq = boardlib.post(self.conn, self.tid, USER, f"dir: {self.tmp.name}\nmode: {mode}\nshape: prose\n\n"
                                "Where is the retry loop?", "request", to="cursor")
            boardlib.post(self.conn, self.tid, f"cursor:task{n}", answer, "answer", reply_to=seq, to=USER)
            self.assertEqual(self.tasks()[n - 1]["status"], want, answer)
        boardlib.task_add(self.conn, self.tid, "plain", "", USER, False, workdir=self.tmp.name)   # board_task_done
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='cursor:task6' WHERE id=6")
        self.assertEqual(boardlib.task_done(self.conn, "cursor:task6", 6, "see `src/x.py:3`")["status"], "done")

    def test_an_accept_header_needs_a_verdict_row_per_criterion_and_met_needs_resolving_evidence(self):
        src = Path(self.tmp.name) / "src"
        src.mkdir()
        (src / "x.py").write_text("".join(f"line {i}\n" for i in range(1, 21)))
        head = (f"dir: {self.tmp.name}\nmode: ask\nshape: prose\naccept: names the retry loop; says why it stops\n\n"
                "Where is the retry loop?")
        row = "| {} | {} | {} |"
        seq = boardlib.post(self.conn, self.tid, USER, head, "request", to="cursor")
        with self.assertRaises(boardlib.BoardError) as cm:            # criterion 2 has no row: refused, stays open
            boardlib.post(self.conn, self.tid, "cursor:task1", row.format(1, "met", "`src/x.py:12`"), "answer",
                          reply_to=seq, to=USER)
        self.assertIn("criterion 2", str(cm.exception))
        self.assertEqual(self.tasks()[0]["status"], "queued")
        self.assertTrue(any(r.get("type") == "shape_miss" for r in ledger.rows()))
        cases = [((("met", "`src/x.py:12`"), ("met", "`src/x.py:14` caps it")), "done"),
                 ((("met", "`src/x.py:12`"), ("not met", "no stop condition found")), "unverified"),  # honest partial
                 ((("met", "`src/x.py:12`"), ("met", "it obviously stops")), "unverified"),   # met with no evidence
                 ((("met", "`src/x.py:12`"), ("met", "`src/x.py:99`")), "unverified"),       # evidence past EOF
                 # a criterion echoed before the verdict is the requester's words, not the run's evidence
                 ((("met", "`src/x.py:12`"), ("says why it stops `src/x.py:14` | met", "yes")), "unverified")]
        for n, (rows, want) in enumerate(cases, 1):
            if n > 1:
                seq = boardlib.post(self.conn, self.tid, USER, head, "request", to="cursor")
            body = "\n".join(row.format(i, v, ev) for i, (v, ev) in enumerate(rows, 1))
            boardlib.post(self.conn, self.tid, f"cursor:task{n}", body, "answer", reply_to=seq, to=USER)
            self.assertEqual(self.tasks()[n - 1]["status"], want, body)
        prompt = _load().task_prompt({**self.tasks()[0], "topic": "room:r"}, "cursor:task1")
        self.assertIn("`accept:`", prompt)                             # the run is told the row format
        self.assertIn("`accept:`", _load().task_prompt(self.tasks()[0], "a2a:task1", remote=True))

    def test_every_end_a_run_gives_a_task_is_a_closed_ledger_row(self):
        head = f"dir: {self.tmp.name}\nmode: ask\nshape: prose\naccept: a; b\n\nWhere?"
        seq = boardlib.post(self.conn, self.tid, USER, head, "request", to="cursor")             # task 1: a turn
        boardlib.post(self.conn, self.tid, "cursor:task1", "| 1 | met | x |\n| 2 | not met | y |", "answer",
                      reply_to=seq, to=USER)
        for n in (2, 3, 4, 5):
            boardlib.task_add(self.conn, self.tid, f"t{n}", "", USER, False)
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='claude:task'||id WHERE id IN (2, 3)")
        boardlib.task_done(self.conn, "claude:task2", 2, "fine")                                  # board_task_done
        with redirect_stderr(io.StringIO()):
            self.run_of("claude:task3", 3).finish(0, Parsed("[[ASK]] which env?"))               # failed, then asked
        boardlib.task_fail(self.conn, 4, "claude:task4", "its dir is gone")                       # no run ended it
        boardlib.task_cancel(self.conn, 5, USER)
        turn = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")         # task 6: a turn
        boardlib.task_fail(self.conn, 6, "cursor:task6", "no remote took it")                     # its blocked too
        self.assertEqual(self.replies(turn)[0]["kind"], "blocked")
        closed = [(r["task"], r["peer"], r["status"], r.get("criteria"), r.get("met"))
                  for r in ledger.rows() if r["type"] == "closed"]
        self.assertEqual(closed, [(1, "cursor:task1", "unverified", 2, 1),
                                  (2, "claude:task2", "unverified", None, None),
                                  (3, "claude:task3", "failed", None, None), (3, "claude:task3", "asked", None, None)])
        born = {t["id"]: t["created_at"] for t in self.tasks()}
        self.assertTrue(all(r["created"] == born[r["task"]] for r in ledger.rows() if r["type"] == "closed"))
        self.assertEqual([r["peer"] for r in ledger.rows() if r["type"] == "blocked"], [],
                         "task_fail's blocked reply is no peer's block")

    def test_a_lease_that_keeps_expiring_ends_the_task_failed_and_says_so(self):
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")
        for n in range(1, boardlib.MAX_EXPIRIES + 1):
            self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='cursor:task1', lease_until=1 WHERE id=1")
            with mock.patch.object(boardlib, "live_workers", return_value=[]):
                boardlib.sweep(self.conn)
            want = "queued" if n < boardlib.MAX_EXPIRIES else "failed"
            self.assertEqual(self.tasks()[0]["status"], want, n)
        self.assertIn(f"lease expired {boardlib.MAX_EXPIRIES} times", self.tasks()[0]["result"])
        (r,) = self.replies(seq)                                         # the requester is told, not left waiting
        self.assertEqual(r["kind"], "blocked")
        self.assertTrue(any(i["category"] == "blocked" for i in boardlib.needs_you(self.conn)))

    def test_a_turn_a_busy_remote_keeps_refusing_ends_after_the_wait_cap(self):
        board = _load()
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="a2a")
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='a2a:task1' WHERE id=1")
        self.assertTrue(boardlib.requeue(self.conn, 1, "a2a:task1", None, None, busy=True))   # refused as busy
        self.assertEqual(self.tasks()[0]["busy_refusals"], 1)
        o = argparse.Namespace(max_agents=2, include_peer_tasks=False, watch=True)
        free = mock.patch.object(board, "free_nodes", return_value=[])                   # every remote busy
        with free, mock.patch.object(board.subprocess, "Popen") as popen:
            board.dispatch_once(self.conn, o, ["a2a"], [], "/bin/ask-agent")
            self.assertEqual(self.tasks()[0]["status"], "queued")                        # young: it waits
            old = boardlib.now() - boardlib.REMOTE_WAIT_S - 1
            self.conn.execute("UPDATE tasks SET created_at=? WHERE id=1", (old,))
            board.dispatch_once(self.conn, o, ["a2a"], [], "/bin/ask-agent")
        popen.assert_not_called()
        task = self.tasks()[0]
        self.assertEqual(task["status"], "failed")
        self.assertIn("refused 1 time(s) as busy", task["result"])
        self.assertEqual(self.replies(seq)[0]["kind"], "blocked")
        boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="a2a")     # refused, but not as busy: waits on
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='a2a:task2', created_at=? WHERE id=2", (old,))
        self.assertTrue(boardlib.requeue(self.conn, 2, "a2a:task2", None, "owner"))   # NOT_SERVED: an owner host
        with mock.patch.object(board, "free_nodes", return_value=[]), mock.patch.object(board.subprocess, "Popen"):
            board.dispatch_once(self.conn, o, ["a2a"], [], "/bin/ask-agent")
        self.assertEqual(self.tasks()[1]["status"], "queued")

    def test_a_blocked_result_stays_in_needs_you_past_an_unrelated_answer(self):
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")
        blocked = boardlib.post(self.conn, self.tid, "cursor:task1", "missing: the build log", "blocked", reply_to=seq,
                                to=USER)
        other = boardlib.post(self.conn, self.tid, USER, "a question to the room", "question")
        boardlib.post(self.conn, self.tid, LIVE, "an unrelated answer", "answer", reply_to=other)
        self.assertEqual([i["seq"] for i in boardlib.needs_you(self.conn) if i["category"] == "blocked"], [blocked])
        boardlib.post(self.conn, self.tid, USER, "use the CI log", "decision", reply_to=blocked)
        self.assertEqual([i for i in boardlib.needs_you(self.conn) if i["category"] == "blocked"], [])

    def test_a_run_that_never_started_closes_its_dispatched_task(self):
        boardlib.task_add(self.conn, self.tid, "t", "", USER, False)
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='cursor:task1' WHERE id=1")
        env = {k: v for k, v in os.environ.items() if k != "AGENT_BRIDGE_HOP"}
        env.update({"HOME": self.tmp.name, "AGENT_BRIDGE_KEYCHAIN": "off", "AGENT_BRIDGE_IDENTITY": "cursor:task1",
                    "AGENT_BRIDGE_TASK": "1"})
        r = subprocess.run([str(BIN / "ask-agent"), "cursor", "-m", "bogus", "--", "q"], env=env,
                           capture_output=True, text=True, timeout=60)      # refused before any peer starts
        self.assertEqual(r.returncode, 2, r.stderr)
        task = self.tasks()[0]
        self.assertEqual(task["status"], "failed")              # not left claimed for the sweep to re-queue forever
        self.assertIn("ask-agent exited 2 before the run ended", task["result"])
        self.conn.execute("UPDATE tasks SET status='claimed', result=NULL WHERE id=1")   # a peer's nested ask-agent
        r = subprocess.run([str(BIN / "ask-agent"), "cursor", "-m", "bogus", "--", "q"],
                           env={**env, "AGENT_BRIDGE_HOP": "1"}, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.tasks()[0]["status"], "claimed")   # the parent run is still working on it
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="claude")       # a turn: blocked
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='claude:task2' WHERE id=2")
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_IDENTITY": "claude:task2", "AGENT_BRIDGE_TASK": "2"}), \
                mock.patch.object(runner, "_TASK_ENDED", False):           # a fresh process: finish() never ran
            runner.end_left_claimed(7)
        (reply,) = self.replies(seq)
        self.assertEqual(reply["kind"], "blocked")
        self.assertIn("ask-agent exited 7", reply["body"])
        self.assertEqual(self.tasks()[1]["status"], "failed")
        boardlib.task_add(self.conn, self.tid, "busy", "", USER, False)       # a remote refused it: re-queued, then
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='a2a:task3' WHERE id=3")   # re-claimed
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_IDENTITY": "a2a:task3", "AGENT_BRIDGE_TASK": "3"}), \
                mock.patch.object(runner, "_TASK_ENDED", False):
            run = BoardRun(ADAPTERS["a2a"], True, Path(self.tmp.name) / "run.json", 60)
            run.finish(core.EXIT_BUSY, None)
            self.assertEqual(self.tasks()[2]["status"], "queued")
            self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='a2a:task3' WHERE id=3")  # a new run
            runner.end_left_claimed(core.EXIT_BUSY)
            run.board.close()
        self.assertEqual(self.tasks()[2]["status"], "claimed")      # the old process leaves the new run's task alone
        boardlib.task_add(self.conn, self.tid, "queued", "", USER, False)          # not held by the run: untouched
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_IDENTITY": "claude:task4", "AGENT_BRIDGE_TASK": "4"}), \
                mock.patch.object(runner, "_TASK_ENDED", False):
            runner.end_left_claimed(1)
        self.assertEqual(self.tasks()[3]["status"], "queued")

    def test_a_family_turn_reaches_the_dispatched_run_only(self):
        seq = boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="claude")
        top = self.conn.execute("SELECT MAX(seq) FROM messages").fetchone()[0]
        for who in (LIVE, PRIMARY, "claude#55"):                                           # in the room, or a hand run
            self.assertEqual([m["seq"] for m in boardlib.reaching(self.conn, self.tid, who, 0, top)], [])
            self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, who), 0)
        self.assertEqual([m["seq"] for m in boardlib.reaching(self.conn, self.tid, "claude:task1", 0, top)], [seq])
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, "claude:task1"), 1)
        boardlib.post(self.conn, self.tid, LIVE, TABLE, "answer", reply_to=seq)             # a live peer's reply: not it
        self.assertEqual(boardlib.open_requests_to(self.conn, self.tid, "claude:task1"), 1)
        self.assertEqual(self.tasks()[0]["status"], "queued")
        boardlib.post(self.conn, self.tid, "claude#55", TABLE, "done", reply_to=seq)         # a hand-started run: yes
        self.assertEqual(self.tasks()[0]["status"], "unverified")

    def test_a_hand_run_of_the_leaders_family_is_still_scored(self):
        boardlib.member_add(self.conn, self.tid, "cursor#41", "leader")
        seq = boardlib.post(self.conn, self.tid, "cursor#41", REQUEST, "request", to="cursor")
        with self.assertRaises(boardlib.BoardError):                                        # not "the same run"
            boardlib.post(self.conn, self.tid, "cursor#99", "three callers", "done", reply_to=seq)
        boardlib.post(self.conn, self.tid, "cursor#41", "never mind", "done", reply_to=seq)   # the requester itself
        self.assertEqual(self.tasks()[0]["status"], "cancelled")

    def test_a_turn_and_its_request_land_together_or_not_at_all(self):
        boardlib.member_add(self.conn, self.tid, "cursor#7", "leader")
        for _ in range(boardlib.PEER_OPEN_TASKS):
            boardlib.task_add(self.conn, self.tid, "t", "", "cursor#7", True)
        with self.assertRaisesRegex(boardlib.BoardError, "peer task limit"):
            boardlib.post(self.conn, self.tid, "cursor#7", REQUEST, "request", to="copilot")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages WHERE kind='request'").fetchone()[0], 0)
        self.assertEqual(len(self.tasks()), boardlib.PEER_OPEN_TASKS)
        for t in self.tasks():                                                # the cap counts the leader's own turns
            boardlib.task_cancel(self.conn, t["id"], USER)
        for _ in range(boardlib.PEER_OPEN_TASKS):
            boardlib.post(self.conn, self.tid, "cursor#7", REQUEST, "request", to="copilot")
        with self.assertRaisesRegex(boardlib.BoardError, "peer task limit"):
            boardlib.post(self.conn, self.tid, "cursor#7", REQUEST, "request", to="copilot")
        boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="copilot")        # the user is not capped
        self.assertEqual(len([t for t in self.tasks() if t["status"] == "queued"]), boardlib.PEER_OPEN_TASKS + 1)
        for t in self.tasks():
            if t["status"] == "queued":
                boardlib.task_cancel(self.conn, t["id"], USER)
        with self.assertRaisesRegex(boardlib.BoardError, "mode: write needs"):
            boardlib.post(self.conn, self.tid, USER, f"mode: write\n{REQUEST}", "request", to="cursor")
        boardlib.post(self.conn, self.tid, USER, f"dir: .\nmode: write\n{REQUEST}", "request", to="cursor")
        self.assertEqual(self.tasks()[-1]["dir"], str(Path.cwd().resolve()))                  # stored resolved
        self.assertEqual(boardlib.body_title("shape: list\n\nbin/x.py:241 — reentrant?\nmore"), "bin/x.py:241 — reentrant?")
        self.assertEqual(boardlib.body_title("shape: list"), "shape: list")

    def test_an_env_identity_never_claims_the_primary(self):
        env = {**os.environ, "AGENT_BRIDGE_HOP": "1", "AGENT_BRIDGE_IDENTITY": "claude@primary"}
        p = subprocess.run([sys.executable, str(BIN / "bridge-board"), "post", "room:r", REQUEST, "-k", "request",
                            "--to", "copilot"], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("leader may call", p.stderr)
        self.assertEqual(boardlib.resolve_identity(self.conn, {"AGENT_BRIDGE_IDENTITY": "user:tester",
                                                               "AGENT_BRIDGE_HOP": "1"})[0], "user@hop")
        self.assertEqual(boardlib.resolve_identity(self.conn, {"AGENT_BRIDGE_IDENTITY": "claude@primary"})[0],
                         "claude@primary")                                                  # no hop: the primary itself

    def test_dispatch_starts_the_turn_with_the_request_prompt(self):
        board = _load()
        seq = boardlib.post(self.conn, self.tid, USER, f"dir: {self.tmp.name}\n{REQUEST}", "request", to="cursor")
        o = argparse.Namespace(max_agents=2, include_peer_tasks=False)
        with mock.patch.object(board.subprocess, "Popen") as popen, mock.patch.object(board.B, "live_workers",
                                                                                        return_value=[]):
            started = board.dispatch_once(self.conn, o, ["cursor", "claude"], [], "/bin/ask-agent")
        self.assertEqual(started, ["#1→cursor"])
        argv = popen.call_args.args[0]
        self.assertEqual(argv[:6], ["/bin/ask-agent", "cursor", "-d", str(Path(self.tmp.name).resolve()), "-m", "ask"])
        prompt = argv[-1]
        self.assertIn(f"request seq {seq} on that topic, from {USER}", prompt)
        self.assertIn(f"reply_to={seq}", prompt)
        self.assertIn('to="user:tester"', prompt)
        self.assertIn("board_read(topic, mine=true)", prompt)
        self.assertEqual(popen.call_args.kwargs["env"]["AGENT_BRIDGE_IDENTITY"], "cursor:task1")
        self.assertEqual(self.tasks()[0]["claimed_by"], "cursor:task1")
        self.assertIn("Recent messages on the topic", prompt)
        plain = board.task_prompt({"id": 2, "topic": "tasks", "title": "t", "body": "b", "request_seq": None}, "x")
        self.assertIn("board_task_done(2, <result>)", plain)
        # a remote family has no board tools and should learn nothing local: the request, its shape, nothing else
        boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="a2a")
        with mock.patch.object(board.subprocess, "Popen") as popen, mock.patch.object(board.B, "live_workers",
                                                                                        return_value=[]), \
                mock.patch.dict(os.environ, {"AGENT_BRIDGE_A2A_URL": "http://127.0.0.1:1"}):   # one remote: node env
            self.assertEqual(board.dispatch_once(self.conn, o, ["a2a"], [], "/bin/ask-agent"), ["#2→a2a"])
        remote = popen.call_args.args[0][-1]
        self.assertIn(REQUEST, remote)
        self.assertIn("shape", remote)
        for local in ("board_", "room:r", "task #", USER, "Recent messages"):
            self.assertNotIn(local, remote)
        self.assertEqual(popen.call_args.kwargs["env"]["AGENT_BRIDGE_IDENTITY"], "a2a:task2")

    def test_dispatch_resumes_an_a2a_clients_thread_per_context_and_starts_a_judged_write_fresh(self):
        board, me, work = _load(), "a2a:alice", str(Path(self.tmp.name).resolve())
        tid = boardlib.topic_id(self.conn, me, me)
        boardlib.member_add(self.conn, tid, me, "leader")

        def turn(ctx: str, mode: str = "ask", author: str = me) -> None:
            boardlib.post(self.conn, tid, author, f"shape: text\nmode: {mode}\ndir: {work}\ncontext: {ctx}\n\nGo on.",
                          "request", to="claude")

        def dispatch() -> tuple[list, list | None, str]:
            o = argparse.Namespace(max_agents=5, include_peer_tasks=False)
            with mock.patch.object(board.subprocess, "Popen") as popen, \
                    mock.patch.object(board.B, "live_workers", return_value=[]), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                started = board.dispatch_once(self.conn, o, ["claude"], [work], "/bin/ask-agent")
            argv = popen.call_args.args[0] if popen.called else None
            return started, argv, err.getvalue()

        def conv_of(argv: list) -> str | None:
            return argv[argv.index("--conv") + 1] if "--conv" in argv else None

        def close_all() -> None:
            self.conn.execute("UPDATE tasks SET status='done' WHERE status='claimed'")

        turn("a2a:alice:t1")
        started, argv, _ = dispatch()
        self.assertEqual(started, ["#1→claude"])
        t1 = conv_of(argv)
        self.assertRegex(t1, r"^a2a\+alice\+[0-9a-f]{16}$")
        self.assertNotIn("Recent messages", argv[-1], "the topic holds every thread of the client")
        turn("a2a:alice:t1")                     # its first run is claimed but not yet a live worker: one session
        started, argv, err = dispatch()
        self.assertEqual((started, argv), ([], None))
        self.assertIn("task #2: a claude turn of a2a:alice is starting (one session per thread)", err)
        close_all()
        started, argv, _ = dispatch()
        self.assertEqual((started, conv_of(argv)), (["#2→claude"], t1), "the same thread resumes the same conv")
        close_all()
        turn("a2a:alice:t2")
        _, argv, _ = dispatch()
        self.assertNotIn(conv_of(argv), (None, t1), "another thread, another session")
        close_all()
        row = {"topic": me, "requested_by": me, "mode": "ask", "body": "context: a2a:alice:t1\n\nx"}
        self.assertEqual(board.a2a_conv(row, work, "claude"), t1)
        self.assertNotEqual(board.a2a_conv(row, work, "cursor"), t1, "each family its own state file")
        turn("a2a:alice:t1", mode="write")       # a judged write reads only its own text: never a resumed session
        started, argv, _ = dispatch()
        self.assertEqual((started, conv_of(argv)), (["#4→claude"], None))
        close_all()
        for ctx, author in (("a2a:alice:t1", USER),        # not the client's own turn: not a header the server wrote
                            ("a2a:bob:t1", me)):            # a context of another client
            turn(ctx, author=author)
            _, argv, _ = dispatch()
            self.assertIsNone(conv_of(argv), ctx)
            close_all()

    def test_dispatch_names_why_a_queued_turn_did_not_start(self):
        board = _load()
        boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="cursor")
        live = [{"identity": LIVE, "family": "claude", "task_id": None}]   # a live room peer counts against the cap
        o = argparse.Namespace(max_agents=1, include_peer_tasks=False)
        with mock.patch.object(board.subprocess, "Popen") as popen, \
                mock.patch.object(board.B, "live_workers", return_value=live), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            started = board.dispatch_once(self.conn, o, ["cursor"], [], "/bin/ask-agent")
        self.assertEqual(started, [])
        popen.assert_not_called()
        self.assertIn(f"task #1 and later: --max-agents 1 reached ({LIVE})", err.getvalue())
        self.assertEqual(self.tasks()[0]["status"], "queued")
        o.max_agents = 2                                                 # family not allowed: said, not silent
        with mock.patch.object(board.subprocess, "Popen"), mock.patch.object(board.B, "live_workers", return_value=[]), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            board.dispatch_once(self.conn, o, ["claude"], [], "/bin/ask-agent")
        self.assertIn("task #1 (cursor): cursor is not in --agents claude", err.getvalue())
        boardlib.post(self.conn, self.tid, USER, f"dir: {self.tmp.name}\nmode: write\n{REQUEST}", "request", to="cursor")
        with mock.patch.object(board.subprocess, "Popen") as popen, \
                mock.patch.object(board.B, "live_workers", return_value=[]), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:     # write turn, no --allow-write: said why
            board.dispatch_once(self.conn, o, ["claude"], [], "/bin/ask-agent")
        self.assertIn(f"task #2: mode=write in {Path(self.tmp.name).resolve()} — pass --allow-write", err.getvalue())
        popen.assert_not_called()

    def test_a_run_dispatch_cannot_spawn_fails_its_task_and_dispatch_goes_on(self):
        board = _load()
        seq = boardlib.post(self.conn, self.tid, USER, f"dir: {self.tmp.name}\n{REQUEST}", "request", to="cursor")
        boardlib.task_add(self.conn, self.tid, "plain", "", USER, False, assignee="claude", workdir=self.tmp.name)
        o = argparse.Namespace(max_agents=3, include_peer_tasks=False)
        with mock.patch.object(board.subprocess, "Popen", side_effect=FileNotFoundError("no such dir")), \
                mock.patch.object(board.B, "live_workers", return_value=[]), redirect_stderr(io.StringIO()):
            started = board.dispatch_once(self.conn, o, ["cursor", "claude"], [], "/bin/ask-agent")
        self.assertEqual(started, [])                          # both tried: the first failure did not stop the loop
        turn, plain = self.tasks()
        self.assertEqual((turn["status"], plain["status"]), ("failed", "failed"))   # never claimed for the sweep
        (r,) = self.replies(seq)
        self.assertEqual(r["kind"], "blocked")
        self.assertIn("no such dir", r["body"])
        self.assertIn("no such dir", plain["result"])

    def test_live_send_gives_a_family_turn_the_rooms_dir(self):
        loader = importlib.machinery.SourceFileLoader("bridge_live_mod", str(BIN / "bridge-live"))
        live = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(live)
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        peers = {"claude": {"room": "r", "dir": str(repo), "status": "ready"}}
        o = argparse.Namespace(room="r", message=REQUEST, kind="request", to="cursor", no_wait=False)
        with mock.patch.object(live, "room_peers", return_value=peers), mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(live.send(o), 0)
        self.assertEqual(self.tasks()[-1]["dir"], str(repo.resolve()))    # not dispatch's cwd
        o.message = f"dir: {self.tmp.name}\n{REQUEST}"                     # an explicit dir: is the caller's choice
        with mock.patch.object(live, "room_peers", return_value=peers), mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(live.send(o), 0)
        self.assertEqual(self.tasks()[-1]["dir"], str(Path(self.tmp.name).resolve()))
        o.message, o.to = REQUEST, "a2a"                                   # an a2a turn leaves the machine: no local path
        with mock.patch.object(live, "room_peers", return_value=peers), mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(live.send(o), 0)
        last = self.conn.execute("SELECT body FROM messages WHERE kind='request' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertNotIn(str(repo), last["body"])

    def test_dispatch_runs_every_enabled_family_by_default_and_names_what_it_will_not_take(self):
        board = _load()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ADAPTERS["a2a"].URL_VAR, None)
            self.assertEqual(board.dispatch_families(), ["claude", "cursor", "copilot", "codex"],
                             "a2a needs a remote URL to be worth a run; agy is opt-in")
            self.assertEqual(board.parse_families("agy"), ["agy"])                      # opt-in: --agents names it
            os.environ[ADAPTERS["a2a"].URL_VAR] = "http://127.0.0.1:1"
            self.assertEqual(board.dispatch_families()[-1], "a2a")
        with mock.patch.dict(board.DISABLED, {"copilot": "off"}):
            self.assertNotIn("copilot", board.dispatch_families())
        with self.assertRaisesRegex(SystemExit, "2"):
            board.parse_families("cursor,bogus")
        self.assertEqual(board.parse_families("cursor, claude"), ["cursor", "claude"])
        boardlib.post(self.conn, self.tid, USER, REQUEST, "request", to="codex")                 # #1: not in --agents
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BRIDGE_")} | {"AGENT_BRIDGE_KEYCHAIN": "off"}
        bad = subprocess.run([sys.executable, str(BIN / "bridge-board"), "dispatch", "--agents", "bogus"],
                             capture_output=True, text=True, env=env, timeout=60, check=False)
        self.assertEqual(bad.returncode, 2, bad.stderr)
        self.assertIn("bogus", bad.stderr)
        p = subprocess.run([sys.executable, str(BIN / "bridge-board"), "dispatch", "--agents", "cursor"],
                           capture_output=True, text=True, env=env, timeout=60, check=False)   # codex is not in --agents
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("[dispatch] not started", p.stderr)
        self.assertIn("task #1 (codex): codex is not in --agents cursor", p.stderr)
        self.assertEqual(self.tasks()[0]["status"], "queued")

    def test_the_cli_and_the_mcp_server_take_the_same_path(self):
        p = subprocess.run([sys.executable, str(BIN / "bridge-board"), "post", "room:r", REQUEST, "-k", "request",
                            "--to", "copilot"], capture_output=True, text=True, env=dict(os.environ), check=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        board = _load()
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_AGENT": "claude"}):
            primary = board.Server()
        out = primary.call("board_post", {"topic": "room:r", "body": REQUEST, "kind": "request", "to": "cursor"})
        self.assertFalse(out["isError"], out)
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_IDENTITY": LIVE, "AGENT_BRIDGE_HOP": "1"}):
            member = board.Server()
        out = member.call("board_post", {"topic": "room:r", "body": REQUEST, "kind": "request", "to": "cursor"})
        self.assertTrue(out["isError"])
        self.assertEqual([t["assignee"] for t in self.tasks()], ["copilot", "cursor"])
        status = primary.call("board_status", {})["content"][0]["text"]
        self.assertIn('"assignee": "copilot"', status)


if __name__ == "__main__":
    unittest.main()
