"""End-to-end tests for opt-in `bridge-a2a serve --acp` (`AcpEngine`) driving `copilot --acp` over A2A 0.3.0:
HS256 Signed Agent Cards, live SSE `message/stream` + `tasks/resubscribe` + `tasks/cancel`, warm multi-turn
session reuse and `session/load` recovery after idle reap, client-scoped sub-contexts, L1 citation verification,
real token/usage propagation through `ask-agent a2a` and `RemotePeer`, `bridge-watch` chunk rendering, and safety rails."""
from __future__ import annotations

import importlib.machinery
import importlib.util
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

os.environ["AGENT_BRIDGE_KEYCHAIN"] = "off"

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
FAKEBIN = ROOT / "tests" / "fakebin"
sys.path.insert(0, str(BIN))

import boardlib
from bridgelib import a2a, core, ledger, policy, runner


def _load_script(name: str):
    path = BIN / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class A2AAcpServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.home = root / "home"
        self.work = root / "work"
        self.extra = root / "extra"
        self.home.mkdir()
        self.work.mkdir()
        self.extra.mkdir()

        state = self.home / ".agent-bridge" / "state"
        a2a_dir = state / "a2a"
        self.fakebin_log = root / "fakebin.jsonl"
        self.acp_log = root / "acp.jsonl"

        self.base_env = {
            "HOME": str(self.home),
            "USER": "tester",
            "PATH": f"{FAKEBIN}{os.pathsep}/usr/local/bin:/usr/bin:/bin",
            "AGENT_BRIDGE_KEYCHAIN": "off",
            "FAKEBIN_LOG": str(self.fakebin_log),
            "FAKEBIN_ACP_LOG": str(self.acp_log),
        }
        self.patches = [
            mock.patch.object(boardlib, "BOARD_DIR", state / "board"),
            mock.patch.object(boardlib, "DB_PATH", state / "board" / "board.db"),
            mock.patch.object(ledger, "LEDGER", state / "ledger.jsonl"),
            mock.patch.object(a2a, "A2A_DIR", a2a_dir),
            mock.patch.object(a2a, "CLIENTS", a2a_dir / "clients.json"),
            mock.patch.object(a2a, "SERVER_STATE", a2a_dir / "server.json"),
            mock.patch.object(a2a, "LAST_CONTEXT", a2a_dir / "last-context.json"),
            mock.patch.object(a2a, "CARD_PINS", a2a_dir / "card-pins.json"),
            mock.patch.object(a2a, "REMOTES", a2a_dir / "remotes.json"),
            mock.patch.object(a2a, "PAIRINGS", a2a_dir / "pairings.json"),
            mock.patch.object(a2a, "REMOTE_CERTS", a2a_dir / "remote-certs"),
            mock.patch.object(core, "QUOTA_DIR", state / "quota"),
            mock.patch.object(policy, "POLICY_PATH", self.home / ".agent-bridge" / "policy.json"),
            mock.patch.object(runner, "RUNS", state / "runs"),
            mock.patch.object(runner, "CONV_DIR", state / "convs"),
            mock.patch.dict(os.environ, self.base_env, clear=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        for var in list(os.environ):
            if var.startswith("AGENT_BRIDGE_") and var != "AGENT_BRIDGE_KEYCHAIN":
                os.environ.pop(var)
            if var.startswith("FAKEBIN_") and var not in ("FAKEBIN_LOG", "FAKEBIN_ACP_LOG"):
                os.environ.pop(var)

        self.alice = a2a.add_client("alice")
        self.bob = a2a.add_client("bob")
        self.engine = a2a.AcpEngine(
            str(self.work),
            ["copilot"],
            allow_write=False,
            add_dirs=[str(self.extra)],
            idle_ttl=900,
            max_sessions=4,
            max_concurrent=2,
            turn_timeout=30,
        )
        self.addCleanup(self.engine.close)
        self.cfg = a2a.Config(
            "test-acp-bridge",
            "",
            ["copilot"],
            str(self.work),
            a2a.load_clients(),
            allow_write=False,
            max_block=10,
            card_key="card-secret-1",
            acp_engine=self.engine,
            add_dirs=[str(self.extra)],
        )
        self.srv = a2a.make_server(self.cfg, "127.0.0.1", 0, quiet=True)
        self.addCleanup(self.srv.server_close)
        self.url = self.cfg.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.conn = boardlib.connect()
        self.addCleanup(self.conn.close)

    def client(self, token: str | None = None) -> a2a.Client:
        return a2a.Client(self.url, self.alice if token is None else token, timeout=15)

    def _make_cited_file(self) -> None:
        src = self.work / "src" / "retry.py"
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text("\n".join(f"# line {i}" for i in range(1, 45)) + "\n", encoding="utf-8")

    def _read_jsonl(self, path: Path) -> list[dict]:
        if not path.is_file():
            return []
        return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_card_advertises_streaming_and_hs256_signature_verifies(self):
        card = a2a.Client(self.url, None, timeout=10).card()
        self.assertTrue(card["capabilities"]["streaming"])
        self.assertIn("fingerprint", card)
        self.assertEqual(card["signatures"][0]["alg"], "HS256")
        fp = a2a.verify_card(card, url=self.url, card_key="card-secret-1", pin_tofu=True)
        self.assertEqual(fp, card["fingerprint"])
        with self.assertRaises(a2a.CardTrustError):
            a2a.verify_card(card, url=self.url, card_key="wrong-secret")

    def test_sse_stream_l1_vs_l0_ask_agent_usage_and_watch_chunk(self):
        self._make_cited_file()
        chunks: list[str] = []
        tasks: list[dict] = []
        for kind, payload in self.client().stream_send("check retry", time.time() + 15, to="copilot"):
            if kind == "chunk":
                chunks.append(payload)
            elif kind == "task":
                tasks.append(payload)
        self.assertTrue(chunks, "expected live SSE chunks")
        final = tasks[-1]
        self.assertEqual(final["status"]["state"], "completed")
        self.assertEqual(final["metadata"]["level"], "checked")
        usage = final["metadata"]["usage"]
        self.assertEqual(
            (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"], usage["acp_session"]),
            (100, 7, 107, "acp-session-1"),
        )
        self.assertEqual("".join(chunks), a2a.text_of(final))

        # L0 (claimed) when answer has no verifiable file:line citations (new context so new process sees FAKEBIN_RESULT)
        with mock.patch.dict(os.environ, {"FAKEBIN_RESULT": "Looks fine overall."}):
            tasks_l0 = [p for k, p in self.client().stream_send("summarize", time.time() + 15, to="copilot",
                                                                context="l0-thread")
                        if k == "task"]
        self.assertEqual(tasks_l0[-1]["status"]["state"], "completed")
        self.assertEqual(tasks_l0[-1]["metadata"]["level"], "claimed")
        self.assertEqual(tasks_l0[-1]["metadata"]["board"]["status"], "unverified")

        # End-to-end via `ask-agent a2a`: real token usage + ledger transport row
        cli_home = Path(self.tmp.name).resolve() / "cli-home"
        cli_home.mkdir()
        sub_env = {
            "HOME": str(cli_home),
            "USER": "tester",
            "PATH": f"{BIN}{os.pathsep}/usr/local/bin:/usr/bin:/bin",
            "AGENT_BRIDGE_KEYCHAIN": "off",
            "AGENT_BRIDGE_A2A_URL": self.url,
            "AGENT_BRIDGE_A2A_TOKEN": self.alice,
            "AGENT_BRIDGE_A2A_TO": "copilot",
            "AGENT_BRIDGE_A2A_CARD_KEY": "card-secret-1",
        }
        proc = subprocess.run(
            [str(BIN / "ask-agent"), "a2a", "-d", str(self.work), "check retry"],
            env=sub_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("src/retry.py:12", proc.stdout)
        self.assertIn("in:100/out:7", proc.stdout)

        rows = self._read_jsonl(ledger.LEDGER)
        acp_rows = [r for r in rows if r.get("transport") == "a2a-acp"]
        self.assertTrue(acp_rows)
        self.assertEqual((acp_rows[-1]["input_tokens"], acp_rows[-1]["output_tokens"]), (100, 7))

        # bridge-watch renders live chunk events as text
        watch = _load_script("bridge-watch")
        self.assertEqual(
            watch.render("a2a", {"type": "chunk", "text": "hello live stream"}),
            ("text", "hello live stream"),
        )

    def test_warm_session_reuse_subcontext_isolation_and_idle_reap_load(self):
        # Two turns on `design-1` reuse one warm copilot --acp process and send preamble once
        t1 = [p for k, p in self.client().stream_send("turn one", time.time() + 15, to="copilot", context="design-1")
              if k == "task"][-1]
        self.assertEqual(t1["contextId"], "a2a:alice:design-1")
        t2 = [p for k, p in self.client().stream_send("turn two", time.time() + 15, to="copilot", context="design-1")
              if k == "task"][-1]
        self.assertEqual(t2["contextId"], "a2a:alice:design-1")

        spawns = self._read_jsonl(self.fakebin_log)
        self.assertEqual(len(spawns), 1, f"expected 1 warm process, got {len(spawns)}")
        rpcs = self._read_jsonl(self.acp_log)
        self.assertEqual(sum(1 for r in rpcs if r["method"] == "session/new"), 1)
        prompts = [r["params"]["prompt"][0]["text"] for r in rpcs if r["method"] == "session/prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertIn("Bridge workspace bootstrap", prompts[0])
        self.assertNotIn("Bridge workspace bootstrap", prompts[1])

        # Separate sub-context gets its own warm session
        t3 = [p for k, p in self.client().stream_send("other thread", time.time() + 15, to="copilot", context="design-2")
              if k == "task"][-1]
        self.assertEqual(t3["contextId"], "a2a:alice:design-2")
        self.assertEqual(len(self._read_jsonl(self.fakebin_log)), 2)

        # Cross-client contextId is refused
        with self.assertRaises(a2a.A2AError) as cm:
            self.client().send("hijack", to="copilot", context="a2a:bob:design-1")
        self.assertEqual(cm.exception.code, a2a.INVALID_PARAMS)

        # Idle reap closes the warm process; next turn on design-1 spawns a fresh process and calls session/load
        self.engine.idle_ttl = 0
        reaped = self.engine.reap_idle()
        self.assertGreaterEqual(reaped, 1)
        self.engine.idle_ttl = 900
        t4 = [p for k, p in self.client().stream_send("turn three", time.time() + 15, to="copilot", context="design-1")
              if k == "task"][-1]
        self.assertEqual(t4["status"]["state"], "completed")
        self.assertEqual(len(self._read_jsonl(self.fakebin_log)), 3)
        loads = [r for r in self._read_jsonl(self.acp_log) if r["method"] == "session/load"]
        self.assertEqual(len(loads), 1)
        self.assertEqual(loads[0]["params"]["sessionId"], "acp-session-1")

    def test_resubscribe_and_cancel_and_cross_client_isolation(self):
        # Completed task replay via tasks/resubscribe
        done_task = [p for k, p in self.client().stream_send("hi", time.time() + 15, to="copilot")
                     if k == "task"][-1]
        tid = done_task["id"]
        replayed = list(self.client().resubscribe(tid, time.time() + 10))
        self.assertTrue(any(k == "chunk" for k, _ in replayed))
        self.assertEqual([p for k, p in replayed if k == "task"][-1]["status"]["state"], "completed")

        # Bob cannot resubscribe to Alice's task
        with self.assertRaises(a2a.A2AError) as cm:
            list(self.client(self.bob).resubscribe(tid, time.time() + 10))
        self.assertEqual(cm.exception.code, a2a.TASK_NOT_FOUND)

        # Live cancel against slow ACP peer triggers session/cancel and reaches canceled
        before_prompts = sum(1 for r in self._read_jsonl(self.acp_log) if r["method"] == "session/prompt")
        with mock.patch.dict(os.environ, {"FAKEBIN_ACP": "slow"}):
            slow_task = self.client().send("take forever", to="copilot", context="slow-1")
            slow_tid = slow_task["id"]
            # Wait for AcpEngine to spawn and prompt the slow peer
            end = time.time() + 5
            while time.time() < end:
                if sum(1 for r in self._read_jsonl(self.acp_log) if r["method"] == "session/prompt") > before_prompts:
                    break
                time.sleep(0.05)
            cancelled = self.client().cancel(slow_tid)
            self.assertEqual(cancelled["status"]["state"], "canceled")
            end = time.time() + 5
            while time.time() < end:
                if any(r["method"] == "session/cancel" for r in self._read_jsonl(self.acp_log)):
                    break
                time.sleep(0.05)
            self.assertTrue(any(r["method"] == "session/cancel" for r in self._read_jsonl(self.acp_log)))

    def test_safety_rails_quota_askback_and_remote_peer(self):
        # Shell permission is auto-rejected (ask=False)
        with mock.patch.dict(os.environ, {"FAKEBIN_ACP": "permission"}):
            res = [p for k, p in self.client().stream_send("run shell", time.time() + 15, to="copilot", context="p1")
                   if k == "task"][-1]
        self.assertEqual(a2a.text_of(res), "the client chose reject_once")

        # Read inside --add-dir is allowed once
        extra_file = self.extra / "notes.md"
        extra_file.write_text("hello\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {
            "FAKEBIN_ACP": "permission",
            "FAKEBIN_ACP_KIND": "read",
            "FAKEBIN_ACP_PATH": str(extra_file),
        }):
            res_read = [p for k, p in self.client().stream_send("read note", time.time() + 15, to="copilot", context="p2")
                        if k == "task"][-1]
        self.assertEqual(a2a.text_of(res_read), "the client chose allow_once")

        # mode=write refused when allow_write=False
        with self.assertRaises(a2a.A2AError) as cm:
            self.client().send("edit file", to="copilot", mode="write")
        self.assertEqual(cm.exception.code, a2a.INVALID_PARAMS)

        # [[ASK]] closes board task as `asked` (A2A state=failed, metadata.board.status=asked)
        with mock.patch.dict(os.environ, {"FAKEBIN_RESULT": "Need target branch.\n[[ASK]] Which branch?"}):
            asked = [p for k, p in self.client().stream_send("deploy?", time.time() + 15, to="copilot", context="p3")
                     if k == "task"][-1]
        self.assertEqual(asked["status"]["state"], "failed")
        self.assertEqual(asked["metadata"]["board"]["status"], "asked")
        self.assertIn("Which branch?", a2a.text_of(asked))

        # RemotePeer completes 2 turns against AcpEngine and receives real output_tokens
        rp_events: queue.Queue = queue.Queue()
        rp = a2a.RemotePeer(
            self.url,
            self.alice,
            Path(self.tmp.name) / "remote.jsonl",
            rp_events,
            to="copilot",
            card_key="card-secret-1",
            turn_timeout=20,
        )
        self.addCleanup(rp.close)
        rp.start()
        rp.prompt("first live turn")
        ev1 = rp_events.get(timeout=15)
        self.assertEqual((ev1["type"], ev1["is_error"], ev1["usage"]["output_tokens"]), ("result", False, 7))
        self.assertEqual(ev1["session_id"], "a2a:alice")
        rp.prompt("second live turn")
        ev2 = rp_events.get(timeout=15)
        self.assertEqual((ev2["type"], ev2["is_error"], ev2["usage"]["output_tokens"]), ("result", False, 7))
        self.assertEqual(ev2["session_id"], "a2a:alice")

        # Quota error marks copilot quota and subsequent admission=True returns BUSY (-32010)
        with mock.patch.dict(os.environ, {"FAKEBIN_ACP_ERROR": "You have hit your usage limit"}):
            q_res = [p for k, p in self.client().stream_send("quota hit", time.time() + 15, to="copilot", context="p4")
                     if k == "task"][-1]
        self.assertEqual(q_res["status"]["state"], "failed")
        with self.assertRaises(a2a.A2AError) as cm_busy:
            self.client().send("after quota", to="copilot", admission={"repo": None})
        self.assertEqual(cm_busy.exception.code, a2a.BUSY)


if __name__ == "__main__":
    unittest.main()
