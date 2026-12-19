"""A2A transport — the bridge reachable over HTTP as one Agent2Agent (A2A, JSON-RPC 2.0) agent, and a client that
sends a task to any A2A agent. Standard library only; docs/PROTOCOL.md §10.4 is the spec of the mapping.

Inbound (`bridge-a2a serve`): an authenticated client `<name>` (bearer token from state/a2a/clients.json) owns one
board topic `a2a:<name>` and is its leader. `message/send` becomes one board `request` on that topic, addressed to a
family the operator allowed (`--peers`, the egress gate) — a *turn*, queued as a task that only a human's
`bridge-board dispatch` starts; `tasks/get` reads the task's state off the board (submitted · working · completed ·
failed · canceled) and the closing reply is the result; `tasks/cancel` is the requester withdrawing. A client sees
only its own topic, never chooses a directory (the operator's `--dir` is the workspace), and may ask for `write`
only when the operator started the server with `--allow-write`.

Outbound (`bridge-a2a send`, the `a2a` adapter behind `ask-agent a2a`): one `message/send`, then `tasks/get` until a
terminal state, printed as JSON Lines (`card` · `task` per state change · `result`) so the adapter's parse() and a
human read the same stream. The token travels in the environment (AGENT_BRIDGE_A2A_TOKEN), never on a command line.
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import http.client
import json
import os
import queue
import re
import secrets
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import boardlib

from . import acp, evidence, ledger, policy
from .adapters import ADAPTERS
from .core import HOME, STATE, a2a_node_token_var, end_group, peer_env, quota_block, quota_hit, quota_mark

ACP_FAMILIES = acp.ACP_FAMILIES
CONTEXT_SUB_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

A2A_VERSION = "0.3.0"           # the Agent2Agent protocol version the card announces
BRIDGE_VERSION = "1.0"          # this transport's own version (the envelope stays v1: an A2A task is one request)
A2A_DIR = STATE / "a2a"
CLIENTS = A2A_DIR / "clients.json"            # {"<name>": {"sha256", "origin", "expires"?, "cert"?}} — mode 0600
TOKEN_DAYS = 90                               # a client token's life unless `--days` says otherwise (0: no expiry)
SERVER_STATE = A2A_DIR / "server.json"        # the running server: pid, url, families, workdir
REMOTES = A2A_DIR / "remotes.json"            # {node: {"url", "families": [...]}} — outbound; tokens: bridgelib.vault
PAIRINGS = A2A_DIR / "pairings.json"          # {"pending": {sha256(code): {"client", "expires"}}, "fails": n} — 0600
REMOTE_CERTS = A2A_DIR / "remote-certs"       # <host>_<port>.pem: a paired server's certificate, pinned (the only CA);
#                                               <host>_<port>.client.pem / .client.key: this machine's own certificate there
PAIR_TTL, PAIR_MAX_FAILS, FP_LEN = 600, 10, 20  # a code lives 10 min; 10 wrong codes void every pending one; 80-bit pin
LAST_CONTEXT = A2A_DIR / "last-context.json"  # {url: contextId} — what `send --context last` resumes
CARD_PINS = A2A_DIR / "card-pins.json"        # {url: sha256_hex} — TOFU Agent Card pins (mode 0600)
WELL_KNOWN = ("/.well-known/agent-card.json", "/.well-known/agent.json")   # A2A 0.3 name, then the older one
TERMINAL = ("completed", "canceled", "failed", "rejected")
MAX_BODY = 1 << 20
BATCH_MAX = 32                                   # JSON-RPC requests per batch: one 1 MiB batch is not ten thousand sends
CONN_TIMEOUT = 30                                # seconds a connection may stay silent (a half-sent request, an idle keep-alive)
CONTENT_LENGTH = re.compile(r"[0-9]{1,7}")       # a plain decimal: int() would also take "1_0", "+1", " 1"
URL_VAR, TOKEN_VAR, CARD_KEY_VAR = "AGENT_BRIDGE_A2A_URL", "AGENT_BRIDGE_A2A_TOKEN", "AGENT_BRIDGE_A2A_CARD_KEY"
# JSON-RPC 2.0 and A2A error codes
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL = -32700, -32600, -32601, -32602, -32603
TASK_NOT_FOUND, NOT_CANCELABLE, PUSH_UNSUPPORTED, UNSUPPORTED = -32001, -32002, -32003, -32004
# this bridge's own admission refusals (docs/FEDERATION.md §5), only for a send that asked for admission
BUSY, NOT_SERVED = -32010, -32011


class RpcError(Exception):
    """A JSON-RPC / A2A error the server answers with (code, message)."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data

    def as_dict(self) -> dict:
        err = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


class A2AError(Exception):
    """What the client raises: an HTTP failure, an unreachable host, or the server's JSON-RPC error."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class CardTrustError(A2AError):
    """Raised when Agent Card fingerprint, HS256 signature, or TOFU pin fails verification."""


# ----------------------------------------------------------------------------- shapes
def topic_for(client: str) -> str:
    """The client's identity and its topic are the same string: a2a:<name> (boardlib.IDENTITY allows it)."""
    return f"a2a:{client}"


def task_id(topic: str, seq: int) -> str:
    return f"{topic}/{seq}"


def split_task_id(tid: Any) -> tuple[str, int]:
    topic, _, seq = str(tid or "").rpartition("/")
    if not topic or not seq.isdigit():
        raise RpcError(TASK_NOT_FOUND, f"no such task: {tid!r}")
    return topic, int(seq)


def iso(ts: float | None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts else time.time()))


def text_parts(message: Any) -> str:
    """The text of an A2A message: its text parts joined (A2A 0.3 says `kind`, older clients `type`)."""
    if not isinstance(message, dict):
        return ""
    parts = message.get("parts") or []
    return "\n".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)
                     and (p.get("kind") or p.get("type")) == "text" and p.get("text"))


def message(role: str, text: str, message_id: str | None = None, task: str | None = None,
            context: str | None = None) -> dict:
    m: dict = {"kind": "message", "role": role, "parts": [{"kind": "text", "text": text}],
               "messageId": message_id or secrets.token_hex(8)}
    if task:
        m["taskId"] = task
    if context:
        m["contextId"] = context
    return m


def strip_headers(body: str) -> str:
    """The body after its `key: value` header block (boardlib.header reads the block; this returns the rest)."""
    lines = body.splitlines()
    n = len(boardlib.header(body))
    rest = lines[n:]
    while rest and not rest[0].strip():
        rest.pop(0)
    return "\n".join(rest)


def agent_card(name: str, url: str, families: list[str], description: str | None = None,
               auth: bool = True, *, streaming: bool = False, acp_mode: bool = False,
               allow_write: bool = False, has_add_dirs: bool = False) -> dict:
    """The A2A agent card: what this bridge is, where it listens, and the one skill it offers."""
    default_desc = (
        "agent-bridge (ACP runtime): warm persistent ACP sessions "
        f"({', '.join(families)}) with live SSE streaming (message/stream, tasks/resubscribe) and per-client "
        "contextId thread continuity. Read-only by default."
        if acp_mode else
        "agent-bridge: a task sent here becomes a request on the shared board of the coding agents on this "
        "machine, addressed to one of its peer families; a human dispatches it and the peer's reply is the result. "
        f"Families reachable through this card: {', '.join(families)}. Read-only by default."
    )
    card: dict = {
        "name": name,
        "description": description or default_desc,
        "url": url,
        "version": BRIDGE_VERSION,
        "protocolVersion": A2A_VERSION,
        "preferredTransport": "JSONRPC",
        "capabilities": {"streaming": bool(streaming), "pushNotifications": False, "stateTransitionHistory": False},
        # Non-sensitive server capabilities for fail-fast client routing (never exposes local paths)
        "bridge": {
            "families": list(families),
            "allow_write": bool(allow_write),
            "runtime": "acp" if acp_mode else "board",
            "streaming": bool(streaming),
            "extra_read_roots": bool(has_add_dirs),
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [{
            "id": "bridge-request",
            "name": "Ask a peer coding agent on this machine",
            "description": ("One request → one peer run, read-only unless the operator allows writes. Message "
                            "metadata: `to` (one of the families above), `mode` (ask | plan | write), `shape` (what "
                            "the answer must look like: table, file:line, json, diff, decision, command), `accept` "
                            "(optional criteria separated by `;`, each judged met or not met with evidence). The task "
                            "waits in `submitted` until a human dispatches it; poll tasks/get."),
            "tags": ["code-review", "second-opinion", "agent-bridge"] + list(families),
            "examples": ["Review src/payment/ for retry bugs. Answer as file:line findings."],
        }],
    }
    if auth:
        card["securitySchemes"] = {"bearer": {"type": "http", "scheme": "bearer"}}
        card["security"] = [{"bearer": []}]
    return card


# ----------------------------------------------------------------------------- clients (tokens)
CLIENT_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")   # a2a:<name> stays a board identity; no '/' (task ids)
TURN_NAME = re.compile(r"task\d+")                        # a2a:task<N> is the dispatched run of a turn, never a client


def token_hash(token: str) -> str:
    """What the table keeps of a token: its SHA-256. A token is 256 random bits, so a plain hash is not guessable."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _raw_clients(path: Path | None = None) -> dict:
    try:
        data = json.loads((path or CLIENTS).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def client_table(path: Path | None = None) -> dict[str, dict]:
    """clients.json as {name: {"sha256", "origin", "expires", "cert"}}: the token's hash (the token itself is never
    stored), the receiver's ruling on how that client's turns stand (FEDERATION §8.4), the epoch second the token
    stops working (None: never) and the PEM certificate the client is bound to (None: token only; §9). The two older
    forms — the bare token, or {"token", "origin"} — are read as their hash until the next rewrite drops the
    plaintext (`migrate_clients`). A hand-edited entry with an empty token, an unknown origin, or an `expires` /
    `cert` that is not a number / a certificate authenticates nobody. The path is looked up at call time, so a
    test's patched CLIENTS is honoured."""
    out = {}
    for k, v in _raw_clients(path).items():
        v = {"token": v} if isinstance(v, str) else v
        if not isinstance(v, dict):
            continue
        token, digest = v.get("token"), v.get("sha256")
        if isinstance(token, str) and token.strip():
            digest = token_hash(token)
        expires, cert, origin = v.get("expires"), v.get("cert"), v.get("origin", "user")
        if (isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) and origin in ("user", "peer")
                and (expires is None or (isinstance(expires, (int, float)) and not isinstance(expires, bool)))
                and (cert is None or (isinstance(cert, str) and PEM_RE.search(cert)))):
            out[str(k)] = {"sha256": digest, "origin": origin, "expires": expires, "cert": cert}
    return out


def load_clients(path: Path | None = None) -> dict[str, str]:
    """{name: sha256 of its token} — what authentication reads."""
    return {k: v["sha256"] for k, v in client_table(path).items()}


def client_origin(name: str, path: Path | None = None) -> str:
    """How `name`'s turns stand on this board: `peer` when the operator said so (`client add --peer`) — or when the
    client is gone from the table since its token was checked (read twice, so a removal in between fails closed)."""
    return client_table(path).get(name, {}).get("origin", "peer")


def save_clients(clients: dict[str, str | dict], path: Path | None = None) -> None:
    """Write the token table privately: the directory 0700, the file created 0600 (never a window at the umask),
    replaced atomically; a running server reads it again on its next request."""
    path = path or CLIENTS
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, stat.S_IRWXU)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")   # server threads write too
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(clients, indent=2) + "\n")
    os.replace(tmp, path)


