# Guide

The parts of agent-bridge you need after the [README](../README.md): how to answer a peer, how each integration behaves,
and what is configurable. The normative protocol is [SHARED-RULES.md](../SHARED-RULES.md).

- [What `bridge-sync` writes](#what-bridge-sync-writes)
- [What a Cursor run changes](#what-a-cursor-run-changes)
- [When a peer needs more information](#when-a-peer-needs-more-information)
- [Giving Copilot a complete task](#giving-copilot-a-complete-task)
- [Live in your Claude Code session (channels)](#live-in-your-claude-code-session-channels)
- [Across machines (A2A)](#across-machines-a2a)
- [More on `bridge-plan` and `bridge-work`](#more-on-bridge-plan-and-bridge-work)
- [Configuration](#configuration)
- [Repository layout](#repository-layout)
- [Uninstall](#uninstall)

## What `bridge-sync` writes

`bridge-sync` is idempotent and safe to run from a SessionStart hook. It never edits your Claude-side sources, and it
leaves alone any peer file that does not carry its `GENERATED` marker. What it writes:

| Target | What |
|---|---|
| `~/.agent-bridge/state/mirror/` | your `~/.claude/CLAUDE.md` (plus `@`-imports, minus Claude-only parts) and the protocol note for peers |
| `~/.cursor/rules/00-agent-bridge.mdc` | the bridge note for Cursor (how to reach a peer, one hop, board pull); written even without a `CLAUDE.md` |
| `~/.cursor/rules/`, `~/.copilot/instructions/` | the same rules, in each peer's format (Copilot's file carries the bridge note inline) |
| `~/.cursor/skills-cursor/`, `~/.copilot/skills/` | symlinks to your `~/.claude/skills/*` |
| `~/.claude/agents/` | symlinks to [`agents/`](../agents) — `peer-ask`, `peer-panel`, `peer-work`, `peer-fix`, `peer-board` subagents (skipped under a plugin install, which ships them itself) |
| MCP `bridge` | registered for Claude (`claude mcp add -s user`, stored in `~/.claude.json`), Cursor (`~/.cursor/mcp.json`) and Antigravity (`agy mcp add`); Copilot and Codex carry it on each run |
| `~/.agent-bridge/SHARED-RULES.md` | symlink to the protocol file, when the bridge is installed somewhere else |

**It also cleans up.** Each run deletes panel output, conversation threads and run logs older than 14 days, closes
board topics that have been idle that long, and removes old closed ones. Copy out anything you want to keep.

After a plugin update, run it again: it re-points the MCP entry at the new plugin directory.

## What a Cursor run changes

Cursor has no per-run deny list and does not read rules from your home directory, so every `ask-cursor` run, read-only
ones included, touches files outside the bridge:

- It adds deny entries to your global `~/.cursor/cli-config.json` for the length of the run and removes them on exit.
- If `bridge-sync` has generated the Cursor rules, it links them into the target repo's `.cursor/rules/`
  (`00-agent-bridge.mdc`, `10-user-preferences.mdc`) and lists them in that repo's `.git/info/exclude`, so they do not
  show up in `git status`. These links stay after the run.

## When a peer needs more information

A bridged run never has the caller's conversation, so the protocol tells every peer to ask for one concrete fact it
cannot read itself rather than guess, and never to stall on a checklist. Three channels, from cheapest to last resort:

| Channel | How the peer uses it | How you (or the calling agent) answer |
|---|---|---|
| Live question while it runs | `board_ask_user` (a fact card) on the thread's topic, then `board_wait` | `bridge-board cards` shows it as seq N; `bridge-board post conv:<name> "<answer>" -k answer --reply-to N` — the run continues and the card closes |
| Ask-back at the end (an access or a permission it lacks: at once) | the reply ends with one line `[[ASK]] <question>`; `ask-agent` exits **5** to the caller and prints how to resume — nothing is posted to the user | `ask-agent <peer> --conv <name> "<answer>"` (or `--session <id>` for a run without a thread) — same session, nothing is re-sent; to grant an access, add it to that run (`--add-dir`, `-m write`) |
| A decision only a human can make | a **card** (`board_ask_user`): question · options · recommendation · default if nobody answers | `bridge-board cards` lists every open card; `bridge-board post <topic> "…" -k decision --reply-to N` — a bridged run's card is withdrawn when that run ends, its question then going to the run's caller |

`bridge-fix` stops at the same kind of card before it changes anything (exit 3), and every `bridge-panel` report carries
a **Voices** line right after its header — who answered, who answered through a fallback peer, who failed, who asked
back — so a report never silently drops a role (`status.json` carries the same as `degraded: true`). Over time
`bridge-plan learn` shows which role/peer asks back most — a sign that the brief, not the peer, needs work.

To see open cards at your next prompt instead of in a log: the plugin install ships this hook; on a clone install add a
`UserPromptSubmit` hook to `~/.claude/settings.json` with the absolute path (hooks do not get the Bash tool's PATH). It
prints nothing when nothing is waiting, and it quotes a peer's question as data, never as an instruction:

```json
{ "hooks": { "UserPromptSubmit": [ { "hooks": [ { "type": "command", "command": "~/.agent-bridge/bin/bridge-board cards --brief" } ] } ] } }
```

## Giving Copilot a complete task

Start in the target repo (`-d`), not the bridge installation directory. A Copilot run gets a workspace bootstrap
in its saved prompt: the actual working directory, nearest repo root, existing root-to-cwd instruction files,
explicit access roots and the mode's tool limits. Copilot still discovers personal instructions and skills itself;
repo-root `AGENTS.md` / `CLAUDE.md` / `.github/copilot-instructions.md` inside an access root are marked as already
loaded (the CLI lists them as repository instructions) so the peer does not re-read them; for the rest the inventory
does not prove instructions loaded. Check discovery locally with `copilot -C <repo> instruction list`
on CLI versions supporting that command. No generated context directory, automatic folder trust or global path
permission is added. In read-only runs (`ask`/`plan`) the git repo of each absolute path the prompt cites under HOME
is granted automatically and printed as `[bridge] add-dir (cited in prompt)`. For write runs, non-git directories and
paths outside HOME, grant the root yourself with `--add-dir`. Copilot also loads a granted root's `.github/skills` and
`.github/agents`, so cite or grant only repos whose config you trust. `bridge-panel`, `bridge-work` and `bridge-fix`
take the same `--add-dir` and pass it to every peer run they start.

Give analysis tasks a bounded question, source paths/logs, expected versus actual behavior and the output needed
(evidence, root cause, the fix and what it touches, remaining uncertainty). In `ask`/`plan`, file writes stay denied and
the shell runs
only what the CLI's own read-only check allows (git log/show/diff/grep/status/blame, cat, sed -n) inside permitted
roots; build/test evidence must be supplied by the caller.
The bootstrap directs Copilot not to retry denied tools or guess paths, and to ask back if essential access is missing.
See [SHARED-RULES.md](../SHARED-RULES.md) §2.7 for the bridge's MCP permissions and tool-efficiency guidance.

For implementation or a targeted improvement, use the existing isolated pipeline:

```bash
bridge-work run mapper-fix -d ~/src/myrepo -p copilot,claude --implementer copilot --reviewer claude \
  --files 'src/mapper.py,tests/test_mapper.py' --verify 'python3 -m unittest discover -s tests' \
  "Fix the mapper's empty-input regression; add a regression test and preserve other mappings."
```

The script runs verification and an independent review before reporting READY; nothing is committed. Peer
selection remains explicit, and the default does not change to Copilot. Use `bridge-plan learn` to compare task/mode,
API duration, reported premium usage and tool failures; missing historical values stay unknown. Premium usage is
the CLI's reported value, not a dollar estimate or a quality score. Use `bridge-plan mark <run-log> --kept N --rejected M`
after verifying analysis findings, and the work report's verify/review results for implementation quality.

To spend fewer AI credits: name the files, so Copilot does not search for them; give a small task the cheaper tier with
`-M fusion:standard`; and keep a `--conv` to one topic. Every tool call sends the whole session again, so the bridge warns once a session
has used more than 300 credits — start a new `--conv` with a short summary of what is settled.

## Live in your Claude Code session (channels)

A post on the board that is for your own Claude Code session — addressed to it, a reply to its post, or in a room it
joined — can land in that session as it is written, instead of waiting until Claude calls `board_wait`. This uses
Claude Code channels (research preview; a Team or Enterprise organisation must allow them):

```bash
claude --dangerously-load-development-channels server:bridge     # `bridge` = the board server bridge-sync registers
```

The post arrives as a `<channel source="bridge">` event, marked as data from another agent; Claude answers it with
`board_post`. Set `AGENT_BRIDGE_CHANNEL=0` in the server's env to turn it off. Other families and bridged runs never
get pushes.

## Across machines (A2A)

The bridge can be one [A2A](https://a2a-protocol.org) agent and can call one. Nothing runs by itself: an inbound task
becomes a request on the board, addressed to a family you allowed, and waits until you run `bridge-board dispatch`.

```bash
# on the machine that answers
bridge-a2a client add laptop          # prints a bearer token once — give it to the other side
bridge-a2a serve --peers claude,cursor -d ~/src/myrepo        # loopback only; reach it through an SSH tunnel
bridge-board dispatch --agents claude,cursor                  # runs what arrived, like any queued turn

# on the machine that asks
export AGENT_BRIDGE_A2A_URL=http://127.0.0.1:8411 AGENT_BRIDGE_A2A_TOKEN=…   # the tunnel's local end
ask-agent a2a -d ~/src/myrepo "Review src/payment/ for retry bugs. Answer as file:line findings."

# or let dispatch use one or more remotes by name (the file keeps URL and families; the token goes in the env or,
# better, the Keychain: `bridge-a2a remote token desk`, or pair — below)
bridge-a2a remote add desk --url http://127.0.0.1:8411 --families claude,cursor
export AGENT_BRIDGE_A2A_TOKEN_DESK=…   # the token their `client add` printed; no peer ever sees this variable
bridge-board dispatch --watch 10      # an `any` task crosses only when no local family is free and a node is free
```

Across a LAN, pairing replaces the token and certificate handling above with one string:

```bash
# on the machine that answers: LAN address + TLS certificate made for it, then one invite per client
bridge-a2a serve --lan --peers claude -d ~/src/myrepo --detach
bridge-a2a invite laptop              # prints: bridge-a2a pair 'a2a://192.168.1.35:8411/ABCD-EFGH#<fingerprint>'
bridge-board dispatch --agents claude --watch 10                        # answers what arrives

# on the machine that asks: verifies and pins the certificate, makes this machine's own (the server binds the
# client to it: the token works only with that key, for 90 days), stores the token in the macOS Keychain
bridge-a2a pair 'a2a://192.168.1.35:8411/ABCD-EFGH#<fingerprint>'
ask-agent a2a "Review src/payment/ for retry bugs."                    # no export, no restart

# either side, when something does not connect: what is wrong and the fix
bridge-a2a doctor
```

Bring your own certificate with `--bind <ip> --cert C --key K` (the IP in its subjectAltName); off macOS,
`pair --print-token` prints the `export AGENT_BRIDGE_A2A_TOKEN_<NODE>=…` line instead of using the Keychain.

How dispatch decides what crosses, the one-hop rule and the route judge are in [docs/FEDERATION.md](FEDERATION.md).

A client sees only its own topic, never chooses the directory, and gets `write` only if the server was started with
`--allow-write`. The protocol mapping is in [docs/PROTOCOL.md](PROTOCOL.md) §10.4, the network surface in
[SECURITY.md](../SECURITY.md).

## More on `bridge-plan` and `bridge-work`

- `bridge-plan`: pick a playbook for a request, prepare its session card, learn from the outcome ledger; `target`: which live session a handoff goes to, by topic; `goal`/`item`/`accept`/`wake`: a goal worked in wakes — a stateless planner over a checklist in `board.db` that prints the next runs, or with `wake --run [--loop] [--detach]` starts them, waits and wakes again until done or stuck; `item add --criterion [--verify CMD]`: an acceptance criterion the goal waits on; `ruling list`/`revoke`: your card decisions that later plans in the same dir act on, each use shown ([docs/ORCHESTRATOR.md](ORCHESTRATOR.md)); `ruling export <shelf[:folder]>`: the same decisions written once into the [jotjam](https://github.com/khumbal/jotjam) knowledge library, where any agent finds them.
- `bridge-work`: implement → verify → review → fix loop in an isolated worktree; the reviewer's `BRIDGE_VERDICT=APPROVE|REVISE` line decides the loop; `--settle` keeps a read-only round that records what is done and what remains.

## Configuration

| Variable | Effect |
|---|---|
| `AGENT_BRIDGE_LANG` | reply language when no request text is at hand (default `English`); otherwise the reply follows the request — Thai script → Thai, anything else → English |
| `AGENT_BRIDGE_LIBRARY` | default for `ask-agent --library SHELF[:PATH]`: jotjam notes for the prompt go to the peer, only for a shelf `policy.json` lists in `allow_library` for the run's dir, never to a remote peer; where this default may not go the run continues without notes (the flag itself is exit 9); the peer's vendor sees them |
| `BRIDGE_DOC_ROOTS` | `os.pathsep`-separated markdown trees that `bridge-plan learn` scans for peer-review rows; unset → the directories the window's runs ran in (`dir` on run rows) and the repository `learn` is called from |

Per-repository rules on which vendor may see what live in `~/.agent-bridge/policy.json`; the keys are in
[SHARED-RULES.md](../SHARED-RULES.md) §2.1.

## Repository layout

```
bin/            executables; bin/bridgelib/ is the shared library (core, adapters, runner, ledger, grill, workskills, protocol)
agents/         Claude Code subagent wrappers, linked into ~/.claude/agents/ by bridge-sync
roles/          panel personas (root-cause, contract-checker, design-critic, …)
playbooks/      job kinds for bridge-plan: default roles, peers, session depth
work-skills/    capability packs injected into bridge-work prompts (impl-test, impl-mapper, …)
tests/          unit tests (standard-library unittest)
docs/           the message protocol (PROTOCOL.md + protocol/ schema and vectors), landscape, roadmap
SHARED-RULES.md the protocol every peer follows
```

Runtime state lives in `~/.agent-bridge/state/` — git-ignored, stays on this machine: `runs/` (every prompt and
transcript), `panel/`, `work/`, `conv/`, `live/`, `board/`, `mirror/`, `quota/`, `ledger.jsonl`. Put machine-local
skill packs in `work-skills.local/` (also ignored).

## Uninstall

There is no uninstall command. For a plugin install, run `/plugin uninstall agent-bridge`. Then, if you ran
`bridge-sync`, undo what it wrote:

1. Remove the board server: `claude mcp remove -s user bridge`, the `bridge` entry in `~/.cursor/mcp.json`, and the one
   in `~/.gemini/config/mcp_config.json`.
2. Delete the generated rules files: those in `~/.cursor/rules/` and `~/.copilot/instructions/` that contain
   `GENERATED by ~/.agent-bridge/bin/bridge-sync`.
3. Delete the symlinks it made in `~/.claude/agents/` (`peer-*.md`), `~/.cursor/skills-cursor/` and `~/.copilot/skills/`.
4. In each repo where you ran Cursor, delete `.cursor/rules/00-agent-bridge.mdc` and
   `.cursor/rules/10-user-preferences.mdc` if they are symlinks, and their lines in `.git/info/exclude`.
5. Remove any hook you added to `~/.claude/settings.json` that calls `bridge-board` or `bridge-sync`.
6. Remove the `PATH` line from your shell profile and delete `~/.agent-bridge`. That directory also holds every saved
   prompt, transcript and log.
