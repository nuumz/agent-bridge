"""Antigravity (`agy`) adapter tests: stream-json parsing (including dict/string errors, non-SUCCESS without error,
incomplete streams, tool counts), `--print=<prompt>` flag form and strict fakebin rejection of `-p --`, per-session
`--settings` hard rails (read-only write_file(*) deny, git/bridge command denies, board MCP allow, no --add-dir in
write mode), `bridge-watch` error rendering, and exit-6 dirty-checkout guard."""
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

ROOT = Path(__file__).resolve().parents[1]
BIN, FAKEBIN = ROOT / "bin", ROOT / "tests" / "fakebin"
sys.path.insert(0, str(BIN))
from bridgelib import core  # noqa: E402
from bridgelib.adapters import ADAPTERS, Antigravity  # noqa: E402

FIXTURE = FAKEBIN / "fixtures" / "agy.jsonl"


def stream(*events: dict) -> str:
    return "\n".join(json.dumps(e) for e in events)


def opts(**kw) -> argparse.Namespace:
    base = dict(mode="ask", board=False, deny=[], model="", add_dir=[], worktree=None, session="", cont=False,
                dir="/work")
    return argparse.Namespace(**{**base, **kw})


def load_watch():
    loader = importlib.machinery.SourceFileLoader("bridge_watch_mod", str(BIN / "bridge-watch"))
    spec = importlib.util.spec_from_loader("bridge_watch_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def parse_settings(argv: list[str]) -> dict:
    return json.loads(argv[argv.index("--settings") + 1])


class AgyParse(unittest.TestCase):
    def test_fixture_answer_session_usage_and_metrics(self):
        p = Antigravity().parse(FIXTURE.read_text())
        self.assertFalse(p.is_error)
        self.assertTrue(p.result.startswith("The retry loop in src/retry.py:12"))
        self.assertEqual(p.session, "3bb24a98-cd98-49e1-9a73-0b159db9c17d")
        self.assertEqual((p.tok_in, p.tok_out), (9931, 145))
        self.assertEqual(p.metrics, {"tool_calls": 0, "tool_failures": 0, "duration_s": 2.2, "turns": 1})
        self.assertIn("status=SUCCESS", p.extra)
        self.assertIn("thinking=141", p.extra)

    def test_error_string_and_dict_and_quota_detection(self):
        raw_str = stream(
            {"event": "init", "conversation_id": "c1"},
            {"event": "result", "result": {"conversation_id": "c1", "status": "ERROR", "response": "",
                                           "error": "RESOURCE_EXHAUSTED: quota exceeded for this model"}},
        )
        p = Antigravity().parse(raw_str)
        self.assertTrue(p.is_error)
        self.assertEqual(p.result, "RESOURCE_EXHAUSTED: quota exceeded for this model")
        self.assertTrue(core.quota_hit(p.result))
        self.assertTrue(core.quota_hit("API returned out of quota"))

        raw_dict = stream(
            {"event": "init", "conversation_id": "c2"},
            {"event": "result", "result": {
                "conversation_id": "c2", "status": "ERROR", "response": "Partial text.",
                "error": {"code": 429, "message": "RESOURCE_EXHAUSTED: try later"},
            }},
        )
        pd = Antigravity().parse(raw_dict)
        self.assertTrue(pd.is_error)
        self.assertTrue(pd.result.startswith("RESOURCE_EXHAUSTED: try later"))
        self.assertIn("Partial text.", pd.result)
        self.assertNotIn("{'code':", pd.result, "dict error must not be formatted with Python repr")
        self.assertTrue(core.quota_hit(pd.result))

        raw_dict_no_msg = stream(
            {"event": "result", "result": {"conversation_id": "c3", "status": "ERROR", "response": "",
                                           "error": {"code": 500, "detail": "internal"}}},
        )
        pd2 = Antigravity().parse(raw_dict_no_msg)
        self.assertTrue(pd2.is_error)
        self.assertEqual(json.loads(pd2.result), {"code": 500, "detail": "internal"})

    def test_non_success_without_error_field_is_flagged_first(self):
        for status in ("FAILED", "CANCELED", "INTERRUPTED", ""):
            raw = stream(
                {"event": "init", "conversation_id": "c1"},
                {"event": "result", "result": {"conversation_id": "c1", "status": status, "response": "Partial."}},
            )
            p = Antigravity().parse(raw)
            self.assertTrue(p.is_error, status)
            self.assertTrue(p.result.startswith(f"Antigravity run failed (status={status or '?'})"), p.result)
            self.assertIn("Partial.", p.result)

    def test_incomplete_stream_empty_and_plain_text(self):
        raw = stream(
            {"event": "init", "conversation_id": "c-part"},
            {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "Halfway..."}},
        )
        p = Antigravity().parse(raw)
        self.assertTrue(p.is_error)
        self.assertEqual(p.session, "c-part")
        self.assertIn("incomplete", p.result.lower())
        self.assertIn("Halfway...", p.result)

        self.assertTrue(Antigravity().parse("").is_error)
        empty_ok = Antigravity().parse(stream({"event": "result", "result": {"status": "SUCCESS", "response": ""}}))
        self.assertTrue(empty_ok.is_error)
        plain = Antigravity().parse("plain text output")
        self.assertFalse(plain.is_error)
        self.assertEqual(plain.result, "plain text output")

    def test_tool_steps_counted_without_double_counting_active(self):
        raw = stream(
            {"event": "init", "conversation_id": "c-tools"},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "read_file"}},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "read_file",
                                                     "tool_info": {"name": "read_file", "output": "ok"}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "write_file"}},
            {"event": "step_update", "step_update": {"step_type": "tool", "state": "ERROR", "tool_name": "write_file",
                                                     "tool_info": {"name": "write_file",
                                                                   "error": {"type": "TOOL_ERROR", "message": "denied"}}}},
            {"event": "result", "result": {"conversation_id": "c-tools", "status": "SUCCESS", "response": "Done.",
                                           "usage": {"input_tokens": 10, "output_tokens": 2}}},
        )
        p = Antigravity().parse(raw)
        self.assertFalse(p.is_error)
        self.assertEqual(p.metrics["tool_calls"], 2)
        self.assertEqual(p.metrics["tool_failures"], 1)
        self.assertIn("tool_failures=1", p.extra)

    def test_an_auto_denied_action_is_named_not_reported_as_an_empty_answer(self):
        # shape seen live (agy 1.5.22, headless): SUCCESS, no response, the denial in denied_actions
        denied = {"event": "result", "result": {"conversation_id": "c-d", "status": "SUCCESS", "response": "",
                                                "denied_actions": [{"action": "read_file(/elsewhere/secret.txt)"}]}}
        p = Antigravity().parse(stream(denied))
        self.assertTrue(p.is_error)
        self.assertIn("read_file(/elsewhere/secret.txt)", p.result)
        self.assertEqual(p.metrics["denied_actions"], 1)
        denied["result"]["response"] = "Partial answer."
        p = Antigravity().parse(stream(denied))
        self.assertFalse(p.is_error)                                    # an answer that names what it could not do
        self.assertIn("Partial answer.", p.result)
        self.assertIn("denied by the run's rails", p.result)


