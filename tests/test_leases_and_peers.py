"""M2 tests: Local Peer Registry (`peers`) and Advisory Path Leases (`leases`, ROADMAP #10)
across boardlib, bridge-board MCP, bridge-live, and bridge-work."""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import boardlib
from test_board_protocol import USER, Board, _load

FAKEBIN = Path(__file__).resolve().parent / "fakebin"


class GlobOverlap(unittest.TestCase):
    def test_overlap_cases(self):
        self.assertTrue(boardlib.globs_overlap("src/a.py", "src/a.py"))
        self.assertTrue(boardlib.globs_overlap("src/auth/**", "src/auth/login.py"))
        self.assertTrue(boardlib.globs_overlap("src/auth", "src/auth/login.py"))
        self.assertTrue(boardlib.globs_overlap("src/auth/login.py", "src/auth"))
        self.assertTrue(boardlib.globs_overlap("src/auth/", "src/auth/deep/token.py"))
        self.assertTrue(boardlib.globs_overlap("src/**", "src/auth/*.py"))
        self.assertTrue(boardlib.globs_overlap("src/test_*.py", "src/*_auth.py"))
        self.assertTrue(boardlib.globs_overlap("**", "README.md"))

        self.assertFalse(boardlib.globs_overlap("src/auth/**", "src/billing/**"))
        self.assertFalse(boardlib.globs_overlap("src/auth", "src/auth2/login.py"))
        self.assertFalse(boardlib.globs_overlap("src/a.py", "src/b.py"))
        self.assertFalse(boardlib.globs_overlap("src/*.py", "src/*.md"))
        self.assertFalse(boardlib.globs_overlap("src/*.py", "src/*.py.bak"))
        self.assertFalse(boardlib.globs_overlap("src/auth/login.py", "tests/test_login.py"))
        if sys.platform == "darwin":
            self.assertTrue(boardlib.globs_overlap("Src/Auth/Login.py", "src/auth/login.py"))

    def test_invalid_globs_rejected(self):
        for bad in ("", "   ", "/abs/path.py", "~/home.py", "../secret.py", "src/../etc/passwd", "a\x00b"):
            with self.assertRaises(boardlib.BoardError, msg=f"expected refusal for {bad!r}"):
                boardlib.globs_overlap(bad, "src/a.py")


