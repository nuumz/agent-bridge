"""Provider toolset fingerprinting and per-repository egress/action policy engine.

Inspired by `openbot.run` (`nightly-labs/openbot`) provider-toolset manifests and action governance,
adapted to `agent-bridge`'s zero-daemon, read-only-by-default model.

Optional policy file: `~/.agent-bridge/policy.json` (or `POLICY_PATH` when overridden in tests).
When absent, `evaluate()` returns `(True, "default-allow", {"enforced": False})` so existing `-p`
opt-in egress behavior stays 100% backward-compatible.
"""
from __future__ import annotations

import fnmatch
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

from . import core
from .adapters import ADAPTERS

# Tests may patch `policy.POLICY_PATH` directly, `core.STATE`, `core.HOME`, `runner.RUNS`, or `os.environ["HOME"]`.
POLICY_PATH: Path | None = None
_IMPORT_STATE = core.STATE
_IMPORT_HOME = core.HOME


def policy_file() -> Path:
    if POLICY_PATH is not None:
        return POLICY_PATH
    if os.environ.get("AGENT_BRIDGE_POLICY"):
        return Path(os.environ["AGENT_BRIDGE_POLICY"]).expanduser()
    if core.STATE != _IMPORT_STATE:
        return core.STATE.parent / "policy.json"
    rmod = sys.modules.get("bridgelib.runner")
    if rmod is not None and getattr(rmod, "RUNS", core.RUNS) != core.RUNS:
        return Path(rmod.RUNS).parent / "policy.json"
    if core.HOME != _IMPORT_HOME:
        return core.HOME / ".agent-bridge" / "policy.json"
    return Path(os.environ.get("HOME") or str(core.HOME)) / ".agent-bridge" / "policy.json"


def load_policy() -> dict[str, Any] | None:
    """Load `policy.json` if present. Raises ValueError if malformed JSON (fail-closed on corrupt policy)."""
    p = policy_file()
    if not p.exists() and not p.is_symlink():
        return None
    if not p.is_file():                  # a directory, a dangling link, a fifo: present but unreadable — fail closed
        raise ValueError(f"invalid policy file {p}: not a regular file")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid policy file {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"invalid policy file {p}: top-level JSON value must be an object")
    problem = _shape_error(data)
    if problem:                          # a mistyped rule is ignored by nothing: it denies until it is fixed
        raise ValueError(f"invalid policy file {p}: {problem}")
    return data


_LIST_KEYS = ("allow_peers", "deny_peers", "allow_modes", "deny_modes", "allow_library",
              "allow_remotes", "deny_remotes")
_BOOL_KEYS = ("allow_fetch", "deny_fetch", "allow_remote")


def _rule_error(where: str, rule: Any) -> str:
    if not isinstance(rule, dict):
        return f"{where} must be an object"
    for k in _LIST_KEYS:
        if k in rule and not (isinstance(rule[k], list) and all(isinstance(x, str) for x in rule[k])):
            return f"{where}.{k} must be a list of strings (got {rule[k]!r})"
    for k in _BOOL_KEYS:
        if k in rule and not isinstance(rule[k], bool):
            return f"{where}.{k} must be true or false (got {rule[k]!r})"
    if "max_prompt_bytes" in rule:
        v = rule["max_prompt_bytes"]
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            return f"{where}.max_prompt_bytes must be a non-negative integer (got {v!r})"
    return ""


def _shape_error(data: dict[str, Any]) -> str:
    """The first type error in the policy, or "" — fields this module does not know are left alone."""
    if "defaults" in data and (err := _rule_error("defaults", data["defaults"])):
        return err
    repos = data.get("repos", {})
    if not isinstance(repos, dict):
        return "repos must be an object of path → rule"
    for pat, rule in repos.items():
        if err := _rule_error(f"repos[{pat!r}]", rule):
            return err
    return ""


def _canon_glob_pattern(pat: str) -> str:
    """Canonicalize the non-wildcard directory prefix of a glob so macOS `/var/...` matches `/private/var/...`."""
    idx = min((pat.find(c) for c in "*?[" if c in pat), default=-1)
    if idx <= 0:
        return pat
    prefix_end = pat.rfind(os.sep, 0, idx)
    if prefix_end <= 0:
        return pat
    prefix = pat[:prefix_end]
    rest = pat[prefix_end:]
    if os.path.exists(prefix):
        return os.path.realpath(prefix) + rest
    return pat


