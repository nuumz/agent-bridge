"""Model-free checks on what a peer returned: do its `file:line` citations resolve, and does an answer have the shape
the request asked for. Both feed the ledger (`bridge-plan learn --team`) and gate a reply on the board."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Sequence
from pathlib import Path

from . import core

# a citation is `path.ext:line` where ext is something a repo holds source or text in — `api.example.com:443`,
# `v1.2:3` and `1.5:1` are not citations
SOURCE_EXT = ("py|js|mjs|cjs|ts|tsx|jsx|java|kt|kts|groovy|go|rs|rb|php|c|h|cc|cpp|hpp|cs|swift|m|mm|scala|clj|ex|exs|"
              "erl|hs|lua|pl|pm|r|jl|dart|sql|sh|zsh|bash|fish|ps1|md|mdc|mdx|rst|txt|yaml|yml|json|jsonl|toml|xml|html|"
              "htm|css|scss|less|vue|svelte|tf|hcl|gradle|properties|cfg|ini|conf|env|csv|proto|graphql|gql|dockerfile|"
              "makefile|cmake|lock")
# an absolute `/…/x.py:3` or `~/…` keeps its root: stripped to `Users/…` it resolved nowhere (2026-11-16: 120 of the
# misses in a month of ledger rows were files that existed)
_REL_CITE_START = r"(?:(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<![\\A-Za-z0-9_.-]))"
CITE_RE = re.compile(
    rf"`?(~?/(?:[\w.-]+/)*[\w.-]+\.(?:{SOURCE_EXT})"
    rf"|{_REL_CITE_START}(?:[\w.-]+/)*[\w.-]+\.(?:{SOURCE_EXT})):(\d+)(?:-(\d+))?`?",
    re.I,
)
# `~` only as `~/`: `~10/20/30 ms` or `~build/x` is no one's home directory, and expanduser() raises on it
NAMED_PATH_RE = re.compile(r"(?:^|[\s`'\"(=<\[])((?:~(?=/)|/)[\w.@+-]*(?:/[\w.@+-]+)+)")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "build", "dist", ".idea", ".gradle",
             ".mypy_cache", ".pytest_cache", ".tox"}
LOW_EVIDENCE_MIN = 2        # citations a role must have made before its evidence rate is judged
LOW_EVIDENCE_RATE = 0.5     # below this share of resolving citations the role is "low-evidence"
# Bumped with any change here that can move a citation's status. A ledger row records the revision that scored it and
# the scorecard counts only rows of the current one — an older resolver's misses were not the peer's (rev 2, 2026-11-16:
# absolute and ~/ paths, nested checkouts only after the workspace, --add-dir and problem-named roots, and no file read
# outside the roots the run was granted; rev 3, 2026-12-20: escaped \n/\r/\t before paths and multi-segment relative
# suffix disambiguation).
RESOLVER_REV = 3


def find_named(root: Path, name: str, limit: int = 2) -> list[Path]:
    """Files called `name` under root, skipping vendored and generated trees, stopping at `limit` hits. A nested
    checkout (a directory with its own `.git`, such as a bridge worktree under `.claude/worktrees/`) holds copies of
    the tree's files, so its hits count only when the tree itself has none — otherwise every file a bridge-work run
    touched reads as AMBIGUOUS in the repo it came from."""
    hits: list[Path] = []
    nested_hits: list[Path] = []
    nested: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        inside = any(dirpath == n or dirpath.startswith(n + os.sep) for n in nested)
        if not inside and Path(dirpath) != Path(root) and (".git" in dirnames or ".git" in filenames):
            nested.append(dirpath)
            inside = True
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        if name in filenames:
            (nested_hits if inside else hits).append(Path(dirpath) / name)
            if len(hits) >= limit:
                break
    return hits or nested_hits[:limit]


def named_roots(text: str, add_dirs: Iterable[str] = (), cwd: str = ".") -> list[Path]:
    """Where a short citation may point outside the workspace: the `--add-dir` roots, each existing file the brief
    names by absolute path, and the roots `core.cited_roots` grants an ask or plan run for the paths the brief names —
    a git checkout strictly under HOME, one bridge `state/<kind>/<name>` folder, never the bridge checkout or
    `state/runs` (a peer cites `TaskClient.java:16` for a repo the brief named). A write run, whose grant stays
    explicit, is checked against them too, in its ledger counts and its `[bridge] citations` line. Every root is
    resolved: one place, one root."""
    add_dirs = list(add_dirs)
    out: dict[Path, None] = {}
    for d in add_dirs:
        out[(Path(cwd) / Path(d).expanduser()).resolve()] = None
    for m in NAMED_PATH_RE.finditer(text or ""):
        try:
            p = Path(m.group(1)).expanduser().resolve()
            if p.is_file():
                out[p] = None
        except (OSError, RuntimeError):         # an unreadable path, a symlink loop: no root
            continue
    try:
        out.update(dict.fromkeys(Path(r) for r in core.cited_roots(text or "", cwd, add_dirs)))
    except (OSError, RuntimeError):             # before 3.14 exists() raises on EACCES: no checkout, none walked
        pass
    return list(out)


def _shown(path: Path, root: Path) -> str:
    """Workspace files relative to it (so `/abs/app/x.py:4` and `app/x.py:4` are one row), others by their real path."""
    real, base = path.resolve(), root.resolve()
    return str(real.relative_to(base)) if real.is_relative_to(base) else str(real)


OUTSIDE = "OUTSIDE THE ROOTS (not read; --add-dir grants it)"


def _inside(path: Path, roots: Sequence[Path], as_written: bool = True) -> bool:
    """Whether `path` lies in one of the roots (for a file root: is that file) as resolved, so /tmp and /private/tmp
    are one place, or as written: a symlink a root holds belongs to it. A path that climbs counts only as resolved —
    the OS takes `..` after a link, so `linked/../x` lands beside the link's target, not in the root that holds the
    link."""
    written, real = Path(os.path.abspath(path)), path.resolve()
    return any(real.is_relative_to(r.resolve()) or as_written and written.is_relative_to(os.path.abspath(r))
               for r in roots)


def resolve_cited(root: Path, rel: str, extra: Sequence[Path] = ()) -> tuple[Path | None, str]:
    """A role may cite `cutoff.py:10` for `app/cutoff.py`, or a file in a checkout the brief named: resolve by path,
    then by basename — the workspace first, then the `extra` roots — before calling a citation broken. Nothing outside
    those roots is read, since a resolved line goes into the other roles' prompts (the panel's citation table): a file
    that exists elsewhere is reported unread (its full path names it, so no same-named file stands in for it), and an
    absolute path that does not exist is read as a workspace path, as a container's `/app/x.py` is. A `..` path is
    read where it lands, links followed; only one that names no file is looked up by basename. A root at or above HOME
    is never walked: a miss there walks everything."""
    bases, climbs = (root, *extra), ".." in Path(rel).parts
    if rel.startswith(("/", "~/")):
        absolute = Path(rel).expanduser()
        if absolute.is_file():
            if _inside(absolute, bases, as_written=not climbs):
                return absolute, _shown(absolute, root)
            return None, OUTSIDE
        rel = rel.lstrip("~/")
    outside = False
    for base in bases:
        if base.is_dir() and (base / rel).is_file():
            if not climbs or _inside(base / rel, bases, as_written=False):
                return base / rel, _shown(base / rel, root)
            outside = True              # it names a file, just not one a root holds: no same-named file stands in
    if outside:
        return None, OUTSIDE
    name, home = Path(rel).name, core.HOME.resolve()
    has_subpath = "/" in rel and not climbs
    rel_parts = Path(rel).parts
    walk_limit = 64 if has_subpath else 2
    for group in ((root,), tuple(extra)):
        pairs: list[tuple[Path, Path]] = []
        seen_paths: set[Path] = set()
        for b in group:
            if b.is_file():
                found = [b] if b.name == name else []
            elif b.is_dir() and not home.is_relative_to(b.resolve()):
                found = find_named(b, name, limit=walk_limit)
            else:
                found = []
            for h in found:
                if h not in seen_paths:
                    seen_paths.add(h)
                    pairs.append((b, h))
        if len(pairs) == 1:
            return pairs[0][1], _shown(pairs[0][1], root)
        if len(pairs) > 1:
            if has_subpath:
                suffix_hits = [
                    h for b, h in pairs
                    if (h.parts[-len(rel_parts):] == rel_parts if b.is_file()
                        else (b.name, *h.relative_to(b).parts)[-len(rel_parts):] == rel_parts)
                ]
                if len(suffix_hits) == 1:
                    return suffix_hits[0], _shown(suffix_hits[0], root)
            return None, f"AMBIGUOUS (several files named {name})"
    return None, "NO SUCH FILE"


CROSS = " (cross)"            # bridge-panel's name for a role's cross-examination text: `a (cross)` is role `a`
POLARITIES = ("asserts", "contradicts")
# an observation's model-written `id` / `about` reach the shared table and report.md, so only a short token is kept:
# no `|`, backtick or newline can add a row or a heading to what code vouches for
OBS_ID_RE = re.compile(r"[\w.-]{1,32}")
OBS_ABOUT_RE = re.compile(r"(?:[\w-]+/)?[\w.-]{1,32}")


def base_role(role: str) -> tuple[str, str]:
    """(base role, pass) of a text's name: `a` and `a (cross)` are one voice, in its first pass and its cross."""
    return (role[:-len(CROSS)], "cross") if role.endswith(CROSS) else (role, "first")


