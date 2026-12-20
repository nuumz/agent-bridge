"""Tests for Web Researcher (`agy --allow-fetch`), Specialist Routing (`bridge-plan route`),
and Session Continuity (`Conv` metadata + `find_matching_convs` + `ask-agent --conv-auto`)."""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
FAKEBIN = ROOT / "tests" / "fakebin"
sys.path.insert(0, str(BIN))
sys.path.insert(0, str(FAKEBIN))

import boardlib  # noqa: E402
from bridgelib import ledger, runner  # noqa: E402
from bridgelib.adapters import ADAPTERS  # noqa: E402


def _load(name: str):
    loader = importlib.machinery.SourceFileLoader(f"{name}_mod", str(BIN / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class AgyFetchOptIn(unittest.TestCase):
    def test_read_url_denied_by_default_and_allowed_only_with_allow_fetch(self):
        agy = ADAPTERS["agy"]
        default_opts = argparse.Namespace(mode="ask", model="", add_dir=[], deny=[], board=False,
                                          session="", cont=False, allow_fetch=False)
        s_def = agy._settings(default_opts)
        self.assertIn("read_url(*)", s_def["permissions"]["deny"])
        self.assertIn("execute_url(*)", s_def["permissions"]["deny"])

        fetch_opts = argparse.Namespace(mode="ask", model="", add_dir=[], deny=[], board=False,
                                        session="", cont=False, allow_fetch=True)
        s_fetch = agy._settings(fetch_opts)
        self.assertNotIn("read_url(*)", s_fetch["permissions"]["deny"])
        self.assertIn("read_url(*)", s_fetch["permissions"]["allow"])
        self.assertIn("execute_url(*)", s_fetch["permissions"]["deny"])
        self.assertIn("read_url_content", agy.preamble(fetch_opts))

        # Write mode never allows read_url(*) even if allow_fetch=True on Namespace
        write_opts = argparse.Namespace(mode="write", model="", add_dir=[], deny=[], board=False,
                                        session="", cont=False, allow_fetch=True, discard_ok=True)
        self.assertIn("read_url(*)", agy._settings(write_opts)["permissions"]["deny"])


class SpecialistRoutingAndContinuity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.work = self.root / "repo"
        self.other = self.root / "other_repo"
        self.work.mkdir()
        self.other.mkdir()
        state = self.root / "state"
        self.patches = [
            mock.patch.object(runner, "CONV_DIR", state / "conv"),
            mock.patch.object(runner, "RUNS", state / "runs"),
            mock.patch.object(ledger, "LEDGER", state / "ledger.jsonl"),
            mock.patch.object(boardlib, "BOARD_DIR", state / "board"),
            mock.patch.object(boardlib, "DB_PATH", state / "board" / "board.db"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_web_research_routes_to_agy_with_specialist_model_and_fetch(self):
        plan = _load("bridge-plan")
        with mock.patch.object(ADAPTERS["agy"], "resolve", return_value="/usr/local/bin/agy"):
            res = plan.route_plan("research latest A2A protocol specification", str(self.work))
        self.assertEqual(res["rc"], 0)
        self.assertEqual(res["playbook"], "web-research")
        sp = res["specialist"]
        self.assertEqual(sp["peer"], "agy")
        self.assertEqual(sp["role"], "web-researcher")
        self.assertEqual(sp["model"], "gemini-4-neon-high")
        self.assertTrue(sp["allow_fetch"])
        self.assertIn("--role web-researcher", res["command"])
        self.assertIn("-M gemini-4-neon-high", res["command"])
        self.assertIn("--allow-fetch", res["command"])

    def test_off_specialty_codex_warning_on_web_research(self):
        plan = _load("bridge-plan")
        with mock.patch.object(ADAPTERS["codex"], "resolve", return_value="/usr/local/bin/codex"):
            res = plan.route_plan("research A2A specs", str(self.work), kind="web-research", peers="codex")
        self.assertTrue(any("offline" in w for w in res["warnings"]), res["warnings"])

    def test_conv_continuity_matches_same_dir_and_skips_unrelated_repo(self):
        c1 = runner.Conv("a2a-spec-research")
        c1.record(
            "caller", "agy", "Check A2A spec",
            session="agy-sess-111", peer="agy",
            meta={"dir": str(self.work), "kind": "web-research", "role": "web-researcher",
                  "model": "gemini-4-neon-high", "last_prompt": "Check A2A protocol SSE streaming"},
        )
        c2 = runner.Conv("unrelated-thread")
        c2.record(
            "caller", "agy", "Check A2A spec in another repo",
            session="agy-sess-999", peer="agy",
            meta={"dir": str(self.other), "kind": "web-research", "role": "web-researcher",
                  "last_prompt": "Check A2A protocol SSE streaming"},
        )
        matches = runner.find_matching_convs(
            str(self.work), kind="web-research", peer="agy", role="web-researcher",
            query="follow up on A2A streaming",
        )
        self.assertEqual([m["conv"] for m in matches], ["a2a-spec-research"])
        self.assertTrue(matches[0]["same_dir"])

        plan = _load("bridge-plan")
        with mock.patch.object(ADAPTERS["agy"], "resolve", return_value="/usr/local/bin/agy"):
            res = plan.route_plan("research A2A streaming details", str(self.work))
        self.assertIn("--conv a2a-spec-research", res["command"])

    def test_ask_agent_conv_auto_and_role_dry_run_via_cli(self):
        # Record a prior matching conversation under fake HOME
        home_state = self.root / "home_for_cli" / ".agent-bridge" / "state"
        conv_dir = home_state / "conv" / "research-a2a"
        conv_dir.mkdir(parents=True)
        (conv_dir / "state.json").write_text(json.dumps({
            "name": "research-a2a",
            "dir": str(self.work),
            "kind": "web-research",
            "role": "web-researcher",
            "model": "gemini-4-neon-high",
            "sessions": {"agy": "agy-prev-777"},
            "turns": 1,
            "updated": int(time.time()),
            "last_prompt": "research A2A streaming",
        }))
        env = {**os.environ, "HOME": str(self.root / "home_for_cli"),
               "PATH": f"{FAKEBIN}:{os.environ.get('PATH', '')}"}
        p = subprocess.run(
            [str(BIN / "ask-agent"), "agy", "-d", str(self.work), "--role", "web-researcher",
             "--allow-fetch", "--kind", "web-research", "--conv-auto", "--no-board", "--dry-run",
             "follow up on A2A streaming"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data["conv"], "research-a2a")
        self.assertEqual(data["session"], "agy-prev-777")
        self.assertEqual(data["model"], "gemini-4-neon-high")
        self.assertTrue(data["allow_fetch"])
        self.assertIn("--resume", data["argv"])
        self.assertIn("agy-prev-777", data["argv"])

        # the same thread two hours later is past the resume window: --conv-auto starts a new one, no session
        state = json.loads((conv_dir / "state.json").read_text())
        (conv_dir / "state.json").write_text(json.dumps({**state, "updated": int(time.time()) - 2 * 3600}))
        p = subprocess.run(
            [str(BIN / "ask-agent"), "agy", "-d", str(self.work), "--role", "web-researcher",
             "--kind", "web-research", "--conv-auto", "--no-board", "--dry-run", "follow up on A2A streaming"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertNotEqual(data["conv"], "research-a2a")
        self.assertIsNone(data["session"])
        self.assertIn("starting new thread", p.stderr)

    def test_a_new_task_opens_a_fresh_session_unless_its_thread_is_inside_the_resume_window(self):
        c = runner.Conv("a2a-spec-research")
        c.record("caller", "agy", "Check A2A spec", session="agy-sess-111", peer="agy",
                 meta={"dir": str(self.work), "kind": "web-research", "role": "web-researcher",
                       "last_prompt": "Check A2A protocol SSE streaming"})
        plan = _load("bridge-plan")
        with mock.patch.object(ADAPTERS["agy"], "resolve", return_value="/usr/local/bin/agy"):
            fresh = plan.route_plan("research A2A streaming details", str(self.work))["command"]
            c.state["updated"] = int(time.time()) - 2 * 3600
            c.state_path.write_text(json.dumps(c.state))
            stale = plan.route_plan("research A2A streaming details", str(self.work))["command"]
        self.assertIn("--conv a2a-spec-research", fresh)
        self.assertNotIn("--conv", stale)            # neither the old thread nor --conv-auto: a fresh session

        # a newer thread inside the window is continued even when the old one scores higher
        newer = runner.Conv("a2a-followup")
        newer.record("caller", "agy", "one more", session="agy-sess-222", peer="agy",
                     meta={"dir": str(self.work), "last_prompt": "unrelated words"})
        with mock.patch.object(ADAPTERS["agy"], "resolve", return_value="/usr/local/bin/agy"):
            res = plan.route_plan("research A2A streaming details", str(self.work))
        self.assertEqual(res["continuity"]["matching_convs"][0]["conv"], "a2a-spec-research")
        self.assertIn("--conv a2a-followup", res["command"])


class DirectSpecialistFallback(unittest.TestCase):
    def setUp(self):
        self.plan = _load("bridge-plan")

    def _all_installed(self):
        for name in ("claude", "agy", "copilot", "codex"):
            p = mock.patch.object(ADAPTERS[name], "resolve", return_value=f"/usr/local/bin/{name}")
            p.start()
            self.addCleanup(p.stop)

    def test_fallback_never_adds_a_peer_the_playbook_did_not_name(self):
        self._all_installed()
        sp = self.plan._pick_direct_specialist({"peers": "claude"}, None, blocked=lambda p: p == "claude")
        self.assertEqual(sp["peer"], "claude")
        self.assertIn("unavailable", sp["reason"])

    def test_fallback_uses_the_playbooks_alt_peers(self):
        self._all_installed()
        sp = self.plan._pick_direct_specialist({"peers": "agy", "alt_peers": "claude"}, None,
                                               blocked=lambda p: p == "agy")
        self.assertEqual(sp["peer"], "claude")
        self.assertIn("fallback from agy", sp["reason"])


class WebResearchTrigger(unittest.TestCase):
    def test_search_for_a_bug_is_not_web_research(self):
        hits = dict(ledger.classify("search for the bug in parser.py and fix it"))
        self.assertNotIn("web-research", hits)

    def test_search_the_web_is_web_research(self):
        hits = ledger.classify("search the web for the A2A release notes")
        self.assertEqual(hits[0][0], "web-research")


if __name__ == "__main__":
    unittest.main()