def _match_repo_rule(repos: dict[str, Any], workdir: str) -> tuple[str, dict[str, Any]]:
    """Return `(matched_pattern, rule_dict)` with longest canonical prefix or fnmatch match."""
    if not workdir or not isinstance(repos, dict):
        return "", {}
    # Case-folded on purpose: macOS and Windows volumes are case-insensitive, so `-d …/REPO` reaches the same files as
    # `…/repo`; every rule only restricts, so matching both spellings is the side that never leaks.
    canon = os.path.realpath(os.path.expanduser(workdir)).casefold()
    best_key = ""
    best_rule: dict[str, Any] = {}
    best_len = -1
    for pat, rule in repos.items():
        if not isinstance(rule, dict):
            continue
        expanded = os.path.expanduser(str(pat))
        if any(ch in expanded for ch in "*?["):
            cglob = _canon_glob_pattern(expanded)
            if fnmatch.fnmatchcase(canon, cglob.casefold()) or fnmatch.fnmatchcase(canon, expanded.casefold()):
                if len(cglob) > best_len:
                    best_key, best_rule, best_len = pat, rule, len(cglob)
        else:
            rpat = os.path.realpath(expanded).casefold()
            if canon == rpat or canon.startswith(rpat.rstrip(os.sep) + os.sep):
                if len(rpat) > best_len:
                    best_key, best_rule, best_len = pat, rule, len(rpat)
    return best_key, best_rule


def _union_lists(a: Any, b: Any) -> list[str]:
    out: list[str] = []
    for seq in (a, b):
        if isinstance(seq, list):
            for item in seq:
                if isinstance(item, str) and item not in out:
                    out.append(item)
    return out


def evaluate(peer: str, workdir: str, mode: str = "ask", *, allow_fetch: bool = False,
             prompt_bytes: int = 0, remote_node: str | None = None) -> tuple[bool, str, dict[str, Any]]:
    """Evaluate pre-action policy for `(peer, workdir, mode, allow_fetch, prompt_bytes, remote_node)`.

    Returns `(allowed, reason, details)`. Fails closed if `policy.json` exists and is corrupt.
    """
    try:
        pol = load_policy()
    except ValueError as exc:
        return False, str(exc), {"enforced": True, "corrupt": True}

    if pol is None:
        return True, "default-allow", {"enforced": False}

    defaults = pol.get("defaults") if isinstance(pol.get("defaults"), dict) else {}
    matched_repo, repo_rule = _match_repo_rule(pol.get("repos") or {}, workdir)
    merged: dict[str, Any] = {**defaults, **repo_rule}
    # Additive deny lists: a repo rule never silently clears global `defaults.deny_peers` / `defaults.deny_modes`
    deny_peers = _union_lists(defaults.get("deny_peers"), repo_rule.get("deny_peers"))
    deny_modes = _union_lists(defaults.get("deny_modes"), repo_rule.get("deny_modes"))
    deny_remotes = _union_lists(defaults.get("deny_remotes"), repo_rule.get("deny_remotes"))

    details: dict[str, Any] = {
        "enforced": True,
        "matched_repo": matched_repo or None,
        "peer": peer,
        "mode": mode,
        "allow_fetch": allow_fetch,
        "prompt_bytes": prompt_bytes,
    }
    if remote_node:
        details["remote_node"] = remote_node

    allow_peers = merged.get("allow_peers")
    if isinstance(allow_peers, list) and peer not in allow_peers:
        scope = f"repo {matched_repo}" if matched_repo else "defaults"
        return False, f"peer `{peer}` is not in allow_peers ({allow_peers}) for {scope}", details

    if peer in deny_peers:
        scope = f"repo {matched_repo}" if matched_repo else "defaults"
        return False, f"peer `{peer}` is denied by deny_peers for {scope}", details

    if peer == "a2a":
        scope = f"repo {matched_repo}" if matched_repo else "defaults"
        if "*" in deny_remotes or (remote_node and remote_node in deny_remotes):
            target = f"remote `{remote_node}`" if remote_node else "remote egress"
            return False, f"{target} is denied by deny_remotes for {scope}", details
        allow_remotes = merged.get("allow_remotes")
        repo_allow_remotes = repo_rule.get("allow_remotes")
        if isinstance(allow_remotes, list):
            node_ok = ("*" in allow_remotes) or (bool(remote_node) and remote_node in allow_remotes)
            if not node_ok:
                target = f"remote `{remote_node}`" if remote_node else "remote egress"
                return False, f"{target} is not in allow_remotes ({allow_remotes}) for {scope}", details
        # G5 default-deny remote egress: when `allow_remote` resolves to False, only repos that explicitly opt in
        # via `allow_remote: true` or a matching `allow_remotes` list may cross to a remote node.
        explicit_remote_opt_in = (
            repo_rule.get("allow_remote") is True
            or (isinstance(repo_allow_remotes, list)
                and ("*" in repo_allow_remotes or (bool(remote_node) and remote_node in repo_allow_remotes)))
        )
        if merged.get("allow_remote") is False and not explicit_remote_opt_in:
            return (False,
                    f"remote egress (a2a) is denied by default (allow_remote=false) for {scope} — "
                    f"opt this repo in under policy.json repos",
                    details)

    if mode in deny_modes:
        scope = f"repo {matched_repo}" if matched_repo else "defaults"
        return False, f"mode `{mode}` is denied by deny_modes for {scope}", details

    allow_modes = merged.get("allow_modes")
    if isinstance(allow_modes, list) and mode not in allow_modes:
        scope = f"repo {matched_repo}" if matched_repo else "defaults"
        return False, f"mode `{mode}` is not in allow_modes ({allow_modes}) for {scope}", details

    fetch_denied = (merged.get("allow_fetch") is False) or (merged.get("deny_fetch") is True)
    if allow_fetch and fetch_denied:
        scope = f"repo {matched_repo}" if matched_repo else "defaults"
        return False, f"--allow-fetch (live web egress) is denied for {scope}", details

    max_bytes = merged.get("max_prompt_bytes")
    if isinstance(max_bytes, (int, float)) and not isinstance(max_bytes, bool) and max_bytes > 0:
        if prompt_bytes > int(max_bytes):
            return False, f"prompt size ({prompt_bytes} bytes) exceeds max_prompt_bytes ({int(max_bytes)})", details

    return True, "policy-allow", details


