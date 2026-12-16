"""The A2A transport against a real server thread and a temporary board: the card is public and the rest needs a
token; message/send is one board request on the client's own topic, a turn for a family the operator allowed, that
only a dispatch runs; tasks/get reads submitted · working · completed · failed · canceled off the board; tasks/cancel
withdraws; a client sees only its own tasks; the JSON-RPC and A2A error codes; a blocking send; the `bridge-a2a send`
CLI's JSON Lines and the `a2a` adapter's reading of them; and `ask-agent a2a` end to end through the real binary."""
from __future__ import annotations

import argparse
import copy
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

os.environ["AGENT_BRIDGE_KEYCHAIN"] = "off"   # bridgelib.vault: never the user's Keychain from a test

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
sys.path.insert(0, str(BIN))

import boardlib
from bridgelib import a2a, core, ledger, runner
from bridgelib.adapters import ADAPTERS, Parsed

ANSWER = "The retry loop in src/retry.py:12 never backs off."


class Fake:
    """A scripted remote A2A endpoint for the client side: `on[method]` is the JSON-RPC result (a dict, an RpcError,
    or `(delay, result)`); GET /.well-known/* serves `card`; `drop` closes every connection unanswered. Records each
    request as (method or GET, path, headers)."""

    def __init__(self, test: unittest.TestCase):
        self.on: dict = {}
        self.card: object = {"name": "fake", "protocolVersion": a2a.A2A_VERSION, "url": ""}
        self.drop = False
        self.seen: list[tuple[str, str, dict]] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, obj):
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _drop(self):
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)

            def do_GET(self):
                fake.seen.append(("GET", self.path, dict(self.headers)))
                if fake.drop:
                    return self._drop()
                self._json(fake.card)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.seen.append((body.get("method"), self.path, dict(self.headers)))
                if fake.drop:
                    return self._drop()
                r = fake.on.get(body.get("method"))
                if callable(r):
                    r = r(body)
                if isinstance(r, tuple):
                    time.sleep(r[0])
                    r = r[1]
                if isinstance(r, a2a.RpcError):
                    self._json({"jsonrpc": "2.0", "id": body.get("id"), "error": r.as_dict()})
                else:
                    self._json({"jsonrpc": "2.0", "id": body.get("id"), "result": r})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        self.card["url"] = self.url
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        test.addCleanup(self.srv.server_close)
        test.addCleanup(self.srv.shutdown)

    def methods(self) -> list[str]:
        return [m for m, _, _ in self.seen]

    @staticmethod
    def task(state: str, text: str = "", tid: str = "ctx/1") -> dict:
        t = {"id": tid, "contextId": "ctx", "kind": "task", "status": {"state": state}}
        if text:
            t["status"]["message"] = a2a.message("agent", text)
        return t


