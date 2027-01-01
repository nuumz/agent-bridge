"""One adapter per peer CLI: common options → that tool's flags, and its output → Parsed."""
from __future__ import annotations

import argparse
import atexit
import fcntl
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .core import (AGY_READ_ONLY_CMDS, AGY_READ_ONLY_DENY_CMDS, BOARD_TOOLS, CURSOR_PULL, STATE, BRIDGE_CMDS,
                   CLAUDE_READ_ONLY_BASH, CLAUDE_WORKTREE_BASH,
                   CLAUDE_WRITE_BASH, DISABLED, GIT_DENY, GIT_DISCARD, GIT_OPTION_FORMS, HOME, ROOT, TASK_VAR,
                   A2A_HOST_VAR, A2A_NODE_VAR, A2A_TO_VAR,
                   dirty_paths, find_bin, last_json, sum_keys)

class Parsed:
    def __init__(self, result: str, session: str | None = None, tok_in: Any = "?", tok_out: Any = "?",
                 is_error: bool = False, extra: str = "", metrics: dict[str, int | float] | None = None):
        self.result, self.session, self.tok_in, self.tok_out, self.is_error, self.extra = (
            result, session, tok_in, tok_out, is_error, extra)
        self.metrics = metrics if metrics is not None else {}
        self.citations: list[dict] = []          # set by the runner: the answer's file:line citations, as scored
        self.final_before_exit = False
        self.failure = ""        # the error the stream reported, kept when `result` holds text written before it


# the board MCP server a run can carry on its own command line (Copilot, Codex, a dispatched read-only Claude task);
# bridge-sync registers it for the rest
BOARD_SERVER = "bridge"
BOARD_BIN = ROOT / "bin" / "bridge-board"
# the built-in tools of a dispatched read-only Claude task: what CLAUDE_READ_ONLY_BASH and the read-only preamble use
CLAUDE_TASK_TOOLS = ("Read", "Grep", "Glob", "Bash")


EFFORTS = ("low", "medium", "high", "xhigh", "max")      # `--effort` and a role's `effort:` (the Claude CLI's levels)


class Adapter:
    name = ""
    binary = ""
    skip_bin_substr: tuple[str, ...] = ()
    supports_worktree = False
    supports_deny = False
    # which of ask-agent's `--effort`, `--max-budget` and `--schema` the peer's CLI has a flag for: asked of a peer
    # without one, the run is refused (exit 2) rather than started without it
    run_options: frozenset[str] = frozenset()
    recovery = False         # narration-only detection + auto --resume (Cursor)
    salvage = False          # a run cut at -t resumes to continue, then answers without tools (runner.resume_cut_run)
    rules_mirror = ""         # where bridge-sync mirrors ~/.claude/CLAUDE.md for this peer
    remote = False            # the run leaves the machine: no board tools, no local paths or messages in its prompt
    env_keep: tuple[str, ...] = ()   # private variables (core.PRIVATE_ENV_VARS) this peer alone may see

    def run_env(self) -> dict[str, str]:
        """Variables this run alone gets, added after the private ones are dropped (A2A: its node's token)."""
        return {}

    def resolve(self) -> str | None:
        return find_bin(self.binary, self.skip_bin_substr)

    def auth_hint(self) -> str:
        return ""

    def argv(self, o: argparse.Namespace, prompt: str) -> list[str]:
        raise NotImplementedError

    def resume_argv(self, o: argparse.Namespace, session: str, prompt: str) -> list[str]:
        raise NotImplementedError

    def answer_argv(self, o: argparse.Namespace, session: str, prompt: str) -> list[str]:
        """Resume under a tool-free profile, for adapters that support timeout salvage."""
        raise NotImplementedError

    def parse(self, raw: str) -> Parsed:
        raise NotImplementedError

    def prepare(self, o: argparse.Namespace, dry: bool) -> list[str]:
        """Make the machine-wide rules reachable for this run; returns notes for the [bridge] line."""
        return []

    def read_usage(self, parsed: Parsed, log: Path) -> None:
        """Fold a usage file the run wrote beside its log into `parsed` (Copilot's --usage-output-file)."""

    def preamble(self, o: argparse.Namespace) -> str:
        """Text prepended to the prompt when a rules file cannot be injected (e.g. fresh worktree)."""
        return ""

    # the bridge's own preambles: a CLI that titles an unnamed session after the prompt's first line would show one of
    # these for every bridged run (Copilot: `(Bridge workspace bootstrap`, Claude and Codex:
    # `(Headless read-only run…`), and `bridge-plan learn --replay` takes a run's roots from the task after them.
    # Cursor's are up to three one-line paragraphs, one of which names the mirrored rule files
    PREAMBLE_RE = re.compile(r"^(?:\((?:Bridge workspace bootstrap|Headless (?:write|read-only) run)\b.*?\)\n\n"
                             r"|(?:Read-only run: do not|Before anything else, read and follow|Cursor on the board:)"
                             r"[^\n]*\n\n)+", re.S)

    @classmethod
    def session_name(cls, o: argparse.Namespace, prompt: str) -> str:
        """`bridge · <conv>: <the task's first line>`, at most 80 chars — the name a new session is given."""
        from . import ledger
        task = ledger.strip_wrappers(cls.PREAMBLE_RE.sub("", prompt, count=1))
        first = next((line.strip() for line in task.splitlines() if line.strip()), "")
        label = ": ".join(p for p in (getattr(o, "conv", ""), first) if p) or "task"
        return f"bridge · {label}"[:80]

    def finish(self, o: argparse.Namespace) -> None:
        """Undo anything prepare() set up for the run; idempotent, also runs on timeout/signal via atexit."""


