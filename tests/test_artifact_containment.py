"""Artifact containment (board_artifact cannot write or read outside state/artifacts) and the policy-deny exit code
(9, never a fallback). Both are red without the hardening of 2026-12-05."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_openbot_architecture import BIN, OpenBotTestBase, _load_script  # noqa: E402

import boardlib  # noqa: E402
from bridgelib import core, policy  # noqa: E402


def _no_hop_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in (core.HOP_VAR, core.IDENTITY_VAR, "AGENT_BRIDGE_AGENT")}


class ArtifactContainment(OpenBotTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.secret = self.outside / "secret.txt"
        self.secret.write_text("top-secret-key\n", encoding="utf-8")

    def _server(self):
        bb = _load_script("bridge_board_containment", "bridge-board")
        return bb.Server()

    def test_the_mcp_tool_never_writes_outside_the_artifacts_dir_even_for_the_users_session(self):
        target = self.outside / "zshrc"
        with mock.patch.dict(os.environ, {**_no_hop_env(), "AGENT_BRIDGE_AGENT": "claude"}, clear=True):
            srv = self._server()                       # bridge-sync's env for the user's session: no hop marker
            try:
                self.assertFalse(srv.peer, "the test must run as the user's own (non-peer) session")
                srv.board_open("room:art")
                with self.assertRaises(boardlib.BoardError):
                    srv.board_artifact("put", "room:art", slug="x", content="evil\n", file_path=str(target))
                with self.assertRaises(boardlib.BoardError):        # registering an outside file: refused too
                    srv.board_artifact("put", "room:art", slug="y", file_path=str(self.secret))
            finally:
                srv.conn.close()
        self.assertFalse(target.exists())

    def test_a_symlink_inside_the_artifacts_dir_that_points_out_is_refused(self):
        art = boardlib._artifacts_dir()
        art.mkdir(parents=True, exist_ok=True)
        link = art / "link.md"
        link.symlink_to(self.secret)
        with contextlib.closing(boardlib.connect()) as conn:
            tid = boardlib.topic_id(conn, "room:art", "user:tester")
            with self.assertRaises(boardlib.BoardError):
                boardlib.artifact_put(conn, tid, "link", "user:tester", content="overwrite\n", file_path=link)
        self.assertEqual(self.secret.read_text(), "top-secret-key\n")

    def test_a_file_path_under_the_artifacts_dir_and_the_users_own_command_still_work(self):
        inside = boardlib._artifacts_dir() / "notes" / "a.md"
        out = self.outside / "report.md"
        with contextlib.closing(boardlib.connect()) as conn:
            tid = boardlib.topic_id(conn, "room:art", "user:tester")
            r = boardlib.artifact_put(conn, tid, "inside", "user:tester", content="hello\n", file_path=inside)
            self.assertEqual(Path(r["path"]), inside.resolve())
            r2 = boardlib.artifact_put(conn, tid, "out", "claude@ask", content="report\n", file_path=out,
                                       external=True)                    # ask-agent --out FILE
            self.assertEqual(out.read_text(), "report\n")
            self.assertFalse(r2["stale"])

    def test_get_never_reads_out_a_file_swapped_after_registration(self):
        out = self.outside / "report.md"
        with contextlib.closing(boardlib.connect()) as conn:
            tid = boardlib.topic_id(conn, "room:art", "user:tester")
            boardlib.artifact_put(conn, tid, "out", "claude@ask", content="report\n", file_path=out, external=True)
            out.unlink()
            out.symlink_to(self.secret)                  # the registered path now points at a secret
            got = boardlib.artifact_get(conn, tid, "out", include_content=True)
        self.assertTrue(got["stale"])
        self.assertNotIn("top-secret-key", str(got.get("content")))

    def test_the_cli_from_a_peer_cannot_pass_a_file_path(self):
        bb = _load_script("bridge_board_containment_cli", "bridge-board")
        env = {**_no_hop_env(), "AGENT_BRIDGE_AGENT": "claude", core.HOP_VAR: "1"}
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()):
            with contextlib.closing(boardlib.connect()) as conn:
                boardlib.topic_id(conn, "room:art", "user:tester")
            try:
                with mock.patch.object(sys, "argv", ["bridge-board", "artifact", "put", "room:art", "steal",
                                                     "--file", str(self.outside / "w.txt"), "--content", "x"]):
                    rc = bb.main()
            except SystemExit as e:
                rc = e.code
        self.assertNotEqual(rc, 0)
        self.assertFalse((self.outside / "w.txt").exists())


class PolicyDenyIsNotAFallback(OpenBotTestBase):
    def test_policy_deny_has_its_own_exit_code(self):
        self.assertEqual(core.POLICY_DENIED_RC, 9)
        self.assertNotEqual(core.POLICY_DENIED_RC, 4)

    def test_bridge_work_does_not_fall_back_after_a_policy_deny(self):
        bw = _load_script("bridge_work_policy", "bridge-work")
        self.assertNotIn(core.POLICY_DENIED_RC, bw.FALLBACK_RC)
        calls = []

        def fake_ask(peer, *a):
            calls.append(peer)
            return (core.POLICY_DENIED_RC, "policy denied: copilot not allowed", "") if peer == "copilot" \
                else (0, "done", "")

        with mock.patch.object(bw, "ask", fake_ask), contextlib.redirect_stderr(io.StringIO()):
            rc, _, _, used = bw.ask_with_fallback("copilot", "write", "/r", "p", 5, "c", "implement",
                                                  ["copilot", "claude"])
        self.assertEqual((rc, used, calls), (core.POLICY_DENIED_RC, "copilot", ["copilot"]))


class PolicyFailsClosed(OpenBotTestBase):
    def _write(self, data) -> None:
        self.policy_path.write_text(json.dumps(data), encoding="utf-8")

    def test_another_spelling_of_the_repo_path_still_matches_its_rule(self):
        self._write({"repos": {str(self.work): {"allow_peers": ["claude"]}}})
        upper = str(self.work.parent / self.work.name.upper())
        self.assertFalse(policy.evaluate("cursor", upper, "ask")[0])
        self.assertFalse(policy.evaluate("cursor", str(self.work).upper(), "ask")[0])

    def test_a_mistyped_field_denies_instead_of_being_ignored(self):
        for bad in ({"repos": {str(self.work): {"allow_peers": "claude"}}},
                    {"repos": {str(self.work): {"allow_fetch": "false"}}},
                    {"defaults": {"deny_modes": "write"}},
                    {"repos": ["not", "an", "object"]}):
            with self.subTest(bad=bad):
                self._write(bad)
                ok, why, _ = policy.evaluate("claude", str(self.work), "ask")
                self.assertFalse(ok)
                self.assertIn("invalid policy file", why)

    def test_a_policy_path_that_is_not_a_regular_file_denies(self):
        self.policy_path.mkdir()
        ok, why, _ = policy.evaluate("claude", str(self.work), "ask")
        self.assertFalse(ok)
        self.assertIn("not a regular file", why)


class TranscriptAppendWaitsForCompaction(OpenBotTestBase):
    def test_a_turn_is_not_appended_while_the_compaction_lock_is_held(self):
        import fcntl
        import threading
        from bridgelib import runner
        conv = runner.Conv("lock-append")
        conv.record("caller", "claude", "first turn")
        done = threading.Event()
        with open(conv.dir / ".compact.lock", "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)          # a compaction is rewriting the transcript
            t = threading.Thread(target=lambda: (conv.record("claude", "caller", "second turn"), done.set()))
            t.start()
            self.assertFalse(done.wait(0.5), "record() appended while the compaction held the lock")
        t.join(5)
        self.assertTrue(done.is_set())
        self.assertIn("second turn", conv.transcript.read_text())


class InboxHopCap(OpenBotTestBase):
    def test_a_caller_cannot_raise_max_hops_past_the_default(self):
        with contextlib.closing(boardlib.connect()) as conn:
            tid = boardlib.topic_id(conn, "room:hops", "user:tester")
            item = boardlib.inbox_enqueue(conn, tid, "claude@live:w1", "copilot@live:w2", "relay",
                                          hop_count=boardlib.DEFAULT_MAX_HOPS + 5, max_hops=10 ** 6)
        self.assertEqual(item["status"], "escalated")


class InboxRecoverSparesOnlineSessions(OpenBotTestBase):
    def test_recover_leaves_the_item_an_online_session_is_running_and_requeues_a_gone_ones(self):
        with contextlib.closing(boardlib.connect()) as conn:
            tid = boardlib.topic_id(conn, "room:inbox", "user:tester")
            mine = boardlib.inbox_enqueue(conn, tid, "claude@primary", "user:tester", "work for the primary")
            gone = boardlib.inbox_enqueue(conn, tid, "codex@primary", "user:tester", "work for a closed session")
            boardlib.heartbeat(conn, "claude@primary", "primary")        # the primary's MCP server is up
            boardlib.heartbeat(conn, "codex@primary", "primary")
            conn.execute("UPDATE agents SET last_seen=? WHERE name='codex@primary'",
                         (boardlib.now() - boardlib.ONLINE_S - 5,))      # ... and this one went away
            conn.commit()
            self.assertEqual(boardlib.inbox_claim_next(conn, "claude@primary")["id"], mine["id"])
            self.assertEqual(boardlib.inbox_claim_next(conn, "codex@primary")["id"], gone["id"])
            rec = boardlib.inbox_control(conn, "recover")
            self.assertEqual(rec["requeued"], [gone["id"]])
            status = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM inbox_queue")}
        self.assertEqual(status[mine["id"]], "running")
        self.assertEqual(status[gone["id"]], "queued")


if __name__ == "__main__":
    unittest.main()
