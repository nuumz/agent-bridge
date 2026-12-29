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


class LoopCase(unittest.TestCase):
    """The round loop with scripted peers: a repeated finding after two red verifies hands round 3 to the other peer,
    once, and earns that round even with the default --rounds 2."""

    def run_loop(self, rounds: int, verify_rcs: list[int], reviews: list[str],
                 base_by_sha: bool = False, note: str = "",
                 then: list[str] | None = None) -> tuple[dict, list[str], str]:
        w = _load()
        calls: list[str] = []
        self.prompts: list[str] = []
        state = {"n": 0}

        def ask(peer, mode, cwd, prompt, timeout, conv, kind, peers=None):
            calls.append(f"{mode}:{peer}")
            self.prompts.append(prompt)
            if mode == "write":
                return 0, note or f"attempt by {peer}", "", peer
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
                if then is not None:                    # the same name again: the plan's retry of a failed item
                    reviews, state["n"] = then, 0
                    w.run(o)
            rounds_json = (Path(d) / "work" / "w" / "rounds.json").read_text()
            report = (Path(d) / "work" / "w" / "report.md").read_text()
            self.row = json.loads((Path(d) / "ledger.jsonl").read_text().splitlines()[-1])
            self.repo, self.base = repo.resolve(), head.strip()
        return {"rounds": json.loads(rounds_json)}, calls, report


class Loop(LoopCase):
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
        got, calls, report = self.run_loop(2, [0, 0], ["NONE\nBRIDGE_VERDICT=REVISE", ANSWERED])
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
        _got, calls, report = self.run_loop(2, [1, 0], [one, ANSWERED])
        self.assertEqual(calls, ["write:claude", "ask:cursor", "write:claude", "ask:cursor"])
        self.assertIn("READY FOR REVIEW", report)
        self.assertNotIn("switched", report)


HEAD = "| file:line | finding | severity | must-fix | why |\n|---|---|---|---|---|\n"
ANSWERED = HEAD + "| src/x.py:1 | OPEN-1: closed | low | no | y |\n| src/job.py:9 | OPEN-2: closed | low | no | y |" \
    "\nBRIDGE_VERDICT=APPROVE"
OUTSIDE = "| src/job.py:9 | out-of-agreement: the job still skips these rows | high | yes | any pending row |"


TEST_AGAIN = ("| src/x.py:4 | test again: a reversal of a transfer paid at the old fee | low | no "
              "| read: a wrong refund in the daily report |")
NOTE = ("FILES CHANGED\n- src/x.py\n\nWHAT CHANGED\nthe fee table\n\n"
        "**IMPACT:** reversals and settlement read the fee\n- not tested: a month already settled\n\n"
        "VERIFY\nok\n\nOPEN\nnone")


