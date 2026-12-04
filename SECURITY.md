# Security and data handling

## What leaves the machine

agent-bridge runs the coding-agent CLIs you already have (`claude`, `cursor-agent`, `copilot`, `codex`, `agy`). Every bridged call sends
the prompt, the preamble the bridge adds, and **every file the peer decides to read** to that peer's vendor, under your
own login and plan. The bridge adds no telemetry, no network calls of its own, and no API keys.

Decide per vendor which repositories may be shared. `bridge-panel`, `bridge-work` and `bridge-fix` take `-p` as the
explicit list of peers allowed to see the repository; `ask-agent` sends to exactly the peer you name (plus the claude
judge when it runs `-m write` for a board task neither the user nor the primary session queued). `bridge-plan` needs
`claude` in its `-p`: every wake sends the checklist, the worker excerpts, the plan dir's `git status` paths and each
`next` brief to a text-only claude call (the planner and the policy judge). `bridge-board dispatch` leaves such a
write task (peer-origin, a peer leader's turn, an A2A client) queued unless `--agents` names `claude`, because the
judge sends that task's title, body and recent topic messages to claude. In read-only runs the bridge also grants a
peer the git repository of any absolute path under `$HOME` that your prompt cites (printed as
`[bridge] add-dir (cited in prompt)`), so cite only what the peer may read. Codex gets no `--add-dir` at all (its
read-only sandbox reads the disk without a grant, and under `workspace-write` an extra root would be writable); a
remote `a2a` agent gets no local path.

## What stays local

Everything under `~/.agent-bridge/state/` — every prompt, transcript, run log, board message, ledger row — is written
to your disk only and is git-ignored. Delete the directory to forget it; `bridge-panel gc` and the board gc prune runs
older than 14 days.

## Guard rails and their limits

| Rail | Enforced by | Known gap |
|---|---|---|
| Read-only by default | each CLI's own permission / deny mechanism (`--permission-mode`, deny lists); Codex: `--sandbox read-only` (no file writes, no network); Antigravity (`agy`): `--sandbox` plus a per-run `--settings` (never saved): `toolPermission: request-review`, `allowNonWorkspaceAccess: false`, `permissions.deny` with `write_file(*)` and `read_url(*)` by default — explicit opt-in `--allow-fetch` in read-only mode removes `read_url(*)` ONLY (refused with `-m write`, `--text`, or untrusted dispatched tasks) — a headless run cannot ask, so whatever the rules do not allow is auto-denied and listed in the result's `denied_actions` (verified on agy 1.5.22: a read outside the workspace and a write are both denied) | Cursor honours only its global deny list, which the bridge holds temporarily; an unrestricted shell can still write through an interpreter. The Codex and Antigravity sandboxes are each CLI's own. Antigravity: `--mode plan` alone is only a prompt prefix — the rails are the `--settings`; `--sandbox` confines the terminal, not the file tools; and `agy acp` (not used by the bridge's one-shot runs) defaults to auto mode, where a read outside the workspace is not denied |
| No `git commit` / `push` / `tag` | Claude and Copilot: their deny lists. Cursor: an ask, plan or write run holds `Shell(git commit)`/`push`/`tag` and their `git -C`/`-c` forms in the global deny for its duration. Codex: no deny list — its `workspace-write` sandbox keeps `<root>/.git` read-only and has no network, so a commit or push cannot land. Antigravity (`agy`): the per-run `--settings` denies `command(git commit)`/`push`/`tag`, their `git -C`/`-c`/`--git-dir`/`--work-tree` forms and the bridge's own commands in every mode, inside `--sandbox` (no network); `-m write` also refuses a dirty checkout the bridge does not own (exit 6). A command deny matches the command's prefix: in write mode (`proceed-in-sandbox`) a script could still run git — no network, so a push cannot land, but a local commit is not proven blocked | the Cursor hold is the global `~/.cursor/cli-config.json`, so it is only as reliable as the restore on exit; `bridge-work` reports the branch against its base SHA, so a stray commit is visible. A `-m write` Claude run may `git add`. For Codex and Antigravity the rail is the sandbox plus the prompt |
| Your uncommitted work survives a write run in your checkout | `git restore` / `checkout` / `switch` / `stash` / `reset` / `clean` (and the `git -C` / `-c` / `--git-dir` / `--work-tree` option forms) denied on every peer outside a bridge-owned worktree (`-w`, branch `bridge/<name>`) | denies match a command prefix only: a pre-approved runner (`make`, `npm run`, `npx`, `pytest` on Claude) or an unrestricted shell (Cursor) can still reach the verbs through a script it writes; the peer can overwrite a file it is allowed to edit; the Cursor hold is machine-global for the run. **Codex has no deny flag at all**: these verbs are prompt-only there (they write to the working tree, which `workspace-write` allows), so `ask-agent codex -m write` refuses (exit 6) a checkout with uncommitted tracked changes that the bridge does not own; untracked and ignored files are not counted — isolate with `git worktree add` + `-d` when they matter |
| One hop | `AGENT_BRIDGE_HOP` in the peer's environment; every command that spawns a peer refuses under it, `bridge-a2a send` included (only the `a2a` run itself may use it, and only that run's environment carries `AGENT_BRIDGE_A2A_TOKEN`); Claude runs and Copilot runs of every mode also deny the bridge commands by name | a peer could `unset` it in a shell it is allowed to run |
| Copilot MCP surface | a Copilot run loads no MCP server but the bridge board: `--disable-builtin-mcps` and `--disable-mcp-server` for each server in `~/.copilot/mcp-config.json`, the board allowed by name (`--allow-tool=bridge`) — so a write run's `--allow-all-tools` approves no browser driver or web search | a workspace `.mcp.json` the CLI loads for a trusted folder is not disabled by name |
| Isolated writes | `bridge-work` / `bridge-fix` write in a git worktree on branch `bridge/<name>` | the worktree shares the repository's hooks and untracked ignores |