def _ref(v: object, shape: re.Pattern) -> str | None:
    return v.strip() if isinstance(v, str) and shape.fullmatch(v.strip()) else None


def parse_observations(text: str) -> tuple[list[dict], tuple[int, int] | None]:
    """A role's optional observation block: the LAST fenced json block naming `observations`, as a list of
    {id, anchor, polarity, claim, about}, and the block's span. An entry whose anchor is not one `path:line`, whose
    polarity is not in POLARITIES or whose claim is not non-blank text is skipped; an `id` or `about` that is not a
    short token (OBS_ID_RE / OBS_ABOUT_RE) is dropped to None, the claim kept. A block that does not parse to a list
    is no block — ([], None), so the reply is scanned as ordinary text and keeps its citations. Never refused, never
    re-asked: the block is optional."""
    value, span = last_keyed_block(text, "observations")
    if not isinstance(value, list):
        return [], None
    out = []
    for e in value:
        if not isinstance(e, dict):
            continue
        anchor, claim = e.get("anchor"), e.get("claim")
        if isinstance(anchor, str) and CITE_RE.fullmatch(anchor.strip()) and e.get("polarity") in POLARITIES \
                and isinstance(claim, str) and claim.strip():
            out.append({"id": _ref(e.get("id"), OBS_ID_RE), "anchor": anchor.strip(), "polarity": e["polarity"],
                        "claim": claim, "about": _ref(e.get("about"), OBS_ABOUT_RE)})
    return out, span


