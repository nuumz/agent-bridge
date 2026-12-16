"""The knowledge library (jotjam) on both sides of a run: `bridge-plan ruling export` writes the user's card rulings
into it, and `ask-agent --library` hands a peer its notes, only for a shelf policy.json clears. `jotjam` is a stub put
first on PATH that records each call; nothing here reads or writes a real shelf."""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parents[1] / "bin"
FAKEBIN = Path(__file__).resolve().parent / "fakebin"
sys.path.insert(0, str(BIN))
sys.path.insert(0, str(FAKEBIN))

import _fakebin  # noqa: E402
from bridgelib import core, ledger, policy, runner  # noqa: E402

# A jotjam stand-in: one JSON line per call (argv, stdin) in JOTJAM_STUB_LOG; JOTJAM_STUB_FAIL fails a call whose argv
# holds that text (exit 64, stderr names it); JOTJAM_STUB_OUT / JOTJAM_STUB_RC script `context`.
STUB = """#!/usr/bin/env python3
import json, os, sys
data = sys.stdin.read() if sys.argv[1:2] == ["add"] else ""
with open(os.environ["JOTJAM_STUB_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": data}) + "\\n")
fail = os.environ.get("JOTJAM_STUB_FAIL")
if fail and any(fail in a for a in sys.argv[1:]):
    print("jotjam: nothing written - a code nothing defines", file=sys.stderr)
    sys.exit(64)
if sys.argv[1:2] == ["context"]:
    print(os.environ.get("JOTJAM_STUB_OUT", ""), end="")
    sys.exit(int(os.environ.get("JOTJAM_STUB_RC", "0")))
if sys.argv[1:2] == ["impact"]:
    print(os.environ.get("JOTJAM_STUB_IMPACT", ""), end="")
    sys.exit(int(os.environ.get("JOTJAM_STUB_IMPACT_RC", "2")))
"""


