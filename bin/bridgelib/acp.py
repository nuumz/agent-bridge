"""Agent Client Protocol client — one long-lived peer process spoken to in JSON-RPC 2.0 over stdio, one JSON per line.

Why it exists: `bridge-live` holds a peer process open across turns. Claude does that over stream-json; Copilot's
equivalent is `copilot --acp` (measured on CLI 1.0.117, 2026-11-29): `initialize` → `session/new` | `session/load` →
`session/prompt`, with `session/update` notifications while a turn runs and `session/request_permission` arriving as a
REQUEST the client must answer.

`AcpPeer` turns that into the event shape the live broker already reads from Claude's stream, on one queue:

    {"type": "result", "result": <the turn's text>, "is_error": bool, "stop": "end_turn" | "cancelled" | …,
     "usage": {"output_tokens": N | None}, "session_id": <id>}
    {"type": "permission", "id": <serial for answer_permission | None>, "title": …, "kind": …, "command": …, "options": [{optionId, kind, name}],
     "whole": bool, "answered": "rejected" | None}
    None                                                  the process closed its stdout

Standard library only. Nothing here decides policy beyond one rule that fails closed: with `ask=False` (the default)
every permission request is answered `reject` at once, and `allow_always` is never sent by `answer_permission`.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
from pathlib import Path

PROTOCOL_VERSION = 1
# a CLI notice Copilot streams as the first chunk of a process's first turn ("Warning: Run /login again to use
# Connectors. …"): not the model's words, so it is kept in the log and left out of the answer
NOISE_PREFIX = "Warning: "
COMMAND_LIMIT = 500


class AcpError(RuntimeError):
    """The peer refused a request, answered out of protocol, or went away before answering."""


class AcpRefused(AcpError):
    """The peer answered a request with a JSON-RPC error — it is alive and said no (a session it cannot load)."""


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
    ):
        self.events, self.ask, self.cwd = events, ask, cwd
        self.session: str | None = None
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
            raise AcpRefused(
                f"{method}: {(d['error'] or {}).get('message') or d['error']}"
            )
        return d.get("result") or {}

    def _pump(self, log: Path) -> None:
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
        except (OSError, ValueError, AttributeError, TypeError):
            pass  # the peer died mid-reply, or sent a shape this client does not read: it is gone to the broker
        finally:  # whatever ended the stream, the broker hears it
            for w in list(self._waiters.values()):
                w.put(None)
            self.events.put(None)

    def _on(self, d: dict) -> None:
        method, rid = d.get("method"), d.get("id")
        if method == "session/update":
            u = (d.get("params") or {}).get("update") or {}
            if (
                u.get("sessionUpdate") == "agent_message_chunk"
                and self._turn is not None
                and not self._loading
            ):
                text = (u.get("content") or {}).get("text") or ""
                if not (not self._chunks and text.startswith(NOISE_PREFIX)):
                    self._chunks.append(text)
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
        call = params.get("toolCall") or {}
        command = str((call.get("rawInput") or {}).get("command") or "")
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
        if not self.ask or self._turn is None:
            # nobody to ask, or the turn is already over: fail closed, and never open to a later answer
            self._reply(rid, options, allow=False)
            ev["answered"] = "rejected"
        else:
            with self._ask_lock:
                self._serial += 1
                ev["id"] = self._serial
                self._asked[self._serial] = (rid, options)
        self.events.put(ev)

    def _finish(self, d: dict) -> None:
        res, err = d.get("result") or {}, d.get("error")
        usage = res.get("usage") or {}
        text = "".join(self._chunks).strip()
        self._turn, self._chunks = None, []
        for rid in list(
            self._asked
        ):  # a request the turn left open has nobody to answer it now
            self.answer_permission(rid, allow=False)
        self.events.put(
            {
                "type": "result",
                "result": text or ((err or {}).get("message") if err else ""),
                "is_error": bool(err),
                "stop": res.get("stopReason"),
                "usage": {"output_tokens": usage.get("outputTokens")},
                "session_id": self.session,
            }
        )

    # ------------------------------------------------------------------ the broker's calls
    def start(self, session: str | None = None, timeout: float = 60) -> str:
        """Handshake, then a new session or — given an id — that session loaded. Returns the session id."""
        self._call(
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
        if session:
            self._loading = True
            try:
                self._call(
                    "session/load",
                    {"sessionId": session, "cwd": self.cwd, "mcpServers": []},
                    timeout,
                )
            finally:
                self._loading = False
            self.session = session
        else:
            self.session = self._call(
                "session/new", {"cwd": self.cwd, "mcpServers": []}, timeout
            ).get("sessionId")
            if not self.session:
                raise AcpError("session/new: no sessionId in the answer")
        return self.session

    def prompt(self, text: str) -> None:
        """One turn; its `result` event arrives on the queue."""
        # the id is set before the request is on the wire: the pump may read the first chunk at once
        with self._lock:
            self._next += 1
            self._chunks, self._turn = [], self._next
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
        self._write(
            {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": self.session},
            }
        )
        # the protocol's answer to a request a cancel overtook
        with self._ask_lock:
            left, self._asked = list(self._asked.values()), {}
        for rid, _options in left:
            self._write(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"outcome": {"outcome": "cancelled"}},
                }
            )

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