def strip_observations(text: str) -> str:
    """The reply as another peer is shown it: without its observation block (the raw text stays on disk)."""
    _, span = parse_observations(text)
    return (text[:span[0]] + text[span[1]:]).strip() if span else text


def explicit_sides(row: dict) -> dict[str, set[str]]:
    """The base roles that, through a block, asserted or contradicted the row. `unknown` is on neither side."""
    return {p: {c["role"] for c in row["claims"] if c["polarity"] == p} for p in POLARITIES}


def verify_citations(workspace: str, texts: dict[str, str], extra: Sequence[Path] = (),
                     observations: dict[str, tuple[list[dict], tuple[int, int] | None]] | None = None) -> list[dict]:
    """Check every `path:line` a role wrote against the workspace — the shared, model-free fact base. `extra` is
    `named_roots(brief, add_dirs)`: the other places the brief pointed the peer at. `observations` holds
    `parse_observations(text)` per role: each entry is an explicit claim on its anchor's row, and that text's scan
    skips the block, so an anchor in it is not counted again. Every other match is a claim of polarity `unknown`
    (the reply line that holds it), unless the same role already made an explicit one there in the same pass. A row is
    a `conflict` when two distinct base roles gave it opposite explicit polarities."""
    root = Path(workspace)
    out: dict[tuple[str, int], dict] = {}
    seen: dict[str, tuple[Path | None, str]] = {}

    def row(rel: str, start: int, role: str) -> dict:
        rel = re.sub(r"^(\./)+", "", rel)          # not lstrip: `.github/…` keeps its dot
        if rel not in seen:
            try:
                seen[rel] = resolve_cited(root, rel, extra)
            except (OSError, RuntimeError):         # before 3.14 is_file() raises on EACCES/EPERM; a symlink loop
                seen[rel] = None, "UNREADABLE"
        f, resolved = seen[rel]
        # key on the RESOLVED path: `cutoff.py:4` and `app/cutoff.py:4` are one line, so the shared record
        # must show one row (two rows read as two pieces of evidence for the same claim)
        key = (resolved if f else rel, start)
        rec = out.setdefault(key, {"cite": f"{resolved if f else rel}:{start}", "roles": [], "as_written": set(),
                                   "status": "", "text": "", "claims": []})
        rec["as_written"].add(rel)
        if role not in rec["roles"]:
            rec["roles"].append(role)
        if rec["status"]:
            return rec
        if f is None:
            rec["status"] = resolved
            return rec
        try:
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            rec["status"] = "UNREADABLE"
            return rec
        if not 1 <= start <= len(lines):
            rec["status"] = f"OUT OF RANGE (file has {len(lines)} lines)"
            return rec
        rec["text"] = lines[start - 1].strip()[:160]
        rec["status"] = "ok" if rec["text"] else "BLANK LINE (wrong anchor?)"
        return rec

    for role, text in texts.items():
        base, pass_ = base_role(role)
        text = text or ""
        obs, span = (observations or {}).get(role) or ([], None)
        for o in obs:
            m = CITE_RE.fullmatch(o["anchor"])
            row(m.group(1), int(m.group(2)), role)["claims"].append(
                {"role": base, "pass": pass_, "polarity": o["polarity"], "claim": o["claim"], "id": o["id"],
                 "about": o["about"]})
        for m in CITE_RE.finditer(text):
            if span and span[0] <= m.start() < span[1]:
                continue
            rec = row(m.group(1), int(m.group(2)), role)
            if not any(c["role"] == base and c["pass"] == pass_ for c in rec["claims"]):
                a, b = text.rfind("\n", 0, m.start()) + 1, text.find("\n", m.end())
                rec["claims"].append({"role": base, "pass": pass_, "polarity": "unknown",
                                      "claim": text[a:b if b >= 0 else None].strip()[:160], "id": None, "about": None})
    rows = []
    for rec in out.values():
        short = sorted(w for w in rec.pop("as_written") if not rec["cite"].startswith(w))
        if short:
            rec["cite"] += f"  (written as {', '.join(short)})"
        sides = explicit_sides(rec)
        # keep both, never vote: a role that contradicts only itself is one voice that changed its mind
        rec["conflict"] = bool(sides["asserts"] and sides["contradicts"]
                               and len(sides["asserts"] | sides["contradicts"]) > 1)
        rows.append(rec)
    return sorted(rows, key=lambda r: (r["status"] == "ok", r["cite"]))


