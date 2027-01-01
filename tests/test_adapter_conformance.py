"""Adapter conformance kit: every peer adapter in ADAPTERS goes through the same checks against the stub CLIs in
tests/fakebin/ — the flags it must emit per mode, in its own syntax (EXPECT), and the whole run through `ask-agent`:
spawn and the [bridge] line, argv identical to --dry-run, the peer's environment, parse of the fixture, a crash, a
quota message (exit 7 + fail-fast + --ignore-quota), a timeout that kills the process group, an ask-back (exit 5),
session resume, --add-dir / -M pass-through, the version probe. A new family passes by adding its stub + fixture under
tests/fakebin/ and one row in EXPECT; a renamed flag fails here, not in a run log."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
FAKEBIN = ROOT / "tests" / "fakebin"
sys.path.insert(0, str(BIN))
sys.path.insert(0, str(FAKEBIN))

import _fakebin  # noqa: E402
import boardlib  # noqa: E402
from bridgelib import core  # noqa: E402
from bridgelib.adapters import ADAPTERS  # noqa: E402

PROMPT = "Review src/retry.py for retry bugs."
# the first event of a claude stream: a run that died after it still names its session
INIT_ONLY = '{"type":"system","subtype":"init","cwd":"/work","session_id":"fb-claude-part"}\n'


class Within(tuple):
    """(flag, entry): `entry` is one of the comma-joined values that follows `flag` — how Claude lists tools."""


class InSetting(tuple):
    """(path, want): inside the JSON object after `--settings`, `want` is in the list (or equals the scalar) at `path`."""


def present(argv: list[str], item) -> bool:
    if isinstance(item, Within):
        flag, entry = item
        return flag in argv and entry in argv[argv.index(flag) + 1].split(",")
    if isinstance(item, InSetting):
        path, want = item
        if "--settings" not in argv:
            return False
        cur = json.loads(argv[argv.index("--settings") + 1])
        for k in path.split("."):
            if not isinstance(cur, dict) or k not in cur:
                return False
            cur = cur[k]
        return (want in cur) if isinstance(cur, list) else (cur == want)
    if isinstance(item, tuple):                            # a contiguous subsequence of argv
        n = len(item)
        return any(tuple(argv[i:i + n]) == item for i in range(len(argv) - n + 1))
    return item in argv                                    # one whole argument


# What each family's CLI must be told, in that CLI's own syntax. `modes`: per bridge mode what must be present and
# what must not (board off); `board_ask`: the same for -m ask with the board on; `git_deny(cmd)`: how the CLI is
# told to deny a git command (None: the family has no deny flag — then `hold` says which entries of its own config
# each mode must hold, as the stub observes them during the run, or `no_commit` names the mechanism, e.g. a sandbox);
# `quota`: a line the CLI prints when the plan is exhausted (must match core.QUOTA_RE); `prompt_flag`: the argument
# right before the prompt.
EXPECT = {
    "claude": dict(
        output=("--output-format", "stream-json"), prompt_flag="--",
        modes={"ask": dict(has=[("--permission-mode", "plan")], not_=[("--permission-mode", "acceptEdits")]),
               "plan": dict(has=[("--permission-mode", "plan")], not_=[("--permission-mode", "acceptEdits")]),
               "write": dict(has=[("--permission-mode", "acceptEdits")], not_=[("--permission-mode", "plan")])},
        board_ask=dict(has=[("--permission-mode", "default"), Within(("--allowed-tools", core.BOARD_TOOLS)),
                            Within(("--disallowed-tools", "Edit")), Within(("--disallowed-tools", "Write"))],
                       not_=[("--permission-mode", "acceptEdits")]),
        git_deny=lambda c: Within(("--disallowed-tools", f"Bash({c}:*)")), hold=None,
        add_dir=lambda d: ("--add-dir", d), model=lambda m: ("--model", m),
        resume=lambda s: ("--resume", s), cont="--continue",
        quota="Claude AI usage limit reached|1761350400",
    ),
    "cursor": dict(
        output=("--output-format", "stream-json"), prompt_flag="--",
        modes={"ask": dict(has=[], not_=["--force", "--mode"]),
               "plan": dict(has=[("--mode", "plan")], not_=["--force"]),
               "write": dict(has=["--force"], not_=["--mode"])},
        board_ask=dict(has=["--approve-mcps"], not_=["--force"]),
        # commit/push/tag and their option forms (`git -C <dir> commit`) are held in every mode
        git_deny=None, hold={"ask": ["Write(**)", *(f"Shell({c})" for c in core.GIT_DENY + core.GIT_OPTION_FORMS)],
                             "plan": [f"Shell({c})" for c in core.GIT_DENY + core.GIT_OPTION_FORMS],
                             "write": [f"Shell({c})" for c in core.GIT_DENY + core.GIT_OPTION_FORMS]},
        add_dir=lambda d: ("--add-dir", d), model=lambda m: ("--model", m),
        resume=lambda s: ("--resume", s), cont="--continue",
        quota="You're out of usage. Upgrade your plan or wait for the limit to reset.",
    ),
    "copilot": dict(
        output=("--output-format", "json"), prompt_flag="-p",
        # read-only: the CLI's own read-only check runs the shell, so there is no blanket shell deny
        # and no `task` sub-agents in any mode: they outlived the caller's time limit
        modes={"ask": dict(has=["--deny-tool=write", "--excluded-tools=task"],
                           not_=["--allow-all-tools", "--deny-tool=shell"]),
               "plan": dict(has=["--deny-tool=write", "--excluded-tools=task"],
                            not_=["--allow-all-tools", "--deny-tool=shell"]),
               "write": dict(has=["--allow-all-tools", "--excluded-tools=task"],
                             not_=["--deny-tool=write", "--deny-tool=shell"])},
        board_ask=dict(has=["--deny-tool=write"], not_=["--allow-all-tools"]),
        git_deny=lambda c: f"--deny-tool=shell({c})", hold=None,
        add_dir=lambda d: f"--add-dir={d}", model=lambda m: f"--model={m}",
        resume=lambda s: f"--resume={s}", cont="--continue",
        quota="You have exceeded your monthly quota of premium requests.",
    ),
    "codex": dict(
        output=("exec", "--json"), prompt_flag="--",
        modes={"ask": dict(has=[("--sandbox", "read-only"), "--skip-git-repo-check"],
                           not_=[("--sandbox", "workspace-write"), "--dangerously-bypass-approvals-and-sandbox"]),
               "plan": dict(has=[("--sandbox", "read-only")], not_=[("--sandbox", "workspace-write")]),
               "write": dict(has=[("--sandbox", "workspace-write")],
                             not_=[("--sandbox", "read-only"), "--dangerously-bypass-approvals-and-sandbox"])},
        board_ask=dict(has=[("--sandbox", "read-only"), ("-c", 'mcp_servers.bridge.args=["serve"]')],
                       not_=[("--sandbox", "workspace-write")]),
        git_deny=None, hold=None,
        no_commit="no deny flag: the workspace-write sandbox keeps .git/ read-only, so a commit cannot land; a dirty "
                  "checkout the bridge does not own is refused (exit 6, tests/test_codex.py)",
        add_dir=None, model=lambda m: ("--model", m),     # an extra root would be writable under workspace-write
        resume=lambda s: ("resume", s), cont=("resume", "--last"),
        quota="You've hit your usage limit. Try again in 3 hours.",
    ),
    "agy": dict(
        output=("--output-format", "stream-json"), prompt_flag="--print=",
        modes={"ask": dict(has=["--sandbox", InSetting(("agentMode", "")), InSetting(("toolPermission", "request-review")),
                                InSetting(("allowNonWorkspaceAccess", False)),
                                InSetting(("permissions.deny", "write_file(*)")),
                                InSetting(("permissions.deny", "mcp(*)"))],
                           not_=[("--mode", "accept-edits"), ("--mode", "plan"), "--dangerously-skip-permissions"]),
               "plan": dict(has=[("--mode", "plan"), "--sandbox", InSetting(("agentMode", "plan")),
                                 InSetting(("toolPermission", "request-review")),
                                 InSetting(("allowNonWorkspaceAccess", False)),
                                 InSetting(("permissions.deny", "write_file(*)")),
                                 InSetting(("permissions.deny", "mcp(*)"))],
                            not_=[("--mode", "accept-edits"), "--dangerously-skip-permissions"]),
               "write": dict(has=[("--mode", "accept-edits"), "--sandbox", InSetting(("agentMode", "accept-edits")),
                                  InSetting(("toolPermission", "proceed-in-sandbox")),
                                  InSetting(("allowNonWorkspaceAccess", False)),
                                  InSetting(("permissions.deny", "mcp(*)"))],
                             not_=[("--mode", "plan"), "--dangerously-skip-permissions",
                                   InSetting(("permissions.deny", "write_file(*)"))])},
        board_ask=dict(has=["--sandbox", InSetting(("toolPermission", "request-review")),
                            InSetting(("allowNonWorkspaceAccess", False)),
                            InSetting(("permissions.deny", "write_file(*)")),
                            InSetting(("permissions.allow", "mcp(bridge/*)"))],
                       not_=[("--mode", "accept-edits"), "--dangerously-skip-permissions",
                             InSetting(("permissions.deny", "mcp(*)"))]),
        git_deny=lambda c: InSetting(("permissions.deny", f"command({c})")), hold=None,
        add_dir=lambda d: ("--add-dir", d), model=lambda m: ("--model", m),
        resume=lambda s: ("--resume", s), cont="--continue",
        # unverified live: exact agy 1.5.22 quota wording not yet captured
        quota="RESOURCE_EXHAUSTED: quota exceeded for this model",
    ),
    "a2a": dict(
        output="send", prompt_flag="--",
        modes={"ask": dict(has=[("--mode", "ask")], not_=[("--mode", "write")]),
               "plan": dict(has=[("--mode", "plan")], not_=[("--mode", "write")]),
               "write": dict(has=[("--mode", "write")], not_=[("--mode", "ask")])},
        board_ask=dict(has=[("--mode", "ask")], not_=[("--mode", "write")]),
        git_deny=None, hold=None,
        no_commit="the remote agent's own rails: the bridge sends text, a mode and a shape, never a credential, a "
                  "path grant or a command",
        add_dir=None, model=lambda m: ("--model", m),
        resume=lambda s: ("--context", s), cont=("--context", "last"),
        quota="[a2a] failed: You've hit your usage limit. Try again in 3 hours.",
    ),
}


def per_family(fn):
    """Run `fn(self, name, agent, expect)` once per registered family, each as its own subTest."""
    def test(self):
        for name, agent in ADAPTERS.items():
            with self.subTest(family=name):
                fn(self, name, agent, EXPECT[name])
    test.__name__, test.__doc__ = fn.__name__, fn.__doc__
    return test


def alive(pid: int) -> bool:
    """A process that still runs — a zombie (dead, not yet reaped by a container's init) does not count."""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(stat) and not stat.startswith("Z")


class Conformance(unittest.TestCase):
    """Every check runs once per family with the stubs first on PATH and a temporary HOME."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.work, self.extra = root / "home", root / "work", root / "spec"
        for d in (self.home, self.work, self.extra):
            d.mkdir()
        self.bindir = root / "fakebin"
        shutil.copytree(FAKEBIN, self.bindir, ignore=shutil.ignore_patterns("__pycache__"))   # a copy: pycache and
        for name in _fakebin.VERSIONS:                                                          # chmod stay out of
            (self.bindir / name).chmod(0o755)                                                   # the checkout
        self.log = root / "calls.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **extra: str) -> dict[str, str]:
        # the outer shell's bridge, stub and Codex-home variables would script the run from outside the test
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("AGENT_BRIDGE_", "FAKEBIN_", "CODEX_HOME", "ANTIGRAVITY_HOME"))}
        env.update({"PATH": f"{self.bindir}{os.pathsep}{env.get('PATH', '')}", "HOME": str(self.home),
                    "USER": "tester", "FAKEBIN_LOG": str(self.log)})
        env.update(extra)
        return env

    def ask(self, *args: str, timeout: int = 60, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(BIN / "ask-agent"), *args], capture_output=True, text=True,
                              env=self.env(**extra), cwd=str(self.work), timeout=timeout)

    def dry(self, family: str, *args: str) -> list[str]:
        p = self.ask(family, "--dry-run", "-d", str(self.work), *args, PROMPT)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)["argv"]

    def calls(self) -> list[dict]:
        return [json.loads(ln) for ln in self.log.read_text().splitlines()] if self.log.is_file() else []

    def list_row(self, name: str, **extra: str) -> str:
        listing = self.ask("--list", **extra)
        self.assertEqual(listing.returncode, 0, listing.stderr)
        return next(ln for ln in listing.stdout.splitlines() if ln.startswith(f"{name} "))

    # -- the table itself
    def test_every_adapter_has_a_stub_a_fixture_and_a_row_in_expect(self):
        self.assertEqual(set(EXPECT), set(ADAPTERS), "one EXPECT row per registered family, no stale rows")
        self.assertEqual(set(boardlib.FAMILIES), set(ADAPTERS),
                         "a family the board can address is an adapter, and every adapter is addressable (a turn "
                         "to it is a task dispatch can run)")
        for name, agent in ADAPTERS.items():
            with self.subTest(family=name):
                self.assertTrue((FAKEBIN / agent.binary).is_file(), f"tests/fakebin/{agent.binary} is missing")
                self.assertTrue((FAKEBIN / "fixtures" / f"{agent.binary}.jsonl").is_file(), "fixture missing")
                self.assertIn(agent.binary, _fakebin.VERSIONS)
                self.assertTrue(core.QUOTA_RE.search(EXPECT[name]["quota"]), "quota line must match core.QUOTA_RE")

    # -- argv per mode (board off)
    @per_family
    def test_modes_read_only_flags_and_write_flags(self, name, agent, x):
        for mode, rule in x["modes"].items():
            argv = self.dry(name, "-m", mode, "--no-board")
            self.assertTrue(present(argv, x["output"]), (mode, argv))
            for item in rule["has"]:
                self.assertTrue(present(argv, item), (mode, item, argv))
            for item in rule["not_"]:
                self.assertFalse(present(argv, item), (mode, item, argv))
            if x["prompt_flag"].endswith("="):
                self.assertTrue(argv[-1].startswith(x["prompt_flag"]),
                                "the prompt is the last argument, attached to its flag")
            else:
                self.assertEqual(argv[-2], x["prompt_flag"], "the prompt is the last argument, after its flag")
            self.assertIn(PROMPT, argv[-1])
            self.assertIn("Bridge protocol", argv[-1], "the protocol suffix rides on the prompt")
            if agent.supports_deny:
                for cmd in core.GIT_DENY:               # history stays the user's, in every mode
                    self.assertTrue(present(argv, x["git_deny"](cmd)), (mode, cmd, argv))
                for cmd in core.BRIDGE_CMDS:            # one hop: no bridge command, local or over the network
                    self.assertTrue(present(argv, x["git_deny"](cmd)), (mode, cmd, argv))
            if agent.supports_deny and mode == "write":
                for cmd in core.GIT_DISCARD:            # the caller's checkout: their uncommitted work stays
                    self.assertTrue(present(argv, x["git_deny"](cmd)), (cmd, argv))
            if not agent.supports_deny:
                self.assertIsNone(x["git_deny"], "a family without a deny flag declares a hold or a sandbox instead")
                self.assertTrue(x["hold"] or x.get("no_commit"),
                                "…and the row says how a commit is prevented: `hold` (config entries the stub "
                                "observes) or `no_commit` (the mechanism, e.g. a sandbox)")

    @per_family
    def test_board_on_ask_keeps_the_run_read_only_and_reaches_the_board(self, name, agent, x):
        argv = self.dry(name, "-m", "ask")
        for item in x["board_ask"]["has"]:
            self.assertTrue(present(argv, item), (item, argv))
        for item in x["board_ask"]["not_"]:
            self.assertFalse(present(argv, item), (item, argv))

    @per_family
    def test_add_dir_model_and_session_pass_through(self, name, agent, x):
        argv = self.dry(name, "--no-board", "--add-dir", str(self.extra), "-M", "model-x", "--session", "sess-1")
        if x["add_dir"] is None:                             # no path grant for this peer, asked for or not
            self.assertNotIn(str(self.extra), " ".join(argv), argv)
        else:
            self.assertTrue(present(argv, x["add_dir"](str(self.extra))), argv)
        self.assertTrue(present(argv, x["model"]("model-x")), argv)
        self.assertTrue(present(argv, x["resume"]("sess-1")), argv)
        self.assertFalse(present(argv, x["cont"]), argv)
        latest = self.dry(name, "--no-board", "-c")
        self.assertTrue(present(latest, x["cont"]), latest)
        self.assertFalse(present(latest, x["resume"]("sess-1")), latest)
        self.assertNotIn(str(self.extra), " ".join(latest), "no grant that was not asked for")

    def test_copilot_read_only_runs_may_read_the_personal_instructions_and_a_write_run_never_reaches_them(self):
        real = Path(self.tmp.name) / "instructions-repo" / ".copilot"     # ~/.copilot is a link into a repo
        (real / "instructions").mkdir(parents=True)
        (self.home / ".copilot").symlink_to(real)
        own = str((real / "instructions").resolve())
        for mode in ("ask", "plan"):            # the CLI names the applyTo files by this path, never the link
            argv = self.dry("copilot", "-m", mode, "--no-board")
            self.assertIn(f"--add-dir={own}", argv, mode)
            self.assertRegex(argv[-1], rf"File access roots [^\n]*{re.escape(own)}", "the preamble names the grant")
        self.assertNotIn(own, " ".join(self.dry("copilot", "-m", "write", "--no-board")),
                         "a write run's shell would write into an added dir")

    def test_text_is_a_bare_claude_one_shot(self):
        argv = self.dry("claude", "--text", "-M", "sonnet")
        tools = argv.index("--tools")
        self.assertEqual(argv[tools + 1], "", argv)
        for flag in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "project")
        self.assertNotIn("Headless", argv[-1], "no tools, so no Bash preamble")
        self.assertNotIn("mcp__bridge", " ".join(argv), "--text implies --no-board")
        plain = self.dry("claude", "--no-board")
        self.assertNotIn("--tools", plain)
        for refused in (("copilot", "--text"), ("claude", "--text", "-m", "write"), ("claude", "--text", "--conv", "x"),
                        ("claude", "--text", "--session", "s"), ("claude", "--text", "--scoped"),
                        ("claude", "--scoped", "-m", "write")):
            p = self.ask(refused[0], "--dry-run", "-d", str(self.work), *refused[1:], PROMPT)
            self.assertEqual(p.returncode, 2, (refused, p.stderr))

    def test_scoped_thread_keeps_strict_profile_across_follow_up_turns(self):
        first = self.ask("claude", "--scoped", "--no-board", "--conv", "scoped-th", "-d", str(self.work), PROMPT)
        self.assertEqual(first.returncode, 0, first.stderr)
        follow = self.dry("claude", "--no-board", "--conv", "scoped-th")
        self.assertIn("--strict-mcp-config", follow)
        self.assertEqual(follow[follow.index("--tools") + 1], "Read,Grep,Glob,Bash")
        # --conv-auto without --scoped does not hijack a scoped thread
        auto_unscoped = self.ask("claude", "--dry-run", "--no-board", "--conv-auto", "-d", str(self.work), PROMPT)
        self.assertEqual(auto_unscoped.returncode, 0, auto_unscoped.stderr)
        self.assertIn("starting new thread", auto_unscoped.stderr)
        self.assertNotIn("--strict-mcp-config", json.loads(auto_unscoped.stdout)["argv"])
        # --conv-auto with --scoped resumes the matching scoped thread
        auto_scoped = self.ask("claude", "--dry-run", "--scoped", "--no-board", "--conv-auto", "-d", str(self.work), PROMPT)
        self.assertEqual(auto_scoped.returncode, 0, auto_scoped.stderr)
        self.assertIn("resuming 'scoped-th'", auto_scoped.stderr)
        # a write turn on a scoped thread clears scoped so later read turns keep the write turn's full profile
        wrote = self.ask("claude", "-m", "write", "--no-board", "--conv", "scoped-th", "-d", str(self.work), PROMPT)
        self.assertEqual(wrote.returncode, 0, wrote.stderr)
        after_write = self.dry("claude", "--no-board", "--conv", "scoped-th")
        self.assertNotIn("--strict-mcp-config", after_write)
        # an existing unscoped session refuses to flip to --scoped mid-thread
        plain_first = self.ask("claude", "--no-board", "--conv", "plain-th", "-d", str(self.work), PROMPT)
        self.assertEqual(plain_first.returncode, 0, plain_first.stderr)
        flip = self.ask("claude", "--dry-run", "--scoped", "--no-board", "--conv", "plain-th", "-d", str(self.work), PROMPT)
        self.assertEqual(flip.returncode, 0, flip.stderr)
        self.assertIn("keeping unscoped profile", flip.stderr)
        self.assertNotIn("--strict-mcp-config", json.loads(flip.stdout)["argv"])

    def test_effort_budget_and_schema_go_to_claude_and_are_refused_where_no_flag_exists(self):
        schema = self.work / "shape.json"
        schema.write_text(json.dumps({"type": "object", "required": ["agree"]}))
        argv = self.dry("claude", "--no-board", "--effort", "high", "--max-budget", "1.5", "--schema", str(schema))
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "1.5")
        self.assertEqual(json.loads(argv[argv.index("--json-schema") + 1]), {"type": "object", "required": ["agree"]})
        # a role's `effort` is the default on a peer that has the flag, and is no reason to refuse one that has not
        self.assertEqual((lead := self.dry("claude", "--no-board", "--role", "leader"))[lead.index("--effort") + 1], "high")
        self.assertEqual((low := self.dry("claude", "--no-board", "--role", "leader", "--effort", "low"))
                         [low.index("--effort") + 1], "low")
        self.assertNotIn("--effort", self.dry("copilot", "--no-board", "--role", "leader"))
        for refused in (("copilot", "--effort", "high"), ("copilot", "--max-budget", "1"),
                        ("copilot", "--schema", "{}"), ("claude", "--max-budget", "0"),
                        ("claude", "--max-budget", "inf"), ("claude", "--schema", "not json"),
                        ("claude", "--schema", "[1]"), ("dialog", "--effort", "high"), ("dialog", "--schema", "{}")):
            p = self.ask(refused[0], "--dry-run", "--no-board", "-d", str(self.work), *refused[1:], PROMPT)
            self.assertEqual(p.returncode, 2, (refused, p.stderr))

    # -- a failed run names the session its partial stream carried (code-built; no peer turn)
    def resume_lines(self, stderr: str) -> list[str]:
        return [ln for ln in stderr.splitlines() if ln.startswith("[bridge] resume:")]

    def resume(self, session: str, mode: str = "") -> str:
        # the dir the run ran in: Claude and Cursor keep sessions per working dir, so a line without it resumes nothing
        return (f"[bridge] resume: ask-agent claude -d {shlex.quote(str(self.work.resolve()))}"
                f"{f' -m {mode}' if mode else ''} --depth deep --no-board --session {session}")   # PROMPT reviews: deep

    def granted(self) -> tuple[Path, list[str], list[str]]:
        """A run with every grant and restriction a resume must keep: (its dir, its options, the expected flags)."""
        spaced, second = self.work / "my work", Path(self.tmp.name) / "spec two"
        spaced.mkdir()
        second.mkdir()
        opts = ["-d", str(spaced), "-m", "plan", "--add-dir", str(self.extra), "--add-dir", str(second),
                "--deny", "Bash(curl:*)", "-M", "model-x", "--scoped", "--no-board"]
        return spaced, opts, ["-d", str(spaced.resolve()), "-m", "plan", "--add-dir", str(self.extra),
                              "--add-dir", str(second), "--deny", "Bash(curl:*)", "-M", "model-x",
                              "--scoped", "--no-board"]

    def test_a_failed_run_resume_line_keeps_its_grants_and_restrictions(self):
        spaced, opts, flags = self.granted()
        p = self.ask("claude", *opts, PROMPT, FAKEBIN_EXIT="1", FAKEBIN_STDOUT=INIT_ONLY)
        self.assertEqual(p.returncode, 1, p.stderr)
        [line] = self.resume_lines(p.stderr)
        self.assertEqual(line, "[bridge] resume: " + shlex.join(["ask-agent", "claude", *flags,
                                                                  "--session", "fb-claude-part"]))
        self.assertIn(f"-d '{spaced.resolve()}'", line, "a dir with a space is quoted")

    def test_a_prompt_holding_a_nul_byte_still_reaches_the_peer(self):
        # no argv can hold one: a verify tail or a file quoted into the prompt must not end the run before it starts
        p = subprocess.run([sys.executable, str(BIN / "ask-agent"), "claude", "--no-board", "-d", str(self.work)],
                           input="read this\0and this", capture_output=True, text=True, env=self.env(),
                           cwd=str(self.work), timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("read this\ufffdand this", " ".join(self.calls()[-1]["argv"]))

    def test_a_failed_run_with_a_partial_session_prints_the_resume_line(self):
        p = self.ask("claude", "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1", FAKEBIN_STDOUT=INIT_ONLY)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(self.resume_lines(p.stderr), [self.resume("fb-claude-part")])

    def test_an_exit_0_run_the_peer_reported_as_an_error_prints_the_resume_line_with_its_mode(self):
        p = self.ask("claude", "--no-board", "-m", "plan", "-d", str(self.work), PROMPT,
                     FAKEBIN_STDOUT='{"type":"result","is_error":true,"result":"boom","session_id":"fb-claude-err"}\n')
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(self.resume_lines(p.stderr), [self.resume("fb-claude-err", "plan")])

    def test_a_failed_text_run_saves_no_session_and_gets_no_resume_line(self):
        p = self.ask("claude", "--text", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1", FAKEBIN_STDOUT=INIT_ONLY)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(self.resume_lines(p.stderr), [])

    def test_a_conv_run_killed_at_timeout_names_the_partial_session_never_the_conv(self):
        p = self.ask("claude", "--no-board", "--conv", "killed", "-t", "2", "-d", str(self.work), PROMPT,
                     FAKEBIN_PARTIAL=INIT_ONLY, FAKEBIN_SLEEP="20", timeout=30)
        self.assertEqual(p.returncode, 143, p.stderr)
        # Conv records a session only on success, so `--conv killed` would resume none: the line names the session
        self.assertEqual(self.resume_lines(p.stderr), [self.resume("fb-claude-part")])

    def test_a_dispatched_thread_drops_a_session_that_failed_to_resume_and_a_run_by_hand_keeps_it(self):
        state = self.home / ".agent-bridge" / "state" / "conv" / "a2a+c+t" / "state.json"
        sessions = lambda: json.loads(state.read_text())["sessions"]   # noqa: E731
        first = self.ask("claude", "--no-board", "--conv", "a2a+c+t", "-d", str(self.work), PROMPT)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("claude", sessions())
        by_hand = self.ask("claude", "--no-board", "--conv", "a2a+c+t", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1")
        self.assertEqual(by_hand.returncode, 1, by_hand.stderr)
        self.assertIn("claude", sessions(), "a person re-runs it by hand: the session stays")
        quota = self.ask("claude", "--no-board", "--conv", "a2a+c+t", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1",
                         FAKEBIN_STDOUT="You have hit your usage limit\n", AGENT_BRIDGE_TASK="6")
        self.assertEqual(quota.returncode, 7, quota.stderr)
        self.assertIn("claude", sessions(), "out of quota: the session is fine, the vendor is not")
        shutil.rmtree(self.home / ".agent-bridge" / "state" / "quota")      # the mark would fail the next run fast
        dispatched = self.ask("claude", "--no-board", "--conv", "a2a+c+t", "-d", str(self.work), PROMPT,
                              FAKEBIN_EXIT="1", AGENT_BRIDGE_TASK="7")
        self.assertEqual(dispatched.returncode, 1, dispatched.stderr)
        self.assertNotIn("claude", sessions(), "a board task's failed resume: the next turn starts fresh")

    def test_a_partial_stream_without_a_session_gets_no_resume_line(self):
        p = self.ask("claude", "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1",
                     FAKEBIN_STDOUT='{"type":"assistant","message":{"content":[]}}\n')
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(self.resume_lines(p.stderr), [])

    def test_an_incomplete_claude_stream_keeps_session_drops_tool_output_and_skips_citations(self):
        (self.work / "src").mkdir(exist_ok=True)
        (self.work / "src" / "retry.py").write_text("a = 1\nb = 2\n")
        stream = (
            '{"type":"system","subtype":"init","cwd":"/work","session_id":"fb-claude-mid"}\n'
            '{"type":"assistant","message":{"content":[{"type":"text","text":"Checking retry."},'
            '{"type":"tool_use","name":"Read","input":{"file_path":"src/retry.py"}}]}}\n'
            '{"type":"user","message":{"content":[{"type":"tool_result","content":"RAW_TOOL_PAYLOAD src/retry.py:2"}]}}\n'
        )
        p = self.ask("claude", "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1", FAKEBIN_STDOUT=stream)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("Claude stream incomplete: no result event.", p.stdout)
        self.assertIn("Checking retry.", p.stdout)
        self.assertNotIn("RAW_TOOL_PAYLOAD", p.stdout)
        self.assertEqual(self.resume_lines(p.stderr), [self.resume("fb-claude-mid")])
        row = self.last_row()
        self.assertEqual(row["citations_total"], 0)
        self.assertEqual(row["tool_calls"], 1)

    # -- runner.text_call: the one-shot claude call the planner and the judge use
    def text_call(self, tag: str = "plan", peer: str = "claude", **extra: str):
        from bridgelib import ledger, runner
        root = Path(self.tmp.name)
        with mock.patch.dict(os.environ, self.env(**extra), clear=True), \
                mock.patch.object(runner, "RUNS", root / "runs"), \
                mock.patch.object(core, "QUOTA_DIR", root / "quota"), \
                mock.patch.object(ledger, "LEDGER", root / "ledger.jsonl"):
            return runner.text_call(PROMPT, tag, 30, peer=peer)

    def test_text_call_is_a_text_only_claude_run_in_an_empty_temp_dir(self):
        rc, text, log, cost = self.text_call("plan")
        self.assertEqual(rc, 0, text)
        self.assertIn(_fakebin.ANSWER, text)
        self.assertEqual(cost, 0.0421)
        self.assertTrue(log.name.endswith("-claude.plan.json"), log)
        self.assertEqual(log.parent, Path(self.tmp.name) / "runs")
        self.assertTrue(log.with_suffix(".prompt.txt").is_file(), "the prompt is kept beside the log")
        [call] = self.calls()
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "", argv)
        self.assertIn("--no-session-persistence", argv)
        for flag in ("--resume", "--continue", "--fork-session", "--add-dir"):
            self.assertNotIn(flag, argv)
        self.assertTrue(present(argv, ("--permission-mode", "plan")), argv)
        self.assertEqual(argv[-1], PROMPT, "no PROTOCOL, no preamble: a text call cannot honour a resume promise")
        self.assertNotIn(str(self.work), call["cwd"])
        self.assertNotEqual(call["cwd"], os.getcwd())
        self.assertFalse(Path(call["cwd"]).exists(), "the temp dir is gone after the call")
        ledger_file = Path(self.tmp.name) / "ledger.jsonl"
        rows = [json.loads(ln) for ln in ledger_file.read_text().splitlines()] if ledger_file.is_file() else []
        self.assertEqual([r for r in rows if r.get("type") == "run"], [], "no `type: run` row to skew learn")

    def test_text_call_disabled_is_4_and_quota_is_7_with_no_invocation(self):
        with mock.patch.dict(core.DISABLED, {"claude": "off in this test"}):
            rc, _text, log, cost = self.text_call()
        self.assertEqual((rc, log, cost), (4, None, None))
        with mock.patch.object(core, "QUOTA_DIR", Path(self.tmp.name) / "quota"):
            core.quota_mark("claude", "Claude AI usage limit reached")
        rc, _text, log, _cost = self.text_call()
        self.assertEqual((rc, log), (7, None))
        self.assertEqual(self.calls(), [], "nothing was spawned")

    def test_text_call_quota_text_on_a_failed_call_is_7_and_marks_claude(self):
        rc, text, log, _cost = self.text_call(FAKEBIN_EXIT="1", FAKEBIN_STDOUT="",
                                              FAKEBIN_STDERR="Claude AI usage limit reached|1761350400")
        self.assertEqual(rc, 7, text)
        self.assertIsNotNone(log)
        with mock.patch.object(core, "QUOTA_DIR", Path(self.tmp.name) / "quota"):
            self.assertIsNotNone(core.quota_block("claude"), "the next call fails fast without an invocation")

    def test_text_call_finds_copilots_quota_error_behind_text_and_far_from_the_end(self):
        stream = "\n".join(json.dumps(e) for e in (
            {"type": "assistant.message", "data": {"phase": "commentary", "content": "Reading first."}},
            {"type": "session.error", "data": {"message": "You have exceeded your monthly quota"}},
            {"type": "session.usage_info", "data": {"filler": "x" * 6000}}))
        rc, text, _log, _cost = self.text_call(peer="copilot", FAKEBIN_EXIT="1", FAKEBIN_STDOUT=stream)
        self.assertEqual(rc, 7, text)

    def test_text_call_exit_0_with_is_error_is_1(self):
        rc, text, _log, _cost = self.text_call(
            FAKEBIN_STDOUT='{"type":"result","is_error":true,"result":"boom","session_id":"fb-claude-err"}\n')
        self.assertEqual((rc, text), (1, "boom"))
        with mock.patch.object(core, "QUOTA_DIR", Path(self.tmp.name) / "quota"):
            self.assertIsNone(core.quota_block("claude"), "an error that is not a quota line marks nothing")

    def test_text_call_logs_never_become_run_rows_on_backfill(self):
        from bridgelib import ledger
        rc, _text, log, _cost = self.text_call("plan")
        self.assertEqual(rc, 0)
        self.assertTrue(log.with_suffix(".prompt.txt").name.endswith("-claude.plan.prompt.txt"))
        root = Path(self.tmp.name)
        with mock.patch.object(ledger, "RUNS", root / "runs"), mock.patch.object(ledger, "STATE", root / "state"), \
                mock.patch.object(ledger, "LEDGER", root / "ledger.jsonl"):
            ledger.backfill()
            rows = ledger.rows()
        self.assertEqual([r for r in rows if r.get("type") == "run"], [])

    # -- parse
    @per_family
    def test_parse_reads_the_fixture(self, name, agent, x):
        parsed = agent.parse(_fakebin.fixture(agent.binary))
        self.assertFalse(parsed.is_error, parsed.result)
        self.assertIn(_fakebin.ANSWER, parsed.result)
        self.assertTrue(parsed.session, "the session id is what --session resumes")
        for tok in (parsed.tok_in, parsed.tok_out):
            self.assertTrue(tok == "?" or (isinstance(tok, int) and tok >= 0), tok)

    # -- the whole run
    @per_family
    def test_run_answers_with_the_bridge_line_and_the_dry_run_argv(self, name, agent, x):
        expected = self.dry(name)
        before = len(self.calls())
        p = self.ask(name, "-d", str(self.work), PROMPT, AGENT_BRIDGE_A2A_TOKEN="s3cret-token")
        self.assertEqual(p.returncode, 0, p.stderr)
        parsed = agent.parse(_fakebin.fixture(agent.binary))
        self.assertIn(parsed.result, p.stdout)
        self.assertIn(f"[bridge] agent={name} session={parsed.session} tokens=in:{parsed.tok_in}/out:{parsed.tok_out}",
                      p.stdout)
        self.assertEqual(len(self.calls()), before + 1, "one spawn per run")
        call = self.calls()[before]
        def same(argv):                     # the usage file is named after the run's log, which a dry run has not got
            return ["--usage-output-file=" if a.startswith("--usage-output-file=") else a for a in argv]
        self.assertEqual(same(call["argv"]), same(expected), "the run sends exactly what --dry-run showed")
        self.assertEqual(call["cwd"], str(self.work.resolve()))
        self.assertIn(core.HOP_VAR, call["env"], "the peer is told it is one hop in")
        self.assertRegex(call["env"].get(core.IDENTITY_VAR, ""), rf"^{name}#\d+$")
        self.assertFalse([k for k in call["env"] if k.startswith(core.PRIVATE_ENV_PREFIXES)],
                         "the caller's session identity never reaches the peer")
        self.assertEqual("AGENT_BRIDGE_A2A_TOKEN" in call["env"], name == "a2a",
                         "the A2A token reaches the a2a run and no other peer (a prompt-injected peer could print it)")
        self.assertNotIn("s3cret-token", p.stdout + p.stderr)

    @per_family
    def test_config_hold_during_the_run_and_released_after(self, name, agent, x):
        if not x["hold"]:
            self.skipTest("this family denies through flags, not a config hold")
        cfg = self.home / ".cursor" / "cli-config.json"
        for mode, entries in x["hold"].items():
            before = len(self.calls())
            p = self.ask(name, "-m", mode, "--no-board", "-d", str(self.work), PROMPT)
            self.assertEqual(p.returncode, 0, p.stderr)
            seen = json.loads(self.calls()[before]["cursor_config"] or "{}")
            deny = (seen.get("permissions") or {}).get("deny") or []
            for e in entries:
                self.assertIn(e, deny, (mode, deny))
            self.assertFalse(cfg.exists(), "a config file the hold created on a fresh HOME is removed again")

    @per_family
    def test_crash_exit_code_and_the_peers_own_first_stderr_line(self, name, agent, x):
        p = self.ask(name, "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1", FAKEBIN_STDOUT="",
                     FAKEBIN_STDERR="Error: config.json is not valid JSON\n    at parse (cli.js:10)")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("[bridge] error: Error: config.json is not valid JSON", p.stderr)
        self.assertEqual(self.last_row()["error"], "Error: config.json is not valid JSON")   # what learn can count

    def last_row(self) -> dict:
        return json.loads((self.home / ".agent-bridge" / "state" / "ledger.jsonl").read_text().splitlines()[-1])

    def test_an_error_only_the_stream_reports_is_the_error_line_and_the_rows_error(self):
        # stderr empty, exit 1: Claude's API error and Copilot's session.error are in the stream, not on stderr
        streams = {"claude": ('{"type":"result","subtype":"success","is_error":true,"session_id":"s1",'
                              '"result":"API Error: Can\'t reach the API server (ENOTFOUND)"}',
                              "API Error: Can't reach the API server (ENOTFOUND)"),
                   "copilot": ('{"type":"session.error","data":{"errorType":"query",'
                               '"message":"Execution failed: Model \\"m-1\\" is not available."}}\n'
                               '{"type":"result","exitCode":1}',
                               'Execution failed: Model "m-1" is not available.'),
                   "copilot, no result event": ('{"type":"session.error","data":{"message":"boom"}}', "boom")}
        for case, (stream, said) in streams.items():
            name = case.split(",")[0]
            with self.subTest(case):
                p = self.ask(name, "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1", FAKEBIN_STDOUT=stream)
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertIn(f"[bridge] error: {said}", p.stderr)
                self.assertEqual(self.last_row()["error"], said)

    def test_claude_untrusted_settings_banner_is_never_the_error_reason(self):
        banner = (
            "Ignoring 4 permissions.allow entries from .claude/settings.local.json: "
            "this workspace has not been trusted"
        )
        failed = "Error: --resume requires a valid session ID"
        p = self.ask("claude", "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1",
                     FAKEBIN_STDOUT="", FAKEBIN_STDERR=f"{banner}\n{failed}")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn(f"[bridge] error: {failed}", p.stderr)
        self.assertEqual(self.last_row()["error"], failed)

    def test_a_warning_before_the_error_is_never_the_reason(self):
        # Copilot 1.0.119's stderr on a run that ended with a full disk (folder and session id changed)
        warning = ('Warning: Skipped repository hooks (repository settings) because the folder "/work/repo" is not '
                   'trusted. To load them without approving all tools, add the folder to "trustedFolders" in '
                   '~/.copilot/config.json. COPILOT_ALLOW_ALL=true also trusts it, but approves all tools.')
        failed = ("Failed to save session: Error: session save failed: GenericFailure, Failed to append to JSONL file "
                  "~/.copilot/session-state/s1/events.jsonl: I/O error: No space left on device (os error 28)")
        cases = {"the error line after it": (f"{warning}\n{failed}", "", failed[:240]),
                 "only the warning: the stream's error": (warning, '{"type":"session.error","data":{"message":"boom"}}',
                                                         "boom")}
        for case, (stderr, stream, said) in cases.items():
            with self.subTest(case):
                p = self.ask("copilot", "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1",
                             FAKEBIN_STDOUT=stream, FAKEBIN_STDERR=stderr)
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertIn(f"[bridge] error: {said}", p.stderr)
                self.assertEqual(self.last_row()["error"], said)

    @per_family
    def test_quota_exit_7_fail_fast_and_ignore_quota(self, name, agent, x):
        p = self.ask(name, "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1", FAKEBIN_STDOUT="",
                     FAKEBIN_STDERR=x["quota"])
        self.assertEqual(p.returncode, 7, p.stderr)
        self.assertIn(f"[bridge] error: {name} out of quota", p.stderr)
        n = len(self.calls())
        fast = self.ask(name, "--no-board", "-d", str(self.work), PROMPT)
        self.assertEqual(fast.returncode, 7, fast.stderr)
        self.assertEqual(len(self.calls()), n, "a marked peer is not spawned")
        self.assertIn("[bridge] error:", fast.stderr)
        self.assertIn("⚠", self.list_row(name))
        again = self.ask(name, "--no-board", "--ignore-quota", "-d", str(self.work), PROMPT)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn(f"[bridge] {name} answered — quota mark cleared", again.stderr)

    def test_copilot_quota_error_far_from_the_end_of_the_stream_still_marks_the_peer(self):
        # Copilot CLI, 2026-12-31: `session.error`, then 5,000-34,000 characters of other events, stderr empty
        def events(before: str) -> str:
            said = [{"type": "assistant.message", "data": {"phase": "commentary", "content": before}}] if before else []
            return "\n".join(json.dumps(e) for e in (
                *said,
                {"type": "session.error", "data": {"errorType": "quota", "errorCode": "quota_exceeded", "message":
                                                   "You have exceeded your monthly quota (Request ID: X:1)"}},
                {"type": "session.error", "data": {"message": "session aborted"}},
                {"type": "session.usage_info", "data": {"filler": "x" * 6000}},
                {"type": "result", "sessionId": "s-quota", "exitCode": 1, "usage": {}}))
        for exit_code in ("1", "0"):
            for before in ("", "Reading the diff first."):
                with self.subTest(exit=exit_code, before=before):
                    p = self.ask("copilot", "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT=exit_code,
                                 FAKEBIN_STDOUT=events(before))
                    self.assertEqual(p.returncode, 7, p.stderr)
                    n = len(self.calls())
                    self.assertEqual(self.ask("copilot", "--no-board", "-d", str(self.work), PROMPT).returncode, 7)
                    self.assertEqual(len(self.calls()), n, "a marked peer is not spawned")
                    shutil.rmtree(self.home / ".agent-bridge" / "state" / "quota")

    def test_a_copilot_session_over_300_credits_is_named_and_still_answers(self):
        cases = ((300, [], None), (301, [], "no --session"), (1716.2, ["--conv", "long"], "a new --conv name"))
        for credits, args, fresh in cases:
            with self.subTest(credits=credits, args=args):
                checkpoint = json.dumps({"type": "session.usage_checkpoint",
                                         "data": {"totalNanoAiu": int(credits * 1e9)}})
                p = self.ask("copilot", "--no-board", "-d", str(self.work), *args, PROMPT,
                             FAKEBIN_STDOUT=f"{checkpoint}\n{_fakebin.fixture('copilot')}")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn(_fakebin.ANSWER, p.stdout)
                warned = [ln for ln in p.stderr.splitlines() if "AI credits" in ln]
                self.assertEqual(len(warned), 1 if fresh else 0, p.stderr)
                if fresh:
                    self.assertIn(f"has used {credits:,.0f} AI credits", warned[0])
                    self.assertIn(f"new session ({fresh})", warned[0])
        p = self.ask("copilot", "--no-board", "--json", "-d", str(self.work), PROMPT,
                     FAKEBIN_STDOUT=f"{checkpoint}\n{_fakebin.fixture('copilot')}")
        self.assertIn("has used 1,716 AI credits", p.stderr, "--json prints no [bridge] line, but still warns")

    def test_an_answer_about_quotas_is_not_a_quota_error(self):
        stream = "\n".join(json.dumps(e) for e in (
            {"type": "assistant.message", "data": {"phase": "final_answer", "content": "It says: quota exceeded."}},
            {"type": "session.error", "data": {"message": "disk full"}},
            {"type": "session.usage_info", "data": {"filler": "x" * 6000}}))
        p = self.ask("copilot", "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_EXIT="1", FAKEBIN_STDOUT=stream)
        self.assertEqual(p.returncode, 1, p.stderr)

    @per_family
    def test_timeout_kills_the_peer_and_its_children(self, name, agent, x):
        before = len(self.calls())
        p = self.ask(name, "--no-board", "-t", "2", "-d", str(self.work), PROMPT, FAKEBIN_SLEEP="20", timeout=30)
        self.assertEqual(p.returncode, 143, p.stderr)                 # -t 2: the stub must have started by then
        self.assertIn("killed after 2s", p.stderr)
        self.assertEqual(self.last_row()["error"], "killed after 2s")
        call = self.calls()[before]
        self.assertFalse(alive(call["pid"]), "the peer must be gone")
        self.assertFalse(alive(call["child_pid"]), "the peer's child must die with it (process group)")

    @per_family
    def test_ask_back_exits_5_with_how_to_answer(self, name, agent, x):
        p = self.ask(name, "--no-board", "-d", str(self.work), PROMPT,
                     FAKEBIN_RESULT="One fact is missing.\n[[ASK]] which environment showed the timeout?")
        self.assertEqual(p.returncode, 5, p.stderr)
        self.assertIn("[bridge] the peer asks back: which environment showed the timeout?", p.stderr)
        session = agent.parse(_fakebin.fixture(agent.binary)).session
        self.assertIn(f"[bridge] answer with: ask-agent {name} -d {shlex.quote(str(self.work.resolve()))} --depth deep "
                      f"--no-board --session {shlex.quote(session)} \"<answer>\"", p.stderr)
        row = json.loads((self.home / ".agent-bridge" / "state" / "ledger.jsonl").read_text().splitlines()[-1])
        self.assertEqual(row["ask"], "which environment showed the timeout?")    # what `learn --team` classifies

    def answer_with(self, *args: str) -> str:
        p = self.ask("claude", *args, PROMPT, FAKEBIN_RESULT="One fact is missing.\n[[ASK]] which environment?")
        self.assertEqual(p.returncode, 5, p.stderr)
        [line] = [ln for ln in p.stderr.splitlines() if ln.startswith("[bridge] answer with: ")]
        self.assertTrue(line.endswith(' "<answer>" (to grant an access it names, add it to that run: --add-dir, '
                                      "-m write)"), line)
        return line.removeprefix("[bridge] answer with: ").split(' "<answer>"')[0]

    def test_ask_back_answer_keeps_the_runs_grants_and_restrictions_and_adds_none(self):
        session = ADAPTERS["claude"].parse(_fakebin.fixture("claude")).session
        spaced, opts, flags = self.granted()
        cmd = self.answer_with(*opts)
        self.assertEqual(cmd, shlex.join(["ask-agent", "claude", *flags, "--session", session]))
        self.assertIn(f"-d '{spaced.resolve()}'", cmd, "a dir with a space is quoted")
        plain = self.answer_with("--depth", "standard", "-d", str(self.work))
        self.assertEqual(plain, f"ask-agent claude -d {shlex.quote(str(self.work.resolve()))} --depth standard "
                         f"--session {session}", "no mode, root, deny, model or board switch the run did not have")
        thread = self.answer_with("--no-board", "-m", "write", "--conv", "th", "-d", str(self.work))
        self.assertTrue(thread.endswith(" -m write --depth deep --no-board --conv th"), thread)
        # the thread ran deep: an answer without this run's standard would resume it deep (resolve_depth)
        lighter = self.answer_with("--no-board", "--depth", "standard", "--conv", "th", "-d", str(self.work))
        self.assertTrue(lighter.endswith(" --depth standard --no-board --conv th"), lighter)

    @per_family
    def test_the_answers_citations_are_checked_against_the_files(self, name, agent, x):
        (self.work / "src").mkdir(exist_ok=True)
        (self.work / "src" / "retry.py").write_text("a = 1\nb = 2\nc = 3\n")
        p = self.ask(name, "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_RESULT="The bug is at src/retry.py:99.")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("[bridge] citations: 1 checked, 1 do not resolve (UNVERIFIED): src/retry.py:99 — OUT OF RANGE "
                      "(file has 3 lines)", p.stderr)
        p = self.ask(name, "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_RESULT="The bug is at src/retry.py:2.")
        self.assertIn("[bridge] citations: 1 checked, all resolve", p.stderr)
        for repo in ("one", "two"):
            (self.work / repo).mkdir(exist_ok=True)
            (self.work / repo / "same.py").write_text("a = 1\n")
        self.ask(name, "--no-board", "-d", str(self.work), PROMPT, FAKEBIN_RESULT="same.py:1 and src/retry.py:2.")
        row = self.last_row()
        self.assertEqual((row["citations_ok"], row["citations_ambiguous"], row["citations_total"]), (1, 1, 2))

    @per_family
    def test_list_probes_the_binary_and_its_version(self, name, agent, x):
        row = self.list_row(name)
        self.assertIn(str(self.bindir / agent.binary), row)
        version = re.search(r"\d+\.\d+[\w.\-]*", _fakebin.VERSIONS[agent.binary]).group(0)   # what the probe extracts
        self.assertIn(version, row)
        self.assertIn("unknown version", self.list_row(name, FAKEBIN_VERSION="none"))


if __name__ == "__main__":
    unittest.main()
