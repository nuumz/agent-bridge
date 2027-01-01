"""Write-mode guard: a `-m write` peer in the caller's checkout cannot move or discard the caller's uncommitted work
(git restore / checkout / switch / stash / reset / clean are denied); a worktree the bridge owns (`-w`, or bridge-work's
branch `bridge/<name>`) keeps them, so a failed attempt there can still be discarded."""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
from bridgelib import core  # noqa: E402
from bridgelib.adapters import ADAPTERS, Cursor  # noqa: E402


def opts(**kw) -> argparse.Namespace:
    base = dict(mode="write", board=False, deny=[], model=None, add_dir=[], worktree=None, session=None, cont=False)
    return argparse.Namespace(**{**base, **kw})


def git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)


def repo(path: str, branch: str) -> None:
    git(path, "init", "-q", "-b", branch)
    git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")


class Allowlists(unittest.TestCase):
    def test_write_allowlist_no_longer_pre_approves_discard_verbs(self):
        for verb in core.GIT_DISCARD:
            self.assertFalse(any(c == verb or c.startswith(verb + " ") for c in core.CLAUDE_WRITE_BASH), verb)
            self.assertFalse(any(c == f"rtk {verb}" or c.startswith(f"rtk {verb} ") for c in core.CLAUDE_WRITE_BASH),
                             f"rtk {verb}")
        self.assertIn("git stash list", core.CLAUDE_WORKTREE_BASH)         # reads, but `git stash` is denied: moved
        self.assertIn("rtk git restore", core.CLAUDE_WORKTREE_BASH)
        self.assertIn("git add", core.CLAUDE_WRITE_BASH)
        for cmd in ("bunx", "rtk bun", "rtk bunx", "rtk mvn", "rtk git add", "rtk rg", "rtk git status"):
            self.assertIn(cmd, core.CLAUDE_WRITE_BASH)

    def test_bridge_owned_is_the_bridge_work_branch_only(self):
        with tempfile.TemporaryDirectory() as owned, tempfile.TemporaryDirectory() as mine, \
                tempfile.TemporaryDirectory() as plain:
            repo(owned, "bridge/x")
            repo(mine, "main")
            self.assertTrue(core.bridge_owned(owned))
            self.assertFalse(core.bridge_owned(mine))
            self.assertFalse(core.bridge_owned(plain))

    def test_dirty_paths_counts_tracked_changes_only(self):
        with tempfile.TemporaryDirectory() as d:
            repo(d, "main")
            (Path(d) / "a.txt").write_text("1")
            git(d, "add", "a.txt")
            git(d, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "a")
            self.assertEqual(core.dirty_paths(d), [])
            (Path(d) / "a.txt").write_text("2")
            (Path(d) / "scratch.txt").write_text("untracked")
            self.assertEqual(core.dirty_paths(d), ["a.txt"])


