"""bridgelib.acp — the ACP client against the stub `copilot --acp` (tests/fakebin): a turn's text and usage arrive as one
`result` event, a permission request is rejected unless the caller asked to be asked (and `allow_always` is never
sent), a cancel ends the turn, and a loaded session's replayed history never reaches an answer."""

from __future__ import annotations

import os
import queue
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
from bridgelib import acp

FAKEBIN = ROOT / "tests" / "fakebin"


class AcpPeerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.peers: list[acp.AcpPeer] = []

    def tearDown(self):
        for p in self.peers:
            p.close()
            p.proc.wait(timeout=10)

    def peer(
        self, mode: str = "answer", ask: bool = False, **env
    ) -> tuple[acp.AcpPeer, queue.Queue]:
        events: queue.Queue = queue.Queue()
        child_env = {
            **os.environ,
            "PATH": f"{FAKEBIN}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.dir),
            "FAKEBIN_ACP": mode,
            **env,
        }
        p = acp.AcpPeer(
            ["copilot", "--acp"],
            str(self.dir),
            child_env,
            self.dir / "peer.jsonl",
            self.dir / "peer.err",
            events,
            ask=ask,
        )
        self.peers.append(p)
        return p, events

    def test_a_turn_is_one_result_with_the_answer_and_no_cli_noise(self):
        p, events = self.peer(FAKEBIN_RESULT="src/retry.py:12 never backs off")
        self.assertEqual(p.start(), "acp-session-1")
        p.prompt("why does it retry forever?")
        ev = events.get(timeout=10)
        self.assertEqual(
            ev,
            {
                "type": "result",
                "result": "src/retry.py:12 never backs off",
                "is_error": False,
                "stop": "end_turn",
                "usage": {"output_tokens": 7},
                "session_id": "acp-session-1",
            },
        )
        self.assertIn(
            "Warning: Run /login", (self.dir / "peer.jsonl").read_text()
        )  # kept in the log

    def test_a_permission_request_is_rejected_when_nobody_is_asked(self):
        p, events = self.peer("permission")
        p.start()
        p.prompt("run touch probe.txt")
        asked = events.get(timeout=10)
        self.assertEqual(
            (asked["type"], asked["title"], asked["command"], asked["answered"]),
            ("permission", "touch probe.txt", "touch probe.txt", "rejected"),
        )
        self.assertEqual(
            events.get(timeout=10)["result"], "the client chose reject_once"
        )

    def test_an_asked_permission_is_allowed_once_never_always(self):
        p, events = self.peer("permission", ask=True)
        p.start()
        p.prompt("run touch probe.txt")
        asked = events.get(timeout=10)
        self.assertIsNone(asked["answered"])
        self.assertTrue(p.answer_permission(asked["id"], allow=True))
        self.assertEqual(
            events.get(timeout=10)["result"], "the client chose allow_once"
        )
        self.assertFalse(
            p.answer_permission(asked["id"], allow=True)
        )  # answered once only

    def test_cancel_ends_the_turn_and_rejects_what_it_left_open(self):
        p, events = self.peer("permission", ask=True)
        p.start()
        p.prompt("run touch probe.txt")
        asked = events.get(timeout=10)
        p.cancel()
        ev = events.get(timeout=10)
        self.assertEqual((ev["type"], ev["stop"]), ("result", "cancelled"))
        self.assertFalse(
            p.answer_permission(asked["id"], allow=True)
        )  # a late click allows nothing
        slow, slow_events = self.peer("slow")
        slow.start()
        slow.prompt("think for a long time")
        with self.assertRaises(queue.Empty):
            slow_events.get(timeout=0.5)
        slow.cancel()
        self.assertEqual(slow_events.get(timeout=10)["stop"], "cancelled")

    def test_a_loaded_sessions_old_turns_never_reach_the_next_answer(self):
        p, events = self.peer(FAKEBIN_RESULT="fresh answer")
        self.assertEqual(p.start("earlier-session"), "earlier-session")
        p.prompt("and now?")
        ev = events.get(timeout=10)
        self.assertEqual(
            (ev["result"], ev["session_id"]), ("fresh answer", "earlier-session")
        )

    def test_a_peer_that_exits_is_an_error_at_start_and_none_on_the_queue(self):
        events: queue.Queue = queue.Queue()
        p = acp.AcpPeer(
            ["true"],
            str(self.dir),
            dict(os.environ),
            self.dir / "peer.jsonl",
            self.dir / "peer.err",
            events,
        )
        self.peers.append(p)
        with self.assertRaises(acp.AcpError):
            p.start(timeout=10)
        self.assertIsNone(events.get(timeout=10))


if __name__ == "__main__":
    unittest.main()
