"""Tests for progressive-disclosure guide engine (`bridgelib/guide.py`), MCP `board_guide`, CLI `bridge-plan guide`,
web-research company-repo suppression in `bridge-plan`, and `bridge-sync` `SHARED-RULES.md` symlink."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
sys.path.insert(0, str(BIN))

import boardlib  # noqa: E402
from bridgelib import core, guide, ledger, policy, runner  # noqa: E402
from bridgelib.adapters import ADAPTERS  # noqa: E402


def _load(name: str):
    loader = importlib.machinery.SourceFileLoader(f"{name}_guide_test_mod", str(BIN / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class GuideTopicsAndSlices(unittest.TestCase):
    def test_all_topics_compact_and_reflect_live_roles_and_playbooks(self):
        for topic in guide.TOPIC_BUILDERS:
            with self.subTest(topic=topic):
                text = guide.query(topic=topic)
                self.assertIsInstance(text, str)
                self.assertTrue(text.strip())
                self.assertLess(
                    len(text.encode("utf-8")), 4800,
                    f"topic {topic!r} exceeded 4800 bytes ({len(text.encode('utf-8'))} B)",
                )
        panel_text = guide.query(topic="panel")
        for p in sorted((ROOT / "roles").glob("*.md")):
            self.assertIn(f"`{p.stem}`", panel_text)
        plan_text = guide.query(topic="plan")
        for p in sorted((ROOT / "playbooks").glob("*.md")):
            self.assertIn(f"`{p.stem}`", plan_text)
        # Alias works
        self.assertEqual(guide.query(topic="agy"), guide.query(topic="modes"))

    def test_section_slices_and_search_return_exact_shared_rules_ranges(self):
        s23 = guide.query(section="2.3")
        self.assertTrue(s23.startswith("SHARED-RULES.md L"), s23[:80])
        self.assertIn("### 2.3 Exit codes & resume handles", s23)
        self.assertIn("Exit codes:", s23)

        s92 = guide.query(section="9.2")
        self.assertIn("### 9.2 Specialist roles", s92)
        self.assertIn("`web-researcher`", s92)

        hits = guide.query(search="owner_targets")
        self.assertIn("Matches for `owner_targets`", hits)
        self.assertIn("section=\"2.7\"", hits)

        missing = guide.query(section="99.9")
        self.assertIn("not found", missing)
        self.assertIn("Available sections:", missing)


class GuideTaskRouting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.pub_repo = self.home / "open-repo"
        self.company_repo = self.home / "appl" / "Project" / "corp-svc"
        self.pub_repo.mkdir(parents=True)
        self.company_repo.mkdir(parents=True)
        state = self.home / "state"
        self.patches = [
            mock.patch.object(core, "HOME", self.home),
            mock.patch.object(policy, "POLICY_PATH", self.home / "no-policy.json"),
            mock.patch.object(runner, "CONV_DIR", state / "conv"),
            mock.patch.object(ledger, "LEDGER", state / "ledger.jsonl"),
            mock.patch.object(boardlib, "BOARD_DIR", state / "board"),
            mock.patch.object(boardlib, "DB_PATH", state / "board" / "board.db"),
            mock.patch.object(ADAPTERS["agy"], "resolve", return_value="/usr/local/bin/agy"),
            mock.patch.object(ADAPTERS["claude"], "resolve", return_value="/usr/local/bin/claude"),
            mock.patch.object(ADAPTERS["copilot"], "resolve", return_value="/usr/local/bin/copilot"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_routes_web_research_panel_work_and_company_suppression(self):
        web = guide.query(task="research latest A2A protocol specification", workdir=str(self.pub_repo))
        self.assertIn("`agy`", web)
        self.assertIn("mode=`plan`", web)
        self.assertIn("allow_fetch=`True`", web)
        self.assertIn("gemini-4-neon-high", web)
        self.assertIn("--allow-fetch", web)

        corp = guide.query(task="research latest Spring Boot release notes", workdir=str(self.company_repo))
        self.assertIn("allow_fetch=`False`", corp)
        self.assertIn("company-restricted", corp)
        self.assertNotIn("--allow-fetch", corp.split("**Command:**")[1].splitlines()[0])

        panel = guide.query(task="decide between option A and option B for database sharding", workdir=str(self.pub_repo))
        self.assertIn("bridge-panel run", panel)
        self.assertIn("bridge-wait panel", panel)

        work = guide.query(task="implement retry backoff in client.py", workdir=str(self.pub_repo))
        self.assertIn("bridge-work run", work)
        self.assertIn("bridge-wait work", work)


class GuideMcpCliAndSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.state = self.home / "state"
        self.patches = [
            mock.patch.object(boardlib, "BOARD_DIR", self.state / "board"),
            mock.patch.object(boardlib, "DB_PATH", self.state / "board" / "board.db"),
            mock.patch.object(runner, "CONV_DIR", self.state / "conv"),
            mock.patch.object(ledger, "LEDGER", self.state / "ledger.jsonl"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_mcp_board_guide_exposed_and_callable(self):
        bb = _load("bridge-board")
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_AGENT": "claude", "AGENT_BRIDGE_CHANNEL": "0"}):
            srv = bb.Server()
            self.addCleanup(srv.conn.close)
            tools = srv.handle({"method": "tools/list", "id": 1})["tools"]
            self.assertIn("board_guide", {t["name"] for t in tools})
            init = srv.handle({"method": "initialize", "id": 0, "params": {}})
            self.assertIn("board_guide", init["instructions"])

            r_modes = srv.call("board_guide", {"topic": "modes"})
            self.assertFalse(r_modes["isError"])
            self.assertIn("ask-agy --research", r_modes["content"][0]["text"])

            r_task = srv.call("board_guide", {"task": "research A2A SSE streaming", "dir": str(self.home)})
            self.assertFalse(r_task["isError"])
            self.assertIn("Live Task Routing", r_task["content"][0]["text"])

    def test_cli_bridge_plan_guide_works_and_does_not_fall_into_plan_subcommand(self):
        env = {**os.environ, "HOME": str(self.home)}
        r1 = subprocess.run([sys.executable, str(BIN / "bridge-plan"), "guide", "modes"],
                            env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("agy", r1.stdout)
        self.assertIn("ask-agy --research", r1.stdout)

        r2 = subprocess.run([sys.executable, str(BIN / "bridge-plan"), "guide",
                             "--task", "research A2A", "-d", str(self.home), "--json"],
                            env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        data = json.loads(r2.stdout)
        self.assertIn("route", data)
        self.assertEqual(data["route"]["playbook"], "web-research")

    def test_sync_protocol_link_creates_updates_and_preserves_user_file(self):
        bs = _load("bridge-sync")
        bs.QUIET = True
        dest_root = self.home / ".agent-bridge"
        src = ROOT / "SHARED-RULES.md"
        bs.sync_protocol_link(dest_root=dest_root, src_file=src)
        link = dest_root / "SHARED-RULES.md"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), src.resolve())

        # Replace with stale symlink -> updated
        stale = self.home / "stale.md"
        stale.write_text("old")
        link.unlink()
        link.symlink_to(stale)
        bs.sync_protocol_link(dest_root=dest_root, src_file=src)
        self.assertEqual(link.resolve(), src.resolve())

        # Replace with regular user file -> left untouched
        link.unlink()
        link.write_text("user owned")
        bs.sync_protocol_link(dest_root=dest_root, src_file=src)
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_text(), "user owned")


if __name__ == "__main__":
    unittest.main()
