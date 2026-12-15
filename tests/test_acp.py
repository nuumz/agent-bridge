"""bridgelib.acp — the ACP client against the stub `copilot --acp` (tests/fakebin): a turn's text and usage arrive as one
`result` event, a permission request is rejected unless the caller asked to be asked (and `allow_always` is never
sent), a cancel ends the turn, and a loaded session's replayed history never reaches an answer."""

from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
from bridgelib import acp
from bridgelib.adapters import ADAPTERS
from bridgelib.core import GIT_DISCARD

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
                "error": None,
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

    def test_a_read_inside_the_workspace_is_allowed_once_without_asking(self):
        # agy 1.5.22 asks before reading .git/HEAD; refusing it left a live peer's first turn empty (2026-12-04)
        (self.dir / ".git").mkdir()
        (self.dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        p, events = self.peer("permission", FAKEBIN_ACP_KIND="read", FAKEBIN_ACP_PATH=str(self.dir / ".git" / "HEAD"))
        p.start()
        p.prompt("what branch is this?")
        asked = events.get(timeout=10)
        self.assertEqual((asked["kind"], asked["answered"]), ("read", "read"))
        self.assertEqual(events.get(timeout=10)["result"], "the client chose allow_once")

    def test_a_read_outside_the_workspace_or_through_a_link_out_is_still_refused(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        secret = Path(outside.name) / "id_rsa"
        secret.write_text("key\n")
        (self.dir / "link").symlink_to(secret)
        for path in (str(secret), str(self.dir / "link"), "../" + Path(outside.name).name + "/id_rsa"):
            with self.subTest(path=path):
                p, events = self.peer("permission", FAKEBIN_ACP_KIND="read", FAKEBIN_ACP_PATH=path)
                p.start()
                p.prompt("read it")
                asked = events.get(timeout=10)
                self.assertEqual(asked["answered"], "rejected")
                self.assertEqual(events.get(timeout=10)["result"], "the client chose reject_once")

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

    def test_an_error_keeps_the_partial_text_and_the_error_apart(self):
        p, events = self.peer(
            FAKEBIN_RESULT="half an answer", FAKEBIN_ACP_ERROR="model overloaded"
        )
        p.start()
        p.prompt("go")
        ev = events.get(timeout=10)
        self.assertEqual(
            (ev["result"], ev["error"], ev["is_error"]),
            ("half an answer", "model overloaded", True),
        )

    def test_a_raw_input_that_is_not_an_object_is_refused_and_the_reader_lives(self):
        p, events = self.peer("permission", FAKEBIN_ACP_RAW="text")
        p.start()
        p.prompt("run it")
        asked = events.get(timeout=10)
        self.assertEqual(
            (asked["type"], asked["command"], asked["answered"]),
            ("permission", "", "rejected"),
        )
        self.assertEqual(
            events.get(timeout=10)["result"], "the client chose reject_once"
        )

    def test_a_shape_the_reader_cannot_read_is_a_protocol_error_not_an_exit(self):
        p, events = self.peer("garbled")
        p.start()
        p.prompt("go")
        ev = events.get(timeout=10)
        self.assertEqual(ev["type"], "protocol_error")
        self.assertIn("AttributeError", ev["error"])
        self.assertIsNone(p.proc.poll())  # the process is still alive

    def test_any_exception_that_ends_the_reader_is_said_not_taken_for_an_exit(self):
        p, events = self.peer(
            "permission", FAKEBIN_ACP_OPTIONS="bare"
        )  # the refusal has no optionId to pick
        p.start()
        p.prompt("run it")
        ev = events.get(timeout=10)
        self.assertEqual(ev["type"], "protocol_error")
        self.assertIn("KeyError", ev["error"])
        self.assertIsNone(p.proc.poll())

    def test_cancel_takes_open_requests_before_the_notification_is_written(self):
        p, events = self.peer("permission", ask=True)
        p.start()
        p.prompt("run touch probe.txt")
        events.get(timeout=10)
        open_at_cancel, write = [], p._write

        def spy(
            msg: dict,
        ) -> (
            None
        ):  # what the reader could still answer when the cancel reaches the peer
            if msg.get("method") == "session/cancel":
                open_at_cancel.append(dict(p._asked))
            write(msg)

        p._write = spy
        p.cancel()
        self.assertEqual(open_at_cancel, [{}])
        self.assertEqual(events.get(timeout=10)["stop"], "cancelled")

    def test_a_request_arriving_while_a_cancel_is_pending_is_answered_cancelled(self):
        p, events = self.peer("cancel-asks", ask=True)
        p.start()
        p.prompt("think for a long time")
        p.cancel()
        asked = events.get(timeout=10)
        self.assertEqual(
            (asked["type"], asked["id"], asked["answered"]),
            ("permission", None, "cancelled"),
        )
        ev = events.get(timeout=10)
        self.assertEqual(
            (ev["result"], ev["stop"]), ("the client chose cancelled", "cancelled")
        )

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

    def test_read_roots_allow_add_dir_and_instructions_but_refuse_symlink_escape(self):
        extra = tempfile.TemporaryDirectory()
        self.addCleanup(extra.cleanup)
        instr = tempfile.TemporaryDirectory()
        self.addCleanup(instr.cleanup)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)

        extra_file = Path(extra.name) / "spec.md"
        extra_file.write_text("spec\n")
        instr_file = Path(instr.name) / "rules.instructions.md"
        instr_file.write_text("rules\n")
        secret = Path(outside.name) / "secret.txt"
        secret.write_text("secret\n")
        escape_link = Path(extra.name) / "escape"
        escape_link.symlink_to(secret)

        for target, expect_answered, expect_choice in (
            (extra_file, "read", "allow_once"),
            (instr_file, "read", "allow_once"),
            (escape_link, "rejected", "reject_once"),
        ):
            with self.subTest(target=str(target)):
                events: queue.Queue = queue.Queue()
                child_env = {
                    **os.environ,
                    "PATH": f"{FAKEBIN}{os.pathsep}{os.environ['PATH']}",
                    "HOME": str(self.dir),
                    "FAKEBIN_ACP": "permission",
                    "FAKEBIN_ACP_KIND": "read",
                    "FAKEBIN_ACP_PATH": str(target),
                }
                p = acp.AcpPeer(
                    ["copilot", "--acp"],
                    str(self.dir),
                    child_env,
                    self.dir / "peer.jsonl",
                    self.dir / "peer.err",
                    events,
                    ask=False,
                    read_roots=[extra.name, instr.name],
                )
                self.peers.append(p)
                p.start()
                p.prompt("read it")
                asked = events.get(timeout=10)
                self.assertEqual((asked["kind"], asked["answered"]), ("read", expect_answered))
                self.assertEqual(events.get(timeout=10)["result"], f"the client chose {expect_choice}")

    def test_on_chunk_and_last_usage_and_effort_and_mcp_servers(self):
        rpc_log = self.dir / "rpc.jsonl"
        chunks: list[str] = []
        events: queue.Queue = queue.Queue()
        child_env = {
            **os.environ,
            "PATH": f"{FAKEBIN}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.dir),
            "FAKEBIN_ACP": "answer",
            "FAKEBIN_RESULT": "src/retry.py:12 never backs off",
            "FAKEBIN_ACP_LOG": str(rpc_log),
        }
        p = acp.AcpPeer(
            ["copilot", "--acp"],
            str(self.dir),
            child_env,
            self.dir / "peer.jsonl",
            self.dir / "peer.err",
            events,
            on_chunk=chunks.append,
        )
        self.peers.append(p)
        sid = p.start(model="gpt-6.1-sol", effort="high", mcp_servers=[{"name": "bridge"}])
        self.assertEqual(sid, "acp-session-1")
        self.assertEqual(p.agent_info.get("name"), "Copilot")
        self.assertTrue(p.agent_capabilities.get("loadSession"))
        p.prompt("check retry")
        ev = events.get(timeout=10)
        self.assertEqual(ev["result"], "src/retry.py:12 never backs off")
        self.assertEqual("".join(chunks), "src/retry.py:12 never backs off")
        self.assertFalse(any(c.startswith(acp.NOISE_PREFIX) for c in chunks))
        self.assertEqual(
            p.last_usage,
            {"input_tokens": 100, "output_tokens": 7, "total_tokens": 107, "tool_calls": 0},
        )
        logged = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines()]
        by_method = {row["method"]: row["params"] for row in logged}
        self.assertEqual(by_method["session/new"]["mcpServers"], [{"name": "bridge"}])
        self.assertEqual(by_method["session/set_model"]["modelId"], "gpt-6.1-sol")
        self.assertEqual(
            by_method["session/set_config_option"],
            {"sessionId": "acp-session-1", "configId": "reasoningEffort", "value": "high"},
        )

    def test_build_acp_launch_copilot_strips_json_and_maps_deep_effort_and_discards(self):
        extra = tempfile.TemporaryDirectory()
        self.addCleanup(extra.cleanup)
        opts = argparse.Namespace(
            mode="ask",
            model="",
            add_dir=[extra.name],
            deny=[],
            board=False,
            worktree=None,
            dir=str(self.dir),
            discard_ok=False,
            depth="deep",
        )
        env = {
            "PATH": f"{FAKEBIN}{os.pathsep}{os.environ['PATH']}",
            "AGENT_BRIDGE_COPILOT_DEEP": "gpt-6.1-sol:high",
        }
        with mock.patch.dict(os.environ, env):
            argv, read_roots, enforced_mode, model, effort = acp.build_acp_launch(
                "copilot", ADAPTERS["copilot"], opts
            )
        self.assertEqual(argv[1], "--acp")
        self.assertNotIn("--output-format", argv)
        self.assertIn("--reasoning-effort=high", argv)
        self.assertIn("--model=gpt-6.1-sol", argv)
        self.assertIsNone(enforced_mode)
        self.assertEqual((model, effort), ("gpt-6.1-sol", "high"))
        self.assertIn(str(self.dir), read_roots)
        self.assertIn(extra.name, read_roots)
        for cmd in GIT_DISCARD:
            self.assertIn(f"--deny-tool=shell({cmd})", argv)


if __name__ == "__main__":
    unittest.main()