class Claude(Adapter):
    name, binary = "claude", "claude"
    supports_worktree = True
    supports_deny = True
    run_options = frozenset({"effort", "max_budget", "schema"})
    rules_mirror = "~/.claude/CLAUDE.md (source of truth)"

    def _base(self, o: argparse.Namespace) -> list[str]:
        base_git_deny = GIT_DENY + GIT_OPTION_FORMS
        deny = ([f"Bash({c}:*)" for c in base_git_deny]
                + [f"Bash(rtk {c}:*)" for c in base_git_deny]
                + [f"Bash({c}:*)" for c in BRIDGE_CMDS]
                + list(o.deny))
        # the caller's checkout: their uncommitted work stays (discard_ok is set by ask-agent for -w / bridge/<name>)
        protect = o.mode == "write" and not getattr(o, "discard_ok", False)
        if protect:
            extra_discard = [c for c in GIT_DISCARD if c not in base_git_deny]
            deny += [f"Bash({c}:*)" for c in extra_discard] + [f"Bash(rtk {c}:*)" for c in extra_discard]
        if o.board:
            # plan mode blocks every MCP tool (verified 2026-09-12): read-only runs use default mode + explicit edit denies
            mode = {"ask": "default", "plan": "default", "write": "acceptEdits"}[o.mode]
            if o.mode != "write":
                deny += ["Edit", "Write", "MultiEdit", "NotebookEdit"]
        else:
            mode = {"ask": "plan", "plan": "plan", "write": "acceptEdits"}[o.mode]
        # stream-json (+ --verbose, which print mode requires for it): one line per turn while the run is alive, so
        # `bridge-watch` can show what the peer is doing; the final `result` line carries the same fields as the
        # plain json format, so parse() is unchanged (user request 2026-09-26: see each agent while it works)
        a = ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode", mode,
             "--disallowed-tools", ",".join(deny)]
        allowed = [BOARD_TOOLS] if o.board else []
        allow_fetch = bool(getattr(o, "allow_fetch", False) and o.mode != "write")
        if allow_fetch:
            allowed += ["WebSearch", "WebFetch"]
        # write mode also pre-approves the build/test runners: headless claude denies any non-allowlisted Bash and a
        # denied `mvn test` turns an implement run into 30 turns of guessing (measured 2026-09-26)
        allowed += [f"Bash({c}:*)" for c in (CLAUDE_WRITE_BASH if o.mode == "write" else CLAUDE_READ_ONLY_BASH)]
        if o.mode == "write" and not protect:
            allowed += [f"Bash({c}:*)" for c in CLAUDE_WORKTREE_BASH]
        if allowed:
            a += ["--allowed-tools", ",".join(allowed)]
        if o.model:
            a += ["--model", o.model]
        # measured on 2.1.340, 2026-12-11. --max-budget-usd counts this run's own spend, not what the session it
        # resumes cost before, and is checked after a turn: the run that passes it ends `is_error` with `errors` and no
        # `result`. With --json-schema the reply is the JSON object alone (`structured_output`), no prose around it
        if getattr(o, "effort", ""):
            a += ["--effort", o.effort]
        if getattr(o, "max_budget", None):
            a += ["--max-budget-usd", f"{o.max_budget:g}"]
        if getattr(o, "schema", ""):
            a += ["--json-schema", o.schema]
        for d in o.add_dir:
            a += ["--add-dir", d]
        if o.worktree is not None:
            a += ["--worktree"] + ([o.worktree] if o.worktree != "auto" else [])
        if getattr(o, "text", False):
            # every tool, the user's settings (CLAUDE.md, hooks, plugins), MCP servers and skills off: a 2-3k token
            # system prompt instead of ~33k cache-written per call (measured on 2.1.326, 2026-11-22)
            a += ["--tools", "", "--setting-sources", "project", "--strict-mcp-config", "--disable-slash-commands",
                  "--no-session-persistence"]
        elif o.mode != "write" and (getattr(o, "scoped", False)
                                    or (o.board and os.environ.get(TASK_VAR, "").isdigit())):
            # a dispatched read-only task (a board or A2A request) or an explicit `--scoped` read-only run: the read
            # tools and (when board is on) the board, as for Copilot and Codex — not the user's other MCP servers (mail,
            # drive), skills or slash commands. First turn 35.4k → 18.2k tokens, and the board tools load without a
            # ToolSearch turn (measured on a PONG, 2026-12-08). The user's settings stay: their hooks guard what a run
            # may do. On a dispatched task the text is another agent's (a board peer, an A2A client), so pre-approved
            # `cat` / `head` / `rg` are confined to the workspace and --add-dir (measured on 2.1.340, 2026-12-10:
            # `cat <outside>` printed the file without it; the Read tool was already refused). A check of the paths a
            # command names, not a sandbox; a CLI before 2.1.257 ignores the key
            tools = list(CLAUDE_TASK_TOOLS) + (["WebSearch", "WebFetch"] if allow_fetch else [])
            a += ["--tools", ",".join(tools), "--strict-mcp-config", "--disable-slash-commands",
                  "--settings", json.dumps({"permissions": {"blockReadsOutsideWorkingDirectories": True}})]
            if o.board:
                board = {"command": str(BOARD_BIN), "args": ["serve"], "env": {"AGENT_BRIDGE_AGENT": self.name}}
                a += ["--mcp-config", json.dumps({"mcpServers": {BOARD_SERVER: board}})]
        return a

    # --fork-session: a resumed run gets a session id of its own, so a peer never writes into the session it resumes
    # (with `-c` in the caller's own directory that is the caller's session). Conv stores the forked id, so a thread
    # keeps resuming its latest id as before.
    def argv(self, o, prompt):
        a = self._base(o)
        if o.session:
            a += ["--resume", o.session, "--fork-session"]
        elif o.cont:
            a += ["--continue", "--fork-session"]
        else:
            a += ["--name", self.session_name(o, prompt)]
        return a + ["--", prompt]

    def resume_argv(self, o, session, prompt):
        return self._base(o) + ["--resume", session, "--fork-session", "--", prompt]

    def preamble(self, o):
        if getattr(o, "text", False):
            return ""                       # no tools: the Bash rules below would only cost tokens
        if o.mode == "write":
            return ("(Headless write run: file edits are auto-approved; git commit/push/tag are denied and a denied command "
                    "cannot be approved, so use ONE simple command per Bash call — no `for` loops, no `VAR=…;` prefixes, "
                    "no `&&` chains. Pre-approved: the read-only set (rg, git log/show/diff, cat/sed -n, find, ls) plus build/"
                    "test runners (mvn, gradle, bun, bunx, npm test/run, npx, tsc, pytest, python -m pytest, ruff, go, cargo, make) "
                    "and git add. Touch only the files the task names; leave everything uncommitted — the caller "
                    "commits: end with the changed files and a one-line commit message."
                    + ("" if getattr(o, "discard_ok", False) else
                       " This is the caller's checkout: git restore/checkout/switch/stash/reset/clean are denied — "
                       "their uncommitted work stays as it is.") + ")\n\n")
        fetch_note = (
            " WebSearch and WebFetch are enabled for primary external source verification: cite exact URLs and dates, "
            "and never include proprietary repo code, internal paths, or confidential project names in search queries."
            if getattr(o, "allow_fetch", False) and o.mode != "write"
            else ""
        )
        return ("(Headless read-only run: a denied command cannot be approved, so use ONE simple command per Bash call — "
                "no `for` loops, no `VAR=…;` prefixes, no `&&` chains, no python heredocs. Pre-approved: rg, git "
                "log/show/grep/diff/blame, cat/head/tail/sed -n, find, ls, wc, unzip -l/-p, javap, rtk read. Builds (mvn), "
                "scripts (python3) and file writes are not — do not attempt them; say what you could not check instead. "
                "Run git from the working directory, never `git -C` (refused even for a read): another repo's status "
                "or diff cannot be read from here — do not try other forms; name the repo you could not inspect, and on "
                f"a board turn that needs it reply `blocked`.{fetch_note})\n\n")

    def parse(self, raw):
        events: list[dict[str, Any]] = []
        stripped = raw.strip()
        if stripped:
            try:
                whole = json.loads(stripped)
            except json.JSONDecodeError:
                whole = None
            if isinstance(whole, dict):
                events = [whole]
            else:
                for line in raw.splitlines():
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(ev, dict):
                        events.append(ev)
        if not events:
            return Parsed(raw)
        res = next((e for e in reversed(events) if e.get("type") == "result"), None)
        if res is None:
            res = next((e for e in reversed(events)
                        if any(k in e for k in ("result", "structured_output", "errors", "is_error"))), None)
        sid = ((res.get("session_id") if res else None)
               or next((e.get("session_id") for e in reversed(events) if e.get("session_id")), None))
        n_tools = tool_calls(raw)
        if res is None:
            chunks = [b.get("text", "") for e in events if e.get("type") == "assistant"
                      for b in (e.get("message") or {}).get("content") or []
                      if isinstance(b, dict) and b.get("type") == "text"]
            partial = "\n\n".join(c.strip() for c in chunks if isinstance(c, str) and c.strip())
            msg = "Claude stream incomplete: no result event." + ("\n\n" + partial if partial else "")
            return Parsed(msg, sid, "?", "?", True,
                          f"cost=? turns=? cache_write=? tools={n_tools}",
                          {"tool_calls": n_tools})
        u = res.get("usage") or {}
        result = res.get("result", raw)
        if isinstance(res.get("structured_output"), dict):       # --json-schema: the object the CLI validated
            result = json.dumps(res["structured_output"], ensure_ascii=False)
        elif "result" not in res and isinstance(res.get("errors"), list) and res["errors"]:
            result = "; ".join(str(e) for e in res["errors"])    # a run stopped by its budget cap: the CLI's reason
        # turns × the context each turn re-sends, and what the run newly pulled into context (cache_write), drive cost;
        # tool calls (the `tool_use` blocks of the assistant events) say how much the run actually did
        return Parsed(str(result), sid, u.get("input_tokens", "?"),
                      u.get("output_tokens", "?"), bool(res.get("is_error")),
                      f"cost={res.get('total_cost_usd', '?')} turns={res.get('num_turns', '?')} "
                      f"cache_write={u.get('cache_creation_input_tokens', '?')} tools={n_tools}",
                      {"tool_calls": n_tools})


