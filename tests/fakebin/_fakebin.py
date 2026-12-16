"""tests/fakebin — stand-ins for the peer CLIs (`claude`, `cursor-agent`, `copilot`, `codex`, and `bridge-a2a` for the
`a2a` family) that tests put first on PATH.

Each stub is the CLI's name beside this file and does two things: it records how it was called, and it replays its
CLI's machine-readable output from `fixtures/<binary>.jsonl` (the event shapes the adapters' `parse()` were verified
against). `FAKEBIN_*` variables script a failure path; nothing here ever reaches a vendor.

    FAKEBIN_LOG       append one JSON line per invocation: binary, argv, cwd, pid, the AGENT_BRIDGE_* / CLAUDE_CODE_*
                      variables the peer saw, child_pid (with FAKEBIN_SLEEP) and, for cursor-agent, the global
                      ~/.cursor/cli-config.json as it stood during the run (how the bridge's deny hold is observed)
    FAKEBIN_EXIT      exit with this code after printing (default 0)
    FAKEBIN_STDERR    print this on stderr first (a quota message, a crash line)
    FAKEBIN_STDOUT    print exactly this instead of the fixture (a partial stream, garbage, nothing at all)
    FAKEBIN_RESULT    replace the fixture's canned answer (ANSWER) with this text, e.g. one that ends with [[ASK]]
    FAKEBIN_SLEEP     seconds to sleep before answering, after spawning a `sleep` child (deaf to SIGTERM) whose pid
                      is logged — a timeout must take the whole process group down, SIGKILL included
    FAKEBIN_PARTIAL   print this on stdout before the sleep: the stream a run had written when it was killed
    FAKEBIN_VERSION   what `--version` prints (default: a realistic string per CLI; `none` prints nothing)

`tests/test_adapter_conformance.py` drives every adapter through these; other tests may use them the same way.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ANSWER = "The retry loop in src/retry.py:12 never backs off, and src/retry.py:30 swallows the timeout."
VERSIONS = {"claude": "2.1.275 (Claude Code)", "cursor-agent": "2025.10.17-a1b2c3d", "copilot": "1.0.88",
            "codex": "codex-cli 0.63.0", "agy": "agy 1.5.22",
            "bridge-a2a": "bridge-a2a 1.0 (A2A protocol 0.3.0, envelope v1)"}
ENV_PREFIXES = ("AGENT_BRIDGE_", "CLAUDE_CODE_", "CLAUDECODE", "CLAUDE_SESSION_")


def fixture(binary: str) -> str:
    return (HERE / "fixtures" / f"{binary}.jsonl").read_text(encoding="utf-8")


def acp(binary: str = "copilot") -> int:
    """`copilot --acp` / `agy acp`: the Agent Client Protocol over stdio (Copilot CLI 1.0.117 & Antigravity CLI 1.5.22).
    FAKEBIN_ACP scripts each `session/prompt`: `answer` (default — a CLI warning chunk, then the answer in
    two chunks), `permission` (asks to run FAKEBIN_ACP_COMMAND, default `touch probe.txt`, first and says what the client chose), `slow` (answers
    only when cancelled), `deaf` (never answers, not even a cancel), `cancel-asks` (answers only when cancelled, and
    asks a permission first then — what a cancel overtakes), `garbled` (a session/update whose params is a list),
    `exit` (exits with rc 3 mid-turn).
    In `answer` mode FAKEBIN_ACP_STOP is the stop reason (default end_turn) and FAKEBIN_ACP_ERROR, when set, answers
    the prompt with a JSON-RPC error of that message after the chunks. FAKEBIN_ACP_RAW=text sends a permission's
    rawInput as the bare command string; binary=='agy' uses `CommandLine` and string rpc id `'1'` (measured on agy 1.5.22).
    FAKEBIN_ACP_OPTIONS=bare sends options without an optionId. FAKEBIN_ACP_KIND sets the tool call's kind
    (default execute); FAKEBIN_ACP_PATH makes it agy's read_file of that path (rawInput Path + locations). `session/load` replays one old turn as updates before it answers.
    FAKEBIN_ACP_REFUSE_MODE=1 makes `session/set_mode` fail with a JSON-RPC error; FAKEBIN_ACP_MODEL_CONFIG_ONLY=1 makes
    `session/set_model` return -32601 so the client falls back to `session/set_config_option`."""
    mode = os.environ.get("FAKEBIN_ACP", "answer")
    answer = os.environ.get("FAKEBIN_RESULT", ANSWER)
    sid = "acp-session-1"
    command = os.environ.get("FAKEBIN_ACP_COMMAND", "touch probe.txt")
    raw_mode = os.environ.get("FAKEBIN_ACP_RAW")
    if raw_mode == "text":
        raw: object = command
    elif binary == "agy" or raw_mode == "agy":
        raw = {"CommandLine": command, "WaitMsBeforeAsync": 5000}
    else:
        raw = {"command": command}
    perm_rid: object = "1" if binary == "agy" else 0
    options = [{"optionId": "allow_always", "kind": "allow_always", "name": "Always allow"},
               {"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
               {"optionId": "reject_once", "kind": "reject_once", "name": "Reject"}]
    if os.environ.get("FAKEBIN_ACP_OPTIONS") == "bare":
        options = [{k: v for k, v in o.items() if k != "optionId"} for o in options]

    def out(msg: dict) -> None:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
        sys.stdout.flush()

    def chunk(text: str, kind: str = "agent_message_chunk") -> None:
        out({"method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": kind, "content": {"type": "text", "text": text}}}})

    def done(rid, stop: str = "end_turn") -> None:
        out({"id": rid, "result": {"stopReason": stop, "usage": {"inputTokens": 100, "outputTokens": 7,
                                                               "totalTokens": 107}}})

    def ask() -> None:
        kind = os.environ.get("FAKEBIN_ACP_KIND", "execute")
        call = {"toolCallId": "call_1", "title": command, "kind": kind, "status": "pending", "rawInput": raw}
        if os.environ.get("FAKEBIN_ACP_PATH"):            # agy's read_file request (agy 1.5.22, 2026-12-04)
            call.update(title=f"File {os.environ['FAKEBIN_ACP_PATH']}", rawInput={"Path": os.environ["FAKEBIN_ACP_PATH"]},
                        locations=[{"path": os.environ["FAKEBIN_ACP_PATH"]}])
        out({"id": perm_rid, "method": "session/request_permission", "params": {"sessionId": sid, "toolCall": call,
            "options": options}})

    turn = None                                        # the prompt id waiting on a permission answer or a cancel
    stop = "end_turn"                                  # how the turn ends once the permission is answered
    prompt_n = 0
    rpc_log = os.environ.get("FAKEBIN_ACP_LOG")
    for line in sys.stdin:
        d = json.loads(line)
        method, rid = d.get("method"), d.get("id")
        if rpc_log and method:
            with open(rpc_log, "a", encoding="utf-8") as f:
                f.write(json.dumps({"method": method, "params": d.get("params")}) + "\n")
        if method == "initialize":
            info = {"name": "Antigravity ACP Server", "version": "1.5.22"} if binary == "agy" else {"name": "Copilot", "version": "1.0.117"}
            out({"id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                                       "agentInfo": info}})
        elif method == "session/new":
            out({"id": rid, "result": {"sessionId": sid}})
        elif method == "session/load":
            sid = d["params"]["sessionId"]
            chunk("an old question", "user_message_chunk")
            chunk("AN OLD ANSWER")
            out({"id": rid, "result": {}})
        elif method == "session/set_mode":
            if os.environ.get("FAKEBIN_ACP_REFUSE_MODE"):
                out({"id": rid, "error": {"code": -32603, "message": "mode refused"}})
            else:
                out({"id": rid, "result": {}})
        elif method == "session/set_model":
            if os.environ.get("FAKEBIN_ACP_MODEL_CONFIG_ONLY"):
                out({"id": rid, "error": {"code": -32601, "message": "method not found"}})
            else:
                out({"id": rid, "result": {}})
        elif method == "session/set_config_option":
            out({"id": rid, "result": {}})
        elif method == "session/prompt":
            prompt_n += 1
            prompt_blocks = (d.get("params") or {}).get("prompt") or []
            prompt_txt = " ".join(b.get("text", "") for b in prompt_blocks if isinstance(b, dict))
            if mode == "permission":
                turn, stop = rid, "end_turn"
                ask()
            elif mode in ("slow", "deaf", "cancel-asks") or (mode == "slow-then-answer" and prompt_n == 1):
                turn = rid
            elif mode == "slow-then-answer":
                chunk(f"STEERED_TURN_{prompt_n}: {prompt_txt[:220]}")
                done(rid, "end_turn")
            elif mode == "delay-then-answer":
                if prompt_n == 1:
                    time.sleep(0.45)
                chunk(f"TURN_{prompt_n}: {prompt_txt[:220]}")
                done(rid, "end_turn")
            elif mode == "garbled":
                out({"method": "session/update", "params": ["not", "an", "object"]})
            elif mode == "mode-drift":
                out({"method": "session/update", "params": {"sessionId": sid, "update": {
                    "sessionUpdate": "current_mode_update", "currentModeId": "auto"}}})
            elif mode == "exit":
                return 3
            else:
                chunk("Warning: Run /login again to use Connectors.")
                chunk(answer[:10])
                chunk(answer[10:])
                if os.environ.get("FAKEBIN_ACP_ERROR"):
                    out({"id": rid, "error": {"code": -32603, "message": os.environ["FAKEBIN_ACP_ERROR"]}})
                else:
                    done(rid, os.environ.get("FAKEBIN_ACP_STOP", "end_turn"))
        elif method == "session/cancel":
            if turn is not None and mode == "cancel-asks":
                stop = "cancelled"                     # ends once the client answers what the cancel overtook
                ask()
            elif turn is not None and mode != "deaf":
                done(turn, "cancelled")
                turn = None
        elif method is None and rid == perm_rid and turn is not None:     # the client's answer to the permission request
            outcome = (d.get("result") or {}).get("outcome") or {}
            chunk(f"the client chose {outcome.get('optionId') or outcome.get('outcome')}")
            done(turn, stop)
            turn = None
    return 0


def main(binary: str) -> int:
    argv = sys.argv[1:]
    if argv == ["--version"]:
        version = os.environ.get("FAKEBIN_VERSION", VERSIONS[binary])
        if version != "none":
            print(version)
        return 0
    sleep = float(os.environ.get("FAKEBIN_SLEEP") or 0)
    # same process group as the stub, and deaf to SIGTERM (an MCP server or a build that ignores it): the bridge's
    # timeout must SIGKILL the group, not just signal it
    child = subprocess.Popen(["sh", "-c", f'trap "" TERM; exec sleep {int(sleep) + 60}']) if sleep else None
    record = {"binary": binary, "argv": argv, "cwd": os.getcwd(), "pid": os.getpid(),
              "child_pid": child.pid if child else None,
              "env": {k: v for k, v in os.environ.items() if k.startswith(ENV_PREFIXES)}}
    if binary == "cursor-agent":
        cfg = Path.home() / ".cursor" / "cli-config.json"
        record["cursor_config"] = cfg.read_text(encoding="utf-8") if cfg.is_file() else None
    log = os.environ.get("FAKEBIN_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    if (binary == "copilot" and "--acp" in argv) or (binary == "agy" and "acp" in argv):
        return acp(binary)
    if os.environ.get("FAKEBIN_PARTIAL"):
        sys.stdout.write(os.environ["FAKEBIN_PARTIAL"])
        sys.stdout.flush()
    if sleep:
        time.sleep(sleep)
    if os.environ.get("FAKEBIN_STDERR"):
        print(os.environ["FAKEBIN_STDERR"], file=sys.stderr, flush=True)
    out = os.environ.get("FAKEBIN_STDOUT")
    if out is None:
        out = fixture(binary)
        result = os.environ.get("FAKEBIN_RESULT")
        if result is not None:
            out = out.replace(ANSWER, json.dumps(result)[1:-1])     # JSON-escaped, so the stream stays valid JSONL
    sys.stdout.write(out)
    sys.stdout.flush()
    return int(os.environ.get("FAKEBIN_EXIT") or 0)