class ClaudeArgv(unittest.TestCase):
    def test_callers_checkout_denies_discard_verbs_and_drops_them_from_the_allowlist(self):
        a = ADAPTERS["claude"].argv(opts(), "q")
        deny, allow = a[a.index("--disallowed-tools") + 1], a[a.index("--allowed-tools") + 1]
        for verb in core.GIT_DISCARD:
            self.assertIn(f"Bash({verb}:*)", deny)
        self.assertIn("Bash(git -C:*)", deny)                             # the verb after an option is the same verb
        self.assertIn("Bash(rtk git -C:*)", deny)
        self.assertIn("Bash(rtk git commit:*)", deny)
        self.assertIn("Bash(rtk git restore:*)", deny)
        self.assertNotIn("Bash(git restore:*)", allow)
        self.assertNotIn("Bash(rtk git restore:*)", allow)
        self.assertNotIn("Bash(git stash list:*)", allow)
        self.assertNotIn("Bash(git checkout --:*)", allow)
        self.assertIn("git restore/checkout/switch/stash/reset/clean are denied", ADAPTERS["claude"].preamble(opts()))

    def test_bridge_owned_worktree_keeps_restore_and_checkout(self):
        a = ADAPTERS["claude"].argv(opts(discard_ok=True), "q")
        deny, allow = a[a.index("--disallowed-tools") + 1], a[a.index("--allowed-tools") + 1]
        self.assertNotIn("Bash(git restore:*)", deny)
        self.assertNotIn("Bash(rtk git restore:*)", deny)
        self.assertNotIn("Bash(git checkout:*)", deny)
        self.assertIn("Bash(git restore:*)", allow)
        self.assertIn("Bash(rtk git restore:*)", allow)
        self.assertIn("Bash(git checkout --:*)", allow)
        self.assertIn("Bash(git stash list:*)", allow)
        self.assertIn("Bash(git commit:*)", deny)                       # history stays the user's everywhere
        self.assertIn("Bash(rtk git commit:*)", deny)
        self.assertIn("Bash(git -C:*)", deny)
        self.assertIn("Bash(rtk git -C:*)", deny)

    def test_read_only_runs_are_unchanged(self):
        a = ADAPTERS["claude"].argv(opts(mode="ask"), "q")
        self.assertNotIn("Bash(git restore:*)", a[a.index("--disallowed-tools") + 1])

    def test_dispatched_read_only_task_carries_only_the_read_tools_and_the_board(self):
        with mock.patch.dict(os.environ, {core.TASK_VAR: "7"}):
            for mode in ("ask", "plan"):
                a = ADAPTERS["claude"].argv(opts(mode=mode, board=True), "q")
                self.assertEqual(a[a.index("--tools") + 1], "Read,Grep,Glob,Bash")
                self.assertIn("--strict-mcp-config", a)
                self.assertIn("--disable-slash-commands", a)
                servers = json.loads(a[a.index("--mcp-config") + 1])["mcpServers"]
                self.assertEqual(list(servers), ["bridge"])
                self.assertEqual(servers["bridge"]["args"], ["serve"])
                self.assertNotIn("--setting-sources", a)              # the user's hooks still guard the run
                # the task text is another agent's: a pre-approved `cat` must not read a path outside the workspace
                self.assertEqual(json.loads(a[a.index("--settings") + 1]),
                                 {"permissions": {"blockReadsOutsideWorkingDirectories": True}})
                self.assertLess(a.index("--settings"), a.index("--"))
                self.assertLess(a.index("--mcp-config"), a.index("--"))   # never swallows the prompt

    def test_effort_budget_and_schema_reach_the_cli_and_a_plain_run_carries_none(self):
        schema = json.dumps({"type": "object"})
        a = ADAPTERS["claude"].argv(opts(mode="ask", effort="high", max_budget=2.0, schema=schema), "q")
        for flag, value in (("--effort", "high"), ("--max-budget-usd", "2"), ("--json-schema", schema)):
            self.assertEqual(a[a.index(flag) + 1], value)
            self.assertLess(a.index(flag), a.index("--"))             # never swallows the prompt
        plain = ADAPTERS["claude"].argv(opts(mode="ask"), "q")
        self.assertFalse({"--effort", "--max-budget-usd", "--json-schema"} & set(plain))

    def test_a_schema_run_answers_with_its_object_and_a_budget_stop_with_the_clis_reason(self):
        parse = ADAPTERS["claude"].parse
        # the two result shapes measured on 2.1.340 (2026-12-11), cut to the fields parse() reads
        shaped = parse(json.dumps({"type": "result", "is_error": False, "result": "{\"agree\":true}", "session_id": "s",
                                   "structured_output": {"agree": True, "conclusion": "ยืนยัน"}}))
        self.assertEqual(json.loads(shaped.result), {"agree": True, "conclusion": "ยืนยัน"})
        self.assertIn("ยืนยัน", shaped.result)                         # not \u-escaped: the panel shows it to peers
        stopped = parse(json.dumps({"type": "result", "is_error": True, "subtype": "error_max_budget_usd",
                                    "errors": ["Reached maximum budget ($0.01)"], "session_id": "s"}))
        self.assertTrue(stopped.is_error)
        self.assertEqual(stopped.result, "Reached maximum budget ($0.01)")

    def test_scoped_opt_in_reuses_strict_read_only_profile_without_task_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(core.TASK_VAR, None)
            with_board = ADAPTERS["claude"].argv(opts(mode="ask", board=True, scoped=True), "q")
            self.assertEqual(with_board[with_board.index("--tools") + 1], "Read,Grep,Glob,Bash")
            self.assertIn("--strict-mcp-config", with_board)
            self.assertIn("--disable-slash-commands", with_board)
            servers = json.loads(with_board[with_board.index("--mcp-config") + 1])["mcpServers"]
            self.assertEqual(list(servers), ["bridge"])
            self.assertEqual(json.loads(with_board[with_board.index("--settings") + 1]),
                             {"permissions": {"blockReadsOutsideWorkingDirectories": True}})
            self.assertLess(with_board.index("--mcp-config"), with_board.index("--"))

            no_board = ADAPTERS["claude"].argv(opts(mode="plan", board=False, scoped=True), "q")
            self.assertEqual(no_board[no_board.index("--tools") + 1], "Read,Grep,Glob,Bash")
            self.assertIn("--strict-mcp-config", no_board)
            self.assertNotIn("--mcp-config", no_board)

            write = ADAPTERS["claude"].argv(opts(mode="write", board=True, scoped=True), "q")
            self.assertNotIn("--strict-mcp-config", write)
            self.assertNotIn("--tools", write)

    def test_other_runs_keep_the_full_tool_set(self):
        cases = [({core.TASK_VAR: "7"}, opts(mode="write", board=True)),      # a write task needs its edit tools
                 ({}, opts(mode="ask", board=True)),                          # not dispatched: the caller's own run
                 ({core.TASK_VAR: "7"}, opts(mode="ask"))]                    # no board: nothing to carry
        for env, o in cases:
            with mock.patch.dict(os.environ, env, clear=False):
                if not env:
                    os.environ.pop(core.TASK_VAR, None)
                a = ADAPTERS["claude"].argv(o, "q")
                self.assertNotIn("--strict-mcp-config", a, (env, o.mode, o.board))
                self.assertNotIn("--tools", a, (env, o.mode, o.board))
                self.assertNotIn("--settings", a, (env, o.mode, o.board))