class ToTestAgain(LoopCase):
    """A run that is READY still says what no test covers: the reviewer's rows and the implementer's own account."""

    def test_the_report_and_the_ledger_carry_what_was_left_untested(self):
        _got, _calls, report = self.run_loop(2, [0], [HEAD + TEST_AGAIN + "\nBRIDGE_VERDICT=APPROVE"], note=NOTE)
        self.assertIn("READY FOR REVIEW", report.splitlines()[0])
        result = report.split("## Result")[1].split("## Review")[0]                  # the part bridge-plan reads
        self.assertIn("**to test again** (1 row(s) the reviews left: flows no test covers)", result)
        self.assertIn("each of those five labels as written and heading its own line", self.prompts[0])
        self.assertIn(TEST_AGAIN, report.split("### to test again")[1].split("###")[0])
        impact = report.split("### impact (implementer's note)")[1].split("## Implementer's last note")[0]
        self.assertIn("    reversals and settlement read the fee\n    - not tested: a month already settled", impact)
        self.assertNotIn("VERIFY", impact)
        self.assertEqual((self.row["ok"], self.row["test_again"]), (True, 1))

    def test_a_run_with_nothing_left_untested_says_nothing(self):
        _got, _calls, report = self.run_loop(2, [0], ["NONE\nBRIDGE_VERDICT=APPROVE"])
        self.assertNotIn("to test again", report)
        self.assertNotIn("### impact", report)
        self.assertEqual(self.row["test_again"], 0)

    def test_only_a_row_that_holds_nothing_open_is_listed(self):
        w = _load()
        yes = "| src/x.py:4 | test again: the fixed path has no test | high | yes | read |"
        numbered = "| src/x.py:9 | OPEN-1: test again: the job | low | no | read |"
        closes = "| src/x.py:9 | test again: OPEN-2: closed, the retry has no test | low | no | read |"
        outside = "| src/job.py:9 | out-of-agreement: test again: the settlement job | medium | no | read |"
        review = HEAD + "\n".join([TEST_AGAIN, yes, numbered, closes, outside, "| src/x.py:1 | a nit | low | no | y |",
                                   "| src/job.py:2 | out-of-agreement: the job is not tested again | low | no | y |"])
        self.assertEqual(w.untested_rows(review), [TEST_AGAIN, numbered, closes, outside])

    def test_a_row_an_earlier_review_left_is_kept_when_the_last_one_only_answers_its_open_rows(self):
        first = HEAD + "| src/x.py:1 | a | high | yes | x |\n" + TEST_AGAIN + "\nBRIDGE_VERDICT=REVISE"
        last = HEAD + "| src/x.py:1 | OPEN-1: closed | low | no | y |\nBRIDGE_VERDICT=APPROVE"
        _got, _calls, report = self.run_loop(2, [0, 0], [first, last], note=NOTE)
        self.assertIn("READY FOR REVIEW", report.splitlines()[0])
        self.assertIn(TEST_AGAIN, report.split("### to test again")[1].split("###")[0])
        self.assertEqual(self.row["test_again"], 1)

    def test_a_row_said_again_on_another_line_is_one_row(self):
        first = HEAD + "| src/x.py:1 | a | high | yes | x |\n" + TEST_AGAIN + "\nBRIDGE_VERDICT=REVISE"
        last = HEAD + "| src/x.py:1 | OPEN-1: closed | low | no | y |\n" + TEST_AGAIN.replace("x.py:4", "x.py:9")
        self.run_loop(2, [0, 0], [first, last + "\nBRIDGE_VERDICT=APPROVE"])
        self.assertEqual(self.row["test_again"], 1)

    def test_a_second_run_under_the_name_keeps_the_rows_the_first_left(self):
        first = HEAD + "| src/x.py:1 | a | high | yes | x |\n" + TEST_AGAIN + "\nBRIDGE_VERDICT=REVISE"
        last = HEAD + "| src/x.py:1 | OPEN-1: closed | low | no | y |\nBRIDGE_VERDICT=APPROVE"
        _got, _calls, report = self.run_loop(1, [0], [first], then=[last])
        self.assertIn("READY FOR REVIEW", report.splitlines()[0])
        self.assertIn(TEST_AGAIN, report.split("### to test again")[1].split("###")[0])
        self.assertEqual(self.row["test_again"], 1)

    def test_an_impact_part_with_headings_of_its_own_stays_one_section(self):
        note = "## What changed\nx\n## Impact\n### Callers\n- refund.py\n# not tested\n- a settled month\n## Verify\nok"
        _got, _calls, report = self.run_loop(2, [0], ["NONE\nBRIDGE_VERDICT=APPROVE"], note=note)
        impact = report.split("### impact (implementer's note)")[1].split("## Implementer's last note")[0]
        self.assertIn("- a settled month", impact)
        self.assertEqual([ln for ln in impact.splitlines() if ln.startswith("#")], [])     # quoted, never a header

    def test_the_impact_part_is_found_under_the_headings_models_write(self):
        w = _load()
        self.assertEqual(w.impact_of("## What changed\nx\n## Impact\n- the job reads it\n## Verify\nok"),
                         "- the job reads it")
        self.assertEqual(w.impact_of("- WHAT CHANGED: x\n- IMPACT: the job reads it\n- VERIFY: ok\n- OPEN: none"),
                         "the job reads it")
        self.assertEqual(w.impact_of("the impact is small and the verify step is green"), "")
        for said, then in (("3. IMPACT: the job reads it", "4. VERIFY: ok"),
                           ("**Impact:** the job reads it", "**Verify:** ok"),
                           ("3) **IMPACT**\nthe job reads it", "4) **VERIFY**\nok"),
                           ("Impact: the job reads it", "Verify: ok"),
                           ("IMPACT (of the whole change, not this round alone): the job reads it", "VERIFY\nok")):
            self.assertEqual(w.impact_of(f"WHAT CHANGED\nx\n{said}\n{then}"), "the job reads it", said)
        # a line that only looks like a label stays in the part: the account is never cut at it
        body = ("- the pool\nOPEN connections are reused, must stay\n- VERIFY the job by hand after merge\n"
                "OPEN-1 from the review is closed\n- `verify(wt, cmd)` is called by the lease\n"
                "open(path) is not closed\nVerify: by hand\n- Open: the retry\n"
                "Open (2 files) still read the old column\n- not tested: failover")
        self.assertEqual(w.impact_of(f"IMPACT\n{body}\nVERIFY\nok\nOPEN\n- Impact: none known"), body)