def last_context(path: Path | None = None) -> dict[str, str]:
    """{url: contextId} of the last send per remote — `--context last`; anything but an object of strings is nothing."""
    try:
        data = json.loads((path or LAST_CONTEXT).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def remember_context(url: str, context: Any, path: Path | None = None) -> None:
    """Record the context a send got (atomically: parallel runs must not garble the file); None forgets it."""
    path = path or LAST_CONTEXT
    known = last_context(path)
    if isinstance(context, str) and context:
        known[url] = context
    else:
        known.pop(url, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(known, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def canonical_card_bytes(card: dict[str, Any]) -> bytes:
    clean = {k: v for k, v in card.items() if k not in ("fingerprint", "signatures")}
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def card_fingerprint(card: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_card_bytes(card)).hexdigest()


def sign_card(card: dict[str, Any], key: bytes) -> dict[str, Any]:
    canonical = canonical_card_bytes(card)
    out = dict(card)
    out["fingerprint"] = hashlib.sha256(canonical).hexdigest()
    out["signatures"] = [{
        "alg": "HS256",
        "kid": hashlib.sha256(key).hexdigest()[:12],
        "sig": hmac.new(key, canonical, hashlib.sha256).hexdigest(),
    }]
    return out


def verify_card(card: dict[str, Any], url: str = "", card_key: str | None = None,
                pin_tofu: bool = False, pins_path: Path | None = None) -> str:
    """Verify an Agent Card's optional fingerprint, optional HS256 signature, and optional TOFU pin.
    Returns the canonical SHA-256 fingerprint."""
    norm_url = url.rstrip("/")
    canonical = canonical_card_bytes(card)
    fp = hashlib.sha256(canonical).hexdigest()
    declared = card.get("fingerprint")
    if isinstance(declared, str) and declared and not hmac.compare_digest(declared.encode("utf-8"), fp.encode("utf-8")):
        raise CardTrustError(f"{norm_url or 'card'}: agent card fingerprint mismatch (card tampered or malformed)")
    if card_key:
        sigs = card.get("signatures")
        if not isinstance(sigs, list) or not sigs:
            raise CardTrustError(f"{norm_url or 'card'}: missing agent card signature ({CARD_KEY_VAR} is set)")
        expected = hmac.new(card_key.encode("utf-8"), canonical, hashlib.sha256).hexdigest().encode("utf-8")
        valid = any(
            isinstance(s, dict) and s.get("alg") == "HS256" and isinstance(s.get("sig"), str)
            and hmac.compare_digest(s["sig"].encode("utf-8"), expected)
            for s in sigs
        )
        if not valid:
            raise CardTrustError(f"{norm_url or 'card'}: invalid HS256 agent card signature")
    if pin_tofu and norm_url:
        pfile = pins_path or CARD_PINS
        pfile.parent.mkdir(parents=True, exist_ok=True)
        with open(pfile.with_suffix(".lock"), "a+", encoding="utf-8") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            try:
                pins = last_context(pfile)
                prev = pins.get(norm_url)
                if prev and not hmac.compare_digest(prev.encode("utf-8"), fp.encode("utf-8")):
                    raise CardTrustError(
                        f"{norm_url}: agent card fingerprint changed (TOFU mismatch: expected {prev[:12]}, got {fp[:12]})"
                    )
                if not prev:
                    pins[norm_url] = fp
                    save_clients(pins, pfile)
            finally:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
    return fp


def unpin_card(url: str, pins_path: Path | None = None) -> bool:
    """Remove a saved TOFU fingerprint pin for `url`. Returns True if an entry existed."""
    norm_url = url.rstrip("/")
    pfile = pins_path or CARD_PINS
    if not pfile.exists():
        return False
    pfile.parent.mkdir(parents=True, exist_ok=True)
    with open(pfile.with_suffix(".lock"), "a+", encoding="utf-8") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            pins = last_context(pfile)
            if norm_url not in pins and url not in pins:
                return False
            pins.pop(norm_url, None)
            pins.pop(url, None)
            save_clients(pins, pfile)
            return True
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


NODE_NAME = CLIENT_NAME                        # a node is named like a client: it is part of `a2a@<node>` marks


def load_remotes(path: Path | None = None) -> dict[str, dict]:
    """The remotes this machine sends to (docs/FEDERATION.md §6): {node: {"url", "families"}}. An entry without an
    http(s) URL or one family is left out — it could not be sent to. The file holds no secret: a node's token is in
    the macOS Keychain or AGENT_BRIDGE_A2A_TOKEN_<NODE> (bridgelib.vault), never in a file a peer could `cat`."""
    try:
        data = json.loads((path or REMOTES).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out = {}
    for node, r in (data.items() if isinstance(data, dict) else ()):
        if (NODE_NAME.fullmatch(str(node)) and isinstance(r, dict)
                and str(r.get("url", "")).startswith(("http://", "https://"))
                and isinstance(r.get("families"), list) and r["families"]
                and all(isinstance(f, str) and f in boardlib.FAMILIES and f != "a2a" for f in r["families"])):
            out[str(node)] = {"url": r["url"], "families": list(r["families"])}
    return out


def save_remote(node: str, url: str, families: list[str], path: Path | None = None) -> None:
    if not NODE_NAME.fullmatch(node or ""):
        raise ValueError(f"a node name is a lowercase slug like laptop or build-box (got {node!r})")
    if not url.startswith(("http://", "https://")):
        raise ValueError("a remote needs an http(s) URL")
    if "@" in urllib.parse.urlsplit(url).netloc:
        raise ValueError("the URL carries credentials — the token goes in the environment, never in the URL")
    bad = [f for f in families if f not in boardlib.FAMILIES or f == "a2a"]
    if not families or bad:
        raise ValueError(f"families must be local families of the remote (got {families})")
    remotes = load_remotes(path)
    clash = [n for n in remotes if n != node and a2a_node_token_var(n) == a2a_node_token_var(node)]
    if clash:              # box-a and box_a share AGENT_BRIDGE_A2A_TOKEN_BOX_A: one's token would go to the other
        raise ValueError(f"{node!r} and {clash[0]!r} would share {a2a_node_token_var(node)} — pick another name")
    remotes[node] = {"url": url.rstrip("/"), "families": families}
    save_clients(remotes, path or REMOTES)


def drop_remote(node: str, path: Path | None = None) -> bool:
    """Forget a remote, and the certificate pinned for its address: nothing it was trusted for outlives it."""
    remotes = load_remotes(path)
    gone = remotes.pop(node, None)
    if gone is None:
        return False
    save_clients(remotes, path or REMOTES)
    pin = pinned_cert_path(gone["url"])
    if gone["url"].startswith("https://") and not any(pinned_cert_path(r["url"]) == pin for r in remotes.values()):
        for f in (pin, *client_cert_paths(gone["url"])):
            f.unlink(missing_ok=True)
    return True


# ----------------------------------------------------------------------------- pairing (docs/FEDERATION.md §9)
PEM_RE = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)


def cert_fingerprint(pem: str) -> str:
    """SHA-256 of the (first, the leaf of a full chain) certificate's DER, hex — what a pairing string pins (its first
    FP_LEN digits)."""
    m = PEM_RE.search(pem or "")
    if not m:
        raise ValueError("no PEM certificate")
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(m.group(0))).hexdigest()


def _pairing_lock():
    A2A_DIR.mkdir(parents=True, exist_ok=True)
    return open(A2A_DIR / ".pairings.lock", "a")


def _load_pairings() -> dict:
    try:
        data = json.loads(PAIRINGS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    pending = data.get("pending") if isinstance(data, dict) else None
    now = time.time()
    return {"pending": {k: v for k, v in (pending or {}).items()
                        if isinstance(v, dict) and isinstance(v.get("expires"), (int, float)) and v["expires"] > now},
            "fails": int(data.get("fails", 0)) if isinstance(data, dict) else 0}


def self_signed(cert: Path, key: Path, cn: str, days: int, san: str | None = None) -> None:
    """A self-signed certificate and its key (RSA 2048, the key 0600), made by openssl. FileNotFoundError without
    openssl; ValueError with openssl's own words when it fails."""
    cnf = cert.with_name(f"{cert.name}.cnf")     # -config/-extensions, not -addext: stock macOS LibreSSL lacks -addext
    ext = f"subjectAltName={san}" if san else "basicConstraints=CA:FALSE"
    cnf.write_text(f"[req]\ndistinguished_name=dn\n[dn]\n[ext]\n{ext}\n", encoding="utf-8")
    try:
        made = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", str(days),
                               "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={cn}",
                               "-config", str(cnf), "-extensions", "ext"], capture_output=True, text=True)
    finally:
        cnf.unlink(missing_ok=True)
    if made.returncode != 0:
        raise ValueError(made.stderr.strip()[:300])
    os.chmod(key, stat.S_IRUSR | stat.S_IWUSR)


def pair_start(client: str, ttl: int = PAIR_TTL, peer: bool | None = None, days: int = TOKEN_DAYS) -> str:
    """A one-time code that, presented once within `ttl` seconds over the server's TLS, issues `client` a token
    (`peer`: its origin, None keeps an existing client's; `days`: the token's life, 0 for no expiry). Only its hash
    is stored. 8 characters from a 31-symbol alphabet without look-alikes (~39.6 bits), shown as XXXX-XXXX."""
    if not CLIENT_NAME.fullmatch(client or "") or TURN_NAME.fullmatch(client):
        raise ValueError(f"a client name is a lowercase slug like laptop (got {client!r})")
    code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(8))
    with _pairing_lock() as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        data = _load_pairings()
        data["pending"][hashlib.sha256(code.encode()).hexdigest()] = {"client": client, "peer": peer, "days": days,
                                                                      "expires": int(time.time()) + ttl}
        save_clients(data, PAIRINGS)
    return f"{code[:4]}-{code[4:]}"


def pair_claim(code: str) -> tuple[str, bool | None, int]:
    """(client name, its origin, its token's days) a valid, unexpired, unused code was issued for — consumed. Each wrong code counts; at
    PAIR_MAX_FAILS every pending code is void (a guesser gets 10 tries at ~40 bits, then nothing to guess); a good one
    resets the count. Anyone who reaches the port can spend those 10 tries: pairing can be denied, never forced."""
    digest = hashlib.sha256(re.sub(r"[^A-Z0-9]", "", (code or "").upper()).encode()).hexdigest()
    with _pairing_lock() as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        data = _load_pairings()
        hit = next((k for k in data["pending"] if hmac.compare_digest(k, digest)), None)
        if hit is None:
            data["fails"] += 1
            if data["fails"] >= PAIR_MAX_FAILS:
                data = {"pending": {}, "fails": 0}
            save_clients(data, PAIRINGS)
            raise RpcError(INVALID_PARAMS, "no such pairing code (or it expired) — ask for a new one")
        entry = data["pending"].pop(hit)
        data["fails"] = 0
        save_clients(data, PAIRINGS)
    days = entry.get("days")                         # a code issued before tokens expired carries none
    return entry["client"], entry.get("peer"), days if isinstance(days, int) and days >= 0 else TOKEN_DAYS