class CopilotArgv(unittest.TestCase):
    def test_callers_checkout_denies_discard_verbs(self):
        a = ADAPTERS["copilot"].argv(opts(), "q")
        self.assertIn("--deny-tool=shell(git restore)", a)
        self.assertIn("--deny-tool=shell(git checkout:*)", a)
        self.assertIn("--deny-tool=shell(git -C:*)", a)
        self.assertIn("--deny-tool=shell(git commit)", a)
        owned = ADAPTERS["copilot"].argv(opts(discard_ok=True), "q")
        self.assertNotIn("--deny-tool=shell(git restore)", owned)
        self.assertIn("--deny-tool=shell(git commit)", owned)
        # a bridge-owned worktree keeps the option-form denies: `git -C <wt> commit` is a commit too
        self.assertIn("--deny-tool=shell(git -C:*)", owned)
        self.assertIn("--deny-tool=shell(git --git-dir:*)", owned)

    def test_a_deep_run_names_model_and_effort_and_dash_m_wins(self):
        cp = ADAPTERS["copilot"]
        with mock.patch.dict(os.environ, {cp.DEEP_VAR: "model-x:xhigh"}):
            deep = cp.argv(opts(mode="ask", depth="deep"), "q")
            self.assertIn("--model=model-x", deep)
            self.assertIn("--reasoning-effort=xhigh", deep)
            named = cp.argv(opts(mode="ask", depth="deep", model="model-y"), "q")
            self.assertIn("--model=model-y", named)
            self.assertFalse([x for x in named if x.startswith("--reasoning-effort") or x == "--model=model-x"])
            plain = cp.argv(opts(mode="ask", depth="standard"), "q")       # `auto` refuses an effort flag
            self.assertFalse([x for x in plain if x.startswith(("--model", "--reasoning-effort"))])
        with mock.patch.dict(os.environ, {cp.DEEP_VAR: "model-z"}):        # no effort part → the model's default
            self.assertFalse([x for x in cp.argv(opts(mode="ask", depth="deep"), "q") if x.startswith("--reasoning")])

    def test_a_new_deep_session_runs_fusion_and_a_resumed_one_the_named_model(self):
        cp = ADAPTERS["copilot"]
        with mock.patch.dict(os.environ):
            os.environ.pop(cp.DEEP_VAR, None)
            new = cp.argv(opts(mode="ask", depth="deep"), "q")
            self.assertIn("--model=fusion", new)
            self.assertIn("--fusion-tier=high", new)
            self.assertFalse([x for x in new if x.startswith("--reasoning-effort")])
            o = opts(mode="ask", depth="deep")
            for case, argv in {"--session": cp.argv(opts(mode="ask", depth="deep", session="s1"), "q"),
                               "-c": cp.argv(opts(mode="ask", depth="deep", cont=True), "q"),
                               "a cut run": cp.resume_argv(o, "s1", "q"),
                               "its answer": cp.answer_argv(o, "s1", "q")}.items():
                with self.subTest(case):
                    self.assertIn("--model=gpt-6.2-sol", argv)
                    self.assertIn("--reasoning-effort=high", argv)
        self.assertIn("--fusion-tier=standard", cp.argv(opts(mode="ask", model="fusion:standard"), "q"))

    def test_depth_comes_from_the_playbook_of_the_kind_or_of_the_prompt(self):
        from bridgelib import ledger
        books = {"review-change": {"depth": "deep", "triggers": r"\breview\b"},
                 "implement": {"triggers": r"\bimplement\b"}}
        self.assertEqual(ledger.depth_for("review-change", "", books), "deep")
        self.assertEqual(ledger.depth_for("", "review this diff", books), "deep")
        self.assertEqual(ledger.depth_for("implement", "review this diff", books), "standard")   # a given kind wins
        self.assertEqual(ledger.depth_for("", "what time is it", books), "standard")
        shipped = ledger.load_playbooks()
        self.assertEqual({k for k, b in shipped.items() if b.get("depth") == "deep"},
                         {"review-change", "defect-root-cause", "design-decision", "spec-vs-code",
                          "analyze-decide-fix", "web-research", "concept-exploration"})