class AgyArgv(unittest.TestCase):
    def test_print_equals_form_handles_leading_dash_and_resume(self):
        agy = ADAPTERS["agy"]
        self.assertTrue(agy.supports_deny)
        self.assertFalse(agy.supports_worktree)
        argv = agy.argv(opts(), "--leading-dash")
        self.assertEqual(argv[-1], "--print=--leading-dash")
        self.assertNotIn("-p", argv)
        self.assertNotIn("--", argv)
        resumed = agy.argv(opts(session="abc"), "q")
        self.assertEqual(resumed[-3:], ["--resume", "abc", "--print=q"])
        latest = agy.argv(opts(cont=True), "q")
        self.assertEqual(latest[-2:], ["--continue", "--print=q"])
        self.assertEqual(agy.resume_argv(opts(), "abc", "-x")[-3:], ["--resume", "abc", "--print=-x"])

    def test_settings_rails_per_mode_board_and_deny(self):
        agy = ADAPTERS["agy"]
        ask = agy.argv(opts(deny=["command(curl)"]), "q")
        self.assertNotIn("--mode", ask)
        s_ask = parse_settings(ask)
        self.assertEqual(s_ask["agentMode"], "")
        self.assertEqual(s_ask["toolPermission"], "request-review")
        self.assertIs(s_ask["allowNonWorkspaceAccess"], False)
        self.assertIn("write_file(*)", s_ask["permissions"]["deny"])
        self.assertIn("mcp(*)", s_ask["permissions"]["deny"])
        self.assertIn("read_url(*)", s_ask["permissions"]["deny"])
        self.assertIn("execute_url(*)", s_ask["permissions"]["deny"])
        self.assertIn("command(curl)", s_ask["permissions"]["deny"])
        self.assertNotIn("allow", s_ask["permissions"])

        plan = agy.argv(opts(mode="plan"), "q")
        self.assertEqual(plan[plan.index("--mode") + 1], "plan")
        s_plan = parse_settings(plan)
        self.assertEqual(s_plan["agentMode"], "plan")
        self.assertIn("write_file(*)", s_plan["permissions"]["deny"])

        board = agy.argv(opts(mode="ask", board=True), "q")
        s_board = parse_settings(board)
        self.assertEqual(s_board["permissions"]["allow"], ["mcp(bridge/*)"])
        self.assertNotIn("mcp(*)", s_board["permissions"]["deny"])
        self.assertIn("write_file(*)", s_board["permissions"]["deny"])

        write = agy.argv(opts(mode="write"), "q")
        self.assertEqual(write[write.index("--mode") + 1], "accept-edits")
        s_write = parse_settings(write)
        self.assertEqual(s_write["toolPermission"], "proceed-in-sandbox")
        self.assertIs(s_write["allowNonWorkspaceAccess"], False)
        self.assertNotIn("write_file(*)", s_write["permissions"]["deny"])
        for cmd in core.GIT_DENY + core.GIT_DISCARD + core.BRIDGE_CMDS:
            self.assertIn(f"command({cmd})", s_write["permissions"]["deny"])

        owned = agy.argv(opts(mode="write", discard_ok=True), "q")
        s_owned = parse_settings(owned)
        for cmd in core.GIT_DENY + core.GIT_OPTION_FORMS + core.BRIDGE_CMDS:
            self.assertIn(f"command({cmd})", s_owned["permissions"]["deny"])
        self.assertNotIn("command(git restore)", s_owned["permissions"]["deny"])

    def test_add_dir_in_read_only_dropped_in_write(self):
        agy = ADAPTERS["agy"]
        ask = agy.argv(opts(mode="ask", add_dir=["/home/me/specs"]), "q")
        self.assertIn("--add-dir", ask)
        self.assertIn("/home/me/specs", ask)
        write = agy.argv(opts(mode="write", add_dir=["/home/me/specs"]), "q")
        self.assertNotIn("--add-dir", write)
        self.assertNotIn("/home/me/specs", " ".join(write))

    def test_preambles_name_rails_and_caller_checkout(self):
        agy = ADAPTERS["agy"]
        ro = agy.preamble(opts())
        self.assertIn("file writes", ro)
        self.assertIn("file:line", ro)
        rw = agy.preamble(opts(mode="write"))
        self.assertIn("git commit/push/tag", rw)
        self.assertIn("caller's checkout", rw)
        self.assertNotIn("caller's checkout", agy.preamble(opts(mode="write", discard_ok=True)))