def lan_ip() -> str | None:
    """This machine's address on its default route (a UDP connect sends no packet), or None offline."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))                  # TEST-NET-1: never routed, only used to pick the interface
        ip = s.getsockname()[0]
        return None if ip.startswith(("0.", "127.")) else ip
    except OSError:
        return None
    finally:
        s.close()


def pinned_cert_path(url: str) -> Path:
    parts = urllib.parse.urlsplit(url)
    return REMOTE_CERTS / f"{parts.hostname}_{parts.port or 443}.pem"


def client_cert_paths(url: str) -> tuple[Path, Path]:
    """(certificate, key) this machine presents to the paired server at `url` — made by `pair`, beside the pin."""
    pin = pinned_cert_path(url)
    return pin.with_suffix(".client.pem"), pin.with_suffix(".client.key")


def pair_with(pairing: str, timeout: float = 15) -> dict:
    """Client side of `bridge-a2a pair`: `a2a://host:port/CODE#FINGERPRINT`. Fetch the server's certificate, refuse
    unless its SHA-256 starts with FINGERPRINT (a man in the middle presents another), pin it as the only CA for that
    host, then trade the code — and a certificate made here, whose key never leaves this machine — for a token over
    TLS verified against the pin. → {"url", "token", "client", "families", "name", "expires", "bound"}; the token is
    the caller's to keep (never written here). `bound`: the server tied the client to that certificate, so the token
    works only on a connection made with its key; False when openssl is missing here or the server is an older one —
    then no client certificate is kept and the token alone is the client."""
    m = re.fullmatch(r"a2a://([^/:#\s]+):(\d{1,5})/([A-Za-z0-9-]{8,9})#([0-9a-f]{%d})" % FP_LEN, (pairing or "").strip())
    if not m:
        raise A2AError("a pairing string looks like a2a://192.168.1.35:8411/ABCD-EFGH#<20 hex digits>")
    host, port, code, fp = m.group(1), int(m.group(2)), m.group(3), m.group(4)
    try:
        pem = ssl.get_server_certificate((host, port), timeout=timeout)
    except (OSError, ssl.SSLError) as exc:
        raise A2AError(f"cannot reach https://{host}:{port}: {exc}") from exc
    if not hmac.compare_digest(cert_fingerprint(pem)[:FP_LEN], fp):
        raise A2AError(f"the certificate at {host}:{port} is not the one the pairing string names — someone may be "
                       "between you and the server; nothing was sent")
    url = f"https://{host}:{port}"
    cert = pinned_cert_path(url)
    cert.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(cert.parent, stat.S_IRWXU)              # the client key is made in here: never a window at the umask
    # the new pin replaces an earlier one only once the pairing succeeded: a mistyped or expired code, or a stranger's
    # string, never removes or swaps the certificate this host is already trusted by
    trial = cert.with_name(f"{cert.name}.{os.getpid()}.trial")
    trial.write_text(pem, encoding="utf-8")
    mine, mine_key = client_cert_paths(url)
    new, new_key = (f.with_name(f"{f.name}.{os.getpid()}.trial") for f in (mine, mine_key))
    send = {"code": code}
    # one certificate per server address, shared by every node name paired with it: a later pairing sends the one
    # already there, so an earlier node's binding keeps its key (`remote remove` of the last node drops it)
    # (a file that is no certificate — edited by hand — counts as none: a new pair replaces it)
    have = mine.is_file() and mine_key.is_file() and bool(PEM_RE.search(mine.read_text(errors="replace")))
    try:
        if not have:
            self_signed(new, new_key, "agent-bridge client", 3650)   # the token's expiry ends a pairing, not this
        send["cert"] = (mine if have else new).read_text(encoding="utf-8")
    except (OSError, ValueError):                     # no openssl here: the server issues a token-only client
        pass
    req = urllib.request.Request(url + "/pair", data=json.dumps(send).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        try:
            # no client certificate on this one call: the server does not know it yet and would refuse the handshake
            with _pinned_opener(trial).open(req, timeout=timeout) as r:  # noqa: S310 — verified against the pin only
                out = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise A2AError(f"{url} refused the pairing code ({exc.code}) — ask for a new one") from exc
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise A2AError(f"{url}: pairing failed: {exc}") from exc
        if not isinstance(out, dict) or not isinstance(out.get("token"), str):
            raise A2AError(f"{url}: the pairing answer has no token")
        os.replace(trial, cert)
        bound = "cert" in send and out.get("cert") == cert_fingerprint(send["cert"])
        if bound and not have:
            os.replace(new_key, mine_key)
            os.replace(new, mine)
        elif not bound:                               # the new token is not bound: an older certificate must not be
            mine.unlink(missing_ok=True)              # presented with it (a restarted server would refuse the handshake)
            mine_key.unlink(missing_ok=True)
    finally:
        for f in (trial, new, new_key):
            f.unlink(missing_ok=True)
    expires = out.get("expires")                      # a server's word: anything but a number is no expiry to show
    return {"url": url, "bound": bound, "expires": expires if isinstance(expires, (int, float)) else None,
            **{k: out.get(k) for k in ("token", "client", "families", "name")}}


def stored_clients(path: Path | None = None) -> dict[str, dict]:
    """The table in its stored form — hashes only, unset fields left out — for a rewrite (`add`, `remove`) that must
    keep every other client as it is."""
    return {k: {f: x for f, x in v.items() if x is not None} for k, v in client_table(path).items()}


def migrate_clients(path: Path | None = None) -> bool:
    """Rewrite a table that still holds a token in clear (the forms before hashing) as hashes; True when it did.
    `serve` calls it, so a plaintext token does not outlive the next start."""
    A2A_DIR.mkdir(parents=True, exist_ok=True)
    with open(A2A_DIR / ".clients.lock", "a") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        if not any(isinstance(v, str) or (isinstance(v, dict) and "token" in v) for v in _raw_clients(path).values()):
            return False
        save_clients(stored_clients(path), path)
    return True


def add_client(name: str, path: Path | None = None, peer: bool | None = None, cert: str | None = None,
               days: int = TOKEN_DAYS) -> str:
    """A new bearer token for `name` — a lowercase slug (letters, digits, `.`, `_`, `-`), so that a2a:<name> is a
    valid board identity and `<topic>/<seq>` task ids stay unambiguous — and never `task<N>`, the identity of a
    dispatched turn run (`a2a:task<N>`), which would let a client answer as the bridge's own run. Only its hash is
    kept; it stops working after `days` (0: never). `peer` None keeps an existing client's origin (a rotation never
    promotes a `peer` client to `user`); `cert` None keeps the certificate the client is bound to, "" unbinds it, a
    PEM binds it (pairing: whatever the client sent). Read-modify-write under a lock: the server's pairing threads
    and the CLI may add at once."""
    if not CLIENT_NAME.fullmatch(name or ""):
        raise ValueError(f"a client name is a lowercase slug like laptop or bob.example (got {name!r})")
    if TURN_NAME.fullmatch(name):
        raise ValueError(f"{name!r} is the name of a dispatched turn run (a2a:{name}); pick another")
    boardlib.identity(topic_for(name), "client name")
    A2A_DIR.mkdir(parents=True, exist_ok=True)
    with open(A2A_DIR / ".clients.lock", "a") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        was = client_table(path).get(name, {})
        if peer is None:
            peer = was.get("origin") == "peer"
        clients = stored_clients(path)
        token = secrets.token_urlsafe(32)
        clients[name] = {"sha256": token_hash(token), "origin": "peer" if peer else "user"}
        if days > 0:
            clients[name]["expires"] = int(time.time()) + days * 86400
        if cert if cert is not None else was.get("cert"):
            clients[name]["cert"] = cert or was["cert"]
        save_clients(clients, path)
    return token


def authenticate(header: str | None, clients: dict[str, str]) -> str | None:
    """The client name a `Authorization: Bearer <token>` header proves against {name: sha256 of its token}, or None."""
    if not header or not header.lower().startswith("bearer "):
        return None
    given = header[7:].strip()
    if not given:
        return None
    digest = token_hash(given).encode()
    for name, known in clients.items():
        if known and hmac.compare_digest(digest, known.encode()):
            return name
    return None


def admit_client(header: str | None, peer_der: bytes | None, path: Path | None = None) -> tuple[str | None, str]:
    """(client, "") for a request that proves who it is, else (None, why). Three checks, all from the table as it is
    now: the bearer token's hash; the token's expiry; and — for a client bound to a certificate at pairing — that
    this TLS connection was made with that certificate's key (`peer_der`: what the handshake verified). A token
    alone, copied from anywhere, is not that client."""
    table = client_table(path)
    name = authenticate(header, {k: v["sha256"] for k, v in table.items()})
    if name is None:
        return None, "unauthorized: Authorization: Bearer <token> (bridge-a2a client add <name>)"
    entry = table[name]
    if entry["expires"] is not None and entry["expires"] <= time.time():
        return None, "unauthorized: this token has expired — ask for a new invite and pair again"
    if entry["cert"] and not (peer_der and hmac.compare_digest(hashlib.sha256(peer_der).hexdigest(),
                                                               cert_fingerprint(entry["cert"]))):
        return None, "unauthorized: this client is bound to a certificate this connection did not present — pair again"
    return name, ""


def client_bound(name: str, path: Path | None = None) -> bool:
    """`name` is bound to a certificate (read again: a client removed since its token was checked is not)."""
    return bool(client_table(path).get(name, {}).get("cert"))


# ----------------------------------------------------------------------------- server: board mapping
class Config:
    def __init__(self, name: str, url: str, families: list[str], workdir: str, clients: dict[str, str],
                 allow_write: bool = False, max_block: int = 60, *,
                 acp_engine: AcpEngine | None = None, card_key: str | None = None,
                 add_dirs: list[str] | None = None, streaming: bool = True):
        self.name, self.url, self.families, self.workdir = name, url, list(families), str(workdir)
        self.clients, self.allow_write, self.max_block = dict(clients), allow_write, max_block   # clients: at start;
        # the handler authenticates against the table per request, so `client add|remove` need no restart
        self.tls = False                                 # set by make_server: this server speaks TLS itself
        self.acp_engine = acp_engine
        self.card_key = card_key
        self.add_dirs = [str(Path(d).expanduser().resolve()) for d in (add_dirs or [])]
        self.streaming = bool(streaming or acp_engine is not None)


class TaskStream:
    """Thread-safe SSE event buffer + live condition for one A2A task (`a2a:<client>/<seq>`)."""

    def __init__(self, tid_str: str, context_id: str):
        self.tid_str = tid_str
        self.context_id = context_id
        self._cond = threading.Condition()
        self.events: list[dict[str, Any]] = []
        self.done = False
        self.final_state: str | None = None
        self.metadata: dict[str, Any] = {}

    def emit_chunk(self, text: str) -> None:
        if not text:
            return
        with self._cond:
            if self.done:
                return
            self.events.append({
                "kind": "artifact-update",
                "taskId": self.tid_str,
                "contextId": self.context_id,
                "artifact": {"artifactId": f"{self.tid_str}/reply", "parts": [{"kind": "text", "text": text}]},
            })
            self._cond.notify_all()

    def emit_status(self, state: str, *, final: bool = False, text: str = "", note: str = "",
                    metadata: dict[str, Any] | None = None) -> None:
        with self._cond:
            if self.done:
                return
            st: dict[str, Any] = {"state": state, "timestamp": iso(None)}
            if note:
                st["message"] = message("agent", note, task=self.tid_str, context=self.context_id)
            ev: dict[str, Any] = {
                "kind": "status-update",
                "taskId": self.tid_str,
                "contextId": self.context_id,
                "status": st,
                "final": bool(final),
            }
            if state == "completed" and text:
                ev["artifact"] = {"artifactId": f"{self.tid_str}/reply", "parts": [{"kind": "text", "text": text}]}
            if metadata:
                self.metadata = dict(metadata)
                ev["metadata"] = dict(metadata)
            elif self.metadata:
                ev["metadata"] = dict(self.metadata)
            self.events.append(ev)
            if final or state in STOP_STATES:
                self.done = True
                self.final_state = state
            self._cond.notify_all()

    def wait(self, timeout: float) -> bool:
        end = time.time() + max(0.0, timeout)
        with self._cond:
            while not self.done:
                left = end - time.time()
                if left <= 0:
                    return False
                self._cond.wait(timeout=left)
            return True

    def subscribe(self, deadline: float, keepalive: float = 15.0):
        idx = 0
        last_sent = time.monotonic()
        while True:
            with self._cond:
                while idx >= len(self.events) and not self.done:
                    left = deadline - time.time()
                    if left <= 0:
                        return
                    if keepalive > 0 and (time.monotonic() - last_sent) >= keepalive:
                        break
                    self._cond.wait(timeout=min(left, 1.0))
                batch = self.events[idx:]
                idx = len(self.events)
                finished = self.done
            if batch:
                for ev in batch:
                    yield ev
                last_sent = time.monotonic()
            elif not finished and keepalive > 0 and (time.monotonic() - last_sent) >= keepalive:
                yield None
                last_sent = time.monotonic()
            if finished:
                return
            if time.time() >= deadline:
                return


class _Slot:
    """One pooled warm ACP session keyed by `(client, family, mode, model, context_id)`."""

    def __init__(self, key: tuple[str, str, str, str, str], client: str, family: str, mode: str,
                 model: str | None, context_id: str):
        self.key = key
        self.client = client
        self.family = family
        self.mode = mode
        self.model = model
        self.context_id = context_id
        self.lock = threading.Lock()
        self.peer: acp.AcpPeer | None = None
        self.acp_session: str | None = None
        self.bootstrapped = False
        self.busy = False
        self.closed = False
        self.last_used = time.monotonic()
        self.active_stream: TaskStream | None = None

    def emit_chunk(self, text: str) -> None:
        s = self.active_stream
        if s is not None:
            s.emit_chunk(text)


class AcpEngine:
    """Manages warm persistent ACP peers (`copilot --acp`, `agy acp`) behind `bridge-a2a serve --acp`."""

    def __init__(self, workdir: str, families: list[str], *, allow_write: bool = False,
                 add_dirs: list[str] | None = None, idle_ttl: int = 900, max_sessions: int = 8,
                 max_concurrent: int = 2, turn_timeout: int = 890):
        self.workdir = str(Path(workdir).resolve())
        self.families = list(families)
        self.allow_write = allow_write
        self.add_dirs = [str(Path(d).expanduser().resolve()) for d in (add_dirs or ())]
        self.idle_ttl = max(0, int(idle_ttl))
        self.max_sessions = max(1, int(max_sessions))
        self.max_concurrent = max(1, int(max_concurrent))
        self.turn_timeout = max(5, int(turn_timeout))
        self._lock = threading.Lock()
        self._slots: dict[tuple[str, str, str, str, str], _Slot] = {}
        self._saved_sessions: dict[tuple[str, str, str], str] = {}
        self._inflight_count: dict[str, int] = {f: 0 for f in self.families}
        self._semaphores: dict[str, threading.Semaphore] = {
            f: threading.Semaphore(self.max_concurrent) for f in self.families
        }
        self._streams: dict[str, TaskStream] = {}
        self._task_contexts: dict[str, str] = {}
        self._task_meta: dict[str, dict[str, Any]] = {}
        self._cancelled: set[str] = set()
        self._inflight_peer: dict[str, acp.AcpPeer] = {}
        self._stop_event = threading.Event()
        self._closed = False
        self._reaper = threading.Thread(target=self._reap_loop, daemon=True)
        self._reaper.start()

    def is_busy(self, family: str) -> bool:
        with self._lock:
            return self._inflight_count.get(family, 0) >= self.max_concurrent

    def context_for(self, tid_str: str) -> str | None:
        with self._lock:
            return self._task_contexts.get(tid_str)

    def meta_for(self, tid_str: str) -> dict[str, Any] | None:
        with self._lock:
            m = self._task_meta.get(tid_str)
            return dict(m) if m else None

    def get_stream(self, tid_str: str) -> TaskStream | None:
        with self._lock:
            return self._streams.get(tid_str)

    def _close_slot(self, slot: _Slot) -> None:
        slot.closed = True
        peer = slot.peer
        slot.peer = None
        if peer is not None:
            try:
                peer.close()
            except OSError:
                pass
            end_group(peer.proc, 5)

    def _reap_locked(self) -> list[_Slot]:
        now_m = time.monotonic()
        drop: list[_Slot] = []
        for k, slot in list(self._slots.items()):
            if slot.busy:
                continue
            if (now_m - slot.last_used) >= self.idle_ttl:
                self._slots.pop(k, None)
                drop.append(slot)
        if len(self._slots) > self.max_sessions:
            unlocked = sorted(
                (s for s in self._slots.values() if not s.busy),
                key=lambda s: s.last_used,
            )
            excess = len(self._slots) - self.max_sessions
            for slot in unlocked[:excess]:
                self._slots.pop(slot.key, None)
                drop.append(slot)
        return drop

    def reap_idle(self) -> int:
        with self._lock:
            to_close = self._reap_locked()
        for slot in to_close:
            self._close_slot(slot)
        return len(to_close)

    def _reap_loop(self) -> None:
        while not self._stop_event.is_set():
            wait_s = min(30.0, max(0.5, float(self.idle_ttl))) if self.idle_ttl > 0 else 1.0
            if self._stop_event.wait(timeout=wait_s):
                break
            self.reap_idle()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            slots = list(self._slots.values())
            self._slots.clear()
        self._stop_event.set()
        for slot in slots:
            self._close_slot(slot)

    def cancel_task(self, tid_str: str) -> None:
        with self._lock:
            self._cancelled.add(tid_str)
            peer = self._inflight_peer.get(tid_str)
            stream = self._streams.get(tid_str)
        if peer is not None:
            try:
                peer.cancel()
            except (OSError, ValueError):
                pass
        if stream is not None and not stream.done:
            stream.emit_status("canceled", final=True, note="canceled by client")

    def _remember_meta(self, tid_str: str, meta: dict[str, Any]) -> None:
        with self._lock:
            self._task_meta[tid_str] = dict(meta)
            while len(self._task_meta) > 512:
                self._task_meta.pop(next(iter(self._task_meta)))

    def start_turn(self, *, client: str, topic: str, tid: int, seq: int, task_id_int: int,
                   task_origin: str, requested_by: str, family: str, mode: str, model: str | None,
                   shape: str, accept: str, text: str, context_id: str, client_origin_type: str,
                   add_dirs: list[str] | None = None) -> TaskStream:
        tid_str = task_id(topic, seq)
        stream = TaskStream(tid_str, context_id)
        stream.emit_status("submitted", final=False)
        with self._lock:
            self._streams[tid_str] = stream
            while len(self._streams) > 256:
                self._streams.pop(next(iter(self._streams)))
            self._task_contexts[tid_str] = context_id
            while len(self._task_contexts) > 512:
                self._task_contexts.pop(next(iter(self._task_contexts)))
            self._inflight_count[family] = self._inflight_count.get(family, 0) + 1
            if family not in self._semaphores:
                self._semaphores[family] = threading.Semaphore(self.max_concurrent)
        t = threading.Thread(
            target=self._run_task,
            kwargs={
                "client": client,
                "topic": topic,
                "tid": tid,
                "seq": seq,
                "tid_str": tid_str,
                "task_id_int": task_id_int,
                "task_origin": task_origin,
                "requested_by": requested_by,
                "family": family,
                "mode": mode,
                "model": model,
                "shape": shape,
                "accept": accept,
                "text": text,
                "context_id": context_id,
                "client_origin_type": client_origin_type,
                "add_dirs": list(self.add_dirs) if add_dirs is None else list(add_dirs),
                "stream": stream,
            },
            daemon=True,
        )
        t.start()
        return stream

    def _acquire_slot(self, client: str, family: str, mode: str, model: str | None, context_id: str) -> _Slot | None:
        key = (client, family, mode, model or "", context_id)
        while True:
            with self._lock:
                if self._closed:
                    return None
                to_close = self._reap_locked()
                slot = self._slots.get(key)
                if slot is None:
                    slot = _Slot(key, client, family, mode, model, context_id)
                    self._slots[key] = slot
            for old in to_close:
                self._close_slot(old)
            slot.lock.acquire()
            with self._lock:
                if self._closed:
                    slot.lock.release()
                    return None
                if not slot.closed and self._slots.get(key) is slot:
                    slot.busy = True
                    slot.last_used = time.monotonic()
                    return slot
            slot.lock.release()

    def _fail_task(self, conn, tid: int, seq: int, tid_str: str, task_id_int: int, run_id: str,
                   topic: str, client: str, stream: TaskStream, reason: str,
                   extra_body: str = "", asked: str | None = None,
                   meta_usage: dict[str, Any] | None = None) -> None:
        if meta_usage:
            self._remember_meta(tid_str, {"usage": meta_usage})
        still_open = conn.execute(
            f"SELECT 1 FROM messages m WHERE m.topic_id=? AND m.seq=? AND {boardlib.OPEN_REQUEST}",
            (tid, seq),
        ).fetchone() is not None
        if still_open:
            body = f"missing: an answer — {reason}" + (f"\n\n{extra_body}" if extra_body else "")
            try:
                boardlib.post(conn, tid, run_id, body, "blocked", reply_to=seq, to=topic)
            except boardlib.BoardError:
                with boardlib.tx(conn):
                    conn.execute(
                        "UPDATE tasks SET status='failed', result=?, updated_at=?, lease_until=NULL "
                        "WHERE id=? AND status IN ('queued','claimed')",
                        (reason[:4000], boardlib.now(), task_id_int),
                    )
        if asked:
            boardlib.mark_asked(conn, task_id_int, run_id, asked)
        try:
            view = task_view(conn, client, topic, seq, acp_engine=self)
            view_meta = view.get("metadata")
            note = ((view.get("status") or {}).get("message") and text_parts(view["status"]["message"])) or reason
        except RpcError:
            view_meta = {"usage": meta_usage} if meta_usage else None
            note = reason
        stream.emit_status("failed", final=True, note=note, metadata=view_meta)

    def _run_task(self, *, client: str, topic: str, tid: int, seq: int, tid_str: str,
                  task_id_int: int, task_origin: str, requested_by: str, family: str, mode: str,
                  model: str | None, shape: str, accept: str, text: str, context_id: str,
                  client_origin_type: str, add_dirs: list[str] | None = None, stream: TaskStream) -> None:
        import argparse as _argparse
        from . import judge, runner

        t0 = time.monotonic()
        run_id = f"{family}:task{task_id_int}"
        sem = self._semaphores[family]
        sem_acquired = False
        slot: _Slot | None = None
        peer_pid_registered: int | None = None
        final_rc = 1
        acp_sid: str | None = None
        usage_meta: dict[str, Any] = {}
        conn = boardlib.connect()
        try:
            with self._lock:
                cancelled_early = tid_str in self._cancelled or self._closed
            if cancelled_early:
                stream.emit_status("canceled", final=True, note="canceled")
                return

            with boardlib.tx(conn):
                claimed = conn.execute(
                    "UPDATE tasks SET status='claimed', claimed_by=?, claimed_at=?, lease_until=?, updated_at=? "
                    "WHERE id=? AND status='queued' RETURNING id",
                    (run_id, boardlib.now(), boardlib.now() + boardlib.LEASE_S, boardlib.now(), task_id_int),
                ).fetchone()
            if claimed is None:
                stream.emit_status("canceled", final=True, note="canceled before start")
                return
            stream.emit_status("working", final=False)

            blocked_msg = quota_block(family)
            if blocked_msg:
                self._fail_task(conn, tid, seq, tid_str, task_id_int, run_id, topic, client, stream, blocked_msg)
                return

            pol_ok, pol_why, _ = policy.evaluate(family, self.workdir, mode, prompt_bytes=len(text.encode("utf-8")))
            if not pol_ok:
                self._fail_task(conn, tid, seq, tid_str, task_id_int, run_id, topic, client, stream,
                                f"policy denied: {pol_why}")
                return

            if mode == "write" and client_origin_type == "peer":
                pol_j_ok, pol_j_why, _ = policy.evaluate("claude", self.workdir, "ask")
                if not pol_j_ok:
                    self._fail_task(conn, tid, seq, tid_str, task_id_int, run_id, topic, client, stream,
                                    f"policy judge unavailable: policy denied claude ({pol_j_why})")
                    return
                fb = tuple(f for f in getattr(self, "families", ()) if f != "claude")
                dec = judge.run(text, "dispatch", {"task": task_id_int}, fallback_peers=fb)
                if not dec.allow:
                    self._fail_task(conn, tid, seq, tid_str, task_id_int, run_id, topic, client, stream,
                                    f"policy judge denied write ({dec.reason})")
                    return

            sem.acquire()
            sem_acquired = True

            with self._lock:
                if tid_str in self._cancelled or self._closed:
                    stream.emit_status("canceled", final=True, note="canceled")
                    return

            slot = self._acquire_slot(client, family, mode, model, context_id)
            if slot is None:
                stream.emit_status("canceled", final=True, note="server closed")
                return
            opts = _argparse.Namespace(
                mode=mode,
                model=model or "",
                add_dir=list(self.add_dirs if add_dirs is None else add_dirs),
                deny=[],
                board=False,
                worktree=None,
                dir=self.workdir,
                discard_ok=False,
                depth="",
            )
            base_argv, read_roots, acp_mode, acp_model, acp_effort = acp.build_acp_launch(
                family, ADAPTERS[family], opts
            )
            safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{client}_{family}_{context_id}")[:80]
            log_path = A2A_DIR / "acp" / f"{safe_slug}.jsonl"
            err_path = A2A_DIR / "acp" / f"{safe_slug}.err"

            resumed = False
            if slot.peer is not None and slot.peer.proc.poll() is not None:
                self._close_slot(slot)
                slot.closed = False

            if slot.peer is None:
                with self._lock:
                    saved_sid = self._saved_sessions.get((client, family, context_id))
                start_q: queue.Queue = queue.Queue()
                peer = acp.AcpPeer(
                    base_argv,
                    self.workdir,
                    peer_env(),
                    log_path,
                    err_path,
                    start_q,
                    ask=False,
                    read_roots=read_roots,
                    on_chunk=slot.emit_chunk,
                )
                try:
                    slot.acp_session = peer.start(saved_sid, mode=acp_mode, model=acp_model, effort=acp_effort)
                    resumed = bool(saved_sid)
                except acp.AcpRefused as exc:
                    if not (saved_sid and str(exc).startswith("session/load")):
                        peer.close()
                        end_group(peer.proc, 5)
                        raise
                    peer.close()
                    end_group(peer.proc, 5)
                    start_q = queue.Queue()
                    peer = acp.AcpPeer(
                        base_argv,
                        self.workdir,
                        peer_env(),
                        log_path,
                        err_path,
                        start_q,
                        ask=False,
                        read_roots=read_roots,
                        on_chunk=slot.emit_chunk,
                    )
                    try:
                        slot.acp_session = peer.start(None, mode=acp_mode, model=acp_model, effort=acp_effort)
                    except Exception:
                        peer.close()
                        end_group(peer.proc, 5)
                        raise
                    resumed = False
                except Exception:
                    peer.close()
                    end_group(peer.proc, 5)
                    raise
                with self._lock:
                    aborted = self._closed or slot.closed
                    if not aborted:
                        slot.peer = peer
                        slot.bootstrapped = resumed
                        self._saved_sessions[(client, family, context_id)] = slot.acp_session
                        while len(self._saved_sessions) > 512:
                            self._saved_sessions.pop(next(iter(self._saved_sessions)))
                if aborted:
                    peer.close()
                    end_group(peer.proc, 5)
                    stream.emit_status("canceled", final=True, note="server closed")
                    return
            else:
                resumed = True

            peer = slot.peer
            acp_sid = slot.acp_session
            try:
                boardlib.worker_register(conn, peer.pid, run_id, family, task_id_int, str(log_path))
                peer_pid_registered = peer.pid
            except Exception:  # noqa: BLE001
                pass

            # Drain any leftover events before starting the new turn.
            while True:
                try:
                    peer.events.get_nowait()
                except queue.Empty:
                    break

            full_prompt = text
            if not slot.bootstrapped and not resumed:
                full_prompt = ADAPTERS[family].preamble(opts) + full_prompt
            if shape and shape != "text":
                full_prompt += f"\n\n(Required answer shape: {shape})"
            if accept:
                full_prompt += (
                    f"\n\n(Acceptance criteria — judge each met or not met with file:line evidence in "
                    f"`| <n> | met or not met | <evidence> |` rows: {accept})"
                )

            with self._lock:
                if tid_str in self._cancelled or self._closed:
                    stream.emit_status("canceled", final=True, note="canceled")
                    return
                self._inflight_peer[tid_str] = peer
            slot.active_stream = stream
            peer.prompt(full_prompt)
            slot.bootstrapped = True

            deadline = time.monotonic() + self.turn_timeout
            result_ev: dict[str, Any] | None = None
            proto_err: str | None = None
            timed_out = False
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    timed_out = True
                    try:
                        peer.cancel()
                    except (OSError, ValueError):
                        pass
                    end_grace = time.monotonic() + 5.0
                    while time.monotonic() < end_grace:
                        try:
                            ev = peer.events.get(timeout=max(0.1, end_grace - time.monotonic()))
                        except queue.Empty:
                            break
                        if ev is None or ev.get("type") in ("result", "protocol_error"):
                            break
                    break
                try:
                    ev = peer.events.get(timeout=min(left, 1.0))
                except queue.Empty:
                    continue
                if ev is None:
                    proto_err = "ACP peer exited before answering"
                    break
                if ev.get("type") == "protocol_error":
                    proto_err = ev.get("error") or "ACP protocol error"
                    break
                if ev.get("type") == "permission":
                    continue
                if ev.get("type") == "result":
                    result_ev = ev
                    break

            dt = time.monotonic() - t0
            usage_meta = {
                **peer.last_usage,
                "duration_s": round(dt, 2),
                "acp_session": acp_sid,
            }
            if timed_out or proto_err is not None:
                self._close_slot(slot)
                slot.closed = False
                reason = f"timed out after {self.turn_timeout}s" if timed_out else (proto_err or "ACP error")
                self._fail_task(conn, tid, seq, tid_str, task_id_int, run_id, topic, client, stream,
                                reason, meta_usage=usage_meta)
                return

            with self._lock:
                client_cancelled = tid_str in self._cancelled
            answer = ((result_ev or {}).get("result") or "").strip()
            stop = (result_ev or {}).get("stop")
            is_err = bool((result_ev or {}).get("is_error"))
            err_msg = ((result_ev or {}).get("error") or "").strip()

            if client_cancelled or stop == "cancelled":
                self._remember_meta(tid_str, {"usage": usage_meta})
                stream.emit_status("canceled", final=True, note="canceled", metadata={"usage": usage_meta})
                return

            if quota_hit(err_msg or answer):
                quota_mark(family, (err_msg or answer)[:200])

            asked = runner.ASK_RE.search(answer) if answer and not is_err else None
            if asked:
                q_text = asked.group(1).strip()
                self._fail_task(conn, tid, seq, tid_str, task_id_int, run_id, topic, client, stream,
                                f"the run asked back: {q_text}", extra_body=answer, asked=q_text,
                                meta_usage=usage_meta)
                return

            if is_err or not answer:
                reason = err_msg or "the peer returned no text"
                self._fail_task(conn, tid, seq, tid_str, task_id_int, run_id, topic, client, stream,
                                reason, extra_body=answer, meta_usage=usage_meta)
                return

            self._remember_meta(tid_str, {"usage": usage_meta})
            try:
                boardlib.post(conn, tid, run_id, answer, "answer", reply_to=seq, to=topic)
            except boardlib.BoardError as exc:
                self._fail_task(conn, tid, seq, tid_str, task_id_int, run_id, topic, client, stream,
                                f"an answer in the request's shape ({exc})", extra_body=answer,
                                meta_usage=usage_meta)
                return

            view = task_view(conn, client, topic, seq, acp_engine=self)
            stream.emit_status("completed", final=True, text=answer, metadata=view.get("metadata"))
            final_rc = 0
        except Exception as exc:  # noqa: BLE001 — never strand an SSE subscriber or queued board task
            try:
                self._fail_task(conn, tid, seq, tid_str, task_id_int, run_id, topic, client, stream,
                                f"{type(exc).__name__}: {exc}", meta_usage=usage_meta or None)
            except Exception:  # noqa: BLE001
                if not stream.done:
                    stream.emit_status("failed", final=True, note=f"{type(exc).__name__}: {exc}")
        finally:
            if slot is not None:
                slot.active_stream = None
                slot.last_used = time.monotonic()
                slot.busy = False
                slot.lock.release()
            with self._lock:
                self._inflight_peer.pop(tid_str, None)
                self._cancelled.discard(tid_str)
                self._inflight_count[family] = max(0, self._inflight_count.get(family, 1) - 1)
            if sem_acquired:
                sem.release()
            if peer_pid_registered is not None:
                try:
                    boardlib.worker_unregister(conn, peer_pid_registered)
                except Exception:  # noqa: BLE001
                    pass
            try:
                if self.idle_ttl == 0:
                    self.reap_idle()
            except Exception:  # noqa: BLE001
                pass
            try:
                ledger.record({
                    "type": "run",
                    "agent": family,
                    "mode": mode,
                    "rc": final_rc,
                    "transport": "a2a-acp",
                    "conv": tid_str,
                    "session": acp_sid,
                    "dir": self.workdir,
                    **{k: v for k, v in usage_meta.items() if v is not None},
                })
            except OSError:
                pass
            conn.close()


def normalize_origin(url: str) -> str:
    """One spelling per repository: `git@host:a/b.git`, `ssh://git@host/a/b`, `https://user@host/a/b.git/` → `host/a/b`
    (lowercase host; credentials, scheme, port-less ssh form and the `.git` suffix dropped). "" when the URL names no
    host — a local path or `file://` clone — so a path on this machine never becomes a repository identity."""
    u = url.strip()
    if m := re.fullmatch(r"(?:[\w.-]+@)?([\w.-]+):(?!//)(.+)", u):     # scp-like ssh, with or without a user
        host, path = m.group(1), m.group(2)
    else:
        try:
            parts = urllib.parse.urlsplit(u)
        except ValueError:
            return ""
        host, path = (parts.hostname or "") if parts.scheme != "file" else "", parts.path
    path = path.strip("/")
    path = path[:-4] if path.endswith(".git") else path
    return f"{host.lower()}/{path}" if host and path else ""


def repo_identity(workdir: str | Path) -> dict | None:
    """{"origin": normalised origin URL, "base": HEAD sha} of the checkout at `workdir`, or None (not a git checkout,
    no origin). What a dispatched send carries for admission — the only repository facts that leave the machine."""
    def git(*a: str) -> str:
        r = subprocess.run(["git", "-C", str(workdir), *a], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else ""
    origin, base = normalize_origin(git("remote", "get-url", "origin")), git("rev-parse", "HEAD")
    return {"origin": origin, "base": base} if origin and base else None


def resolve_context_id(cfg: Config, client: str, raw_context: Any) -> str:
    """Resolve `contextId` for `client`: `a2a:<client>`, `a2a:<client>:<thread>` or a short `<thread>` scoped under
    it. None sent: under --acp the client's topic (its warm slot); otherwise a new thread, so a turn with no context
    starts a fresh peer session and the id it gets back continues it (docs/PROTOCOL.md §10.4)."""
    topic = topic_for(client)
    if not raw_context:
        return topic if cfg.acp_engine is not None else f"{topic}:{secrets.token_hex(6)}"
    if raw_context == topic:
        return topic
    if not isinstance(raw_context, str) or not CONTEXT_SUB_RE.fullmatch(raw_context):
        raise RpcError(INVALID_PARAMS, "invalid contextId")
    if raw_context.startswith("a2a:"):
        if not raw_context.startswith(f"{topic}:"):
            raise RpcError(INVALID_PARAMS, f"contextId belongs to another client; expected {topic} or {topic}:<thread>")
        thread = raw_context[len(topic) + 1:]
    else:
        thread = raw_context
    if "" in thread.split(":"):                          # `a2a:c:` or `a2a:c::x` — no empty thread segment
        raise RpcError(INVALID_PARAMS, "invalid contextId")
    return f"{topic}:{thread}"


def admit(conn, cfg: Config, to: str, repo: Any) -> None:
    """Admission for a send that asked for it (`metadata.admission`, sent by a dispatcher, never by a person): refuse
    rather than queue when the family already has work waiting or running on this board, or is out of quota (`BUSY`),
    or when `metadata.repo` names a repository this server's `-d` does not serve at that commit (`NOT_SERVED`). A
    check before the post, not inside its transaction: two senders racing for the last free family both get in and the
    second waits in the queue, which is today's behaviour, never a loss."""
    if cfg.acp_engine is not None:
        if quota_block(to) or cfg.acp_engine.is_busy(to):
            raise RpcError(BUSY, f"{to} is busy on this server — try another remote or later")
    else:
        # queued for the family, or claimed by one of its runs (`<to>:task<N>` — an `any` task keeps assignee='any')
        waiting = conn.execute("SELECT 1 FROM tasks WHERE status IN ('queued','claimed') AND "
                               "(assignee=? OR claimed_by LIKE ? || ':task%') LIMIT 1", (to, to))
        if quota_block(to) or waiting.fetchone():
            raise RpcError(BUSY, f"{to} is busy on this server — try another remote or later")
    if repo is None:
        return
    mine = repo_identity(cfg.workdir)
    if not (isinstance(repo, dict) and mine and repo.get("origin") == mine["origin"] and isinstance(repo.get("base"), str)
            and re.fullmatch(r"[0-9a-f]{7,64}", repo["base"])
            and subprocess.run(["git", "-C", cfg.workdir, "cat-file", "-e", f"{repo['base']}^{{commit}}"],
                               capture_output=True).returncode == 0):
        raise RpcError(NOT_SERVED, "this server does not serve that repository at that commit")


