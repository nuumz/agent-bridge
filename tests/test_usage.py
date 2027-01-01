"""`bridge-plan usage`: each vendor's own figure, dated, or `unknown` — never a guess."""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin"
FAKEBIN = Path(__file__).resolve().parent / "fakebin"

# `claude -p /usage --output-format json`, Claude Code 2026-12-31 (the advice under the limits shortened)
REPORT = ("You are currently using your subscription to power your Claude Code usage\n\n"
          "Current week (all models): {used}% used · day 1 of 7 · resets Jan 7, 2027 at 5am (Asia/Bangkok)\n"
          "Current week (Fable): 0% used · resets Jan 7, 2027 at 5am (Asia/Bangkok)\n\n"
          "Last 24h · 2792 requests · 52 sessions\n  83%  Review sessions active over many hours\n")


def iso(at: float) -> str:
    return dt.datetime.fromtimestamp(at, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Usage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home, self.bindir, self.calls = root / "home", root / "bin", root / "calls.jsonl"
        self.runs = self.home / ".agent-bridge" / "state" / "runs"
        self.runs.mkdir(parents=True)
        shutil.copytree(FAKEBIN, self.bindir, ignore=shutil.ignore_patterns("__pycache__"))
        (self.bindir / "claude").chmod(0o755)
        self.now = time.time()

    def usage(self, *args: str, said: dict | None = None, **extra: str) -> subprocess.CompletedProcess:
        said = {"result": REPORT.format(used=16), "local_command": "usage"} if said is None else said
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_BRIDGE_", "FAKEBIN_"))}
        env.update(HOME=str(self.home), PATH=f"{self.bindir}{os.pathsep}{env.get('PATH', '')}",
                   FAKEBIN_LOG=str(self.calls), FAKEBIN_STDOUT=json.dumps({"type": "result", **said}), **extra)
        return subprocess.run([sys.executable, str(BIN / "bridge-plan"), "usage", *args], capture_output=True,
                              text=True, env=env, cwd=str(self.home), timeout=60)

    def snapshot(self, name: str, at: float, used: int, *, reset: float | None = None) -> None:
        """A refused call as Copilot CLI logs it, with the two unlimited entries it also carries."""
        reset = self.now + 86400 if reset is None else reset
        free = {"isUnlimitedEntitlement": True, "entitlementRequests": -1, "usedRequests": 0,
                "remainingPercentage": 100, "resetDate": iso(reset)}
        paid = {"isUnlimitedEntitlement": False, "entitlementRequests": 20000, "usedRequests": used,
                "remainingPercentage": 100 - used / 200, "resetDate": iso(reset)}
        event = {"type": "model.call_failure", "timestamp": iso(at), "data": {"statusCode": 402, "quotaSnapshots": {
            "chat": free, "premium_interactions": paid, "completions": free}}}
        (self.runs / f"{name}-copilot.json").write_text(json.dumps(event) + '\n{"type":"result","quotaSnapshots"\n')

    def ledger(self, *rows: dict) -> None:
        (self.runs.parent / "ledger.jsonl").write_text("".join(json.dumps({"type": "run", **r}) + "\n" for r in rows))

    def line(self, out: str, text: str) -> str:
        found = [ln for ln in out.splitlines() if text in ln]
        self.assertEqual(len(found), 1, out)
        return found[0]

    def test_claude_is_asked_with_its_own_command_and_every_window_is_shown(self):
        p = self.usage()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRegex(self.line(p.stdout, "week (all models)"), r"claude .* 16% .*Jan 7, 2027 at 5am \(Asia")
        self.assertRegex(self.line(p.stdout, "week (Fable)"), r" 0% ")
        self.assertNotIn("83%", p.stdout, "the advice under the limits is not a limit")
        self.assertNotIn("⚠", p.stdout)
        [call] = [json.loads(ln) for ln in self.calls.read_text().splitlines()]
        self.assertEqual(call["argv"][:2], ["-p", "/usage"])

    def test_the_warning_starts_at_80_percent(self):
        for used, warned in ((79, False), (80, True)):
            with self.subTest(used):
                out = self.usage(said={"result": REPORT.format(used=used), "local_command": "usage"}).stdout
                self.assertEqual(f"⚠ claude: week (all models) at {used}%" in out, warned, out)

    def test_claude_without_a_reading_is_unknown(self):
        cases = {"a model answered the text": ({"result": REPORT.format(used=16)}, {}),
                 "the CLI failed": ({"result": REPORT.format(used=16), "local_command": "usage"},
                                    {"FAKEBIN_EXIT": "1"}),
                 "no limit named": ({"result": "You are using an API key", "local_command": "usage"}, {})}
        for case, (said, extra) in cases.items():
            with self.subTest(case):
                p = self.usage(said=said, **extra)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertRegex(p.stdout, r"claude +unknown — ")

    def test_a_limit_line_without_a_percentage_is_shown_as_unknown(self):
        text = "Current session: unavailable\n" + REPORT.format(used=16)
        out = self.usage(said={"result": text, "local_command": "usage"}).stdout
        self.assertRegex(self.line(out, " session "), r"claude +session +unknown")
        self.assertRegex(self.line(out, "week (all models)"), " 16% ")

    def test_policy_deny_starts_nothing(self):
        (self.home / ".agent-bridge" / "policy.json").write_text(json.dumps({"defaults": {"deny_peers": ["claude"]}}))
        p = self.usage()
        self.assertRegex(p.stdout, r"claude +unknown — policy denied")
        self.assertFalse(self.calls.exists())

    def test_copilot_shows_the_newest_reading_by_event_time_and_what_it_misses(self):
        self.snapshot("20261231-100000-1", self.now - 60, 17000)       # started first, refused last
        self.snapshot("20261231-110000-2", self.now - 600, 9000)
        self.ledger({"peer": "copilot", "rc": 0, "ts": int(self.now - 300)},
                    {"peer": "copilot", "rc": 0, "ts": int(self.now - 5)},
                    {"peer": "copilot", "rc": 1, "ts": int(self.now - 4)})
        out = self.usage().stdout
        self.assertRegex(self.line(out, "17,000 / 20,000"), r"copilot +premium interactions +85%")
        self.assertIn("1 completed bridge runs since then", out)
        self.assertIn("⚠ copilot: premium interactions at 85%", out)
        self.assertNotIn("completions", out, "an unlimited entry has no ceiling to show")

    def test_copilot_without_a_current_reading_is_unknown(self):
        self.assertRegex(self.usage().stdout, r"copilot +unknown — no Copilot run")
        self.snapshot("20261130-100000-1", self.now - 7200, 20000, reset=self.now - 3600)
        out = self.usage().stdout
        self.assertRegex(out, r"copilot +unknown — last reading .* that period ended")
        self.assertNotIn("⚠", out, "the old period's 100% says nothing about this one")

    def test_an_unreadable_copilot_ceiling_beside_a_readable_one_is_unknown(self):
        self.snapshot("20261231-100000-1", self.now - 60, 5000)
        log = self.runs / "20261231-100000-1-copilot.json"
        event, rest = log.read_text().split("\n", 1)
        event = json.loads(event)
        event["data"]["quotaSnapshots"]["weekly_limit"] = {"remainingPercentage": 10}
        event["data"]["quotaSnapshots"]["session_limit"] = None
        log.write_text(json.dumps(event) + "\n" + rest)
        out = self.usage().stdout
        self.assertIn(" 25% ", self.line(out, "premium interactions"))
        for label in ("weekly limit", "session limit"):
            self.assertRegex(self.line(out, label), " unknown ")

    def test_a_copilot_reading_just_under_80_is_not_shown_as_80(self):
        self.snapshot("20261231-100000-1", self.now - 60, 15920)
        out = self.usage().stdout
        self.assertIn(" 79% ", self.line(out, "15,920 / 20,000"))
        self.assertNotIn("⚠", out)

    def test_credits_count_a_resumed_session_once(self):
        self.ledger(*({"peer": "copilot", "rc": 0, "ts": int(self.now), "session": s, "ai_credits_session": n}
                      for s, n in (("a", 100), ("a", 250), ("b", 50))))
        self.assertRegex(self.usage().stdout, r"copilot +3 +- +- +300\n")
        self.ledger(*({"peer": "copilot", "rc": 0, "ts": int(self.now - age * 86400), "session": "a",
                       "ai_credits_session": n} for age, n in ((9, 250), (0, 300))))
        self.assertRegex(self.usage("--days", "7").stdout, r"copilot +1 +- +- +50\n")

    def test_the_bridge_table_counts_the_window_only_and_other_peers_are_named(self):
        self.ledger({"peer": "claude", "rc": 0, "ts": int(self.now), "tokens_out": 1500, "cost": 1.25},
                    {"peer": "claude", "rc": 0, "ts": int(self.now), "tokens_out": "?", "cost": None},
                    {"peer": "claude", "rc": 0, "ts": int(self.now - 9 * 86400), "tokens_out": 9, "cost": 9},
                    {"peer": "codex", "rc": 0, "ts": int(self.now)})
        out = self.usage("--days", "7").stdout
        self.assertRegex(out, r"claude +2 +1,500 +1\.25 +-\n")
        self.assertRegex(out, r"codex +unknown — ")

    def test_a_marked_peer_is_named(self):
        quota = self.runs.parent / "quota"
        quota.mkdir()
        (quota / "copilot.json").write_text(json.dumps(
            {"at": int(self.now), "until": int(self.now) + 900, "line": "x"}))
        self.assertIn("⚠ copilot is out of quota", self.usage().stdout)

    def test_refused_inside_a_bridged_run(self):
        p = self.usage(AGENT_BRIDGE_HOP="1")
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