Treat a peer's output as untrusted input: verify `file:line` claims before acting, and never paste a peer's answer into
a shell.

## Network surface (A2A) — off by default

Nothing listens unless you run `bridge-a2a serve`. When you do:

| | |
|---|---|
| Who can connect | holders of a bearer token you issued (`bridge-a2a client add <name>`; tokens in `~/.agent-bridge/state/a2a/clients.json`, mode 0600 in a 0700 directory). The agent card is the only unauthenticated resource. The token table is read per request, so `client remove` revokes from the next request on. The server binds loopback unless `--bind` says otherwise, and refuses a non-loopback bind with no client token |
| What a client can do | post requests on its own topic `a2a:<name>`, addressed to the families you listed with `--peers` (local families only: `--peers a2a` is refused, since it would relay a client's text to another remote under your token); read and cancel those requests. It cannot read any other topic, choose a directory (yours, `-d`), run anything (a request waits for your `bridge-board dispatch`), or ask for `write` unless you started the server with `--allow-write` |
| What leaves the machine | to a client: the reply text of its own requests. To a remote agent you call (`ask-agent a2a`, or a turn `to=a2a` that `dispatch` runs): the prompt — for a dispatched turn the request body alone, no topic, identity, requester or other board messages — a mode and a shape; never a credential, a path grant (`--add-dir` is not forwarded) or a command; the token travels in `AGENT_BRIDGE_A2A_TOKEN`, never on a command line, reaches the `a2a` run's environment and no other peer's, is not sent with the public card request, and does not appear in `--dry-run` or run logs; the client ignores `http_proxy` so a tunnel URL never leaves through a proxy in clear |
| Transport | plain HTTP unless `--cert`/`--key` (the TLS handshake runs on each connection's thread under the 30 s timeout, so a connection that never speaks TLS costs one thread, not the accept loop); across machines use an SSH tunnel or put TLS in front. **`bridge-a2a serve` (this repo)** serves unsigned cards (`streaming: false`) and uses polling (`message/send` + `tasks/get`), while **`agy-acp-bridge/a2a_server.py` (standalone ACP server)** supports SSE (`message/stream`, `tasks/resubscribe`) and optional HS256 Signed Agent Cards (`card-key` / `--card-key` — shared-secret HMAC, not asymmetric A2A JWS). Client tools (`bridge-a2a send --stream` / `--pin`, `AGENT_BRIDGE_A2A_CARD_KEY`) auto-fall back to polling and enforce TOFU pinning (`card --unpin` → `~/.agent-bridge/state/a2a/card-pins.json`, mode 0600); when HMAC or TOFU is enabled, a missing/unreachable card fails closed. Request bodies are capped at 1 MiB and need a plain-decimal `Content-Length` (no chunked transfer), a JSON-RPC batch at 32 requests; SSE streams cap event lines at 1 MiB and total buffered chunks at 4 MiB; at most 64 connections at once (a 503 beyond that); a connection silent for 30 s is closed, and every error response (401, 411, 413, a parse error) closes its connection so an unread body is never parsed as the next request. A client sees `internal error` and a failure note with no run-log path, never a traceback or a path under your home |
| Live remote (`bridge-live --agent a2a`) | advisor-only peer: enforced read-only (`-m ask`, `--ask-user` and `--budget` refused), local workspace path never leaked, outbound context tagged `[mesh origin=<host> id=<room>:<seq>]`, incoming `[[ALLOW]]`/`[[DENY]]`/`[[STOP]]`/`[[EXTEND]]` scrubbed case/whitespace-insensitively, `DENIED_RE` command mentions flagged `[untrusted remote note]`, and cross-node echo dedupe skips messages bearing this host's `origin` |
| Known gaps | no rate limit beyond the board's cap of five open turns per client (its own topic); a client's turns are user-origin for `dispatch` (you issued its token), so `--include-peer-tasks` does not gate them; the remote agent's rails are its own — the bridge cannot deny a command on the other side |

## Reporting a vulnerability

Open a private security advisory on GitHub (Security → Report a vulnerability) or, if that is unavailable, an issue
titled `security:` with no exploit details; the maintainer will move it to a private channel. Please include the bridge
commit, the peer CLI versions from `ask-agent --list`, and the `[bridge]` line of an affected run.
