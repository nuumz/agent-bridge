# Federation — dispatch across machines (design)

Status (2026-12-07): phase 1 (§4) built and then superseded by the route checkpoint; the user's rulings are §7, the
design and its progress §8 (§8.5 lists what is built). Panel `fed-design` (5 roles) reviewed the first
draft; its findings replaced the draft's origin header, cross-machine hop rule and capacity method with the one gate
below. Every role ran on Claude (Copilot was not installed): no cross-model view.

## 1. Goal and non-goals

Goal: a task posted on one machine's board (`assignee=any`) runs on another machine when this one has no free family,
without a human picking the machine — and without weakening a rail the single-machine bridge has.

Non-goals: a shared or replicated board; a remote reading this machine's topics; more than one machine boundary per
task; discovering machines nobody configured.

## 2. What exists (read at HEAD 2026-12-07)

- `bridge-a2a serve` maps an A2A `message/send` onto a board request on the client's own topic `a2a:<client>`
  (`bin/bridgelib/a2a.py` `submit`), always with an explicit family (`metadata.to` or the first of `--peers`), `write`
  only with `--allow-write`. It runs nothing: the request becomes a `tasks` row with `origin='user'`
  (`bin/boardlib.py` `post`, the turn branch) that waits for the receiver's own `bridge-board dispatch`.
- `dispatch_families()` adds the remote family `a2a` when `AGENT_BRIDGE_A2A_URL` is set, and
  `pick_specialist_family` prefers a free local family over a remote one. So with one remote and `dispatch --watch`
  on both machines, an `any` task already crosses automatically when every local family is busy.

Gaps, as the panel corrected them:

| # | Gap | Status |
|---|---|---|
| G1 | one remote per shell (one URL / token variable); every remote collapses into family `a2a` for the one-run-per-family busy check | **closed, §8.5 C** |
| G2 | no view of a remote's load: a task that crosses to a busy remote waits there, holding this side's run until the send timeout (~895 s), and then ends `failed`, not re-queued (`runner.py` `finish`) | **closed, §8.5 B** (admission) |
| G3 | a peer-origin task (`ask`/`plan`; writes are already judged) crossed as an A2A turn, which the receiver records `origin='user'` | **closed**: the route judge (§8.5 E) and, on the receiver, per-client origin (§8.4) |
| G4 | a run on the receiver posts a child task (`requested_by=<fam>:task<N>`) that its own `dispatch` routes to its own remote: A → B → A | **closed, §8.5 B′** (`route=hop`) |
| G5 | per-repository egress exists (policy.json `deny_peers: ["a2a"]`, checked on every run), but the default is open: any repository's task crosses once a URL is set | **closed** (`policy.json` `defaults.allow_remote: false` + per-repo `allow_remote` / `allow_remotes` / `deny_remotes`, `bridge-a2a policy init`, checked in `dispatch_once` and `runner.py`) |

## 3. Rails kept

- Nothing on the board spawns anything: each machine's own human-started `dispatch` is the only spawner; the receiver
  decides with its own `--peers`, `--allow-write`, `--include-peer-tasks`, policy.json and judge.
- A family not in `--agents` is never started, remote or not.

## 4. Phase 1 — the one gate (built, then superseded by §8.5 B′ and E; kept as the record of why)

`dispatch_once` (`bin/bridge-board`), after the family is resolved: a remote family is never started for a task
`judged_origin` marks — a peer-origin task, a run's child (`<fam>:task<N>`, `<fam>#<pid>` or a hop identity), a peer
leader's turn,
a turn that arrived over A2A (`a2a:*`). It applies whether routing picked the remote or the task named it, and the
task stays queued with a reason on a one-shot dispatch. Only a task the user or the primary queued crosses, so a task
crosses at most one machine boundary, and nothing gains a human's standing by crossing. No header, no lineage column,
no protocol field. Residual: a receiver running an older bridge still decides with its own dispatch, so it can send
a child on — the gate protects the machines that have it.

Test: `tests/test_routing_and_closure.py` — each requester class stays queued, a `user:*` task crosses.

## 5. Phase 2 — a busy remote refuses instead of queueing (built as §8.5 B, which differs: the check runs before the post, not inside its transaction, and the mark is a separate busy mark, not a quota mark)

- `a2a.py` `submit`: when the request opts in (`metadata.admission: true`, sent by `dispatch`, never by a human's
  `ask-agent a2a`), refuse with a distinct `BUSY` error inside the post transaction if the target family already has
  a queued or claimed task, or is quota-blocked.
- `bridge-a2a send` maps `BUSY` to its own exit code; `runner.finish` re-queues the task on it (the lease-expiry
  UPDATE) and marks `a2a` quota-blocked for a short TTL; `pick_specialist_family` never falls back to a blocked remote.