def ensure_topic(conn, client: str) -> int:
    """The client's topic, created on first use with the client as its leader (so it may call turns there)."""
    me = topic_for(client)
    tid = boardlib.topic_id(conn, me, me)
    if conn.execute("SELECT closed_at FROM topics WHERE id=?", (tid,)).fetchone()["closed_at"] is not None:
        boardlib.reopen_topic(conn, me)
    if me not in {m["agent"] for m in boardlib.members(conn, tid)}:
        boardlib.member_add(conn, tid, me, "leader")
    boardlib.heartbeat(conn, me, "remote", "a2a client")
    return tid


def _within_root(path: str, root: str) -> bool:
    p = os.path.realpath(os.path.expanduser(path)).casefold()
    r = os.path.realpath(os.path.expanduser(root)).casefold().rstrip(os.sep)
    return p == r or p.startswith(r + os.sep)


def _resolve_add_dirs(cfg: Config, raw_add_dirs: Any) -> list[str]:
    """Validate client `metadata.add_dirs` against the operator's `cfg.add_dirs` allowlist (fail-closed).
    When the client omits `add_dirs`, inherits the server's configured `cfg.add_dirs`."""
    allowed = [os.path.realpath(os.path.expanduser(d)) for d in cfg.add_dirs]
    work = os.path.realpath(os.path.expanduser(cfg.workdir))
    if raw_add_dirs is None:
        return list(allowed)
    if not isinstance(raw_add_dirs, list) or not all(isinstance(x, str) and x.strip() for x in raw_add_dirs):
        raise RpcError(INVALID_PARAMS, "metadata.add_dirs must be a list of directory paths")
    out: list[str] = []
    for raw in raw_add_dirs:
        rp = os.path.realpath(os.path.expanduser(raw.strip()))
        if _within_root(rp, work):
            continue  # already inside server -d workdir
        if not any(_within_root(rp, root) for root in allowed):
            raise RpcError(
                INVALID_PARAMS,
                f"metadata.add_dirs path is outside this server's --add-dir allowlist: {raw}",
            )
        if rp not in out:
            out.append(rp)
    return out