class OutsideTheSet(LoopCase):
    """A finding in a file nobody may write is never sent back, and never lets the run end as done."""

    def test_a_task_left_open_outside_the_files_is_not_ready_and_costs_no_round(self):
        got, calls, report = self.run_loop(2, [0], [HEAD + OUTSIDE + "\nBRIDGE_VERDICT=REVISE"])
        self.assertEqual(calls, ["write:claude", "ask:cursor"])
        self.assertEqual((got["rounds"][0]["must_fix"], got["rounds"][0]["still_open"]), ([], [OUTSIDE]))
        self.assertIn("NOT DONE — still open outside the agreed files", report.splitlines()[0])
        self.assertIn("--files src/x.py,src/job.py`", report)
        result = report.split("## Result")[1].split("## Review")[0]                  # the part bridge-plan reads
        self.assertIn("(1 finding(s)): src/job.py", result)
        self.assertIn(OUTSIDE, report.split("### still open outside the agreed files")[1])
        self.assertEqual((self.row["ok"], self.row["needs_files"]), (False, ["src/job.py"]))

    def test_the_files_line_is_safe_to_paste(self):
        got = _load().outside_section("w", ["src/*.py"], [OUTSIDE], ["a';rm -r x.py"])
        self.assertIn("--files " + shlex.quote("src/*.py,a';rm -r x.py"), got)

    def test_the_row_decides_even_under_an_approve_line(self):
        _got, _calls, report = self.run_loop(1, [0], [HEAD + OUTSIDE + "\nBRIDGE_VERDICT=APPROVE"])
        self.assertIn("NOT DONE", report.splitlines()[0])

    def test_a_note_outside_the_files_leaves_the_run_ready(self):
        note = OUTSIDE.replace("| high | yes |", "| low | no |")
        _got, _calls, report = self.run_loop(2, [0], [HEAD + note + "\nBRIDGE_VERDICT=APPROVE"])
        self.assertIn("READY FOR REVIEW", report.splitlines()[0])
        self.assertEqual(self.row["needs_files"], [])

    def test_only_what_the_implementer_may_touch_goes_back(self):
        both = HEAD + ROW_A2 + "\n" + OUTSIDE + "\nBRIDGE_VERDICT=REVISE"
        got, calls, _report = self.run_loop(2, [0], [both, HEAD + OUTSIDE + "\nBRIDGE_VERDICT=REVISE"])
        self.assertEqual(len(calls), 4)
        self.assertEqual(got["rounds"][0]["must_fix"], [ROW_A2])
        self.assertNotIn("src/job.py", self.prompts[2])

    def test_a_cell_that_names_no_file_goes_to_the_implementer(self):
        row = OUTSIDE.replace("src/job.py:9", "(general)")
        got, calls, report = self.run_loop(2, [0], [HEAD + row + "\nBRIDGE_VERDICT=REVISE"])
        self.assertEqual((len(calls), got["rounds"][0]["must_fix"]), (4, [row]))
        self.assertIn("NOT DONE", report.splitlines()[0])
        self.assertEqual(self.row["open_outside"], 0)


