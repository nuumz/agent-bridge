"""bridge-work's fix loop: a finding that comes back unchanged after two red verifies hands the next round to the other
peer, with the failed attempt spelled out as something not to repeat."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
from bridgelib import ledger


def _load():
    loader = importlib.machinery.SourceFileLoader("bridge_work_mod", str(BIN / "bridge-work"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


import argparse
import json
import os
import re
import shlex
import subprocess
import tempfile
from unittest import mock

ROW_A = "| `src/x.py:12` | null check missing on `user` | high | yes | NPE on empty list |"
ROW_A2 = "| src/x.py:14 | Null check missing on user | high | yes | moved two lines |"
ROW_B = "| src/y.py:3 | wrong constant | low | yes | off by one |"


class Rounds(unittest.TestCase):
    def setUp(self):
        self.w = _load()

    def test_finding_key_ignores_line_case_and_punctuation(self):
        self.assertEqual(self.w.finding_key(ROW_A), self.w.finding_key(ROW_A2))
        self.assertNotEqual(self.w.finding_key(ROW_A), self.w.finding_key(ROW_B))
        self.assertEqual(self.w.finding_key(ROW_B), "src/y.py: wrong constant")
        self.assertEqual(self.w.repeated([ROW_A, ROW_B], [ROW_A2]), ["src/x.py: null check missing on user"])
        self.assertEqual(self.w.repeated([], [ROW_A]), [])

    def test_switch_needs_two_red_rounds_and_a_returning_finding(self):
        red_repeat = [{"verify_rc": 1, "repeat_findings": []}, {"verify_rc": 2, "repeat_findings": ["k"]}]
        self.assertTrue(self.w.should_switch(red_repeat))
        self.assertFalse(self.w.should_switch(red_repeat[1:]))                           # one round only
        self.assertFalse(self.w.should_switch([{"verify_rc": 0, "repeat_findings": []},
                                               {"verify_rc": 1, "repeat_findings": ["k"]}]))   # first was green
        self.assertFalse(self.w.should_switch([{"verify_rc": 1, "repeat_findings": []},
                                               {"verify_rc": 1, "repeat_findings": []}]))      # new findings each time
        self.assertFalse(self.w.should_switch([{"verify_rc": 1, "repeat_findings": ["k"]},
                                               {"impl_rc": 7, "impl": "quota"}]))               # no verify at all

    def test_next_hands_swaps_writer_and_reviewer(self):
        self.assertEqual(self.w.next_hands(["claude", "cursor"], "claude", "cursor"), ("cursor", "claude"))
        self.assertEqual(self.w.next_hands(["claude", "cursor", "copilot"], "claude", "copilot"), ("cursor", "copilot"))
        self.assertEqual(self.w.next_hands(["claude"], "claude", "claude"), ("claude", "claude"))   # nobody else

    def test_anti_pattern_block_quotes_the_failed_attempt(self):
        block = self.w.anti_pattern({"impl": "I added a try/except around the call.\nVERIFY: still red",
                                     "repeat_findings": ["src/x.py: null check missing on user"],
                                     "files": ["src/x.py"]}, "abcdef0123456789")
        lines = block.splitlines()
        self.assertTrue(lines[0].startswith("- already tried and FAILED"))
        self.assertEqual(lines[1], "    I added a try/except around the call.")               # quoted, never a header
        self.assertIn("findings that came back unchanged: src/x.py: null check missing on user", block)
        self.assertIn("`git checkout abcdef012345 -- src/x.py`", block)


class Loop(unittest.TestCase):
    """The round loop with scripted peers: a repeated finding after two red verifies hands round 3 to the other peer,
    once, and earns that round even with the default --rounds 2."""

    def run_loop(self, rounds: int, verify_rcs: list[int], reviews: list[str],
                 base_by_sha: bool = False) -> tuple[dict, list[str], str]:
        w = _load()
        calls: list[str] = []
        state = {"n": 0}

        def ask(peer, mode, cwd, prompt, timeout, conv, kind, peers=None):
            calls.append(f"{mode}:{peer}")
            if mode == "write":
                return 0, f"attempt by {peer}", "", peer
            i = min(state["n"], len(reviews) - 1)
            state["n"] += 1
            return 0, reviews[i], "", peer

        def verify(wt, cmd, timeout=600):
            return verify_rcs[min(state["n"], len(verify_rcs) - 1)], "tail"
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                   "GIT_COMMITTER_EMAIL": "t@t"}
            for cmd in (["git", "init", "-q", "-b", "main"], ["git", "commit", "-q", "--allow-empty", "-m", "base"]):
                subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True)
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
            o = argparse.Namespace(name="w", task="t", dir=str(repo), peers="claude,cursor", implementer=None,
                                   reviewer=None, base=head.strip() if base_by_sha else None, files="src/x.py",
                                   verify="true", agreement=None, rounds=rounds, timeout=5, skill="none", detach=False)
            with mock.patch.object(w, "WORK", Path(d) / "work"), mock.patch.object(w, "ask_with_fallback", ask), \
                    mock.patch.object(w, "verify", verify), mock.patch.object(w, "close_threads", lambda n: None), \
                    mock.patch.object(w, "touched", lambda wt, b: ["src/x.py"]), \
                    mock.patch.object(ledger, "LEDGER", Path(d) / "ledger.jsonl"), \
                    mock.patch("sys.stderr"), mock.patch("sys.stdout"):
                w.run(o)
            rounds_json = (Path(d) / "work" / "w" / "rounds.json").read_text()
            report = (Path(d) / "work" / "w" / "report.md").read_text()
            self.row = json.loads((Path(d) / "ledger.jsonl").read_text().splitlines()[-1])
            self.repo, self.base = repo.resolve(), head.strip()
        return {"rounds": json.loads(rounds_json)}, calls, report

    def test_switch_once_and_earn_the_round(self):
        red = "| file:line | finding | severity | must-fix | why |\n|---|---|---|---|---|\n| src/x.py:1 | null check missing | high | yes | boom |"
        got, calls, report = self.run_loop(2, [1, 1, 1], [red, red, red])
        self.assertEqual(calls, ["write:claude", "ask:cursor", "write:claude", "ask:cursor", "write:cursor", "ask:claude"])
        self.assertEqual([r["repeat_findings"] for r in got["rounds"]], [[], ["src/x.py: null check missing"],
                                                                        ["src/x.py: null check missing"]])
        self.assertIn("switched implementer: round 3: claude→cursor", report)
        self.assertIn("rounds: 3/3", report)

    def test_revise_verdict_without_a_row_sends_the_implementer_back_from_the_loop(self):
        # the loop must consume review_fixes (verdict-aware), not must_fix: a bare REVISE earns a second round
        got, calls, report = self.run_loop(2, [0, 0], ["NONE\nBRIDGE_VERDICT=REVISE", "NONE\nBRIDGE_VERDICT=APPROVE"])
        self.assertEqual(calls, ["write:claude", "ask:cursor", "write:claude", "ask:cursor"])
        self.assertEqual([r["verdict"] for r in got["rounds"]], ["REVISE", "APPROVE"])
        self.assertIn("BRIDGE_VERDICT=REVISE", got["rounds"][0]["must_fix"][0])
        self.assertEqual(got["rounds"][1]["must_fix"], [])
        self.assertIn("review verdict: APPROVE", report)
        self.assertIn("READY FOR REVIEW", report)

    def test_the_row_names_the_repo_base_worktree_and_each_touched_files_blob_for_learn(self):
        self.run_loop(2, [0], ["NONE\nBRIDGE_VERDICT=APPROVE"])
        self.assertEqual((self.row["repo"], self.row["base"]), (str(self.repo), self.base))
        self.assertEqual(self.row["worktree"], str(self.repo / ".claude" / "worktrees" / "bridge-w"))
        self.assertEqual(self.row["blobs"], {"src/x.py": None})       # the scripted peer wrote nothing: none left
        self.assertEqual(self.row["base_ref"], "main")

    def test_a_base_given_as_a_sha_records_no_branch_so_learn_reads_head(self):
        self.run_loop(2, [0], ["NONE\nBRIDGE_VERDICT=APPROVE"], base_by_sha=True)
        self.assertEqual(self.row["base"], self.base)
        self.assertIsNone(self.row["base_ref"])

    def test_no_switch_without_a_repeat_or_when_green(self):
        one = "| file:line | finding | severity | must-fix | why |\n|---|---|---|---|---|\n| src/x.py:1 | a | high | yes | x |"
        _got, calls, report = self.run_loop(2, [1, 0], [one, "NONE"])
        self.assertEqual(calls, ["write:claude", "ask:cursor", "write:claude", "ask:cursor"])
        self.assertIn("READY FOR REVIEW", report)
        self.assertNotIn("switched", report)


if __name__ == "__main__":
    unittest.main()


class EarlierAttempt(unittest.TestCase):
    """A second `bridge-work run <name>` finds the worktree of the first: what it carries is named to the implementer
    (files and diff, with the base to discard against), or discarded up front with --fresh."""

    ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}

    def git(self, cwd: Path, *a: str) -> str:
        return subprocess.run(["git", *a], cwd=cwd, env=self.ENV, check=True, capture_output=True, text=True).stdout

    def start(self, d: Path, fresh: bool, between=None):
        w = _load()
        repo = d / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "x.py").write_text("x = 1\n")
        (repo / ".gitignore").write_text(".claude/worktrees/\n")
        self.git(repo, "init", "-q")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-q", "-m", "base")
        base = self.git(repo, "rev-parse", "HEAD").strip()
        wt = repo / ".claude" / "worktrees" / "bridge-w"
        self.git(repo, "worktree", "add", "-q", "-b", "bridge/w", str(wt), base)
        (wt / "src" / "x.py").write_text("x = 2  # first attempt\n")                  # the earlier attempt
        (wt / "src" / "new.py").write_text("print('untracked from attempt one')\n")
        if between:                                                                     # what happened since run one
            between(repo, wt)
        prompts: list[str] = []

        def ask(peer, mode, cwd, prompt, timeout, conv, kind, peers=None):
            if mode == "write":
                prompts.append(prompt)
                return 0, "attempt", "", peer
            return 0, "NONE", "", peer
        o = argparse.Namespace(name="w", task="t", dir=str(repo), peers="claude,cursor", implementer=None,
                               reviewer=None, base=None, files="src/x.py,src/new.py", verify="true", agreement=None,
                               rounds=1, timeout=5, skill="none", detach=False, fresh=fresh)
        with mock.patch.object(w, "WORK", d / "work"), mock.patch.object(w, "ask_with_fallback", ask), \
                mock.patch.object(w, "verify", lambda wt, cmd, timeout=600: (0, "ok")), \
                mock.patch.object(w, "close_threads", lambda n: None), \
                mock.patch.object(ledger, "LEDGER", d / "ledger.jsonl"), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            rc = w.run(o)
        report = d / "work" / "w" / "report.md"
        return prompts[0] if prompts else "", report.read_text() if report.is_file() else "", wt, rc

    def test_the_implementer_is_told_its_time_limit_and_to_test_no_wider_than_verify(self):
        # a run killed at -t loses its work: the implementer must not spend it on a suite wider than --verify
        o = argparse.Namespace(name="w", task="t", verify="pytest -q tests/test_x.py", timeout=900)
        prompt = _load().write_prompt(o, ["src/x.py"], 1, "")
        self.assertIn("stopped at 900s", prompt)
        self.assertIn("never a broader suite", prompt)

    def test_the_implementer_is_told_what_the_worktree_carries(self):
        with tempfile.TemporaryDirectory() as d:
            prompt, report, wt, _ = self.start(Path(d), fresh=False)
            self.assertIn("earlier run left changes in this worktree", prompt)
            self.assertIn("src/x.py", prompt)
            self.assertIn("src/new.py", prompt)
            self.assertIn("git checkout", prompt)                                      # how to discard, with the base
            self.assertIn("earlier attempt: 2 file(s) carried", report)
            self.assertEqual((wt / "src" / "x.py").read_text(), "x = 2  # first attempt\n")   # nothing discarded

    def test_fresh_resets_the_worktree_to_base_first(self):
        with tempfile.TemporaryDirectory() as d:
            prompt, report, wt, _ = self.start(Path(d), fresh=True)
            self.assertNotIn("earlier run left changes", prompt)
            self.assertEqual((wt / "src" / "x.py").read_text(), "x = 1\n")
            self.assertFalse((wt / "src" / "new.py").exists())
            self.assertIn("earlier attempt: 2 file(s) discarded (--fresh)", report)

    def test_the_base_is_the_branch_point_even_after_main_moved_on(self):
        def main_moves(repo, wt):
            (repo / "src" / "y.py").write_text("y = 1\n")
            self.git(repo, "add", "src/y.py")
            self.git(repo, "commit", "-q", "-m", "main moved")
        with tempfile.TemporaryDirectory() as d:
            prompt, report, wt, _ = self.start(Path(d), fresh=False, between=main_moves)
            self.assertIn("2 file(s): src/new.py, src/x.py", prompt)                       # not main's y.py
            self.assertNotIn("y.py", prompt)

    def test_fresh_refuses_to_drop_commits_the_user_made_on_the_branch(self):
        def user_commits(repo, wt):
            self.git(wt, "add", "src/x.py")
            self.git(wt, "commit", "-q", "-m", "kept part of attempt one")
        with tempfile.TemporaryDirectory() as d:
            prompt, report, wt, rc = self.start(Path(d), fresh=True, between=user_commits)
            self.assertEqual(rc, 2)
            self.assertEqual(prompt, "")                                                     # no peer was spent
            self.assertEqual((wt / "src" / "x.py").read_text(), "x = 2  # first attempt\n")  # the commit stands
            self.assertTrue((wt / "src" / "new.py").exists())


def _review(*findings: str) -> str:
    rows = "".join(f"| src/x.py:1 | {f} | high | yes | x |\n" for f in findings)
    return "| file:line | finding | severity | must-fix | why |\n|---|---|---|---|---|\n" + rows


SETTLED = {"done": ["parser reads the header"], "remaining": ["the footer row"], "state": "verify red on one case",
           "next_step": "fix footer parsing in src/x.py"}


class Settle(unittest.TestCase):
    """`bridge-work --settle`: the last max(1, ceil(0.10 × rounds)) rounds are kept out of the write loop and, when the
    work is not READY, run the implementer as a new `-m plan` process that writes a settlement record."""

    def run_work(self, rounds: int, settle: bool, verify_rcs: list[int], reviews: list[str],
                 settle_replies: list[str] | None = None, settle_rc: int = 0,
                 write: list[tuple[int, str]] | None = None,
                 files: tuple[str, ...] = ("src/x.py",)) -> dict:
        w = _load()
        calls: list[dict] = []
        state = {"review": 0, "write": 0, "plan": 0}

        def ask(peer, mode, cwd, prompt, timeout, conv, kind, peers=None):
            calls.append({"mode": mode, "peer": peer, "conv": conv, "prompt": prompt, "kind": kind})
            if mode == "write":
                state["write"] += 1
                if write:
                    return (*write[min(state["write"], len(write)) - 1], "", peer)
                return 0, f"attempt {state['write']} by {peer}", "", peer
            if mode == "plan":
                replies = settle_replies or ["(no block)"]
                state["plan"] += 1
                return settle_rc, replies[min(state["plan"] - 1, len(replies) - 1)], "", peer
            i = min(state["review"], len(reviews) - 1)
            state["review"] += 1
            return 0, reviews[i], "", peer

        def verify(wt, cmd, timeout=600):
            return verify_rcs[min(state["write"] - 1, len(verify_rcs) - 1)], "verify tail: 1 failed"
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                   "GIT_COMMITTER_EMAIL": "t@t"}
            for cmd in (["git", "init", "-q"], ["git", "commit", "-q", "--allow-empty", "-m", "base"]):
                subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True)
            o = argparse.Namespace(name="w", task="parse the report file", dir=str(repo), peers="claude,cursor",
                                   implementer=None, reviewer=None, base=None, files="src/x.py", verify="true",
                                   agreement=None, rounds=rounds, timeout=5, skill="none", detach=False, settle=settle)
            led = Path(d) / "ledger.jsonl"
            with mock.patch.object(w, "WORK", Path(d) / "work"), mock.patch.object(w, "ask_with_fallback", ask), \
                    mock.patch.object(w, "verify", verify), mock.patch.object(w, "close_threads", lambda n: None), \
                    mock.patch.object(w, "touched", lambda wt, b: list(files)), \
                    mock.patch.object(ledger, "LEDGER", led), mock.patch("sys.stderr"), mock.patch("sys.stdout"):
                rc = w.run(o)
            out = Path(d) / "work" / "w"
            report = (out / "report.md").read_text() if (out / "report.md").is_file() else ""
            settlement = (json.loads((out / "settlement.json").read_text())
                          if (out / "settlement.json").is_file() else None)
            rows = [json.loads(ln) for ln in led.read_text().splitlines()] if led.is_file() else []
        return {"rc": rc, "calls": calls, "modes": [c["mode"] for c in calls], "report": report,
                "settlement": settlement, "work": [r for r in rows if r.get("type") == "work"]}

    def red(self, n: int) -> list[str]:
        return [_review(f"distinct finding {i}") for i in range(n)]          # new findings each round: no switch

    def test_the_reserve_comes_out_of_rounds(self):
        got = self.run_work(3, True, [1], self.red(3), [f"```json\n{json.dumps({'settlement': SETTLED})}\n```"])
        self.assertEqual(got["modes"], ["write", "ask", "write", "ask", "plan"])
        got = self.run_work(2, True, [1], self.red(2), [f"```json\n{json.dumps({'settlement': SETTLED})}\n```"])
        self.assertEqual(got["modes"], ["write", "ask", "plan"])
        got = self.run_work(20, True, [1], self.red(20), ["no block, twice"])      # ceil(0.10 × 20) = 2 settle rounds
        self.assertEqual(got["modes"], ["write", "ask"] * 18 + ["plan", "plan"])
        self.assertIn("rounds: 18/18", got["report"])
        # ceil(0.10 × rounds): 30 → 3, where float math gives 3.0000000000000004 → 4
        reserve = _load().settle_reserve
        self.assertEqual([reserve(r) for r in (2, 3, 10, 11, 20, 30, 70)], [1, 1, 1, 2, 2, 3, 7])

    def test_settle_with_fewer_than_two_rounds_is_a_usage_error(self):
        got = self.run_work(1, True, [1], self.red(1))
        self.assertEqual(got["rc"], 2)
        self.assertEqual(got["calls"], [], "no peer is spent on a run that has no write round")

    def test_a_switch_on_the_last_write_round_earns_no_round_past_the_reserve(self):
        same = _review("null check missing")
        block = f"```json\n{json.dumps({'settlement': SETTLED})}\n```"
        got = self.run_work(3, True, [1, 1, 1], [same, same, same], [block])
        self.assertEqual(got["modes"], ["write", "ask", "write", "ask", "plan"], "no third write round")
        self.assertEqual(sum(m in ("write", "plan") for m in got["modes"]), 3, "the implementer runs --rounds times")
        self.assertIn("switched implementer: round 3: claude→cursor", got["report"])
        self.assertEqual([c["peer"] for c in got["calls"] if c["mode"] == "plan"], ["cursor"],
                         "the switch still hands the role over: the settle round runs on the switched implementer")

    def test_a_parsed_first_settle_reply_ends_the_reserve(self):
        block = f"```json\n{json.dumps({'settlement': SETTLED})}\n```"
        got = self.run_work(20, True, [1], self.red(20), [block, "never asked"])
        self.assertEqual(got["modes"].count("plan"), 1, "a further reserved round runs only when no block parsed")
        self.assertEqual(got["settlement"], {"settlement": SETTLED})
        self.assertIn("settle: 1/2", got["report"])

    def test_the_settlement_is_the_last_json_block_even_after_other_fenced_code(self):
        w = _load()
        block = json.dumps({"settlement": SETTLED})
        quoted = "The failing case:\n```bash\nmvn -q test\n```\nand the trace:\n```text\nat X.y(X.java:3)\n```\n"
        self.assertEqual(w.parse_settlement(f"{quoted}Then:\n```json\n{block}\n```\n"), SETTLED)
        self.assertEqual(w.parse_settlement(f"```JSON\n{block}\n```"), SETTLED, "the tag is case-insensitive")
        self.assertEqual(w.parse_settlement(f"  ```json\n  {block}\n  ```\n"), SETTLED, "an indented block")
        self.assertIsNone(w.parse_settlement(f"```bash\necho {block}\n```\n"), "a shell block is never the record")
        self.assertIsNone(w.parse_settlement(f"```json\n{block}\n```\n```json\n{{\"settlement\": [\n```\n"),
                          "an earlier block never stands in for a broken last one")

    def test_an_implementer_that_asked_back_or_changed_nothing_is_never_ready(self):
        approve = ["NONE\nBRIDGE_VERDICT=APPROVE"]                       # a weak verify passes and the review approves
        asked = self.run_work(1, False, [0], approve, write=[(5, "[[ASK]] which file holds the parser?")], files=())
        self.assertIn("NOT DONE — the implementer asked back", asked["report"])
        self.assertIn("which file holds the parser?", asked["report"])
        self.assertFalse(asked["work"][0]["ok"])
        self.assertNotEqual(asked["rc"], 0)
        edited = self.run_work(1, False, [0], approve, write=[(5, "done\n[[ASK]] keep the old flag?")])
        self.assertIn("NOT DONE — the implementer asked back", edited["report"])   # a change with an open question
        empty = self.run_work(1, False, [0], approve, files=())
        self.assertIn("NOT DONE — nothing changed", empty["report"])
        self.assertFalse(empty["work"][0]["ok"])
        self.assertIs(empty["work"][0]["unchanged"], True)          # bridge-plan reads it: the user accepts or drops
        self.assertIs(edited["work"][0]["unchanged"], False)
        # green verify + must-fix in round 1, then the implementer fails in round 2: the must-fix is still open
        failed = self.run_work(2, False, [0], [_review("distinct finding 0")], write=[(0, "attempt 1"), (1, "quota")])
        self.assertNotIn("READY FOR REVIEW", failed["report"])
        self.assertFalse(failed["work"][0]["ok"])

    def test_ready_after_the_write_rounds_skips_the_settle_round(self):
        got = self.run_work(3, True, [0], ["NONE\nBRIDGE_VERDICT=APPROVE"])
        self.assertEqual(got["modes"], ["write", "ask"])
        self.assertIsNone(got["settlement"])
        self.assertIn("READY FOR REVIEW", got["report"])
        self.assertNotIn("## Settlement", got["report"])

    def test_not_ready_runs_one_plan_mode_settle_round_and_records_it(self):
        reply = f"Here is where it stands.\n\n```json\n{json.dumps({'settlement': SETTLED})}\n```\n"
        got = self.run_work(3, True, [1], self.red(3), [reply])
        [settle] = [c for c in got["calls"] if c["mode"] == "plan"]
        self.assertEqual(settle["conv"], "work-w-impl", "the implementer's own thread, in a new process")
        self.assertEqual(settle["peer"], "claude")
        for part in ("parse the report file", "verify tail: 1 failed", '"settlement"', "next_step"):
            self.assertIn(part, settle["prompt"])
        self.assertEqual(got["settlement"], {"settlement": SETTLED})
        self.assertIs(got["work"][-1]["settled"], True)
        self.assertFalse(got["work"][-1]["ok"])
        self.assertIn("## Settlement", got["report"])
        self.assertIn("the footer row", got["report"])
        self.assertIn("NOT DONE", got["report"].splitlines()[0], "a settle round with rc 0 never makes the work READY")
        self.assertEqual(got["rc"], 1)

    def test_a_settle_reply_without_a_usable_block_keeps_the_raw_tail(self):
        long = "x" * 2000 + " the end"
        broken_last = (f"```json\n{json.dumps({'settlement': SETTLED})}\n```\nthen again:\n"
                       '```json\n{"settlement": {"done": [\n```\n')
        for reply in (long, broken_last, '```json\n{"settlement": "all done"}\n```'):
            with self.subTest(reply=reply[-40:]):
                got = self.run_work(2, True, [1], self.red(2), [reply])
                self.assertEqual(got["settlement"], {"settlement": None, "raw_tail": reply[-1500:]})
                self.assertIs(got["work"][-1]["settled"], False)
                self.assertIn("## Settlement", got["report"])

    def test_without_settle_the_run_is_unchanged(self):
        got = self.run_work(2, False, [1], self.red(2))
        self.assertEqual(got["modes"], ["write", "ask", "write", "ask"])
        self.assertIsNone(got["settlement"])
        self.assertNotIn("settled", got["work"][-1])
        self.assertNotIn("## Settlement", got["report"])


class ResumeLine(unittest.TestCase):
    """The resume line a failed implementer run printed reaches the report's "How to take it", naming the peer that
    actually ran — the fallback one when the implementer fell back. Real ask-agent runs against tests/fakebin
    stubs."""

    def test_a_fallen_back_implementer_that_failed_is_resumable_from_the_report(self):
        fakebin = Path(__file__).resolve().parent / "fakebin"
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bindir = root / "bin"
            bindir.mkdir()
            for f in ("claude", "_fakebin.py"):
                (bindir / f).write_text((fakebin / f).read_text())
            (bindir / "fixtures").mkdir()
            (bindir / "fixtures" / "claude.jsonl").write_text((fakebin / "fixtures" / "claude.jsonl").read_text())
            # copilot is out of quota: the implementer step falls back to claude, which dies after its first event
            (bindir / "copilot").write_text("#!/bin/sh\necho 'You have exceeded your monthly quota of premium "
                                            "requests.' >&2\nexit 1\n")
            for f in ("claude", "copilot"):
                (bindir / f).chmod(0o755)
            repo = root / "repo"
            repo.mkdir()
            git_env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                       "GIT_COMMITTER_EMAIL": "t@t"}
            for cmd in (["git", "init", "-q"], ["git", "commit", "-q", "--allow-empty", "-m", "base"]):
                subprocess.run(cmd, cwd=repo, env={**os.environ, **git_env}, check=True, capture_output=True)
            (root / "home").mkdir()
            env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_BRIDGE_", "FAKEBIN_"))}
            env.update(git_env, PATH=f"{bindir}{os.pathsep}{env.get('PATH', '')}", HOME=str(root / "home"),
                       USER="tester", FAKEBIN_EXIT="1", FAKEBIN_LOG=str(root / "calls.jsonl"),
                       FAKEBIN_STDOUT='{"type":"system","subtype":"init","session_id":"fb-claude-part"}\n')
            w = _load()
            o = argparse.Namespace(name="w", task="t", dir=str(repo), peers="copilot,claude", implementer="copilot",
                                   reviewer="claude", base=None, files="src/x.py", verify="true", agreement=None,
                                   rounds=2, timeout=60, skill="none", detach=False)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(w, "WORK", root / "work"), \
                    mock.patch.object(w, "close_threads", lambda n: None), \
                    mock.patch.object(ledger, "LEDGER", root / "ledger.jsonl"), \
                    mock.patch("sys.stderr"), mock.patch("sys.stdout"):
                rc = w.run(o)
            report = (root / "work" / "w" / "report.md").read_text()
        self.assertEqual(rc, 1)
        self.assertIn("copilot→claude", report)
        take = report.split("## How to take it", 1)[1]
        wt = re.search(r"worktree: `([^`]+)`", report).group(1)
        # the dir and mode the implementer ran in: a session is kept per working dir, and the user is not there
        # the run's effective depth travels with it, so the resumed turn keeps its model and effort
        self.assertIn(f"ask-agent claude -d {shlex.quote(wt)} -m write --depth standard --session fb-claude-part",
                      take)
        self.assertNotIn("ask-agent copilot", take)