class PathLeases(Board):
    def setUp(self):
        super().setUp()
        self.repo = self.home / "repo"
        self.repo.mkdir()

    def test_acquire_conflict_is_atomic_and_never_force_broken(self):
        got = boardlib.lease_acquire(
            self.conn, str(self.repo), ["src/auth/**"], holder="claude@primary",
            ttl=300, exclusive=True, reason="refactor auth",
        )
        self.assertEqual(len(got), 1)
        lid = got[0]["id"]

        # Another holder requests two globs where the second conflicts: neither may be acquired
        with self.assertRaises(boardlib.BoardError) as ctx:
            boardlib.lease_acquire(
                self.conn, str(self.repo), ["src/unrelated.py", "src/auth/login.py"],
                holder="agy@live:p", ttl=300, exclusive=True,
            )
        self.assertIn("claude@primary", str(ctx.exception))
        self.assertEqual([l["path_glob"] for l in boardlib.lease_list(self.conn, str(self.repo))], ["src/auth/**"])

        # Another holder cannot release claude@primary's lease
        with self.assertRaises(boardlib.BoardError):
            boardlib.lease_release(self.conn, "agy@live:p", lease_id=lid)
        self.assertEqual(boardlib.lease_release(self.conn, "agy@live:p", repo=str(self.repo)), 0)
        self.assertEqual(len(boardlib.lease_list(self.conn, str(self.repo))), 1)

        # Owner can renew idempotently, then release
        renewed = boardlib.lease_acquire(
            self.conn, str(self.repo), ["src/auth/**"], holder="claude@primary", ttl=600, reason="still going",
        )
        self.assertEqual(renewed[0]["id"], lid)
        self.assertEqual(boardlib.lease_release(self.conn, "claude@primary", repo=str(self.repo)), 1)
        self.assertEqual(boardlib.lease_list(self.conn, str(self.repo)), [])

    def test_shared_vs_exclusive_semantics(self):
        boardlib.lease_acquire(self.conn, str(self.repo), ["docs/**"], holder="claude@primary", exclusive=False)
        # Second shared lease succeeds
        boardlib.lease_acquire(self.conn, str(self.repo), ["docs/api.md"], holder="agy@live:p", exclusive=False)
        self.assertEqual(len(boardlib.lease_list(self.conn, str(self.repo))), 2)
        # Exclusive conflicts with existing shared lease
        with self.assertRaises(boardlib.BoardError):
            boardlib.lease_acquire(self.conn, str(self.repo), ["docs/api.md"], holder="codex@live:c", exclusive=True)

    def test_expired_leases_are_swept_automatically(self):
        boardlib.lease_acquire(self.conn, str(self.repo), ["src/a.py"], holder="claude@primary", ttl=60)
        # Backdate expiration directly in DB
        with boardlib.tx(self.conn):
            self.conn.execute("UPDATE leases SET expires_at=?", (boardlib.now() - 5,))
        # New holder acquires cleanly because expired lease is swept
        got = boardlib.lease_acquire(self.conn, str(self.repo), ["src/a.py"], holder="agy@live:p", ttl=60)
        self.assertEqual(got[0]["holder"], "agy@live:p")

    def test_subdir_and_git_worktree_share_one_lease_namespace(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "t"], check=True)
        sub = self.repo / "src" / "auth"
        sub.mkdir(parents=True)
        (sub / "login.py").write_text("ok = True\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)

        wt = self.home / "wt-feature"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "feat", str(wt)], check=True)

        # Acquire from repo root
        boardlib.lease_acquire(self.conn, str(self.repo), ["src/auth"], holder="claude@primary")
        # Subdirectory collides!
        with self.assertRaises(boardlib.BoardError):
            boardlib.lease_acquire(self.conn, str(sub), ["login.py"], holder="agy@live:p")
        # Git worktree collides too!
        with self.assertRaises(boardlib.BoardError):
            boardlib.lease_acquire(self.conn, str(wt), ["src/auth/login.py"], holder="codex@live:c")

    def test_bridged_peer_cannot_lease_whole_repo_wildcard(self):
        for bad in ("*", "**", "**/*", "*/**", "**/**", "*/*/**"):
            with self.assertRaises(boardlib.BoardError, msg=f"expected refusal for {bad!r}"):
                boardlib.lease_acquire(self.conn, str(self.repo), [bad], holder="agy@hop", peer=True)


class PeerRegistry(Board):
    def test_register_filter_sweep_and_unregister(self):
        boardlib.peer_register(
            self.conn, "agy@live:a1", "agy", room="dev", role="reviewer",
            workdir=str(self.home), capabilities=["live", "acp", "ask"], status="ready", pid=os.getpid(),
        )
        boardlib.peer_register(
            self.conn, "claude@live:c1", "claude", room="dev", role="architect",
            workdir=str(self.home), capabilities=["live", "stream-json"], status="busy", pid=os.getpid(),
        )
        # Dead pid row should be swept automatically
        boardlib.peer_register(
            self.conn, "copilot@live:dead", "copilot", room="dev", role="member",
            workdir=str(self.home), capabilities=["live"], status="ready", pid=99999999,
        )
        all_dev = boardlib.peers_list(self.conn, room="dev")
        self.assertEqual([p["identity"] for p in all_dev], ["agy@live:a1", "claude@live:c1"])
        only_agy = boardlib.peers_list(self.conn, family="agy")
        self.assertEqual(len(only_agy), 1)
        self.assertEqual(only_agy[0]["capabilities"], ["acp", "ask", "live"])
        self.assertTrue(boardlib.peer_unregister(self.conn, "agy@live:a1"))
        self.assertEqual([p["identity"] for p in boardlib.peers_list(self.conn)], ["claude@live:c1"])