def _submit_request(conn, cfg: Config, client: str, params: Any) -> tuple[str, int, TaskStream | None]:
    params = params if isinstance(params, dict) else {}
    msg = params.get("message")
    if not isinstance(msg, dict):
        raise RpcError(INVALID_PARAMS, "params.message is required")
    text = text_parts(msg).strip()
    if not text:
        raise RpcError(INVALID_PARAMS, "the message has no text part")
    meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
    to = str(meta.get("to") or cfg.families[0])
    if to not in cfg.families:
        raise RpcError(INVALID_PARAMS, f"metadata.to must be one of {cfg.families}")
    mode = str(meta.get("mode") or "ask")
    if mode not in ("ask", "plan", "write") or (mode == "write" and not cfg.allow_write):
        raise RpcError(INVALID_PARAMS, "metadata.mode must be ask or plan" + (" or write" if cfg.allow_write else
                                                                              " (this server does not accept write)"))
    if mode == "write" and cfg.tls and not client_bound(client):
        # a write run executes build and test commands here: over the network it is taken only from a client that
        # proved its key, never from a token alone (behind an SSH tunnel — no TLS here — the tunnel is that proof)
        raise RpcError(INVALID_PARAMS, "metadata.mode write needs a client bound to a certificate — pair again "
                                       "(bridge-a2a invite / pair)")
    shape = " ".join(str(meta.get("shape") or "text").split()) or "text"
    model = str(meta.get("model") or "").strip() or None
    granted_dirs = _resolve_add_dirs(cfg, meta.get("add_dirs"))
    topic = topic_for(client)
    context_id = resolve_context_id(cfg, client, msg.get("contextId") or params.get("contextId"))
    conf = params.get("configuration")
    if conf is not None and not isinstance(conf, dict):   # checked before anything lands: a refused send posts nothing
        raise RpcError(INVALID_PARAMS, "configuration must be an object")
    if meta.get("admission") is True:
        admit(conn, cfg, to, meta.get("repo"))
    head = f"shape: {shape}\nmode: {mode}\ndir: {cfg.workdir}\n"
    accept = meta.get("accept") or ""
    if isinstance(accept, list):          # criteria sent as a list: one per item, so item n stays criterion n
        if any(";" in str(c) for c in accept):
            raise RpcError(INVALID_PARAMS, "metadata.accept: a criterion in a list must not contain `;`")
        accept = "; ".join(str(c) for c in accept if str(c).strip())
    accept = " ".join(str(accept).split())                         # one header line (docs/PROTOCOL.md §6.3)
    if accept:
        head += f"accept: {accept}\n"
    if msg.get("messageId"):
        head += f"message-id: {' '.join(str(msg['messageId']).split())}\n"
    if cfg.acp_engine is None:          # dispatch resumes the family's session of this thread (bridge-board a2a_conv)
        head += f"context: {context_id}\n"
        if granted_dirs:
            head += f"add-dirs: {json.dumps(granted_dirs, ensure_ascii=False)}\n"
    tid = ensure_topic(conn, client)
    origin_type = client_origin(client)
    try:
        seq = boardlib.post(conn, tid, topic, head + "\n" + text, "request", None, to,
                            peer_turn=origin_type == "peer")
    except boardlib.BoardError as exc:
        raise RpcError(INVALID_PARAMS, str(exc)) from exc
    stream: TaskStream | None = None
    if cfg.acp_engine is not None:
        trow = conn.execute("SELECT id, origin, requested_by FROM tasks WHERE topic_id=? AND request_seq=?",
                            (tid, seq)).fetchone()
        if trow is None:
            raise RpcError(INTERNAL, "internal error")
        stream = cfg.acp_engine.start_turn(
            client=client,
            topic=topic,
            tid=tid,
            seq=seq,
            task_id_int=trow["id"],
            task_origin=trow["origin"],
            requested_by=trow["requested_by"],
            family=to,
            mode=mode,
            model=model,
            shape=shape,
            accept=accept,
            text=text,
            context_id=context_id,
            client_origin_type=origin_type,
            add_dirs=granted_dirs,
        )
    return topic, seq, stream


def submit(conn, cfg: Config, client: str, params: Any) -> dict:
    """message/send → one board request (a turn for the family `to` names)."""
    topic, seq, stream = _submit_request(conn, cfg, client, params)
    conf = (params or {}).get("configuration") if isinstance(params, dict) else None
    blocking = bool((conf or {}).get("blocking"))
    view = task_view(conn, client, topic, seq, acp_engine=cfg.acp_engine)
    if blocking:
        if stream is not None:
            stream.wait(cfg.max_block)
            view = task_view(conn, client, topic, seq, acp_engine=cfg.acp_engine)
        else:
            deadline = time.time() + cfg.max_block
            while view["status"]["state"] not in TERMINAL and time.time() < deadline:
                boardlib.wait_for_wakeup(min(1.0, max(0.05, deadline - time.time())))
                view = task_view(conn, client, topic, seq)
    return view


def _view_to_sse_event(view: dict) -> dict:
    """Convert a board `task_view()` dict into an A2A `status-update` SSE payload."""
    st = dict(view["status"])
    state = st.get("state")
    ev: dict[str, Any] = {
        "kind": "status-update",
        "taskId": view["id"],
        "contextId": view["contextId"],
        "status": st,
        "final": state in STOP_STATES,
    }
    if view.get("metadata"):
        ev["metadata"] = view["metadata"]
    if view.get("artifacts"):
        ev["artifact"] = view["artifacts"][0]
    return ev


def _board_sse_events(client: str, topic: str, seq: int, deadline: float, keepalive: float = 15.0):
    """Yield A2A SSE `status-update` events for a board+dispatch task using `boardlib.wait_for_wakeup`
    (zero polling spin on macOS kqueue; fast wakeup on Linux)."""
    conn = boardlib.connect()
    try:
        view = task_view(conn, client, topic, seq)
        last_state = (view.get("status") or {}).get("state")
        yield _view_to_sse_event(view)
        if last_state in STOP_STATES:
            return
        last_sent = time.monotonic()
        while time.time() < deadline:
            left = deadline - time.time()
            if left <= 0:
                return
            wait_s = min(1.0, max(0.05, left))
            boardlib.wait_for_wakeup(wait_s)
            view = task_view(conn, client, topic, seq)
            state = (view.get("status") or {}).get("state")
            if state != last_state:
                last_state = state
                yield _view_to_sse_event(view)
                last_sent = time.monotonic()
                if state in STOP_STATES:
                    return
            elif keepalive > 0 and (time.monotonic() - last_sent) >= keepalive:
                yield None
                last_sent = time.monotonic()
    finally:
        conn.close()


def submit_stream(cfg: Config, client: str, params: Any) -> tuple[dict, TaskStream]:
    """message/stream → submit and return `(initial_view, TaskStream)` for SSE delivery."""
    conn = boardlib.connect()
    try:
        topic, seq, stream = _submit_request(conn, cfg, client, params)
        if stream is None:
            raise RpcError(UNSUPPORTED, "streaming is not supported: use message/send, then tasks/get")
        return task_view(conn, client, topic, seq, acp_engine=cfg.acp_engine), stream
    finally:
        conn.close()


