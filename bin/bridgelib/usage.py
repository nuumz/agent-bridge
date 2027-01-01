"""`bridge-plan usage`: how much of each vendor's plan is used, as that vendor's own CLI reports it.

Claude answers `claude -p /usage` itself, without a model call: a percentage per window, for the whole account.
Copilot's stream carries `quotaSnapshots` on some events (measured 2026-12-31, CLI logs of that month: only on a call
refused for quota), so its figure is the newest one in the run logs, dated, and unknown once its period has ended.
No other peer has a source the bridge knows. A figure that cannot be read is `unknown`, never a guess."""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import ledger, policy, runner
from .adapters import ADAPTERS
from .core import DISABLED, last_json, peer_env, quota_block

WARN_AT = 80                # percent of a ceiling from which `usage` warns (user ruling 2026-12-31)
CLAUDE_TIMEOUT = 30
SNAPSHOT_DAYS = 31          # the longest plan period: an older snapshot has always been reset since
CLAUDE_LINE_RE = re.compile(r"^Current ([^:\n]+): (.*)$", re.M)


@dataclass
class Window:
    """One ceiling of one vendor. `used` is a percentage, None when the vendor's line could not be read."""
    label: str
    used: float | None
    detail: str = ""
    resets: str = ""


def claude_windows() -> tuple[list[Window], str]:
    """(windows, why there is none)."""
    agent = ADAPTERS["claude"]
    if agent.name in DISABLED:
        return [], f"disabled on this machine — {DISABLED[agent.name]}"
    binary = agent.resolve()
    if not binary:
        return [], "the claude CLI is not on PATH"
    with tempfile.TemporaryDirectory(prefix="bridge-usage-") as cwd:       # no project settings, hooks or MCP servers
        allowed, why, _ = policy.evaluate(agent.name, cwd, "ask", prompt_bytes=len("/usage"))
        if not allowed:
            return [], f"policy denied: {why}"
        try:
            p = subprocess.run([binary, "-p", "/usage", "--output-format", "json", "--setting-sources", "project",
                                "--strict-mcp-config", "--no-session-persistence"], cwd=cwd, env=peer_env(),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                               timeout=CLAUDE_TIMEOUT)
        except subprocess.TimeoutExpired:
            return [], f"`claude -p /usage` did not answer in {CLAUDE_TIMEOUT}s"
        except OSError as e:
            return [], f"could not start the claude CLI: {e}"
    said = last_json(p.stdout) or {}
    text = said.get("result")
    # a model's answer to the text "/usage" is not a reading: only the CLI's own command counts
    if p.returncode != 0 or said.get("local_command") != "usage" or not isinstance(text, str):
        return [], f"`claude -p /usage` gave no usage report (exit {p.returncode})"
    found = []
    for label, rest in CLAUDE_LINE_RE.findall(text):
        used, resets = re.match(r"(\d+(?:\.\d+)?)% used\b", rest), re.search(r"\bresets (.+)$", rest)
        found.append(Window(label, float(used[1]) if used else None, "", resets[1].strip() if resets else ""))
    return found, "" if found else "`claude -p /usage` named no limit (an API key has none)"


def _epoch(stamp: object) -> float | None:
    try:
        at = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.timestamp() if at.tzinfo else None


def _local(at: float) -> str:
    return dt.datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M")


def newest_snapshot(runs: Path, now: float) -> tuple[float, dict] | None:
    """(when, quotaSnapshots) of the newest event that carries one, by the event's own time: parallel runs overlap."""
    best = None
    for log in runs.glob("*-copilot*.json"):
        try:
            if log.stat().st_mtime < now - SNAPSHOT_DAYS * 86400:
                continue
            with open(log, encoding="utf-8", errors="replace") as f:
                lines = [ln for ln in f if '"quotaSnapshots"' in ln]
        except OSError:                          # pruned by `bridge-panel gc` meanwhile
            continue
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:         # the line a killed run was writing
                continue
            data = event.get("data") if isinstance(event, dict) else None
            snap = data.get("quotaSnapshots") if isinstance(data, dict) else None
            at = _epoch(event.get("timestamp")) if isinstance(snap, dict) else None
            if at is not None and (best is None or at > best[0]):
                best = (at, snap)
    return best


def _number(value: object) -> float | None:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if ok else None