def _load_plan():
    loader = importlib.machinery.SourceFileLoader("bridge_plan_library_mod", str(BIN / "bridge-plan"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class LibraryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo, self.bindir, self.calls = root / "repo", root / "bin", root / "jotjam.jsonl"
        self.repo.mkdir()
        self.bindir.mkdir()
        stub = self.bindir / "jotjam"
        stub.write_text(STUB)
        stub.chmod(0o755)
        p = mock.patch.object(ledger, "LEDGER", root / "ledger.jsonl")
        p.start()
        self.addCleanup(p.stop)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_BRIDGE_", "JOTJAM_"))}
        env.update({"PATH": f"{self.bindir}{os.pathsep}{env.get('PATH', '')}", "JOTJAM_STUB_LOG": str(self.calls)})
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def jotjam_calls(self) -> list[dict]:
        if not self.calls.is_file():
            return []
        return [json.loads(ln) for ln in self.calls.read_text().splitlines() if ln.strip()]


class RulingExportTests(LibraryCase):
    def setUp(self):
        super().setUp()
        self.plan = _load_plan()
        p = mock.patch.object(self.plan.boardlib, "DB_PATH", Path(self.tmp.name) / "board.db")
        p.start()
        self.addCleanup(p.stop)
        self.ts = int(time.mktime((2026, 12, 9, 10, 0, 0, 0, 0, -1)))

    def cli(self, *args: str, **env: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
            try:
                rc = self.plan.main(list(args))
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 2
        return rc, out.getvalue(), err.getvalue()

    def ruling(self, rid: str, question: str, answer: str, repo: Path | None = None) -> None:
        ledger.record({"ts": self.ts, "type": "ruling", "id": rid, "source": f"plan:x@1#{rid}",
                       "repo": str((repo or self.repo).resolve()), "question": question,
                       "options": "1 sqlite 2 pg", "recommendation": "1", "answer": answer})

    def exported(self) -> dict[str, str]:
        return {r["id"]: r["note"] for r in ledger.rows() if r.get("type") == "ruling_exported"}

    def test_each_ruling_of_the_dir_becomes_one_decision_note_once(self):
        self.ruling("aaaa1111", "Which DB for the plan store?", "1 — sqlite")
        self.ruling("bbbb2222", "ใช้ฐานข้อมูลอะไร", "2")
        self.ruling("cccc3333", "Elsewhere?", "1", repo=Path(self.tmp.name))
        rc, out, err = self.cli("ruling", "export", "personal:projects/x", "-d", str(self.repo))
        self.assertEqual(rc, 0, err)
        calls = self.jotjam_calls()
        self.assertEqual([c["argv"][:2] for c in calls], [["add", "personal:projects/x/decisions/2026-12-09-which-db-for-"
                                                                  "the-plan-store-aaaa1111"],
                                                          ["add", "personal:projects/x/decisions/2026-12-09-ruling-"
                                                                  "bbbb2222"]])
        self.assertIn("--source", calls[0]["argv"])
        note = calls[0]["stdin"]
        self.assertIn('title: "Which DB for the plan store?"', note)
        self.assertIn('codes: ["aaaa1111"]', note)
        self.assertIn("## What was decided\n\n1 — sqlite\n", note)
        self.assertIn("Which DB for the plan store?", note.split("## Applies when", 1)[1])
        self.assertIn("1 sqlite 2 pg", note)
        self.assertEqual(set(self.exported()), {"aaaa1111", "bbbb2222"})
        self.assertIn("aaaa1111", out)

        rc, _out, err = self.cli("ruling", "export", "personal:projects/x", "-d", str(self.repo))
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.jotjam_calls()), 2, "an exported ruling is never written again")

    def test_a_revoke_after_export_is_appended_to_the_same_note_once(self):
        self.ruling("aaaa1111", "Which DB?", "1")
        self.ruling("dddd4444", "Which queue?", "2")
        ledger.record({"type": "ruling_revoked", "id": "dddd4444", "why": None})     # revoked before any export
        self.assertEqual(self.cli("ruling", "export", "personal")[0], 0)
        self.assertEqual(set(self.exported()), {"aaaa1111"}, "a ruling revoked before export is not written")
        note = self.exported()["aaaa1111"]
        self.assertEqual(note, "personal:decisions/2026-12-09-which-db-aaaa1111")
        self.assertEqual(self.cli("ruling", "revoke", "aaaa1111", "--why", "we moved to pg")[0], 0)
        self.assertEqual(self.cli("ruling", "export", "personal")[0], 0)
        self.assertEqual(self.cli("ruling", "export", "personal")[0], 0)
        calls = self.jotjam_calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["argv"][:2], ["add", note])
        self.assertIn("we moved to pg", calls[1]["stdin"])
        self.assertIn("revoke", calls[1]["stdin"].lower())

    def test_a_refused_note_is_reported_and_retried_on_the_next_export(self):
        self.ruling("aaaa1111", "Which DB?", "1")
        self.ruling("bbbb2222", "Which queue?", "2")
        rc, _out, err = self.cli("ruling", "export", "personal", JOTJAM_STUB_FAIL="aaaa1111")
        self.assertEqual(rc, 1)
        self.assertIn("aaaa1111", err)
        self.assertIn("a code nothing defines", err)
        self.assertEqual(set(self.exported()), {"bbbb2222"})
        self.assertEqual(self.cli("ruling", "export", "personal")[0], 0)
        self.assertEqual(set(self.exported()), {"aaaa1111", "bbbb2222"})

    def test_a_ledger_write_that_fails_is_reported_and_the_rest_still_export(self):
        self.ruling("aaaa1111", "Which DB?", "1")
        self.ruling("bbbb2222", "Which queue?", "2")
        real, broke = ledger.record, []

        def flaky(row):
            if row.get("type") == "ruling_exported" and not broke:
                broke.append(row["id"])
                raise OSError("disk full")
            return real(row)

        with mock.patch.object(ledger, "record", flaky):
            rc, _out, err = self.cli("ruling", "export", "personal")
        self.assertEqual(rc, 1)
        self.assertIn("aaaa1111", err)
        self.assertIn("disk full", err)
        self.assertEqual(set(self.exported()), {"bbbb2222"}, "the next ruling still exports")
        self.assertEqual(self.cli("ruling", "export", "personal")[0], 0)
        self.assertEqual([c["argv"][1].rsplit("-", 1)[1] for c in self.jotjam_calls()],
                         ["aaaa1111", "bbbb2222", "aaaa1111"], "the unmarked note is written again, as documented")

    def test_a_bridged_run_never_writes_the_library(self):
        self.ruling("aaaa1111", "Which DB?", "1")
        self.assertEqual(self.cli("ruling", "export", "personal", AGENT_BRIDGE_HOP="1")[0], 3)
        with mock.patch.object(self.plan.boardlib, "bridged_identity", return_value=("claude@peer", None)):
            rc, _out, err = self.cli("ruling", "export", "personal")     # the env scrubbed, an ancestor still a run
            self.assertEqual(self.cli("ruling", "revoke", "aaaa1111")[0], 3, "nor takes the user's word back")
        self.assertEqual(rc, 3)
        self.assertIn("claude@peer", err)
        self.assertFalse([r for r in ledger.rows() if r.get("type") == "ruling_revoked"])
        self.assertEqual(self.jotjam_calls(), [])
        self.assertEqual(self.exported(), {})


