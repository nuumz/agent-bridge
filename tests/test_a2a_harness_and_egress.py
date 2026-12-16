"""Tests for A2A peer harness & remote egress hardening:
  (2a) Operator `--add-dir` allowlist propagation (`bridge-a2a serve` -> board header -> `bridge-board dispatch`),
       fail-closed validation on client `metadata.add_dirs`, and write-mode `--allow-write` boundary.
  (2b) Board+dispatch SSE streaming (`message/stream`, `tasks/resubscribe`) driven by `boardlib.wait_for_wakeup`,
       plus `--no-stream` (`streaming=False`) returning `-32004 UNSUPPORTED`.
  (3a) G5 default-deny remote egress (`policy.json` `allow_remote`, `allow_remotes`, `deny_remotes`,
       `policy.init_remote_guard`, and `bridge-board dispatch` keeping denied `any` tasks local).
  (3b) Agent Card `bridge` capabilities (no local path leakage) and fail-fast checks in `bridge-a2a send`.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))

import boardlib  # noqa: E402
from bridgelib import a2a, core, ledger, policy  # noqa: E402


def _load(name: str, filename: str):
    loader = importlib.machinery.SourceFileLoader(name, str(BIN / filename))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class A2AHarnessAndEgressTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bridge-a2a-h-")
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.board_dir = self.state / "board"
        self.a2a_dir = self.state / "a2a"
        self.work = self.root / "serve-repo"
        self.extra = self.root / "extra-docs"
        self.secret = self.root / "secret-repo"
        for d in (self.work, self.extra, self.secret):
            d.mkdir(parents=True, exist_ok=True)
        self.policy_path = self.root / "policy.json"

        self._patches = [
            mock.patch.object(core, "STATE", self.state),
            mock.patch.object(boardlib, "BOARD_DIR", self.board_dir),
            mock.patch.object(boardlib, "DB_PATH", self.board_dir / "board.db"),
            mock.patch.object(a2a, "A2A_DIR", self.a2a_dir),
            mock.patch.object(a2a, "CLIENTS", self.a2a_dir / "clients.json"),
            mock.patch.object(a2a, "SERVER_STATE", self.a2a_dir / "server.json"),
            mock.patch.object(a2a, "REMOTES", self.a2a_dir / "remotes.json"),
            mock.patch.object(a2a, "LAST_CONTEXT", self.a2a_dir / "last-context.json"),
            mock.patch.object(ledger, "LEDGER", self.state / "ledger.jsonl"),
            mock.patch.object(policy, "POLICY_PATH", self.policy_path),
        ]
        for p in self._patches:
            p.start()

        self.token = a2a.add_client("laptop")
        self.cfg = a2a.Config(
            "desk", "", ["claude", "agy"], str(self.work),
            a2a.load_clients(), allow_write=False, max_block=10,
            add_dirs=[str(self.extra)], streaming=True,
        )
        self.srv = a2a.make_server(self.cfg, "127.0.0.1", 0, quiet=True)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        self.cfg.url = self.url
        self._th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._th.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._th.join(timeout=5)
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def client(self, tok: str | None = None) -> a2a.Client:
        return a2a.Client(self.url, self.token if tok is None else tok, timeout=10)

    def test_add_dir_allowlist_in_serve_and_dispatch_is_fail_closed(self) -> None:
        cli = self.client()
        # 1. Requesting an allowed path succeeds and writes `add-dirs:` header on board
        task = cli.send("Read extra spec", to="claude", add_dirs=[str(self.extra)])
        topic, seq = a2a.split_task_id(task["id"])
        with contextlib.closing(boardlib.connect()) as conn:
            row = conn.execute("SELECT body FROM messages WHERE topic_id=(SELECT id FROM topics WHERE name=?) AND seq=?",
                               (topic, seq)).fetchone()
        hdr = boardlib.header(row["body"])
        self.assertEqual(json.loads(hdr["add-dirs"]), [str(self.extra.resolve())])

        # 2. Requesting a directory outside cfg.add_dirs fails closed (-32602)
        with self.assertRaises(a2a.A2AError) as cm:
            cli.send("Steal secret", to="claude", add_dirs=[str(self.secret)])
        self.assertEqual(cm.exception.code, a2a.INVALID_PARAMS)

        # 3. bridge-board `_task_add_dirs` honors operator allowlist and blocks forged headers & read-only write escalation
        bb = _load("bridge_board_h", "bridge-board")
        a2a_task = {
            "topic": "a2a:laptop",
            "requested_by": "a2a:laptop",
            "mode": "ask",
            "body": f"shape: text\nadd-dirs: {json.dumps([str(self.extra), str(self.secret)])}\n\nhello",
        }
        # Only `self.extra` is in operator allowlist -> `self.secret` is stripped!
        got = bb._task_add_dirs(a2a_task, [str(self.extra.resolve())], [], str(self.work))
        self.assertEqual(got, [str(self.extra.resolve())])

        # In write mode, a read-only `--add-dir` that is NOT in `--allow-write` is NOT passed!
        write_task = {**a2a_task, "mode": "write"}
        self.assertEqual(bb._task_add_dirs(write_task, [str(self.extra.resolve())], [str(self.work.resolve())], str(self.work)), [])
        # When also in `--allow-write`, it IS allowed
        self.assertEqual(
            bb._task_add_dirs(write_task, [str(self.extra.resolve())],
                              [str(self.work.resolve()), str(self.extra.resolve())], str(self.work)),
            [str(self.extra.resolve())],
        )

        # Forged header from a regular non-A2A board topic without dispatch --add-dir gets nothing
        forged_task = {"topic": "room:r", "requested_by": "claude#99", "mode": "ask", "body": a2a_task["body"]}
        self.assertEqual(bb._task_add_dirs(forged_task, [], [], str(self.work)), [])

    def test_board_mode_sse_streaming_and_resubscribe_wake_without_polling(self) -> None:
        # Background worker claims then completes the inbound task on the board
        def fulfill() -> None:
            deadline = time.time() + 5
            while time.time() < deadline:
                with contextlib.closing(boardlib.connect()) as conn:
                    t = conn.execute("SELECT id, topic_id, request_seq FROM tasks WHERE status='queued' LIMIT 1").fetchone()
                    if t is not None:
                        with boardlib.tx(conn):
                            conn.execute("UPDATE tasks SET status='claimed', claimed_by='claude:task1' WHERE id=?", (t["id"],))
                        boardlib.touch_wakeup()
                        time.sleep(0.08)
                        boardlib.post(conn, t["topic_id"], "claude:task1", "SSE board answer ok", "answer",
                                      reply_to=t["request_seq"], to="a2a:laptop")
                        return
                time.sleep(0.02)

        worker = threading.Thread(target=fulfill, daemon=True)
        worker.start()

        t0 = time.monotonic()
        cli = self.client()
        states = []
        final_text = ""
        tid = None
        for kind, data in cli.stream_send("Stream me an answer", time.time() + 5, to="claude", poll=5.0):
            if kind == "task":
                tid = data.get("id") or tid
                states.append((data.get("status") or {}).get("state"))
                if (data.get("status") or {}).get("state") == "completed":
                    final_text = a2a.text_of(data)
        elapsed = time.monotonic() - t0
        worker.join(timeout=2)

        self.assertIn("submitted", states)
        self.assertIn("completed", states)
        self.assertEqual(final_text, "SSE board answer ok")
        # Woke via boardlib.wait_for_wakeup well below the 5.0s poll fallback
        self.assertLess(elapsed, 2.0)

        # tasks/resubscribe on a completed task returns its final SSE event immediately
        resub = list(cli.resubscribe(tid, time.time() + 5))
        self.assertTrue(resub)
        self.assertEqual((resub[-1][1].get("status") or {}).get("state"), "completed")

        # Turning off streaming restores -32004 UNSUPPORTED
        self.cfg.streaming = False
        self.assertFalse(cli.card()["capabilities"]["streaming"])
        with self.assertRaises(a2a.A2AError) as cm:
            cli.rpc("message/stream", {})
        self.assertEqual(cm.exception.code, a2a.UNSUPPORTED)

    def test_card_bridge_capabilities_and_send_fail_fast(self) -> None:
        card = self.client(None).card()
        br = card["bridge"]
        self.assertEqual(br["families"], ["claude", "agy"])
        self.assertFalse(br["allow_write"])
        self.assertEqual(br["runtime"], "board")
        self.assertTrue(br["streaming"])
        self.assertTrue(br["extra_read_roots"])
        # Public card MUST NEVER leak local filesystem paths
        self.assertNotIn(str(self.extra), json.dumps(card))
        self.assertNotIn(str(self.work), json.dumps(card))

        # bridge-a2a send fails fast when requesting write on read-only server or unserved family
        ba = _load("bridge_a2a_h", "bridge-a2a")
        for mode, to_fam, expect_sub in (
            ("write", "claude", "does not accept mode=write"),
            ("ask", "codex", "does not serve family 'codex'"),
        ):
            o = argparse.Namespace(
                url=self.url, remote=None, to=to_fam, mode=mode, shape=None, accept=None,
                context=None, model=None, add_dir=[], stream=False, pin=False, admission=False,
                timeout=10.0, poll=1.0, prompt=["do it"],
            )
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {a2a.TOKEN_VAR: self.token}, clear=False), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = ba.send(o)
            self.assertEqual(rc, 1)
            self.assertIn(expect_sub, err.getvalue())

    def test_g5_default_deny_remote_egress_in_policy_and_dispatch(self) -> None:
        # Init G5 remote guard allowing only `self.work` (and only node `desk`)
        p_path, _ = policy.init_remote_guard([str(self.work)], allow_remotes=["desk"])
        self.assertTrue(p_path.is_file())
        self.assertTrue(policy.remote_guard_active())

        # `self.secret` is denied remote egress by default; local `claude` is still allowed!
        ok_local, _, _ = policy.evaluate("claude", str(self.secret), "ask")
        self.assertTrue(ok_local)
        ok_rem, why_rem, _ = policy.evaluate("a2a", str(self.secret), "ask", remote_node="desk")
        self.assertFalse(ok_rem)
        self.assertIn("allow_remote=false", why_rem)

        # `self.work` is allowed to `desk`, denied to an unlisted node `other`
        self.assertTrue(policy.evaluate("a2a", str(self.work), "ask", remote_node="desk")[0])
        self.assertFalse(policy.evaluate("a2a", str(self.work), "ask", remote_node="other")[0])

        # In `bridge-board dispatch`, a task from `self.secret` with `assignee=any` stays local (`route='local'`)
        # instead of crossing to `desk` when local families are unavailable!
        bb = _load("bridge_board_g5", "bridge-board")
        a2a.save_remote("desk", self.url, ["claude"])
        with contextlib.closing(boardlib.connect()) as conn:
            tid = boardlib.topic_id(conn, "tasks", "user:tester")
            task_id_int = boardlib.task_add(conn, tid, "Secret audit", "Check keys", "user:tester", False,
                                            "any", "ask", str(self.secret), 0)
            o = argparse.Namespace(max_agents=2, include_peer_tasks=False, watch=0, add_dir=[])
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"AGENT_BRIDGE_A2A_TOKEN_DESK": self.token}, clear=False), \
                 contextlib.redirect_stderr(err):
                started = bb.dispatch_once(conn, o, ["a2a"], [], str(BIN / "ask-agent"))
            self.assertEqual(started, [])
            self.assertIn("denied by policy", err.getvalue())
            row = conn.execute("SELECT status, route FROM tasks WHERE id=?", (task_id_int,)).fetchone()
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["route"], "local")


if __name__ == "__main__":
    unittest.main()