def tool_calls(raw: str) -> int:
    """Number of tool_use blocks in a stream-json transcript (0 for a plain JSON result)."""
    n = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{") or '"tool_use"' not in line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "assistant":
            content = (ev.get("message") or {}).get("content") or []
            n += sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_use")
    return n


class Cursor(Adapter):
    DEFAULT_MODEL = "auto"          # cursor-agent --list-models: "auto - Auto (default)"; -M overrides per run
    name, binary = "cursor", "cursor-agent"
    supports_worktree = True
    recovery = True
    rules_mirror = "~/.cursor/rules/10-user-preferences.mdc"

    def auth_hint(self):
        try:
            cfg = json.loads((HOME / ".cursor/cli-config.json").read_text())
            email = (cfg.get("authInfo") or {}).get("email")
            model = (cfg.get("model") or {}).get("modelId", "default")
            deny = (cfg.get("permissions") or {}).get("deny") or []
            return f"login={email or 'NONE'} model={self.DEFAULT_MODEL} (app pick: {model}) deny={','.join(deny) or 'NONE'}"
        except Exception:  # noqa: BLE001
            return "no ~/.cursor/cli-config.json"

    # cursor-agent reads <repo>/.cursor/rules/*.mdc and AGENTS.md but NOT ~/.cursor/rules (verified 2026-09-12),
    # so the machine-wide mirror is linked into the workspace before each run and kept out of git via info/exclude.
    RULE_FILES = ("00-agent-bridge.mdc", "10-user-preferences.mdc")

    # Decision 2026-09-12: Cursor runs in its DEFAULT agent mode (not --mode ask) on the latest Grok. Headless default
    # mode creates files without --force (--force only gates shell), and only the GLOBAL ~/.cursor/cli-config.json deny
    # list is honoured (a project .cursor/cli.json is ignored) — verified on the real CLI. So a read-only run holds a
    # temporary deny set there: flock + pid refcount in cursor-deny.json, restored byte-identical when the last live
    # holder leaves; a `-m write` run refuses to start while the deny is held (its edits would be silently blocked).
    #
    # Decision 2026-10-13: do NOT deny Shell(*). That blocked git log/diff/blame and burned 50–140 tool calls
    # per ask run. Allowlist cannot override Shell(*) (verified 2026-09-12). Keep Write(**) + denials for the known
    # Write bypass (printf > file) and common filesystem mutators. Residual: unrestricted shell can still write via
    # python/node/redirection — ask preamble tells the peer to use read-only shell only.
    # a write run (`--force`: everything but the global deny) holds these instead: history stays the user's, and in
    # the caller's checkout (not discard_ok) their uncommitted work stays
    WRITE_ENTRIES = tuple(f"Shell({c}{s})" for c in GIT_DENY + GIT_OPTION_FORMS for s in ("", " *"))
    # …and ask and plan runs hold them too: commit/push/tag are the lead's in every peer run (user ruling 2026-11-16)
    DENY_ENTRIES = WRITE_ENTRIES + (
        "Write(**)",
        "Shell(printf)", "Shell(printf *)",
        "Shell(tee)", "Shell(tee *)",
        "Shell(cp)", "Shell(cp *)",
        "Shell(mv)", "Shell(mv *)",
        "Shell(rm)", "Shell(rm *)",
        "Shell(rmdir)", "Shell(rmdir *)",
        "Shell(touch)", "Shell(touch *)",
        "Shell(mkdir)", "Shell(mkdir *)",
        "Shell(chmod)", "Shell(chmod *)",
        "Shell(chown)", "Shell(chown *)",
        "Shell(ln)", "Shell(ln *)",
        "Shell(install)", "Shell(install *)",
        "Shell(dd)", "Shell(dd *)",
        "Shell(truncate)", "Shell(truncate *)",
    )
    DISCARD_ENTRIES = tuple(f"Shell({c}{s})" for c in GIT_DISCARD for s in ("", " *"))
    DENY_STATE = STATE / "cursor-deny.json"
    DENY_LOCK = STATE / "cursor-deny.lock"
    CLI_CONFIG = HOME / ".cursor" / "cli-config.json"
    _LEGACY_SHELL_STAR = "Shell(*)"
    _held = False

    @staticmethod
    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def _deny_state(self, fn: Callable[[dict], Any]) -> Any:
        """Run fn(state) under the lock; sweeps dead holders first and restores the config if they were the last."""
        self.DENY_LOCK.parent.mkdir(parents=True, exist_ok=True)
        with open(self.DENY_LOCK, "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            state = {"pids": [], "added": False, "orig": ""}
            if self.DENY_STATE.is_file():
                try:
                    state.update(json.loads(self.DENY_STATE.read_text()))
                except json.JSONDecodeError:
                    pass
            state["pids"] = [q for q in state["pids"] if self._alive(q)]
            state["ask"] = [q for q in state.get("ask", []) if q in state["pids"]]
            if not state["pids"] and state["added"]:          # holders died without cleanup — put the user's file back
                self._deny_restore(state)
            result = fn(state)
            self.DENY_STATE.write_text(json.dumps(state))
            return result

    def _deny_acquire(self, entries: tuple[str, ...] | None = None, what: str = "") -> str:
        """Hold `entries` (default: the ask-mode set) in the global deny until the last holder leaves. Holds overlap:
        each run adds what its set still lacks, the union is dropped when the last pid is gone."""
        entries = entries or self.DENY_ENTRIES
        what = what or "`Write(**)` + write-capable Shell denials"

        def fn(state):
            existed = self.CLI_CONFIG.is_file()
            text = self.CLI_CONFIG.read_text() if existed else "{}"
            cfg = json.loads(text or "{}")
            deny = cfg.setdefault("permissions", {}).setdefault("deny", [])
            # Drop leftover Shell(*) from pre-2026-10-13 holds so read-only shell works; do not put it back on restore.
            if not state["pids"] and self._LEGACY_SHELL_STAR in deny:
                deny[:] = [e for e in deny if e != self._LEGACY_SHELL_STAR]
                text = json.dumps(cfg, indent=2) + "\n"
                self.CLI_CONFIG.write_text(text)
            missing = [e for e in entries if e not in deny]
            if missing:                                         # never rewrite a file that already denies these
                # cursor-agent rewrites this file itself; once it did between two holds, the byte-identical restore
                # would put the first holder's snapshot back over that edit — drop only our entries then
                edited = state["added"] and text != state["written"]
                deny.extend(missing)
                written = json.dumps(cfg, indent=2) + "\n"
                # a machine where cursor-agent is on PATH but ~/.cursor does not exist yet (a fresh install, a CI
                # runner): the hold creates the file and the last holder out removes it again (orig=None)
                self.CLI_CONFIG.parent.mkdir(parents=True, exist_ok=True)
                self.CLI_CONFIG.write_text(written)
                state.update(added=True, orig=state["orig"] if state["added"] else (text if existed else None),
                             written="" if edited else written, entries=state.get("entries", []) + missing)
            if os.getpid() not in state["pids"]:
                state["pids"].append(os.getpid())
            if "Write(**)" in entries and os.getpid() not in state.setdefault("ask", []):
                state["ask"].append(os.getpid())            # the holders a write run must not start under
            return f"cursor: {what} held (Shell(*) not denied — git (not -C/-c)/rg/cat ok; holders: {state['pids']})"
        note = self._deny_state(fn)
        if not self._held:
            self._held = True
            atexit.register(self.finish, None)
        return note

    def _deny_holders(self) -> list[int]:
        """Pids holding the ask-mode set — the one that would block a write run's edits; a write hold is not one."""
        return self._deny_state(lambda state: list(state["ask"]))

    def finish(self, o):
        if not self._held:
            return
        self._held = False

        def fn(state):
            state["pids"] = [q for q in state["pids"] if q != os.getpid()]
            state["ask"] = [q for q in state.get("ask", []) if q != os.getpid()]
            if not state["pids"] and state["added"]:
                self._deny_restore(state)
        self._deny_state(fn)

    def _deny_restore(self, state: dict) -> None:
        """Last holder out: byte-identical restore when nobody else touched the file since we wrote it; otherwise
        (cursor-agent rewrites cli-config.json itself — model choice, auth refresh) drop only the entries we added."""
        current = self.CLI_CONFIG.read_text() if self.CLI_CONFIG.is_file() else ""
        if current == state.get("written", ""):
            if state.get("orig") is None:                   # the file is the hold's own: nothing to put back
                self.CLI_CONFIG.unlink(missing_ok=True)
            else:
                self.CLI_CONFIG.write_text(state["orig"])
        else:
            try:
                cfg = json.loads(current or "{}")
                deny = (cfg.get("permissions") or {}).get("deny") or []
                keep = [e for e in deny if e not in state.get("entries", [])]
                if keep != deny:
                    cfg["permissions"]["deny"] = keep
                    self.CLI_CONFIG.write_text(json.dumps(cfg, indent=2) + "\n")
            except json.JSONDecodeError:
                pass                                            # unreadable: leave the user's file alone
        state.update(added=False, orig="", written="", entries=[])

    def prepare(self, o, dry):
        notes = []
        if o.mode == "ask" and not dry:
            notes.append(self._deny_acquire())
        elif o.mode == "plan" and not dry:     # no Write(**): `--mode plan` keeps files read-only; writes may start
            notes.append(self._deny_acquire(self.WRITE_ENTRIES, "git commit/push/tag"))
        elif o.mode == "write":
            holders = [q for q in self._deny_holders() if q != os.getpid()]
            if holders:
                print(f"ask-agent: cursor -m write refused — read-only agent-mode run(s) {holders} hold the global "
                      f"Write(**) deny (+ write-capable Shell denials), which would silently block this run. "
                      f"Retry when they finish.",
                      file=sys.stderr)
                raise SystemExit(6)
            if not dry:
                protect = not getattr(o, "discard_ok", False)
                notes.append(self._deny_acquire(self.WRITE_ENTRIES + (self.DISCARD_ENTRIES if protect else ()),
                                                "git commit/push/tag" + (" + restore/checkout/switch/stash/reset/clean "
                                                                         "(the caller's checkout)" if protect else "")))
        top = subprocess.run(["git", "-C", o.dir, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        root = Path(top.stdout.strip()) if top.returncode == 0 else Path(o.dir)
        rules = root / ".cursor" / "rules"
        for name in self.RULE_FILES:
            src, dst = HOME / ".cursor" / "rules" / name, rules / name
            if not src.is_file():
                continue
            if dst.is_symlink() and dst.resolve() == src.resolve():
                continue
            if dst.exists() or dst.is_symlink():
                notes.append(f"rules: {dst} exists (not the bridge link) — left alone")
                continue
            if dry:
                notes.append(f"would link {dst} -> {src}")
                continue
            rules.mkdir(parents=True, exist_ok=True)
            dst.symlink_to(src)
            notes.append(f"linked {dst.relative_to(root)}")
        # `--git-path` resolves the real gitdir, so a linked worktree (.git is a file there) gets the right exclude
        gp = subprocess.run(["git", "-C", str(root), "rev-parse", "--git-path", "info/exclude"], capture_output=True, text=True)
        exclude = (root / gp.stdout.strip()).resolve() if gp.returncode == 0 and gp.stdout.strip() else root / ".git" / "info" / "exclude"
        if top.returncode == 0 and not dry:
            lines = exclude.read_text().splitlines() if exclude.is_file() else []
            want = [f".cursor/rules/{n}" for n in self.RULE_FILES if f".cursor/rules/{n}" not in lines]
            if want:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                with open(exclude, "a") as f:
                    f.write("# agent-bridge rule links (local only)\n" + "\n".join(want) + "\n")
                notes.append("git info/exclude updated")
        return notes

    def preamble(self, o):
        bits = []
        if o.mode == "ask":
            bits.append(
                "Read-only run: do not create or modify files. Shell is for read-only commands only "
                "(git log/show/diff/status/blame/grep, rg, cat, head, tail, sed -n, find, ls, wc, unzip -l|-p). "
                "Write tool is denied. Put the answer in the reply body with file:line evidence.\n\n"
            )
        if o.worktree is not None:
            bits.append(
                "Before anything else, read and follow ~/.agent-bridge/state/mirror/agent-bridge.md and "
                "~/.agent-bridge/state/mirror/user-rules.md (machine-wide rules; this worktree has no copy).\n\n"
            )
        if o.board and o.conv:          # only a --conv run has a topic to pull from; without one the protocol says [[ASK]]
            bits.append(CURSOR_PULL + "\n\n")
        return "".join(bits)

    def _base(self, o):
        # stream-json: one `assistant` line per turn, so narration and the answer stay separate chunks
        # (the `result` field of the plain json format glues every chunk together with no separator)
        a = ["-p", "--output-format", "stream-json", "--trust", "--workspace", o.dir]
        # ask = default agent mode (no --mode) with Write(**)+write-capable Shell denials — see prepare()
        a += {"ask": [], "plan": ["--mode", "plan"], "write": ["--force"]}[o.mode]
        if o.board:
            a += ["--approve-mcps"]                       # headless cursor-agent loads no MCP server without this
        # always pass a model: without --model cursor-agent takes the app's last pick from cli-config.json (grok-4.6 on
        # 2026-09-26, which ran out of usage) — the bridge starts on `auto` unless -M says otherwise
        a += ["--model", o.model or self.DEFAULT_MODEL]
        for d in o.add_dir:
            a += ["--add-dir", d]
        return a

    def argv(self, o, prompt):
        a = self._base(o)
        if o.worktree is not None:
            a += ["--worktree"] + ([o.worktree] if o.worktree != "auto" else [])
        if o.session:
            a += ["--resume", o.session]
        elif o.cont:
            a += ["--continue"]
        return a + ["--", prompt]

    def resume_argv(self, o, session, prompt):
        return self._base(o) + ["--resume", session, "--", prompt]

    def parse(self, raw):
        obj = last_json(raw)
        if obj is None:
            return Parsed(raw)
        chunks = []
        for line in raw.splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and d.get("type") == "assistant":
                chunks += [c.get("text", "") for c in (d.get("message") or {}).get("content") or [] if c.get("type") == "text"]
        result = "\n\n".join(c.strip() for c in chunks if c.strip()) or str(obj.get("result", raw) or "")
        u = obj.get("usage") or {}
        return Parsed(result, obj.get("session_id"), u.get("inputTokens", "?"), u.get("outputTokens", "?"),
                      bool(obj.get("is_error")))



class Copilot(Adapter):
    """GitHub Copilot CLI (`npm i -g @github/copilot`). The VS Code shim of the same name is skipped:
    it is interactive (offers to install) and would hang a headless run."""
    name, binary = "copilot", "copilot"
    skip_bin_substr = ("github.copilot-chat/copilotCli",)
    supports_deny = True
    # a SIGTERM'd run still writes `result` with its sessionId (exitCode 143, CLI 1.0.125) and the session resumes; 5
    # of 10 runs killed at -t to 2026-12-12 were never resumed, one after 185 tool calls and 130 credits
    salvage = True
    rules_mirror = "~/.copilot/instructions/agent-bridge-user-rules.instructions.md"
    # A deep run (ask-agent --depth, or the playbook's `depth: deep`) names a model and an effort: left on `auto`, the
    # CLI's router rated reviews and root-cause hunts "medium complexity" and ran 58 of 81 on its mid model
    # (2026-10-30..11-13), and `auto` refuses --reasoning-effort. Model ids change monthly — override here, not in code.
    # A new deep session runs Copilot Fusion at its High tier (user 2027-01-01): 5-26% fewer credits than
    # gpt-6.2-sol:high on the same reviews, with the same findings (docs/BENCHMARKS.md). A resumed one keeps the named
    # model: Fusion may switch models there, which re-reads the whole session uncached (28 credits against 2)
    DEEP_VAR, DEEP_DEFAULT, DEEP_NEW = "AGENT_BRIDGE_COPILOT_DEEP", "gpt-6.2-sol:high", "fusion:high"

    @staticmethod
    def model_flags(spec: str) -> list[str]:
        """`model[:level]` as flags; the level is Fusion's tier for `fusion`, else the reasoning effort."""
        model, _, level = spec.partition(":")
        flag = "fusion-tier" if model == "fusion" else "reasoning-effort"
        return [f"--model={model}"] + ([f"--{flag}={level}"] if level else [])

    def auth_hint(self):
        try:
            cfg = json.loads(re.sub(r"^\s*//.*$", "", (HOME / ".copilot/config.json").read_text(), flags=re.M))
            return f"login={(cfg.get('lastLoggedInUser') or {}).get('login', 'NONE')}"
        except Exception:  # noqa: BLE001
            return "no ~/.copilot/config.json"

    def preamble(self, o):
        cwd = Path(o.dir).resolve()
        root = next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), None)
        parents = [cwd]
        while parents[-1] != (root or cwd):
            parents.append(parents[-1].parent)
        instructions = [
            p / name for p in reversed(parents)
            for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".github/copilot-instructions.md")
            if (p / name).is_file()
        ]
        roots = [cwd, *((cwd / Path(d).expanduser()).resolve() for d in o.add_dir), *self._own_instructions(o)]
        outside = " (outside file access — rerun with -d <repo root> or --add-dir to let the CLI read it)"
        # `copilot instruction list` shows the repo-root files already in the context; a re-read only re-pays them.
        loaded = " (already in your context as repository instructions — do not re-read)"
        auto = {root / n for n in ("AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md")} if root else set()
        inventory = "\n".join(
            f"- {p}" + (outside if not any(p.is_relative_to(r) for r in roots) else loaded if p in auto else "")
            for p in instructions
        ) or "- no repo-level instruction file found"
        access = ", ".join(str(r) for r in roots)
        mode = (
            "Read-only: file writes are denied. The shell runs read-only commands only (git log/show/diff/grep/status/"
            "blame, cat, sed -n); one that writes, runs another program or needs approval is denied, builds/tests too. "
            "Run git from the working directory, never `git -C`: the CLI refuses -C even for a read; read other "
            "granted roots with the file tools. If the task requires other shell evidence, report that limit."
            if o.mode != "write" else
            "Write: edit only the task's allowed file set, run its verification command, and report the actual output. "
            "Do not stage, commit, push or tag — the caller commits: end with the changed files and a one-line commit "
            "message. An analysis alone is not an implementation."
        )
        return (
            f"(Bridge workspace bootstrap\nWorking directory: {cwd}\n"
            f"Repository root: {root or '(not a git checkout)'}\n"
            f"File access roots (not a grant beyond CLI permissions): {access}\n"
            f"Existing instruction files (read an unmarked one before work):\n{inventory}\n"
            "Copilot discovers personal instructions and skills itself; also follow applicable path-scoped repo rules. "
            "This inventory is not proof they loaded. Do not create or copy instructions, or build a knowledge graph "
            "just to prepare the workspace unless the task requests it; do not load the graphify skill (no graph is "
            "built for a bridged run).\n"
            f"{mode}\n"
            "Discover paths before reading them; do not guess a workspace layout. A denied tool/path cannot be approved "
            "in this headless run: do not retry it or bypass it. Continue with authorized evidence; if essential evidence "
            "is outside these roots, end with [[ASK]] naming the needed path and why. Batch independent tool calls, reuse "
            "their results, and do not repeat reads, searches, or successful checks unless evidence changed. "
            "Use the task's requested output format, cite file:line for findings, distinguish facts from hypotheses, "
            "and name unverified checks. Do not delegate a task you can finish directly.)\n\n"
        )

    def _base(self, o, *, answer_only=False, resumed=False):
        # JSONL (`--output-format json`, CLI 1.0.88): `assistant.message` events carry the answer, the final `result`
        # event the session id + usage — before 2026-09-26 the bridge used `-s` plain text and Copilot runs had no
        # session to resume and no duration/cost in the run logs
        a = ["--no-ask-user", "--output-format", "json"]
        # no MCP server but the board: the built-in GitHub server and the user's ~/.copilot servers loaded on every run
        # and none was ever called (117 runs to 2026-11-16), a write run's --allow-all-tools would approve all of their
        # tools (a browser driver, web search) unasked; one probe without them reached its first model call in 5.0 s
        # against a 7.1 s median (1.0.112)
        attach_board = o.board and not answer_only
        servers = self._user_mcp_servers(attach_board)
        a += ["--disable-builtin-mcps"] + [f"--disable-mcp-server={n}" for n in servers]
        # Jotjam's unscoped MCP server can read any registered shelf. The bridge's --library retrieval
        # enforces the repository's shelf egress policy without adding its tool schemas to every run.
        if not any(n.lower() == "jotjam" for n in servers):
            a.append("--disable-mcp-server=jotjam")
        if attach_board:
            # the board rides on the run (as for Codex): nothing is written to ~/.copilot; a read-only run asks before
            # any MCP tool, so the server is allowed by name (measured: board_status answered, 2026-11-16)
            board = {"type": "local", "command": str(BOARD_BIN), "args": ["serve"], "tools": ["*"],
                     "env": {"AGENT_BRIDGE_AGENT": self.name, "AGENT_BRIDGE_HOP": "1"}}
            a += ["--additional-mcp-config", json.dumps({"mcpServers": {BOARD_SERVER: board}}),
                  f"--allow-tool={BOARD_SERVER}"]
        if getattr(o, "usage_file", ""):
            a += [f"--usage-output-file={o.usage_file}"]       # tokens and the model that ran: not in the JSONL
        if answer_only:
            # A bare --available-tools leaves the default catalog on. A nonmatching name selects zero tools.
            a += ["--available-tools=__bridge_answer_only__", "--deny-tool=shell", "--deny-tool=read"]
        # No `task` in any mode: its built-in sub-agents ran a read-only review past the caller's -t (119 reads, 2.8M
        # tokens, killed at 540 s with no answer, 2026-12-01), and a write run spends the same way before its first
        # edit; --excluded-tools hides it from the model (measured, 1.0.119)
        a += ["--excluded-tools=task"]
        if o.mode == "write" and not answer_only:
            a += ["--allow-all-tools"]            # …minus history, the caller's checkout, and a second hop
            denied = GIT_DENY + (GIT_OPTION_FORMS if getattr(o, "discard_ok", False) else GIT_DISCARD) + BRIDGE_CMDS
        else:
            # read-only git and reads (user ruling 2026-11-16): no shell deny and no allow rule, so the shell runs what
            # the CLI's own read-only check approves (git log/show/diff/grep -n/status/blame, cat, sed -n) and, with
            # --no-ask-user, refuses whatever it would ask about — git log --output=, git grep -O, rg --pre, find -exec,
            # `git -c`, `git -C`, a redirect (measured on 1.0.112 in a scratch repo, 2026-11-16). An allow rule such as
            # shell(git log) would let `git log --output=<file>` write, so there is none.
            a += ["--deny-tool=write"]
            denied = GIT_DENY + BRIDGE_CMDS
        for c in denied:
            a += [f"--deny-tool=shell({c})", f"--deny-tool=shell({c}:*)"]
        for t in o.deny:
            a += [f"--deny-tool={t}"]
        if o.model:
            a += self.model_flags(o.model) if o.model.startswith("fusion:") else [f"--model={o.model}"]
        elif getattr(o, "depth", "") == "deep":
            new = not (resumed or getattr(o, "session", "") or getattr(o, "cont", False))
            a += self.model_flags(os.environ.get(self.DEEP_VAR) or (self.DEEP_NEW if new else self.DEEP_DEFAULT))
        for d in o.add_dir:
            a += [f"--add-dir={d}"]
        a += [f"--add-dir={d}" for d in self._own_instructions(o)]
        return a

    @staticmethod
    def _own_instructions(o) -> list[Path]:
        """~/.copilot/instructions by its real path — the CLI names its applyTo files by that path, outside every root,
        and refused each read (2026-12-03). Read-only runs only: under --allow-all-tools the shell writes into any added
        dir, and write(<dir>/**) binds the file tools, not the shell (measured on 1.0.119, 2026-12-04)."""
        own = (HOME / ".copilot" / "instructions").resolve()
        return [own] if o.mode != "write" and own.is_dir() else []

    @staticmethod
    def _user_mcp_servers(board: bool) -> list[str]:
        """Configured user servers, excluding the bridge when attached separately as a board."""
        cfg = Path(os.environ.get("COPILOT_HOME") or HOME / ".copilot") / "mcp-config.json"
        try:
            raw = json.loads(cfg.read_text())
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            print(f"[bridge] warning: could not parse {cfg} ({exc}) — user MCP servers stay enabled", file=sys.stderr)
            return []
        if not isinstance(raw, dict) or not isinstance(raw.get("mcpServers", {}), dict):
            print(f"[bridge] warning: {cfg} has invalid mcpServers — user MCP servers stay enabled", file=sys.stderr)
            return []
        servers = raw.get("mcpServers") or {}
        return [n for n in servers if n != BOARD_SERVER or not board]

    def read_usage(self, parsed, log):
        # the file is the session's running total, like ai_credits_session: on a resumed session it is never this
        # run's spend (measured: a resume grew the same file's counts, 2026-11-16)
        try:
            u = json.loads(log.with_suffix(".usage.json").read_text())
        except (OSError, ValueError):
            return
        models = u.get("modelMetrics") if isinstance(u, dict) else None
        if not isinstance(models, dict):
            return
        use = [m.get("usage") or {} for m in models.values() if isinstance(m, dict)]
        for key, field in (("tokens_session_in", "inputTokens"), ("tokens_session_out", "outputTokens")):
            counts = [x[field] for x in use if isinstance(x.get(field), int) and not isinstance(x[field], bool)]
            if counts:                                 # no count is unknown, never a measured zero
                parsed.metrics[key] = sum(counts)
        if isinstance(u.get("currentModel"), str):
            parsed.extra += f" model={parsed.metrics.setdefault('model', u['currentModel'])}"

    def argv(self, o, prompt):
        a = self._base(o)
        if o.session:
            a += [f"--resume={o.session}"]
        elif o.cont:
            a += ["--continue"]
        else:
            a += [f"--name={self.session_name(o, prompt)}"]
        return a + ["-p", prompt]

    def resume_argv(self, o, session, prompt):
        return self._base(o, resumed=True) + [f"--resume={session}", "-p", prompt]

    def answer_argv(self, o, session, prompt):
        return self._base(o, answer_only=True, resumed=True) + [f"--resume={session}", "-p", prompt]

    def parse(self, raw):
        events = []
        for line in raw.splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and d.get("type"):
                events.append(d)
        if not events:                                   # older CLI or `-s` output: plain text
            return Parsed(raw.strip(), is_error=not bool(raw.strip()))
        # Fusion streams its phases as they run, then replays the chosen one with a `commitId` (CLI 1.0.129): the first
        # pass would repeat the answer, or print a draft beside the one that replaced it, and count its tools twice
        def fusion(e: dict) -> dict:
            mark = e["data"].get("fusion") if isinstance(e.get("data"), dict) else None
            return mark if isinstance(mark, dict) else {}
        committed = {fusion(e).get("fusionId") for e in events if fusion(e).get("commitId")}
        events = [e for e in events if not fusion(e) or fusion(e).get("commitId")
                  or fusion(e).get("fusionId") not in committed]
        final = [e for e in events if e.get("type") == "assistant.message"]
        answer = [(e.get("data") or {}).get("content", "") for e in final if (e.get("data") or {}).get("phase", "final_answer") == "final_answer"]
        final_text = "\n\n".join(t.strip() for t in answer if t and t.strip())
        text = final_text or \
            "\n\n".join(t.strip() for t in ((e.get("data") or {}).get("content", "") for e in final) if t and t.strip())
        res = next((e for e in reversed(events) if e.get("type") == "result"), {})
        u = res.get("usage") or {}
        edited = ((u.get("codeChanges") or {}).get("filesModified")) or []
        failures = [e.get("data") or {} for e in events
                    if e.get("type") == "tool.execution_complete" and (e.get("data") or {}).get("success") is False]
        metrics = {
            "tool_calls": sum(e.get("type") == "tool.execution_start" for e in events),
            "tool_failures": len(failures),
            "permission_denials": sum((e.get("error") or {}).get("code") == "denied" for e in failures),
        }
        for source, target in (("premiumRequests", "premium_requests"), ("totalApiDurationMs", "api_duration_ms")):
            if isinstance(u.get(source), (int, float)) and not isinstance(u[source], bool):
                metrics[target] = u[source]
        # AI credits: each `session.usage_checkpoint` carries the session's running total in nano-AIU — cumulative
        # over a resumed session, like Claude's cost_session, so it is kept as the session's figure, never as this
        # run's spend
        totals = [(e.get("data") or {}).get("totalNanoAiu") for e in events
                  if e.get("type") == "session.usage_checkpoint"]
        totals = [n for n in totals if isinstance(n, (int, float)) and not isinstance(n, bool)]
        if totals:
            metrics["ai_credits_session"] = round(max(totals) / 1e9, 6)
        for e in events:                # the model that answered: the usage file names the last one called, a judge
            source = (e.get("data") or {}).get("finalSourceModel") if e["type"] == "session.fusion_completed" else None
            if isinstance(source, str):
                metrics["model"] = source
        if isinstance((u.get("codeChanges") or {}).get("filesModified"), list):
            metrics["files_modified"] = len(edited)
        extra = f"premium={u.get('premiumRequests', '?')} api={u.get('totalApiDurationMs', '?')}ms"
        extra += f" tool_failures={metrics['tool_failures']} permission_denials={metrics['permission_denials']}"
        if edited:
            extra += f" EDITED={','.join(edited)}"
        is_error = not res or res.get("exitCode", 0) not in (0, None) or not text
        # a failed model call ends the stream with `session.error` and no answer, stderr empty (an unavailable model,
        # 2026-12-03): its message is the error, not "no assistant message"
        said = [(e.get("data") or {}).get("message") for e in events if e.get("type") == "session.error"]
        failed_call = next((m for m in reversed(said) if isinstance(m, str) and m.strip()), "")
        if not text and failed_call:
            text = failed_call                  # with or without a terminal result: the stream's own reason
        elif not res:
            text = "Copilot stream incomplete: no terminal result event.\n\n" + text
        # the JSONL stream carries no token counts — premiumRequests is billing units, kept in `extra`, never tok_out
        # a SIGKILL'd run never writes `result`: its session.start still names the session it left
        sid = res.get("sessionId") or next((e["data"]["sessionId"] for e in events if e.get("type") == "session.start"
                                            and isinstance(e.get("data"), dict) and e["data"].get("sessionId")), None)
        parsed = Parsed(text or "(copilot returned no assistant message)", sid, "?", "?", is_error, extra, metrics)
        parsed.failure = "\n".join(m for m in said if isinstance(m, str))      # all: a quota error may not be the last
        # 143: a run stopped by SIGTERM still writes `result`, after an answer it had already given
        # (a Fusion answer not yet committed is a draft: its judge may still replace it)
        if res.get("exitCode") in (None, 0, 143) and not said and any(
                (e.get("data") or {}).get("phase") == "final_answer"
                and (e.get("data") or {}).get("content", "").strip() and (not fusion(e) or fusion(e).get("commitId"))
                for e in final):
            parsed.result = final_text
            parsed.final_before_exit = True
        return parsed


class Codex(Adapter):
    """OpenAI Codex CLI (`npm i -g @openai/codex`), driven as `codex exec --json`: JSONL events on stdout
    (`thread.started` / `item.completed` / `turn.completed` …, from codex-rs `exec/src/exec_events.rs`). It has no
    per-command deny flag: `--sandbox read-only` is the read-only line (no file writes, no network), `--sandbox
    workspace-write` the write line — Codex keeps `.git/` of a writable root read-only inside that sandbox, so a
    commit cannot land from a bridged run; the preamble says so and the hop guard stays. Flags are taken from
    codex-rs `exec/src/cli.rs` (2026-10-24) and are not yet verified against a real CLI (SHARED-RULES §2)."""
    name, binary = "codex", "codex"
    rules_mirror = "~/.codex/AGENTS.md (Codex's global instructions; not written by bridge-sync yet)"

    @staticmethod
    def _home() -> Path:
        return Path(os.environ.get("CODEX_HOME") or (HOME / ".codex"))

    def auth_hint(self):
        try:
            auth = json.loads((self._home() / "auth.json").read_text())
            login = (auth.get("auth_mode") or ("api-key" if auth.get("OPENAI_API_KEY") else
                                               ("chatgpt" if auth.get("tokens") else "unknown")))
        except Exception:  # noqa: BLE001
            login = "NONE (no auth.json)"
        try:
            model = tomllib.loads((self._home() / "config.toml").read_text()).get("model") or "default"
        except Exception:  # noqa: BLE001
            model = "default"
        return f"login={login} model={model}"

    def prepare(self, o, dry):
        # no deny list: git restore/checkout/switch/stash/reset/clean are prompt-only in the workspace-write sandbox,
        # so the caller's uncommitted work has no rail there but this refusal (Cursor's exit-6 pattern); it runs on a
        # dry run too, so `--dry-run` tells the truth about what a run would do
        if o.mode == "write" and not getattr(o, "discard_ok", False):
            dirty = dirty_paths(o.dir)
            if dirty:
                print(f"ask-agent: codex -m write refused — {len(dirty)} uncommitted path{'s' if len(dirty) > 1 else ''}"
                      f" in your checkout ({', '.join(dirty[:5])}{', …' if len(dirty) > 5 else ''}) and Codex has no "
                      f"deny list to keep git restore/checkout/switch/stash/reset/clean off them. Commit or stash first, "
                      f"or give it a worktree: git worktree add <dir> && ask-agent codex -m write -d <dir>",
                      file=sys.stderr)
                raise SystemExit(6)
        return []

    def preamble(self, o):
        if o.mode == "write":
            return ("(Headless write run in Codex's workspace-write sandbox: edits inside the workspace are allowed, "
                    "there is no network, and "
                    ".git/ stays read-only — never git commit/push/tag, and do not work around a denied path. Touch only "
                    "the files the task names; run the task's verification command and report its actual output; leave "
                    "everything uncommitted — the caller commits: end with the changed files and a one-line commit "
                    "message."
                    + ("" if getattr(o, "discard_ok", False) else
                       " This is the caller's checkout: do not git restore/checkout/switch/stash/reset/clean — their "
                       "uncommitted work stays as it is.") + ")\n\n")
        return ("(Headless read-only run in Codex's read-only sandbox: the file system cannot be written and there is no "
                "network; shell commands that only read (git log/show/diff/blame, rg, cat, head, tail, sed -n, find, ls, "
                "wc) work. Do not try to write or to reach the network — say what you could not check instead. Put the "
                "answer in the reply body with file:line evidence.)\n\n")

    def _base(self, o):
        # every exec-level flag goes before a `resume` subcommand: `--json` and `--model` are global in clap terms,
        # `--sandbox` / `--cd` / `-c` are not, so this order is the one that works for both forms
        a = ["exec", "--json", "--skip-git-repo-check", "--cd", o.dir,
             "--sandbox", "workspace-write" if o.mode == "write" else "read-only"]
        if o.model:
            a += ["--model", o.model]
        # no --add-dir: under workspace-write an extra root is a *writable* root (bridge-work's "may read" spec dir
        # would become editable), and the read-only sandbox reads the whole disk without a grant
        if o.board:
            # the board MCP rides on the run as `-c` overrides (values parse as TOML), so nothing is written to
            # ~/.codex/config.toml; identity is still resolved by the server from the run's pid, never from this env —
            # and should that lookup miss (no `ps`), the hop marker makes the fallback `codex@hop`, not the primary
            a += ["-c", f"mcp_servers.{BOARD_SERVER}.command={json.dumps(str(BOARD_BIN))}",
                  "-c", f'mcp_servers.{BOARD_SERVER}.args=["serve"]',
                  "-c", f'mcp_servers.{BOARD_SERVER}.env={{AGENT_BRIDGE_AGENT="{self.name}", AGENT_BRIDGE_HOP="1"}}']
        return a

    def argv(self, o, prompt):
        a = self._base(o)
        if o.session:
            a += ["resume", o.session]
        elif o.cont:
            a += ["resume", "--last"]
        return a + ["--", prompt]

    def resume_argv(self, o, session, prompt):
        return self._base(o) + ["resume", session, "--", prompt]

    def parse(self, raw):
        events = []
        for line in raw.splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and d.get("type"):
                events.append(d)
        if not events:                                   # not the JSONL we asked for: keep the text, call it an error only when empty
            return Parsed(raw.strip(), is_error=not bool(raw.strip()))
        thread = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), None)
        items = [e.get("item") or {} for e in events if e.get("type") == "item.completed"]
        text = "\n\n".join(t.strip() for t in (i.get("text", "") for i in items if i.get("type") == "agent_message")
                           if t and t.strip())
        done = [e for e in events if e.get("type") == "turn.completed"]
        errors = [e.get("message", "") for e in events if e.get("type") == "error"] + \
                 [(e.get("error") or {}).get("message", "") for e in events if e.get("type") == "turn.failed"]
        u = (done[-1].get("usage") or {}) if done else {}
        calls = [i for i in items if i.get("type") in ("command_execution", "mcp_tool_call")]
        failures = [i for i in calls if i.get("status") in ("failed", "declined") or i.get("exit_code") not in (None, 0)]
        edited = sorted({c.get("path") for i in items if i.get("type") == "file_change" and i.get("status") != "failed"
                         for c in i.get("changes") or [] if c.get("path")})
        metrics = {"tool_calls": len(calls), "tool_failures": len(failures),
                   "permission_denials": sum(i.get("status") == "declined" for i in calls), "files_modified": len(edited)}
        extra = (f"cached={u.get('cached_input_tokens', '?')} reasoning={u.get('reasoning_output_tokens', '?')} "
                 f"tool_failures={len(failures)}")
        if edited:
            extra += f" EDITED={','.join(edited)}"
        if errors:                                       # the peer's own words first: the [bridge] error line quotes them
            text = "\n".join(m for m in errors if m) + ("\n\n" + text if text else "")
        elif not done:
            text = "Codex stream incomplete: no turn.completed event.\n\n" + text
        is_error = bool(errors) or not done or not text
        return Parsed(text or "(codex returned no agent message)", thread, u.get("input_tokens", "?"),
                      u.get("output_tokens", "?"), is_error, extra, metrics)