def _label(c: dict) -> str:
    return f"{c['role']}/{c['id']}" if c["id"] else c["role"]


def _shown_claim(c: dict) -> str:
    return _label(c) + (CROSS if c["pass"] == "cross" else "")


def citation_table(rows: list[dict]) -> str:
    if not rows:
        return ""
    bad = [r for r in rows if r["status"] != "ok"]
    head = ("## Verified citations — checked against the files, not by a model\n\n"
            f"{len(rows)} distinct citations, {len(bad)} that do not resolve.\n\n"
            "| citation | cited by | line on disk / problem | claims (role: polarity) |\n|---|---|---|---|\n")
    body = "".join(f"| `{r['cite']}` | {', '.join(r['roles'])} | "
                   f"{'`' + r['text'] + '`' if r['status'] == 'ok' else '**' + r['status'] + '**'} | "
                   + ", ".join(dict.fromkeys(f"{_shown_claim(c)}: {c['polarity']}" for c in r["claims"])) + " |\n"
                   for r in rows)
    return head + body


def about_refs(rows: list[dict]) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """(edges, dangling) as (source `role/id`, target `role/id`, citation): an explicit claim's `about` names another
    observation, `<role>/<id>` or a bare id of its own role. Untrusted model data — listed, never used to merge rows."""
    claims = [(c, r["cite"].split("  ")[0]) for r in rows for c in r["claims"] if c["polarity"] in POLARITIES]
    known = {_label(c) for c, _ in claims if c["id"]}
    edges, dangling = [], []
    for c, cite in claims:
        if c["about"]:
            target = c["about"] if "/" in c["about"] else f"{c['role']}/{c['about']}"
            (edges if target in known else dangling).append((_label(c), target, cite))
    return sorted(edges), sorted(dangling)