class ReviewRows(unittest.TestCase):
    """What a row says must survive how a model dresses it."""

    def setUp(self):
        self.w = _load()
        self.tree = ["src/x.py", "src/a.py", "src/job.py", "src/utils.py", "utils.py", "pom.xml", "module/pom.xml"]

    def test_a_must_fix_row_counts_however_it_is_written(self):
        for row in ("| a.py:1 | f | high | **yes** | y |", "| a.py:1 | f | high | yes (blocking) | y |",
                    "| a.py:1 | f | high | ใช่ | y |", "| a.py:1 | must-fix: any row | high | yes | must-fix |",
                    "a.py:1 | f | high | Yes | y", "| a.py:1 | a || b | high | yes | y |",
                    "| a.py:1 | f | high | must-fix=yes | y |", "| a.py:1 | f | 🔴 high | ✅ yes | y |",
                    "| a.py:1 | f | high | [yes] | y |", "| a.py:1 | f | high | Y | y |",
                    "| a.py:1 | a | b | high | yes |", "| a.py:1 | f | high | ? | y |",
                    "| a.py:1 | f | high | not fixed | y |", "| a.py:1 | f | ปานกลาง | ✅ yes | y |",
                    "| a.py:1 | f | high | ไม่ผ่าน | y |", "| a.py:1 | f | blocker | must-fix=yes | y |",
                    "| a.py:1 | f | - | still open | y |",
                    "| a.py:1 | f | high | must-fix | y |"):
            self.assertEqual(self.w.must_fix_rows(HEAD + row), [row], row)
        for row in ("| a.py:1 | f | high | no | yes, but another cause |", "| a.py:1 | f | low | ไม่ใช่ | y |",
                    "| a.py:1 | a | b | low | no | yes, harmless |", "| a.py:1 | f | low | **no** | y |",
                    "| a.py:1 | f | low | must-fix=no | y |", "| a.py:1 | f | low | no (pre-existing) | y |",
                    "| a.py:1 | f | low | ไม่ต้องแก้ | y |", "| a.py:1 | f | low | no ✅ | y |",
                    "| a.py:1 | f | low | [no] | y |", "| a.py:1 | f | - | no | yes, the guard covers it |", "|---|---|---|---|---|",
                    "file:line | finding | severity (high/medium/low) | must-fix (yes/no) | why"):
            self.assertEqual(self.w.must_fix_rows(HEAD + row), [], row)

    def test_the_cited_file_is_its_path_in_the_repo(self):
        for cell, want in {
            "src/x.py:3": "src/x.py", "`src/x.py`:3": "src/x.py", "**src/x.py:3**": "src/x.py",
            "src/x.py:L3": "src/x.py", "src/x.py (line 3)": "src/x.py", "[x](src/x.py#L3)": "src/x.py",
            "x.py:3": "src/x.py", "/repo/wt/src/a.py:3": "src/a.py", "/repo/src/a.py:3": "src/a.py",
            "module/pom.xml:3": "module/pom.xml", "utils.py:3": "utils.py", "src/new.py:1": "src/new.py",
            "src/job.py line 9": "src/job.py", "job.py, line 9": "src/job.py", "src/job.py - run()": "src/job.py",
            "src/job.py:run()": "src/job.py", "./src/x.py:3": "src/x.py", "b/src/x.py:3": "src/x.py",
            "src/x.py::run": "src/x.py", "TopupService.hold()": "", "src/x.py:1, src/job.py:2": "src/job.py",
            "(general)": "", "-": "", "N/A": "", "": "", "the nightly job": "",
            "/specs/rules.md:3": "/specs/rules.md", "../../src/job.py:3": "../../src/job.py",
        }.items():
            got = self.w.cited_file(f"| {cell} | f | high | yes | y |", self.tree, ("/repo/wt", "/repo"))
            self.assertEqual(got, want, cell)

    def test_a_name_several_files_share_is_the_touched_one(self):
        row, tree = "| index.ts:3 | f | high | yes | y |", ["a/index.ts", "b/index.ts"]
        self.assertEqual(self.w.split_must_fix(row, ["a/index.ts"], ["a/index.ts"], tree), ([row], []))

    def test_a_verdict_with_full_rows_is_a_review_without_the_separator_line(self):
        rows = "file:line | finding | severity | must-fix | why\nsrc/x.py:1 | f | low | no | y\n"
        self.assertTrue(self.w.review_valid(0, rows + "BRIDGE_VERDICT=APPROVE"))
        self.assertFalse(self.w.review_valid(0, rows))

    def test_a_same_named_file_elsewhere_is_not_the_touched_one(self):
        row = "| module/pom.xml:3 | f | high | yes | y |"
        self.assertEqual(self.w.split_must_fix(row, ["pom.xml"], ["pom.xml"], self.tree), ([], [row]))

    def test_a_path_outside_the_repo_is_never_proposed(self):
        rows = [f"| {c}:3 | f | high | yes | y |" for c in ("/specs/rules.md", "../../src/job.py", "src/job.py")]
        self.assertEqual(self.w.files_to_add(rows, self.tree, ()), ["src/job.py"])