def copilot_windows(runs: Path, rows: list[dict], now: float) -> tuple[list[Window], str]:
    """(windows, the note under them or why there is none)."""
    newest = newest_snapshot(runs, now)
    if newest is None:
        return [], f"no Copilot run of the last {SNAPSHOT_DAYS} days reported a quota"
    at, snap = newest
    found, unread, ended = [], [], ""
    for label, q in snap.items():
        label = label.replace("_", " ")
        if not isinstance(q, dict):
            unread.append(Window(label, None))
            continue
        if q.get("isUnlimitedEntitlement"):
            continue
        reset = _epoch(q.get("resetDate"))
        if reset is None:                        # nothing says the reading is of the current period
            ended = f"the reading of {_local(at)} names no reset date"
            unread.append(Window(label, None))
            continue
        if reset <= now:
            ended = f"last reading {_local(at)}; that period ended {_local(reset)} and nothing newer is logged"
            unread.append(Window(label, None))
            continue
        used, ceiling, left = (_number(q.get(k))
                               for k in ("usedRequests", "entitlementRequests", "remainingPercentage"))
        if used is not None and ceiling and ceiling > 0:
            pct, detail = 100 * used / ceiling, f"{used:,.0f} / {ceiling:,.0f}"
        elif left is not None:
            pct, detail = 100 - left, ""
        else:
            unread.append(Window(label, None))
            continue
        found.append(Window(label, pct, detail, _local(reset)))
    if not found:
        return [], ended or f"the reading of {_local(at)} names no ceiling"
    since = sum(1 for r in rows if r.get("type") == "run" and r.get("peer") == "copilot" and r.get("rc") == 0
                and ledger._end(r) > at)
    return found + unread, f"read {_local(at)}, from a run log; {since} completed bridge runs since then are not in it"


def bridge_table(rows: list[dict], days: int, now: float) -> list[str]:
    """What went through the bridge, from the ledger: a share of the account's use, never the whole of it."""
    peers: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("type") == "run" and r.get("peer") and (_number(r.get("ts")) or 0) >= now - days * 86400:
            peers.setdefault(r["peer"], []).append(r)
    if not peers:
        return [f"through the bridge, last {days} days: no runs"]

    def total(rs: list[dict], key: str, fmt: str) -> str:
        known = [n for n in (_number(r.get(key)) for r in rs) if n is not None]
        return format(sum(known), fmt) if known else "-"

    def credits(rs: list[dict]) -> str:
        """AI credits: a running total per session, so its largest value counts once, less what it had
        reached before the window. `premium_requests` is left out:
        it is not in the unit of the plan's ceiling (2026-12: hundreds here against thousands of the plan)."""
        sessions, before, top = {r["session"] for r in rs if r.get("session")}, {}, {}
        for r in rows:
            if r.get("session") in sessions and (n := _number(r.get("ai_credits_session"))) is not None:
                seen = top if (_number(r.get("ts")) or 0) >= now - days * 86400 else before
                seen[r["session"]] = max(n, seen.get(r["session"], 0))
        return format(sum(max(0, n - before.get(s, 0)) for s, n in top.items()), ",.0f") if top else "-"

    out = [f"through the bridge, last {days} days (what the CLIs reported, some runs report nothing; not a bill):",
           f"  {'peer':<9} {'runs':>6} {'tokens out':>12} {'USD':>9} {'AI credits':>11}"]
    for peer, rs in sorted(peers.items(), key=lambda x: -len(x[1])):
        out.append(f"  {peer:<9} {len(rs):>6,} {total(rs, 'tokens_out', ',.0f'):>12} {total(rs, 'cost', ',.2f'):>9} "
                   f"{credits(rs):>11}")
    return out


def report(days: int = 30) -> str:
    now = time.time()
    rows = ledger.rows()
    out = ["plan usage, whole account, as each vendor reports it:",
           f"  {'peer':<9} {'window':<22} {'used':>7} {'amount':<17} resets"]
    warnings = []
    for peer, (windows, note) in (("claude", claude_windows()),
                                  ("copilot", copilot_windows(runner.RUNS, rows, now))):
        for w in windows:
            used = "unknown" if w.used is None else f"{math.floor(round(w.used, 6))}%"      # 79.6 is not yet 80
            out.append(f"  {peer:<9} {w.label:<22} {used:>7} {w.detail or '-':<17} {w.resets or '-'}")
            if w.used is not None and w.used >= WARN_AT:
                resets = f", resets {w.resets}" if w.resets else ""
                warnings.append(f"⚠ {peer}: {w.label} at {used}{resets}")
        if not windows:
            out.append(f"  {peer:<9} unknown — {note}")
        elif note:
            out.append(f"  {'':<9} {note}")
    seen = {r.get("peer") for r in rows
            if r.get("type") == "run" and (_number(r.get("ts")) or 0) >= now - days * 86400}
    for peer in sorted(p for p in seen if p in ADAPTERS and p not in ("claude", "copilot")):
        out.append(f"  {peer:<9} unknown — the bridge knows no source for its ceiling")
    warnings += [f"⚠ {blocked}" for blocked in map(quota_block, ADAPTERS) if blocked]
    return "\n".join([*out, "", *bridge_table(rows, days, now), *([""] + warnings if warnings else [])])
