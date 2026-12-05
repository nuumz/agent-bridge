"""Tests for OpenBot (`openbot.run` / `nightly-labs/openbot`) + Multi-Agent Research (MAST, Magentic-One, RouteLLM)
architectural upgrades across `agent-bridge`:
  1. Teammate Manifests v2 + Chief-of-Staff Tiered Router (Tier 0/1/2) + Budget Pre-flight (`bridge-plan`)
  2. Per-Repo Action/Egress Policy Engine & Provider Fingerprinting (`bridgelib/policy.py` + `runner.py`)
  3. Anti-Sycophancy (`--stance`, vendor-blind cross-exam, evidence-gated `[[AGREE]]`, loop witness)
  4. Crash-Safe Actor FIFO Inbox (`queue` vs `steer`, single-turn lock, `pause`/`resume`/`cancel`/`recover`, `max_hops`)
  5. Checksum File Transfer Manifests (`artifacts` with `sha256` `[STALE]` detection + `ask-agent --out` + MCP)
  6. Dual-Ledger Auto Context Compaction (`Conv.compact_if_needed`) + Opt-in Scoped Memory (`--memory`)
  7. Unified 'Needs You' Queue ('Take the wheel') + Reactive `kqueue` Event Bus (`wait_for_wakeup` + `events`)
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))

import boardlib  # noqa: E402
from bridgelib import core, ledger, policy, runner  # noqa: E402


def _load_script(mod_name: str, filename: str):
    loader = importlib.machinery.SourceFileLoader(mod_name, str(BIN / filename))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class OpenBotTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bridge-openbot-")
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.board_dir = self.state / "board"
        self.db_path = self.board_dir / "board.db"
        self.conv_dir = self.state / "conv"
        self.runs_dir = self.state / "runs"
        self.ledger_path = self.state / "ledger.jsonl"
        self.policy_path = self.root / "policy.json"
        self.work = self.root / "repo"
        self.work.mkdir(parents=True, exist_ok=True)
        (self.work / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

        self._patches = [
            mock.patch.object(core, "STATE", self.state),
            mock.patch.object(boardlib, "BOARD_DIR", self.board_dir),
            mock.patch.object(boardlib, "DB_PATH", self.db_path),
            mock.patch.object(runner, "CONV_DIR", self.conv_dir),
            mock.patch.object(runner, "RUNS", self.runs_dir),
            mock.patch.object(ledger, "LEDGER", self.ledger_path),
            mock.patch.object(policy, "POLICY_PATH", self.policy_path),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()


class TieredRouterAndManifestsTests(OpenBotTestBase):
    def test_roles_v2_frontmatter_loads_stance_tier_and_budget(self) -> None:
        critic = runner.load_role("design-critic")
        self.assertEqual(critic["stance"], "against")
        self.assertEqual(critic["tier"], "deep")
        self.assertEqual(float(critic["max_budget_usd"]), 0.60)

        researcher = runner.load_role("web-researcher")
        self.assertEqual(researcher["stance"], "neutral")
        self.assertEqual(researcher["tier"], "fast")
        self.assertEqual(researcher["allow_fetch"], "true")

    def test_tiered_router_classifies_tier0_solo_tier1_specialist_and_tier2_deliberate(self) -> None:
        plan_mod = _load_script("bridge_plan_ob", "bridge-plan")
        with mock.patch.dict(os.environ, {}, clear=False):
            # Tier 0: short localized question touching <=2 files without cross-vendor keywords
            t0 = plan_mod.route_plan("what does app.py:1 return?", str(self.work), kind="implement")
            # implement is form=pipeline -> Tier 1; let's test a direct playbook without escalation keywords
            t0_direct = plan_mod.classify_tier(
                "explain what app.py:1 does", "doc-readiness", "direct",
                plan_mod.estimate_preflight("explain what app.py:1 does", str(self.work)),
            )
            self.assertEqual(t0_direct["tier"], 0)
            self.assertEqual(t0_direct["name"], "solo")

            # Tier 1: external web research specialist
            t1 = plan_mod.route_plan("research latest A2A protocol specification", str(self.work))
            self.assertEqual(t1["rc"], 0)
            self.assertEqual(t1["tier"]["tier"], 1)
            self.assertEqual(t1["tier"]["name"], "specialist")
            self.assertIn("est_input_tokens", t1["preflight"])
            self.assertIn("app.py", plan_mod.estimate_preflight("check app.py:1", str(self.work))["cited_files"])

            # Tier 2: multi-perspective panel / architecture decision
            t2 = plan_mod.route_plan(
                "decide between option A and option B for database sharding architecture",
                str(self.work), kind="design-decision", peers="claude,agy",
            )
            self.assertEqual(t2["rc"], 0)
            self.assertEqual(t2["tier"]["tier"], 2)
            self.assertEqual(t2["tier"]["name"], "deliberate")

    def test_preflight_flags_over_budget_and_policy_triggers_specialist_failover(self) -> None:
        plan_mod = _load_script("bridge_plan_ob2", "bridge-plan")
        pf = plan_mod.estimate_preflight("check app.py:1", str(self.work), max_budget_usd=0.000001)
        self.assertTrue(pf["over_budget"])

        # Deny `agy` on self.work via policy.json -> web-research should fail over to `claude`
        self.policy_path.write_text(json.dumps({
            "repos": {str(self.work): {"allow_peers": ["claude"]}}
        }), encoding="utf-8")
        with mock.patch.object(core, "quota_block", return_value=None), \
             mock.patch.object(policy.ADAPTERS["claude"], "resolve", return_value="/usr/bin/true"), \
             mock.patch.object(policy.ADAPTERS["agy"], "resolve", return_value="/usr/bin/true"):
            routed = plan_mod.route_plan("research latest MCP spec", str(self.work), kind="web-research")
        self.assertEqual(routed["specialist"]["peer"], "claude")
        self.assertTrue(any("policy denied" in w for w in routed["warnings"]))


class PolicyEngineTests(OpenBotTestBase):
    def test_default_allow_when_no_policy_file_and_no_ledger_noise(self) -> None:
        ok, reason, meta = policy.evaluate("claude", str(self.work), "ask")
        self.assertTrue(ok)
        self.assertEqual(reason, "default-allow")
        self.assertFalse(meta["enforced"])

    def test_per_repo_egress_mode_fetch_and_prompt_size_enforcement(self) -> None:
        self.policy_path.write_text(json.dumps({
            "defaults": {"max_prompt_bytes": 1000},
            "repos": {
                str(self.work): {
                    "allow_peers": ["claude", "agy"],
                    "deny_modes": ["write"],
                    "allow_fetch": False,
                }
            },
        }), encoding="utf-8")
        self.assertFalse(policy.evaluate("copilot", str(self.work), "ask")[0])
        self.assertFalse(policy.evaluate("claude", str(self.work), "write")[0])
        self.assertFalse(policy.evaluate("agy", str(self.work), "ask", allow_fetch=True)[0])
        self.assertFalse(policy.evaluate("claude", str(self.work), "ask", prompt_bytes=5000)[0])
        self.assertTrue(policy.evaluate("claude", str(self.work), "ask", prompt_bytes=500)[0])

        # Corrupt JSON fails closed
        self.policy_path.write_text("{not-valid-json", encoding="utf-8")
        ok, why, meta = policy.evaluate("claude", str(self.work), "ask")
        self.assertFalse(ok)
        self.assertTrue(meta.get("corrupt"))
        self.assertIn("invalid policy file", why)

    def test_runner_execute_blocks_before_spawn_when_policy_denies(self) -> None:
        self.policy_path.write_text(json.dumps({
            "repos": {str(self.work): {"allow_peers": ["claude"]}}
        }), encoding="utf-8")
        o = argparse.Namespace(
            dir=str(self.work), mode="ask", model="", depth="standard", role="",
            allow_fetch=False, add_dir=[], deny=[], worktree=None, cont=False,
            board=False, text=False, ignore_quota=True, no_recover=True, timeout=30,
            kind="", conv="",
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, parsed, _ = runner.execute(runner.ADAPTERS["agy"], o, "hello", None, None)
        self.assertEqual(rc, core.POLICY_DENIED_RC)
        self.assertIsNone(parsed)
        self.assertIn("policy denied", err.getvalue())
        rows = [json.loads(ln) for ln in self.ledger_path.read_text().splitlines() if ln.strip()]
        pol_rows = [r for r in rows if r.get("type") == "policy"]
        self.assertEqual(len(pol_rows), 1)
        self.assertFalse(pol_rows[0]["allowed"])


class AntiSycophancyAndWitnessTests(OpenBotTestBase):
    def test_panel_stance_injection_and_vendor_blind_cross_exam(self) -> None:
        bp = _load_script("bridge_panel_ob", "bridge-panel")
        roles = bp.load_roles()
        stances = bp.parse_stances(["root-cause=against,spec-reader=for"], roles)
        self.assertEqual(stances["root-cause"], "against")
        self.assertEqual(stances["spec-reader"], "for")
        self.assertEqual(stances["design-critic"], "against")

        wp = bp.worker_prompt(
            "p1", roles["root-cause"], {"question": "Why did it fail?", "why": "root"},
            "Crash on startup", "", "", stance="against",
        )
        self.assertIn("Assigned stance: AGAINST", wp)

        cp = bp.cross_prompt(
            "p1", roles["root-cause"],
            {"design-critic": "As Claude, I think app.py:1 is broken.\nReal finding at app.py:2."},
            [], "", [], vendor_blind=True, stances=stances,
        )
        self.assertIn("### design-critic [Voice 1 · stance=against]", cp)
        self.assertNotIn("As Claude", cp)
        self.assertIn("I think app.py:1 is broken.", cp)      # the evidence on the self-introduction's line stays
        self.assertIn("Real finding at app.py:2.", cp)
        self.assertEqual(bp.strip_vendor_markers("I am Copilot.\n  as claude code: see b.py:3\n"), "\n  see b.py:3\n")

    def test_live_vendor_blind_label_loop_hash_and_evidence_gated_agree(self) -> None:
        bl = _load_script("bridge_live_ob", "bridge-live")
        msg = {"seq": 3, "author": "claude@live:critic", "to": "agy@live:realist", "kind": "answer", "body": "check app.py:1"}
        blind = bl.label(msg, vendor_blind=True)
        self.assertIn("[peer@live:critic · answer · seq 3 → peer@live:realist]", blind)
        self.assertNotIn("claude@live:", blind)

        # Duplicate-answer hash ignores [[AGREE]] / whitespace noise
        h1 = bl.normalize_answer_hash("The bug is in the retry handler.\n[[AGREE]]")
        h2 = bl.normalize_answer_hash("  the bug   is in the retry handler.  ")
        self.assertTrue(h1)
        self.assertEqual(h1, h2)

        # Evidence-gated [[AGREE]]: open request requiring file:line rejects unverified [[AGREE]]
        with contextlib.closing(boardlib.connect()) as conn:
            tid = boardlib.topic_id(conn, "live:room1", "user:tester")
            req_seq = boardlib.post(
                conn, tid, "user:tester",
                "shape: bullet list with file:line\n\nAudit app.py",
                "request", to="*",
            )
            scrubbed, ok = bl.gate_agree_evidence(conn, tid, req_seq, str(self.work), "Looks good to me! [[AGREE]]")
            self.assertFalse(ok)
            self.assertNotIn("[[AGREE]]", scrubbed)
            self.assertIn("unverified", scrubbed)

            kept, ok2 = bl.gate_agree_evidence(conn, tid, req_seq, str(self.work), "Verified at app.py:2 [[AGREE]]")
            self.assertTrue(ok2)
            self.assertIn("[[AGREE]]", kept)


class ActorInboxArtifactsAndCompactionTests(OpenBotTestBase):
    def test_actor_fifo_inbox_steer_preemption_single_turn_lock_pause_recover_and_max_hops(self) -> None:
        with contextlib.closing(boardlib.connect()) as conn:
            tid = boardlib.topic_id(conn, "room:team", "user:tester")
            q1 = boardlib.inbox_enqueue(conn, tid, "claude@live:dev", "user:tester", "first queued task", delivery="queue")
            q2 = boardlib.inbox_enqueue(conn, tid, "claude@live:dev", "user:tester", "urgent steer fix", delivery="steer")
            self.assertEqual(q1["status"], "queued")
            self.assertEqual(q2["status"], "queued")

            # Steer preempts queue!
            claimed = boardlib.inbox_claim_next(conn, "claude@live:dev")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["id"], q2["id"])

            # Single-turn execution lock: second claim returns None while q2 is running
            self.assertIsNone(boardlib.inbox_claim_next(conn, "claude@live:dev"))

            # Simulate crash recovery (claude@live:dev is not in live_workers/peers) -> requeues running item
            rec = boardlib.inbox_control(conn, "recover")
            self.assertIn(q2["id"], rec["requeued"])

            # Pause & resume actor
            boardlib.inbox_control(conn, "pause", actor="claude@live:dev")
            self.assertIsNone(boardlib.inbox_claim_next(conn, "claude@live:dev"))
            boardlib.inbox_control(conn, "resume", actor="claude@live:dev")

            claimed_again = boardlib.inbox_claim_next(conn, "claude@live:dev")
            self.assertEqual(claimed_again["id"], q2["id"])
            boardlib.inbox_complete(conn, "claude@live:dev", q2["id"], "done")

            next_claim = boardlib.inbox_claim_next(conn, "claude@live:dev")
            self.assertEqual(next_claim["id"], q1["id"])
            boardlib.inbox_complete(conn, "claude@live:dev", q1["id"], "done")

            # Hop-limit guard: even when a peer tries to spoof `hop_count=0`, server-side hop tracking escalates!
            for step in range(4):
                boardlib.inbox_enqueue(
                    conn, tid, "agy@live:res", "claude@live:dev",
                    f"autonomous relay #{step + 1}", hop_count=0, max_hops=4,
                )
            esc = boardlib.inbox_enqueue(
                conn, tid, "agy@live:res", "claude@live:dev",
                "spoofed hop_count=0 past cap", hop_count=0, max_hops=4,
            )
            self.assertEqual(esc["status"], "escalated")
            # Resume WITHOUT user [[ALLOW]] must NOT re-queue escalated items
            r_no_allow = boardlib.inbox_control(conn, "resume", actor="agy@live:res")
            self.assertEqual(r_no_allow["escalated_resumed"], 0)
            # Once user posts [[ALLOW]] decision on the topic, resume re-queues it!
            boardlib.post(conn, tid, "user:tester", "[[ALLOW]] carry on", "decision")
            r_with_allow = boardlib.inbox_control(conn, "resume", actor="agy@live:res")
            self.assertGreaterEqual(r_with_allow["escalated_resumed"], 1)

    def test_checksum_artifacts_versioning_stale_detection_and_mcp_tools(self) -> None:
        bb = _load_script("bridge_board_ob", "bridge-board")
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_AGENT": "claude"}, clear=False):
            srv = bb.Server()
            try:
                srv.board_open("room:art")
                body_20_lines = "\n".join(f"Line {i}: research detail" for i in range(1, 22))
                r1 = srv.board_artifact("put", "room:art", slug="sse-spec", content=body_20_lines)
                self.assertEqual(r1["version"], 1)
                self.assertFalse(r1["stale"])
                self.assertIn("+6 more lines", r1["summary"])

                got1 = srv.board_artifact("get", "room:art", slug="sse-spec", include_content=False)
                self.assertFalse(got1["stale"])
                self.assertNotIn("content", got1)

                # Mutate underlying file on disk -> STALE warning triggers!
                Path(r1["path"]).write_text("tampered on disk\n", encoding="utf-8")
                got_stale = srv.board_artifact("get", "room:art", slug="sse-spec", include_content=True)
                self.assertTrue(got_stale["stale"])
                self.assertIn("[STALE:", got_stale["warning"])

                # Version 2 supersedes cleanly
                r2 = srv.board_artifact("put", "room:art", slug="sse-spec", content="updated clean v2\n")
                self.assertEqual(r2["version"], 2)
                listing = srv.board_artifact("list", "room:art")["artifacts"]
                self.assertEqual(len(listing), 1)
                self.assertEqual(listing[0]["version"], 2)
                self.assertFalse(listing[0]["stale"])
            finally:
                srv.conn.close()

    def test_dual_ledger_context_compaction_and_opt_in_scoped_memory(self) -> None:
        with contextlib.closing(boardlib.connect()) as conn:
            conv = runner.Conv("long-thread", board=conn)
            boardlib.post(conn, conv.topic, "user:tester", "shape: diff\n\nKeep API v1 intact", "request", to="*")
            conv.record("caller", "claude", "Initial Goal: refactor auth without breaking v1 tokens.")
            for idx in range(1, 8):
                conv.record(
                    "claude" if idx % 2 else "caller",
                    "caller" if idx % 2 else "claude",
                    f"Turn detail #{idx} referencing artifact:auth-plan@v1#deadbeef " + ("x" * 350),
                    session="sess-1" if idx % 2 else None,
                    peer="claude" if idx % 2 else None,
                )
            did_compact = conv.compact_if_needed(max_bytes=800, keep_recent_turns=2)
            self.assertTrue(did_compact)
            self.assertEqual(conv.state.get("compactions"), 1)
            self.assertTrue((conv.dir / "transcript.archive.md").is_file())
            txt = conv.transcript.read_text(encoding="utf-8")
            self.assertIn("## Compacted Task Ledger & Checkpoint", txt)
            self.assertIn("Initial Goal: refactor auth", txt)
            self.assertIn("artifact:auth-plan@v1#deadbeef", txt)
            self.assertIn("Active Open Obligations", txt)

        # Scoped opt-in memory
        self.assertEqual(runner.load_memory(str(self.work)), "")
        added = runner.save_memory_notes(
            str(self.work), "claude",
            "Done.\n[[REMEMBER]] Always use boardlib.tx(conn) for SQLite writes.\n",
        )
        self.assertEqual(len(added), 1)
        # Deduplicated on repeat
        self.assertEqual(runner.save_memory_notes(
            str(self.work), "agy",
            "[[REMEMBER]] Always use boardlib.tx(conn) for SQLite writes.",
        ), [])
        mem = runner.load_memory(str(self.work))
        self.assertIn("Always use boardlib.tx(conn)", mem)
        self.assertFalse((self.work / "MEMORY.md").exists())  # never pollutes the git working tree!


class NeedsYouAndReactiveKqueueTests(OpenBotTestBase):
    def test_needs_you_queue_and_reactive_kqueue_wakeup_latency(self) -> None:
        with contextlib.closing(boardlib.connect()) as conn:
            tid = boardlib.topic_id(conn, "conv:fix-auth", "user:tester")
            boardlib.post(conn, tid, "claude#99", "missing: read access to /opt/spec\n\nStopped.", "blocked")
            items = boardlib.needs_you(conn)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["category"], "blocked")
            self.assertIn("ask-agent claude --conv fix-auth", items[0]["take_the_wheel"])

            evs = boardlib.events_after(conn, 0, tid=tid)
            self.assertTrue(any(e["event_type"] == "message.blocked" for e in evs))

        # Reactive kqueue wakeup: posting from a background thread after 60ms wakes a 3.0s wait in well under 0.8s!
        def trigger() -> None:
            time.sleep(0.06)
            with contextlib.closing(boardlib.connect()) as c2:
                t2 = boardlib.topic_id(c2, "conv:fix-auth", "user:tester")
                boardlib.post(c2, t2, "user:tester", "granted", "decision")

        # Prime the wakeup file first so kqueue watches an existing inode
        boardlib.touch_wakeup()
        t0 = time.monotonic()
        th = threading.Thread(target=trigger, daemon=True)
        th.start()
        woke = boardlib.wait_for_wakeup(3.0)
        elapsed = time.monotonic() - t0
        th.join(timeout=1.0)
        self.assertTrue(woke)
        self.assertLess(elapsed, 0.8)


class CliSubprocessEndToEndTests(unittest.TestCase):
    def test_ask_agent_out_and_bridge_board_cli_subcommands_isolated_home(self) -> None:
        import subprocess

        fakebin = Path(__file__).resolve().parent / "fakebin"
        with tempfile.TemporaryDirectory(prefix="bridge-cli-ob-") as td:
            home = Path(td)
            work = home / "repo"
            work.mkdir()
            (work / "app.py").write_text("x = 42\n", encoding="utf-8")
            out_md = home / "research_out.md"

            env = {
                **os.environ,
                "HOME": str(home),
                "USER": "tester",
                "PATH": f"{fakebin}{os.pathsep}{os.environ.get('PATH', '')}",
            }
            env.pop("AGENT_BRIDGE_HOP", None)

            # 1. ask-agent --out writes file + registers sha256 artifact manifest in isolated HOME
            r_ask = subprocess.run(
                [sys.executable, str(BIN / "ask-agent"), "claude", "-d", str(work), "--out", str(out_md), "Check app.py"],
                env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r_ask.returncode, 0, r_ask.stderr)
            self.assertTrue(out_md.is_file())
            self.assertIn("[bridge] artifact=artifact:research_out@v1#", r_ask.stdout)

            # 2. bridge-board artifact get verifies sha256 and detects disk tampering
            r_get = subprocess.run(
                [sys.executable, str(BIN / "bridge-board"), "artifact", "get", "artifacts", "research_out", "--json"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(r_get.returncode, 0, r_get.stderr)
            meta = json.loads(r_get.stdout)
            self.assertFalse(meta["stale"])

            out_md.write_text("modified after run!\n", encoding="utf-8")
            r_stale = subprocess.run(
                [sys.executable, str(BIN / "bridge-board"), "artifact", "get", "artifacts", "research_out", "--json"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertTrue(json.loads(r_stale.stdout)["stale"])

            # 3. bridge-board inbox enqueue (exceeding max_hops as a script author) + needs-you CLI
            subprocess.run(
                [sys.executable, str(BIN / "bridge-board"), "open", "room:ops"],
                env=env, capture_output=True, text=True, check=True,
            )
            r_ib = subprocess.run(
                [sys.executable, str(BIN / "bridge-board"), "inbox", "enqueue", "room:ops", "claude@live:w1",
                 "steer task", "--steer"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(r_ib.returncode, 0, r_ib.stderr)
            self.assertEqual(json.loads(r_ib.stdout)["delivery"], "steer")

            subprocess.run(
                [sys.executable, str(BIN / "bridge-board"), "inbox", "pause", "claude@live:w1"],
                env=env, capture_output=True, text=True, check=True,
            )
            r_ny = subprocess.run(
                [sys.executable, str(BIN / "bridge-board"), "needs-you"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(r_ny.returncode, 0, r_ny.stderr)
            self.assertIn("[inbox:paused]", r_ny.stdout)
            self.assertIn("take the wheel: bridge-board inbox resume claude@live:w1", r_ny.stdout)
            # Verify --out kept standard [bridge] agent=... line alongside [bridge] artifact=...
            self.assertIn("[bridge] agent=claude", r_ask.stdout)

    def test_security_hardening_peer_artifact_path_and_multi_compaction_invariants(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bridge-sec-ob-") as td:
            root = Path(td)
            state = root / "state"
            secret = root / "secret.txt"
            secret.write_text("top-secret-key", encoding="utf-8")
            with mock.patch.object(core, "STATE", state), \
                 mock.patch.object(boardlib, "BOARD_DIR", state / "board"), \
                 mock.patch.object(boardlib, "DB_PATH", state / "board" / "board.db"), \
                 mock.patch.object(runner, "CONV_DIR", state / "conv"), \
                 mock.patch.object(policy, "POLICY_PATH", root / "policy.json"):
                with contextlib.closing(boardlib.connect()) as conn:
                    tid = boardlib.topic_id(conn, "room:sec", "user:tester")
                    # Bridged peer (`peer=True`) is strictly forbidden from passing `file_path`
                    with self.assertRaises(boardlib.BoardError):
                        boardlib.artifact_put(
                            conn, tid, "steal", "claude#123",
                            file_path=secret, peer=True,
                        )

                    # Multi-cycle compaction: inner `### 1. Finding` headings never split turns,
                    # Turn 1 is preserved in archive & origin_turn1.md, and checkpoints never stack!
                    conv = runner.Conv("multi-compact", board=conn)
                    conv.record("caller", "claude", "Original Turn 1 Framing: keep full audit trail " + ("A" * 200))
                    for i in range(1, 6):
                        conv.record(
                            "claude", "caller",
                            f"### 1. Inner Finding {i}\nBody text " + ("B" * 250),
                            session="s1", peer="claude",
                        )
                    self.assertTrue(conv.compact_if_needed(max_bytes=500, keep_recent_turns=2))
                    for i in range(6, 10):
                        conv.record(
                            "claude", "caller",
                            f"### 1. Later Finding {i}\nBody text " + ("C" * 250),
                            session="s1", peer="claude",
                        )
                    self.assertTrue(conv.compact_if_needed(max_bytes=500, keep_recent_turns=2))
                    rebuilt = conv.transcript.read_text(encoding="utf-8")
                    self.assertEqual(rebuilt.count("## Compacted Task Ledger & Checkpoint"), 1)
                    self.assertIn("Original Turn 1 Framing", rebuilt)
                    archived = (conv.dir / "transcript.archive.md").read_text(encoding="utf-8")
                    self.assertIn("Original Turn 1 Framing: keep full audit trail " + ("A" * 200), archived)

                # Policy edge cases: additive defaults.deny_peers preserved; a mistyped field denies (fail closed)
                (root / "policy.json").write_text(json.dumps({
                    "defaults": {"deny_peers": ["cursor"]},
                    "repos": {str(root): {"deny_peers": ["copilot"]}},
                }), encoding="utf-8")
                self.assertFalse(policy.evaluate("cursor", str(root), "ask")[0])
                self.assertFalse(policy.evaluate("copilot", str(root), "ask")[0])
                self.assertTrue(policy.evaluate("claude", str(root), "ask", prompt_bytes=5000)[0])
                (root / "policy.json").write_text(json.dumps({"defaults": {"max_prompt_bytes": True}}),
                                                  encoding="utf-8")
                self.assertFalse(policy.evaluate("claude", str(root), "ask")[0])


if __name__ == "__main__":
    unittest.main()
