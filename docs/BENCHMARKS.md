# Agent Bridge — Historical Measurements & Probe Logs

Empirical numbers, cost snapshots, and CLI verification logs extracted from `SHARED-RULES.md` so the normative protocol stays compact and scannable while keeping every historical basis reproducible.

## Token Profiles & Cost Baselines

- **`--text` (Claude, measured on `2.1.326`, 2026-11-22):** disabling tools, user settings (`CLAUDE.md`, hooks, plugins), MCP servers, skills, and saved sessions reduces the system prompt from ~33k cache-written tokens to ~2–3k tokens per call.
- **`--scoped` (Claude, measured on a PONG, 2026-12-08):** restricting tools to `Read,Grep,Glob,Bash` + board MCP (`--strict-mcp-config --disable-slash-commands`) dropped first-turn context from **35.4k → 18.2k tokens** and eliminated the `ToolSearch` turn.
- **Dispatched read confinement (Claude, measured on `2.1.340`, 2026-12-10):** without `permissions.blockReadsOutsideWorkingDirectories: true`, pre-approved `cat <outside>` printed files outside the workspace even though `Read` refused them. Also confirmed `git -C` burned 7 calls on an A2A task when left unmentioned in the preamble.
- **Claude worker run cost (ledger snapshot 2026-12-11, n=54):** median **$0.84**, max **$1.72**.
- **Quota fail-fast motivation (2026-09-26):** 24 runs in three days hit the same exhausted-plan message while their panel leaders were paid in full.

## Tool Denial & Shell Rules Measurements

- **Read-only Claude Bash pre-approvals (2026-09-26):** 449 denials in 194 runs (median 33 turns vs 1); **363 of 446** denials were `for` loops, `VAR=…;` prefixes, and heredocs that the permission matcher cannot split.
- **Cursor `Shell(*)` removal (2026-10-13):** denying `Shell(*)` blocked `git log`/`diff`/`blame` and burned **50–140 tool calls per ask run**; allowlist entries could not override `Shell(*)` (verified 2026-09-12).
- **Copilot MCP disabling (CLI `1.0.112`, 2026-11-16):** none of the user/built-in MCP servers was called across 117 runs; disabling them reduced time to first model call from **7.1 s median → 5.0 s**.
- **Copilot `task` sub-agent exclusion (CLI `1.0.119`, 2026-12-01):** built-in `task` sub-agents ran a read-only review past `-t` (119 reads, 2.8M tokens, killed at 540 s with no answer).
- **Copilot model router (`--depth deep`, 2026-10-30..11-13):** left on `auto`, the CLI router rated reviews and root-cause hunts as "medium complexity" and ran **58 of 81** on its mid model (`auto` also refuses `--reasoning-effort`).
- **Copilot Fusion (CLI `1.0.129`, 2027-01-01):** one 190-line file with five planted defects, AI credits as the CLI reports them.
  - New session: `gpt-6.2-sol:high` **15.1, 14.6** · `fusion:high` **11.6, 9.0, 12.3** · `fusion:standard` **6.2, 5.1**. All seven runs
    named all five.
  - A review of a real 9-file change, once each: `gpt-6.2-sol:high` **49.8** · `fusion:high` **47.4** (it chose `gpt-6.2-sol` alone), with
    largely the same findings. The saving depends on the route Fusion picks.
  - A one-line follow-up: `gpt-6.2-sol:high` **2.0** · `fusion:standard` **0.4** · `fusion:high` **27.4, 28.4** (it moved to `claude-opus-5.5`, which
    read the session uncached). `gpt-6.2-sol:high` after a `fusion:high` first turn: **6.1**.
  - The credits in Fusion were at the models' full per-token price: GitHub's advertised discount is not in the CLI's figure.
- **Copilot `--add-dir` spec replay (2026-10-24):** granting the cited spec root yielded **13 `file:line` citations** found by the peer vs **5** without it and **3** in the original run.

## Multi-Turn Dialog & `bridge-live` Measurements