def task_view(conn, client: str, topic: str, seq: int, *, acp_engine: AcpEngine | None = None) -> dict:
    """The A2A Task for request `seq` on the client's topic, read off the board: the request is the task, the board
    task's status says submitted/working, the closing reply says completed/failed, a withdrawal says canceled."""
    me = topic_for(client)
    if topic != me:
        raise RpcError(TASK_NOT_FOUND, f"no such task: {task_id(topic, seq)}")
    trow = conn.execute("SELECT id FROM topics WHERE name=?", (topic,)).fetchone()
    req = trow and conn.execute("SELECT seq, author, body, created_at, addressee FROM messages WHERE topic_id=? AND "
                                "seq=? AND kind='request' AND author=?", (trow["id"], seq, me)).fetchone()
    if not req:
        raise RpcError(TASK_NOT_FOUND, f"no such task: {task_id(topic, seq)}")
    tid = trow["id"]
    head = boardlib.header(req["body"])
    fam = req["addressee"]
    task = conn.execute("SELECT id, status, result, updated_at FROM tasks WHERE topic_id=? AND request_seq=?",
                        (tid, seq)).fetchone()
    replies = conn.execute("SELECT seq, author, kind, body, created_at FROM messages WHERE topic_id=? AND reply_to=? "
                           "AND kind IN ('answer','done','blocked') ORDER BY seq", (tid, seq)).fetchall()
    closer = next((r for r in replies if r["author"] == me or (boardlib.family(r["author"]) == fam and
                                                                ("#" in r["author"] or boardlib.is_turn_run(r["author"])))),
                  None)
    result_text, note, ts = "", "", req["created_at"]
    if closer is not None and closer["author"] == me:
        state = "canceled"
        ts = closer["created_at"]
    elif closer is not None:
        state = "completed" if closer["kind"] in ("answer", "done") else "failed"
        result_text, ts = closer["body"], closer["created_at"]
    elif task is not None:
        # unverified: answered, but nothing in it was checked here (L0); asked: the run asked back, the question is
        # the note — a client sends the task again with the answer (user ruling 2026-12-08: no input-required)
        state = {"queued": "submitted", "claimed": "working", "done": "completed", "unverified": "completed",
                 "failed": "failed", "asked": "failed", "cancelled": "canceled"}.get(task["status"], "unknown")
        if task["status"] in ("done", "unverified", "failed", "asked"):
            result_text = task["result"] or ""
        if task["updated_at"]:
            ts = task["updated_at"]
    else:
        state = "submitted"
    if state == "failed":
        note, result_text = public_note(result_text) or "the peer could not answer", ""
    tid_str = task_id(topic, seq)
    ctx_id = (acp_engine.context_for(tid_str) if acp_engine is not None else None) or head.get("context") or topic
    status: dict = {"state": state, "timestamp": iso(ts)}
    if note:
        status["message"] = message("agent", note, task=tid_str, context=ctx_id)
    history = [message("user", strip_headers(req["body"]), head.get("message-id"), tid_str, ctx_id)]
    if closer is not None and closer["author"] != me:
        history.append(message("agent", closer["body"], task=tid_str, context=ctx_id))
    meta_out: dict[str, Any] = {
        "to": fam,
        "mode": head.get("mode"),
        "shape": head.get("shape"),
        "board": {"topic": topic, "seq": seq, "task": task["id"] if task else None,
                  "status": task["status"] if task else None},
        # what the answer proves: checked = every file:line it cites resolved here (L1); claimed = the
        # run's word alone (L0) — a client never reads `completed` as more than that
        "level": LEVELS.get(task["status"]) if task else None,
    }
    if acp_engine is not None:
        extra_meta = acp_engine.meta_for(tid_str)
        if extra_meta:
            meta_out.update(extra_meta)
    return {"id": tid_str, "contextId": ctx_id, "kind": "task", "status": status,
            "artifacts": ([{"artifactId": f"{tid_str}/reply", "name": "reply",
                            "parts": [{"kind": "text", "text": result_text}]}] if result_text else []),
            "history": history,
            "metadata": meta_out}


LEVELS = {"done": "checked", "unverified": "claimed"}


def public_note(text: str) -> str:
    """A failure note as a remote client may see it: no run-log pointer, no path under the operator's home."""
    text = re.sub(r"\s*\(see [^)]*\)", "", text or "")
    return text.replace(str(HOME), "~").strip()


def cancel(conn, client: str, topic: str, seq: int, *, acp_engine: AcpEngine | None = None) -> dict:
    view = task_view(conn, client, topic, seq, acp_engine=acp_engine)
    if view["status"]["state"] in TERMINAL:
        raise RpcError(NOT_CANCELABLE, f"task is already {view['status']['state']}")
    tid = conn.execute("SELECT id FROM topics WHERE name=?", (topic,)).fetchone()["id"]
    # the requester withdrawing closes its request and cancels the queued task (boardlib._settle_turn)
    boardlib.post(conn, tid, topic_for(client), "withdrawn by the client (tasks/cancel)", "done", seq, None)
    if acp_engine is not None:
        acp_engine.cancel_task(task_id(topic, seq))
    return task_view(conn, client, topic, seq, acp_engine=acp_engine)


def dispatch(cfg: Config, client: str, method: str, params: Any) -> Any:
    conn = boardlib.connect()
    try:
        if method == "message/send":
            return submit(conn, cfg, client, params)
        if method == "tasks/get":
            topic, seq = split_task_id((params or {}).get("id") if isinstance(params, dict) else None)
            return task_view(conn, client, topic, seq, acp_engine=cfg.acp_engine)
        if method == "tasks/cancel":
            topic, seq = split_task_id((params or {}).get("id") if isinstance(params, dict) else None)
            return cancel(conn, client, topic, seq, acp_engine=cfg.acp_engine)
        if method in ("message/stream", "tasks/resubscribe"):
            raise RpcError(UNSUPPORTED, "streaming is not supported: use message/send, then tasks/get")
        if method.startswith("tasks/pushNotificationConfig"):
            raise RpcError(PUSH_UNSUPPORTED, "push notifications are not supported")
        raise RpcError(METHOD_NOT_FOUND, f"unknown method {method!r}")
    finally:
        conn.close()


def handle(cfg: Config, client: str, req: Any, quiet: bool = False) -> dict:
    """One JSON-RPC request → one response object (errors included; the transport status stays 200)."""
    rid = req.get("id") if isinstance(req, dict) else None
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
        return {"jsonrpc": "2.0", "id": rid, "error": RpcError(INVALID_REQUEST, "not a JSON-RPC 2.0 request").as_dict()}
    try:
        return {"jsonrpc": "2.0", "id": rid, "result": dispatch(cfg, client, req["method"], req.get("params"))}
    except RpcError as exc:
        return {"jsonrpc": "2.0", "id": rid, "error": exc.as_dict()}
    except Exception:  # noqa: BLE001 — the traceback (sqlite paths, local state) stays on this side
        if not quiet:
            print(f"[a2a] internal error serving {client} {req['method']}:", file=sys.stderr)
            traceback.print_exc()
        return {"jsonrpc": "2.0", "id": rid, "error": RpcError(INTERNAL, "internal error").as_dict()}


class Handler(BaseHTTPRequestHandler):
    server_version = f"agent-bridge-a2a/{BRIDGE_VERSION}"
    protocol_version = "HTTP/1.1"

    @property
    def cfg(self) -> Config:
        return self.server.cfg  # type: ignore[attr-defined]

    def setup(self) -> None:
        # one silent connection must not hold a thread and a file descriptor forever: the socket times out, and
        # BaseHTTPRequestHandler turns a timeout on the request line into a close
        self.timeout = getattr(self.server, "conn_timeout", CONN_TIMEOUT)
        super().setup()
        if isinstance(self.connection, ssl.SSLSocket):
            # the TLS handshake runs here, on this connection's thread and under its timeout — never on the accept
            # loop, where one client that never sends a ClientHello would stall every other connection
            self.connection.do_handshake()

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        super().log_message(fmt, *args)

    def _send(self, status: int, obj: Any, headers: dict[str, str] | None = None, close: bool = False) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8", "replace")   # a lone surrogate in an id still answers
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if status >= 400 or close:
            # an error leaves the body unread (401, 413) or half-trusted (a parse error): on a persistent connection
            # those bytes would be parsed as the next request, so the connection ends here
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] in WELL_KNOWN:          # the card is public; everything else needs a token
            acp_on = self.cfg.acp_engine is not None
            card = agent_card(
                self.cfg.name, self.cfg.url, self.cfg.families,
                streaming=self.cfg.streaming, acp_mode=acp_on,
                allow_write=self.cfg.allow_write, has_add_dirs=bool(self.cfg.add_dirs),
            )
            if self.cfg.card_key:
                card = sign_card(card, self.cfg.card_key.encode("utf-8"))
            self._send(200, card)   # bearer is always the rule
            return
        self._send(404, {"error": "not found", "agent_card": WELL_KNOWN[0]})

    def _pair(self) -> None:
        """POST /pair {"code"}: the one unauthenticated write — a one-time code (`bridge-a2a invite`) for a client
        token. Served only over TLS: the code and the token never cross the wire in clear. Every answer closes the
        connection."""
        if not isinstance(self.connection, ssl.SSLSocket):
            self._send(403, {"error": "pairing needs a TLS server (serve --cert/--key)"}, close=True)
            return
        raw_len = self.headers.get("Content-Length") or ""
        if self.headers.get("Transfer-Encoding") or not CONTENT_LENGTH.fullmatch(raw_len) or int(raw_len) > 4096:
            self._send(400, {"error": "a small JSON body with a plain Content-Length"}, close=True)
            return
        try:
            body = json.loads(self.rfile.read(int(raw_len)).decode("utf-8"))
            code, pem = body.get("code"), body.get("cert")
            # the client's own certificate, checked before the code is spent: a malformed one costs no pairing
            fp = None
            if pem is not None:
                fp = cert_fingerprint(pem if isinstance(pem, str) else "")
                pem = PEM_RE.search(pem).group(0) + "\n"     # the one certificate, nothing a client appended to it
                ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=pem)   # it parses as X.509
            client, peer, days = pair_claim(code if isinstance(code, str) else "")
        except RpcError as exc:
            self._send(403, {"error": exc.message}, close=True)
            return
        except (TimeoutError, UnicodeDecodeError, ValueError, AttributeError, ssl.SSLError):
            self._send(400, {"error": "a JSON object {\"code\": \"XXXX-XXXX\", \"cert\": \"<PEM, optional>\"}"},
                       close=True)
            return
        if pem:
            # the handshake accepts this certificate from now on; which client it proves is checked per request
            self.server.tls.load_verify_locations(cadata=pem)   # type: ignore[attr-defined]
        # pairing again rotates the token and keeps the origin; the binding is what this pairing sent, or none
        token = add_client(client, peer=peer, cert=pem or "", days=days)
        if not getattr(self.server, "quiet", False):
            print(f"[a2a] paired client {client}" + ("" if pem else " (no certificate: token only)"), file=sys.stderr)
        self._send(200, {"token": token, "client": client, "families": self.cfg.families, "name": self.cfg.name,
                         "expires": client_table().get(client, {}).get("expires"), "cert": fp}, close=True)

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/pair":
            self._pair()
            return
        # the token table is read per request: `bridge-a2a client add|remove` takes effect without a restart
        peer_der = self.connection.getpeercert(binary_form=True) if isinstance(self.connection, ssl.SSLSocket) else None
        client, why = admit_client(self.headers.get("Authorization"), peer_der)
        if client is None:
            self._send(401, {"error": why}, {"WWW-Authenticate": "Bearer"})
            return
        raw_len = self.headers.get("Content-Length")
        if self.headers.get("Transfer-Encoding") or raw_len is None:
            self._send(411, {"error": "a body needs Content-Length; chunked transfer is not accepted"})
            return
        if not CONTENT_LENGTH.fullmatch(raw_len):
            self._send(400, {"error": "Content-Length must be a plain decimal"})
            return
        length = int(raw_len)
        if length > MAX_BODY:
            self._send(413, {"error": f"body must be 0..{MAX_BODY} bytes"})
            return
        try:
            body = self.rfile.read(length)
        except TimeoutError:
            self._send(408, {"error": "the body did not arrive in time"})
            return
        try:
            req = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send(200, {"jsonrpc": "2.0", "id": None, "error": RpcError(PARSE_ERROR, "parse error").as_dict()},
                       close=True)
            return
        quiet = getattr(self.server, "quiet", False)
        if isinstance(req, dict) and req.get("method") in ("message/stream", "tasks/resubscribe") \
                and self.cfg.streaming:
            self._handle_sse(client, req, quiet)
            return
        if isinstance(req, list):
            if not 1 <= len(req) <= BATCH_MAX:
                self._send(200, {"jsonrpc": "2.0", "id": None, "error": RpcError(
                    INVALID_REQUEST, f"a batch holds 1..{BATCH_MAX} requests").as_dict()})
                return
            self._send(200, [handle(self.cfg, client, r, quiet) for r in req])
            return
        self._send(200, handle(self.cfg, client, req, quiet))

    def _handle_sse(self, client: str, req: dict, quiet: bool) -> None:
        rid = req.get("id")
        if req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
            self._send(200, {"jsonrpc": "2.0", "id": rid,
                             "error": RpcError(INVALID_REQUEST, "not a JSON-RPC 2.0 request").as_dict()})
            return
        method, params = req["method"], req.get("params")
        engine = self.cfg.acp_engine
        single_ev: dict | None = None
        stream: TaskStream | None = None
        board_target: tuple[str, int] | None = None
        try:
            if engine is not None:
                if method == "message/stream":
                    _view, stream = submit_stream(self.cfg, client, params)
                else:
                    topic, seq = split_task_id((params or {}).get("id") if isinstance(params, dict) else None)
                    if topic != topic_for(client):
                        raise RpcError(TASK_NOT_FOUND, f"no such task: {task_id(topic, seq)}")
                    tid_str = task_id(topic, seq)
                    stream = engine.get_stream(tid_str)
                    if stream is None:
                        conn = boardlib.connect()
                        try:
                            view = task_view(conn, client, topic, seq, acp_engine=engine)
                        finally:
                            conn.close()
                        single_ev = _view_to_sse_event(view)
            else:
                conn = boardlib.connect()
                try:
                    if method == "message/stream":
                        topic, seq, _ = _submit_request(conn, self.cfg, client, params)
                        board_target = (topic, seq)
                    else:
                        topic, seq = split_task_id((params or {}).get("id") if isinstance(params, dict) else None)
                        if topic != topic_for(client):
                            raise RpcError(TASK_NOT_FOUND, f"no such task: {task_id(topic, seq)}")
                        # Verify task exists before emitting 200 text/event-stream headers
                        task_view(conn, client, topic, seq)
                        board_target = (topic, seq)
                finally:
                    conn.close()
        except RpcError as exc:
            self._send(200, {"jsonrpc": "2.0", "id": rid, "error": exc.as_dict()})
            return
        except Exception:  # noqa: BLE001
            if not quiet:
                print(f"[a2a] internal error serving {client} {method}:", file=sys.stderr)
                traceback.print_exc()
            self._send(200, {"jsonrpc": "2.0", "id": rid, "error": RpcError(INTERNAL, "internal error").as_dict()})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        if single_ev is not None:
            events_iter = [single_ev]
        elif stream is not None and engine is not None:
            events_iter = stream.subscribe(time.time() + engine.turn_timeout + 30)
        else:
            assert board_target is not None
            stream_budget = max(float(self.cfg.max_block), 900.0)
            events_iter = _board_sse_events(client, board_target[0], board_target[1], time.time() + stream_budget)
        try:
            for ev in events_iter:
                if ev is None:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                payload = json.dumps({"jsonrpc": "2.0", "id": rid, "result": ev}, ensure_ascii=False)
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8", "replace"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    slots: threading.BoundedSemaphore

    def process_request(self, request, client_address) -> None:
        """One thread per connection, up to `max_connections`; beyond that a 503 at once — a connection flood must
        not grow threads and file descriptors until accept() fails for everyone."""
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(1)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nRetry-After: 1\r\n"
                                b"Content-Length: 0\r\n\r\n")
            except OSError:                              # a TLS socket before its handshake, or a client gone
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address) -> None:
        """A failed TLS handshake, a timed-out silent connection, a client gone mid-response: one line, no
        traceback (socketserver's default). Anything that is not an OSError is a bug and keeps its traceback."""
        exc = sys.exc_info()[1]
        if not isinstance(exc, OSError):
            super().handle_error(request, client_address)
        elif not getattr(self, "quiet", False):
            print(f"[a2a] {client_address[0]}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


class _Server6(_Server):
    address_family = socket.AF_INET6


MAX_CONNECTIONS = 64


def make_server(cfg: Config, bind: str, port: int, quiet: bool = False, conn_timeout: float = CONN_TIMEOUT,
                cert: str | None = None, key: str | None = None,
                max_connections: int = MAX_CONNECTIONS) -> ThreadingHTTPServer:
    cls = _Server6 if ":" in bind else _Server               # `--bind ::1` is an IPv6 socket, not an IPv4 one
    srv = cls((bind, port), Handler)
    srv.cfg = cfg  # type: ignore[attr-defined]
    srv.quiet = quiet  # type: ignore[attr-defined]
    srv.conn_timeout = conn_timeout  # type: ignore[attr-defined]
    srv.slots = threading.BoundedSemaphore(max(1, max_connections))
    cfg.tls = bool(cert)
    if cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        # a client may present the certificate it was bound to at pairing (docs/FEDERATION.md §9): optional, so a
        # token-only client still connects; each bound certificate is its own trust anchor, and a stranger's fails
        # the handshake. Which client a certificate proves is admit_client's check, per request
        ctx.verify_mode = ssl.CERT_OPTIONAL
        ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        for entry in client_table().values():
            if entry["cert"]:
                ctx.load_verify_locations(cadata=entry["cert"])
        srv.tls = ctx  # type: ignore[attr-defined]
        # do_handshake_on_connect=False: accept() hands back an un-handshaken socket and Handler.setup finishes it
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    return srv


# ----------------------------------------------------------------------------- client
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the bearer token to whatever host the remote names: refuse it (HTTPError 3xx)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# no ProxyHandler from the environment: a tunnel URL (127.0.0.1:8411) must never leave through an http_proxy in clear
_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def _opener_for(url: str):
    """A host this machine paired with (`bridge-a2a pair`) is verified against its pinned certificate alone — not the
    system's CAs, so no other certificate for that address is accepted; any other host as before."""
    pem = pinned_cert_path(url) if url.startswith("https://") else None
    if pem is None or not pem.is_file():
        return _OPENER
    return _pinned_opener(pem, client_cert_paths(url))


def _pinned_opener(pem: Path, client: tuple[Path, Path] | None = None):
    """An opener whose only trust anchor is `pem` — a self-signed server certificate, or a CA-issued leaf (partial
    chain: the pinned leaf itself is the anchor, whatever issued it). `client`: the (certificate, key) pairing made
    for that server, presented when both files exist — to the pinned server only."""
    ctx = ssl.create_default_context(cafile=str(pem))
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    if client and all(f.is_file() for f in client):
        ctx.load_cert_chain(str(client[0]), str(client[1]))
    return urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPSHandler(context=ctx))
