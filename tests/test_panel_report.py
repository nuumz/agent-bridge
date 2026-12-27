"""bridge-panel: the report head (who really answered — one line a reader checks before trusting a synthesis), the
cross-examination's list of a role's own unresolved citations, and the traces gc keeps."""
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
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))

from bridgelib import core, ledger


def _load():
    loader = importlib.machinery.SourceFileLoader("bridge_panel_mod", str(BIN / "bridge-panel"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Voices(unittest.TestCase):
    def test_contribution_line_separates_real_voices_from_fallbacks_failures_and_ask_backs(self):
        bp = _load()
        findings = {"root-cause": "...", "design-critic": "...", "spec-reader": "[[ASK]] which spec?"}
        used = {"root-cause": "cursor", "design-critic": "claude", "spec-reader": "claude"}
        fallbacks = {"design-critic": "cursor → claude (quota)"}
        failed = {"reliability-critic": "(run failed rc=7) out of usage"}
        line = bp.contribution_line(findings, used, fallbacks, failed, {"spec-reader": "..."})
        self.assertEqual(line, "contributed: root-cause (cursor) · degraded: design-critic (cursor → claude) · "
                               "failed: reliability-critic · asked back: spec-reader")
        self.assertEqual(bp.contribution_line({}, {}, {}, {}, {}), "contributed: none")
        # a role whose fallback also failed is failed, not degraded
        line = bp.contribution_line({"a": "."}, {"a": "x"}, {"b": "x → y (quota)"}, {"b": "(run failed)"}, {})
        self.assertEqual(line, "contributed: a (x) · failed: b")

    def test_synth_rebuilds_the_same_line_from_status_json(self):
        bp = _load()
        status = {"answered": {"r": "cursor", "d": "claude"}, "fallbacks": {"d": "cursor → claude (quota)"},
                  "failed": {"f": "(run failed rc=7)"}, "asked_back": ["s"], "degraded": True}
        self.assertEqual(bp.voices_from_status({"r": ".", "d": ".", "s": "."}, status),
                         "contributed: r (cursor) · degraded: d (cursor → claude) · failed: f · asked back: s")


class Traces(unittest.TestCase):
    def test_cross_prompt_lists_only_the_roles_own_unresolved(self):
        bp = _load()
        rows = [{"cite": "a.py:9", "roles": ["A"], "status": "BLANK LINE (wrong anchor?)", "text": ""},
                {"cite": "b.py:2", "roles": ["B"], "status": "NO SUCH FILE", "text": ""},
                {"cite": "c.py:1", "roles": ["A"], "status": "ok", "text": "x = 1"}]
        prompt = bp.cross_prompt("p", {"name": "A"}, {"B": "B's finding"}, [], "", rows)
        self.assertIn("Your own citations that did not resolve:\n- `a.py:9` — BLANK LINE (wrong anchor?)\n", prompt)
        self.assertNotIn("b.py:2", prompt)
        self.assertNotIn("c.py:1", prompt)
        self.assertNotIn("did not resolve", bp.cross_prompt("p", {"name": "C"}, {"B": "B's finding"}, [], "", rows))

    def test_gc_keeps_traces_a_verdict_names(self):
        bp = _load()
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            runs, panels = state / "runs", state / "panel"
            runs.mkdir()
            files = [runs / n for n in ("A-claude.json", "A-claude.err", "A-claude.prompt.txt",
                                        "A-claude.recover.json", "B-claude.json", "C-cursor.json",
                                        "C-cursor.prompt.txt", "C-cursor.recover.json", "D-claude.json")]
            for p in ("P1", "P2"):
                (panels / p).mkdir(parents=True)
                files.append(panels / p / "findings.json")
            old = time.time() - 30 * 86400
            for f in files:
                f.write_text("{}")
                os.utime(f, (old, old))
            out = io.StringIO()
            with mock.patch.object(ledger, "LEDGER", state / "ledger.jsonl"), mock.patch.object(bp, "STATE", state), \
                    mock.patch.object(bp, "PANELS", panels), redirect_stdout(out):
                ledger.record({"type": "verdict", "run": "A-claude", "kept": 2, "rejected": 0})
                ledger.record({"type": "verdict", "panel": "P1", "role": "root-cause", "kept": 1, "rejected": 1})
                # `mark` given the log= path of a recovered run keeps `.recover`; a role's run names its panel
                ledger.record({"type": "verdict", "run": "C-cursor.recover", "kept": 1, "rejected": 0})
                ledger.record({"type": "verdict", "run": "D-claude", "panel": "P2", "kept": 1, "rejected": 0})
                self.assertEqual(bp.gc(argparse.Namespace(days=14, dry_run=False)), 0)
            self.assertEqual(sorted(f.name for f in runs.iterdir()),
                             ["A-claude.err", "A-claude.json", "A-claude.prompt.txt", "A-claude.recover.json",
                              "C-cursor.json", "C-cursor.prompt.txt", "C-cursor.recover.json", "D-claude.json"])
            self.assertTrue((panels / "P1" / "findings.json").is_file())
            self.assertFalse((panels / "P2").exists())
        self.assertIn("1 panel dir(s) and 8 run file(s) a verdict names", out.getvalue())

    def test_synth_checks_citations_against_the_roots_the_run_had(self):
        bp = _load()
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ws, spec, extra, panel = root / "ws", root / "spec", root / "extra", root / "panel" / "p"
            for p in (ws, spec, extra, panel):
                p.mkdir(parents=True)
            (spec / "rules.md").write_text("one\ntwo\nthree\n")
            (extra / "notes.md").write_text("a note\n")
            (ws / "a.py").write_text("x = 1\n")
            # the run had -d ws, --add-dir spec and its kind; synth runs again from another directory with none of
            # them, given `--add-dir extra` (main grants it through the environment)
            (panel / "plan.json").write_text(json.dumps({"questions": [{"question": "Is the rule followed?"}]}))
            (panel / "findings.json").write_text(json.dumps(
                {"critic": "The rule is at rules.md:2, used at a.py:1, noted at notes.md:1."}))
            status = {"answered": {"critic": "claude"}, "problem": "Check it", "dir": str(ws),
                      "kind": "doc-readiness", "add_dir": [str(spec), str(root / "gone")]}   # one root removed since
            (panel / "status.json").write_text(json.dumps(status))
            o = argparse.Namespace(name="p", leader="claude", peers="claude", dir=None, add_dir=[], timeout=420,
                                   allow_single=True)     # one saved finding: synthesised only when asked to
            runs = []

            def leader(argv, *a, **k):
                runs.append((argv, os.environ.get(core.ADD_DIRS_VAR, "").split(os.pathsep)))
                return subprocess.CompletedProcess(argv, 0, "synthesis\n", "")

            with mock.patch.object(bp, "PANELS", root / "panel"), mock.patch.object(bp, "close_panel_topics"), \
                    mock.patch.object(bp, "run_tool", side_effect=leader), \
                    mock.patch.dict(os.environ, {core.ADD_DIRS_VAR: str(extra)}), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(bp.synth(o), 0)
            cites = json.loads((panel / "citations.json").read_text())
        self.assertEqual(len(runs), 1)
        argv, granted = runs[0]
        self.assertEqual(granted, [str(extra), str(spec.resolve())])    # its root and the run's, not the removed one
        # … but report.md, which reaches `fix` and its implementer's vendor, carries lines from the run's roots only
        self.assertEqual({Path(c["cite"].split()[0]).name: c["status"] for c in cites},     # minus "(written as …)"
                         {"rules.md:2": "ok", "a.py:1": "ok", "notes.md:1": "NO SUCH FILE"})
        self.assertEqual(argv[argv.index("-d") + 1], str(ws))              # in the run's workspace
        self.assertEqual(argv[argv.index("--kind") + 1], "doc-readiness")  # under the run's kind
        self.assertIn("Problem:\n\nCheck it", argv[-1])                    # on the run's question, not the leader's

    def test_synth_from_one_answering_role_needs_allow_single(self):
        bp = _load()
        with tempfile.TemporaryDirectory() as d:
            panel = Path(d) / "panel" / "p"
            panel.mkdir(parents=True)
            (panel / "plan.json").write_text(json.dumps({"questions": [{"question": "q"}]}))
            (panel / "findings.json").write_text(json.dumps({"critic": "one voice"}))
            o = argparse.Namespace(name="p", leader="claude", peers="claude", dir=None, add_dir=[], timeout=420,
                                   allow_single=False)
            err = io.StringIO()
            with mock.patch.object(bp, "PANELS", Path(d) / "panel"), mock.patch.object(bp, "close_panel_topics"), \
                    mock.patch.object(bp, "ask", return_value=(0, "synthesis")) as ask, \
                    redirect_stdout(io.StringIO()), redirect_stderr(err):
                self.assertEqual(bp.synth(o), 4)
            self.assertFalse((panel / "report.md").exists())
        ask.assert_not_called()
        self.assertIn("1 answering role(s) (critic); need 2", err.getvalue())

    def test_a_run_refused_at_its_input_checks_keeps_the_earlier_record(self):
        bp = _load()
        with tempfile.TemporaryDirectory() as d:
            panel = Path(d) / "panel" / "p"
            panel.mkdir(parents=True)
            for f in ("findings.json", "status.json", "cross.json"):
                (panel / f).write_text("{}")
            argv = ["bridge-panel", "run", "p", "Check it", "-p", "claude", "-r", "no-such-role", "-d", d]
            with mock.patch.object(bp, "PANELS", Path(d) / "panel"), mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(bp, "hop_active", return_value=False), mock.patch.object(bp, "ask") as ask, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(bp.main(), 2)
            left = sorted(f.name for f in panel.iterdir())
        ask.assert_not_called()
        self.assertEqual(left, ["cross.json", "findings.json", "rc", "status.json"])

    def saved_panel(self, d, status):
        panel = Path(d) / "panel" / "p"
        panel.mkdir(parents=True)
        (panel / "plan.json").write_text(json.dumps({"questions": [{"question": "q"}]}))
        (panel / "findings.json").write_text(json.dumps({"a": "answer a", "b": "answer b"}))
        (panel / "status.json").write_text(json.dumps(status))
        return panel

    def synth(self, bp, d, leader_reply):
        o = argparse.Namespace(name="p", leader="claude", peers="claude", dir=d, add_dir=[], timeout=420,
                               allow_single=False)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(bp, "PANELS", Path(d) / "panel"), mock.patch.object(bp, "close_panel_topics"), \
                mock.patch.object(bp, "ask", return_value=leader_reply), redirect_stdout(out), redirect_stderr(err):
            rc = bp.synth(o)
        return rc, out.getvalue(), err.getvalue()

    def test_a_re_synthesis_of_an_older_record_leaves_the_ask_back_out_and_closes_its_thread(self):
        bp = _load()
        with tempfile.TemporaryDirectory() as d:
            panel = self.saved_panel(d, {"answered": {"a": "claude", "b": "claude"}, "asked_back": ["c"], "dir": d})
            # saved before 2026-12-05: the question sat among the findings and was cross-examined
            (panel / "findings.json").write_text(json.dumps({"a": "answer a", "b": "answer b", "c": "[[ASK]] env?"}))
            (panel / "cross.json").write_text(json.dumps({"a": "cross a", "c": "cross of the question, see ghost.py:7"}))
            o = argparse.Namespace(name="p", leader="claude", peers="claude", dir=d, add_dir=[], timeout=420,
                                   allow_single=False)
            with mock.patch.object(bp, "PANELS", Path(d) / "panel"), \
                    mock.patch.object(bp, "close_panel_topics") as close, \
                    mock.patch.object(bp, "ask", return_value=(0, "synthesis")) as ask, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = bp.synth(o)
        self.assertEqual(rc, 0)
        prompt = ask.call_args.args[2]
        self.assertIn("cross a", prompt)
        self.assertNotIn("env?", prompt)
        self.assertNotIn("ghost.py", prompt)                     # nor does a citation its cross-examination made
        self.assertIn("c", close.call_args.args[1])                       # its thread was left open by the abort

    def test_a_re_synthesis_does_not_count_an_ask_back_as_a_voice(self):
        bp = _load()
        with tempfile.TemporaryDirectory() as d:
            self.saved_panel(d, {"answered": {"a": "claude", "b": "copilot"}, "asked_back": ["b"], "dir": d})
            rc, _, err = self.synth(bp, d, (0, "synthesis"))
        self.assertEqual(rc, 4)
        self.assertIn("has 1 answering role(s) (a); need 2 — asked back: b — answer in its thread", err)
        self.assertIn("--allow-single", err)                             # one answer stands: it may be enough

    def test_a_failed_re_synthesis_keeps_the_earlier_report(self):
        bp = _load()
        with tempfile.TemporaryDirectory() as d:
            panel = self.saved_panel(d, {"answered": {"a": "claude", "b": "copilot"}, "dir": d})
            (panel / "report.md").write_text("the earlier report\n")
            rc, _, err = self.synth(bp, d, (1, "(run failed rc=1) boom"))
            self.assertEqual((rc, (panel / "report.md").read_text()), (4, "the earlier report\n"))
        self.assertIn("synthesis failed", err)

    def test_a_re_synthesised_report_names_who_was_added_who_passed_and_the_missing_cross_model_view(self):
        bp = _load()
        with tempfile.TemporaryDirectory() as d:
            panel = self.saved_panel(d, {"answered": {"a": "claude", "b": "claude"}, "dir": d,
                                         "requested": {"b": "nobody checks the contract"},
                                         "passed": {"c": "no spec in scope"}})
            rc, _, _ = self.synth(bp, d, (0, "synthesis"))
            report = (panel / "report.md").read_text()
        self.assertEqual(rc, 0)
        self.assertIn("> Roles the leader added (not in -r):\n> - b (claude): nobody checks the contract", report)
        self.assertIn("> Roles that passed (declined their question — not evidence):\n"
                      "> - c: no spec in scope", report)
        self.assertIn("**No cross-model view** — every answering role ran on claude", report)

    def test_the_patch_prompt_leaves_the_shape_open_and_asks_what_it_reaches(self):
        bp = _load()
        prompt = bp.fix_prompt("p", "the report", "the case", bp.load_roles()["implementer"])
        self.assertNotIn("ONLY the agreed root-cause fix", prompt)
        self.assertNotIn("smallest", prompt)
        self.assertIn("state it once and drop the special cases it", prompt)
        self.assertIn("what must stay as it was", prompt)
        self.assertIn("what you could not", prompt)

    def test_fix_rechecks_the_patch_in_the_runs_workspace(self):
        bp = _load()
        imp = bp.load_roles()["implementer"]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ws, panel = root / "ws", root / "panel" / "p"
            for p in (ws, panel):
                p.mkdir(parents=True)
            (root / "spec").mkdir()
            (panel / "report.md").write_text("# Panel `p`\n")
            # status.json keeps the roots the run's roles were granted, absolute, and the run's kind
            status = {"dir": str(ws), "add_dir": [str(root / "spec")], "kind": "doc-readiness"}
            (panel / "status.json").write_text(json.dumps(status))
            o = argparse.Namespace(name="p", peers=imp["peer"], dir=None, add_dir=[])
            granted = []

            def implementer(*a, **k):
                granted.append(os.environ.get(core.ADD_DIRS_VAR, "").split(os.pathsep))
                return 0, "a patch"

            with mock.patch.object(bp, "PANELS", root / "panel"), mock.patch.dict(os.environ), \
                    mock.patch.object(bp, "ask", side_effect=implementer) as ask, \
                    mock.patch.object(bp, "check_patch", return_value="verdict") as check, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(bp.fix(o), 0)
            self.assertIn(str((root / "spec").resolve()), granted[0])
        self.assertEqual((ask.call_args.args[3].dir, check.call_args.args[0]), (str(ws), str(ws)))
        self.assertEqual(ask.call_args.args[3].kind_resolved, "doc-readiness")      # ask() passes it as --kind

    def test_a_run_keeps_what_synth_and_fix_re_run_with(self):
        bp = _load()
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            ws, cwd, spec, given = root / "ws", root / "cwd", root / "spec", root / "given"
            for p in (ws, cwd, spec, given):
                p.mkdir()
            grants = []

            def peer(name, conv, prompt, o, *a, **k):      # the leader frames; the role fails, so the panel aborts
                grants.append(os.environ.get(core.ADD_DIRS_VAR, "").split(os.pathsep))
                return (0, "") if conv.endswith("-leader") else (1, "")

            # `--add-dir ../spec` is granted from the cwd, not from -d; `given` was passed down by an orchestrator
            # (bridge-fix grants its roots through the environment, never as --add-dir)
            argv = ["bridge-panel", "run", "p", "Check it", "-p", "claude,copilot", "-r", "root-cause", "-d", str(ws),
                    "--add-dir", "../spec", "--kind", "doc-readiness"]
            earlier = root / "panel" / "p"            # an earlier run under this name, and the session card
            earlier.mkdir(parents=True)
            for f in ("cross.json", "report.md", "patch.md", "agreement.md"):
                (earlier / f).write_text("from before")
            with mock.patch.object(bp, "PANELS", root / "panel"), mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(bp, "hop_active", return_value=False), \
                    mock.patch.object(bp, "ask", side_effect=peer), mock.patch.object(bp, "ledger_row"), \
                    mock.patch.object(bp, "post"), mock.patch.object(bp, "close_panel_topics"), \
                    mock.patch.dict(os.environ, {core.ADD_DIRS_VAR: str(given)}), chdir(cwd), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(bp.main(), 4)                       # below two answering roles
            status = json.loads((root / "panel" / "p" / "status.json").read_text())
            left = sorted(f.name for f in earlier.iterdir())
        # synth after this run must not read the earlier run's cross-examination; the session card stays
        self.assertNotIn("cross.json", left)
        self.assertNotIn("patch.md", left)
        self.assertIn("agreement.md", left)
        roots = [str(given), str(spec)]
        self.assertEqual({k: status[k] for k in ("problem", "dir", "add_dir", "kind", "scoped")},
                         {"problem": "Check it", "dir": str(ws), "add_dir": roots, "kind": "doc-readiness",
                          "scoped": False})
        self.assertTrue(grants and all(g == roots for g in grants))    # what the leader and every role were granted

    def test_role_scoped_and_panel_scoped_pass_dash_dash_scoped_and_persist_in_rerun(self):
        bp = _load()
        self.assertTrue(bp.role_scoped({"scoped": "true"}))
        self.assertFalse(bp.role_scoped({"scoped": "false"}))
        self.assertFalse(bp.role_scoped({}))
        seen_argv = []
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d).resolve()
            o = argparse.Namespace(timeout=30, dir=str(ws), kind_resolved="doc-readiness", scoped=False)
            with mock.patch.object(bp, "run_tool",
                                   side_effect=lambda a: (seen_argv.append(a),
                                                          argparse.Namespace(returncode=0, stdout="ok", stderr=""))[1]):
                bp.ask("claude", "panel-p-r", "q", o, role={})
                bp.ask("claude", "panel-p-r", "q", o, role={"scoped": "true"})
                o.scoped = True
                bp.ask("claude", "panel-p-r", "q", o, role={})
                bp.ask("claude", "panel-p-r", "q", o, mode="write", role={"scoped": "true"})
            self.assertNotIn("--scoped", seen_argv[0])
            self.assertIn("--scoped", seen_argv[1])
            self.assertIn("--scoped", seen_argv[2])
            self.assertNotIn("--scoped", seen_argv[3])
            panel = ws / "panel" / "p"
            panel.mkdir(parents=True)
            (panel / "status.json").write_text(json.dumps({"dir": str(ws), "add_dir": [], "kind": "doc-readiness",
                                                           "scoped": True}))
            ro = argparse.Namespace(dir=None, scoped=False)
            with mock.patch.dict(os.environ):
                bp.rerun_context(panel, ro)
            self.assertTrue(ro.scoped)


def _load_fix():
    loader = importlib.machinery.SourceFileLoader("bridge_fix_mod", str(BIN / "bridge-fix"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


SENTINEL = "SENTINEL-BLOCK-CLAIM"      # model text inside a block: on disk, never in another peer's prompt


def _block(*obs: dict) -> str:
    return "```json\n" + json.dumps({"observations": list(obs)}) + "\n```"


class Observations(unittest.TestCase):
    """P1 on a panel: blocks kept raw on disk, stripped wherever a finding is shared, conflicts listed by code."""
    DECISIONS = "| question | options | recommendation | if undecided |\n|---|---|---|---|\n| lock? | 1 a 2 b | 1 | a |"
    LEADER = ("## Root cause\nThe check at app/x.py:2.\n\n## Decisions for the user\n" + DECISIONS
              + "\n\n## Confidence\nmedium")

    def peer(self, argv, *a, **k):
        prompt, conv = argv[-1], argv[argv.index("--conv") + 1]
        self.prompts.append((conv, prompt))
        if conv.endswith("-leader"):
            if "— synthesis" in prompt:
                out = self.LEADER
            else:
                out = "```json\n" + json.dumps({"hypothesis": "h", "questions": [
                    {"role": "root-cause", "question": "why?", "why": "w"},
                    {"role": "design-critic", "question": "is it safe?", "why": "w"}]}) + "\n```"
        elif "cross-examination" in prompt:
            out = ("RATIFY design-critic. [[AGREE]]" if "root-cause" in conv else
                   "CHALLENGE root-cause\n" + _block({"id": "c1", "anchor": "app/x.py:2", "polarity": "contradicts",
                                                      "claim": f"{SENTINEL} cross", "about": "root-cause/o1"}))
        elif "root-cause" in conv:
            out = "FINDING: x is read before the lock, app/x.py:2\n" + _block(
                {"id": "o1", "anchor": "app/x.py:2", "polarity": "asserts", "claim": f"{SENTINEL} first"})
        else:
            out = "FINDING: the lock is taken first, x.py:1\n" + _block(
                {"id": "o1", "anchor": "x.py:2", "polarity": "contradicts", "claim": f"{SENTINEL} critic"},
                {"id": "o2", "anchor": "x.py:1", "polarity": "asserts", "claim": "lock first", "about": "spec/o4"})
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")

    def run_panel(self, root: Path):
        self.prompts = []
        ws = root / "ws"
        (ws / "app").mkdir(parents=True)
        (ws / "app" / "x.py").write_text("lock()\nx = read()\n")
        argv = ["bridge-panel", "run", "p", "Why is x stale?", "-p", "claude",
                "-r", "root-cause=claude,design-critic=claude", "-d", str(ws)]
        with mock.patch.object(self.bp, "PANELS", root / "panel"), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(self.bp, "hop_active", return_value=False), \
                mock.patch.object(self.bp, "run_tool", side_effect=self.peer), \
                mock.patch.object(self.bp, "post"), mock.patch.object(self.bp, "close_panel_topics"), \
                mock.patch.object(ledger, "LEDGER", root / "ledger.jsonl"), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(self.bp.main(), 0)
        return root / "panel" / "p"

    def setUp(self):
        self.bp = _load()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_blocks_stay_on_disk_leave_every_shared_prompt_and_conflicts_are_listed_after_the_leader(self):
        panel = self.run_panel(self.root)
        findings = (panel / "findings.json").read_text()
        cross = (panel / "cross.json").read_text()
        report = (panel / "report.md").read_text()
        cites = json.loads((panel / "citations.json").read_text())
        self.assertIn(SENTINEL, findings)                                  # raw on disk, block included
        self.assertIn(SENTINEL, cross)
        crosses = {c: p for c, p in self.prompts if "cross-examination" in p and not c.endswith("-leader")}
        synths = [p for c, p in self.prompts if "— synthesis" in p]
        self.assertEqual((len(crosses), len(synths)), (2, 1))
        for p in [*crosses.values(), *synths]:
            self.assertNotIn(SENTINEL, p)                                  # stripped wherever it is shared
        # … and only the block: the prose the other role wrote is still shown
        self.assertIn("FINDING: x is read before the lock", crosses["panel-p-design-critic-claude"])
        self.assertIn("`app/x.py:2`", synths[0].split("Conflicting claims detected by code", 1)[1].split("\n")[0])
        row = next(r for r in cites if r["cite"].startswith("app/x.py:2"))
        self.assertTrue(row["conflict"])
        self.assertEqual({(c["role"], c["pass"], c["polarity"]) for c in row["claims"]},
                         {("root-cause", "first", "asserts"), ("design-critic", "first", "contradicts"),
                          ("design-critic", "cross", "contradicts")})
        leader_at = report.index("## Confidence\nmedium")
        conflict_at = report.index("## Conflicting claims — checked by code")
        self.assertLess(leader_at, conflict_at)
        self.assertLess(conflict_at, report.index("## Verified citations"))
        self.assertIn("spec/o4", report[conflict_at:])                    # a dangling about ref is listed
        self.assertEqual(_load_fix().section(report, "Decisions for the user"), self.DECISIONS)

    def test_synth_rebuilds_the_same_claims_from_the_raw_files_and_the_ledger_row_has_polarity(self):
        panel = self.run_panel(self.root)
        after_run = json.loads((panel / "citations.json").read_text())
        rows = [json.loads(line) for line in (self.root / "ledger.jsonl").read_text().splitlines()]
        row = next(r for r in rows if r.get("type") == "panel")
        self.assertEqual(row["polarity"], {"root-cause": [1, 1], "design-critic": [3, 1]})
        self.prompts = []
        o = argparse.Namespace(name="p", leader="claude", peers="claude", dir=None, add_dir=[], timeout=420,
                               allow_single=False)
        with mock.patch.object(self.bp, "PANELS", self.root / "panel"), \
                mock.patch.object(self.bp, "close_panel_topics"), \
                mock.patch.object(self.bp, "run_tool", side_effect=self.peer), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(self.bp.synth(o), 0)
        rebuilt = json.loads((panel / "citations.json").read_text())
        claims = {r["cite"]: (r["claims"], r["conflict"]) for r in after_run}
        self.assertEqual({r["cite"]: (r["claims"], r["conflict"]) for r in rebuilt}, claims)
        self.assertNotIn(SENTINEL, self.prompts[0][1])
        self.assertIn("## Conflicting claims — checked by code", (panel / "report.md").read_text())


class RunOptions(unittest.TestCase):
    """What a role's `effort`, the panel's `--max-budget` and a schema add to each peer run: to a peer whose CLI has
    the flag and to no other, and a schema-shaped reply reads downstream as the prose reply does."""

    ROLES = {"leader": {"name": "leader", "peer": "claude", "prompt": "lead", "summary": "frames", "effort": "high",
                        "model": "m-lead"},
             "reader": {"name": "reader", "peer": "claude", "prompt": "read", "summary": "reads", "effort": "xhigh"},
             "critic": {"name": "critic", "peer": "copilot", "prompt": "criticise", "summary": "doubts",
                        "effort": "high"}}
    PLAN = {"hypothesis": "h", "decisive": "reader",
            "questions": [{"role": "reader", "question": "what is x?", "why": "w"},
                          {"role": "critic", "question": "is x safe?", "why": "w"}]}
    CROSS = {"verdicts": [{"role": "critic", "verdict": "ratify", "reason": "holds at a.py:1"}],
             "answers": ["x is one"], "conclusion": "unchanged", "agree": True,
             "observations": [{"id": "o1", "anchor": "a.py:1", "polarity": "asserts", "claim": "x is one"}]}

    def peer(self, argv, *a, **k):
        peer, conv, prompt = argv[1], argv[argv.index("--conv") + 1], argv[-1]
        self.runs.append((peer, conv, argv))
        if "Available roles:" in prompt:
            text = json.dumps(self.PLAN)                     # under plan_schema: the object alone, no fence
        elif "cross-examination" in prompt:
            text = json.dumps(self.CROSS) if peer == "claude" else "RATIFY reader: fine at a.py:1\n\n[[AGREE]]"
        elif conv.endswith("-leader"):
            text = "## Confidence\nhigh"
        else:
            text = f"FINDING x is one, see a.py:1 ({conv})"
        return subprocess.CompletedProcess(argv, 0, f"{text}\n[bridge] agent={peer} session=s\n", "")

    def run_panel(self, *flags, roles=None):
        self.bp, self.runs, err = _load(), [], io.StringIO()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        (root / "ws").mkdir()
        (root / "ws" / "a.py").write_text("x = 1\n")
        argv = ["bridge-panel", "run", "p", "Check a.py", "-p", "claude,copilot", "-r", "reader,critic",
                "-d", str(root / "ws"), "--kind", "review-change", *flags]
        with mock.patch.object(self.bp, "PANELS", root / "panel"), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(self.bp, "load_roles", return_value=roles or self.ROLES), \
                mock.patch.object(self.bp, "hop_active", return_value=False), \
                mock.patch.object(self.bp, "run_tool", side_effect=self.peer), \
                mock.patch.object(self.bp, "ledger_row"), mock.patch.object(self.bp, "post"), \
                mock.patch.object(self.bp, "close_panel_topics"), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = self.bp.main()
        self.err = err.getvalue()
        return rc, root / "panel" / "p"

    def flags(self, conv: str, nth: int = 0) -> dict[str, str]:
        """The options of the nth run on a thread, flag → value."""
        argv = [a for _, c, a in self.runs if c == conv][nth]
        return {f: argv[argv.index(f) + 1] for f in ("--effort", "--max-budget", "--schema") if f in argv[:-1]}

    def test_effort_budget_and_schema_go_to_the_peer_that_has_the_flag(self):
        rc, out = self.run_panel("--max-budget", "1.5")
        self.assertEqual(rc, 0, self.err)
        frame = self.flags("panel-p-leader")
        self.assertEqual((frame["--effort"], frame["--max-budget"]), ("high", "1.5"))
        asks = json.loads(frame["--schema"])["properties"]["questions"]["items"]["properties"]["role"]
        self.assertEqual(asks["enum"], ["reader", "critic"])            # a role the panel has not got cannot be asked
        self.assertEqual(self.flags("panel-p-leader", 1), {"--effort": "high", "--max-budget": "1.5"})   # the report: prose
        self.assertEqual(self.flags("panel-p-reader"), {"--effort": "xhigh", "--max-budget": "1.5"})
        cross = self.flags("panel-p-reader", 1)
        self.assertEqual(json.loads(cross["--schema"])["properties"]["verdicts"]["items"]["properties"]["role"]["enum"],
                         ["critic"])
        for nth in (0, 1):               # the leader role's model, on the role's own peer: framing and report alike
            argv = [a for _, c, a in self.runs if c == "panel-p-leader"][nth]
            self.assertEqual(argv[argv.index("-M") + 1], "m-lead")
        # a question that itself quotes a fenced block is still the bare object's question
        quoting = {**self.PLAN, "questions": [{"role": "reader", "question": "is ```json {\"x\": 1} ``` read?", "why": "w"}]}
        self.assertEqual(self.bp.parse_plan(json.dumps(quoting), ["reader"], "P")[0][0]["question"],
                         "is ```json {\"x\": 1} ``` read?")
        for nth in (0, 1):               # Copilot has none of the three flags: its role's effort is not a refusal
            self.assertEqual(self.flags("panel-p-critic", nth), {})
        prompts = {(c, i): a[-1] for c in ("panel-p-leader", "panel-p-reader", "panel-p-critic")
                   for i, a in enumerate(a for _, cc, a in self.runs if cc == c)}
        self.assertIn("the run's schema", prompts["panel-p-leader", 0])
        self.assertNotIn("fenced", prompts["panel-p-leader", 0])
        self.assertIn("the run's schema", prompts["panel-p-reader", 1])
        self.assertIn("End with [[AGREE]]", prompts["panel-p-critic", 1])
        self.assertNotIn("the run's schema", prompts["panel-p-critic", 1])
        # the plan arrived as a bare object and was read; the fallback would have asked both roles the whole problem
        plan = json.loads((out / "plan.json").read_text())
        self.assertEqual([q["question"] for q in plan["questions"]], ["what is x?", "is x safe?"])
        # the schema-shaped cross reply is kept as the prose the citation check, the other roles and the leader read
        text = json.loads((out / "cross.json").read_text())["reader"]
        self.assertIn("RATIFY critic: holds at a.py:1", text)
        self.assertIn("- x is one", text)
        self.assertIn("Conclusion: unchanged", text)
        obs, span = self.bp.parse_observations(text)
        self.assertEqual([(o["anchor"], o["polarity"]) for o in obs], [("a.py:1", "asserts")])
        self.assertNotIn("observations", self.bp.strip_observations(text))
        self.assertIn("Ended with [[AGREE]]: reader, critic", prompts["panel-p-leader", 1])

    def test_no_cap_is_sent_unless_asked_and_a_mistyped_effort_stops_the_panel_before_any_run(self):
        rc, _ = self.run_panel()
        self.assertEqual(rc, 0, self.err)
        self.assertFalse([a for _, _, a in self.runs if "--max-budget" in a[:-1]])
        roles = {**self.ROLES, "reader": {**self.ROLES["reader"], "effort": "hihg"}}
        rc, _ = self.run_panel(roles=roles)
        self.assertEqual((rc, self.runs), (2, []))
        self.assertIn("reader: hihg", self.err)

    def test_a_cross_reply_that_is_not_the_schemas_object_is_kept_as_it_came(self):
        bp = _load()
        for reply in ("(cross-examination failed: quota)", "{not json", json.dumps({"other": 1}), "RATIFY a: ok"):
            self.assertEqual(bp.cross_text(reply), reply)
        disputed = bp.cross_text(json.dumps({"verdicts": [{"role": "a", "verdict": "challenge", "reason": "no, b.py:2"}],
                                             "conclusion": "c", "agree": False}))
        self.assertEqual(disputed, "CHALLENGE a: no, b.py:2\n\nConclusion: c")     # no [[AGREE]], no empty block


if __name__ == "__main__":
    unittest.main()