class MCPToolsIntegration(Board):
    def test_mcp_board_peers_and_board_lease(self):
        board = _load("bridge-board")
        repo = self.home / "repo"
        repo.mkdir()
        boardlib.peer_register(
            self.conn, "agy@live:rev", "agy", room="dev", role="reviewer",
            workdir=str(repo), capabilities=["live", "acp"], pid=os.getpid(),
        )
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_AGENT": "claude"}, clear=False):
            srv1 = board.Server()
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_IDENTITY": "agy@live:rev"}, clear=False):
            srv2 = board.Server()

        r_peers = srv1.call("board_peers", {"room": "dev"})
        self.assertFalse(r_peers["isError"])
        data = json.loads(r_peers["content"][0]["text"])
        self.assertEqual([p["identity"] for p in data["peers"]], ["agy@live:rev"])

        r_acq = srv1.call("board_lease", {"action": "acquire", "repo": str(repo), "paths": ["src/**"], "reason": "edit"})
        self.assertFalse(r_acq["isError"])

        r_chk = srv2.call("board_lease", {"action": "check", "repo": str(repo), "paths": ["src/main.py"]})
        self.assertFalse(r_chk["isError"])
        chk = json.loads(r_chk["content"][0]["text"])
        self.assertFalse(chk["ok"])
        self.assertEqual(chk["conflicts"][0]["holder"], "claude@primary")

        r_conf = srv2.call("board_lease", {"action": "acquire", "repo": str(repo), "paths": ["src/main.py"]})
        self.assertTrue(r_conf["isError"])
        self.assertIn("lease conflict", r_conf["content"][0]["text"])

        r_rel = srv1.call("board_lease", {"action": "release", "repo": str(repo)})
        self.assertFalse(r_rel["isError"])
        self.assertEqual(json.loads(r_rel["content"][0]["text"])["released"], 1)


class BridgeWorkLeaseGate(unittest.TestCase):
    def test_bridge_work_refuses_when_files_are_leased_by_another_holder(self):
        work = _load("bridge-work")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("x = 1\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            state_dir = root / "state"
            work_dir = state_dir / "work"
            board_db = state_dir / "board" / "board.db"
            conn = boardlib.connect(board_db)
            try:
                boardlib.lease_acquire(conn, str(repo), ["src/**"], holder="claude@primary", reason="busy")
            finally:
                conn.close()

            o = argparse.Namespace(
                name="task1", task="edit a", dir=str(repo), peers="claude", implementer=None, reviewer=None,
                base=None, fresh=False, files="src/a.py", verify="true", agreement=None, rounds=1,
                settle=False, timeout=60, skill="none", add_dir=[],
            )
            err = io.StringIO()
            with mock.patch.object(work, "WORK", work_dir), redirect_stderr(err):
                rc = work.run(o)
            self.assertEqual(rc, 3)
            self.assertIn("lease conflict", err.getvalue())
            self.assertIn("claude@primary", err.getvalue())
            self.assertFalse((repo / ".claude" / "worktrees" / "bridge-task1").exists())


class BridgeLivePeerRegistryHook(Board):
    def test_live_agy_registers_and_unregisters_in_peer_registry(self):
        live = _load("bridge-live")
        done = threading.Event()
        with (
            mock.patch.object(live, "LIVE", self.home / "live"),
            mock.patch.object(live.ADAPTERS["agy"], "resolve", return_value=str(FAKEBIN / "agy")),
            mock.patch.object(live.signal, "signal"),
            mock.patch.dict(os.environ, {"FAKEBIN_ACP": "answer"}),
        ):
            (self.home / "live" / "p").mkdir(parents=True)
            tid, _ = boardlib.open_topic(self.conn, "live:dev", USER, False)
            boardlib.member_add(self.conn, tid, live.identity("p", "agy"), "reviewer")
            o = argparse.Namespace(
                peer="p", room="dev", agent="agy", mode="ask", model="", add_dir=[],
                dir=str(self.home), role="reviewer", max_turns=5, budget=None,
                ask_user=False, idle=20, turn_timeout=30, extend=10,
            )
            live.save_state("p", {"status": "starting", "agent": "agy", "turns": 0, "cost": 0.0, "spent": 0.0, "room": "dev"})

            def _run():
                try:
                    live.broker(o, 0, 0, None, 0.0)
                finally:
                    done.set()

            threading.Thread(target=_run, daemon=True).start()
            deadline = time.time() + 10
            found = []
            while time.time() < deadline:
                found = boardlib.peers_list(self.conn, room="dev", family="agy")
                if found:
                    break
                time.sleep(0.1)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["identity"], "agy@live:p")
            self.assertIn("acp", found[0]["capabilities"])
            self.assertIn("live", found[0]["capabilities"])

            boardlib.post(self.conn, tid, USER, "[[STOP]]", "decision")
            self.assertTrue(done.wait(15))
            self.assertEqual(boardlib.peers_list(self.conn, room="dev", family="agy"), [])


if __name__ == "__main__":
    unittest.main()