class Server(unittest.TestCase):
    """A server thread on an ephemeral loopback port, a board and an a2a state dir under a temporary HOME."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()             # macOS: /var is a link to /private/var, and the board
        self.home, self.work = root / "home", root / "work"   # stores a turn's dir resolved
        self.work.mkdir()
        state = self.home / ".agent-bridge" / "state"
        a2a_dir = state / "a2a"
        self.patches = [mock.patch.object(boardlib, "BOARD_DIR", state / "board"),
                        mock.patch.object(boardlib, "DB_PATH", state / "board" / "board.db"),
                        mock.patch.object(ledger, "LEDGER", state / "ledger.jsonl"),
                        mock.patch.object(a2a, "A2A_DIR", a2a_dir),
                        mock.patch.object(a2a, "CLIENTS", a2a_dir / "clients.json"),
                        mock.patch.object(a2a, "SERVER_STATE", a2a_dir / "server.json"),
                        mock.patch.object(a2a, "LAST_CONTEXT", a2a_dir / "last-context.json"),
                        mock.patch.object(core, "QUOTA_DIR", state / "quota"),    # admission reads quota marks
                        mock.patch.object(a2a, "REMOTES", a2a_dir / "remotes.json"),
                        mock.patch.object(a2a, "PAIRINGS", a2a_dir / "pairings.json"),
                        mock.patch.object(a2a, "REMOTE_CERTS", a2a_dir / "remote-certs"),
                        mock.patch.dict(os.environ, {"HOME": str(self.home), "USER": "tester"})]
        for p in self.patches:                           # cleanups run last-in first-out: the replier threads are
            p.start()                                    # joined, then the server and the board close, then the
            self.addCleanup(p.stop)                      # patches are undone — nothing ever reaches the real board
        for var in list(os.environ):
            if var.startswith("AGENT_BRIDGE_"):
                os.environ.pop(var)
        os.environ["AGENT_BRIDGE_KEYCHAIN"] = "off"     # restored to the module's value: never the user's Keychain
        self.token = a2a.add_client("alice")
        self.bob = a2a.add_client("bob")
        self.cfg = a2a.Config("test-bridge", "", ["claude", "cursor"], str(self.work), a2a.load_clients(),
                              allow_write=False, max_block=5)
        self.srv = a2a.make_server(self.cfg, "127.0.0.1", 0, quiet=True)
        self.addCleanup(self.srv.server_close)
        self.url = self.cfg.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.conn = boardlib.connect()
        self.addCleanup(self.conn.close)
        self.stop, self.repliers = threading.Event(), []
        self.addCleanup(self.join_repliers)

    def join_repliers(self) -> None:
        self.stop.set()
        for t in self.repliers:
            t.join(timeout=10)
            self.assertFalse(t.is_alive(), "a replier thread outlived its test")

    def client(self, token: str | None = "alice") -> a2a.Client:
        return a2a.Client(self.url, self.token if token == "alice" else token, timeout=10)   # > max_block

    def raw(self, body: bytes, token: str | None = None, path: str = "/") -> tuple[int, object]:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.url + path, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    def seq_of(self, task: dict) -> int:
        return int(task["id"].rsplit("/", 1)[1])

    def tid(self, topic: str = "a2a:alice") -> int:
        return self.conn.execute("SELECT id FROM topics WHERE name=?", (topic,)).fetchone()["id"]

    def reply_when_asked(self, kind: str, body: str, author: str = "claude#5", after: int = 0) -> threading.Thread:
        """A stand-in for the dispatched run: wait for the next request on alice's topic, answer it. The thread
        gives up when the test ends (join_repliers), so it can never post after the board patches are undone."""
        def run():
            conn = boardlib.connect()
            try:
                deadline = time.time() + 20
                while time.time() < deadline and not self.stop.is_set():
                    row = conn.execute("SELECT m.seq, m.topic_id FROM messages m JOIN topics t ON t.id=m.topic_id "
                                       "WHERE t.name='a2a:alice' AND m.kind='request' AND m.seq>? ORDER BY m.seq "
                                       "LIMIT 1", (after,)).fetchone()
                    if row:
                        boardlib.post(conn, row["topic_id"], author, body, kind, row["seq"], "a2a:alice")
                        break
                    time.sleep(0.1)
            finally:
                conn.close()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.repliers.append(t)
        return t

    # -- card and auth
    def test_card_is_public_and_describes_the_bridge(self):
        card = self.client(None).card()
        self.assertEqual(card["name"], "test-bridge")
        self.assertEqual(card["url"], self.url)
        self.assertEqual(card["protocolVersion"], a2a.A2A_VERSION)
        self.assertEqual(card["skills"][0]["id"], "bridge-request")
        self.assertIn("claude, cursor", card["description"])
        self.assertTrue(card["capabilities"]["streaming"])
        self.assertEqual(card["bridge"]["families"], ["claude", "cursor"])
        self.assertFalse(card["bridge"]["allow_write"])
        self.assertEqual(card["bridge"]["runtime"], "board")
        self.assertEqual(card["securitySchemes"]["bearer"]["scheme"], "bearer")
        with urllib.request.urlopen(self.url + "/.well-known/agent.json", timeout=5) as r:   # the older name too
            self.assertEqual(json.loads(r.read())["name"], "test-bridge")

    def test_tokens_gate_everything_but_the_card(self):
        with self.assertRaises(a2a.A2AError) as cm:
            self.client(None).get("a2a:alice/1")
        self.assertEqual(cm.exception.code, 401)
        with self.assertRaises(a2a.A2AError) as cm:
            self.client("not-a-token").get("a2a:alice/1")
        self.assertEqual(cm.exception.code, 401)
        req = urllib.request.Request(self.url + "/anything", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as cm2:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm2.exception.code, 404)
        # a client row whose token is empty or null (a hand-edited clients.json) must authenticate nobody
        a2a.CLIENTS.write_text(json.dumps({"alice": self.token, "bob": "", "eve": None}))
        clients = a2a.load_clients()
        self.assertEqual(clients, {"alice": a2a.token_hash(self.token)})
        for header in ("Bearer ", "Bearer", "Bearer None", "Bearer null", "Bearer  "):
            self.assertIsNone(a2a.authenticate(header, clients), header)
            self.assertIsNone(a2a.authenticate(header, {"bob": ""}), header)   # a table that slipped past the loader
        self.assertEqual(a2a.authenticate(f"Bearer {self.token}", clients), "alice")

    # -- the HTTP layer, byte by byte
    def sock(self, srv=None) -> socket.socket:
        port = (srv or self.srv).server_port
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.addCleanup(s.close)
        return s

    @staticmethod
    def http(s: socket.socket, request: bytes) -> tuple[int, dict[str, str], bytes]:
        """Send one request, read exactly one response (status, headers, body) — what a keep-alive client does."""
        s.sendall(request)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError(f"closed before a response: {buf!r}")
            buf += chunk
        head, body = buf.split(b"\r\n\r\n", 1)
        lines = head.decode().split("\r\n")
        status = int(lines[0].split()[1])
        headers = {k.strip().lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:])}
        want = int(headers.get("content-length", "0"))
        while len(body) < want:
            chunk = s.recv(4096)
            if not chunk:
                break
            body += chunk
        return status, headers, body

    @staticmethod
    def closed(s: socket.socket) -> bool:
        try:
            return s.recv(1) == b""
        except ConnectionResetError:
            return True
        except TimeoutError:
            return False

    def post_bytes(self, body: bytes, token: str | None, extra: str = "", length: str | None = None) -> bytes:
        auth = f"Authorization: Bearer {token}\r\n" if token else ""
        cl = f"Content-Length: {len(body) if length is None else length}\r\n"
        return (f"POST / HTTP/1.1\r\nHost: x\r\n{auth}Content-Type: application/json\r\n{cl}{extra}\r\n"
                .encode() + body)

    def test_an_error_response_closes_the_connection_so_the_body_is_never_the_next_request(self):
        smuggled = b"GET /.well-known/agent-card.json HTTP/1.1\r\nHost: x\r\n\r\n"
        s = self.sock()
        status, headers, _ = self.http(s, self.post_bytes(smuggled, token=None))
        self.assertEqual(status, 401)
        self.assertEqual(headers.get("connection"), "close")
        self.assertTrue(self.closed(s), "the unread body must not be answered as a request of its own")
        s = self.sock()                                                        # the same with a real token: 413
        status, headers, _ = self.http(s, self.post_bytes(b"", self.token, length=str(a2a.MAX_BODY + 1)))
        self.assertEqual((status, headers.get("connection")), (413, "close"))
        self.assertTrue(self.closed(s))
        s = self.sock()                                                        # and after a parse error
        status, _, body = self.http(s, self.post_bytes(b"{not json", self.token))
        self.assertEqual((status, json.loads(body)["error"]["code"]), (200, a2a.PARSE_ERROR))
        self.assertTrue(self.closed(s))
        s = self.sock()                                                        # a good request keeps the connection
        req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "a2a:alice/1"}}).encode()
        status, headers, body = self.http(s, self.post_bytes(req, self.token))
        self.assertEqual((status, json.loads(body)["error"]["code"]), (200, a2a.TASK_NOT_FOUND))
        self.assertNotEqual(headers.get("connection"), "close")
        status, _, body = self.http(s, self.post_bytes(req, self.token))
        self.assertEqual(status, 200)

    def test_the_body_length_is_a_plain_decimal_and_chunked_is_refused(self):
        req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "a2a:alice/1"}}).encode()
        for bad in ("1_0", "-1", "+10", "0x10", "10 ", "99999999", ""):
            with self.subTest(length=bad):
                s = self.sock()
                status, headers, _ = self.http(s, self.post_bytes(req, self.token, length=bad))
                self.assertIn(status, (400, 411, 413), bad)
                self.assertEqual(headers.get("connection"), "close")
        s = self.sock()
        status, _, _ = self.http(s, self.post_bytes(b"", self.token, extra="Transfer-Encoding: chunked\r\n"))
        self.assertEqual(status, 411)
        self.assertTrue(self.closed(s))

    def test_a_connection_that_sends_nothing_is_closed_after_the_timeout(self):
        srv = a2a.make_server(self.cfg, "127.0.0.1", 0, quiet=True, conn_timeout=1)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        half = self.sock(srv)
        half.sendall(b"POST / HTTP/1.1\r\nHost: x\r\n")                       # headers never finish
        t0 = time.time()
        self.assertTrue(self.closed(half), "a half-sent request must not hold its thread forever")
        self.assertLess(time.time() - t0, 4)
        no_body = self.sock(srv)
        status, _, _ = self.http(no_body, self.post_bytes(b"", self.token, length="10"))   # body never comes
        self.assertEqual(status, 408)
        self.assertTrue(self.closed(no_body))
        # the server is still fine for the next client
        self.assertEqual(a2a.Client(f"http://127.0.0.1:{srv.server_port}", self.token, timeout=5).card()["name"],
                         "test-bridge")

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_the_tls_handshake_runs_on_the_connections_thread(self):
        tls = Path(self.tmp.name) / "tls"
        tls.mkdir()
        cert, key = tls / "cert.pem", tls / "key.pem"
        made = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                               "-out", str(cert), "-days", "1", "-subj", "/CN=agent-bridge-test"],
                              capture_output=True, text=True, timeout=60)
        if made.returncode != 0:
            self.skipTest(f"openssl cannot make a certificate here: {made.stderr.strip()[:200]}")
        srv = a2a.make_server(self.cfg, "127.0.0.1", 0, quiet=True, conn_timeout=1, cert=str(cert), key=str(key))
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        silent = self.sock(srv)                      # a TCP connection that never starts a handshake
        plain = self.sock(srv)                       # and one that speaks HTTP to the TLS port
        plain.sendall(b"GET /.well-known/agent-card.json HTTP/1.1\r\nHost: x\r\n\r\n")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False                   # the cert is its own CA; the name is not under test
        ctx.load_verify_locations(str(cert))
        t0 = time.time()
        with urllib.request.urlopen(f"https://127.0.0.1:{srv.server_port}/.well-known/agent-card.json", timeout=3,
                                    context=ctx) as r:                     # served while the others sit there
            self.assertEqual(json.loads(r.read())["name"], "test-bridge")
        self.assertLess(time.time() - t0, 3)
        self.assertTrue(self.closed(silent), "a silent connection costs one thread for conn_timeout, no more")
        self.assertTrue(self.closed(plain))
        with self.assertRaises(a2a.A2AError):           # the client refuses a bad cert instead of sending the token
            a2a.Client(f"https://127.0.0.1:{srv.server_port}", self.token, timeout=3).card()

    # -- pairing (docs/FEDERATION.md §9): one string carries the cert's fingerprint and a one-time code
    def tls_server(self) -> tuple[ThreadingHTTPServer, Path]:
        tls = Path(self.tmp.name) / "tls"
        tls.mkdir(exist_ok=True)
        cert, key = tls / "cert.pem", tls / "key.pem"
        made = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                               "-out", str(cert), "-days", "1", "-subj", "/CN=t",
                               "-addext", "subjectAltName=IP:127.0.0.1"], capture_output=True, text=True, timeout=60)
        if made.returncode != 0:
            self.skipTest(f"openssl cannot make a certificate here: {made.stderr.strip()[:200]}")
        # its own Config, as a real server has: make_server records on it whether the server speaks TLS
        srv = a2a.make_server(copy.copy(self.cfg), "127.0.0.1", 0, quiet=True, cert=str(cert), key=str(key))
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv, cert

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_pairing_pins_the_certificate_issues_a_token_once_and_the_pin_is_what_the_client_trusts(self):
        srv, cert = self.tls_server()
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        code = a2a.pair_start("laptop")
        got = a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{code}#{fp}")
        self.assertEqual((got["client"], got["families"]), ("laptop", ["claude", "cursor"]))
        self.assertEqual(a2a.load_clients()["laptop"], a2a.token_hash(got["token"]))
        self.assertNotIn(got["token"], a2a.CLIENTS.read_text(), "the server keeps the hash, never the token")
        self.assertTrue(a2a.pinned_cert_path(got["url"]).is_file())
        # the pinned cert is the client's CA for that host: an authenticated call verifies without any CA setup
        with self.assertRaises(a2a.A2AError) as cm:
            a2a.Client(got["url"], got["token"], timeout=5).get("a2a:laptop/1")
        self.assertEqual(cm.exception.code, a2a.TASK_NOT_FOUND)
        with self.assertRaises(a2a.A2AError):                      # used once
            a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{code}#{fp}")

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_a_wrong_fingerprint_sends_nothing_and_wrong_codes_void_every_pending_one(self):
        srv, cert = self.tls_server()
        code = a2a.pair_start("laptop")
        with self.assertRaises(a2a.A2AError) as cm:              # a man in the middle shows another certificate
            a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{code}#{'0' * a2a.FP_LEN}")
        self.assertIn("not the one the pairing string names", str(cm.exception))
        self.assertFalse(a2a.pinned_cert_path(f"https://127.0.0.1:{srv.server_port}").exists())
        self.assertNotIn("laptop", a2a.load_clients(), "the code was never sent")
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        for _ in range(a2a.PAIR_MAX_FAILS):                      # a guesser's budget
            with self.assertRaises(a2a.A2AError):
                a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/ZZZZ-ZZZZ#{fp}")
        with self.assertRaises(a2a.A2AError):                     # the real code is void too now
            a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{code}#{fp}")
        self.assertNotIn("laptop", a2a.load_clients())

    def other_cert(self) -> str:
        d = Path(tempfile.mkdtemp(dir=self.tmp.name))
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "k.pem"),
                        "-out", str(d / "c.pem"), "-days", "1", "-subj", "/CN=t", "-addext",
                        "subjectAltName=IP:127.0.0.1"], capture_output=True, check=True, timeout=60)
        return (d / "c.pem").read_text()

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_the_pin_is_the_only_trust_and_a_failed_repair_leaves_it_in_place(self):
        srv, cert = self.tls_server()
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        got = a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('laptop')}#{fp}")
        pin = a2a.pinned_cert_path(got["url"])
        before = pin.read_text()
        with self.assertRaises(a2a.A2AError):                     # a mistyped code later: the old pin stays
            a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/ZZZZ-ZZZZ#{fp}")
        self.assertEqual(pin.read_text(), before)
        self.assertEqual(sorted(p.name for p in pin.parent.iterdir()),
                         sorted([pin.name, *(f.name for f in a2a.client_cert_paths(got["url"]))]),
                         "no trial file left behind")
        pin.write_text(self.other_cert())                         # pinned to another certificate: refused
        with self.assertRaises(a2a.A2AError):
            a2a.Client(got["url"], got["token"], timeout=5).get("a2a:laptop/1")

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_pairing_keeps_or_sets_a_clients_origin_and_never_promotes_a_peer(self):
        srv, cert = self.tls_server()
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('carol', peer=True)}#{fp}")
        self.assertEqual(a2a.client_origin("carol"), "peer")
        a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('carol')}#{fp}")   # re-pair: rotated
        self.assertEqual(a2a.client_origin("carol"), "peer", "a rotation keeps the origin")

    # -- the client's own certificate (docs/FEDERATION.md §9): a token alone is not a paired client
    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_a_paired_clients_token_works_only_with_the_key_it_was_bound_to(self):
        srv, cert = self.tls_server()
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        got = a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('laptop', days=7)}#{fp}")
        self.assertTrue(got["bound"])
        self.assertTrue(a2a.client_bound("laptop"))
        self.assertAlmostEqual(got["expires"], time.time() + 7 * 86400, delta=60, msg="the invite's --days")
        mine, key = a2a.client_cert_paths(got["url"])
        # a second node name paired with the same server shares the certificate: the first node's key is not replaced
        first = key.read_text()
        other = a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('tablet')}#{fp}")
        self.assertTrue(other["bound"])
        self.assertEqual(key.read_text(), first)
        self.assertEqual(oct(key.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(key.parent.stat().st_mode & 0o777), "0o700")

        def state() -> int | None:
            try:
                a2a.Client(got["url"], got["token"], timeout=5).get("a2a:laptop/1")
            except a2a.A2AError as exc:
                return exc.code
            return 0
        self.assertEqual(state(), a2a.TASK_NOT_FOUND, "token and key: past authentication")
        kept = (mine.read_text(), key.read_text())
        mine.unlink(), key.unlink()                              # a thief holds the token, not the key
        self.assertEqual(state(), 401)
        d = Path(tempfile.mkdtemp(dir=self.tmp.name))
        a2a.self_signed(d / "c.pem", d / "k.pem", "stranger", 1)
        mine.write_text((d / "c.pem").read_text()), key.write_text((d / "k.pem").read_text())
        self.assertNotIn(state(), (0, a2a.TASK_NOT_FOUND), "a certificate the server never bound is refused")
        mine.write_text(kept[0]), key.write_text(kept[1])
        # a token-only client still connects to the same server, and its token is not the bound client's
        self.assertEqual(a2a.admit_client(f"Bearer {self.token}", None)[0], "alice")
        self.assertIsNone(a2a.admit_client(f"Bearer {got['token']}", None)[0])
        # a restarted server knows the bound certificates from the table
        srv2 = a2a.make_server(copy.copy(self.cfg), "127.0.0.1", 0, quiet=True, cert=str(cert),
                               key=str(cert.with_name("key.pem")))
        self.addCleanup(srv2.server_close)
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        self.addCleanup(srv2.shutdown)
        url2 = f"https://127.0.0.1:{srv2.server_port}"
        for src, dst in zip((a2a.pinned_cert_path(got["url"]), mine, key),
                            (a2a.pinned_cert_path(url2), *a2a.client_cert_paths(url2))):
            shutil.copy(src, dst)
        with self.assertRaises(a2a.A2AError) as cm:
            a2a.Client(url2, got["token"], timeout=5).get("a2a:laptop/1")
        self.assertEqual(cm.exception.code, a2a.TASK_NOT_FOUND)
        a2a.add_client("laptop")                                 # the operator rotates the token by hand
        self.assertTrue(a2a.client_bound("laptop"), "a rotation never turns a bound client token-only")

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_a_tls_server_takes_write_only_from_a_client_bound_to_its_certificate(self):
        self.cfg.allow_write = True
        srv, cert = self.tls_server()
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        got = a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('laptop')}#{fp}")
        with self.assertRaises(a2a.A2AError) as cm:              # alice: a token from `client add`, no certificate
            a2a.Client(got["url"], self.token, timeout=5).send("Fix it.", mode="write")
        self.assertEqual(cm.exception.code, a2a.INVALID_PARAMS)
        self.assertIn("bound to a certificate", str(cm.exception))
        task = a2a.Client(got["url"], got["token"], timeout=5).send("Fix it.", mode="write")
        self.assertEqual(task["status"]["state"], "submitted")
        # behind a tunnel (no TLS on this server) the rule does not apply: the tunnel is the proof
        self.assertEqual(self.client().send("Fix it.", mode="write")["status"]["state"], "submitted")

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_a_pairing_without_a_certificate_is_token_only_and_a_bad_one_spends_no_code(self):
        srv, cert = self.tls_server()
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        string = f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('laptop')}#{fp}"
        with mock.patch.object(a2a, "self_signed", side_effect=FileNotFoundError("openssl")):   # no openssl there
            got = a2a.pair_with(string)
        self.assertFalse(got["bound"])
        self.assertFalse(a2a.client_bound("laptop"))
        self.assertFalse(any(f.exists() for f in a2a.client_cert_paths(got["url"])))
        with self.assertRaises(a2a.A2AError) as cm:              # the token alone is that client, as before
            a2a.Client(got["url"], got["token"], timeout=5).get("a2a:laptop/1")
        self.assertEqual(cm.exception.code, a2a.TASK_NOT_FOUND)
        code = a2a.pair_start("laptop")
        ctx = ssl.create_default_context(cafile=str(cert))
        req = urllib.request.Request(got["url"] + "/pair", data=json.dumps({"code": code, "cert": "not a cert"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as bad:
            urllib.request.urlopen(req, timeout=5, context=ctx)
        self.assertEqual(bad.exception.code, 400)
        again = a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{code}#{fp}")   # the code is still good
        self.assertTrue(again["bound"])
        send = a2a.Handler._send

        def older_server(handler, status, obj, *args, **kw):     # one that answers no `cert`: it bound nothing
            send(handler, status, {k: v for k, v in obj.items() if k != "cert"} if status == 200 else obj, *args, **kw)
        with mock.patch.object(a2a.Handler, "_send", older_server):
            unbound = a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('laptop')}#{fp}")
        self.assertFalse(unbound["bound"])
        self.assertFalse(any(f.exists() for f in a2a.client_cert_paths(again["url"])),
                         "an unbound token is never sent with an older certificate")
        again = a2a.pair_with(f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('laptop')}#{fp}")
        a2a.save_remote("desk", again["url"], ["claude"])
        a2a.drop_remote("desk")
        self.assertFalse(any(f.exists() for f in a2a.client_cert_paths(again["url"])), "the key goes with the node")

    def test_tokens_are_kept_as_hashes_expire_and_a_table_in_clear_is_migrated(self):
        self.assertNotIn(self.token, a2a.CLIENTS.read_text())
        entry = json.loads(a2a.CLIENTS.read_text())["alice"]
        self.assertEqual(entry["sha256"], a2a.token_hash(self.token))
        self.assertAlmostEqual(entry["expires"], time.time() + a2a.TOKEN_DAYS * 86400, delta=60)
        forever = a2a.add_client("erin", days=0)
        self.assertNotIn("expires", json.loads(a2a.CLIENTS.read_text())["erin"])
        self.assertEqual(a2a.admit_client(f"Bearer {forever}", None), ("erin", ""))
        table = a2a.stored_clients()
        table["bob"]["expires"] = int(time.time()) - 1
        a2a.save_clients(table)
        with self.assertRaises(a2a.A2AError) as cm:
            self.client(self.bob).get("a2a:bob/1")
        self.assertEqual(cm.exception.code, 401)
        self.assertIn("expired", a2a.admit_client(f"Bearer {self.bob}", None)[1])
        # the two forms written before hashing: read as they were, then rewritten without the token
        a2a.CLIENTS.write_text(json.dumps({"alice": self.token, "carol": {"token": "carol-token", "origin": "peer"}}))
        self.assertEqual(a2a.admit_client(f"Bearer {self.token}", None), ("alice", ""))
        self.assertTrue(a2a.migrate_clients())
        text = a2a.CLIENTS.read_text()
        self.assertFalse(self.token in text or "carol-token" in text)
        self.assertEqual(a2a.admit_client("Bearer carol-token", None), ("carol", ""))
        self.assertEqual(a2a.client_origin("carol"), "peer")
        self.assertFalse(a2a.migrate_clients(), "nothing left in clear")
        for bad in ({"sha256": "abc"}, {"sha256": "0" * 64, "expires": "never"}, {"sha256": "0" * 64, "cert": "x"}):
            a2a.CLIENTS.write_text(json.dumps({"mallory": bad}))
            self.assertEqual(a2a.client_table(), {}, bad)

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_pair_cli_never_lets_a_server_take_another_nodes_name(self):
        srv, cert = self.tls_server()
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        a2a.save_remote("127-0-0-1", "https://127.0.0.1:1", ["claude"])        # a node already named like it
        code = a2a.pair_start("laptop")
        p = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "pair",
                            f"a2a://127.0.0.1:{srv.server_port}/{code}#{fp}"],
                           capture_output=True, text=True, env=self.cli_env(), timeout=60)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(a2a.load_remotes()["127-0-0-1"]["url"], "https://127.0.0.1:1")
        self.assertNotIn("laptop", a2a.load_clients(), "refused before the code was spent")

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_pair_cli_registers_the_remote_and_prints_the_token_once_without_storing_it(self):
        srv, cert = self.tls_server()
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        code = a2a.pair_start("laptop")
        p = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "pair",
                            f"a2a://127.0.0.1:{srv.server_port}/{code}#{fp}", "--node", "desk"],
                           capture_output=True, text=True, env=self.cli_env(), timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        token = re.search(r"export AGENT_BRIDGE_A2A_TOKEN_DESK=(\S+)", p.stdout).group(1)
        self.assertEqual(a2a.token_hash(token), a2a.load_clients()["laptop"])   # the server's record of what it issued
        self.assertIn("bound to the client", p.stdout)
        self.assertEqual(a2a.load_remotes()["desk"]["url"], f"https://127.0.0.1:{srv.server_port}")
        client_files = [f for f in a2a.A2A_DIR.rglob("*") if f.is_file() and f.name not in ("clients.json",)]
        self.assertFalse(any(token in f.read_text(errors="replace") for f in client_files),
                         "the client side never writes the token")

    # -- the Keychain (bridgelib.vault), here an in-memory stand-in: no test touches the user's Keychain
    def fake_vault(self) -> dict:
        from bridgelib import vault
        store: dict[str, str] = {}
        for name, fn in (("available", lambda: True), ("get", store.get),
                         ("put", store.__setitem__), ("delete", lambda n: store.pop(n, None) is not None)):
            p = mock.patch.object(vault, name, fn)
            p.start()
            self.addCleanup(p.stop)
        return store

    def bridge_a2a(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("bridge_a2a_mod", str(BIN / "bridge-a2a"))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        return mod

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_pair_puts_the_token_in_the_keychain_and_doctor_checks_the_whole_path(self):
        store, cli = self.fake_vault(), self.bridge_a2a()
        srv, cert = self.tls_server()
        fp = a2a.cert_fingerprint(cert.read_text())[:a2a.FP_LEN]
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.pair(argparse.Namespace(pairing=f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('laptop')}#{fp}",
                                             node="desk", print_token=False))
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(a2a.token_hash(store["desk"]), a2a.load_clients()["laptop"])
        self.assertNotIn(store["desk"], out.getvalue(), "stored, not printed")
        self.assertIn("nothing to export", out.getvalue())
        with redirect_stdout(io.StringIO()) as listed:
            cli.remote(argparse.Namespace(rcmd="list"))
        self.assertIn("token=keychain", listed.getvalue())
        string = f"a2a://127.0.0.1:{srv.server_port}/{a2a.pair_start('laptop')}#{fp}"
        self.assertEqual(cli.pair(argparse.Namespace(pairing=string, node="desk", print_token=False)), 0)
        token = store["desk"]
        with redirect_stdout(io.StringIO()) as again, redirect_stderr(io.StringIO()):   # the same string, run twice
            self.assertEqual(cli.pair(argparse.Namespace(pairing=string, node="desk", print_token=False)), 0)
        self.assertIn("already paired", again.getvalue())
        self.assertEqual(store["desk"], token, "the working token is left as it was")
        with redirect_stdout(io.StringIO()) as report:
            self.assertEqual(cli.doctor(argparse.Namespace(node="desk")), 0, report.getvalue())
        self.assertIn("token accepted", report.getvalue())
        a2a.save_clients({k: v for k, v in a2a.stored_clients().items() if k != "laptop"})   # the server forgets it
        with redirect_stdout(io.StringIO()) as report:
            self.assertEqual(cli.doctor(argparse.Namespace(node="desk")), 1)
        self.assertIn("ask for a new invite and pair again", report.getvalue())
        with redirect_stdout(io.StringIO()):
            cli.remote(argparse.Namespace(rcmd="remove", node="desk"))
        self.assertNotIn("desk", store, "remove drops the Keychain token")
        self.assertFalse(a2a.pinned_cert_path(f"https://127.0.0.1:{srv.server_port}").exists(), "and the pin")

    def test_ask_agent_a2a_finds_the_only_remote_and_its_keychain_token_by_itself(self):
        store = self.fake_vault()
        store["desk"] = "keychain-token"
        a2a.save_remote("desk", "https://10.0.0.2:8411", ["claude"])
        o = argparse.Namespace(mode="ask", timeout=60, model=None, session=None, cont=False)
        with mock.patch.dict(os.environ, {}, clear=False):
            for var in (a2a.URL_VAR, "AGENT_BRIDGE_A2A_NODE", "AGENT_BRIDGE_A2A_TOKEN_DESK"):
                os.environ.pop(var, None)
            self.assertEqual(ADAPTERS["a2a"].argv(o, "p")[:3], ["send", "--remote", "desk"])
            self.assertEqual(ADAPTERS["a2a"].run_env(), {a2a.TOKEN_VAR: "keychain-token"})
            a2a.save_remote("lab", "https://10.0.0.3:8411", ["claude"])        # two remotes: no guess
            self.assertEqual(ADAPTERS["a2a"].node(), "")
            os.environ["AGENT_BRIDGE_A2A_TOKEN_DESK"] = "env-token"            # the environment overrides
            os.environ["AGENT_BRIDGE_A2A_NODE"] = "desk"
            self.assertEqual(ADAPTERS["a2a"].run_env(), {a2a.TOKEN_VAR: "env-token"})

    def test_inside_a_bridged_run_send_never_reads_the_keychain_even_without_the_hop_marker(self):
        store, cli = self.fake_vault(), self.bridge_a2a()
        store["desk"] = "keychain-token"
        a2a.save_remote("desk", "https://127.0.0.1:9", ["claude"])
        o = argparse.Namespace(remote="desk", url=None, prompt=["x"], timeout=3, context=None, to=None, mode="ask",
                               shape=None, model=None, add_dir=[], stream=False, pin=False, admission=False, poll=1)
        os.environ.pop("AGENT_BRIDGE_HOP", None)                  # the peer dropped the hop marker
        with mock.patch.object(cli.boardlib, "bridged_identity", return_value=("claude:task5", None)), \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.send(o), 3, "its registered ancestor is a claude run: refused")
        self.assertIn("not the a2a run", err.getvalue())
        from bridgelib import vault
        with mock.patch.object(cli.boardlib, "bridged_identity", return_value=("a2a:task1", None)), \
                mock.patch.object(vault, "token", side_effect=AssertionError("the Keychain was read in a run")), \
                mock.patch.object(a2a.Client, "card", side_effect=a2a.A2AError("stop here")), \
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            os.environ.pop(a2a.TOKEN_VAR, None)
            self.assertEqual(cli.send(o), 1, "the a2a run itself, given no token, sends none — never the Keychain's")

    def test_the_suite_switch_keeps_every_test_off_the_users_keychain(self):
        from bridgelib import vault
        self.assertEqual(os.environ.get("AGENT_BRIDGE_KEYCHAIN"), "off")
        self.assertFalse(vault.available())
        self.assertIsNone(vault.get("desk"))
        with self.assertRaises(OSError):
            vault.put("desk", "x")

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_serve_lan_makes_a_certificate_for_the_address_once(self):
        cli = self.bridge_a2a()
        o = argparse.Namespace(lan=True, bind="127.0.0.1", cert=None, key=None)
        with mock.patch.object(a2a, "lan_ip", return_value="127.0.0.1"), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.lan_tls(o), 0)
            first = Path(o.cert).read_text()
            self.assertEqual(oct(Path(o.key).stat().st_mode & 0o777), "0o600")
            self.assertEqual(cli.lan_tls(o), 0)
        self.assertEqual(Path(o.cert).read_text(), first, "the same address keeps its certificate")
        sans = {v for k, v in cli._cert_info(o.cert).get("subjectAltName", ()) if k == "IP Address"}
        self.assertEqual((o.bind, sans), ("127.0.0.1", {"127.0.0.1"}))

    def test_an_expired_code_is_refused_and_plain_http_off_loopback_never_pairs(self):
        code = a2a.pair_start("laptop", ttl=-1)
        with self.assertRaises(a2a.RpcError):
            a2a.pair_claim(code)
        self.assertEqual(oct(a2a.PAIRINGS.stat().st_mode & 0o777), "0o600")
        self.assertNotIn(code.replace("-", ""), a2a.PAIRINGS.read_text(), "only the code's hash is stored")
        valid = a2a.pair_start("laptop")                          # a good code, so only the transport rule refuses
        with mock.patch.object(self.srv, "server_address", ("192.168.1.9", self.srv.server_port)):
            req = urllib.request.Request(self.url + "/pair", data=json.dumps({"code": valid}).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 403)
        self.assertNotIn("laptop", a2a.load_clients(), "no token over plain HTTP off loopback")

    def test_a_batch_holds_one_to_thirty_two_requests(self):
        one = {"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "a2a:alice/1"}}
        status, resp = self.raw(json.dumps([]).encode(), self.token)
        self.assertEqual((status, resp["error"]["code"]), (200, a2a.INVALID_REQUEST))
        status, resp = self.raw(json.dumps([one] * (a2a.BATCH_MAX + 1)).encode(), self.token)
        self.assertEqual((status, resp["error"]["code"]), (200, a2a.INVALID_REQUEST))
        status, resp = self.raw(json.dumps([one] * a2a.BATCH_MAX).encode(), self.token)
        self.assertEqual((status, len(resp)), (200, a2a.BATCH_MAX))

    def test_removing_a_client_revokes_its_token_without_a_restart(self):
        clients = a2a.stored_clients()
        del clients["bob"]
        a2a.save_clients(clients)
        with self.assertRaises(a2a.A2AError) as cm:
            self.client(self.bob).get("a2a:bob/1")
        self.assertEqual(cm.exception.code, 401)
        bob_again = a2a.add_client("bob")                 # and a new token works on the next request, no restart
        with self.assertRaises(a2a.A2AError) as cm:
            self.client(bob_again).get("a2a:bob/1")
        self.assertEqual(cm.exception.code, a2a.TASK_NOT_FOUND)   # past the token check: there is simply no task 1

    # -- the mapping onto the board
    def test_send_becomes_a_turn_on_the_clients_own_topic(self):
        task = self.client().send("Review src/retry.py for retry bugs.", to="cursor", shape="file:line findings")
        self.assertEqual(task["status"]["state"], "submitted")
        self.assertRegex(task["contextId"], r"^a2a:alice:[0-9a-f]{12}$")   # none sent: a new thread
        self.assertRegex(task["id"], r"^a2a:alice/\d+$")
        self.assertEqual(task["history"][0]["role"], "user")
        self.assertEqual(task["history"][0]["parts"][0]["text"], "Review src/retry.py for retry bugs.")
        self.assertEqual(task["metadata"]["to"], "cursor")
        tid = self.tid()
        self.assertEqual(boardlib.members(self.conn, tid), [{"agent": "a2a:alice", "role": "leader"}])
        req = self.conn.execute("SELECT author, kind, body, addressee FROM messages WHERE topic_id=? AND seq=?",
                                (tid, self.seq_of(task))).fetchone()
        self.assertEqual((req["author"], req["kind"], req["addressee"]), ("a2a:alice", "request", "cursor"))
        self.assertEqual(boardlib.header(req["body"]),
                         {"shape": "file:line findings", "mode": "ask", "dir": str(self.work),
                          "message-id": task["history"][0]["messageId"], "context": task["contextId"]})
        board_task = self.conn.execute("SELECT * FROM tasks WHERE topic_id=? AND request_seq=?",
                                       (tid, self.seq_of(task))).fetchone()
        self.assertEqual((board_task["assignee"], board_task["status"], board_task["origin"], board_task["dir"]),
                         ("cursor", "queued", "user", str(self.work)))
        self.assertEqual(task["metadata"]["board"]["task"], board_task["id"])
        self.assertEqual(self.client().get(task["id"])["status"]["state"], "submitted")
        accepted = self.client().send("Review it.", to="cursor", accept="names the bug;\nsays why")
        req = self.conn.execute("SELECT body FROM messages WHERE topic_id=? AND seq=?",
                                (tid, self.seq_of(accepted))).fetchone()
        self.assertEqual(boardlib.header(req["body"])["accept"], "names the bug; says why")   # one header line
        listed = self.client().send("Review it.", to="cursor", accept=["names the bug", "says why"])
        req = self.conn.execute("SELECT body FROM messages WHERE topic_id=? AND seq=?",
                                (tid, self.seq_of(listed))).fetchone()
        self.assertEqual(boardlib.header(req["body"])["accept"], "names the bug; says why")   # a list: one per item
        with self.assertRaises(a2a.A2AError):          # `a; b` in one item would shift every later criterion's number
            self.client().send("Review it.", to="cursor", accept=["names the bug", "a; b"])

    def test_a_client_the_operator_marked_peer_queues_peer_turns_and_the_mark_survives_a_rewrite(self):
        carol = a2a.add_client("carol", peer=True)
        a2a.add_client("dave")                                   # a rewrite of the table after carol's entry
        self.assertEqual(a2a.client_origin("carol"), "peer")
        self.assertEqual(a2a.client_origin("alice"), "user")
        self.assertEqual(json.loads(a2a.CLIENTS.read_text())["alice"]["origin"], "user")   # kept through the rewrite
        task = self.client(carol).send("Review it.")
        row = self.conn.execute("SELECT origin, requested_by FROM tasks WHERE id=?",
                                (task["metadata"]["board"]["task"],)).fetchone()
        self.assertEqual((row["origin"], row["requested_by"]), ("peer", "a2a:carol"))
        mine = self.client().send("Review it too.")
        self.assertEqual(self.conn.execute("SELECT origin FROM tasks WHERE id=?",
                                           (mine["metadata"]["board"]["task"],)).fetchone()["origin"], "user")

    def test_a_hand_edited_client_entry_with_a_bad_origin_authenticates_nobody(self):
        a2a.CLIENTS.write_text(json.dumps({"alice": {"token": self.token, "origin": "admin"},
                                           "bob": {"token": self.bob, "origin": "peer"}}))
        self.assertEqual(sorted(a2a.load_clients()), ["bob"])
        with self.assertRaises(a2a.A2AError) as cm:
            self.client().get("a2a:alice/1")
        self.assertEqual(cm.exception.code, 401)

    def test_dispatch_and_reply_drive_the_states(self):
        task = self.client().send("Review it.")
        tid, seq = self.tid(), self.seq_of(task)
        board_task = task["metadata"]["board"]["task"]
        boardlib.task_claim(self.conn, "claude:task1", "claude", board_task)          # what dispatch does
        self.assertEqual(self.client().get(task["id"])["status"]["state"], "working")
        boardlib.post(self.conn, tid, "claude:task1", ANSWER, "answer", seq, "a2a:alice")
        done = self.client().get(task["id"])
        self.assertEqual(done["status"]["state"], "completed")
        self.assertEqual(a2a.text_of(done), ANSWER)
        self.assertEqual([m["role"] for m in done["history"]], ["user", "agent"])
        self.assertEqual(done["metadata"]["board"]["status"], "unverified", "the reply closed the board task too")
        self.assertEqual(done["metadata"]["level"], "claimed")              # completed on the run's word alone

    def test_a_run_that_asked_back_fails_with_its_question(self):
        task = self.client().send("Review it.")
        board_task = task["metadata"]["board"]["task"]
        boardlib.task_claim(self.conn, "claude:task1", "claude", board_task)
        env = {"AGENT_BRIDGE_IDENTITY": "claude:task1", "AGENT_BRIDGE_TASK": str(board_task)}
        with mock.patch.dict(os.environ, env):
            run = runner.BoardRun(ADAPTERS["claude"], True, Path(self.tmp.name) / "run.json", 60)
        with redirect_stderr(io.StringIO()):
            run.finish(0, Parsed("[[ASK]] which branch is the release?"))
        run.board.close()
        asked = self.client().get(task["id"])
        self.assertEqual(asked["status"]["state"], "failed")                # a client sends it again with the answer
        self.assertEqual(asked["metadata"]["board"]["status"], "asked")
        self.assertIn("which branch is the release?", a2a.text_of(asked))

    def test_blocked_fails_and_cancel_withdraws(self):
        task = self.client().send("Review it.")
        boardlib.post(self.conn, self.tid(), "claude#9", "missing: the spec root; default: none", "blocked",
                      self.seq_of(task), "a2a:alice")
        failed = self.client().get(task["id"])
        self.assertEqual(failed["status"]["state"], "failed")
        self.assertEqual(a2a.text_of(failed), "missing: the spec root; default: none")
        self.assertEqual(failed["artifacts"], [])
        second = self.client().send("Review it again.")
        canceled = self.client().cancel(second["id"])
        self.assertEqual(canceled["status"]["state"], "canceled")
        self.assertEqual(canceled["metadata"]["board"]["status"], "cancelled")
        with self.assertRaises(a2a.A2AError) as cm:
            self.client().cancel(second["id"])
        self.assertEqual(cm.exception.code, a2a.NOT_CANCELABLE)
        self.assertEqual(self.client().get(second["id"])["status"]["state"], "canceled")

    def test_a_client_holds_at_most_five_open_turns(self):
        ids = [self.client().send(f"Review part {n}.")["id"] for n in range(boardlib.PEER_OPEN_TASKS)]
        with self.assertRaises(a2a.A2AError) as cm:
            self.client().send("Review part 6.")
        self.assertEqual(cm.exception.code, a2a.INVALID_PARAMS)
        self.assertIn("peer task limit", str(cm.exception))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], boardlib.PEER_OPEN_TASKS)
        self.client().cancel(ids[0])                                           # room again once one closes
        self.assertEqual(self.client().send("Review part 6.")["status"]["state"], "submitted")
        self.assertEqual(self.client(self.bob).send("Mine.")["status"]["state"], "submitted")   # per client topic

    def test_a_context_names_the_clients_thread_and_rides_on_its_turn(self):
        def context_of(task: dict) -> str:
            req = self.conn.execute("SELECT body FROM messages WHERE topic_id=? AND seq=?",
                                    (self.tid(), self.seq_of(task))).fetchone()
            return boardlib.header(req["body"])["context"]

        first, second = self.client().send("One."), self.client().send("Two.")
        self.assertNotEqual(first["contextId"], second["contextId"], "none sent: each send starts its own thread")
        for sent, resolved in ((first["contextId"], first["contextId"]), ("t1", "a2a:alice:t1"),
                               ("a2a:alice:t1", "a2a:alice:t1"), ("a2a:alice", "a2a:alice")):
            with self.subTest(sent=sent):
                task = self.client().send("Go on.", context=sent)
                self.client().cancel(task["id"])                       # under the open-turn cap
                self.assertEqual((task["contextId"], context_of(task)), (resolved, resolved))
                self.assertEqual(self.client().get(task["id"])["contextId"], resolved)
        for bad in ("a2a:alice:", "a2a:alice::x", "a2a:bob:t1", "has space"):
            with self.subTest(bad=bad), self.assertRaises(a2a.A2AError) as cm:
                self.client().send("x", context=bad)
            self.assertEqual(cm.exception.code, a2a.INVALID_PARAMS)

    def test_a_client_sees_only_its_own_tasks_and_errors_carry_their_codes(self):
        task = self.client().send("Review it.")
        for call, code in ((lambda: self.client(self.bob).get(task["id"]), a2a.TASK_NOT_FOUND),
                           (lambda: self.client().get("nonsense"), a2a.TASK_NOT_FOUND),
                           (lambda: self.client().rpc("tasks/foo", {}), a2a.METHOD_NOT_FOUND),
                           (lambda: self.client().rpc("message/stream", {}), a2a.INVALID_PARAMS),
                           (lambda: self.client().rpc("tasks/pushNotificationConfig/set", {}), a2a.PUSH_UNSUPPORTED),
                           (lambda: self.client().send("x", to="codex"), a2a.INVALID_PARAMS),
                           (lambda: self.client().send("x", mode="write"), a2a.INVALID_PARAMS),
                           (lambda: self.client().send("x", context="a2a:bob"), a2a.INVALID_PARAMS),
                           (lambda: self.client().rpc("message/send", {"message": {"parts": []}}), a2a.INVALID_PARAMS)):
            with self.subTest(code=code), self.assertRaises(a2a.A2AError) as cm:
                call()
            self.assertEqual(cm.exception.code, code)
        status, resp = self.raw(b"{not json", self.token)
        self.assertEqual((status, resp["error"]["code"]), (200, a2a.PARSE_ERROR))
        status, resp = self.raw(json.dumps({"method": "tasks/get"}).encode(), self.token)
        self.assertEqual(resp["error"]["code"], a2a.INVALID_REQUEST)
        status, resp = self.raw(json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": task["id"]}},
                                            {"jsonrpc": "2.0", "id": 2, "method": "nope"}]).encode(), self.token)
        self.assertEqual([r.get("id") for r in resp], [1, 2])
        self.assertEqual(resp[0]["result"]["id"], task["id"])
        self.assertEqual(resp[1]["error"]["code"], a2a.METHOD_NOT_FOUND)

    def test_blocking_send_waits_for_the_reply(self):
        self.reply_when_asked("answer", ANSWER)
        task = self.client().send("Review it.", blocking=True)
        self.assertEqual(task["status"]["state"], "completed")
        self.assertEqual(a2a.text_of(task), ANSWER)

    def test_client_refuses_a_redirect_so_the_token_never_follows_one(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        hits: list[str] = []

        class Redirector(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Redirector)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(a2a.A2AError) as cm:
                a2a.Client(f"http://127.0.0.1:{srv.server_port}", "secret", timeout=5).card()
            self.assertEqual(cm.exception.code, 302)
            self.assertEqual(hits, ["/.well-known/agent-card.json"], "one request, no second hop")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_a_stalled_or_dropped_connection_is_an_a2a_error_not_a_traceback(self):
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)                                      # accepts, never answers: the client's socket timeout fires
        self.addCleanup(srv.close)
        with self.assertRaises(a2a.A2AError) as cm:
            a2a.Client(f"http://127.0.0.1:{srv.getsockname()[1]}", "t", timeout=0.3).card()
        self.assertIn("cannot reach", str(cm.exception))

    def test_add_client_rejects_bad_names_and_keeps_the_token_file_private(self):
        for bad in ("a b", "x/y", "", "+", "task7"):                      # task7 would be the turn run a2a:task7
            with self.subTest(bad=bad), self.assertRaises((ValueError, boardlib.BoardError)):
                a2a.add_client(bad)
        self.assertEqual(oct(a2a.CLIENTS.stat().st_mode & 0o777), "0o600")
        self.assertEqual(sorted(a2a.load_clients()), ["alice", "bob"])

    # -- the CLI client and the adapter
    def cli_env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("AGENT_BRIDGE_") and not k.lower().endswith("_proxy")}   # loopback, no proxy
        env.update({"HOME": str(self.home), "USER": "tester", a2a.TOKEN_VAR: self.token,
                    "AGENT_BRIDGE_KEYCHAIN": "off"})
        env.update(extra)
        return env

    # -- admission (docs/FEDERATION.md §5): a dispatcher's send is refused rather than queued
    def git_work(self, origin: str = "git@github.com:acme/app.git") -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t"}
        for cmd in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "base"], ["remote", "add", "origin", origin]):
            subprocess.run(["git", "-C", str(self.work), *cmd], env=env, check=True, capture_output=True)
        return subprocess.run(["git", "-C", str(self.work), "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()

    def tasks(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]

    def test_admission_refuses_a_busy_family_and_queues_nothing_and_a_plain_send_still_queues(self):
        self.client().send("First.", to="claude", admission={"repo": None})
        with self.assertRaises(a2a.A2AError) as cm:
            self.client(self.bob).send("Second.", to="claude", admission={"repo": None})
        self.assertEqual(cm.exception.code, a2a.BUSY)
        self.assertEqual(self.tasks(), 1, "a refused send posts nothing")
        self.client(self.bob).send("Second, queued.", to="claude")             # no admission: today's queueing
        self.assertEqual(self.tasks(), 2)
        self.client(self.bob).send("Cursor is free.", to="cursor", admission={"repo": None})
        core.QUOTA_DIR.mkdir(parents=True, exist_ok=True)
        core.quota_mark("cursor", "usage limit")
        with self.assertRaises(a2a.A2AError) as cm:
            self.client().send("Out of quota.", to="cursor", admission={"repo": None})
        self.assertEqual(cm.exception.code, a2a.BUSY)

    def test_admission_with_a_repo_needs_the_same_origin_at_a_commit_this_server_has(self):
        head = self.git_work()
        same = {"origin": a2a.normalize_origin("https://GitHub.com/acme/app"), "base": head}
        self.client().send("Same repo.", to="claude", admission={"repo": same})
        for bad in ({**same, "origin": "github.com/acme/other"}, {**same, "base": "0" * 40},
                    {**same, "base": "HEAD; rm -rf /"}, "github.com/acme/app"):
            with self.assertRaises(a2a.A2AError) as cm:
                self.client().send("Not served.", to="cursor", admission={"repo": bad})
            self.assertEqual(cm.exception.code, a2a.NOT_SERVED, bad)
        self.assertEqual(self.tasks(), 1)

    def test_origin_spellings_of_one_repository_normalise_alike_and_a_local_path_is_no_identity(self):
        for url in ("git@github.com:acme/app.git", "ssh://git@github.com/acme/app", "https://u:p@GitHub.com/acme/app.git/",
                    "https://github.com/acme/app", "github.com:acme/app"):
            self.assertEqual(a2a.normalize_origin(url), "github.com/acme/app", url)
        self.assertEqual(a2a.normalize_origin("gitlab.com:acme/app"), "gitlab.com/acme/app")
        for local in ("/Users/someone/src/app.git", "file:///Users/someone/src/app", "../app.git", "https://[bad"):
            self.assertEqual(a2a.normalize_origin(local), "", local)
        self.git_work(origin="/Users/someone/src/app.git")
        self.assertIsNone(a2a.repo_identity(self.work), "a clone of a local path sends no repository identity")

    def test_admission_counts_an_any_task_a_family_run_has_claimed(self):
        tid = boardlib.topic_id(self.conn, "room:x", "user:tester")
        boardlib.task_add(self.conn, tid, "local work", "b", "user:tester", False, assignee="any")
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by='claude:task1'")
        with self.assertRaises(a2a.A2AError) as cm:
            self.client().send("Busy?", to="claude", admission={"repo": None})
        self.assertEqual(cm.exception.code, a2a.BUSY)
        self.client().send("Cursor is free.", to="cursor", admission={"repo": None})

    def test_a_client_removed_between_the_token_check_and_the_post_counts_as_peer(self):
        self.assertEqual(a2a.client_origin("nobody"), "peer")

    def test_send_cli_with_admission_exits_75_when_busy_and_76_when_the_repo_is_not_served(self):
        self.git_work()
        self.client().send("Taken.", to="claude")
        argv = [sys.executable, str(BIN / "bridge-a2a"), "send", "--url", self.url, "--to", "claude", "--admission",
                "--timeout", "20", "--", "Review it."]
        p = subprocess.run(argv, capture_output=True, text=True, env=self.cli_env(), timeout=60, cwd=str(self.work))
        self.assertEqual(p.returncode, 75, p.stderr)
        other = Path(self.tmp.name) / "other"                    # a checkout of another repository
        subprocess.run(["git", "clone", "-q", str(self.work), str(other)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(other), "remote", "set-url", "origin", "git@github.com:acme/other.git"],
                       check=True, capture_output=True)
        argv[argv.index("claude")] = "cursor"
        self.cfg.allow_write = True                              # the receiver-host case of ruling 6 is a write
        write = argv[:-2] + ["--mode", "write", "--", "Fix it."]
        p = subprocess.run(write, capture_output=True, text=True, env=self.cli_env(), timeout=60, cwd=str(other))
        self.assertEqual(p.returncode, 76, p.stderr)
        self.assertEqual(self.tasks(), 1)
        bare = Path(self.tmp.name) / "bare"                      # a write from a checkout with no origin: decided here
        subprocess.run(["git", "init", "-q", str(bare)], check=True, capture_output=True)
        p = subprocess.run(write, capture_output=True, text=True, env=self.cli_env(), timeout=60, cwd=str(bare))
        self.assertEqual(p.returncode, 76, p.stderr)
        self.assertEqual(self.tasks(), 1, "nothing was sent")
        ask = subprocess.run(argv[:-4] + ["--timeout", "3", "--", "Review it."], capture_output=True, text=True,
                             env=self.cli_env(), timeout=60, cwd=str(other))
        self.assertNotIn(ask.returncode, (75, 76), "an ask crosses without a repository check, as it always did")
        self.assertEqual(self.tasks(), 2)

    def test_an_owner_host_send_asks_admission_without_a_repository(self):
        self.git_work()
        other = Path(self.tmp.name) / "other"                    # a checkout this server does not serve
        subprocess.run(["git", "clone", "-q", str(self.work), str(other)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(other), "remote", "set-url", "origin", "git@github.com:acme/other.git"],
                       check=True, capture_output=True)
        self.cfg.allow_write = True
        argv = [sys.executable, str(BIN / "bridge-a2a"), "send", "--url", self.url, "--to", "claude", "--admission",
                "--timeout", "3", "--mode", "write", "--", "Return a diff."]
        refused = subprocess.run(argv, capture_output=True, text=True, env=self.cli_env(), timeout=60, cwd=str(other))
        self.assertEqual(refused.returncode, 76, refused.stderr)
        argv[argv.index("write")] = "plan"                      # how dispatch sends an owner-host task
        owner = subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd=str(other),
                               env=self.cli_env(AGENT_BRIDGE_A2A_HOST="owner"))
        self.assertNotIn(owner.returncode, (75, 76), owner.stderr)    # admitted: the files travel in the prompt
        self.assertEqual(self.tasks(), 1)

    def test_a_busy_code_after_the_task_was_queued_is_a_plain_failure_never_75(self):
        # only the admission send itself can be refused: a -32010 from a later tasks/get means the remote kept the task,
        # so exit 75 there would re-queue it here too and run it twice
        real, calls = a2a.task_view, {"n": 0}

        def view(*a, **kw):
            calls["n"] += 1
            if calls["n"] > 1:                                   # the send's own view passes; every poll after fails
                raise a2a.RpcError(a2a.BUSY, "busy")
            return real(*a, **kw)
        self.git_work()
        argv = [sys.executable, str(BIN / "bridge-a2a"), "send", "--url", self.url, "--to", "claude", "--admission",
                "--timeout", "20", "--poll", "0.2", "--", "Review it."]
        with mock.patch.object(a2a, "task_view", view):
            p = subprocess.run(argv, capture_output=True, text=True, env=self.cli_env(), timeout=60, cwd=str(self.work))
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(self.tasks(), 1, "the task was queued there")

    # -- remotes (docs/FEDERATION.md §6): a file of URLs and families; each token only in AGENT_BRIDGE_A2A_TOKEN_<NODE>
    def remote_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "remote", *args], capture_output=True,
                              text=True, env=self.cli_env(), timeout=60)

    def test_remote_add_keeps_no_token_on_disk_and_refuses_what_could_not_be_sent_to(self):
        p = self.remote_cli("add", "box-a", "--url", self.url, "--families", "claude,cursor")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("AGENT_BRIDGE_A2A_TOKEN_BOX_A", p.stdout, "it says where the token goes")
        remotes = self.home / ".agent-bridge" / "state" / "a2a" / "remotes.json"
        self.assertEqual(json.loads(remotes.read_text()), {"box-a": {"url": self.url, "families": ["claude", "cursor"]}})
        self.assertIn("box-a", self.remote_cli("list").stdout)
        for bad in (["add", "Box", "--url", self.url, "--families", "claude"],
                    ["add", "box-b", "--url", "ftp://x", "--families", "claude"],
                    ["add", "box-b", "--url", self.url, "--families", "a2a"],
                    ["add", "box-b", "--url", "http://u:secret@127.0.0.1:9", "--families", "claude"]):
            self.assertEqual(self.remote_cli(*bad).returncode, 2, bad)
        clash = self.remote_cli("add", "box_a", "--url", self.url, "--families", "claude")
        self.assertEqual(clash.returncode, 2, "box_a would share box-a's token variable")
        self.assertIn("AGENT_BRIDGE_A2A_TOKEN_BOX_A", clash.stderr)
        self.assertEqual(self.remote_cli("remove", "box-a").returncode, 0)
        self.assertEqual(self.remote_cli("remove", "box-a").returncode, 1)

    def test_send_to_a_named_remote_uses_its_url_from_the_file_and_its_token_from_the_environment(self):
        self.assertEqual(self.remote_cli("add", "box-a", "--url", self.url, "--families", "claude").returncode, 0)
        self.reply_when_asked("answer", ANSWER)
        env = {k: v for k, v in self.cli_env().items() if k not in (a2a.URL_VAR, a2a.TOKEN_VAR)}
        argv = [sys.executable, str(BIN / "bridge-a2a"), "send", "--remote", "box-a", "--to", "claude",
                "--timeout", "20", "--poll", "0.2", "--", "Review it."]
        for shell in (env, {**env, a2a.TOKEN_VAR: "another-remotes-token"}):
            no_token = subprocess.run(argv, capture_output=True, text=True, env=shell, timeout=60)
            self.assertEqual(no_token.returncode, 2, "no node token: refused, and the generic one is never used")
            self.assertIn("no token for box-a — pair again", no_token.stderr)
        self.assertEqual(self.tasks(), 0, "nothing reached the remote")
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                           env={**env, "AGENT_BRIDGE_A2A_TOKEN_BOX_A": self.token})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout.splitlines()[-1])["text"], ANSWER)
        unknown = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "send", "--remote", "nope", "--", "x"],
                                 capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(unknown.returncode, 2)

    def test_the_adapter_names_the_node_dispatch_chose_and_its_family(self):
        o = argparse.Namespace(mode="ask", timeout=60, model=None, session=None, cont=False)
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_A2A_NODE": "box-a", "AGENT_BRIDGE_A2A_TO": "cursor",
                                          "AGENT_BRIDGE_TASK": "7"}):
            argv = ADAPTERS["a2a"].argv(o, "p")
        self.assertEqual(argv[:3], ["send", "--remote", "box-a"])
        self.assertNotIn("--url", argv)
        self.assertEqual(argv[argv.index("--to") + 1], "cursor")
        self.assertIn("--admission", argv)
        with mock.patch.dict(os.environ, {a2a.URL_VAR: "http://h:1"}):
            self.assertEqual(ADAPTERS["a2a"].argv(o, "p")[:3], ["send", "--url", "http://h:1"])

    def test_send_cli_prints_json_lines_the_adapter_reads(self):
        self.reply_when_asked("answer", ANSWER)
        p = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "send", "--url", self.url, "--to", "claude",
                            "--timeout", "20", "--poll", "0.2", "--", "Review it."],
                           capture_output=True, text=True, env=self.cli_env(), timeout=60, check=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        events = [json.loads(ln) for ln in p.stdout.splitlines()]
        self.assertEqual(events[0]["type"], "card")
        self.assertEqual(events[0]["agent"], "test-bridge")
        self.assertEqual(next(e["state"] for e in events if e["type"] == "task"), "submitted")
        self.assertEqual(events[-1]["type"], "result")
        self.assertEqual((events[-1]["state"], events[-1]["text"]), ("completed", ANSWER))
        parsed = ADAPTERS["a2a"].parse(p.stdout)
        self.assertEqual((parsed.result, parsed.is_error), (ANSWER, False))
        self.assertRegex(parsed.session, r"^a2a:alice:[0-9a-f]{12}$")
        self.assertIn("state=completed", parsed.extra)
        self.assertEqual(json.loads(a2a.LAST_CONTEXT.read_text())[self.url], parsed.session)
        # the next send with --context last continues the same thread: its turn carries that context
        self.reply_when_asked("blocked", "missing: the build log; default: none", after=1)
        p2 = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "send", "--url", self.url, "--context", "last",
                             "--timeout", "20", "--poll", "0.2", "--", "And the build?"],
                            capture_output=True, text=True, env=self.cli_env(), timeout=60, check=False)
        self.assertEqual(p2.returncode, 1, p2.stderr)
        self.assertIn("[a2a] failed: missing: the build log", p2.stderr)
        last = self.conn.execute("SELECT body FROM messages WHERE topic_id=? AND kind='request' ORDER BY seq DESC "
                                 "LIMIT 1", (self.tid(),)).fetchone()
        self.assertEqual(boardlib.header(last["body"])["context"], parsed.session)
        bad = ADAPTERS["a2a"].parse(p2.stdout)
        self.assertTrue(bad.is_error)
        self.assertIn("A2A task failed: missing: the build log", bad.result)
        self.assertEqual(ADAPTERS["a2a"].parse("").is_error, True)
        no_url = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "send", "--", "x"], capture_output=True,
                                text=True, env={k: v for k, v in self.cli_env().items() if k != a2a.URL_VAR},
                                timeout=60, check=False)
        self.assertEqual(no_url.returncode, 2)

    def test_send_refuses_a_second_hop_unless_it_is_the_a2a_run_itself(self):
        before = self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        hop = self.cli_env(AGENT_BRIDGE_HOP="1", AGENT_BRIDGE_IDENTITY="cursor#4")   # a Cursor peer with a shell
        p = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "send", "--url", self.url, "--timeout", "5",
                            "--", "Relay this."], capture_output=True, text=True, env=hop, timeout=60)
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("hop", p.stderr)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], before, "nothing was sent")
        self.reply_when_asked("answer", ANSWER)
        own = self.cli_env(AGENT_BRIDGE_HOP="1", AGENT_BRIDGE_IDENTITY="a2a#4")      # what ask-agent a2a sets
        p = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "send", "--url", self.url, "--timeout", "20",
                            "--poll", "0.2", "--", "Review it."], capture_output=True, text=True, env=own, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_send_cli_withdraws_the_task_when_its_timeout_passes(self):
        # nobody dispatches: the client gives up, and the request must not stay queued for a human to run later
        p = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "send", "--url", self.url, "--to", "claude",
                            "--timeout", "1", "--poll", "0.2", "--", "Nobody answers this."],
                           capture_output=True, text=True, env=self.cli_env(), timeout=60, check=False)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("[a2a] timeout", p.stderr)
        events = [json.loads(ln) for ln in p.stdout.splitlines()]
        self.assertEqual(events[-1]["state"], "timeout")
        self.assertIn("canceled", [e.get("state") for e in events if e["type"] == "task"])
        tid = events[-1]["task_id"]
        self.assertEqual(self.client().get(tid)["status"]["state"], "canceled")
        row = self.conn.execute("SELECT status FROM tasks WHERE request_seq=?", (self.seq_of({"id": tid}),)).fetchone()
        self.assertEqual(row["status"], "cancelled")

    def test_ask_agent_a2a_reaches_the_server_through_the_real_binary(self):
        self.reply_when_asked("answer", ANSWER)
        env = self.cli_env(**{a2a.URL_VAR: self.url})
        p = subprocess.run([sys.executable, str(BIN / "ask-agent"), "a2a", "--no-board", "-d", str(self.work),
                            "-t", "30", "Review it."], capture_output=True, text=True, env=env, timeout=90, check=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(ANSWER, p.stdout)
        self.assertIn("[bridge] agent=a2a session=a2a:alice", p.stdout)
        self.assertNotIn(self.token, p.stdout + p.stderr, "the token never appears in output or argv")
        dry = subprocess.run([sys.executable, str(BIN / "ask-agent"), "a2a", "--dry-run", "-d", str(self.work), "q"],
                             capture_output=True, text=True, env=env, timeout=60, check=False)
        self.assertNotIn(self.token, dry.stdout)
        self.assertEqual(json.loads(dry.stdout)["binary"], str(BIN / "bridge-a2a"))
        with_dir = subprocess.run([sys.executable, str(BIN / "ask-agent"), "a2a", "--dry-run", "-d", str(self.work),
                                   "--add-dir", str(self.home), "q"], capture_output=True, text=True, env=env,
                                  timeout=60)
        self.assertNotIn("--add-dir", json.loads(with_dir.stdout)["argv"], "a local path grant never leaves the machine")

    def turn_to_a2a(self, shape: str = "one line") -> tuple[int, int, int]:
        """A local room with a turn for the remote, claimed the way dispatch claims it: (topic id, request seq, task id)."""
        tid, _ = boardlib.open_topic(self.conn, "room:r", "user:tester", False)
        seq = boardlib.post(self.conn, tid, "user:tester", f"shape: {shape}\n\nReview it.", "request", to="a2a")
        task = self.conn.execute("SELECT id FROM tasks WHERE request_seq=? AND topic_id=?", (seq, tid)).fetchone()["id"]
        self.conn.execute("UPDATE tasks SET status='claimed', claimed_by=? WHERE id=?", (f"a2a:task{task}", task))
        self.conn.commit()
        return tid, seq, task

    def dispatched(self, task: int, *args: str) -> subprocess.CompletedProcess:
        env = self.cli_env(**{a2a.URL_VAR: self.url, "AGENT_BRIDGE_TASK": str(task),
                              "AGENT_BRIDGE_IDENTITY": f"a2a:task{task}"})
        return subprocess.run([sys.executable, str(BIN / "ask-agent"), "a2a", "-d", str(self.work), "-t", "30", *args,
                               "Review it."], capture_output=True, text=True, env=env, timeout=90)

    def test_a_dispatched_turn_to_a2a_closes_its_request_through_the_bridge(self):
        tid, seq, task = self.turn_to_a2a()
        self.reply_when_asked("answer", ANSWER)
        p = self.dispatched(task)
        self.assertEqual(p.returncode, 0, p.stderr)
        (reply,) = self.conn.execute("SELECT author, kind, body, addressee FROM messages WHERE topic_id=? AND reply_to=?",
                                     (tid, seq)).fetchall()
        self.assertEqual(tuple(reply), (f"a2a:task{task}", "answer", ANSWER, "user:tester"))
        self.assertEqual(boardlib.open_requests_to(self.conn, tid, f"a2a:task{task}"), 0)
        row = self.conn.execute("SELECT status, result FROM tasks WHERE id=?", (task,)).fetchone()
        self.assertEqual((row["status"], row["result"]), ("unverified", ANSWER))  # cite unresolved
        self.assertNotIn(self.token, p.stdout + p.stderr)

    def test_a_dispatched_turn_reaches_a_named_remote_and_no_local_peer_ever_holds_a_remote_token(self):
        self.assertEqual(self.remote_cli("add", "box-a", "--url", self.url, "--families", "claude").returncode, 0)
        tid, seq, task = self.turn_to_a2a()
        self.reply_when_asked("answer", ANSWER)
        env = {k: v for k, v in self.cli_env().items() if k not in (a2a.URL_VAR, a2a.TOKEN_VAR)}
        env.update({"AGENT_BRIDGE_TASK": str(task), "AGENT_BRIDGE_IDENTITY": f"a2a:task{task}",
                    "AGENT_BRIDGE_A2A_NODE": "box-a", "AGENT_BRIDGE_A2A_TO": "claude",
                    "AGENT_BRIDGE_A2A_TOKEN_BOX_A": self.token})          # the dispatcher's shell holds it
        p = subprocess.run([sys.executable, str(BIN / "ask-agent"), "a2a", "-d", str(self.work), "-t", "30",
                            "Review it."], capture_output=True, text=True, env=env, timeout=90)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.conn.execute("SELECT kind FROM messages WHERE topic_id=? AND reply_to=?",
                                           (tid, seq)).fetchone()["kind"], "answer")
        self.assertNotIn(self.token, p.stdout + p.stderr)
        # what each run's environment is built from: the a2a run gets its node's token, under the generic name only;
        # any other peer gets no remote token at all — so a peer that calls bridge-a2a itself is refused (401)
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_A2A_TOKEN_BOX_A": self.token, "AGENT_BRIDGE_A2A_NODE": "box-a"}):
            a2a_run = core.peer_env(ADAPTERS["a2a"].run_env(), ADAPTERS["a2a"].env_keep)
            claude_run = core.peer_env(ADAPTERS["claude"].run_env(), ADAPTERS["claude"].env_keep)
        self.assertEqual(a2a_run.get(a2a.TOKEN_VAR), self.token)
        self.assertNotIn("AGENT_BRIDGE_A2A_TOKEN_BOX_A", a2a_run)
        self.assertNotIn(self.token, claude_run.values())
        with mock.patch.dict(os.environ, {a2a.TOKEN_VAR: "another-remotes-token", "AGENT_BRIDGE_A2A_NODE": "box-a"}):
            tokenless = core.peer_env(ADAPTERS["a2a"].run_env(), ADAPTERS["a2a"].env_keep)
        self.assertEqual(tokenless[a2a.TOKEN_VAR], "", "a node with no token never gets another remote's")
        spoof = [sys.executable, str(BIN / "bridge-a2a"), "send", "--remote", "box-a", "--timeout", "5", "--", "x"]
        peer = {**claude_run, "HOME": str(self.home), "AGENT_BRIDGE_IDENTITY": "a2a:task1"}
        as_run = subprocess.run(spoof, capture_output=True, text=True, timeout=60, env=peer)   # hop marker kept
        self.assertEqual(as_run.returncode, 1, as_run.stderr)
        self.assertIn("unauthorized", as_run.stderr)
        no_hop = subprocess.run(spoof, capture_output=True, text=True, timeout=60,
                                env={k: v for k, v in peer.items() if k != "AGENT_BRIDGE_HOP"})   # marker dropped
        self.assertEqual(no_hop.returncode, 2, no_hop.stderr)

    def test_a_remote_blocked_fails_the_turn_with_a_missing_line(self):
        tid, seq, task = self.turn_to_a2a()
        self.reply_when_asked("blocked", "missing: the build log; default: none")
        p = self.dispatched(task)
        self.assertEqual(p.returncode, 1, p.stderr)
        (reply,) = self.conn.execute("SELECT author, kind, body FROM messages WHERE topic_id=? AND reply_to=?",
                                     (tid, seq)).fetchall()
        self.assertEqual((reply["author"], reply["kind"]), (f"a2a:task{task}", "blocked"))
        self.assertTrue(reply["body"].startswith("missing: "), reply["body"])
        self.assertIn("the build log", reply["body"])
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?", (task,)).fetchone()["status"], "failed")

    # -- the server's own hygiene
    def test_a_client_added_or_removed_while_the_server_runs_takes_effect_at_once(self):
        carol = a2a.add_client("carol")
        with self.assertRaises(a2a.A2AError) as cm:
            a2a.Client(self.url, carol, timeout=10).get("a2a:carol/1")
        self.assertEqual(cm.exception.code, a2a.TASK_NOT_FOUND, "authenticated: the table was re-read")
        clients = a2a.stored_clients()
        del clients["carol"]
        a2a.save_clients(clients)
        with self.assertRaises(a2a.A2AError) as cm:
            a2a.Client(self.url, carol, timeout=10).get("a2a:carol/1")
        self.assertEqual(cm.exception.code, 401)
        self.assertEqual(oct(a2a.CLIENTS.parent.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(a2a.CLIENTS.stat().st_mode & 0o777), "0o600")

    def test_a_bad_configuration_is_refused_before_anything_is_posted(self):
        req = {"jsonrpc": "2.0", "id": 1, "method": "message/send",
               "params": {"message": a2a.message("user", "Review it."), "configuration": "yes"}}
        _, resp = self.raw(json.dumps(req).encode(), self.token)
        self.assertEqual(resp["error"]["code"], a2a.INVALID_PARAMS)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0,
                         "a retrying client must not find a task it was told failed")

    def test_internal_errors_and_failure_notes_carry_nothing_local(self):
        with mock.patch.object(a2a, "task_view", side_effect=RuntimeError("/home/op/.agent-bridge/state/x")):
            with self.assertRaises(a2a.A2AError) as cm:
                self.client().get("a2a:alice/1")
        self.assertEqual(cm.exception.code, a2a.INTERNAL)
        self.assertNotIn("/home/op", str(cm.exception))
        self.assertIn("internal error", str(cm.exception))
        task = self.client().send("Review it.")
        board_task = task["metadata"]["board"]["task"]
        boardlib.task_claim(self.conn, "claude:task1", "claude", board_task)
        boardlib.task_done(self.conn, "claude:task1", board_task,
                           f"peer exited 1 (see {self.home}/.agent-bridge/state/runs/x.err)", "failed")
        failed = self.client().get(task["id"])
        self.assertEqual(failed["status"]["state"], "failed")
        note = a2a.text_of(failed)
        self.assertIn("peer exited 1", note)
        self.assertNotIn("(see", note)
        self.assertNotIn(str(self.home), note)

    def test_the_card_declares_bearer_auth_even_with_no_clients_and_odd_ids_get_an_answer(self):
        bare = a2a.Config("bare", "", ["claude"], str(self.work), {}, max_block=1)
        srv = a2a.make_server(bare, "127.0.0.1", 0, quiet=True)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        card = a2a.Client(f"http://127.0.0.1:{srv.server_port}", None, timeout=5).card()
        self.assertEqual(card["securitySchemes"]["bearer"]["scheme"], "bearer")
        body = json.dumps({"jsonrpc": "2.0", "id": "\ud800", "method": "tasks/get", "params": {"id": "x"}}).encode()
        status, resp = self.raw(body, self.token)                            # a lone surrogate in the id
        self.assertEqual((status, resp["error"]["code"]), (200, a2a.TASK_NOT_FOUND))

    def test_ipv6_loopback_is_a_bind_the_server_can_do(self):
        if not socket.has_ipv6:
            self.skipTest("no IPv6")
        try:
            srv = a2a.make_server(self.cfg, "::1", 0, quiet=True)
        except OSError as exc:
            self.skipTest(f"::1 not available here: {exc}")
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        with urllib.request.urlopen(f"http://[::1]:{srv.server_port}{a2a.WELL_KNOWN[0]}", timeout=5) as r:
            self.assertEqual(json.loads(r.read())["name"], "test-bridge")

    def test_a_connection_cap_answers_503_and_frees_up_again(self):
        srv = a2a.make_server(self.cfg, "127.0.0.1", 0, quiet=True, conn_timeout=1, max_connections=2)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_port}{a2a.WELL_KNOWN[0]}"
        hogs = [self.sock(srv), self.sock(srv)]                             # two silent connections hold the slots
        time.sleep(0.3)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(url, timeout=5)
        self.assertEqual(cm.exception.code, 503)
        for h in hogs:
            self.assertTrue(self.closed(h))                                  # the timeout frees them
        with urllib.request.urlopen(url, timeout=5) as r:
            self.assertEqual(r.status, 200)

    def test_stop_and_status_do_not_trust_a_recycled_pid(self):
        a2a.A2A_DIR.mkdir(parents=True, exist_ok=True)
        a2a.SERVER_STATE.write_text(json.dumps({"pid": os.getpid(), "url": "http://127.0.0.1:1"}))   # us, not a server
        env = self.cli_env()
        status = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "status"], capture_output=True, text=True,
                                env=env, timeout=60)
        self.assertEqual(status.returncode, 1, status.stdout)
        self.assertIn("no server running", status.stdout)
        stop = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "stop"], capture_output=True, text=True,
                              env=env, timeout=60)
        self.assertEqual(stop.returncode, 0, stop.stderr)                   # and we are still here
        self.assertFalse(a2a.SERVER_STATE.exists(), "stale state is cleaned up")
        a2a.LAST_CONTEXT.write_text("[1, 2]")
        self.assertEqual(a2a.last_context(), {})
        a2a.remember_context("http://x", "ctx-1")
        self.assertEqual(a2a.last_context(), {"http://x": "ctx-1"})
        a2a.remember_context("http://x", None)
        self.assertEqual(a2a.last_context(), {})

    # -- the client against a scripted remote
    def send_to(self, fake: Fake, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "send", "--url", fake.url, "--poll", "0.2",
                               *args, "--", "Review it."], capture_output=True, text=True,
                              env=env or self.cli_env(), timeout=60)

    def test_every_client_failure_is_an_a2a_error_and_the_card_gets_no_token(self):
        fake = Fake(self)
        fake.drop = True                                         # accepts, says nothing, closes
        with self.assertRaises(a2a.A2AError):
            a2a.Client(fake.url, "tok", timeout=5).card()
        fake.drop = False
        fake.card = ["not", "an", "object"]
        with self.assertRaises(a2a.A2AError):
            a2a.Client(fake.url, "tok", timeout=5).card()
        fake.card = {"name": "fake", "protocolVersion": a2a.A2A_VERSION, "url": fake.url}
        self.assertEqual(a2a.Client(fake.url + "/agents/x", "tok", timeout=5).card()["name"], "fake",
                         "the well-known path hangs off the origin, not the endpoint path")
        self.assertEqual(fake.seen[-1][1], a2a.WELL_KNOWN[0])
        self.assertNotIn("Authorization", fake.seen[-1][2], "the public card never sees the token")
        fake.on["tasks/get"] = "a string, not a task"
        with self.assertRaises(a2a.A2AError):
            a2a.Client(fake.url, "tok", timeout=5).get("ctx/1")
        fake.on["tasks/get"] = (3.0, Fake.task("working"))
        slow = a2a.Client(fake.url, "tok", timeout=30, deadline=time.time() + 1)
        t0 = time.time()
        with self.assertRaises(a2a.A2AError):                   # the deadline bounds every call, not the 30 s timeout
            slow.get("ctx/1")
        self.assertLess(time.time() - t0, 3)
        self.assertEqual(fake.seen[-1][1], "/agents/x" if False else "/", "the RPC goes to the URL as given")

    def test_send_treats_a_message_result_as_the_answer_and_stops_on_input_required(self):
        fake = Fake(self)
        fake.on["message/send"] = a2a.message("agent", ANSWER)   # A2A lets a server answer with a Message, no task
        p = self.send_to(fake)
        self.assertEqual(p.returncode, 0, p.stderr)
        result = [json.loads(ln) for ln in p.stdout.splitlines()][-1]
        self.assertEqual((result["type"], result["state"], result["text"]), ("result", "completed", ANSWER))
        self.assertNotIn("tasks/get", fake.methods(), "an answer in hand is not polled for")
        fake.seen.clear()
        fake.on["message/send"] = Fake.task("input-required", "which branch?")
        p = self.send_to(fake, "--timeout", "20")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("[a2a] input-required: which branch?", p.stderr)
        self.assertLessEqual(fake.methods().count("tasks/get"), 1, "the remote waits for a person, not for time")
        self.assertEqual(ADAPTERS["a2a"].parse(p.stdout).is_error, True)

    def test_send_cancels_the_remote_task_at_the_deadline(self):
        fake = Fake(self)
        fake.on["message/send"] = Fake.task("submitted")
        fake.on["tasks/get"] = (10.0, Fake.task("working"))      # a tasks/get that never comes back in time
        fake.on["tasks/cancel"] = Fake.task("canceled")
        t0 = time.time()
        p = self.send_to(fake, "--timeout", "2")
        self.assertLess(time.time() - t0, 6, "every call is bounded by the deadline")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("tasks/cancel", fake.methods(), "a task the client gave up on is withdrawn, not left running")
        result = [json.loads(ln) for ln in p.stdout.splitlines()][-1]
        self.assertEqual((result["type"], result["state"]), ("result", "timeout"))

    def test_send_goes_on_without_a_card_and_ignores_a_proxy_for_the_url_it_was_given(self):
        fake = Fake(self)
        fake.card = None                                         # 200 with `null`: not a card
        fake.on["message/send"] = Fake.task("completed", ANSWER)
        env = self.cli_env(http_proxy="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9")   # a dead proxy
        p = self.send_to(fake, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no agent card", p.stderr)
        self.assertIn(ANSWER, p.stdout)

    def test_serve_cli_refuses_what_it_must(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BRIDGE_")} | {
            "HOME": str(self.home), "AGENT_BRIDGE_KEYCHAIN": "off"}
        for args, text in ((["--bind", "0.0.0.0", "--port", "0"], "non-loopback"),
                           (["--peers", "bogus"], "--peers"),
                           (["--peers", "claude,a2a"], "a2a")):      # a relay: a client's text, the operator's token
            with self.subTest(args=args), tempfile.TemporaryDirectory() as home:   # no clients.json there
                p = subprocess.run([sys.executable, str(BIN / "bridge-a2a"), "serve", "-d", str(self.work), *args],
                                   capture_output=True, text=True, env=env | {"HOME": home}, timeout=30, check=False)
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn(text, p.stderr)

    def test_verify_card_hmac_and_tofu_pinning(self):
        with tempfile.TemporaryDirectory() as td:
            pins = Path(td) / "pins.json"
            base = {"name": "mesh", "protocolVersion": a2a.A2A_VERSION, "url": "https://mesh.example"}
            signed = a2a.sign_card(base, b"shared-secret")
            fp = a2a.verify_card(signed, url="https://mesh.example", card_key="shared-secret",
                                 pin_tofu=True, pins_path=pins)
            self.assertEqual(fp, signed["fingerprint"])
            self.assertEqual(a2a.verify_card(signed, url="https://mesh.example", card_key="shared-secret",
                                             pin_tofu=True, pins_path=pins), fp)
            # Wrong HMAC key fails closed
            with self.assertRaises(a2a.A2AError):
                a2a.verify_card(signed, url="https://mesh.example", card_key="wrong-secret")
            # Tampered card fails fingerprint mismatch
            tampered = {**signed, "name": "evil"}
            with self.assertRaises(a2a.A2AError):
                a2a.verify_card(tampered, url="https://mesh.example")
            # Changed card violates TOFU pin
            rotated = a2a.sign_card({**base, "name": "mesh-2"}, b"shared-secret")
            with self.assertRaises(a2a.A2AError) as ctx:
                a2a.verify_card(rotated, url="https://mesh.example", pin_tofu=True, pins_path=pins)
            self.assertIn("TOFU mismatch", str(ctx.exception))

    def test_stream_send_sse_and_polling_fallback(self):
        events_to_send = [
            {"jsonrpc": "2.0", "id": "1", "result": {
                "kind": "artifact-update", "taskId": "t1", "contextId": "ctx-s",
                "artifact": {"artifactId": "a1", "parts": [{"kind": "text", "text": "Part 1. "}]},
            }},
            {"jsonrpc": "2.0", "id": "1", "result": {
                "kind": "artifact-update", "taskId": "t1", "contextId": "ctx-s",
                "artifact": {"artifactId": "a1", "parts": [{"kind": "text", "text": "Part 2."}]},
            }},
            {"jsonrpc": "2.0", "id": "1", "result": {
                "kind": "status-update", "taskId": "t1", "contextId": "ctx-s",
                "status": {"state": "completed"}, "final": True,
            }},
        ]

        class SSEHandler(Fake):
            pass

        sse_srv = SSEHandler(self)
        sse_srv.card = {"name": "sse", "protocolVersion": a2a.A2A_VERSION, "url": sse_srv.url,
                        "capabilities": {"streaming": True}}
        orig_cls = sse_srv.srv.RequestHandlerClass

        class StreamingHandler(orig_cls):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                raw_req = self.rfile.read(length)
                body = json.loads(raw_req)
                sse_srv.seen.append((body.get("method"), self.path, dict(self.headers)))
                if body.get("method") == "message/stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for ev in events_to_send:
                        self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    self.close_connection = True
                    return
                r = sse_srv.on.get(body.get("method"))
                self._json({"jsonrpc": "2.0", "id": body.get("id"), "result": r})

        sse_srv.srv.RequestHandlerClass = StreamingHandler
        cli = a2a.Client(sse_srv.url, "tok", timeout=10, deadline=time.time() + 10)
        got = list(cli.stream_send("Hi", deadline=time.time() + 10))
        chunks = [v for k, v in got if k == "chunk"]
        tasks = [v for k, v in got if k == "task"]
        self.assertEqual("".join(chunks), "Part 1. Part 2.")
        self.assertEqual(a2a.text_of(tasks[-1]), "Part 1. Part 2.")
        self.assertEqual(tasks[-1]["contextId"], "ctx-s")

        # CLI `bridge-a2a send --stream`
        p = self.send_to(sse_srv, "--stream")
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = [json.loads(ln) for ln in p.stdout.splitlines()]
        self.assertEqual(rows[-1]["text"], "Part 1. Part 2.")

        # Fallback to polling when message/stream is unsupported (-32004)
        fallback = Fake(self)
        fallback.on["message/stream"] = a2a.RpcError(a2a.UNSUPPORTED, "streaming unsupported")
        fallback.on["message/send"] = Fake.task("submitted")
        fallback.on["tasks/get"] = Fake.task("completed", ANSWER)
        cli2 = a2a.Client(fallback.url, "tok", timeout=10, deadline=time.time() + 10)
        got2 = list(cli2.stream_send("Hi", deadline=time.time() + 10, poll=0.1))
        self.assertEqual(a2a.text_of(got2[-1][1]), ANSWER)
        self.assertIn("message/send", fallback.methods())
        self.assertIn("tasks/get", fallback.methods())

        # Non-SSE working JSON response to message/stream still polls tasks/get
        non_sse = Fake(self)
        non_sse.on["message/stream"] = Fake.task("working")
        non_sse.on["tasks/get"] = Fake.task("completed", ANSWER)
        cli3 = a2a.Client(non_sse.url, "tok", timeout=10, deadline=time.time() + 10)
        got3 = list(cli3.stream_send("Hi", deadline=time.time() + 10, poll=0.1))
        self.assertEqual(a2a.text_of(got3[-1][1]), ANSWER)
        self.assertIn("tasks/get", non_sse.methods())

    def test_send_fails_closed_when_card_missing_under_pin_or_key(self):
        fake = Fake(self)
        fake.card = None
        fake.on["message/send"] = Fake.task("completed", ANSWER)
        p_pin = self.send_to(fake, "--pin")
        self.assertEqual(p_pin.returncode, 1)
        self.assertEqual(fake.methods().count("message/send"), 0)
        p_key = self.send_to(fake, env=self.cli_env(**{a2a.CARD_KEY_VAR: "sec"}))
        self.assertEqual(p_key.returncode, 1)
        self.assertEqual(fake.methods().count("message/send"), 0)

    def test_shared_card_signature_vector_matches_agy_acp_bridge(self):
        # Must match agy-acp-bridge TestStreamingAndSignedCards.test_shared_card_signature_vector byte for byte.
        card = {"name": "parity-mesh", "protocolVersion": "0.3.0", "url": "http://127.0.0.1:8412/"}
        signed = a2a.sign_card(card, b"parity-secret")
        self.assertEqual(signed["fingerprint"], "2042a3bec49d02f9fafd08a35daad0c45881bc1f0c8b98f9fbdb3a2f14ba48e3")
        self.assertEqual(signed["signatures"], [{
            "alg": "HS256",
            "kid": "ee3bb8832f17",
            "sig": "6c6bf9198c771b22a9fffa83a4ba02c8830f669c16f9cd84b8597509ae347201",
        }])
        self.assertEqual(
            a2a.verify_card(signed, url="http://127.0.0.1:8412/", card_key="parity-secret"),
            signed["fingerprint"],
        )


if __name__ == "__main__":
    unittest.main()