# states the client stops polling on: terminal ones, and the ones where the remote waits for a person, not for time
STOP_STATES = TERMINAL + ("input-required", "auth-required")


class Client:
    """The bridge's A2A client. Every failure — HTTP status, unreachable host, a connection dropped mid-read, a body
    that is not the JSON shape expected — is an A2AError, so `bridge-a2a send` can print one `error` line and exit 1.
    `deadline` (epoch) bounds every call: a slow remote costs the run at most the time it has left."""

    def __init__(self, url: str, token: str | None = None, timeout: float = 30, deadline: float | None = None):
        self.url, self.token, self.timeout, self.deadline = url.rstrip("/"), token, timeout, deadline

    def _budget(self) -> float:
        if self.deadline is None:
            return self.timeout
        return max(0.5, min(self.timeout, self.deadline - time.time()))

    def _http(self, path: str, data: dict | None = None, auth: bool = True, origin: bool = False) -> Any:
        headers = {"Accept": "application/json"}
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token and auth:
            headers["Authorization"] = f"Bearer {self.token}"
        if origin:                                   # /.well-known/* lives at the host, not under the endpoint's path
            parts = urllib.parse.urlsplit(self.url)
            url = f"{parts.scheme}://{parts.netloc}{path}"
        else:
            url = self.url + path                    # "" = the endpoint as given (the card's url is the RPC endpoint)
        req = urllib.request.Request(url, data=body, headers=headers, method="POST" if data else "GET")
        where = url if origin else f"{self.url}{path}"
        try:
            with _opener_for(url).open(req, timeout=self._budget()) as r:  # noqa: S310 — the user named the URL
                raw = r.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise A2AError(f"{self.url}: unauthorized — the server does not accept this token; run "
                               "`bridge-a2a doctor`, or ask its operator for a new invite and `bridge-a2a pair` "
                               "again", 401) from exc
            if 300 <= exc.code < 400:
                raise A2AError(f"{where}: redirect ({exc.code}) refused — the token stays with the URL you "
                               f"named; point {URL_VAR} at the final address", exc.code) from exc
            raise A2AError(f"{where}: HTTP {exc.code} {exc.reason}", exc.code) from exc
        except urllib.error.URLError as exc:
            raise A2AError(f"cannot reach {self.url}: {exc.reason}") from exc
        except (OSError, http.client.HTTPException) as exc:      # timed out mid-read, closed unanswered, cut short
            raise A2AError(f"cannot reach {self.url}: {type(exc).__name__}: {exc or 'connection lost'}") from exc
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise A2AError(f"{where}: not JSON ({exc})") from exc

    def card(self) -> dict:
        last: A2AError | None = None
        for path in WELL_KNOWN:
            try:
                card = self._http(path, auth=False, origin=True)   # public by definition: the token stays home
            except A2AError as exc:
                if exc.code != 404:          # unreachable, refused, redirected: that error, with its code, is the answer
                    raise
                last = exc
                continue
            if not isinstance(card, dict):
                raise A2AError(f"{self.url}{path}: the agent card is not a JSON object")
            return card
        raise A2AError(f"no agent card at {self.url}{WELL_KNOWN[0]} ({last})", 404)

    def rpc(self, method: str, params: dict) -> Any:
        resp = self._http("", {"jsonrpc": "2.0", "id": secrets.token_hex(8), "method": method, "params": params})
        if not isinstance(resp, dict):
            raise A2AError(f"{method}: malformed response (not a JSON-RPC object)")
        if "error" in resp:
            err = resp["error"] if isinstance(resp["error"], dict) else {"message": str(resp["error"])}
            code = err.get("code")
            raise A2AError(f"{method}: {err.get('message', 'error')} (code {code})", code if isinstance(code, int) else None)
        return resp.get("result")

    def _object(self, method: str, params: dict) -> dict:
        result = self.rpc(method, params)
        if not isinstance(result, dict):
            raise A2AError(f"{method}: malformed result (expected a Task or Message object)")
        return result

    def send(self, text: str, to: str | None = None, mode: str | None = None, shape: str | None = None,
             context: str | None = None, model: str | None = None, add_dirs: list[str] | None = None,
             blocking: bool = False, admission: dict | None = None, accept: str | None = None) -> dict:
        """message/send → a Task, or (A2A allows it) a Message that is the whole answer; the caller checks `kind`.
        `admission` ({"repo": … or None}): ask the server to refuse rather than queue (BUSY / NOT_SERVED)."""
        meta = {k: v for k, v in {"to": to, "mode": mode, "shape": shape, "accept": accept, "model": model,
                                  "add_dirs": add_dirs or None}.items() if v}
        if admission is not None:
            meta["admission"] = True
            if admission.get("repo"):
                meta["repo"] = admission["repo"]
        msg = message("user", text)
        if meta:
            msg["metadata"] = meta
        if context:
            msg["contextId"] = context
        return self._object("message/send", {"message": msg,
                                             "configuration": {"blocking": blocking,
                                                               "acceptedOutputModes": ["text/plain"]}})

    def get(self, tid: str) -> dict:
        return self._object("tasks/get", {"id": tid})

    def cancel(self, tid: str) -> dict:
        return self._object("tasks/cancel", {"id": tid})

    def wait(self, tid: str, deadline: float, poll: float = 2.0):
        """Yield the task on every state change until a stop state (terminal, or the remote waits for a person) or
        the deadline (the last yield may be non-terminal: the caller reads the state)."""
        last, poll = None, max(0.1, poll)
        while True:
            task = self.get(tid)
            state = (task.get("status") or {}).get("state")
            if state != last:
                last = state
                yield task
            if state in STOP_STATES or time.time() >= deadline:
                return
            time.sleep(min(poll, max(0.0, deadline - time.time())))

    def _consume_sse(self, resp, deadline: float, method: str, state_bag: dict[str, Any]):
        """Parse an `text/event-stream` response for `message/stream` or `tasks/resubscribe`."""
        data_lines: list[str] = []
        total_bytes = 0
        max_stream_bytes = MAX_BODY * 4
        chunks: list[str] = state_bag.setdefault("chunks", [])
        while time.time() < deadline:
            raw_line = resp.readline(MAX_BODY + 1)
            if len(raw_line) > MAX_BODY:
                raise A2AError(f"{method}: SSE event line exceeded 1 MiB limit")
            total_bytes += len(raw_line)
            if total_bytes > max_stream_bytes:
                raise A2AError(f"{method}: SSE stream exceeded 4 MiB total limit")
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line == "":
                if data_lines:
                    raw_ev = "\n".join(data_lines)
                    data_lines.clear()
                    ev_obj = json.loads(raw_ev)
                    if not isinstance(ev_obj, dict):
                        continue
                    if "error" in ev_obj:
                        err = ev_obj["error"] if isinstance(ev_obj["error"], dict) else {}
                        raise A2AError(f"{method}: {err.get('message', 'error')} (code {err.get('code')})",
                                       err.get("code") if isinstance(err.get("code"), int) else None)
                    res = ev_obj.get("result")
                    if not isinstance(res, dict):
                        continue
                    kind = res.get("kind")
                    if kind == "task":
                        state_bag["task_id"] = res.get("id") or state_bag.get("task_id")
                        state_bag["ctx_id"] = res.get("contextId") or state_bag.get("ctx_id")
                        state = (res.get("status") or {}).get("state")
                        if state != state_bag.get("last_state"):
                            state_bag["last_state"] = state
                            yield "task", res
                        if state in STOP_STATES:
                            state_bag["done"] = True
                            return
                    elif kind == "artifact-update":
                        state_bag["task_id"] = res.get("taskId") or state_bag.get("task_id")
                        state_bag["ctx_id"] = res.get("contextId") or state_bag.get("ctx_id")
                        art = res.get("artifact") or {}
                        part_txt = "".join(
                            str(p.get("text", "")) for p in art.get("parts") or []
                            if isinstance(p, dict) and (p.get("kind") or p.get("type")) == "text"
                        )
                        if part_txt:
                            chunks.append(part_txt)
                            yield "chunk", part_txt
                    elif kind == "status-update":
                        state_bag["task_id"] = res.get("taskId") or state_bag.get("task_id")
                        state_bag["ctx_id"] = res.get("contextId") or state_bag.get("ctx_id")
                        st = res.get("status") or {}
                        state = st.get("state")
                        art = res.get("artifact")
                        text_final = ""
                        if isinstance(art, dict):
                            text_final = "".join(
                                str(p.get("text", "")) for p in art.get("parts") or []
                                if isinstance(p, dict) and (p.get("kind") or p.get("type")) == "text"
                            )
                        if not text_final and chunks:
                            text_final = "".join(chunks).strip()
                        if state != "completed" and text_final and "message" not in st:
                            st = {**st, "message": message("agent", text_final,
                                                            task=state_bag["task_id"], context=state_bag["ctx_id"])}
                        task_view: dict[str, Any] = {
                            "kind": "task",
                            "id": state_bag["task_id"],
                            "contextId": state_bag["ctx_id"],
                            "status": st,
                        }
                        if state == "completed":
                            task_view["artifacts"] = [{"artifactId": f"art_{state_bag['task_id']}",
                                                       "parts": [{"kind": "text", "text": text_final}]}]
                        if isinstance(res.get("metadata"), dict):
                            task_view["metadata"] = res["metadata"]
                        if state != state_bag.get("last_state") or res.get("final"):
                            state_bag["last_state"] = state
                            yield "task", task_view
                        if res.get("final") or state in STOP_STATES:
                            state_bag["done"] = True
                            return
                continue
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())

    def resubscribe(self, tid: str, deadline: float):
        """Re-attach to an in-flight or recently finished task via `tasks/resubscribe` SSE."""
        payload = {"jsonrpc": "2.0", "id": secrets.token_hex(8), "method": "tasks/resubscribe", "params": {"id": tid}}
        body = json.dumps(payload).encode("utf-8")
        headers = {"Accept": "text/event-stream, application/json", "Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        state_bag: dict[str, Any] = {"task_id": tid, "ctx_id": None, "last_state": None, "chunks": [], "done": False}
        try:
            with _opener_for(self.url).open(req, timeout=self._budget()) as resp:  # noqa: S310
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" not in ctype:
                    raw = resp.read(MAX_BODY + 1)
                    if len(raw) > MAX_BODY:
                        raise A2AError(f"tasks/resubscribe: response exceeds {MAX_BODY} bytes")
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict) and "error" in parsed:
                        err = parsed["error"] if isinstance(parsed["error"], dict) else {"message": str(parsed["error"])}
                        code = err.get("code")
                        raise A2AError(f"tasks/resubscribe: {err.get('message', 'error')} (code {code})",
                                       code if isinstance(code, int) else None)
                    res = parsed.get("result") if isinstance(parsed, dict) else None
                    if isinstance(res, dict):
                        yield "task", res
                    return
                for ev in self._consume_sse(resp, deadline, "tasks/resubscribe", state_bag):
                    yield ev
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise A2AError(f"{self.url}: unauthorized — the server does not accept this token; run "
                               "`bridge-a2a doctor`, or ask its operator for a new invite and `bridge-a2a pair` "
                               "again", 401) from exc
            raise A2AError(f"{self.url}: HTTP {exc.code} {exc.reason}", exc.code) from exc

    def stream_send(self, text: str, deadline: float, to: str | None = None, mode: str | None = None,
                    shape: str | None = None, context: str | None = None, model: str | None = None,
                    add_dirs: list[str] | None = None, poll: float = 2.0, accept: str | None = None):
        """Stream a task via A2A `message/stream` SSE, yielding `("chunk", text)` or `("task", task_dict)`.
        Automatically falls back to `tasks/resubscribe` or `send()` + `wait()` polling if streaming is unsupported
        (-32004/-32601) or if the SSE stream drops before reaching a stop state."""
        meta = {k: v for k, v in {"to": to, "mode": mode, "shape": shape, "accept": accept, "model": model,
                                  "add_dirs": add_dirs or None}.items() if v}
        msg = message("user", text)
        if meta:
            msg["metadata"] = meta
        if context:
            msg["contextId"] = context
        payload = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(8),
            "method": "message/stream",
            "params": {"message": msg, "configuration": {"blocking": False, "acceptedOutputModes": ["text/plain"]}},
        }
        body = json.dumps(payload).encode("utf-8")
        headers = {"Accept": "text/event-stream, application/json", "Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")

        state_bag: dict[str, Any] = {"task_id": None, "ctx_id": None, "last_state": None, "chunks": [], "done": False}

        try:
            with _opener_for(self.url).open(req, timeout=self._budget()) as resp:  # noqa: S310
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" not in ctype:
                    raw = resp.read(MAX_BODY + 1)
                    if len(raw) > MAX_BODY:
                        raise A2AError(f"message/stream: response exceeds {MAX_BODY} bytes")
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict) and "error" in parsed:
                        err = parsed["error"] if isinstance(parsed["error"], dict) else {"message": str(parsed["error"])}
                        code = err.get("code")
                        if code in (UNSUPPORTED, METHOD_NOT_FOUND):
                            raise _StreamFallback()
                        raise A2AError(f"message/stream: {err.get('message', 'error')} (code {code})",
                                       code if isinstance(code, int) else None)
                    res = parsed.get("result") if isinstance(parsed, dict) else None
                    if isinstance(res, dict):
                        yield "task", res
                        if res.get("kind") == "message":
                            return
                        task_id = res.get("id")
                        last_state = (res.get("status") or {}).get("state")
                        if last_state in STOP_STATES:
                            return
                        if task_id and time.time() < deadline:
                            for polled in self.wait(task_id, deadline, poll):
                                yield "task", polled
                        return
                    raise _StreamFallback()

                for ev in self._consume_sse(resp, deadline, "message/stream", state_bag):
                    yield ev
                if state_bag["done"]:
                    return
        except _StreamFallback:
            task = self.send(text, to=to, mode=mode, shape=shape, context=context, model=model, add_dirs=add_dirs,
                             accept=accept)
            yield "task", task
            if task.get("kind") == "message":
                return
            tid = task.get("id")
            st = (task.get("status") or {}).get("state")
            if tid and st not in STOP_STATES:
                for polled in self.wait(tid, deadline, poll):
                    yield "task", polled
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise A2AError(f"{self.url}: unauthorized — the server does not accept this token; run "
                               "`bridge-a2a doctor`, or ask its operator for a new invite and `bridge-a2a pair` "
                               "again", 401) from exc
            if exc.code in (404, 405, 501):
                task = self.send(text, to=to, mode=mode, shape=shape, context=context, model=model, add_dirs=add_dirs,
                                 accept=accept)
                yield "task", task
                if task.get("kind") != "message" and task.get("id") and (task.get("status") or {}).get("state") not in STOP_STATES:
                    for polled in self.wait(task["id"], deadline, poll):
                        yield "task", polled
                return
            raise A2AError(f"{self.url}: HTTP {exc.code} {exc.reason}", exc.code) from exc
        except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError) as exc:
            tid = state_bag.get("task_id")
            if tid and state_bag.get("last_state") not in STOP_STATES and time.time() < deadline:
                resub_done, skip_chunks = False, len(state_bag["chunks"])
                try:
                    for ev in self.resubscribe(tid, deadline):
                        if ev[0] == "chunk" and skip_chunks > 0:
                            skip_chunks -= 1
                            continue
                        yield ev
                        if ev[0] == "task" and (ev[1].get("status") or {}).get("state") in STOP_STATES:
                            resub_done = True
                except (A2AError, OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError):
                    pass
                if not resub_done and time.time() < deadline:
                    for polled in self.wait(tid, deadline, poll):
                        yield "task", polled
                return
            raise A2AError(f"cannot reach {self.url}: {type(exc).__name__}: {exc or 'stream lost'}") from exc

        tid = state_bag.get("task_id")
        if tid and state_bag.get("last_state") not in STOP_STATES and time.time() < deadline:
            resub_done, skip_chunks = False, len(state_bag["chunks"])
            try:
                for ev in self.resubscribe(tid, deadline):
                    if ev[0] == "chunk" and skip_chunks > 0:
                        skip_chunks -= 1
                        continue
                    yield ev
                    if ev[0] == "task" and (ev[1].get("status") or {}).get("state") in STOP_STATES:
                        resub_done = True
            except (A2AError, OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError):
                pass
            if not resub_done and time.time() < deadline:
                for polled in self.wait(tid, deadline, poll):
                    yield "task", polled