- Instead of the draft's `bridge/capacity` method: a 30 s cache cannot stop two senders taking one free family, it
  puts a network call on the single-threaded dispatcher, and it is not an A2A method.
- Docs: PROTOCOL §10.4 error, SHARED-RULES exit code.

## 6. Phase 3 — several remotes (built as §8.5 C, except the default-deny below; the plan as first written)

- The adapter forwards `--to` (today the remote always runs its first `--peers` family).
- `~/.agent-bridge/state/a2a/remotes.json` via `bridge-a2a remote add|list|remove` — as built, URL and families only;
  each token is in the macOS Keychain or `AGENT_BRIDGE_A2A_TOKEN_<NODE>` (§9) and reaches only its node's a2a run.
- A busy key per node that keeps the identity `a2a:task<N>` (PROTOCOL §2 and `is_turn_run` unchanged) and records the
  node on the claimed task.
- Default-deny egress for remotes (G5), through `policy.json` (`defaults.allow_remote: false` + per-repo `allow_remote: true` / `allow_remotes` / `deny_remotes`, scaffolded via `bridge-a2a policy init --allow-repo <dir>` and checked by `bridge-board dispatch`, `runner.py`, and `bridge-a2a doctor`) — **built**.
- Board+dispatch SSE streaming (`message/stream`, `tasks/resubscribe` via `boardlib.wait_for_wakeup`), operator `--add-dir` allowlist propagation (`serve --add-dir` → `add-dirs:` header → `dispatch --add-dir` with write-mode `--allow-write` gate), and public Agent Card `bridge` capabilities (`families`, `allow_write`, `runtime`, `streaming`, `extra_read_roots`) — **built**.
- Docs: SECURITY (outbound tokens), README, `bridge-a2a` docstring, PROTOCOL §10.3/§10.4.

## 7. Rulings (user, 2026-12-07)

1. A crossing task may write. The edit lands on a **host** chosen per task by the bridge, for efficiency (fewest
   tool calls, best record in the ledger): the owner machine or the receiving machine.
2. A task the user did not queue may cross when crossing is justified — likely a better result than running here.
   The decision may refuse, or recommend a better remote.
3. A receiver classes each A2A client's turns per client (`user` or `peer`).
4. Build phases 2 and 3 after phase 1.
5. (after panel `fed-design-2`) Ruling 2 interim: code crosses on availability and the remote's admission; the judge
   (W2–W4) can only deny, and a deny or a judge that cannot answer sends the task home (`route=local`), never `failed`.
   A judge that picks the better remote comes once run rows carry a `node`.