class DeepRuns(unittest.TestCase):
    """The depth a run resolves reaches the argv Copilot is launched with: from the run, its thread and its dry run."""

    def launch(self, root: Path, prompt: str, conv=None, **kw) -> list[str]:
        """The argv execute hands the CLI, stopped right there."""
        import boardlib
        from bridgelib import ledger, runner
        seen = []

        def stop(binary, argv, *a, **k):
            seen.append(argv)
            raise OSError("stopped at launch")

        agent = ADAPTERS["copilot"]
        o = argparse.Namespace(**{"mode": "ask", "deny": [], "model": "", "add_dir": [], "session": "", "cont": False,
                                  "board": False, "timeout": 5, "ignore_quota": True, "no_recover": True, "conv": "",
                                  "kind": "", "depth": "", "worktree": None, "dir": str(root), **kw})
        with mock.patch.object(agent, "resolve", return_value=sys.executable), \
                mock.patch.object(runner, "run", side_effect=stop), \
                mock.patch.object(runner, "RUNS", root / "runs"), \
                mock.patch.object(ledger, "STATE", root), mock.patch.object(ledger, "RUNS", root / "runs"), \
                mock.patch.object(ledger, "LEDGER", root / "ledger.jsonl"), \
                mock.patch.object(boardlib, "BOARD_DIR", root / "board"), \
                mock.patch.object(boardlib, "DB_PATH", root / "board" / "board.db"), \
                mock.patch.dict(os.environ, {agent.DEEP_VAR: "model-x:high"}), redirect_stderr(io.StringIO()):
            with self.assertRaises(OSError):
                runner.execute(agent, o, prompt, None, conv)
        return seen[0]

    def test_a_review_is_launched_deep_and_a_question_is_not(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("--model=model-x", self.launch(Path(d), "review this diff"))
            self.assertIn("--model=model-x", self.launch(Path(d), "ช่วยreviewโค้ดนี้"))        # glued to Thai text
            self.assertNotIn("--model=model-x", self.launch(Path(d), "what time is it"))
            self.assertNotIn("--model=model-x", self.launch(Path(d), "review this diff", depth="standard"))
            self.assertNotIn("--model=model-x", self.launch(Path(d), "add a preview pane"))     # not a review

    def test_a_thread_that_ran_deep_stays_deep(self):
        from bridgelib import runner
        with tempfile.TemporaryDirectory() as d, mock.patch.object(runner, "CONV_DIR", Path(d) / "conv"):
            self.launch(Path(d), "review this diff", runner.Conv("rv"))
            # the follow-up classifies to no playbook; the thread's session must not drop to the default model
            self.assertIn("--model=model-x", self.launch(Path(d), "and the second file?", runner.Conv("rv")))
            self.assertNotIn("--model=model-x", self.launch(Path(d), "and the second file?", runner.Conv("other")))
            # a --kind given (bridge-panel passes the panel's to every role, on a conv a re-run reuses) decides
            self.assertNotIn("--model=model-x", self.launch(Path(d), "and the second file?", runner.Conv("rv"),
                                                            kind="doc-readiness"))
            # … and sets the thread's depth: a follow-up without --kind inherits it
            self.assertNotIn("--model=model-x", self.launch(Path(d), "and the second file?", runner.Conv("rv")))

    def test_a_dry_run_prints_the_argv_a_run_would_use(self):
        with tempfile.TemporaryDirectory() as d:
            env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BRIDGE")}
            env.update(HOME=d, AGENT_BRIDGE_COPILOT_DEEP="model-x:high")
            thread = Path(d) / ".agent-bridge" / "state" / "conv" / "rv"          # a thread that ran deep
            thread.mkdir(parents=True)
            (thread / "state.json").write_text(json.dumps({"name": "rv", "sessions": {}, "turns": 2, "depth": "deep"}))

            def argv(prompt: str, *flags: str) -> list[str]:
                p = subprocess.run([sys.executable, str(BIN / "ask-agent"), "copilot", "--dry-run", "--no-board",
                                    *flags, prompt], cwd=d, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(p.returncode, 0, p.stderr)
                return json.loads(p.stdout)["argv"]

            self.assertIn("--model=model-x", argv("review this diff"))
            self.assertNotIn("--model=model-x", argv("review this diff", "--depth", "standard"))
            self.assertIn("--model=model-x", argv("and the second file?", "--conv", "rv"))
            self.assertNotIn("--model=model-x", argv("and the second file?"))


class CursorHold(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.cfg = root / "cli-config.json"
        self.cfg.write_text(json.dumps({"permissions": {"deny": ["Shell(git commit)"]}}, indent=2) + "\n")
        self.cur = Cursor()
        self.cur.CLI_CONFIG, self.cur.DENY_STATE, self.cur.DENY_LOCK = self.cfg, root / "deny.json", root / "deny.lock"
        self.cur._held = False
        self.repo = root / "repo"
        self.repo.mkdir()
        repo(str(self.repo), "main")

    def tearDown(self):
        if self.cur._held:
            self.cur.finish(None)
        self.tmp.cleanup()

    def deny(self) -> list[str]:
        return json.loads(self.cfg.read_text())["permissions"]["deny"]

    def test_write_run_in_the_callers_checkout_holds_discard_and_history_denies(self):
        self.cur.prepare(opts(dir=str(self.repo)), False)
        deny = self.deny()
        for e in ("Shell(git restore)", "Shell(git restore *)", "Shell(git checkout *)", "Shell(git stash)",
                  "Shell(git -C *)", "Shell(git push *)", "Shell(git tag *)"):
            self.assertIn(e, deny)
        self.assertNotIn("Write(**)", deny)                              # a write run keeps its edits
        self.cur.finish(None)
        self.assertEqual(self.deny(), ["Shell(git commit)"])             # byte-identical restore

    def test_bridge_owned_worktree_holds_history_denies_only(self):
        self.cur.prepare(opts(dir=str(self.repo), discard_ok=True), False)
        deny = self.deny()
        self.assertIn("Shell(git push *)", deny)
        self.assertNotIn("Shell(git restore)", deny)
        self.assertIn("Shell(git -C *)", deny)              # `git -C <wt> commit` is a commit in its worktree too
        self.assertIn("Shell(git --git-dir *)", deny)

    def other(self) -> Cursor:
        other = Cursor()
        other.CLI_CONFIG, other.DENY_STATE = self.cur.CLI_CONFIG, self.cur.DENY_STATE
        other.DENY_LOCK = self.cur.DENY_LOCK
        other._held = False
        return other

    def test_a_read_only_run_in_another_process_adds_its_set_on_top_and_its_death_is_swept(self):
        self.cur.prepare(opts(dir=str(self.repo)), False)               # write hold: this pid
        child = subprocess.Popen([sys.executable, "-c", (
            "import sys, time; from pathlib import Path; sys.path.insert(0, sys.argv[1])\n"
            "from bridgelib.adapters import Cursor\n"
            "c = Cursor(); c.CLI_CONFIG, c.DENY_STATE, c.DENY_LOCK = (Path(p) for p in sys.argv[2:5])\n"
            "c._deny_acquire(); time.sleep(60)"),
            str(BIN), str(self.cur.CLI_CONFIG), str(self.cur.DENY_STATE), str(self.cur.DENY_LOCK)])
        try:
            for _ in range(100):
                try:                                            # read outside the lock: the child may be mid-write
                    if child.pid in json.loads(self.cur.DENY_STATE.read_text()).get("pids", []):
                        break
                except (OSError, json.JSONDecodeError):
                    pass
                __import__("time").sleep(0.05)
            deny = self.deny()
            self.assertIn("Write(**)", deny)                              # the ask set landed on top of the write hold
            self.assertIn("Shell(git restore)", deny)
            self.assertEqual(self.cur._deny_holders(), [child.pid])     # and it is the holder a write run refuses under
        finally:
            child.kill()
            child.wait()
        self.cur.finish(None)                           # last live holder out: the dead one is swept, config restored
        self.assertEqual(self.deny(), ["Shell(git commit)"])

    def test_an_edit_by_cursor_agent_between_two_holds_survives_the_restore(self):
        self.cur.prepare(opts(dir=str(self.repo)), False)
        cfg = json.loads(self.cfg.read_text())
        cfg["model"] = {"modelId": "picked-meanwhile"}                   # cursor-agent rewrote its own config
        self.cfg.write_text(json.dumps(cfg, indent=2) + "\n")
        other = self.other()
        other._deny_acquire()
        other.finish(None)
        self.cur.finish(None)
        after = json.loads(self.cfg.read_text())
        self.assertEqual(after["model"], {"modelId": "picked-meanwhile"})
        self.assertEqual(after["permissions"]["deny"], ["Shell(git commit)"])

    def test_write_refusal_fires_on_a_write_deny_holder_not_on_another_write_run(self):
        self.cur.prepare(opts(dir=str(self.repo)), False)               # a write hold is not a Write(**) hold
        self.assertEqual(self.cur._deny_holders(), [])
        other = self.other()
        other._deny_acquire()
        self.assertEqual(self.cur._deny_holders(), [os.getpid()])
        other.finish(None)

    def test_an_ask_hold_counts_even_when_the_user_already_denies_write(self):
        self.cfg.write_text(json.dumps({"permissions": {"deny": ["Write(**)"]}}) + "\n")
        self.cur._deny_acquire()
        self.assertEqual(self.cur._deny_holders(), [os.getpid()])


class AskAgentWiring(unittest.TestCase):
    """`ask-agent --dry-run` sets discard_ok from the branch and -w, and warns once about a dirty checkout."""

    def run_dry(self, cwd: str, *extra: str) -> tuple[dict, str]:
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if k != core.HOP_VAR}
            env.update(HOME=home, USER="tester")
            out = subprocess.run([str(BIN / "ask-agent"), "claude", "-m", "write", "--dry-run", "-d", cwd, *extra, "q"],
                                 capture_output=True, text=True, env=env, cwd=cwd)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout), out.stderr

    def test_callers_checkout_is_protected_and_a_dirty_tree_is_named(self):
        with tempfile.TemporaryDirectory() as d:
            repo(d, "main")
            (Path(d) / "a.txt").write_text("1")
            git(d, "add", "a.txt")
            git(d, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "a")
            clean, err = self.run_dry(d)
            self.assertIn("Bash(git restore:*)", clean["argv"][clean["argv"].index("--disallowed-tools") + 1])
            self.assertNotIn("uncommitted", err)
            (Path(d) / "a.txt").write_text("2")
            _, err = self.run_dry(d)
            self.assertIn("[bridge] write mode in your checkout: 1 uncommitted path (a.txt)", err)
            with_wt, err = self.run_dry(d, "-w", "x")
            self.assertNotIn("Bash(git restore:*)", with_wt["argv"][with_wt["argv"].index("--disallowed-tools") + 1])
            self.assertNotIn("uncommitted", err)

    def test_bridge_work_branch_is_not_protected(self):
        with tempfile.TemporaryDirectory() as d:
            repo(d, "bridge/x")
            owned, _ = self.run_dry(d)
            self.assertNotIn("Bash(git restore:*)", owned["argv"][owned["argv"].index("--disallowed-tools") + 1])


if __name__ == "__main__":
    unittest.main()