class AgyFakebinValidation(unittest.TestCase):
    def run_stub(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(FAKEBIN / "agy"), *args], capture_output=True, text=True, timeout=15)

    def test_rejects_broken_dash_p_double_dash_and_missing_prompt(self):
        bad = self.run_stub("--output-format", "stream-json", "--sandbox", "-p", "--", "hello")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("unexpected argument", bad.stderr)

        missing = self.run_stub("--output-format", "stream-json", "--sandbox", "--print")
        self.assertNotEqual(missing.returncode, 0)

        bare = self.run_stub("--output-format", "stream-json", "--sandbox", "hello")
        self.assertNotEqual(bare.returncode, 0)
        self.assertIn("unexpected argument", bare.stderr)

        bad_json = self.run_stub("--output-format", "stream-json", "--sandbox", "--settings", "{bad", "--print=hi")
        self.assertNotEqual(bad_json.returncode, 0)
        self.assertIn("invalid --settings", bad_json.stderr)

        ok = self.run_stub("--output-format", "stream-json", "--sandbox", "--settings", "{}", "--print=--leading-dash")
        self.assertEqual(ok.returncode, 0, ok.stderr)


class AgyWatchRender(unittest.TestCase):
    def test_render_maps_failed_result_to_error_and_renders_tools(self):
        watch = load_watch()
        self.assertEqual(watch.render("agy", {"event": "init", "conversation_id": "c1"}), ("init", "conv=c1"))
        self.assertEqual(watch.render("agy", {"event": "result", "result": {"status": "SUCCESS", "usage": {"input_tokens": 5, "output_tokens": 2}}}),
                         ("done", "status=SUCCESS in=5 out=2"))
        kind, msg = watch.render("agy", {"event": "result", "result": {"status": "FAILED"}})
        self.assertEqual(kind, "error")
        self.assertIn("status=FAILED", msg)
        kind2, msg2 = watch.render("agy", {"event": "result", "result": {"status": "ERROR", "error": {"message": "boom"}}})
        self.assertEqual(kind2, "error")
        self.assertIn("boom", msg2)
        self.assertEqual(watch.render("agy", {"event": "step_update", "step_update": {
            "step_type": "tool", "state": "ACTIVE", "tool_name": "read_file", "tool_info": {"parameters": {"Path": "a.py"}}
        }})[0], "tool")
        self.assertTrue(watch.render("agy", {"event": "step_update", "step_update": {
            "step_type": "tool", "state": "ERROR", "tool_name": "write_file",
            "tool_info": {"error": {"message": "Permission denied"}}
        }})[1].startswith("ERROR "))


def git(cwd: str, *args: str) -> None:
    subprocess.run(["git", "-C", cwd, "-c", "user.email=t@t", "-c", "user.name=t", *args], check=True,
                   capture_output=True, text=True)