def conflict_list(rows: list[dict]) -> str:
    """The report section code writes beside the citation table: conflicting rows, then `about` edges and dangling
    refs. Empty when there is none of the three. Its heading never matches `bridge-fix`'s "Decisions for the user"."""
    conflicted = [r for r in rows if r["conflict"]]
    edges, dangling = about_refs(rows)
    if not (conflicted or edges or dangling):
        return ""

    def said(r: dict, p: str) -> str:
        return "; ".join(f"{_shown_claim(c)} \"{' '.join(c['claim'].split())[:160]}\"" for c in r["claims"]
                         if c["polarity"] == p)

    out = "## Conflicting claims — checked by code\n\n"
    out += ("Conflicting rows (two roles gave one line opposite polarities in their observation blocks — both kept, "
            "never voted):\n" + "".join(f"- `{r['cite'].split('  ')[0]}` — asserts: {said(r, 'asserts')} · "
                                        f"contradicts: {said(r, 'contradicts')}\n" for r in conflicted)
            if conflicted else "Conflicting rows: none.\n")
    if edges:
        out += "\n`about` edges (model-written, never used to merge):\n" + "".join(
            f"- {s} → {t} (`{c}`)\n" for s, t, c in edges)
    if dangling:
        out += "\nDangling `about` refs (name no observation):\n" + "".join(
            f"- {s} → {t} (`{c}`)\n" for s, t, c in dangling)
    return out


def polarity_score(rows: list[dict], role: str) -> tuple[int, int]:
    """(explicit claims, conflicting rows among them) of base role `role`, both passes — the panel ledger row."""
    mine = [r for r in rows if any(c["role"] == role and c["polarity"] in POLARITIES for c in r["claims"])]
    return (sum(1 for r in mine for c in r["claims"] if c["role"] == role and c["polarity"] in POLARITIES),
            sum(1 for r in mine if r["conflict"]))


def cite_score(rows: list[dict], role: str) -> tuple[int, int]:
    """(resolving, total) citations `role` made, in its finding and its cross-examination — the role's evidence rate."""
    names = {role, role + CROSS}
    mine = [r for r in rows if names & set(r["roles"])]
    return sum(1 for r in mine if r["status"] == "ok"), len(mine)


def low_evidence(rows: list[dict], roles: list[str]) -> dict[str, tuple[int, int]]:
    """Roles whose citations mostly did not resolve: at least LOW_EVIDENCE_MIN made, under LOW_EVIDENCE_RATE ok."""
    out = {}
    for role in roles:
        ok, total = cite_score(rows, role)
        if total >= LOW_EVIDENCE_MIN and ok / total < LOW_EVIDENCE_RATE:
            out[role] = (ok, total)
    return out


# the tokens of a `shape:` line a script can check; anything else is a human's call (shape_met returns None).
# table/decision are read with fenced code stripped (a table quoted inside ``` is not the answer) and need a data row
# under the separator (the requested header echoed back with nothing beneath is not one either).
_ROW = r"^[ \t]*\|[^\n]*\|[ \t]*$"
_SEP = r"^[ \t]*\|[ \t:|-]+\|[ \t]*$"
SHAPES: dict[str, re.Pattern] = {
    "table": re.compile(rf"{_ROW}\n{_SEP}\n^[ \t]*\|[^\n]*[A-Za-z0-9][^\n]*\|[ \t]*$", re.M),
    "file:line": CITE_RE,
    "json": re.compile(r"```json\b", re.I),
    "diff": re.compile(r"^(diff --git|--- a/|\+\+\+ b/)", re.M),
    "patch": re.compile(r"^(diff --git|--- a/|\+\+\+ b/)", re.M),
    "decision": re.compile(rf"{_SEP}\n^[ \t]*\|(?:[^|\n]*[A-Za-z0-9][^|\n]*\|){{4}}[ \t]*$", re.M),
    "command": re.compile(r"((^|\n)[ \t]*\$ \S|```(sh|bash|zsh|console)\b|`[a-z][\w.-]*(?: [^`\n]+)+`)", re.I),
}
UNFENCED = ("table", "decision")
NEGATED = re.compile(r"\b(?:no|not|without|never|instead of|rather than)\s+(?:an?\s+|the\s+)?(?P<tok>[\w:-]+)", re.I)
SUPPRESS = {"command": re.compile(r"\boutput\b", re.I)}    # "command output" asks for the output, not a command