- **Dialog (`ask-agent dialog`, probe repo, real CLIs, 2026-09-12):**
  - 13–28 s and ~22k Cursor input tokens per turn.
  - Claude $0.10–0.52 per turn (turn 1 writes the rules cache).
  - A 3-round dialog takes ~2–3 min and six paid runs.
  - End-to-end verified: live ask-back (Cursor asked, caller answered on the board, rc 0), 1-round dialog with distinct session ids, moderator labels, one mirror post per turn.
- **`bridge-live` single peer (2026-10-05, mode `ask`):**
  - 5 turns for **$0.43 total**: turn 1 **$0.34** (cache written), turns 2–5 **$0.01–0.03** each.
  - Context kept across turns; max-turns, budget, idle, and `stop` left no stray process.
- **`bridge-live` rooms (2026-10-05, `design-critic` + `simplicity-advocate` on `bin/bridge-live`):**
  - Unprompted 3-round rebuttal with line citations and concessions: 8 turns, **$1.13**, ended by `max-turns`.
  - Converging pair stopped after 1 turn each via `[[AGREE]]`-echo suppression.
  - Resume after stop: **$0.034** with context kept; 15 s turn timeout abandoned and respawned with earlier context.

## Panel (`bridge-panel`) Measurements

- **3-round probe incident (2026-09-12, same fixture & prompt):**
  - Cursor `--mode ask`, 4 roles: **7 min / $2.3 Claude-side / 154k Cursor input**.
  - Cursor default agent mode, 4 roles: **8 min / $1.4 / 283k**.
  - Agent mode + shared case file + blind first pass + `--parallel 3` (leader kept 3 roles): **6 min / $0.7 / 185k**.
  - All three runs found the same two independent defects and ended unanimous `[[AGREE]]`.
- **`--parallel` cap (2026-09-27):** old cap of 3 serialised a 4-role panel in each round (**+1.5 min of 6.3 min**).
- **2-role abort rule (2026-09-26):** five single-role "reports" reached the user before the `<2` answering-roles abort gate was added.

## CLI & End-to-End Verification Log

- **2026-09-12 (throwaway repo, real `claude` + `cursor-agent`):** read-only blocks file creation, write creates files, `-w` isolates writes, `--session` resumes (code-word recall), hop guard exits 3, Claude denies `ask-cursor` in write mode, parallel runs get distinct PID-stamped logs.
- **2026-09-26 (`@github/copilot` `1.0.88`):** JSONL parsing verified live (session id extracted); `--resume`/`--continue` still unverified.
- **2026-09-26 (`bridge-panel gc`):** 1,447 log files / 60 MB accumulated before `bridge-sync` began invoking `gc` on session start.
- **2026-09-27 (shell wait loops):** a hand-written polling loop for `^rc=` hung **2 h 45 min**, and a batch without `timeout: 600000` backgrounded at 120 s leaving an orphan loop; replaced by `bridge-wait`.
- **2026-10-24 (adapter conformance kit):** `tests/test_adapter_conformance.py` caught Cursor's read-only hold crashing when `~/.cursor/` did not exist yet (now creates and removes cleanly).
- **2026-11-16 (`--output=` / `git -C` on Copilot `1.0.112`):** read-only check approves `git log/show/diff/grep -n/status/blame`, `cat`, `sed -n` and refuses `git log --output=`, `git grep -O`, `rg --pre`, `find -exec`, `git -c`, `git -C`, redirects.
- **2026-12-04 (Copilot `1.0.119` `--add-dir` in write mode):** shell writes into added roots even with `--deny-tool=write(<dir>/**)`, so `write` mode omits `~/.copilot/instructions`.
- **2026-12-11 (Claude `2.1.340` flags):** verified `--effort`, `--max-budget-usd`, and `--json-schema` (`structured_output`).
- **2026-12-20 (`agy 1.5.32`):** verified `--mode plan`, `permissions.allow` (`command(rg)`, `read_url(*)`), and effort-suffix conflict guard (passing `--effort` alongside `gemini-4-neon-high` fails with `conflicts with --effort`).