def library_allowed(shelf: str, workdir: str) -> tuple[bool, str]:
    """Whether notes of the jotjam `shelf` may go into a peer's prompt for `workdir`. Deny-by-default, unlike
    `evaluate`: only a shelf listed in `allow_library` passes, and a matched repo rule replaces the defaults' list
    as it does `allow_peers` (so `[]` there turns the library off for that repo)."""
    try:
        pol = load_policy()
    except ValueError as exc:
        return False, str(exc)
    if pol is None:
        return False, f"no policy file ({policy_file()}): a shelf goes to a peer only when allow_library lists it"
    defaults = pol.get("defaults") if isinstance(pol.get("defaults"), dict) else {}
    matched_repo, repo_rule = _match_repo_rule(pol.get("repos") or {}, workdir)
    allowed = {**defaults, **repo_rule}.get("allow_library")
    scope = f"repo {matched_repo}" if matched_repo else "defaults"
    if not isinstance(allowed, list) or shelf not in allowed:
        return False, f"shelf `{shelf}` is not in allow_library ({allowed or []}) for {scope}"
    return True, f"allow_library for {scope}"


def remote_guard_active() -> bool:
    """True when `policy.json` enforces default-deny remote egress (`defaults.allow_remote=false` or `a2a` in `defaults.deny_peers`)."""
    try:
        pol = load_policy()
    except ValueError:
        return True  # corrupt policy already fails closed
    if not pol:
        return False
    defaults = pol.get("defaults") if isinstance(pol.get("defaults"), dict) else {}
    if defaults.get("allow_remote") is False:
        return True
    deny_peers = defaults.get("deny_peers")
    return isinstance(deny_peers, list) and "a2a" in deny_peers


def init_remote_guard(allow_repos: list[str] | None = None, *, allow_remotes: list[str] | None = None) -> tuple[Path, dict[str, Any]]:
    """Create or update `policy.json` with G5 default-deny remote egress (`defaults.allow_remote: false`)
    while preserving any existing rules and opting in each repo listed in `allow_repos`."""
    p = policy_file()
    existing = load_policy() if (p.exists() or p.is_symlink()) else None
    data: dict[str, Any] = json.loads(json.dumps(existing)) if existing else {}
    defaults = data.setdefault("defaults", {})
    defaults["allow_remote"] = False
    repos = data.setdefault("repos", {})
    for raw in allow_repos or []:
        canon = os.path.realpath(os.path.expanduser(str(raw)))
        entry = repos.setdefault(canon, {})
        if allow_remotes:
            cur = [r for r in entry.get("allow_remotes", []) if isinstance(r, str)]
            for r in allow_remotes:
                if r not in cur:
                    cur.append(r)
            entry["allow_remotes"] = cur
            entry["allow_remote"] = True
        else:
            entry["allow_remote"] = True
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p, data


def provider_fingerprint(workdir: str = "", blocked: Callable[[str], str | None] | None = None) -> dict[str, dict[str, Any]]:
    """Build a fast local provider-toolset manifest (`openbot.run` style): CLI presence, ACP capability,
    quota block status, and per-repo policy availability."""
    chk_quota = blocked or core.quota_block
    out: dict[str, dict[str, Any]] = {}
    for name, adapter in ADAPTERS.items():
        disabled_reason = core.DISABLED.get(name)
        binary_path = None if adapter.remote else adapter.resolve()
        qblock = chk_quota(name)
        pol_ok, pol_why, _ = evaluate(name, workdir, "ask") if workdir else (True, "default-allow", {})
        ready = (disabled_reason is None) and (adapter.remote or bool(binary_path)) and not qblock and pol_ok
        out[name] = {
            "peer": name,
            "binary": adapter.binary,
            "binary_path": binary_path,
            "installed": True if adapter.remote else bool(binary_path),
            "remote": bool(adapter.remote),
            "acp": name in ("copilot", "agy"),
            "disabled": disabled_reason,
            "quota_blocked": qblock or None,
            "policy_allowed": pol_ok,
            "policy_reason": None if pol_ok else pol_why,
            "ready": ready,
        }
    return out