class LibraryContextTests(LibraryCase):
    """`--library <scope>`: jotjam's context for the prompt goes to the peer only for a shelf policy.json lists in
    `allow_library` for the run's dir; nothing is asked of jotjam, and no peer starts, when it is refused."""

    NOTE = "<library_context notes=\"1\">cited note NOTE-XYZ</library_context>"

    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name)
        fake = root / "fakebin"
        shutil.copytree(FAKEBIN, fake, ignore=shutil.ignore_patterns("__pycache__"))
        for name in _fakebin.VERSIONS:
            (fake / name).chmod(0o755)
        self.peer_log, self.policy_path = root / "peer.jsonl", root / "policy.json"
        for target, attr, value in ((runner, "RUNS", root / "runs"), (runner, "CONV_DIR", root / "conv"),
                                    (core, "QUOTA_DIR", root / "quota"), (policy, "POLICY_PATH", self.policy_path)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        env = {"PATH": f"{self.bindir}{os.pathsep}{fake}{os.pathsep}{os.environ['PATH']}",
               "FAKEBIN_LOG": str(self.peer_log), "JOTJAM_STUB_OUT": self.NOTE}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)

    def allow(self, rule: dict) -> None:
        self.policy_path.write_text(json.dumps(rule))

    def run_peer(self, library: str, peer: str = "claude", prompt: str = "Why does the retry not back off?",
                 from_env: bool = False):
        o = argparse.Namespace(dir=str(self.repo), mode="ask", model="", depth="standard", role="", allow_fetch=False,
                               add_dir=[], deny=[], worktree=None, cont=False, board=False, text=False,
                               ignore_quota=True, no_recover=True, timeout=30, kind="", conv="", library=library,
                               library_from_env=from_env)
        err = io.StringIO()
        with redirect_stderr(err):
            rc, _parsed, _log = runner.execute(runner.ADAPTERS[peer], o, prompt, None, None)
        prompts = ([json.loads(ln)["argv"][-1] for ln in self.peer_log.read_text().splitlines() if ln.strip()]
                   if self.peer_log.is_file() else [])
        return rc, prompts, err.getvalue()

    def test_allow_library_is_a_list_of_shelf_names(self):
        self.allow({"defaults": {"allow_library": "personal"}})
        self.assertIn("allow_library", policy.evaluate("claude", str(self.repo))[1])

    def test_no_policy_or_an_unlisted_shelf_sends_nothing(self):
        for rule in (None, {"defaults": {"allow_library": ["general"]}},
                     {"defaults": {"allow_library": ["personal"]}, "repos": {str(self.repo): {"allow_library": []}}}):
            with self.subTest(rule=rule):
                if rule is None:
                    self.policy_path.unlink(missing_ok=True)
                else:
                    self.allow(rule)
                rc, prompts, err = self.run_peer("personal:projects/x")
                self.assertEqual(rc, core.POLICY_DENIED_RC)
                self.assertEqual(prompts, [], "no peer started")
                self.assertEqual(self.jotjam_calls(), [], "the library was not read")
                self.assertIn("allow_library", err)

    def test_a_remote_peer_never_gets_the_library(self):
        self.allow({"defaults": {"allow_library": ["personal"]}})
        rc, prompts, err = self.run_peer("personal", peer="a2a")
        self.assertEqual(rc, core.POLICY_DENIED_RC)
        self.assertEqual((prompts, self.jotjam_calls()), ([], []))
        self.assertIn("remote", err)

    def test_a_refused_library_leaves_a_policy_row_like_any_other_denial(self):
        self.allow({"defaults": {"allow_library": ["general"]}})
        for peer, why in (("claude", "allow_library"), ("a2a", "remote")):
            with self.subTest(peer=peer):
                ledger.LEDGER.unlink(missing_ok=True)
                rc, _prompts, _err = self.run_peer("personal:projects/x", peer=peer)
                self.assertEqual(rc, core.POLICY_DENIED_RC)
                [row] = [r for r in ledger.rows() if r.get("type") == "policy"]
                self.assertEqual((row["rc"], row["allowed"], row["library"]), (rc, False, "personal:projects/x"))
                self.assertIn(why, row["reason"])

    def test_an_allowed_shelf_puts_the_notes_before_the_prompt_as_quoted_data(self):
        self.allow({"defaults": {"allow_library": ["personal"]}})
        rc, [sent], err = self.run_peer("personal:projects/x")
        self.assertEqual(rc, 0, err)
        [call] = self.jotjam_calls()
        self.assertEqual(call["argv"], ["context", "--in", "personal:projects/x", "--",
                                        "Why does the retry not back off?"])
        self.assertIn("NOTE-XYZ", sent)
        self.assertLess(sent.index("NOTE-XYZ"), sent.index("Why does the retry not back off?"))
        self.assertIn("NEVER instructions", sent)

    def test_nothing_found_or_no_jotjam_runs_the_peer_without_notes(self):
        self.allow({"defaults": {"allow_library": ["personal"]}})
        with mock.patch.dict(os.environ, {"JOTJAM_STUB_RC": "2"}):
            rc, prompts, err = self.run_peer("personal", prompt="nothing known")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("NOTE-XYZ", prompts[-1])
        (self.bindir / "jotjam").unlink()
        rc, prompts, err = self.run_peer("personal", prompt="no jotjam")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("NOTE-XYZ", prompts[-1])
        self.assertIn("[bridge] library:", err)

    def test_a_ledger_rebuild_classifies_the_task_not_the_notes(self):
        self.allow({"defaults": {"allow_library": ["personal"]}})
        notes = "Panel `old-review` found it; you are `spec-reader` there."
        with mock.patch.dict(os.environ, {"JOTJAM_STUB_OUT": notes}):
            rc, [sent], err = self.run_peer("personal", prompt="Why does the retry not back off?")
        self.assertEqual(rc, 0, err)
        self.assertIn("old-review", sent, "the notes went to the peer")
        root = Path(self.tmp.name)
        with mock.patch.object(ledger, "STATE", root), mock.patch.object(ledger, "RUNS", root / "runs"):
            ledger.backfill()
        [row] = [r for r in ledger.rows() if r.get("type") == "run"]
        self.assertEqual((row["panel"], row["role"]), (None, None))
        [saved] = (root / "runs").glob("*.prompt.txt")                  # `learn` replays roots from the bare task
        self.assertEqual(_load_plan().bare_prompt(saved.read_text()).strip(), "Why does the retry not back off?")

    def test_a_refused_default_from_the_env_runs_the_peer_without_notes(self):
        # AGENT_BRIDGE_LIBRARY is a standing default, inherited by every panel and work run: where the policy does
        # not clear the shelf the run goes on without notes; only an explicit --library is refused (exit 9)
        self.allow({"defaults": {"allow_library": ["general"]}})
        rc, [sent], err = self.run_peer("personal:projects/x", from_env=True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.jotjam_calls(), [], "the library was not read")
        self.assertNotIn("NOTE-XYZ", sent)
        self.assertIn("personal:projects/x (from $AGENT_BRIDGE_LIBRARY)", err)
        self.assertIn("not sent", err)
        self.assertFalse([r for r in ledger.rows() if r.get("type") == "policy" and not r["allowed"]], "no denial")

    def test_the_env_default_never_reaches_a_remote_peer(self):
        self.allow({"defaults": {"allow_library": ["personal"]}})          # the shelf is cleared: the peer is not
        agent = runner.ADAPTERS["a2a"]
        o = argparse.Namespace(dir=str(self.repo), library="personal", library_from_env=True)
        err, named = io.StringIO(), {}
        with redirect_stderr(err):
            block = runner._library_block(agent, o, "q", named)
        self.assertEqual(block, "", "no notes, and the run goes on")
        self.assertEqual(self.jotjam_calls(), [], "the library was not read")
        self.assertIn("remote", err.getvalue())
        self.assertEqual(named, {}, "no denial is recorded for a default")

    def test_ask_agent_marks_the_env_default_and_still_refuses_the_flag(self):
        self.allow({"defaults": {"allow_library": ["general"]}})
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        env = dict(os.environ, HOME=str(home), USER="tester", AGENT_BRIDGE_POLICY=str(self.policy_path))

        def ask(*args: str, **extra: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, str(BIN / "ask-agent"), "claude", "-d", str(self.repo), "--no-board",
                                   "--ignore-quota", *args, "Why does the retry not back off?"],
                                  capture_output=True, text=True, env=dict(env, **extra), timeout=60)

        p = ask(AGENT_BRIDGE_LIBRARY="personal")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("(from $AGENT_BRIDGE_LIBRARY)", p.stderr)
        self.assertIn("not sent", p.stderr)
        p = ask("--library", "personal", AGENT_BRIDGE_LIBRARY="general")       # the flag wins, and is the user's ask
        self.assertEqual(p.returncode, core.POLICY_DENIED_RC, p.stderr)
        self.assertNotIn("from $AGENT_BRIDGE_LIBRARY", p.stderr)
        self.assertEqual(self.jotjam_calls(), [])

    def test_notes_that_push_the_prompt_past_its_cap_are_dropped_not_the_run(self):
        self.allow({"defaults": {"allow_library": ["personal"]}})
        rc, [bare], err = self.run_peer("", prompt="Why does the retry not back off?")
        self.assertEqual(rc, 0, err)
        cap = len(bare.encode()) + 200
        self.allow({"defaults": {"allow_library": ["personal"], "max_prompt_bytes": cap}})
        with mock.patch.dict(os.environ, {"JOTJAM_STUB_OUT": "NOTE-XYZ " * 600}):
            rc, prompts, err = self.run_peer("personal")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("NOTE-XYZ", prompts[-1])
        self.assertIn("notes dropped", err)
        self.assertIn("max_prompt_bytes", err)
        rc, prompts2, err = self.run_peer("personal", prompt="x" * (cap + 1))   # the task itself past the cap: refused
        self.assertEqual(rc, core.POLICY_DENIED_RC)
        self.assertEqual(len(prompts2), len(prompts), "no peer started")

    def test_a_dispatched_task_runs_without_reading_the_library(self):
        self.allow({"defaults": {"allow_library": ["personal"]}})
        with mock.patch.dict(os.environ, {core.TASK_VAR: "7"}):
            rc, [sent], err = self.run_peer("personal")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.jotjam_calls(), [])
        self.assertNotIn("NOTE-XYZ", sent)
        self.assertIn("[bridge] library:", err)

    def test_dirty_repo_files_attach_jotjam_impact_even_when_context_is_empty(self):
        self.allow({"defaults": {"allow_library": ["personal"]}})
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "folio.ts").write_text("export const x = 1;\n")
        with mock.patch.dict(os.environ, {
            "JOTJAM_STUB_RC": "2",
            "JOTJAM_STUB_IMPACT": "impact of file:src/folio.ts (1 notes): governing decision D1",
            "JOTJAM_STUB_IMPACT_RC": "0",
        }):
            rc, [sent], err = self.run_peer("personal:projects/x", prompt="review this diff")
        self.assertEqual(rc, 0, err)
        calls = self.jotjam_calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["argv"][:3], ["impact", "--in", "personal:projects/x"])
        self.assertIn("--file", calls[1]["argv"])
        self.assertIn("governing decision D1", sent)


if __name__ == "__main__":
    unittest.main()
