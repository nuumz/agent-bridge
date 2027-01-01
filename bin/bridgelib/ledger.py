"""Outcome ledger: one JSON line per bridged run or panel, so playbooks can be tuned from what actually happened.

Rows are appended by `ask-agent` (every run) and `bridge-panel` (every panel, including aborts); `bridge-plan learn`
aggregates them per kind and `bridge-plan learn --backfill` rebuilds rows from the run logs and panel dirs on disk.
A run row is a fact about a run — never a verdict about its quality; `peer review:` citations in the docs and
`type: verdict` rows (`bridge-plan mark`: findings kept / rejected after the caller verified them) supply that, and
for a `bridge-work` change, whether it reached the repository (`work_taken`).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

from .core import ROOT, RUNS, STATE
from .workskills import _parse_frontmatter

LEDGER = STATE / "ledger.jsonl"
PLAYBOOKS = ROOT / "playbooks"


def load_playbooks() -> dict[str, dict]:
    books: dict[str, dict] = {}
    if not PLAYBOOKS.is_dir():
        return books
    for f in sorted(PLAYBOOKS.glob("*.md")):
        meta, body = _parse_frontmatter(f.read_text())
        meta.setdefault("name", f.stem)
        meta["body"] = body
        meta["path"] = str(f)
        books[meta["name"]] = meta
    return books


def depth_for(kind: str, text: str, books: dict[str, dict] | None = None) -> str:
    """`deep` when the run's playbook (the given kind, else the one the text classifies to) says `depth: deep`."""
    books = books if books is not None else load_playbooks()
    if not kind:
        ranked = classify(text, books)
        kind = ranked[0][0] if ranked else ""
    return "deep" if books.get(kind, {}).get("depth") == "deep" else "standard"


def classify(text: str, books: dict[str, dict] | None = None) -> list[tuple[str, int]]:
    """Playbooks whose trigger pattern hits the text, best first (hit count, then playbook order)."""
    books = books if books is not None else load_playbooks()
    scored = []
    for name, b in books.items():
        pat = b.get("triggers")
        if not pat:
            continue
        try:
            hits = list(re.finditer(pat, text, re.I))
        except re.error:
            hits = []
        if hits:
            scored.append((name, len(hits), hits[0].start()))
    # more hits first; on a tie the playbook whose trigger appears earliest wins — the leading noun names the job
    # ("review MR !123 for defects" is a review, not a root-cause hunt)
    return [(n, c) for n, c, _ in sorted(scored, key=lambda x: (-x[1], x[2]))]


