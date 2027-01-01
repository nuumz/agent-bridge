"""Agent Client Protocol client — one long-lived peer process spoken to in JSON-RPC 2.0 over stdio, one JSON per line.

Why it exists: `bridge-live` holds a peer process open across turns. Claude does that over stream-json; Copilot's
equivalent is `copilot --acp` (measured on CLI 1.0.117, 2026-11-29): `initialize` → `session/new` | `session/load` →
`session/prompt`, with `session/update` notifications while a turn runs and `session/request_permission` arriving as a
REQUEST the client must answer.

`AcpPeer` turns that into the event shape the live broker already reads from Claude's stream, on one queue:

    {"type": "result", "result": <the turn's text, partial when it failed>, "error": <JSON-RPC error message | None>,
     "is_error": bool, "stop": "end_turn" | "cancelled" | … | None, "usage": {"output_tokens": N | None},
     "session_id": <id>}
    {"type": "permission", "id": <serial for answer_permission | None>, "title": …, "kind": …, "command": …, "options": [{optionId, kind, name}],
     "whole": bool, "answered": "rejected" | "cancelled" | None}
    {"type": "protocol_error", "error": <cause>}          the reader stopped on a message it could not read; the process
                                                          may still run, but nothing more is read from it
    None                                                  the process closed its stdout

Standard library only. Nothing here decides policy beyond one rule that fails closed: with `ask=False` (the default)
every permission request is answered `reject` at once, and `allow_always` is never sent by `answer_permission`.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import threading
from pathlib import Path

PROTOCOL_VERSION = 1
ACP_FAMILIES = ("copilot", "agy")
# a CLI notice Copilot streams as the first chunk of a process's first turn ("Warning: Run /login again to use
# Connectors. …"): not the model's words, so it is kept in the log and left out of the answer
NOISE_PREFIX = "Warning: "
COMMAND_LIMIT = 500


class AcpError(RuntimeError):
    """The peer refused a request, answered out of protocol, or went away before answering."""


class AcpRefused(AcpError):
    """The peer answered a request with a JSON-RPC error — it is alive and said no (a session it cannot load)."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class AcpPeer:
    def __init__(
        self,
        argv: list[str],
        cwd: str,
        env: dict,
        log: Path,
        err: Path,
        events: queue.Queue,
        ask: bool = False,
        *,
        read_roots: list[str | Path] | None = None,
        on_chunk=None,
    ):
        self.events, self.ask, self.cwd = events, ask, cwd
        self._on_chunk = on_chunk
        roots: list[Path] = []
        seen_roots: set[Path] = set()
        for raw_root in (cwd, *(read_roots or ())):
            if not raw_root:
                continue
            rp = Path(os.path.realpath(os.path.expanduser(str(raw_root))))
            if rp not in seen_roots:
                seen_roots.add(rp)
                roots.append(rp)
        self._read_roots = roots
        self.session: str | None = None
        self._enforced_mode: str | None = None
        self.agent_info: dict = {}
        self.agent_capabilities: dict = {}
        self._tool_calls = 0
        self.last_usage: dict[str, int | None] = {
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "tool_calls": 0,
        }
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        Path(err).parent.mkdir(parents=True, exist_ok=True)
        self._err = open(err, "a")
        self.proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._err,
            text=True,
            bufsize=1,
            env=env,
            process_group=0,
        )
        self.pid = self.proc.pid
        self._lock = threading.Lock()  # one writer at a time on stdin
        self._next = 0
        self._waiters: dict[
            int, queue.Queue
        ] = {}  # rpc id → where its response goes (start-up calls)
        self._turn: int | None = None  # rpc id of the session/prompt in flight
        self._chunks: list[str] = []
        self._loading = False  # session/load replays the old turns as updates: dropped
        # open permission requests by a serial this client issues (the peer picks its rpc ids and may reuse one):
        # serial → (rpc id, options)
        self._asked: dict[int, tuple] = {}
        self._serial = 0
        self._cancelling = False  # session/cancel sent, the prompt not answered yet: a new request is answered cancelled
        self._ask_lock = threading.Lock()
        threading.Thread(target=self._pump, args=(log,), daemon=True).start()

    # ------------------------------------------------------------------ wire
    def _write(self, msg: dict) -> None:
        with self._lock:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()

    def _request(self, method: str, params: dict, wait: bool) -> int:
        with self._lock:
            self._next += 1
            rid = self._next
            if wait:
                self._waiters[rid] = queue.Queue()
            self.proc.stdin.write(
                json.dumps(
                    {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
                )
                + "\n"
            )
            self.proc.stdin.flush()
        return rid

    def _call(self, method: str, params: dict, timeout: float) -> dict:
        try:
            rid = self._request(method, params, wait=True)
        except OSError as exc:  # the process is gone: its stdin is a broken pipe
            raise AcpError(f"{method}: {exc}") from None
        try:
            d = self._waiters[rid].get(timeout=timeout)
        except queue.Empty:
            raise AcpError(f"{method}: no answer within {timeout:g}s") from None
        finally:
            self._waiters.pop(rid, None)
        if d is None:
            raise AcpError(f"{method}: the peer exited before answering")
        if "error" in d:
            err_obj = d["error"]
            code = err_obj.get("code") if isinstance(err_obj, dict) else None
            raise AcpRefused(
                f"{method}: {(err_obj.get('message') if isinstance(err_obj, dict) else None) or err_obj}",
                code=code,
            )
        return d.get("result") or {}

    def _pump(self, log: Path) -> None:
        end = None  # EOF; else the event that says why the reader stopped while the process may still run
        try:
            with open(log, "a") as f:
                for line in self.proc.stdout:
                    f.write(line)
                    f.flush()
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(d, dict):
                        self._on(d)
        except Exception as exc:  # noqa: BLE001 — any cause, said: only EOF means the peer exited
            # a shape this client does not read, a line it cannot decode, a broken pipe: nothing more is read, but the
            # process is not known to be gone
            end = {"type": "protocol_error", "error": f"{type(exc).__name__}: {exc}"}
        finally:  # whatever ended the stream, the broker hears it
            for w in list(self._waiters.values()):
                w.put(None)
            self.events.put(end)

    def _on(self, d: dict) -> None:
        method, rid = d.get("method"), d.get("id")
        if method == "session/update":
            u = (d.get("params") or {}).get("update") or {}
            kind = u.get("sessionUpdate")
            if (
                kind == "current_mode_update"
                and self._enforced_mode is not None
                and u.get("currentModeId") != self._enforced_mode
            ):
                raise AcpError(
                    f"session mode drifted to {u.get('currentModeId')!r} "
                    f"(expected {self._enforced_mode!r})"
                )
            if (
                kind == "agent_message_chunk"
                and self._turn is not None
                and not self._loading
            ):
                text = (u.get("content") or {}).get("text") or ""
                if not (not self._chunks and text.startswith(NOISE_PREFIX)):
                    self._chunks.append(text)
                    if text and self._on_chunk is not None:
                        try:
                            self._on_chunk(text)
                        except Exception:  # noqa: BLE001 — callback errors never break the reader
                            pass
            elif (
                kind == "tool_call"
                and self._turn is not None
                and not self._loading
            ):
                self._tool_calls += 1
        elif method == "session/request_permission":
            self._permission(rid, d.get("params") or {})
        elif method is not None:
            if (
                rid is not None
            ):  # fs/terminal calls: capabilities this client never offered
                self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32601, "message": "not supported"},
                    }
                )
        elif rid in self._waiters:
            self._waiters[rid].put(d)
        elif rid is not None and rid == self._turn:
            self._finish(d)

    def _permission(self, rid, params: dict) -> None:
        call = params.get("toolCall")
        call = call if isinstance(call, dict) else {}
        raw = call.get("rawInput")
        # a rawInput that is not an object names no command: the broker refuses it as not a shell command;
        # Copilot sends `command`, Antigravity (`agy acp`) sends `CommandLine`; if both exist and disagree, fail closed
        if isinstance(raw, dict):
            c1, c2 = str(raw.get("command") or ""), str(raw.get("CommandLine") or "")
            command = "" if (c1 and c2 and c1 != c2) else (c1 or c2)
        else:
            command = ""
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        ev = {
            "type": "permission",
            "id": None,  # the serial to pass to answer_permission; None once refused here
            "title": str(call.get("title") or ""),
            "kind": call.get("kind"),
            "command": command[:COMMAND_LIMIT],
            "whole": len(command)
            <= COMMAND_LIMIT,  # False: the caller must not ask about a command it cannot show
            "options": options,
            "answered": None,
        }
        with self._ask_lock:
            if self._cancelling:
                ev["answered"] = "cancelled"
            elif self._turn is not None and self._read_inside(call):
                ev["answered"] = "read"        # a read of its own workspace: what a read-only peer is for
            elif not self.ask or self._turn is None:
                ev["answered"] = "rejected"
            else:
                self._serial += 1
                ev["id"] = self._serial
                self._asked[self._serial] = (rid, options)
        if (
            ev["answered"] == "cancelled"
        ):  # the protocol's answer to a request a pending cancel overtook
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"outcome": {"outcome": "cancelled"}},
                }
            )
        elif ev["answered"] == "read":
            self._reply(rid, options, allow=True)        # allow_once, never allow_always
        elif ev["answered"]:
            # nobody to ask, or the turn is already over: fail closed, and never open to a later answer
            self._reply(rid, options, allow=False)
        self.events.put(ev)

    def _finish(self, d: dict) -> None:
        res, err = d.get("result") or {}, d.get("error")
        usage = res.get("usage") or {}
        text = "".join(self._chunks).strip()
        tool_calls = self._tool_calls
        self._turn, self._chunks, self._tool_calls = None, [], 0
        self.last_usage = {
            "input_tokens": usage.get("inputTokens"),
            "output_tokens": usage.get("outputTokens"),
            "total_tokens": usage.get("totalTokens"),
            "tool_calls": tool_calls,
        }
        with self._ask_lock:
            self._cancelling = False
        for rid in list(
            self._asked
        ):  # a request the turn left open has nobody to answer it now
            self.answer_permission(rid, allow=False)
        self.events.put(
            {
                "type": "result",
                "result": text,  # kept when the turn failed: the broker shows it labelled incomplete
                "error": (
                    (err.get("message") if isinstance(err, dict) else None) or str(err)
                )
                if err
                else None,
                "is_error": bool(err),
                "stop": res.get("stopReason"),
                "usage": {"output_tokens": usage.get("outputTokens")},
                "session_id": self.session,
            }
        )

    # ------------------------------------------------------------------ the broker's calls
    def start(
        self,
        session: str | None = None,
        timeout: float = 60,
        mode: str | None = None,
        model: str | None = None,
        *,
        effort: str | None = None,
        mcp_servers: list[dict] | None = None,
    ) -> str:
        """Handshake, then a new session or — given an id — that session loaded. Returns the session id.
        When `mode` is given (e.g. `default` for `agy acp`), enforces it via `session/set_mode` (fail closed);
        when `model` is given, sets it via `session/set_model` (falling back to `session/set_config_option`)."""
        init_res = self._call(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
            },
            timeout,
        )
        self.agent_info = init_res.get("agentInfo") or {}
        self.agent_capabilities = init_res.get("agentCapabilities") or {}
        mcps = list(mcp_servers or [])
        if session:
            self._loading = True
            try:
                self._call(
                    "session/load",
                    {"sessionId": session, "cwd": self.cwd, "mcpServers": mcps},
                    timeout,
                )
            finally:
                self._loading = False
            self.session = session
        else:
            self.session = self._call(
                "session/new", {"cwd": self.cwd, "mcpServers": mcps}, timeout
            ).get("sessionId")
            if not self.session:
                raise AcpError("session/new: no sessionId in the answer")
        if mode:
            self._call(
                "session/set_mode",
                {"sessionId": self.session, "modeId": mode},
                timeout,
            )
            self._enforced_mode = mode
        if model:
            try:
                self._call(
                    "session/set_model",
                    {"sessionId": self.session, "modelId": model},
                    timeout,
                )
            except AcpRefused as exc:
                if exc.code != -32601:
                    raise
                self._call(
                    "session/set_config_option",
                    {"sessionId": self.session, "configId": "model", "value": model},
                    timeout,
                )
        if effort:
            try:
                self._call(
                    "session/set_config_option",
                    {"sessionId": self.session, "configId": "reasoningEffort", "value": effort},
                    timeout,
                )
            except AcpRefused:
                pass
        return self.session

    def prompt(self, text: str) -> None:
        """One turn; its `result` event arrives on the queue."""
        # the id is set before the request is on the wire: the pump may read the first chunk at once
        with self._lock:
            self._next += 1
            self._chunks, self._tool_calls, self._turn = [], 0, self._next
            self.proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": self._turn,
                        "method": "session/prompt",
                        "params": {
                            "sessionId": self.session,
                            "prompt": [{"type": "text", "text": text}],
                        },
                    }
                )
                + "\n"
            )
            self.proc.stdin.flush()

    def cancel(self) -> None:
        """Ask the peer to end the turn in flight (it answers the prompt with stopReason `cancelled`)."""
        # taken before the notification is on the wire: else the reader may see the cancelled prompt first and answer an
        # open request `reject`; until the prompt is answered, a new request is answered cancelled (_permission)
        with self._ask_lock:
            left, self._asked = list(self._asked.values()), {}
            self._cancelling = self._turn is not None
        self._write(
            {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": self.session},
            }
        )
        # the protocol's answer to a request a cancel overtook
        for rid, _options in left:
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"outcome": {"outcome": "cancelled"}},
                }
            )

    def _read_inside(self, call: dict) -> bool:
        """`call` only reads, and every path it names resolves (symlinks followed) inside the session's workspace.
        agy asks before reading some workspace files (`.git/HEAD`, measured 2026-12-04); refusing those left its first
        turn empty. A read with no path, or any path outside the workspace, is still refused."""
        if call.get("kind") != "read":
            return False
        paths = [loc.get("path") for loc in call.get("locations") or [] if isinstance(loc, dict)]
        raw = call.get("rawInput")
        if isinstance(raw, dict):
            for key in ("Path", "path"):
                if isinstance(raw.get(key), str) and raw.get(key):
                    paths.append(raw[key])
        if not paths or not all(isinstance(x, str) and x for x in paths):
            return False
        try:
            return all(
                any(Path(os.path.realpath(os.path.join(self.cwd, x))).is_relative_to(r) for r in self._read_roots)
                for x in paths
            )
        except (OSError, ValueError):
            return False

    def answer_permission(self, serial, allow: bool) -> bool:
        """Answer one open request by the serial its event carried: allow = this once, never `allow_always`. False when
        the request is not open, or allow was asked and the peer offered no allow-once option (then it is rejected)."""
        with self._ask_lock:
            asked = self._asked.pop(serial, None)
        if asked is None:
            return False
        return self._reply(asked[0], asked[1], allow)

    def _reply(self, rid, options: list[dict], allow: bool) -> bool:
        want = "allow_once" if allow else "reject"
        pick = next(
            (
                o
                for o in options
                if (
                    o.get("kind") == "allow_once"
                    if allow
                    else str(o.get("kind") or "").startswith("reject")
                )
            ),
            None,
        )
        if pick is None and allow:
            pick = next(
                (o for o in options if str(o.get("kind") or "").startswith("reject")),
                None,
            )
        outcome = (
            {"outcome": "selected", "optionId": pick["optionId"]}
            if pick
            else {"outcome": "cancelled"}
        )
        self._write({"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}})
        return bool(pick) and str(pick.get("kind") or "").startswith(want)

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        self._err.close()


def build_acp_launch(family: str, agent, opts) -> tuple[list[str], list[str], str | None, str | None, str | None]:
    """Resolve `(base_argv, read_roots, enforced_mode, model, effort)` for an ACP peer (`copilot` or `agy`)."""
    if family not in ACP_FAMILIES:
        raise AcpError(f"ACP is not supported for family {family!r}")
    binary = agent.resolve()
    if not binary:
        raise AcpError(f"{family}: binary {agent.binary!r} not found on PATH")
    add_dirs = list(getattr(opts, "add_dir", []) or [])
    if family == "agy":
        add_args = [x for d in add_dirs for x in ("--add-dir", d)] if opts.mode != "write" else []
        base_argv = [binary, "acp", "--sandbox", *add_args]
        read_roots = [opts.dir, *(add_dirs if opts.mode != "write" else [])]
        enforced_mode = "default" if opts.mode != "write" else None
        return base_argv, read_roots, enforced_mode, (opts.model or None), None

    from .core import GIT_DISCARD

    raw_model = str(getattr(opts, "model", "") or "").strip()
    model: str | None = None
    effort: str | None = None
    if raw_model:
        if ":" in raw_model:
            m_part, _, e_part = raw_model.partition(":")
            model = m_part or None
            effort = e_part or None
        else:
            model = raw_model
    elif getattr(opts, "depth", "") == "deep":
        m_raw = os.environ.get(agent.DEEP_VAR) or agent.DEEP_DEFAULT
        m_part, _, e_part = m_raw.partition(":")
        model = m_part or None
        effort = e_part or None

    cloned = argparse.Namespace(**vars(opts))
    cloned.model = model or ""
    cloned.add_dir = [] if opts.mode == "write" else add_dirs
    raw_flags = agent._base(cloned)
    flags: list[str] = []
    skip_next = False
    for idx, tok in enumerate(raw_flags):
        if skip_next:
            skip_next = False
            continue
        if tok == "--output-format" and idx + 1 < len(raw_flags) and raw_flags[idx + 1] == "json":
            skip_next = True
            continue
        flags.append(tok)

    if opts.mode != "write" or not getattr(opts, "discard_ok", False):
        flag_set = set(flags)
        for c in GIT_DISCARD:
            for s in ("", ":*"):
                deny_flag = f"--deny-tool=shell({c}{s})"
                if deny_flag not in flag_set:
                    flags.append(deny_flag)
                    flag_set.add(deny_flag)

    if effort and not any(f.startswith(("--reasoning-effort=", "--fusion-tier=")) for f in flags):
        flags += agent.model_flags(f"{model}:{effort}")[1:]

    base_argv = [binary, "--acp", *flags]
    read_roots = [
        opts.dir,
        *(add_dirs if opts.mode != "write" else []),
        *(str(p) for p in agent._own_instructions(opts)),
    ]
    return base_argv, read_roots, None, model, None if model == "fusion" else effort      # its tier is no effort