class Reruns(unittest.TestCase):
    """The whole pipeline over a real repository, run after run: a row stays open until a review answers it."""
    OPEN = HEAD + OUTSIDE + "\nBRIDGE_VERDICT=REVISE"
    NONE = "NONE\nBRIDGE_VERDICT=APPROVE"
    DONE = HEAD + "| src/job.py:9 | OPEN-1: closed | low | no | y |\nBRIDGE_VERDICT=APPROVE"

    def setUp(self):
        self.w = _load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        (self.repo / "src").mkdir(parents=True)
        for f in ("x", "job"):
            (self.repo / "src" / f"{f}.py").write_text("v = 0\n")
        for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit",
                                                                "-qm", "base"]):
            subprocess.run(["git", *cmd], cwd=self.repo, check=True, capture_output=True)

    def go(self, files: str, writes: list[dict], reviews: list, **kw) -> str:
        """One `bridge-work run`: `writes[n]` is what round n's implementer writes (None: the run fails), `reviews[n]`
        its review (None: unusable). Returns the report's verdict; the prompts and the ledger row stay on self."""
        self.write_prompts, self.review_prompts = [], []

        def ask(peer, mode, cwd, prompt, timeout, conv, kind, peers=None):
            if mode == "write":
                step = writes[min(len(self.write_prompts), len(writes) - 1)]
                self.write_prompts.append(prompt)
                if step is None:
                    return 1, "crashed", "", peer
                for f, text in step.items():
                    (Path(cwd) / f).write_text(text)
                return 0, kw.get("note", "done"), "", peer
            self.review_prompts.append(prompt)
            got = reviews[min(len(self.review_prompts), len(reviews)) - 1]
            return (0, got, "", peer) if got else (0, "I could not finish.", "", peer)
        o = argparse.Namespace(name="w", task=kw.get("task", "t"), dir=str(self.repo), peers="claude,cursor",
                               implementer=None, reviewer=None, base=None, files=files, verify="true",
                               agreement=kw.get("agreement"), rounds=2, timeout=5, skill="none", detach=False,
                               fresh=kw.get("fresh", False))
        with mock.patch.object(self.w, "WORK", self.root / "work"), \
                mock.patch.object(self.w, "ask_with_fallback", ask), \
                mock.patch.object(self.w, "close_threads", lambda n: None), \
                mock.patch.object(ledger, "LEDGER", self.root / "ledger.jsonl"), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            self.w.run(o)
        self.report = (self.root / "work" / "w" / "report.md").read_text()
        self.row = json.loads((self.root / "ledger.jsonl").read_text().splitlines()[-1])
        return self.report.splitlines()[0].split(" — ", 2)[2]

    X, BOTH = {"src/x.py": "v = 1\n"}, {"src/x.py": "v = 1\n", "src/job.py": "v = 1\n"}

    def test_a_later_round_that_says_nothing_about_it_does_not_close_it(self):
        both = HEAD + ROW_A2 + "\n" + OUTSIDE + "\nBRIDGE_VERDICT=REVISE"
        one = HEAD + "| src/x.py:1 | OPEN-1: closed | low | no | OPEN-2 is another matter |\nBRIDGE_VERDICT=APPROVE"
        self.assertIn("still open outside", self.go("src/x.py", [self.X], [both, one]))
        self.assertIn("OPEN-2: " + OUTSIDE, self.review_prompts[1])
        self.assertEqual(self.row["needs_files"], ["src/job.py"])

    def test_the_reviewer_closes_it_by_answering(self):
        self.go("src/x.py", [self.X], [self.OPEN])
        for cell in ("src/job.py:9 | OPEN-1: closed", "job | **OPEN-1** closed", "OPEN-1 | closed"):
            closed = HEAD + f"| {cell} by the shared check | low | no | y |\nBRIDGE_VERDICT=APPROVE"
            self.assertEqual(self.w.unanswered([OUTSIDE], closed), [], cell)
        self.assertEqual(self.go("src/x.py", [self.X], [closed]), "READY FOR REVIEW")
        self.assertIn("OPEN-1: " + OUTSIDE, self.review_prompts[0])
        self.assertNotIn("single word NONE", self.review_prompts[0])

    def test_another_finding_on_the_same_file_is_not_the_answer(self):
        two = HEAD + OUTSIDE + "\n" + OUTSIDE.replace(":9", ":40") + "\nBRIDGE_VERDICT=REVISE"
        self.go("src/x.py", [self.X], [two])
        one = HEAD + "| src/job.py:40 | OPEN-2: closed | low | no | y |\n| src/job.py:200 | naming | low | no | y |\n"
        self.assertIn("still open outside", self.go("src/x.py", [self.X], [one + "BRIDGE_VERDICT=APPROVE"]))
        self.assertEqual(self.w.left_open(self.root / "work" / "w" / "rounds.json"), [OUTSIDE])

    def test_a_short_name_for_the_implementers_own_file_is_sent_back(self):
        short = HEAD + "| x.py:1 | wrong value | high | yes | y |\nBRIDGE_VERDICT=REVISE"
        self.assertEqual(self.go("src/x.py", [self.X], [short, self.DONE]), "READY FOR REVIEW")
        self.assertIn("wrong value", self.write_prompts[1])

    def test_a_row_on_the_implementers_own_file_is_not_closed_by_silence_in_this_run_or_the_next(self):
        row = HEAD + ROW_A2 + "\nBRIDGE_VERDICT=REVISE"
        self.assertEqual(self.go("src/x.py", [self.X], [row, self.NONE]), "NOT DONE")
        self.assertIn(ROW_A2, self.report.split("### still must-fix")[1])
        self.assertEqual(self.go("src/x.py", [self.X], [self.NONE]), "NOT DONE")
        self.assertIn(ROW_A2, self.write_prompts[0])
        self.assertEqual(self.go("src/x.py", [self.X], [self.DONE]), "READY FOR REVIEW")

    def test_only_a_clear_no_under_its_own_number_closes_a_row(self):
        two = [OUTSIDE, OUTSIDE.replace(":9", ":40")]
        for answer, left in {
            "| src/job.py:9 | OPEN-1: closed | low | no | y |": two[1:],
            "| src/job.py:9 | out-of-agreement: OPEN-1: closed | low | no | y |": two[1:],
            "| src/job.py:9 | OPEN-1, OPEN-2: closed | low | no | y |": [],
            "| src/job.py:9 | OPEN-1: closed, unlike OPEN-2 | low | no | y |": two[1:],
            "| src/job.py:9 | OPEN-1: still skips | - | still open | y |": two[1:],          # a yes: it stands anew
            "| src/job.py:9 | Open 1: closed | low | no | y |": two[1:],
            "| src/job.py:9 | ✅ OPEN-1: closed | low | no | y |": two[1:],
            "| OPEN-1/OPEN-2 | closed | low | no | y |": [],
            "| src/job.py:9 | OPEN\u20111: closed | low | no | y |": two[1:],
            "| src/job.py:9 | not proven: OPEN-1: closed | low | no | y |": two[1:],
            "| src/db.py:9 | open 2 connections per call | low | no | y |": two,
            "| OPEN-1 | still open |": two,
            two[0]: two[1:],                                                                # told again: listed once
            "NONE": two,
        }.items():
            self.assertEqual(self.w.unanswered(two, answer), left, answer)
        self.assertEqual(len(self.w.must_fix_rows("| src/job.py:9 | OPEN-1: still skips | - | still open | y |")), 1)

    def test_a_finding_above_the_separator_line_is_not_the_header(self):
        self.assertEqual(self.w.must_fix_rows(OUTSIDE + "\n|---|---|---|---|---|"), [OUTSIDE])

    def test_a_filler_row_is_neither_a_fix_nor_an_answer(self):
        for row in ("| - | none found | - | - | - |", "|---|---|---|---|---|",
                    "File:Line | Finding | Severity | Must Fix | Why", "| ไฟล์ | ปัญหา | ระดับ | ต้องแก้ | เหตุผล |"):
            self.assertEqual((self.w.must_fix_rows(row), self.w.unanswered([OUTSIDE], row)), ([], [OUTSIDE]), row)

    def test_a_worktree_added_again_from_its_branch_keeps_the_rows(self):
        self.go("src/x.py", [self.X], [self.OPEN])
        subprocess.run(["git", "worktree", "remove", "--force", str(self.repo / ".claude/worktrees/bridge-w")],
                       cwd=self.repo, check=True, capture_output=True)
        self.assertIn("still open outside", self.go("src/x.py", [self.X], [self.NONE]))
        self.assertIn(OUTSIDE, self.review_prompts[0])

    def test_a_finding_on_a_folder_of_the_agreed_set_is_sent_back(self):
        row = HEAD + "| tests/ | no regression test for the fix | high | yes | y |\nBRIDGE_VERDICT=REVISE"
        for files in ("src/x.py,tests/", "src/x.py,tests/**", "src/x.py,tests/test_x.py"):
            self.assertEqual(self.go(files, [self.X], [row, self.DONE], fresh=True), "READY FOR REVIEW", files)
            self.assertIn("no regression test", self.write_prompts[1], files)
        self.assertEqual(self.w.split_must_fix("| docs/ | f | high | yes | y |", ["tests/"], [], ["docs/a.md"])[0], [])

    def test_an_open_row_answered_by_its_number_alone_keeps_its_file(self):
        self.go("src/x.py", [self.X], [self.OPEN])
        for cells in ("OPEN-1 | src/job.py:9 | the job still skips", "OPEN-1 | the job still skips",
                      "(general) | OPEN-1: the job still skips"):
            still = HEAD + f"| {cells} | high | yes | y |\nBRIDGE_VERDICT=REVISE"
            self.assertIn("still open outside", self.go("src/x.py", [self.X], [still]), cells)
            self.assertEqual((self.row["needs_files"], len(self.write_prompts)), (["src/job.py"], 1), cells)
            left = self.w.left_open(self.root / "work" / "w" / "rounds.json")
            self.assertEqual(left, ["| src/job.py:9 | the job still skips | high | yes | y |"], cells)
        two = self.w.placed("| OPEN-1, OPEN-2 | still | high | yes | y |", ["| a.py:1 | f |", "| b.py:2 | f |"])
        self.assertEqual([self.w.cited_file(r, ["a.py", "b.py"]) for r in two.splitlines()], ["a.py", "b.py"])

    def test_the_record_of_an_older_version_or_one_cut_short_still_leaves_its_rows_open(self):
        record = self.root / "work" / "w" / "rounds.json"
        self.go("src/x.py", [self.X], [self.OPEN])
        whole = record.read_text()
        last = json.loads(whole)[-1]
        old = {k: v for k, v in last.items() if k != "still_open"} | {"must_fix": [ROW_A2]}
        self.assertEqual(self.w.left_open(record), [OUTSIDE])
        record.write_text(json.dumps([old]))
        self.assertEqual(self.w.left_open(record), [ROW_A2, OUTSIDE])
        self.assertIn("NOT DONE", self.go("src/x.py", [self.X], [self.NONE]))
        record.write_text(whole[:len(whole) // 2])
        self.assertIn("NOT DONE", self.go("src/x.py", [self.X], [self.NONE]))
        self.assertIn("could not be read", self.review_prompts[0])
        self.assertEqual(self.go("src/x.py", [self.X], [self.DONE]), "READY FOR REVIEW")

    def test_a_row_of_an_unusable_review_is_asked_about_in_the_next_run(self):
        self.assertIn("no review", self.go("src/x.py", [self.X], [OUTSIDE]))
        self.assertIn("still open outside", self.go("src/x.py", [self.X], [self.NONE]))

    def test_a_discarded_branch_takes_its_rows_with_it(self):
        self.go("src/x.py", [self.X], [self.OPEN])
        for cmd in (["worktree", "remove", "--force", ".claude/worktrees/bridge-w"], ["branch", "-D", "bridge/w"]):
            subprocess.run(["git", *cmd], cwd=self.repo, check=True, capture_output=True)
        self.go("src/x.py", [None], [self.NONE])
        self.assertEqual(self.go("src/x.py", [self.X], [self.NONE]), "READY FOR REVIEW")

    def test_a_file_named_like_a_number_is_a_file(self):
        for file in ("src/open_1.py", "open_1.py", "OPEN-1.md", "open-1/x.py"):
            row = f"| {file}:3 | see OPEN-1 | high | yes | y |"
            self.assertEqual((self.w.must_fix_rows(row), self.w.unanswered([OUTSIDE], row)), ([row], [OUTSIDE]), file)

    def test_two_thai_findings_on_one_file_are_two(self):
        rows = [f"| src/job.py:9 | {t} | high | yes | y |" for t in ("ข้ามรายการที่ค้าง", "ไม่คืนเงินเมื่อถูกปฏิเสธ")]
        self.go("src/x.py", [self.X], [HEAD + "\n".join(rows) + "\nBRIDGE_VERDICT=REVISE"])
        self.go("src/x.py", [self.X], [HEAD + rows[0] + "\nBRIDGE_VERDICT=REVISE"])
        self.assertEqual(self.w.left_open(self.root / "work" / "w" / "rounds.json"), rows)

    def test_touching_the_file_against_the_agreement_does_not_close_its_row(self):
        back = {"src/x.py": "v = 1\n", "src/job.py": "v = 0\n"}
        self.assertIn("still open outside", self.go("src/x.py", [self.BOTH, back], [self.OPEN, self.NONE]))

    def test_a_row_repeated_under_the_wider_set_stays_open_until_it_is_answered(self):
        self.go("src/x.py", [self.X], [self.OPEN])
        self.assertEqual(self.go("src/x.py,src/job.py", [self.X], [self.OPEN, self.NONE]), "NOT DONE")
        self.assertEqual(self.go("src/x.py,src/job.py", [self.X], [self.NONE]), "NOT DONE")
        self.assertEqual(self.go("src/x.py,src/job.py", [self.BOTH], [self.DONE]), "READY FOR REVIEW")

    def test_a_row_that_names_no_file_stays_open_until_it_is_answered(self):
        row = HEAD + "| (general) | nothing proves the fix | high | yes | y |\nBRIDGE_VERDICT=REVISE"
        self.assertEqual(self.go("src/x.py", [self.X], [row, self.NONE]), "NOT DONE")
        answer = HEAD + "| (general) | OPEN-1: the new test proves it | low | no | y |\nBRIDGE_VERDICT=APPROVE"
        self.assertEqual(self.go("src/x.py", [self.X], [answer]), "READY FOR REVIEW")

    def test_the_wider_run_gives_the_row_to_both_peers_and_ends_ready_once_it_is_answered(self):
        self.go("src/x.py", [self.X], [self.OPEN])
        self.assertEqual(self.go("src/x.py,src/job.py", [self.BOTH], [self.DONE]), "READY FOR REVIEW")
        self.assertIn(OUTSIDE, self.write_prompts[0])
        self.assertIn(OUTSIDE, self.review_prompts[0])

    def test_a_wider_run_that_leaves_the_file_alone_is_sent_back_then_not_done(self):
        self.go("src/x.py", [self.X], [self.OPEN])
        self.assertEqual(self.go("src/x.py,src/job.py", [self.X], [self.NONE]), "NOT DONE")
        self.assertEqual(len(self.write_prompts), 2)
        self.assertIn(OUTSIDE, self.write_prompts[1])

    def test_a_first_run_that_changed_nothing_and_a_fresh_one_hand_the_row_over_too(self):
        self.go("src/x.py", [{}], [self.OPEN])
        self.assertEqual((self.row["unchanged"], self.row["open_outside"]), (True, 1))
        self.go("src/x.py,src/job.py", [self.X], [self.OPEN], fresh=True)
        self.assertIn(OUTSIDE, self.write_prompts[0])

    def test_an_unusable_review_or_a_failed_implementer_keeps_the_row(self):
        both = HEAD + ROW_A2 + "\n" + OUTSIDE + "\nBRIDGE_VERDICT=REVISE"
        for writes, reviews in (([self.X], [both, None]), ([self.X, None], [both])):
            self.assertIn("NOT DONE", self.go("src/x.py", writes, reviews, fresh=True))
            self.assertEqual(self.row["needs_files"], ["src/job.py"])
            self.assertEqual(self.w.left_open(self.root / "work" / "w" / "rounds.json"), [ROW_A2, OUTSIDE])

    def test_the_reviewer_sees_the_implementers_note_and_a_cut_is_reported(self):
        self.go("src/x.py", [{"src/x.py": "v = 1\n" * self.w.DIFF_CAP}], [self.NONE], note="OPEN: src/job.py:9 skips")
        self.assertIn("OPEN: src/job.py:9 skips", self.review_prompts[0])
        self.assertIn("The diff below is CUT (whole diff: first", self.review_prompts[0])
        self.assertIn("the reviewer got a cut diff (whole diff: first", self.report)

    def test_a_wider_set_replaces_the_one_on_the_card(self):
        card = self.root / "card.md"
        card.write_text("- touch only: src/x.py\n- verify command: true\n")
        self.go("src/x.py,src/job.py", [self.BOTH], [self.NONE], agreement=str(card))
        self.assertIn("- touch only: src/x.py, src/job.py", self.report)
        self.assertNotIn("- touch only: src/x.py\n", self.write_prompts[0])


class ReviewDiff(unittest.TestCase):
    def test_a_cut_is_said_where_it_happens_in_the_prompt_and_to_the_caller(self):
        w = _load()
        with tempfile.TemporaryDirectory() as d:
            wt = Path(d)
            g = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
            subprocess.run([*g, "init", "-q"], cwd=wt, check=True)
            (wt / "a b.py").write_text("x = 1\n")
            subprocess.run([*g, "add", "."], cwd=wt, check=True)
            subprocess.run([*g, "commit", "-qm", "base"], cwd=wt, check=True)
            (wt / "a b.py").write_text("x = 2\n")
            (wt / "new.py").write_text("y = 1\n")
            diff, cut = w.review_diff(wt, "HEAD", ["a b.py", "new.py"])
            self.assertEqual((cut, diff.count("+x = 2"), diff.count("y = 1")), ("", 1, 1))
            self.assertNotIn("new file: a b.py", diff)                     # tracked: it is in the diff once
            (wt / "new.pyc").write_bytes(b"\x00\x01code")                # what a verify run leaves behind
            diff, cut = w.review_diff(wt, "HEAD", ["a b.py", "new.py", "new.pyc"])
            self.assertIn("--- new file: new.pyc (binary, 6 bytes: not shown)", diff)
            self.assertNotIn("\0", diff)
            (wt / "new.py").write_text("y" * (w.NEW_FILE_CAP + 5))
            diff, cut = w.review_diff(wt, "HEAD", ["a b.py", "new.py"])
            self.assertIn(f"new.py: first {w.NEW_FILE_CAP} of {w.NEW_FILE_CAP + 5}", cut)
            self.assertIn("read the rest of new.py in the worktree", diff)
            (wt / "a b.py").write_text("x = 2\n" * w.DIFF_CAP)
            diff, cut = w.review_diff(wt, "HEAD", ["a b.py", "new.py"])
            self.assertIn("whole diff: first", cut)
            self.assertLess(len(diff), w.DIFF_CAP + 200)
        o = argparse.Namespace(name="n", task="t", verify="true")
        self.assertIn("a b.py, new.py", w.review_prompt(o, ["*.py"], diff, 0, "", [], "", cut, ["a b.py", "new.py"]))
        self.assertNotIn("CUT", w.review_prompt(o, ["*.py"], "diff", 0, "", []))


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