6. Ruling 1's host rule is fixed, not ledger-ranked: the receiver hosts when it serves the same repository and has the
   base commit, otherwise the owner (a receiver's record cannot be observed from here).
7. Each machine knows only the remotes it configured; no hub, no gossip. Later, possibly: an *introduction* — a
   remote both sides trust introduces a third machine, which then asks for a direct connection and its own token.

## 8. Design for the rulings (panelled twice; §8.5 says what is built and how it departs from 8.1–8.4)

### 8.1 Route judge replaces the phase-1 refusal (ruling 2)

> Built in its interim form (ruling 5): no `cross`/`suggest` answer — the W2–W4 judge can only deny, and every
> non-allow re-queues `local`; an allow is recorded as `route=judged` so a re-send is not judged again. The full form
> below waits for run rows that carry a `node`.

The hop rule stays absolute: a task whose requester is `a2a:*`, or that descends from one, never crosses again.
Everything else that `judged_origin` marks goes to a **route checkpoint** instead of waiting:

- Where: `ask-agent`, beside judge checkpoint (a), before any byte leaves — so `dispatch` stays non-blocking. The
  worker row is held through the call, as checkpoint (a) already does.
- Input, built by code: the task text, the local families with busy / quota state, and per configured remote its
  node name, families and the ledger's record for this kind there (runs, ok, landed). Never another topic's text.
- Closed answer: `{"route": "cross" | "local" | "refuse" | "suggest", "node": "<a configured node>"}`. `suggest`
  must name a configured node other than the chosen one; anything else is malformed.
- Code acts, failing closed: `cross` sends; `local` re-queues the task for local families only; `suggest` re-queues
  it pinned to that node; `refuse`, malformed or unavailable closes it `failed` with the reason — as checkpoint (a)
  does. A re-queued task records its route, so the judge runs once per task.
- Ledger row `type: judge`, `checkpoint: route`, as for (a) and (b).

### 8.2 Host choice for a crossing write (ruling 1)

> Built as §8.5 F with three changes to the table below: the shape is `unified diff`, no verify command runs, and the
> owner checks what `git apply` wrote (`git status`: in-place modifications of the sent files only), never the diff's
> own path lines — a blank review showed `-p1` stripping, copy/rename headers and binary patches writing elsewhere.

Two hosts, chosen by code per task:

| Host | How | When |
|---|---|---|
| receiver | the remote runs `mode: write` in its own checkout of the repo, under its own `--allow-write` and judge; its run reports the branch it left | the remote serves the same repository (same normalised `origin` URL, its HEAD contains the task's base commit) |
| owner | the remote runs `mode: plan` with `shape: patch` and returns a unified diff; this machine applies it in a bridge worktree (`git apply --check` first), runs the task's verify command if it has one, and never commits — as `bridge-work` | the remote does not serve the repository; the task text and the files it names leave the machine, so policy.json `deny_peers` and the remote's `repos` decide that egress |

Between two eligible hosts the ledger decides: the host with the better `landed` rate for this kind over ≥5 runs,
otherwise the receiver (it reads files itself, so fewer tool calls and nothing shipped). A crossing write never
lands on both machines.

### 8.3 Describe method (dropped: `metadata.repo` on admission replaces it — §8.5)

`bridge/describe`, token-authenticated, answers what the server can do: per `--peers` family `busy` / `quota`, and the
repository it serves (`-d`): normalised `origin` URL and HEAD sha. No paths, topics or bodies. Read once per dispatch
pass per node with a 3 s timeout; a failure leaves the node out of that pass. It is advisory: admission (phase 2) is
what actually refuses a busy family.

### 8.4 Per-client origin on the receiver (ruling 3)

`clients.json` gains `"origin": "user" | "peer"` per client (default `user`, today's behaviour);
`bridge-a2a client add <name> [--peer]`. `submit` passes it to the turn insert, so a `peer` client's turn needs the
receiver's `--include-peer-tasks` (every `a2a:*` turn is already judged on write). **Built** (step A).

### 8.5 Progress (panel `fed-design-2` reordered the steps)

- **A** per-client origin (8.4) — built.
- **B′** `tasks.route` (`hop` set by `_task_insert` through `boardlib.crossed`; `local` set by the route checkpoint) and
  `boardlib.requeue` (one transaction: worker row deleted, claim checked, no reply) — built.
- **E (interim)** the route checkpoint (a′) in ask-agent for every remote run of a judged task; `dispatch` routes a
  `hop`/`local` task among local families only and needs `claude` in `--agents` for a judged crossing — built. This
  replaces §4's blanket refusal.
- **B** admission — built: a dispatched `ask-agent a2a` sends `--admission`, with `metadata.repo` only for a write the
  receiver would host (a write from a checkout with no shareable origin is NOT_SERVED here, nothing sent); the receiver refuses
  `BUSY` (-32010: the family has queued or claimed work, or no quota) or `NOT_SERVED` (-32011) before posting;
  `bridge-a2a send` exits 75 / 76; `runner.finish` re-queues (76 → `route=local`) and on 75 writes a 120 s busy mark
  that `dispatch` honours — no fallback to a busy or out-of-quota remote. The check runs before the post, not inside
  its transaction: two racing senders both get in and the second waits in the queue (today's behaviour).
- **C** several remotes — built: `bridge-a2a remote add|list|remove` (`remotes.json`: URL and families; each token
  in `AGENT_BRIDGE_A2A_TOKEN_<NODE>`, since §9 also the macOS Keychain — a first version kept it in the file, which a
  blank review showed any peer could `cat` or use by dropping the hop marker, so it never touches a plain file);
  `dispatch` keeps one run per node (`tasks.node`, busy mark `a2a@<node>`), picks the node's family for the task's
  kind as `--to`, and the adapter sends `--remote <node>`; that run alone gets the node's token as
  `AGENT_BRIDGE_A2A_TOKEN` (`A2A.run_env`), and a node whose token is not in dispatch's environment is skipped; run
  rows carry `node`. G1 is closed. Free nodes are tried in the order they were added: no ranking between them yet.
- **F** host choice (ruling 6) — built: a crossing write whose remote serves the repository at its base runs there
  (receiver host: admission passes, `mode: write` under that machine's own `--allow-write` and judge, in place). One
  it does not serve (NOT_SERVED) comes back `route=owner` when the task names `files:`, else `route=local`. An owner
  run goes as `plan` with the named files' content (capped), and `runner.apply_owner_patch` applies the returned diff
  in a worktree inside the file set — never committed, never run; the human reads and merges. No verify command
  runs: one written in a task body is a peer's text, and no local verify source exists yet.
- (Earlier list, kept for the record: **C** remotes file, `--to`,
  per-node busy key, `node` on run rows · **F** host choice per ruling 6 and the owner-host patch apply with a file-set
  rail. §8.3 describe is dropped (finding 5 of `fed-design-2`).)

### 8.6 Original build order (superseded by 8.5)

A. per-client origin (8.4) · B. phase 2 admission + requeue · C. phase 3 remotes file, `--to`, per-node busy key ·
D. describe (8.3) · E. route judge (8.1) · F. host choice and owner-host patch apply (8.2). Each with a test that
fails without it; PROTOCOL §10.4 + schema + vectors for every new header, metadata key, error and method.

## 9. Pairing (user, 2026-12-07: "easy, and the strongest security")

Exchanging a certificate and a token by hand was the step people got wrong. `bridge-a2a invite <client>` on the
serving machine prints one string, `a2a://host:port/CODE#FP`; `bridge-a2a pair '<string>'` on the other does the rest.

- **The server is authenticated by the string.** FP is the first 80 bits of the SHA-256 of the server's certificate.
  `pair` fetches the certificate, refuses unless it matches (a man in the middle presents another — nothing is sent),
  and pins it under `state/a2a/remote-certs/` as the *only* CA the client accepts for that host from then on.
- **The client is authenticated by the code.** 8 characters (~39.6 bits), single use, 10 minutes, only its hash stored
  (`state/a2a/pairings.json`, 0600); ten wrong codes void every pending one, a good one resets the count. `POST /pair`
  is served only over TLS and answers the client's token (rotated if it had one, origin kept; `invite --peer` sets
  it) with the server's families and name.
- **After pairing the client is its key, not its token alone** (user, 2026-12-10: no impersonation). `pair` makes a
  certificate on the client (openssl; the key stays in `state/a2a/remote-certs/<host>_<port>.client.key`, 0600 in a
  0700 directory) and sends the certificate with the code; the server stores it in the client's entry and from then
  on takes that client's token only on a TLS connection made with that key (`admit_client`; the handshake accepts
  the bound certificates and no other, client certificates being optional so a `client add` token still connects).
  A token copied from a shell, a process list or a backup is therefore nobody. A TLS server takes `mode: write`
  only from a bound client: a write run executes build and test commands on the serving machine. Without openssl
  on the client, or against an older server, the pairing is token-only and says so. One certificate per server
  address: a second node name paired with the same server sends the one already there. Limits: the key is a file the
  client's user — and any peer with a shell there — can read, as the Keychain item is; a server behind an SSH
  tunnel speaks no TLS and binds nothing (the tunnel's own login is the proof); a client the operator removed and
  added again by hand is unbound, and after a server restart its old certificate fails the handshake — pair again;
  the certificate is valid from the client's clock, so a client running ahead of the server is refused until the
  server's clock passes it; a bridge from before this change reads the new `clients.json` as empty (it fails
  closed, and its next `client add` rewrites the table without the others).
- **Tokens end.** The server keeps a token's SHA-256, never the token (`clients.json`), and refuses it after
  `--days` (`invite` / `client add`, default 90; 0: never) — pair again for a new one. `doctor` on the server warns
  14 days ahead.
- **The pin only changes on success.** The certificate is tried from a trial file and becomes the pin only when the
  code was accepted; the node name is the client's (`--node`, else the address), never the server's, and never
  overwrites a node at another address, even with `--node` (`remote remove` it first). A TLS server may start with no clients: pairing adds them.
- **Certificate:** a self-signed one with the LAN IP in `subjectAltName` (`serve --lan` makes one); a CA-issued
  leaf works too (the pin is a partial-chain anchor). IPv6 addresses cannot be paired yet.
- **The token goes to the macOS Keychain, not a file or a shell.** (user, 2026-12-07: exporting meant restarting the
  CLI.) `pair` stores it under `agent-bridge-a2a / <node>` through Security.framework (`bridgelib.vault`, ctypes — never
  on a command line), and `ask-agent a2a` / dispatch read it when they send: nothing to export, nothing to restart.
  With exactly one remote, `ask-agent a2a` uses it without `AGENT_BRIDGE_A2A_NODE`. The item trusts only the Python
  that wrote it, so another program reading it (a peer's `security find-generic-password`) makes macOS ask the user;
  code run by that same Python is trusted alike — the Keychain narrows who reads a token silently, it is no wall
  against code this user runs with it (neither is the environment: `ps -E`). `AGENT_BRIDGE_A2A_TOKEN_<NODE>` still
  overrides, and is the store off macOS (`pair --print-token`). `remote token <node>` stores a token given by hand;
  `remote remove` drops it with the pin.
- **`serve --lan`** binds the LAN address and serves TLS with a certificate it makes for that address (once; again only
  when the address changed). **`doctor [node]`** checks the server (running, address, certificate expiry and SAN,
  macOS firewall) and each remote (pin, token, TLS reachability, token accepted) and prints the fix for each failure.
- The string is a credential for ten minutes: pass it like a password, over a channel you trust.