def shape_tokens(shape: str) -> list[list[str]]:
    """The checkable tokens of a shape line, as alternatives (split on `or`), each a list of tokens that must all
    hold; negated tokens ("no table") and suppressed ones ("command output") are dropped."""
    negated = {m.group("tok").lower().rstrip("s") for m in NEGATED.finditer(shape)}
    groups = []
    for alt in re.split(r"\bor\b|/", shape, flags=re.I):
        toks = [k for k in SHAPES if re.search(rf"(?<![\w-]){re.escape(k)}s?(?![\w-])", alt, re.I)
                and k.rstrip("s") not in negated and not (k in SUPPRESS and SUPPRESS[k].search(shape))]
        if toks:
            groups.append(toks)
    return groups


def shape_met(shape: str | None, text: str) -> bool | None:
    """Does `text` carry the checkable tokens of `shape` (one alternative when the shape offers several)? None when
    the shape names nothing a script can check."""
    if not shape:
        return None
    groups = shape_tokens(shape)
    if not groups:
        return None
    text = text or ""
    unfenced = re.sub(r"```.*?```", "", text, flags=re.S)
    return any(all(SHAPES[k].search(unfenced if k in UNFENCED else text) for k in g) for g in groups)


# `accept: <criterion>; <criterion>` on a request (docs/PROTOCOL.md §6.3): the reply judges each criterion in a table row
# whose first cell is its number (`2`, `#2`, `2.`, `**2**`) and exactly one other cell reads `met` or `not met`; the
# cells after the verdict are its evidence — a cell before it echoes the criterion, the requester's words, and a
# file:line there proves nothing. Read with fenced code stripped, like a table shape.
ACCEPT_ROW = re.compile(r"^[ \t]*\|[ \t]*\**#?(\d+)\.?\**[ \t]*\|(.*)\|[ \t\r]*$", re.M)
VERDICTS = {"met": True, "not met": False}


def accept_criteria(value: str | None) -> list[str]:
    """The criteria of an `accept:` header value, in order (numbered from 1); empty parts are dropped."""
    return [c.strip() for c in (value or "").split(";") if c.strip()]


def accept_rows(criteria: list[str], text: str) -> dict[int, tuple[bool, str]]:
    """criterion number → (met, evidence) for each row of `text` that judges one of `criteria`; a later row for the
    same number replaces an earlier one. A row with no verdict cell, or more than one, judges nothing."""
    out: dict[int, tuple[bool, str]] = {}
    for m in ACCEPT_ROW.finditer(re.sub(r"```.*?```", "", text or "", flags=re.S)):
        n = int(m.group(1))
        cells = [c.strip() for c in m.group(2).split("|")]
        at = [i for i, c in enumerate(cells) if c.strip("*_` ").lower() in VERDICTS]
        if 1 <= n <= len(criteria) and len(at) == 1:
            out[n] = VERDICTS[cells[at[0]].strip("*_` ").lower()], " | ".join(c for c in cells[at[0] + 1:] if c)
    return out


# a fenced block on its own lines: the opening fence's tag, then the body up to the first closing fence line — matched
# line by line, so the closing fence of an earlier ```bash block never opens the next one
FENCE_RE = re.compile(r"^[ \t]*```[ \t]*([\w-]*)[ \t]*\n(.*?)^[ \t]*```[ \t]*$", re.S | re.M)


def last_keyed_block(text: str, key: str) -> tuple[object, tuple[int, int] | None]:
    """The value under `key` in the LAST fenced json (or untagged) block that names `"key"`, and that block's span.
    The value is None when there is no such block or that block is not a json object with the key: an earlier block
    never stands in for a broken last one. The span is None only when no block names the key."""
    blocks = [m for m in FENCE_RE.finditer(text or "")
              if m.group(1).lower() in ("", "json") and f'"{key}"' in m.group(2)]
    if not blocks:
        return None, None
    last = blocks[-1]
    try:
        obj = json.loads(last.group(2))
    except json.JSONDecodeError:
        obj = None
    return (obj.get(key) if isinstance(obj, dict) else None), last.span()
