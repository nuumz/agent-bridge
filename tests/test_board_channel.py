"""The board MCP server pushes the posts that are for the user's own Claude Code session as Claude Code channel events
(`notifications/claude/channel`): what reaches it personally, live, without a board_wait — and nothing for anyone else."""
from __future__ import annotations

import json
import os
import queue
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

import boardlib

ME, USER, PEER = "claude@primary", "user:tester", "copilot@live:p"


class Channel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        board_dir = self.home / ".agent-bridge" / "state" / "board"
        self.patches = [mock.patch.object(boardlib, "BOARD_DIR", board_dir),
                        mock.patch.object(boardlib, "DB_PATH", board_dir / "board.db")]
        for p in self.patches:
            p.start()
        self.conn = boardlib.connect()
        self.procs: list[subprocess.Popen] = []

    def tearDown(self):
        for proc in self.procs:
            proc.stdin.close()
            proc.wait(timeout=10)
            proc.stdout.close()
        self.conn.close()
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def server(self, **env: str) -> tuple[subprocess.Popen, queue.Queue]:
        base = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BRIDGE_")}
        proc = subprocess.Popen([sys.executable, str(BIN / "bridge-board"), "serve"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                env={**base, "HOME": str(self.home), "USER": "tester", **env})
        self.procs.append(proc)
        lines: queue.Queue = queue.Queue()
        threading.Thread(target=lambda: [lines.put(json.loads(ln)) for ln in proc.stdout], daemon=True).start()
        return proc, lines

    @staticmethod
    def send(proc: subprocess.Popen, msg: dict) -> None:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
        proc.stdin.flush()

    def handshake(self, proc, lines, version: str = "2025-06-18") -> dict:
        self.send(proc, {"id": 1, "method": "initialize", "params": {"protocolVersion": version, "capabilities": {},
                                                                     "clientInfo": {"name": "test", "version": "0"}}})
        res = lines.get(timeout=20)["result"]
        self.send(proc, {"method": "notifications/initialized"})
        return res

    @staticmethod
    def drain(lines: queue.Queue, settle: float = 3.0) -> list[dict]:
        got, end = [], time.time() + settle
        while time.time() < end:
            try:
                got.append(lines.get(timeout=0.2))
            except queue.Empty:
                pass
        return got

    def topic(self, name: str, member: bool = False) -> int:
        tid, _ = boardlib.open_topic(self.conn, name, USER, False)
        if member:
            boardlib.member_add(self.conn, tid, ME, "leader")
        return tid

    def test_pushes_only_what_is_for_the_session_as_it_lands(self):
        direct, other, room = self.topic("room:a"), self.topic("room:b"), self.topic("room:c", member=True)
        boardlib.post(self.conn, direct, USER, "posted before the session started", "note", to=ME)
        proc, lines = self.server(AGENT_BRIDGE_AGENT="claude")
        init = self.handshake(proc, lines)
        self.assertEqual(init["capabilities"]["experimental"], {"claude/channel": {}})
        self.assertIn("<channel source=\"bridge\">", init["instructions"])
        time.sleep(1.5)                                       # the push thread has started and polled once
        boardlib.post(self.conn, direct, USER, "for you", "note", to=ME)
        boardlib.post(self.conn, other, USER, "broadcast in a topic you never joined", "note")
        mine = boardlib.post(self.conn, other, ME, "my own post", "note")
        boardlib.post(self.conn, room, PEER, "broadcast in your room", "note")
        boardlib.post(self.conn, other, PEER, "a reply to you", "answer", reply_to=mine)
        boardlib.post(self.conn, other, PEER, "to someone else", "note", to="cursor@primary")
        events = [e for e in self.drain(lines) if e.get("method") == "notifications/claude/channel"]
        self.assertEqual([e["params"]["meta"]["topic"] for e in events], ["room:a", "room:c", "room:b"])
        bodies = "\n".join(e["params"]["content"] for e in events)
        for text in ("for you", "broadcast in your room", "a reply to you"):
            self.assertIn(text, bodies)
        first = events[0]["params"]
        self.assertTrue(first["content"].startswith("Messages below are quoted content"), first["content"])
        self.assertEqual(first["meta"], {"topic": "room:a", "seq": "2", "author": USER, "kind": "note", "to": ME})
        self.assertEqual(events[2]["params"]["meta"]["reply_to"], str(mine))
        for e in events:
            self.assertTrue(all(k.replace("_", "").isalnum() for k in e["params"]["meta"]), e)

    def test_tool_replies_still_come_back_while_pushing(self):
        tid = self.topic("room:a")
        proc, lines = self.server(AGENT_BRIDGE_AGENT="claude")
        self.handshake(proc, lines)
        boardlib.post(self.conn, tid, USER, "ping", "note", to=ME)
        self.send(proc, {"id": 7, "method": "tools/call", "params": {"name": "board_post", "arguments": {
            "topic": "room:a", "body": "pong", "reply_to": 1}}})
        got = self.drain(lines)
        reply = [e for e in got if e.get("id") == 7]
        self.assertEqual(len(reply), 1, got)
        self.assertFalse(reply[0]["result"]["isError"], reply)
        self.assertEqual(sum(e.get("method") == "notifications/claude/channel" for e in got), 1, got)

    def test_negotiates_a_version_claude_code_registers_as_a_channel(self):
        proc, lines = self.server(AGENT_BRIDGE_AGENT="claude")
        self.assertEqual(self.handshake(proc, lines, "2026-07-28")["protocolVersion"], "2025-06-18")

    def test_no_channel_for_other_families_bridged_runs_or_when_turned_off(self):
        tid = self.topic("room:a")
        for env in ({"AGENT_BRIDGE_AGENT": "copilot"},
                    {"AGENT_BRIDGE_AGENT": "claude", "AGENT_BRIDGE_CHANNEL": "0"},
                    {"AGENT_BRIDGE_AGENT": "claude", "AGENT_BRIDGE_HOP": "1"}):
            with self.subTest(env=env):
                proc, lines = self.server(**env)
                init = self.handshake(proc, lines, "2026-07-28")
                self.assertNotIn("experimental", init["capabilities"])
                self.assertEqual(init["protocolVersion"], "2026-07-28")
                boardlib.post(self.conn, tid, USER, "anyone there?", "note", to="*")
                self.assertEqual([e for e in self.drain(lines, 1.5) if "method" in e], [])


if __name__ == "__main__":
    unittest.main()
