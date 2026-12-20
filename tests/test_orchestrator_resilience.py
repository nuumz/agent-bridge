"""Tests for orchestrator resilience upgrades:
  1. `bridge-panel`: single-vendor echo-chamber warning, uninstalled binary warning, `status.json` `vendors`/`single_vendor`,
     and secondary fallback to another allowed local peer when default `fallback_peer` is not in `-p`.
  2. `runner.text_call`: vendor fallback on `rc in (4, 7, 127)` ONLY within caller-allowed `fallback_peers`.
  3. `bridgelib.judge`: 1x malformed-JSON retry (`retried=True` in ledger) + quota failover to allowed fallback peer.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

os.environ["AGENT_BRIDGE_KEYCHAIN"] = "off"

BIN = Path(__file__).resolve().parents[1] / "bin"
FAKEBIN = Path(__file__).resolve().parent / "fakebin"
sys.path.insert(0, str(BIN))

from bridgelib import core, judge, ledger, runner  # noqa: E402


def _load(script: str, modname: str):
    loader = importlib.machinery.SourceFileLoader(modname, str(BIN / script))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class OrchestratorResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bridge-resilience-")
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.runs = self.state / "runs"
        self.quota = self.state / "quota"
        self.panels = self.state / "panel"
        self.ledger_path = self.state / "ledger.jsonl"
        self.work = self.root / "repo"
        self.work.mkdir(parents=True)
        (self.work / "app.py").write_text("x = 1\n", encoding="utf-8")

        self.bindir = self.root / "bin"
        self.bindir.mkdir()
        for name in ("claude", "copilot", "agy", "codex"):
            shutil.copy2(FAKEBIN / name, self.bindir / name)
        shutil.copy2(FAKEBIN / "_fakebin.py", self.bindir / "_fakebin.py")
        shutil.copytree(FAKEBIN / "fixtures", self.bindir / "fixtures")

        self._patches = [
            mock.patch.object(core, "STATE", self.state),
            mock.patch.object(core, "QUOTA_DIR", self.quota),
            mock.patch.object(runner, "RUNS", self.runs),
            mock.patch.object(ledger, "LEDGER", self.ledger_path),
            mock.patch.dict(os.environ, {
                "PATH": f"{self.bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                "HOME": str(self.root / "home"),
                "FAKEBIN_LOG": str(self.root / "argv.jsonl"),
                "AGENT_BRIDGE_KEYCHAIN": "off",
            }),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_text_call_falls_back_on_claude_quota_only_to_allowed_peers(self):
        # Regression: Claude's real weekly-limit wording ("You've hit your weekly limit · resets 5am") must match quota_hit
        self.assertIsNotNone(core.quota_hit("You've hit your weekly limit · resets 5am (Asia/Bangkok)"))
        core.quota_mark("claude", "Claude AI usage limit reached")
        # Without fallback_peers: fails closed with rc=7
        rc0, _t0, _l0, _c0 = runner.text_call("hello", "plan", 30)
        self.assertEqual(rc0, 7)

        # With allowed fallback peer `agy`: succeeds on agy
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"FAKEBIN_RESULT": "PLAN_FROM_AGY"}), redirect_stderr(err):
            rc1, text1, log1, _c1 = runner.text_call("hello", "plan", 30, fallback_peers=("agy",))
        self.assertEqual(rc1, 0, err.getvalue())
        self.assertIn("PLAN_FROM_AGY", text1)
        self.assertTrue(str(log1).endswith("-agy.plan.json"), str(log1))
        self.assertIn("fell back to agy", err.getvalue())

    def test_judge_retries_once_on_malformed_json_and_falls_back_on_quota(self):
        # 1. Malformed first reply → strict retry succeeds → allow + retried=True in ledger
        calls = {"n": 0}
        valid = json.dumps({"answers": {"W2": "no", "W3": "no", "W4": "no"}})

        def fake_text_call(prompt, tag, timeout, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return 0, "Looks safe to me!", self.runs / "j1.json", 0.0
            return 0, valid, self.runs / "j2.json", 0.0

        with mock.patch.object(runner, "text_call", side_effect=fake_text_call):
            dec = judge.run("Fix typo in README.md", "plan", {"plan": "p", "item": 2})
        self.assertTrue(dec.allow, dec.reason)
        self.assertEqual(calls["n"], 2)
        rows = [r for r in ledger.rows() if r.get("type") == "judge"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].get("retried"))

        # 2. Quota on claude → falls back to allowed `agy` and allows
        core.quota_mark("claude", "Claude AI usage limit reached")
        with mock.patch.dict(os.environ, {"FAKEBIN_RESULT": valid}):
            dec2 = judge.run("Fix retry.py", "plan", {"plan": "p", "item": 3}, fallback_peers=("agy",))
        self.assertTrue(dec2.allow, dec2.reason)
        self.assertTrue(str(dec2.log).endswith("-agy.judge.json"), str(dec2.log))

    def test_panel_warns_on_single_vendor_collapse_and_records_vendors_in_status(self):
        bp = _load("bridge-panel", "bridge_panel_resilience")
        roles_stub = {
            "leader": {"name": "leader", "peer": "claude", "summary": "leader", "prompt": "frame"},
            "design-critic": {"name": "design-critic", "peer": "copilot", "fallback_peer": "claude", "summary": "design", "prompt": "d"},
            "contract-checker": {"name": "contract-checker", "peer": "copilot", "fallback_peer": "claude", "summary": "contract", "prompt": "c"},
        }

        def fake_ask(peer, conv, prompt, o, *args, **kwargs):
            if conv.endswith("-leader"):
                return 0, json.dumps({"hypothesis": "h", "questions": [
                    {"role": "design-critic", "question": "q1"},
                    {"role": "contract-checker", "question": "q2"},
                ]})
            if peer == "copilot":
                return 127, "copilot not on PATH"
            return 0, "Finding at app.py:1 — ok."

        err = io.StringIO()
        with mock.patch.object(bp, "PANELS", self.panels), \
                mock.patch.object(bp, "load_roles", return_value=roles_stub), \
                mock.patch.object(bp, "ask", side_effect=fake_ask), \
                mock.patch.object(bp, "post"), \
                mock.patch.object(bp, "close_panel_topics"), \
                mock.patch.object(sys, "argv", [
                    "bridge-panel", "run", "p1", "-p", "claude,copilot",
                    "-r", "design-critic,contract-checker", "-d", str(self.work), "--no-cross", "Check app.py",
                ]), \
                redirect_stderr(err):
            rc = bp.main()
        self.assertEqual(rc, 0, err.getvalue())
        st = json.loads((self.panels / "p1" / "status.json").read_text())
        self.assertEqual(st["vendors"], ["claude"])
        self.assertTrue(st["single_vendor"])
        self.assertIn("fallbacks collapsed all 2 answering roles onto a single vendor (claude)", err.getvalue())

    def test_panel_prefers_cross_vendor_fallback_over_leader_when_allowed_and_installed(self):
        bp = _load("bridge-panel", "bridge_panel_cross_fb")
        roles_stub = {
            "leader": {"name": "leader", "peer": "claude", "summary": "leader", "prompt": "frame"},
            "as-built-realist": {"name": "as-built-realist", "peer": "claude", "summary": "as-built", "prompt": "a"},
            "design-critic": {"name": "design-critic", "peer": "copilot", "fallback_peer": "claude", "summary": "design", "prompt": "d"},
            "contract-checker": {"name": "contract-checker", "peer": "copilot", "fallback_peer": "claude", "summary": "contract", "prompt": "c"},
        }

        def fake_ask(peer, conv, prompt, o, *args, **kwargs):
            if conv.endswith("-leader"):
                return 0, json.dumps({"hypothesis": "h", "questions": [
                    {"role": "as-built-realist", "question": "q0"},
                    {"role": "design-critic", "question": "q1"},
                    {"role": "contract-checker", "question": "q2"},
                ]})
            if peer == "copilot":
                return 127, "copilot not on PATH"
            return 0, "Finding at app.py:1 — ok."

        err = io.StringIO()
        with mock.patch.object(bp, "PANELS", self.panels), \
                mock.patch.object(bp, "load_roles", return_value=roles_stub), \
                mock.patch.object(bp, "ask", side_effect=fake_ask), \
                mock.patch.object(bp, "post"), \
                mock.patch.object(bp, "close_panel_topics"), \
                mock.patch.object(sys, "argv", [
                    "bridge-panel", "run", "p2", "-p", "claude,copilot,agy",
                    "-r", "as-built-realist,design-critic,contract-checker",
                    "-d", str(self.work), "--no-cross", "Check app.py",
                ]), \
                redirect_stderr(err):
            rc = bp.main()
        self.assertEqual(rc, 0, err.getvalue())
        st = json.loads((self.panels / "p2" / "status.json").read_text())
        self.assertEqual(st["answered"], {
            "as-built-realist": "claude",
            "design-critic": "agy",
            "contract-checker": "agy",
        })
        self.assertEqual(st["vendors"], ["agy", "claude"])
        self.assertFalse(st["single_vendor"])

    def test_bridge_work_falls_back_from_claude_quota_to_allowed_agy(self):
        bw = _load("bridge-work", "bridge_work_resilience")
        calls = []

        def fake_ask(peer, *a):
            calls.append(peer)
            return (7, "weekly limit", "") if peer == "claude" else (0, "fixed", "")

        err = io.StringIO()
        with mock.patch.object(bw, "ask", side_effect=fake_ask), redirect_stderr(err):
            rc, ans, _, used = bw.ask_with_fallback("claude", "write", "/r", "p", 5, "c", "implement", ["claude", "agy"])
        self.assertEqual((rc, ans, used, calls), (0, "fixed", "agy", ["claude", "agy"]))
        self.assertIn("falling back to agy", err.getvalue())

        # Without another local peer in -p, never falls back
        calls.clear()
        with mock.patch.object(bw, "ask", side_effect=fake_ask), redirect_stderr(io.StringIO()):
            rc2, _, _, used2 = bw.ask_with_fallback("claude", "write", "/r", "p", 5, "c", "implement", ["claude"])
        self.assertEqual((rc2, used2, calls), (7, "claude", ["claude"]))

    def test_panel_forwards_role_allow_fetch_and_print_parsed_emits_continue_handle(self):
        bp = _load("bridge-panel", "bridge_panel_fetch")
        captured_argvs: list[list[str]] = []

        def fake_run_tool(argv, **kw):
            captured_argvs.append(list(argv))
            return mock.Mock(returncode=0, stdout="Verified vendor docs.\n[bridge] agent=agy session=s1\n", stderr="")

        o = mock.Mock(timeout=60, dir=str(self.work), kind_resolved="design-decision", max_budget=None,
                      scoped=False, allow_fetch=False)
        role = {"name": "web-researcher", "peer": "agy", "allow_fetch": "true"}
        with mock.patch.object(bp, "run_tool", side_effect=fake_run_tool):
            rc, txt = bp.ask("agy", "panel-p-web-researcher", "Check docs", o, role=role)
        self.assertEqual(rc, 0)
        self.assertEqual(txt, "Verified vendor docs.")
        self.assertIn("--allow-fetch", captured_argvs[0], "role allow_fetch: true must reach ask-agent")

        # And print_parsed on rc=0 emits `[bridge] continue:` on stderr so callers know how to keep collaborating
        from bridgelib.adapters import Parsed
        err = io.StringIO()
        out = io.StringIO()
        p = Parsed("Done round 1", "sess-abc", 10, 20, False, "")
        with mock.patch("sys.stdout", out), redirect_stderr(err):
            rc_p = runner.print_parsed(mock.Mock(name="agy_mock"), p, Path("/tmp/x.json"), None)
        self.assertEqual(rc_p, 0)
        self.assertIn("[bridge] continue:", err.getvalue())
        self.assertIn("--session sess-abc", err.getvalue())


if __name__ == "__main__":
    unittest.main()