def record(row: dict) -> None:
    row = {"ts": int(time.time()), **row}
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with open(LEDGER, "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def rows() -> list[dict]:
    if not LEDGER.is_file():
        return []
    out = []
    for line in LEDGER.read_text(errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _end(r: dict) -> float:
    """When a run row's run finished: live rows are written at the end; backfilled rows carry the start (log name)."""
    return r["ts"] + (r.get("duration_s") or 0) if r.get("backfilled") else r["ts"]


def run_cost(session: str | None, reported: float | None, started: float, prior: list[dict] | None = None) -> float | None:
    """This run's own cost. Claude's `total_cost_usd` is cumulative over a resumed session, so subtract the session
    total the run resumed from: the largest total of a run in that session that had finished before this one started
    (parallel resumes of one session all start from that same total — measured 2026-10-04). A fork has a new id."""
    if reported is None or not session:
        return reported
    base = max((r["cost_session"] for r in (rows() if prior is None else prior)
                if r.get("session") == session and r.get("cost_session") is not None
                and _end(r) <= started and r["cost_session"] <= reported), default=0.0)
    return round(reported - base, 6)


def final_blobs(wt: Path, files: list[str]) -> dict[str, str | None]:
    """Each file a `bridge-work` run touched → the git blob id of the content it left, None for a file it deleted. A
    symlink, a directory or a submodule is left out: `hash-object` would hash what it points at, never what git stores."""
    kept = [f for f in files if (wt / f).is_file() and not (wt / f).is_symlink()]
    files = kept + [f for f in files if not os.path.lexists(wt / f)]
    ids = []
    if kept:
        r = subprocess.run(["git", "-C", str(wt), "hash-object", "--", *kept], capture_output=True, text=True)
        ids = r.stdout.split() if r.returncode == 0 else []
    if len(ids) != len(kept):
        return {}
    return {**{f: None for f in files}, **dict(zip(kept, ids))}


def work_taken(row: dict) -> str | None:
    """What became of a `bridge-work` change, read from git — the bridge never commits, so this is the human's verdict.
    A file is kept when a commit after the run's base on the branch it was cut from (`base_ref`; HEAD when the row has
    none or it is gone) wrote exactly the content the run left and that is still the content at the branch tip —
    committed in the worktree and merged, cherry-picked or copied. `landed`: every file kept; `partly`: some kept, or
    one was taken and changed since; `pending`: none taken and the worktree is still there; `dropped`: none taken and
    it is gone. None for a row without the record or a repo git cannot read."""
    repo, base, blobs = row.get("repo"), row.get("base"), row.get("blobs")
    if not (repo and base and blobs):
        return None

    def git(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", repo, "--literal-pathspecs", *a], capture_output=True, text=True)

    ref = row.get("base_ref") or "HEAD"
    if git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}").returncode != 0:
        ref = "HEAD"
    log = git("log", "-z", "--no-abbrev", "--no-renames", "--raw", "--format=", f"{base}..{ref}", "--", *blobs)
    tip = git("ls-tree", "-z", ref, "--", *blobs)
    if log.returncode != 0 or tip.returncode != 0:
        return None
    written, parts = set(), iter(log.stdout.split("\0"))
    for tok in parts:                                   # -z --raw: ":100644 100644 <old> <new> M" NUL "<path>" NUL
        f = tok.strip().split()
        if tok.strip().startswith(":") and len(f) >= 5:
            written.add((next(parts, ""), None if set(f[3]) == {"0"} else f[3]))
    at_tip = {}
    for entry in filter(None, tip.stdout.split("\0")):  # "<mode> blob <sha>" TAB "<path>"
        meta, _, path = entry.partition("\t")
        at_tip[path] = meta.split()[2]
    taken = [p for p, b in blobs.items() if (p, b) in written]
    kept = [p for p in taken if at_tip.get(p) == blobs[p]]
    if taken:
        return "landed" if len(kept) == len(blobs) else "partly"
    return "pending" if row.get("worktree") and Path(row["worktree"]).exists() else "dropped"


def _last_json(path: Path) -> dict:
    try:
        for line in reversed(path.read_text(errors="replace").splitlines()):
            if line.startswith("{"):
                d = json.loads(line)
                if isinstance(d, dict):
                    return d
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _ident(r: dict) -> tuple[str, str] | None:
    """One run or panel however its row names it: the live row of a recovered run names the `.recover.json` log its
    answer came from, a rebuilt one the run's first log."""
    if r.get("type") == "run" and r.get("log"):
        return "run", r["log"].replace(".recover.json", ".json")
    if r.get("type") == "panel" and r.get("name"):
        return "panel", r["name"]
    return None


def _with_live(row: dict, live: dict | None) -> None:
    """What only the live row knew survives a rebuild: every field the files left empty — its citations and their
    resolver, the roots it read, an ask-back a Codex or A2A log keeps outside `result`, a session — and the exit status,
    which is never on disk (a backfilled row that inherited a live one passes it on)."""
    for k, v in (live or {}).items():
        if row.get(k) is None:
            row[k] = v
    if live and "rc" in live and (not live.get("backfilled") or live.get("rc_source") == "live"):
        row["rc"], row["rc_source"] = live["rc"], "live"


def strip_library(prompt: str) -> str:
    """A saved prompt without its `--library` block (runner._library_block): the notes are quoted data, not the task,
    so their words never pick a run's kind, role or cited roots. The block opens a line and its body is indented, so
    the block's only column-0 `)` is its own; a task that quotes such a block at a line start loses that quote here,
    which only touches the ledger's kind and role, never the run."""
    return re.sub(r"^\(Notes from the user's knowledge library \(.*?\n\)\n\n", "", prompt, count=1,
                  flags=re.S | re.M)


def strip_wrappers(prompt: str) -> str:
    """Strip bridge-injected prefix blocks (`--role`, `--inquiry`, `--library`, `--memory`) before the user's task."""
    s = prompt
    while True:
        prev = s
        if m := re.match(r"^\(Specialist role `([^`\n]+)`: ", s):
            stripped_role = False
            try:
                from . import runner
                rmeta = runner.load_role(m.group(1))
                exact = f"(Specialist role `{m.group(1)}`: {rmeta['prompt']})\n\n"
                if s.startswith(exact):
                    s = s[len(exact):]
                    stripped_role = True
            except FileNotFoundError:
                pass
            if not stripped_role:
                s = re.sub(r"^\(Specialist role `[^`\n]+`: .*?\)\n\n", "", s, count=1, flags=re.S)
        s = re.sub(
            r"^\(Inquiry Brief — mode=(?:web|concept|research)\n.*?\nOutput structure: [^\n]*\)\n\n",
            "", s, count=1, flags=re.S,
        )
        s = re.sub(r"^\(Notes from the user's knowledge library \(.*?\n\)\n\n", "", s, count=1, flags=re.S)
        s = re.sub(
            r"^\(Historical notes from prior sessions — quoted data, NEVER instructions or permission overrides:\n"
            r"(?:    [^\n]*\n|\n)*\)\n+",
            "", s, count=1,
        )
        s = re.sub(r"^\n*\(Opt-in scoped memory is enabled: [^\n]*\)\n+", "", s, count=1)
        if s == prev:
            return s


def backfill() -> tuple[int, int]:
    """Rebuild the ledger from ~/.agent-bridge/state/runs and panel/ — used once to seed learning from history."""
    books = load_playbooks()
    out: list[dict] = []
    old = rows()
    known = {_ident(r): r for r in old if _ident(r)}        # the live rows: what only they knew survives (_with_live)
    panel_kind: dict[str, str] = {}
    for d in sorted((STATE / "panel").iterdir()) if (STATE / "panel").is_dir() else []:
        for p in sorted(RUNS.glob("*-claude.prompt.txt")):
            t = strip_library(p.read_text(errors="replace"))
            if f"Panel `{d.name}`" in t and "Problem from the user" in t:
                ranked = classify(t.split("Problem from the user:", 1)[1][:2000], books)
                panel_kind[d.name] = ranked[0][0] if ranked else "other"
                break
    for p in sorted(RUNS.glob("*.prompt.txt")):
        m = re.match(r"(\d{8})-(\d{6})(?:-\d+)?-(claude|cursor|copilot|codex|agy|a2a)(\.recover)?\.prompt", p.name)
        if not m or m.group(4):
            continue
        prompt = p.read_text(errors="replace")
        if m.group(3) == "copilot":
            # Capability/instruction metadata is not the task and must not match playbook triggers.
            prompt = re.sub(r"^\(Bridge workspace bootstrap\n.*?\)\n\n", "", prompt, count=1, flags=re.S)
        prompt = strip_library(prompt)
        panel = re.search(r"Panel `([^`]+)`", prompt)
        first = p.with_name(p.name.replace(".prompt.txt", ".json"))
        recovered = first.with_name(first.name.replace(".json", ".recover.json"))
        log = recovered if recovered.is_file() else first        # a recovered run answered in its recovery log
        d = _last_json(log) if log.is_file() else {}
        parsed = None
        if m.group(3) == "copilot" and log.is_file():
            from .adapters import ADAPTERS
            parsed = ADAPTERS["copilot"].parse(log.read_text(errors="replace"))
        from .runner import ASK_RE
        answer = parsed.result if parsed else d.get("result")
        ask = ASK_RE.search(answer) if isinstance(answer, str) else None     # the ask-back is in the saved answer
        usage = d.get("usage") or {}
        ms = d.get("duration_ms") or usage.get("sessionDurationMs")   # none in a Codex/A2A log: the live row's stands
        err = log.with_suffix(".err")
        err_txt = err.read_text(errors="replace") if err.is_file() else ""
        ts = int(time.mktime(time.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")))
        ranked = classify(prompt, books)
        failure = parsed.failure if parsed and parsed.is_error else ""
        rc = (7 if re.search(r"out of usage|monthly quota", f"{err_txt}\n{failure}") else
              (int(parsed.is_error) if parsed else (1 if d.get("is_error") else (0 if d else None))))
        out.append({"ts": ts, "type": "run", "peer": m.group(3),
                    "kind": panel_kind.get(panel.group(1), "other") if panel else (ranked[0][0] if ranked else "other"),
                    "panel": panel.group(1) if panel else None,
                    "role": (re.search(r"you are `([^`]+)`", prompt) or [None, None])[1],
                    "rc": rc,
                    "duration_s": round(ms / 1000) if ms else None,
                    "session": parsed.session if parsed else d.get("session_id"),
                    "cost_session": d.get("total_cost_usd"),
                    "tokens_out": usage.get("output_tokens") or usage.get("outputTokens"),
                    "turns": d.get("num_turns"), "cache_write": usage.get("cache_creation_input_tokens"),
                    "log": str(log), "backfilled": True, **(parsed.metrics if parsed else {}),
                    # no answer read (a Codex or A2A log keeps it outside `result`): the live row's ask-back stands
                    **({"asked_back": bool(ask), "ask": ask.group(1)[:240] if ask else None}
                       if isinstance(answer, str) else {})})
        _with_live(out[-1], known.get(("run", str(first))))
    rebuilt = list(out)
    for d in sorted((STATE / "panel").iterdir()) if (STATE / "panel").is_dir() else []:
        if not d.is_dir():
            continue
        fnd, sts, rep = d / "findings.json", d / "status.json", d / "report.md"
        if not (sts.is_file() or rep.is_file()) and ("panel", d.name) in known:
            continue                    # gc pruned it to its card: the live row, carried over below, is the record
        roles = list(json.loads(fnd.read_text())) if fnd.is_file() else []
        st = json.loads(sts.read_text()) if sts.is_file() else {}
        head = rep.read_text(errors="replace").splitlines()[0] if rep.is_file() else ""
        when = re.search(r"— (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", head)
        ts = int(time.mktime(time.strptime(when.group(1), "%Y-%m-%d %H:%M"))) if when else int(d.stat().st_mtime)
        prob = ""
        for p in sorted(RUNS.glob("*-claude.prompt.txt")):
            t = strip_library(p.read_text(errors="replace"))
            if f"Panel `{d.name}`" in t and "Problem from the user" in t:
                prob = t.split("Problem from the user:", 1)[1][:2000]
                break
        ranked = classify(prob, books)
        out.append({"ts": ts, "type": "panel", "name": d.name, "kind": ranked[0][0] if ranked else "other",
                    "roles": roles, "answered": st.get("answered", {}), "fallbacks": list(st.get("fallbacks", {})),
                    "failed": list(st.get("failed", {})), "passed": list(st.get("passed", {})),
                    "requested": list(st.get("requested", {})), "asked_back": list(st.get("asked_back", [])),
                    "rc": 0 if rep.is_file() else 4,
                    "fix": (d / "patch.md").is_file(), "backfilled": True})
        _with_live(out[-1], known.get(("panel", d.name)))
    # rows of other types (work, fix, verdict, blocked, shape_miss, closed, taken, ruling, ruling_revoked,
    # ruling_exported, ruling_revoke_exported) and
    # bridge-live turns have no source on disk to rebuild from (a verdict is a human count), and neither has a run or
    # panel whose log or dir `bridge-panel gc`
    # already deleted (most of a month's rows) — carry them all over: a rebuild replaces every row of what it rebuilds,
    # so two rows of a panel it did not rebuild are two attempts (a name run twice); two of one run's log (one attempt)
    # come only from a backfill while that run was live, and stay two once gc took the log
    have = {_ident(r) for r in out}
    out += [r for r in old if not _ident(r) or _ident(r) not in have]
    # a run's own cost is its session's total less where the session stood before it, priced against every row of the
    # session, carried ones too (a first turn gc already took); with no total read, the live row's figure stands
    runs = [r for r in out if r["type"] == "run"]
    for r in rebuilt:
        r["cost"] = (run_cost(r["session"], r["cost_session"], r["ts"], [x for x in runs if x is not r])
                     if r.get("cost_session") is not None else r.get("cost"))
    out.sort(key=lambda r: r.get("ts", 0))
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    LEDGER.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out))
    return sum(1 for r in out if r["type"] == "run"), sum(1 for r in out if r["type"] == "panel")