class _StreamFallback(Exception):
    pass


class RemotePeer:
    """Advisor-only live client over A2A JSON-RPC (+ SSE streaming with polling fallback),
    pushing AcpPeer-compatible events onto a queue for `bridge-live --agent a2a`."""

    def __init__(self, url: str, token: str | None, log_path: Path, events: queue.Queue, *,
                 to: str | None = None, model: str | None = None, card_key: str | None = None,
                 pin_tofu: bool = False, turn_timeout: int = 600, client: Client | None = None):
        self.url = url.rstrip("/")
        self.token = token
        self.log_path = log_path
        self.events = events
        self.to = to
        self.model = model
        self.card_key = card_key
        self.pin_tofu = pin_tofu
        self.turn_timeout = max(1, int(turn_timeout))
        self._client_override = client
        self._lock = threading.Lock()
        self._closed = False
        self._current_tid: str | None = None
        self._cancel_requested = False
        self.context_id: str | None = None
        self.card_info: dict | None = None

    def _client(self, deadline: float | None = None) -> Client:
        return self._client_override or Client(
            self.url, self.token, timeout=min(60, self.turn_timeout), deadline=deadline
        )

    def start(self, resume_context: str | None = None) -> str | None:
        self.context_id = resume_context
        cli = self._client(time.time() + 15)
        try:
            card = cli.card()
        except A2AError as exc:
            # Fail closed on explicit trust checks or hard failures; allow missing card (404) only without pin/key.
            if self.card_key or self.pin_tofu or exc.code != 404:
                raise
            return self.context_id
        self.card_info = card
        verify_card(card, url=self.url, card_key=self.card_key, pin_tofu=self.pin_tofu)
        return self.context_id

    def _log(self, entry: dict) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, default=str) + "\n")
        except OSError:
            pass

    def prompt(self, text: str) -> None:
        with self._lock:
            self._cancel_requested = False
            self._current_tid = None
        threading.Thread(target=self._run_turn, args=(text,), daemon=True).start()

    def _run_turn(self, text: str) -> None:
        # Leave a 5s buffer inside turn_timeout so RemotePeer finishes cleanly before broker's own timer.
        deadline = time.time() + (self.turn_timeout - 5 if self.turn_timeout > 10 else self.turn_timeout)
        cli = self._client(deadline)
        chunks: list[str] = []
        final_task: dict | None = None
        try:
            for kind, data in cli.stream_send(
                text, deadline, to=self.to, mode="ask", context=self.context_id, model=self.model
            ):
                self._log({"ts": round(time.time(), 3), "kind": kind, "data": data})
                if kind == "chunk" and isinstance(data, str):
                    chunks.append(data)
                elif kind == "task" and isinstance(data, dict):
                    tid = data.get("id")
                    ctx = data.get("contextId")
                    if tid:
                        with self._lock:
                            self._current_tid = tid
                            abort_tid = tid if (self._cancel_requested or self._closed) else None
                        if abort_tid:
                            try:
                                self._client(time.time() + 10).cancel(abort_tid)
                            except (A2AError, OSError):
                                pass
                            break
                    if ctx:
                        self.context_id = ctx
                    if data.get("kind") == "message":
                        final_task = data
                        break
                    state = (data.get("status") or {}).get("state")
                    if state in STOP_STATES:
                        final_task = data
                        break
                if self._closed or self._cancel_requested:
                    break
        except A2AError as exc:
            with self._lock:
                cancelled = self._cancel_requested
                self._current_tid = None
            if cancelled:
                self.events.put({
                    "type": "result",
                    "result": "".join(chunks).strip(),
                    "error": None,
                    "is_error": False,
                    "stop": "cancelled",
                    "usage": {"output_tokens": None},
                    "session_id": self.context_id,
                })
            else:
                self.events.put({"type": "protocol_error", "error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001 — never let a worker exception hang the broker wait
            with self._lock:
                cancelled = self._cancel_requested
                self._current_tid = None
            if cancelled:
                self.events.put({
                    "type": "result",
                    "result": "".join(chunks).strip(),
                    "error": None,
                    "is_error": False,
                    "stop": "cancelled",
                    "usage": {"output_tokens": None},
                    "session_id": self.context_id,
                })
            else:
                self.events.put({"type": "protocol_error", "error": f"{type(exc).__name__}: {exc}"})
            return

        if self._closed:
            with self._lock:
                tid = self._current_tid
                self._current_tid = None
            if tid:
                try:
                    self._client(time.time() + 5).cancel(tid)
                except (A2AError, OSError):
                    pass
            return

        with self._lock:
            tid = self._current_tid
            cancelled = self._cancel_requested
            self._current_tid = None

        if final_task is not None:
            if final_task.get("kind") == "message":
                state = "completed"
                result = text_parts(final_task)
                raw_out_tok = None
            else:
                state = (final_task.get("status") or {}).get("state") or "completed"
                result = text_of(final_task) or "".join(chunks).strip()
                raw_out_tok = ((final_task.get("metadata") or {}).get("usage") or {}).get("output_tokens")
            stop = "end_turn" if state == "completed" else ("cancelled" if state == "canceled" else state)
            is_error = state in ("failed", "rejected", "input-required", "auth-required")
            err = (result or state) if is_error else None
            self.events.put({
                "type": "result",
                "result": result,
                "error": err,
                "is_error": is_error,
                "stop": stop,
                "usage": {"output_tokens": raw_out_tok if isinstance(raw_out_tok, int) and not isinstance(raw_out_tok, bool) else None},
                "session_id": self.context_id,
            })
            return

        if tid and not self._closed:
            try:
                self._client(time.time() + 10).cancel(tid)
            except (A2AError, OSError):
                pass
        self.events.put({
            "type": "result",
            "result": "".join(chunks).strip(),
            "error": None if cancelled else "timeout",
            "is_error": not cancelled,
            "stop": "cancelled" if cancelled else "timeout",
            "usage": {"output_tokens": None},
            "session_id": self.context_id,
        })

    def cancel(self) -> None:
        with self._lock:
            self._cancel_requested = True
            tid = self._current_tid
        if tid:
            try:
                self._client(time.time() + 10).cancel(tid)
            except (A2AError, OSError):
                pass

    def close(self) -> None:
        self._closed = True
        self.cancel()


def text_of(task: dict) -> str:
    """The result text of a task: its artifacts' text parts, else its status message."""
    texts = [p.get("text", "") for a in task.get("artifacts") or [] for p in a.get("parts") or []
             if isinstance(p, dict) and (p.get("kind") or p.get("type")) == "text"]
    text = "\n\n".join(t for t in texts if t)
    return text or text_parts((task.get("status") or {}).get("message"))
