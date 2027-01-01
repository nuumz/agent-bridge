# agent-bridge

[![test](https://github.com/nuumz/agent-bridge/actions/workflows/test.yml/badge.svg)](https://github.com/nuumz/agent-bridge/actions/workflows/test.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Let the coding agents on your machine call each other.** agent-bridge wraps the CLIs you already have (Claude Code,
Cursor Agent, GitHub Copilot CLI, OpenAI Codex CLI, Google Antigravity) behind one command, so one agent can ask
another for a second opinion, a review panel or a verified fix.

```bash
ask-copilot -d ~/src/shop "Review the diff in src/payment/ for retry bugs. Answer as file:line findings."
```

The answer comes back as text, followed by one line that says how to continue the session and where the log is:

```
[bridge] agent=<peer> session=<id> tokens=in:<n>/out:<n> log=<path>
```

- **Nothing to run.** No daemon, no database server, no package to install: a git clone and Python's standard library.
- **No API keys.** Each peer runs under the login and plan its own CLI already has.
- **Read-only by default.** Runs are read-only unless you pass `-m write` or use `bridge-work` / `bridge-fix`, within
  [these limits](#safety-and-privacy). The bridge itself never commits.
- **Evidence over consensus.** Panel roles are told to cite `file:line` or mark a claim UNVERIFIED, and a script checks
  every citation against the files.

> **Status: early.** There is no tagged release yet: a clone and the plugin both follow `main`, and flags can still
> change. See [what is supported](#supported-peers) and [the known limits](#safety-and-privacy) before you rely on it.

## What you can do with it

| You want | Command | What happens |
|---|---|---|
| A second opinion from another model | `ask-agent` | one peer answers one prompt; `--conv <name>` keeps the thread going |
| Several reviewers on one problem | `bridge-panel` | roles such as root-cause and design-critic answer in parallel, challenge each other's citations, and a leader writes one report |
| A change implemented and checked | `bridge-work` | a peer writes in an isolated git worktree, your verify command runs, a second peer reviews the diff, and findings go back for another round |
| A defect taken from cause to fix | `bridge-fix` | a panel finds the cause, the flow **stops for your decision**, then `bridge-work` makes the fix |
| Agents that leave each other messages | `bridge-board` | a local message board and task queue (one SQLite file) that agents reach over MCP |

```mermaid
flowchart LR
    you["You, or your main agent"] --> bridge["agent-bridge"]
    bridge --> claude["claude"]
    bridge --> cursor["cursor-agent"]
    bridge --> copilot["copilot"]
    bridge --> codex["codex"]
    bridge --> agy["agy"]
    claude & cursor & copilot & codex & agy -. "answer, session id, log" .-> bridge
```

## Requirements

- macOS or Linux
- `git`
- Python 3.11 or newer as the `python3` on your `PATH`. The one that ships with macOS is older and fails with
  `No module named 'tomllib'`.
- At least one peer CLI from the table below, installed and logged in. Two from different vendors is where it pays off.
- Optional: `tmux`, only for `bridge-watch --tmux`

### Supported peers

| Peer | Binary | Shortcut | State |
|---|---|---|---|
| [Claude Code](https://docs.anthropic.com/en/docs/claude-code) | `claude` | `ask-claude` | in regular use; leads panels by default |
| [GitHub Copilot CLI](https://github.com/github/copilot-cli) | `copilot` | `ask-copilot` | in regular use |
| [Cursor CLI](https://docs.cursor.com/en/cli/overview) | `cursor-agent` | `ask-cursor` | tested against the real CLI; [every run touches some of your files](docs/GUIDE.md#what-a-cursor-run-changes) |
| Google Antigravity CLI | `agy` | `ask-agy` | tested against the real CLI; can [turn on web access by itself](#safety-and-privacy) |
| [OpenAI Codex CLI](https://github.com/openai/codex) | `codex` | `ask-codex` | **not yet run against a real `codex`**: written from its source, passes the stub-based adapter tests |
| An agent on another machine | none | `ask-agent a2a` | over the [A2A protocol](https://a2a-protocol.org); see [the guide](docs/GUIDE.md#across-machines-a2a) |

## Install

**As a clone**, for any shell:

```bash
git clone https://github.com/nuumz/agent-bridge.git ~/.agent-bridge
echo 'export PATH="$HOME/.agent-bridge/bin:$PATH"' >> ~/.zshrc   # or ~/.bashrc
exec $SHELL
ask-agent --list        # which peers are installed, and login status where the CLI exposes it
```

Restart any Claude Code session that was already open: its Bash tool keeps the old `PATH`.

**As a Claude Code plugin** (2.1.275 or later), which also adds the `peer-*` subagents:

```
/plugin install agent-bridge --marketplace nuumz/agent-bridge
```

The plugin puts the commands on the `PATH` of Claude's Bash tool only. To use them in your own terminal as well, use
the clone.

### Optional: share your rules and the board

`ask-agent` works without this step. Run `bridge-sync` when you want every peer to follow the rules in your
`~/.claude/CLAUDE.md`, see your skills, and reach the board:

```bash
bridge-sync
```

It writes to your home configuration (`~/.claude`, `~/.claude.json`, `~/.cursor`, `~/.copilot` and, for Antigravity,
`~/.gemini`) and deletes bridge runs older than 14 days, so read
[what it changes](docs/GUIDE.md#what-bridge-sync-writes) first. It leaves alone any rules file it did not generate.

## Quick start

```bash
# ask, then keep talking to the same session
ask-agent claude --conv design-x -d ~/src/shop "Propose a schema for order retries."
ask-agent claude --conv design-x -d ~/src/shop "What breaks if two writers race?"

# see exactly what would run, without sending anything
ask-agent copilot --dry-run -d ~/src/shop "Review src/payment/"

# a panel in the background; -p lists the vendors allowed to see the repo
bridge-panel run rc-timeout -p claude,copilot -r root-cause,contract-checker -d ~/src/shop --detach \
  "Checkout times out after the second retry. Expected: it stops after one."
bridge-wait panel rc-timeout      # exit 75 means still running: call it again
bridge-panel show rc-timeout

# an implementation on its own branch, bridge/add-mapper-test
bridge-work run add-mapper-test -d ~/src/shop -p claude,copilot \
  --files 'tests/**' --verify 'make test' "Add a test for the mapper's empty input."
bridge-work show add-mapper-test

# not sure which one fits? this suggests a command and starts nothing
bridge-plan "why does checkout time out after a retry" -d ~/src/shop -p claude,copilot

# watch every running peer
bridge-watch
```

`bridge-work` leaves its change **uncommitted** in `<repo>/.claude/worktrees/bridge-<name>`. You read it, commit it and
merge it.

## Safety and privacy

**Every call sends data to a vendor.** The prompt, and every file the peer decides to read, go to that peer's vendor
under your own login. The bridge adds no telemetry. Decide per vendor what your code may be shared with:

- `ask-agent` runs the peer you name. The pipelines take `-p`, the list of peers allowed to see the repo.
- `~/.agent-bridge/policy.json` sets rules per repository. A run whose directory (`-d`) is denied stops with exit 9
  before anything is sent:

  ```json
  {
    "defaults": { "allow_peers": ["claude", "copilot"], "allow_fetch": false },
    "repos": { "~/work/secret-project": { "allow_peers": ["claude"], "deny_modes": ["write"] } }
  }
  ```

Two behaviours to know before you share a private repo:

- **A path in your prompt grants access.** When a read-only prompt cites an absolute or `~/` path in another git repo
  under your home directory, the peer may read that whole repo. The run prints `[bridge] add-dir (cited in prompt)`.
  The policy is checked for `-d` only, **not for the cited repo**.
- **Antigravity can go online without a flag.** `ask-agy` turns on web access when a question looks like research, and
  prints that it did. `--scoped` or `"allow_fetch": false` in the policy keeps it offline.

| Rail | How it is enforced |
|---|---|
| Read-only by default | `ask` and `plan` runs use each CLI's own read-only or deny mechanism |
| No commit, push or tag by a peer | the CLI's deny list; for Codex, its sandbox. Not proven for a local commit by a script in an Antigravity write run; an agent on another machine follows its own rules |
| One hop | commands that start a peer refuse to run inside a bridged run, so peers do not start more peers |
| Isolated writes | `bridge-work` and `bridge-fix` write in their own worktree and branch |
| Quota fail-fast | a peer that reports an exhausted plan is skipped for 30 minutes (exit 7) |

These rails are only as strong as each CLI's permission system; **the bridge is not a sandbox**. A script that a write
run is allowed to execute can still do what the script does. [SECURITY.md](SECURITY.md) lists the known gap of every
rail. Treat a peer's answer as untrusted input: open the lines it cites before you act on them.

Prompts, transcripts and logs stay on your disk under `~/.agent-bridge/state/`. They can contain your source code.

## Cost

The bridge itself is free, but each peer run uses that vendor's plan or credits, and a panel starts several runs.
`bridge-plan` prints a rough budget before you start, and `bridge-plan usage` shows how much of each plan is used. Automated use is subject to each vendor's terms, so check yours
before running many peers at once.

## Commands

| Command | Purpose |
|---|---|
| `ask-agent <peer>`, `ask-<peer>` | run one task on a peer |
| `bridge-plan` | pick the right command for a request; run a longer goal from a checklist ([design](docs/ORCHESTRATOR.md)) |
| `bridge-panel` | several roles, cross-examination, one report |
| `bridge-work` | implement, verify, review and repeat in a worktree |
| `bridge-fix` | analyse, wait for your decision, fix |
| `bridge-wait` | wait for a detached run |
| `bridge-watch` | live view of every bridged run |
| `bridge-board` | message board, task queue and MCP server |
| `bridge-live` | long-lived peers that talk in a room |
| `bridge-sync` | share your rules, skills and the board with every peer |
| `bridge-a2a` | reach agents on another machine; off by default |

Every command takes `--help`.

### Across machines

On the machine that answers:

```bash
bridge-a2a serve --lan --peers claude -d ~/src/shop --detach
bridge-a2a invite laptop                             # prints the pair command for the other side
bridge-board dispatch --agents claude --watch 10     # runs what arrives
```

On the machine that asks, paste the `bridge-a2a pair …` command it printed. If that prints an `export …` line (it does
wherever there is no macOS Keychain), run it too. Then use `ask-agent a2a "…"`. If something
does not connect, `bridge-a2a doctor` says why. SSH tunnels, tokens and certificates are in
[the guide](docs/GUIDE.md#across-machines-a2a).

## Documentation

| Read | For |
|---|---|
| [docs/GUIDE.md](docs/GUIDE.md) | answering a peer's question, Copilot runs, live channels, A2A, configuration, uninstall |
| [SECURITY.md](SECURITY.md) | what leaves the machine, each rail and its gap, reporting a vulnerability |
| [SHARED-RULES.md](SHARED-RULES.md) | the full protocol: options per CLI, exit codes, pipelines |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | the message format between agents, with a JSON Schema and test vectors |
| [docs/landscape.md](docs/landscape.md) | how it compares with other multi-agent tools |
| [docs/ROADMAP.md](docs/ROADMAP.md) | what is planned, and what is deliberately not |

## Contributing

Bug reports and pull requests are welcome. Panel roles, playbooks and work-skills are plain markdown files, so adding
one needs no code. Start with [CONTRIBUTING.md](CONTRIBUTING.md); the tests need no peer CLI and send nothing:

```bash
python3 tests/run.py
```

## License

[MIT](LICENSE). agent-bridge is an independent project, not affiliated with or endorsed by Anthropic, Anysphere, GitHub,
OpenAI or Google. Product names belong to their owners.
