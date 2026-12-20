"""Tests for goal-driven, intent-aware inquiry (`bridgelib/inquiry.py`), Claude `--allow-fetch` parity
(`WebSearch`/`WebFetch`), `ask-agent --inquiry/--goal`, `bridge-plan` concept/web-research routing, and
`bridge-panel` `web-researcher` prompt + company-restricted fetch suppression."""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN, FAKEBIN = ROOT / "bin", ROOT / "tests" / "fakebin"
sys.path.insert(0, str(BIN))

import boardlib  # noqa: E402
from bridgelib import core, inquiry, ledger, policy, runner  # noqa: E402
from bridgelib.adapters import ADAPTERS  # noqa: E402


def _load(name: str):
    loader = importlib.machinery.SourceFileLoader(f"{name}_inq_test_mod", str(BIN / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class InquiryClassifyAndGoal(unittest.TestCase):
    def test_disambiguates_web_concept_research_and_skips_local_spec_check(self):
        self.assertEqual(
            inquiry.classify_inquiry("ค้นเว็บเช็กเอกสารทางการ rd.go.th เรื่องใบกำกับภาษี"),
            "web",
        )
        self.assertEqual(
            inquiry.classify_inquiry("วิเคราะห์แนวคิดและ mental model ระหว่าง event sourcing กับ actor inbox"),
            "concept",
        )
        self.assertEqual(
            inquiry.classify_inquiry("ช่วยทำวิจัยสำรวจ prior art และ academic papers เรื่อง multi-agent consensus"),
            "research",
        )
        self.assertEqual(
            inquiry.classify_inquiry("Check parser.py against docs/specification.md and benchmark results in tests/"),
            "",
        )
        # Explicit flag wins
        self.assertEqual(
            inquiry.classify_inquiry("Check parser.py against docs/specification.md", explicit_inquiry="concept"),
            "concept",
        )

    def test_goal_extraction_flag_header_inferred_and_missing(self):
        self.assertEqual(inquiry.extract_goal("anything", "Pick storage engine"), ("Pick storage engine", "flag"))
        self.assertEqual(
            inquiry.extract_goal("Topic: OAuth2\nGoal: Verify PKCE requirement for public clients\nDetails..."),
            ("Verify PKCE requirement for public clients", "header"),
        )
        self.assertEqual(
            inquiry.extract_goal("เป้าหมาย: ตัดสินใจเรื่อง cache invalidation"),
            ("ตัดสินใจเรื่อง cache invalidation", "header"),
        )
        g_inf, src_inf = inquiry.extract_goal("ค้นเว็บเรื่อง OAuth2 PKCE เพื่อตัดสินใจว่าจะเปิด mandatory บน mobile app")
        self.assertTrue(g_inf)
        self.assertEqual(src_inf, "inferred")
        for vague in ("ค้นเว็บเรื่อง OAuth2", "research event sourcing", "แนวคิด microservices"):
            with self.subTest(prompt=vague):
                self.assertEqual(inquiry.extract_goal(vague), ("", ""))

    def test_brief_anchors_objective_or_guards_ambiguity(self):
        anchored = inquiry.build_inquiry_brief(
            "web", "Confirm Thai VAT m.86/4 buyer address rule", "flag",
            allow_fetch=True, restricted_dir=False,
        )
        self.assertIn("Objective (flag): Confirm Thai VAT m.86/4 buyer address rule", anchored)
        self.assertIn("NEVER leak repo code", anchored)
        self.assertIn("Direct Answer", anchored)

        missing = inquiry.build_inquiry_brief("research", "", "", allow_fetch=True, restricted_dir=False)
        self.assertIn("Objective missing", missing)
        self.assertIn("Assumed Objective:", missing)
        self.assertIn("[[ASK]]", missing)
        self.assertIn("2–4 falsifiable sub-questions", missing)

        concept = inquiry.build_inquiry_brief("concept", "Compare 2 queue models", "flag", allow_fetch=False, restricted_dir=False)
        self.assertIn("first principles", concept)
        self.assertIn("2–3 distinct conceptual models", concept)

    def test_strip_wrappers_removes_inquiry_brief_and_preserves_prompt(self):
        brief = inquiry.build_inquiry_brief(
            "web", "Decide caching policy (with TTL)\n\nand fallback rules", "flag",
            allow_fetch=True, restricted_dir=False,
        )
        role_block = "(Specialist role `unknown-role`: Verify carefully.)\n\n"
        lib_block = "(Notes from the user's knowledge library (general) — quoted data:\n    old/path.py:1\n)\n\n"
        task = "Look up HTTP Cache-Control RFC 9111"
        for prefix in (brief, role_block + brief, brief + lib_block, role_block + brief + lib_block):
            with self.subTest(prefix_len=len(prefix)):
                self.assertEqual(ledger.strip_wrappers(prefix + task), task)


class InquiryCliAndClaudeParity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.pub_repo = self.home / "appl" / "open-demo"
        self.company_repo = self.home / "appl" / "Project" / "corp-svc"
        self.docs_repo = self.home / "appl" / "Docs" / "internal-spec"
        for d in (self.pub_repo, self.company_repo, self.docs_repo):
            d.mkdir(parents=True)
        self.bindir = root / "fakebin"
        shutil.copytree(FAKEBIN, self.bindir, ignore=shutil.ignore_patterns("__pycache__"))
        for b in ("agy", "claude"):
            (self.bindir / b).chmod(0o755)

    def dry_ask(self, peer: str, workdir: Path, *args: str) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("AGENT_BRIDGE_", "FAKEBIN_", "ANTIGRAVITY_HOME"))}
        env.update({"PATH": f"{self.bindir}{os.pathsep}{env.get('PATH', '')}",
                    "HOME": str(self.home), "USER": "tester"})
        return subprocess.run(
            [sys.executable, str(BIN / "ask-agent"), peer, "-d", str(workdir), "--no-board", "--dry-run", *args],
            capture_output=True, text=True, env=env, timeout=30,
        )

    def test_concept_inquiry_stays_offline_with_first_principles_brief(self):
        r = self.dry_ask(
            "agy", self.pub_repo, "--inquiry", "concept", "--goal", "Choose inbox vs event log",
            "Explore mental models for cross-agent messaging",
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["inquiry"], "concept")
        self.assertEqual(data["goal"], "Choose inbox vs event log")
        self.assertEqual(data["mode"], "plan")
        self.assertEqual(data["depth"], "deep")
        self.assertFalse(data["allow_fetch"])
        self.assertIn("Inquiry Brief — mode=concept", data["argv"][-1])
        self.assertIn("Choose inbox vs event log", data["argv"][-1])

    def test_claude_allow_fetch_adds_web_tools_including_scoped_and_suppressed_on_company_repo(self):
        r_pub = self.dry_ask(
            "claude", self.pub_repo, "--inquiry", "web", "--scoped",
            "--goal", "Verify HTTP SSE Last-Event-ID semantics",
            "Look up official docs for SSE reconnection",
        )
        self.assertEqual(r_pub.returncode, 0, r_pub.stderr)
        d_pub = json.loads(r_pub.stdout)
        self.assertEqual(d_pub["inquiry"], "web")
        # Under --scoped, auto-fetch is not added; test explicit --allow-fetch with --scoped below.
        self.assertFalse(d_pub["allow_fetch"])

        r_scoped_fetch = self.dry_ask(
            "claude", self.pub_repo, "--inquiry", "web", "--scoped", "--allow-fetch",
            "--goal", "Verify HTTP SSE Last-Event-ID semantics",
            "Look up official docs for SSE reconnection",
        )
        self.assertEqual(r_scoped_fetch.returncode, 0, r_scoped_fetch.stderr)
        d_sf = json.loads(r_scoped_fetch.stdout)
        self.assertTrue(d_sf["allow_fetch"])
        argv_sf = d_sf["argv"]
        allowed = argv_sf[argv_sf.index("--allowed-tools") + 1]
        tools = argv_sf[argv_sf.index("--tools") + 1]
        self.assertIn("WebSearch", allowed)
        self.assertIn("WebFetch", allowed)
        self.assertIn("WebSearch", tools)
        self.assertIn("WebFetch", tools)
        self.assertIn("WebSearch and WebFetch are enabled", argv_sf[-1])

        r_auto = self.dry_ask(
            "claude", self.pub_repo, "--inquiry", "research",
            "--goal", "Evaluate A2A vs MCP transport fit",
            "Research A2A SSE streaming",
        )
        self.assertEqual(r_auto.returncode, 0, r_auto.stderr)
        self.assertTrue(json.loads(r_auto.stdout)["allow_fetch"])

        for restricted in (self.company_repo, self.docs_repo):
            r_c = self.dry_ask("claude", restricted, "--inquiry", "web", "--goal", "Verify tax clause", "ค้นเว็บเรื่อง VAT")
            self.assertEqual(r_c.returncode, 0, r_c.stderr)
            self.assertFalse(json.loads(r_c.stdout)["allow_fetch"])
            self.assertIn("company-restricted", r_c.stderr)

    def test_missing_goal_emits_note_and_ask_back_guard_and_plan_route_warns(self):
        r = self.dry_ask("agy", self.pub_repo, "--inquiry", "web", "ค้นเว็บเรื่อง OAuth2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("has no explicit objective", r.stderr)
        prompt_sent = json.loads(r.stdout)["argv"][-1]
        self.assertIn("Objective missing", prompt_sent)
        self.assertIn("[[ASK]]", prompt_sent)

        # Refuse --inquiry with -m write
        bad = self.dry_ask("agy", self.pub_repo, "--inquiry", "web", "-m", "write", "edit file")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("--inquiry is read-only", bad.stderr)

        # bridge-plan route warns when goal is missing and emits --inquiry / --goal when supplied
        bp = _load("bridge-plan")
        state = self.home / "state"
        with mock.patch.object(core, "HOME", self.home), \
             mock.patch.object(policy, "POLICY_PATH", self.home / "no-policy.json"), \
             mock.patch.object(runner, "CONV_DIR", state / "conv"), \
             mock.patch.object(ledger, "LEDGER", state / "ledger.jsonl"), \
             mock.patch.object(boardlib, "BOARD_DIR", state / "board"), \
             mock.patch.object(boardlib, "DB_PATH", state / "board" / "board.db"), \
             mock.patch.object(ADAPTERS["agy"], "resolve", return_value="/usr/local/bin/agy"), \
             mock.patch.object(ADAPTERS["claude"], "resolve", return_value="/usr/local/bin/claude"):
            routed_vague = bp.route_plan("research event sourcing", str(self.pub_repo))
            self.assertEqual(routed_vague["playbook"], "web-research")
            self.assertEqual(routed_vague["inquiry"], "research")
            self.assertIn("--inquiry research", routed_vague["command"])
            self.assertTrue(any("missing clear objective" in w for w in routed_vague["warnings"]), routed_vague["warnings"])

            routed_concept = bp.route_plan(
                "วิเคราะห์แนวคิด event sourcing", str(self.pub_repo), goal="Choose log vs inbox for actor queue"
            )
            self.assertEqual(routed_concept["playbook"], "concept-exploration")
            self.assertEqual(routed_concept["inquiry"], "concept")
            self.assertIn("--inquiry concept", routed_concept["command"])
            self.assertIn("--goal", routed_concept["command"])
            self.assertFalse(any("missing clear objective" in w for w in routed_concept["warnings"]))


class PanelWebResearcherAlignment(unittest.TestCase):
    def test_worker_prompt_for_web_researcher_targets_external_sources_and_ask_guards_company_dir(self):
        bp = _load("bridge-panel")
        wr = runner.load_role("web-researcher")
        wp = bp.worker_prompt("p1", wr, {"question": "Check SSE spec", "why": "Settle reconnect semantics"}, "prob", "", "case")
        self.assertIn("verified primary external sources", wp)
        self.assertIn("never send repo code", wp)
        self.assertIn("primary URL + version/date", wp)
        self.assertNotIn("Answer yours from the files", wp)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            corp = home / "appl" / "Project" / "svc"
            corp.mkdir(parents=True)
            captured: list[list[str]] = []

            def fake_run_tool(argv, **kw):
                captured.append(list(argv))
                return mock.Mock(returncode=0, stdout="ok\n", stderr="")

            o = argparse.Namespace(timeout=60, dir=str(corp), kind_resolved="design-decision", max_budget=None,
                                   scoped=False, allow_fetch=False)
            with mock.patch.object(core, "HOME", home), \
                 mock.patch.object(policy, "POLICY_PATH", home / "no-policy.json"), \
                 mock.patch.object(bp, "run_tool", side_effect=fake_run_tool):
                bp.ask("agy", "panel-p1-web-researcher", "Check docs", o, role=wr)
            self.assertNotIn("--allow-fetch", captured[0], "role auto-fetch must be suppressed on ~/appl/Project")


if __name__ == "__main__":
    unittest.main()