class A2A(Adapter):
    """A remote agent that speaks A2A (Agent2Agent over JSON-RPC/HTTP), reached through `bridge-a2a send`: one
    message/send, then tasks/get until a terminal state, as JSON Lines. The bridge sends text, a mode and a shape —
    never a credential, a path grant or a command — so the remote's own rails are the rails (SECURITY.md). URL from
    AGENT_BRIDGE_A2A_URL, token from AGENT_BRIDGE_A2A_TOKEN (environment only, never argv); docs/PROTOCOL.md §10.4."""
    name, binary = "a2a", "bridge-a2a"
    rules_mirror = "none — the remote agent keeps its own rules"
    URL_VAR, TOKEN_VAR, CARD_KEY_VAR = "AGENT_BRIDGE_A2A_URL", "AGENT_BRIDGE_A2A_TOKEN", "AGENT_BRIDGE_A2A_CARD_KEY"
    remote = True
    env_keep = (TOKEN_VAR, CARD_KEY_VAR)

    def run_env(self):
        """A dispatched run to a configured node gets that node's token as AGENT_BRIDGE_A2A_TOKEN — the one token this
        run needs; every AGENT_BRIDGE_A2A_TOKEN_<NODE> is dropped from every peer's environment, this one's included."""
        node = self.node()
        if not node or node == "env":
            return {}
        # this node's token (environment override, else the Keychain), or "" — which overrides a generic token kept
        # by env_keep, so another remote's never goes
        from . import vault
        return {self.TOKEN_VAR: vault.token(node) or ""}

    def node(self) -> str:
        """The remote this run talks to: the one dispatch chose (AGENT_BRIDGE_A2A_NODE), else — for a person's
        `ask-agent a2a` with no AGENT_BRIDGE_A2A_URL — the only configured remote, if there is exactly one."""
        node = os.environ.get(A2A_NODE_VAR, "")
        if node or os.environ.get(self.URL_VAR):
            return node
        from . import a2a
        remotes = list(a2a.load_remotes())
        return remotes[0] if len(remotes) == 1 else ""

    def resolve(self):
        own = ROOT / "bin" / self.binary
        return find_bin(self.binary) or (str(own) if own.is_file() else None)

    def auth_hint(self):
        url = os.environ.get(self.URL_VAR)
        return f"url={url or f'NONE (set {self.URL_VAR})'} token={'set' if os.environ.get(self.TOKEN_VAR) else 'NONE'}"

    def _base(self, o):
        node = self.node()
        # a configured remote: `--remote` makes bridge-a2a read its URL from remotes.json; the token is run_env's
        target = ["--remote", node] if node and node != "env" else ["--url", os.environ.get(self.URL_VAR, "")]
        a = ["send", *target, "--mode", o.mode,
             "--timeout", str(max(int(getattr(o, "timeout", 900)) - 5, 5))]   # the client gives up before the kill
        if os.environ.get(A2A_TO_VAR):
            a += ["--to", os.environ[A2A_TO_VAR]]          # the remote family dispatch chose for this task's kind
        if os.environ.get(A2A_HOST_VAR) == "owner":
            a += ["--shape", "unified diff"]               # an owner-host task: the diff is applied here
        if os.environ.get(TASK_VAR, "").isdigit():
            a.append("--admission")              # dispatched: a busy remote refuses and the task re-queues here
        if o.model:
            a += ["--model", o.model]
        elif getattr(o, "depth", "") == "deep" and os.environ.get(A2A_TO_VAR) == "copilot":
            a += ["--model", os.environ.get(Copilot.DEEP_VAR) or Copilot.DEEP_DEFAULT]
        return a                                 # no --add-dir: a local path grant means nothing to the remote (SECURITY.md)

    def argv(self, o, prompt):
        a = self._base(o)
        if o.session:
            a += ["--context", o.session]
        elif o.cont:
            a += ["--context", "last"]
        return a + ["--", prompt]

    def resume_argv(self, o, session, prompt):
        return self._base(o) + ["--context", session, "--", prompt]

    def parse(self, raw):
        events = []
        for line in raw.splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and d.get("type"):
                events.append(d)
        res = next((e for e in reversed(events) if e.get("type") == "result"), None)
        if res is None:
            err = next((e.get("message", "") for e in reversed(events) if e.get("type") == "error"), "")
            return Parsed(err or "A2A stream incomplete: no result event.", is_error=True)
        state, text = res.get("state", "?"), res.get("text") or ""
        meta = res.get("metadata") if isinstance(res.get("metadata"), dict) else {}
        u = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
        tok_in = u["input_tokens"] if u.get("input_tokens") is not None else "?"
        tok_out = u["output_tokens"] if u.get("output_tokens") is not None else "?"
        metrics: dict[str, int | float] = {}
        if isinstance(u.get("tool_calls"), int) and not isinstance(u.get("tool_calls"), bool):
            metrics["tool_calls"] = u["tool_calls"]
        if isinstance(u.get("duration_s"), (int, float)) and not isinstance(u.get("duration_s"), bool):
            metrics["duration_s"] = round(float(u["duration_s"]), 2)
        extra = f"task={res.get('task_id', '?')} state={state} agent={res.get('agent', '?')}"
        if state != "completed":
            text = f"A2A task {state}" + (f": {text}" if text else "")
        return Parsed(text or "(the remote agent returned no text)", res.get("context_id"), tok_in, tok_out,
                      state != "completed" or not res.get("text"), extra, metrics)