class AgyWriteGuard(unittest.TestCase):
    """Dirty-checkout exit-6 guard in caller's checkout, while clean checkouts and bridge-owned branches proceed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.repo = root / "home", root / "repo"
        self.home.mkdir()
        self.repo.mkdir()
        self.bindir = root / "fakebin"
        shutil.copytree(FAKEBIN, self.bindir, ignore=shutil.ignore_patterns("__pycache__"))
        (self.bindir / "agy").chmod(0o755)
        self.log = root / "calls.jsonl"
        git(str(self.repo), "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("1")
        git(str(self.repo), "add", "a.txt")
        git(str(self.repo), "commit", "-q", "-m", "a")

    def tearDown(self):
        self.tmp.cleanup()

    def ask(self, *args: str) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("AGENT_BRIDGE_", "FAKEBIN_", "ANTIGRAVITY_HOME"))}
        env.update({"PATH": f"{self.bindir}{os.pathsep}{env.get('PATH', '')}", "HOME": str(self.home),
                    "USER": "tester", "FAKEBIN_LOG": str(self.log)})
        return subprocess.run([sys.executable, str(BIN / "ask-agent"), "agy", "-m", "write", "-d", str(self.repo),
                               *args, "q"], capture_output=True, text=True, env=env, timeout=60)

    def test_dirty_checkout_refused_clean_and_bridge_branch_allowed(self):
        clean = self.ask("--dry-run", "--add-dir", str(self.home))
        self.assertEqual(clean.returncode, 0, clean.stderr)
        argv = json.loads(clean.stdout)["argv"]
        self.assertIn("accept-edits", argv)
        self.assertNotIn("--add-dir", argv, "an extra root is writable under accept-edits")
        (self.repo / "a.txt").write_text("2")
        dry = self.ask("--dry-run")
        self.assertEqual(dry.returncode, 6, dry.stderr)
        self.assertIn("agy -m write refused", dry.stderr)
        self.assertIn("a.txt", dry.stderr)
        self.assertIn("git worktree add", dry.stderr)
        real = self.ask()
        self.assertEqual(real.returncode, 6, real.stderr)
        self.assertFalse(self.log.exists(), "nothing was spawned")
        read_only = subprocess.run([sys.executable, str(BIN / "ask-agent"), "agy", "--dry-run", "-d", str(self.repo),
                                    "q"], capture_output=True, text=True, timeout=60,
                                   env={k: v for k, v in os.environ.items()
                                        if not k.startswith(("AGENT_BRIDGE_", "ANTIGRAVITY_HOME"))}
                                   | {"PATH": f"{self.bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                                      "HOME": str(self.home), "USER": "tester"})
        self.assertEqual(read_only.returncode, 0, read_only.stderr)
        git(str(self.repo), "checkout", "-q", "-b", "bridge/x")
        owned = self.ask("--dry-run")
        self.assertEqual(owned.returncode, 0, owned.stderr)
        self.assertNotIn("caller's checkout", json.loads(owned.stdout)["argv"][-1])


class AgyEnvIsolation(unittest.TestCase):
    def test_peer_env_strips_antigravity_session_vars_and_keeps_home(self):
        from unittest import mock

        parent_vars = {
            "ANTIGRAVITY_CSRF_TOKEN": "secret-csrf-token",
            "ANTIGRAVITY_LS_ADDRESS": "localhost:60022",
            "ANTIGRAVITY_CONVERSATION_ID": "conv-123",
            "ANTIGRAVITY_TRAJECTORY_ID": "traj-456",
            "ANTIGRAVITY_SOURCE_METADATA": '{"tool":{}}',
            "ANTIGRAVITY_AGENT": "1",
            "ANTIGRAVITY_HOME": "/custom/agy-home",
            "ANTIGRAVITY_APP_DATA_DIR": "/custom/agy-data",
        }
        with mock.patch.dict(os.environ, parent_vars, clear=False):
            child_env = core.peer_env()
        for dropped in (
            "ANTIGRAVITY_CSRF_TOKEN",
            "ANTIGRAVITY_LS_ADDRESS",
            "ANTIGRAVITY_CONVERSATION_ID",
            "ANTIGRAVITY_TRAJECTORY_ID",
            "ANTIGRAVITY_SOURCE_METADATA",
            "ANTIGRAVITY_AGENT",
        ):
            self.assertNotIn(dropped, child_env, f"{dropped} leaked into bridged peer env")
        self.assertEqual(child_env.get("ANTIGRAVITY_HOME"), "/custom/agy-home")
        self.assertEqual(child_env.get("ANTIGRAVITY_APP_DATA_DIR"), "/custom/agy-data")


if __name__ == "__main__":
    unittest.main()