class Antigravity(Adapter):
    """Google Antigravity CLI (`agy`), driven as `agy --output-format stream-json --sandbox --settings <json>
    --print=<prompt>`: JSONL events on stdout (`init` / `step_update` / `result`). Per-session `--settings` enforces
    hard rails (verified live on agy 1.5.22): `allowNonWorkspaceAccess: false`, `permissions.deny` blocks
    `write_file(*)` in read-only modes, `read_url(*)` / `execute_url(*)`, `GIT_DENY` + `GIT_OPTION_FORMS` +
    `BRIDGE_CMDS` in every mode, and `GIT_DISCARD` in the caller's checkout; `mcp(*)` is denied unless `o.board`,
    which adds `mcp(bridge/*)` to `permissions.allow` (the server itself is registered by `bridge-sync` via
    `agy mcp add bridge ...`). Read-only runs use `toolPermission: request-review` (default mode for `ask`, `--mode
    plan` for `plan`); write runs use `--mode accept-edits` with `toolPermission: proceed-in-sandbox`, omit
    `--add-dir` (extra roots become writable), and still refuse a dirty checkout the bridge does not own (exit 6)
    because sandboxed scripts can bypass command-prefix denies."""
    name, binary = "agy", "agy"
    supports_deny = True
    run_options = frozenset({"effort", "schema"})
    DEEP_VAR, DEEP_DEFAULT = "AGENT_BRIDGE_AGY_DEEP", "gemini-4-neon-high"
    _TIERED_EFFORT_RE = re.compile(r"-(?:none|low|medium|high|xhigh|max)$", re.I)
    rules_mirror = "~/.gemini/GEMINI.md (Antigravity global instructions; not written by bridge-sync yet)"

    @staticmethod
    def _home() -> Path:
        return Path(os.environ.get("ANTIGRAVITY_HOME") or (HOME / ".gemini" / "antigravity-cli"))

    def auth_hint(self):
        home = self._home()
        try:
            if (home / "installation_id").is_file() or (home / "settings.json").is_file():
                return "login=configured"
        except OSError:
            return "login=unknown"
        return "login=NONE (run: agy)"

    def prepare(self, o, dry):
        if o.mode == "write" and not getattr(o, "discard_ok", False):
            dirty = dirty_paths(o.dir)
            if dirty:
                print(f"ask-agent: agy -m write refused — {len(dirty)} uncommitted path{'s' if len(dirty) > 1 else ''}"
                      f" in your checkout ({', '.join(dirty[:5])}{', …' if len(dirty) > 5 else ''}) and Antigravity's "
                      f"sandboxed shell allows scripts that can bypass command-prefix denies. Commit or stash first, "
                      f"or give it a worktree: git worktree add <dir> && ask-agent agy -m write -d <dir>",
                      file=sys.stderr)
                raise SystemExit(6)
        return []

    def preamble(self, o):
        if o.mode == "write":
            return ("(Headless write run in Antigravity's accept-edits + sandbox mode: edits inside the workspace are "
                    "allowed and terminal commands run in the sandbox without network; git commit/push/tag and bridge "
                    "commands are denied — never work around a denied command or path. Touch only the files the task "
                    "names; run the task's verification command and report its actual output; leave everything "
                    "uncommitted — the caller commits: end with the changed files and a one-line commit message."
                    + ("" if getattr(o, "discard_ok", False) else
                       " This is the caller's checkout: git restore/checkout/switch/stash/reset/clean are denied — "
                       "their uncommitted work stays as it is.") + ")\n\n")
        if getattr(o, "allow_fetch", False):
            return ("(Headless read-only run in Antigravity — research & synthesis mode: `search_web`, "
                    "`read_url_content`, safe read-only search commands (`rg`, `find`, `git grep`), and `read_file` "
                    "are allowed; file writes and unapproved shell commands remain denied. Execute thorough research: "
                    "search multiple angles with `search_web`, read primary docs/specs via `read_url_content` rather "
                    "than relying on search snippets alone, and inspect workspace files only when the prompt involves "
                    "local code. Structure your response clearly: 1) Executive Summary (direct answer first), "
                    "2) Verified Evidence & Findings (cite source URLs with version/date, and file:line evidence where "
                    "local files apply), 3) Synthesis / Comparison & Trade-offs, 4) Open Gaps / Unverified.)\n\n")
        if o.mode == "plan" or getattr(o, "research_summary", False):
            return ("(Headless read-only run in Antigravity — deep search & synthesis mode with file writes, web "
                    "access, and unapproved shell commands denied: search systematically with `rg` / `git grep` / "
                    "`find` and `read_file` (do not fish through unrelated workspace files when the question is "
                    "conceptual); do not try to write, read outside granted roots, or reach the network — say what "
                    "you could not check instead. Deliver a structured synthesis in the reply body: 1) Executive "
                    "Summary, 2) Key Findings with exact file:line evidence, 3) Architecture / Trade-offs, "
                    "4) Open Gaps / Not Proven.)\n\n")
        return ("(Headless read-only run in Antigravity with file writes, web access, and unapproved shell commands "
                "denied: use `rg` / `read_file` on workspace files only when the prompt asks about local files "
                "(answer self-contained or connectivity prompts directly without reading unrelated files); do not try "
                "to write, read outside granted roots, or reach the network — say what you could not check instead. "
                "Put the answer in the reply body with file:line evidence where code is cited.)\n\n")

    def _settings(self, o) -> dict[str, Any]:
        base_git_deny = list(GIT_DENY) + list(GIT_OPTION_FORMS)
        deny_cmds = base_git_deny + [f"rtk {c}" for c in base_git_deny] + list(BRIDGE_CMDS)
        if o.mode == "write" and not getattr(o, "discard_ok", False):
            for c in GIT_DISCARD:
                if c not in deny_cmds:
                    deny_cmds.append(c)
                rc = f"rtk {c}"
                if rc not in deny_cmds:
                    deny_cmds.append(rc)
        if o.mode != "write":
            deny_cmds += [c for c in AGY_READ_ONLY_DENY_CMDS if c not in deny_cmds]
        deny = (["write_file(*)"] if o.mode != "write" else [])
        deny += [f"command({c})" for c in deny_cmds]
        allow_fetch = bool(getattr(o, "allow_fetch", False) and o.mode != "write")
        if not allow_fetch:
            deny.append("read_url(*)")
        deny.append("execute_url(*)")
        if not o.board:
            deny.append("mcp(*)")
        deny += list(o.deny)
        allow: list[str] = []
        if o.board:
            allow.append(f"mcp({BOARD_SERVER}/*)")
        if allow_fetch:
            allow.append("read_url(*)")
        if o.mode != "write" and not getattr(o, "scoped", False):
            allow += [f"command({c})" for c in AGY_READ_ONLY_CMDS]
        perms: dict[str, list[str]] = {"deny": deny}
        if allow:
            perms["allow"] = allow
        return {
            "agentMode": {"ask": "", "plan": "plan", "write": "accept-edits"}[o.mode],
            "toolPermission": "proceed-in-sandbox" if o.mode == "write" else "request-review",
            "allowNonWorkspaceAccess": False,
            "permissions": perms,
        }

    def _base(self, o):
        a = ["--output-format", "stream-json", "--sandbox"]
        if o.mode == "write":
            a += ["--mode", "accept-edits"]
        elif o.mode == "plan":
            a += ["--mode", "plan"]
        a += ["--settings", json.dumps(self._settings(o), separators=(",", ":"))]
        model = o.model or ((os.environ.get(self.DEEP_VAR) or self.DEEP_DEFAULT)
                            if getattr(o, "depth", "") == "deep" else "")
        if model:
            a += ["--model", model]
        effort = getattr(o, "effort", "")
        # agy 1.5.32 rejects --effort when --model already encodes a tier suffix (e.g. gemini-4-neon-high)
        if effort and not self._TIERED_EFFORT_RE.search(model):
            a += ["--effort", effort]
        schema = getattr(o, "schema", "")
        if schema:
            a += ["--json-schema", schema if isinstance(schema, str) else json.dumps(schema)]
        if o.mode != "write":
            # no --add-dir in write mode: --add-dir adds a directory to the workspace, making it writable under
            # accept-edits and mounted read-write in --sandbox; read-only modes hard-deny write_file(*)
            for d in o.add_dir:
                a += ["--add-dir", d]
        return a

    def argv(self, o, prompt):
        a = self._base(o)
        if o.session:
            a += ["--resume", o.session]
        elif o.cont:
            a += ["--continue"]
        return a + [f"--print={prompt}"]

    def resume_argv(self, o, session, prompt):
        return self._base(o) + ["--resume", session, f"--print={prompt}"]

    def parse(self, raw):
        events = []
        for line in raw.splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and d.get("event"):
                events.append(d)
        if not events:
            return Parsed(raw.strip(), is_error=not bool(raw.strip()))
        init_sid = next((e.get("conversation_id") for e in events if e.get("event") == "init"), None)
        deltas = []
        tool_calls = tool_failures = 0
        for e in events:
            if e.get("event") == "step_update":
                su = e.get("step_update") or {}
                if su.get("step_type") == "agent_response" and su.get("text_delta"):
                    deltas.append(str(su["text_delta"]))
                elif su.get("step_type") == "tool" and su.get("state") in ("DONE", "ERROR"):
                    tool_calls += 1
                    ti = su.get("tool_info") or {}
                    if su.get("state") == "ERROR" or ti.get("error"):
                        tool_failures += 1
        res_ev = next((e for e in reversed(events) if e.get("event") == "result"), None)
        if res_ev is None:
            partial = "".join(deltas).strip()
            msg = "Antigravity stream incomplete: no result event." + ("\n\n" + partial if partial else "")
            return Parsed(msg, init_sid, "?", "?", True, "status=incomplete",
                          {"tool_calls": tool_calls, "tool_failures": tool_failures})
        r = res_ev.get("result") or {}
        sid = r.get("conversation_id") or init_sid
        status = r.get("status") or ""
        text = (r.get("response") or "".join(deltas)).strip()
        u = r.get("usage") or {}
        tok_in = u.get("input_tokens", "?")
        tok_out = u.get("output_tokens", "?")
        metrics: dict[str, int | float] = {"tool_calls": tool_calls, "tool_failures": tool_failures}
        if isinstance(r.get("duration_seconds"), (int, float)) and not isinstance(r.get("duration_seconds"), bool):
            metrics["duration_s"] = round(float(r["duration_seconds"]), 2)
        if isinstance(r.get("num_turns"), int) and not isinstance(r.get("num_turns"), bool):
            metrics["turns"] = r["num_turns"]
        extra = (f"status={status or '?'} turns={r.get('num_turns', '?')} "
                 f"cached={u.get('cache_read_tokens', '?')} thinking={u.get('thinking_tokens', '?')} "
                 f"tool_failures={tool_failures}")
        err_raw = r.get("error")
        if isinstance(err_raw, dict):
            err_msg = str(err_raw.get("message") or err_raw.get("error") or json.dumps(err_raw)).strip()
        elif err_raw:
            err_msg = str(err_raw).strip()
        else:
            err_msg = ""
        is_error = (status != "SUCCESS") or bool(err_msg) or not text
        if err_msg:
            text = f"{err_msg}\n\n{text}".strip()
        elif status != "SUCCESS":
            text = f"Antigravity run failed (status={status or '?'})" + (f"\n\n{text}" if text else "")
        # a headless run cannot ask: an action outside the rails is auto-denied and the run still says SUCCESS, often
        # with no answer — name what was denied so the caller knows why, not just that nothing came back
        denied = [str(d.get("action") if isinstance(d, dict) else d) for d in r.get("denied_actions") or []]
        if denied:
            metrics["denied_actions"] = len(denied)
            note = "denied by the run's rails: " + ", ".join(denied[:5]) + (" …" if len(denied) > 5 else "")
            text = f"{text}\n\n[{note}]" if text else f"Antigravity produced no answer — {note}"
        return Parsed(text or "(agy returned no agent message)", sid, tok_in, tok_out, is_error, extra, metrics)


ADAPTERS: dict[str, Adapter] = {a.name: a for a in (Claude(), Cursor(), Copilot(), Codex(), Antigravity(), A2A())}
