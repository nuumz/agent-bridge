# Orchestrator on agent-bridge: one design for P1–P4

For the bridge maintainer and whoever implements it. Every `path:line` below is relative to this repo and was opened at
HEAD `4005294` (branch `feat/orchestrator`). Rulings are in §10; nothing in this document is open.

---

## 1. Goal and non-goals

**Goal.** Let a user hand the bridge a goal and have it worked in a loop. A planner wakes with no memory, reads a
checklist and a diff from `board.db`, and names the next runs. Workers run through the existing `ask-agent`,
`bridge-panel` and `bridge-work`, and code (not a model) turns their output into evidence. Every run the planner names
first passes a closed-question judge, and so does every write task whose text the caller did not write. Every budget
exit leaves state that the next wake can read. The four ARTEX patterns map onto bridge pieces like this:

| Pattern | What it becomes here |
|---|---|
| P1 Deterministic graph normalization | Code assigns checklist ids and dedup keys. The planner only *proposes* a parent, and code validates it. Code also turns worker output into evidence: citation rows keyed by resolved anchor, with per-role polarity and a conflict flag. Model-written `about` edges are kept as untrusted data and are never used to merge. |
| P2 Stateless planner + persistent checklist | One `claude --text` call per wake. Its input is rows plus a diff that code builds, never an earlier planner reply. Two tables in the existing `board.db`. |
| P3 Budget-triggered settlement | **Planner:** the last `max(1, ceil(0.10 × cap))` wakes are settle wakes, and their op schema has no `next`. **Workers:** `bridge-work --settle` reserves `max(1, ceil(0.10 × rounds))` rounds, which run the implementer as a new process in `-m plan` with a settlement prompt. Every failed run also prints a resume line built by code. **bridge-live rooms: not met** in this change (see Later, §9). |
| P4 Closed-question policy judge | `judge.py` holds pure functions. The model answers yes/no/unknown on three fixed questions, and `decide()` turns that into allow/deny, failing closed. It judges every planner `next` and every dispatched write task whose text the caller did not write. It enforces from the first change. |

**Non-goals**
- No daemon, no dependency, and no second place for state (AGENTS.md:40; docs/ROADMAP.md:66). Plan state lives only in
  `board.db`. `wake --detach` adds a run log and an rc sentinel under `state/plan/<name>/`, the same way bridge-work
  uses `work/<name>/`. Those are run outputs, not state.
- No envelope change: no new kind, header key or field (AGENTS.md:37-39). `docs/PROTOCOL.md` gains only the `plan:`
  topic prefix and its reopen rule (§7). The schema and vectors stay as they are, because `tests/test_protocol.py`
  does not check topic prefixes.
- Planner ops never become board turns or tasks. Nothing the planner writes is posted with user authority. Its cards
  are authored `bridge-plan`, a script identity that is never `decision` (docs/PROTOCOL.md:52).
- No commit, push or PR. `done` means "a READY branch exists", never "committed" (docs/ROADMAP.md:68; bin/bridge-work:20).
- The judge is not a security boundary. The static rails stay the boundary (bin/bridgelib/core.py:258-266), and the
  judge can only take permission away, never add it. There is no override.
- Tools are never taken away from a running process. No adapter can do that, and Cursor's read-only rail is applied
  in `prepare()` at spawn (bin/bridgelib/adapters.py:364-382). Worker settlement therefore always starts a new
  process in `-m plan`.
- `bridge-live` is unchanged. Its `base_argv` is fixed from `opts.mode` when it starts (bin/bridge-live:240-242), so a
  read-only settle turn there needs its own change (Later).
- There is no cross-run observation graph in `board.db`, and no wall-clock kill-and-settle. Each waits for a consumer (§9).
- No overlap with Claude agent teams (docs/ROADMAP.md:69). What this adds is cross-vendor workers over deterministic
  DB state.

---

## 2. As-built reuse map

| Need | Existing piece | Cite |
|---|---|---|
| The only DB; additive migration | `SCHEMA` runs through `executescript` on every `connect()`; `ALTER` guards; `tx()` = BEGIN IMMEDIATE | bin/boardlib.py:36-56, :63-77, :80-88 |
| Topic cleanup | `gc` deletes `messages, cursors, tasks, members` per closed topic; `close_idle` skips topics with a queued/claimed task or an open request to a user | bin/boardlib.py:784-794, :797-814, `OPEN_REQUEST` :414 |
| Reopen on use | `reopen_topic` (used by `Conv`) | bin/boardlib.py:778; bin/bridgelib/runner.py:190 |
| Turns only for family addressees | a request is a turn only when `to in FAMILIES`; it is queued `origin=user` | bin/boardlib.py:264-276, :302-305 |
| Who may spend | `may_spend` = `user:*` or `@primary` | bin/boardlib.py:309-311 |
| Peer-origin task marker | `_task_insert(... peer ...)` → `origin='peer'\|'user'`, `requested_by` | bin/boardlib.py:651-660 |
| A2A requester identity | `a2a:<name>`; its request is posted with that author | bin/bridgelib/a2a.py:84, :300 |
| Identity grammar; script identity | `IDENTITY = [^\s+@*][^\s+]*`; `<slug>` speaks for itself; precedent `CARD_AUTHOR = "bridge-fix"` | bin/boardlib.py:216; docs/PROTOCOL.md:52; bin/bridge-fix:39 |
| The human's address | `user_identity()` | bin/boardlib.py:227-229 |
| Card shape | `card(kind, rows)` question · options · recommendation · if undecided; `card_questions` reads the cells back | bin/boardlib.py:474-492 |
| Pid liveness that survives pid reuse | `proc_alive(pid, hint)` | bin/boardlib.py:103-109 |
| Dispatch gates and context | peer tasks need `--include-peer-tasks`, write needs `--allow-write DIR`; one run per family; recent topic messages appended to the worker prompt; `Popen` without waiting | bin/bridge-board:409-426, :430-432, :437 |
| Task close path | `BoardRun.finish` → `_reply` (`blocked` + `missing:`) + `task_done(..., "failed")`; `failed` is terminal | bin/bridgelib/runner.py:99-115, :142-167; bin/boardlib.py:689-691 |
| Lease requeue | `sweep` requeues only `claimed` tasks | bin/boardlib.py:610-620 |
| Hop guard | `hop_active` / `bridged_identity`; ask-agent exits 3 | bin/bridgelib/core.py:46; bin/ask-agent:204-212 |
| Disabled peer | exit 4 | bin/ask-agent:20, :235-237 |
| Run outcome facts | ledger `run` row: `conv`, rc, session, log, citations_ok/total, asked_back, ask; `ts` added by `record` | bin/bridgelib/runner.py:265-283; bin/bridgelib/ledger.py:74-78 |
| Work outcome facts | ledger `work` row: name, ok, verify_rc, rounds | bin/bridge-work:494-505 |
| Panel outcome facts | ledger `panel` row by name, per-role `citations`, no totals | bin/bridge-panel:686-699 |
| Ledger backfill ignores other log names | regex `<stamp>-<family>(.recover)?.prompt`; `ledger.RUNS` is its own binding | bin/bridgelib/ledger.py:15, :157-160 |
| Live rows survive rebuild | `_with_live` | bin/bridgelib/ledger.py:132-141 |
| Text-only Claude | `--tools "" --setting-sources project --strict-mcp-config --disable-slash-commands --no-session-persistence` | bin/bridgelib/adapters.py:138-142 |
| Dispatched read-only Claude task | `--tools Read,Grep,Glob,Bash --strict-mcp-config --mcp-config <board only> --disable-slash-commands --settings <reads confined to the workspace>` | bin/bridgelib/adapters.py:143-155 |
| Process-group child with a start hook | `runner.run(..., on_start)`; `core.run_tool` (no start hook yet) | bin/bridgelib/runner.py:47-53; bin/bridgelib/core.py:186-202 |
| Detach + rc sentinel + waiter | `core.detach` :231, `guarded_rc` :106; `bridge-wait` `KINDS` | bin/bridgelib/core.py:231, :106; bin/bridge-wait:33-38 |
| Citation normalizer | `CITE_RE`; `resolve_cited` (granted roots only); `verify_citations` key = (resolved path, line) | bin/bridgelib/evidence.py:20, :99-136, :139-183 (key :156) |
| Resolver version rule | bump only for a change that can move a citation's status | bin/bridgelib/evidence.py:27-31 |
| Panel share points | `MAX_SHARE`; `cross_prompt`; `synth_prompt`; report written with the citation table appended | bin/bridge-panel:59, :297-299, :326-329, :604, :868 |
| Panel cross pass role naming | `f"{r} (cross)"`; `cite_score` folds it back | bin/bridge-panel:560, :853; bin/bridgelib/evidence.py:198-202 |
| Parallel peer runs | `ThreadPoolExecutor(max_workers=o.parallel)` | bin/bridge-panel:485, :555 |
| Decision-table reader | `bridge-fix section()` = first `## <heading>` prefix match | bin/bridge-fix:73-76 |
| Work loop, fallback, report | rounds loop; `ask_with_fallback` (conv `+ "-fallback"`, returns the peer used); `notes` = the run's `[bridge]` lines; report "How to take it" | bin/bridge-work:421-471, :71-84, :55-56, :489-493 |
| Fallback rc set | `FALLBACK_RC = (7, 127, 4)` | bin/bridge-work:62 |
| Test stubs | `FAKEBIN_LOG/EXIT/STDERR/STDOUT/RESULT/SLEEP`; one `FAKEBIN_RESULT` per process env | tests/fakebin/_fakebin.py:8-17 |
| Panel and work test harnesses | patch `bp.run_tool` / `bp.PANELS`; patch `w.ask_with_fallback`, `w.verify`, `ledger.LEDGER` | tests/test_panel_report.py:127-128; tests/test_work_rounds.py:102-106 |

**Facts that shape the design**
- `verify_citations` re-reads the live file on every call (bin/bridgelib/evidence.py:167-168), including `synth`
  days later (bin/bridge-panel:853). The case file quotes only files the problem names (bin/bridge-panel:182-196).
- `parse_plan` takes the **first** json block (bin/bridge-panel:241). Observation and settlement blocks need their own
  "last block with key K" parser.
- `ask-agent --text` exists, but it goes through `execute()` (bin/ask-agent:245-251, :270). `execute()` appends the
  resume-promising `PROTOCOL` (bin/bridgelib/runner.py:27-29, :315), writes a `type: run` ledger row classified from
  the prompt (:265-266), and runs in `o.dir` (:340), where project settings load (bin/bridgelib/adapters.py:133).
- On a failed run, `_execute` parses the partial stream, session included (bin/bridgelib/runner.py:349-355), and
  still writes the ledger row. `Conv.record` stores the session **only on success** (:409), so `--conv` after a
  failure resumes the last successful session, or none. A run killed by a signal to ask-agent itself raises before
  the partial parse (:341-346) and has no session to name.
- Dispatch never sees the worker's rc (bin/bridge-board:437). There is no `blocked` task status
  (bin/boardlib.py:689-691).
- `close_idle` never closes a topic with an open request to a user (bin/boardlib.py:806-811), so an open card keeps
  its topic alive.
- `bridge-live --extend` sets how many turns one `[[EXTEND]]` decision adds at the cap. It does not raise the cap
  (bin/bridge-live:617).
- `bridge-plan` rewrites any unknown first word to `plan` (bin/bridge-plan:922).

---

## 3. State model

Everything new lives in the **existing** `~/.agent-bridge/state/board/board.db`, added to `boardlib.SCHEMA`.
`CREATE TABLE IF NOT EXISTS` is enough, because `connect()` runs the script every time (bin/boardlib.py:70). One goal
is one topic, `plan:<name>`. Worker outcomes are **not copied** into these tables. They stay in the ledger and the
per-command dirs, and code derives them at wake time (§5.2), so each outcome has one source. The only run facts
stored here are the ones nothing else holds: which wake spawned an item's run, its pid, a judge denial, the spawned
run's rc and judge outcome in `wakes.ops` (the only record for a run that never reached `execute()`), and the seq of
each card a wake posted.

```sql
CREATE TABLE IF NOT EXISTS checklist(
  topic_id   INTEGER NOT NULL,              -- topics.id of plan:<name>
  id         INTEGER NOT NULL,              -- code assigns MAX(id)+1; id 1 = the goal (root)
  parent     INTEGER,                       -- NULL only for id 1; proposed by the planner, validated by code
  title      TEXT NOT NULL,
  done_when  TEXT NOT NULL DEFAULT '',      -- prose for planner and human; never a machine predicate
  kind       TEXT NOT NULL CHECK(kind IN ('goal','ask','panel','work')),
  files      TEXT,                          -- work items: globs; set by the user CLI only, never by an op
  verify     TEXT,                          -- work items: shell command; set by the user CLI only
  meta       TEXT,                          -- id 1 only: {"dir", "peers", "cap", "max_runs"} (JSON)
  state      TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','dropped','accepted')),
  dedup_key  TEXT NOT NULL,
  run_wake   INTEGER,                       -- wakes.n that last spawned this item's run (set before Popen)
  run_pid    INTEGER,                       -- that run's pid (set after Popen); NULL until then
  run_hint   TEXT,                          -- proc_alive hint: the delimited tag on the run's command line (Keys)
  denied     TEXT,                          -- judge deny reason; set by code, cleared only by `bridge-plan item set`
  rev        INTEGER NOT NULL DEFAULT 1,    -- +1 on every write to the row (CAS token), but --extend's cap in meta
  created_by TEXT NOT NULL,                 -- 'user:<name>' | 'wake:<n>'
  updated_at INTEGER,
  PRIMARY KEY(topic_id, id), UNIQUE(topic_id, dedup_key));

CREATE TABLE IF NOT EXISTS wakes(
  topic_id    INTEGER NOT NULL,
  n           INTEGER NOT NULL,             -- 1, 2, ... ; inserted in the same tx as the ops it applied
  at          INTEGER NOT NULL,
  board_seq   INTEGER NOT NULL,             -- MAX(seq) on plan:<name> when the prompt was built
  snapshot    TEXT NOT NULL,                -- {"<id>": [status, rev, ev_hash]}  json.dumps(sort_keys=True)
  fingerprint TEXT NOT NULL,                -- {"<dir>": {"status": sha1, "diff": sha1, "paths": [...]}}
  ops         TEXT,                         -- the batch as applied, each `card` op with its posted seq; the final tx
                                            -- adds per-op outcome (run rc, judge)
  settle      INTEGER NOT NULL DEFAULT 0,   -- 1 = a settle wake (no `next` allowed)
  exit        INTEGER,                      -- the wake's exit code, written by the final tx; NULL = the wake died
  cost        REAL,                         -- planner cost from Parsed.extra `cost=`, else NULL
  PRIMARY KEY(topic_id, n));
```

A `wakes` row exists only for a wake whose batch was applied. A wake that refused its batch, or whose planner failed,
writes no row and does not use up a wake number.

**Keys (all computed by code; any id or key a model supplies is ignored)**
- `KEY_REV = 1`
- `norm(t) = " ".join(unicodedata.normalize("NFKC", t).casefold().split())`. This is deliberately not
  `bridge-work.finding_key`'s `[^a-z0-9]` (bin/bridge-work:210), which strips all non-ASCII: every Thai title would
  key to the empty string and collide.
- `dedup_key = sha1(f"{KEY_REV}\x1f{norm(title)}".encode()).hexdigest()[:16]`, unique per plan. The parent is **not**
  in the key, so the same title proposed under another parent is the same item.
- Item tag (the join key to worker outcomes): `tag = f"plan-{name}-{id}"`. It is the `--conv` for ask runs, the work
  name for `bridge-work run` and the panel name for `bridge-panel run`.
- `run_hint`: the tag with its neighbours on the command line, `--conv {tag} ` for an ask run and `run {tag} ` for a
  panel or work run, trailing space included (the tag is never the last argument). `proc_alive` matches the hint as a
  substring (bin/boardlib.py:109), so a bare tag `plan-x-2` would also match `plan-x-20` or plan `x-2`'s `plan-x-2-3`;
  the delimiters rule that out, as bridge-wait's `( |$)` does (bin/bridge-wait:35, :37-38).
- `ev_hash = sha1(json.dumps(evidence_without_excerpts, sort_keys=True)).hexdigest()[:12]`. Excerpts are left out, so
  a pruned log never looks like a change.
- Panel anchors (P1): the existing citation key `(resolved path, line)` (bin/bridgelib/evidence.py:156). There is no
  new key.
- Card key: `cap` for the cap card, `sha1(norm(question))[:16]` for a planner card. It is computed from the open
  card's question cell (`card_questions`, bin/boardlib.py:489-492), so nothing is stored for it. The cap card's
  question is the constant `CAP_QUESTION = "wake cap reached for plan:<name>"` (name filled in), and key `cap` is an
  exact match on that cell; every other plan card keys by its hash.
- Card → item: `card()` stores no item id (bin/boardlib.py:474-487), so the link lives in `wakes.ops`: the apply tx
  that posts a `card` op records the posted seq on that op. A plan card whose seq is on no `card` op (an `[[ASK]]`
  fact card posted with `--cards`, the cap card) concerns item 1.

**Untrusted model data that is kept.** A planner's proposed `parent`, and a panel observation's `id` and `about`, are
raw observations. Code validates the parent before use. `about` edges are stored on claims, and dangling refs are
listed, but they never merge rows.

**Per-panel state (P1).** There is no new file. Rows in the existing `panel/<name>/citations.json` gain optional keys
`claims` and `conflict` (§5.1). `RUN_OUTPUTS` (bin/bridge-panel:352), `synth` and `bridge-panel gc`
(bin/bridge-panel:729) already cover the file.

**Lifecycle.** `gc` adds `checklist` and `wakes` to its per-topic delete list (bin/boardlib.py:790). `close_idle` is
unchanged. An idle plan topic closes like any other, and the next wake reopens it (`reopen_topic`). An open card keeps
the plan topic alive, because `close_idle` skips a topic with an open request to a user (bin/boardlib.py:806-811). A
plan with no open card is deleted `--days` after it closes, which keeps the 2026-11-17 pile-up ruling
(bin/boardlib.py:797-802). Card rules (at most one open card per key, cap card closed by `--extend`) bound how many
cards a plan can hold open.

---

## 4. Wake cycle

```mermaid
sequenceDiagram
    autonumber
    actor U as User (CLI)
    participant W as bridge-plan wake
    participant DB as board.db (checklist, wakes, plan:<name>)
    participant L as ledger.jsonl + work/ panel/ dirs
    participant P as Planner (claude --text, empty tmp dir)
    participant J as Judge (claude --text, empty tmp dir)
    participant R as Worker (ask-agent / bridge-panel / bridge-work)

    U->>W: wake <name> [--run [--loop] [--allow-write DIR]] [--cards]
    W->>W: hop guard → exit 3 · flock BOARD_DIR/plan-<name>.lock (held → exit 1)
    W->>DB: rows, last wakes row, open cards, rulings
    W->>L: rows tagged plan-<name>-<id>, report.md, citations.json, settlement.json
    W->>W: derive status + evidence · snapshot · diff vs last wake · fingerprint · settle := n > cap - reserve
    alt n > cap
        W->>DB: cap card (reuse an open one) · exit 3, no model call
    end
    W->>P: preamble + goal + rows + diff + open cards + rulings (no earlier planner reply)
    P-->>W: one json {"ops":[...]} block, or [[ASK]]
    W->>W: validate the batch (settle wake: no `next`; ≤ max_runs `next`)
    W->>DB: tx: CAS on revs · apply · post cards · INSERT wakes n (exit NULL)
    loop each `next` op
        W->>J: 3 closed questions over title + brief (DATA JSON-escaped)
        J-->>W: {"answers":{W2,W3,W4}}
        W->>W: decide() · deny → checklist.denied, skip
    end
    alt --run
        loop each allowed `next` (≤ 3 at once, ≤ 1 involving cursor)
            W->>DB: tx: run_wake = n, run_pid = NULL
            W->>R: spawn ask-agent / bridge-panel run / bridge-work run --settle --rounds 3
            W->>DB: tx: run_pid, run_hint
        end
        W->>W: wait for every run it spawned
        R->>L: run / panel / work row (rc, session, citations, settlement)
    else no --run
        W-->>U: print the allowed `next` commands
    end
    W->>DB: tx: wakes.ops outcomes (run rc, judge) · wakes.exit
    W-->>U: exit code
    Note over W,L: the next wake reads those rows; nothing is carried in a session
```

With `--loop`, the cycle repeats until the stop rule in §5.3 holds. Each wake is a fresh planner call.

---

## 5. Per-pattern design

### 5.1 P1 — deterministic normalization

**One rule in two places: models emit raw data, and code computes every id, key and merge.**

**(a) Checklist graph (planner → DB).** The planner never sends an id for a new item or a dedup key. For an `add`,
code assigns `id` and computes `dedup_key`. It treats the proposed `parent` as an observation: the parent must exist
and not be dropped, and the new item's depth must be ≤ 3, where the goal is depth 0. The parent defaults to 1. Any
violation refuses the whole batch (§5.2 validation). An `add` that hits an existing `dedup_key` is a no-op, reported in
the next diff as `add matched #M`. That includes a dropped row, so a dropped item is never silently resurrected, and
it includes the same title under another parent.

**(b) Worker output (panel) → citation rows.** This extends `evidence.py`. It is not a second graph.
- `parse_observations(text) -> (list[dict], span | None)` reads only the **last** fenced json block whose top-level
  object has an `observations` key. That skips code quoted earlier in the reply, and Cursor's interim chunks. Malformed
  entries are skipped (a missing or blank claim included). An `id` or `about` that is not a short token
  (`[\w.-]{1,32}`, `about` with an optional `<role>/`) is dropped to `null` and the claim kept, so model text
  cannot add a row or a heading to the table and section code vouches for. A missing or bad block gives `[]`.
  A reply is never refused or re-asked (docs/ROADMAP.md:8-13).
  As built, it reuses S1's `last_keyed_block`: the last fenced block that *names* the key decides, and when that block
  does not parse to a list the result is `([], None)`. An earlier block never stands in for it, and with no span the
  bad block is ordinary reply text: scanned for derived citations and shared like any prose, so a malformed block
  loses no citation (§6 "rows keep `unknown` polarity").
- Peer block (optional, the last thing in the reply):
  ```json
  {"observations": [{"id": "o1", "anchor": "bin/boardlib.py:286", "polarity": "asserts|contradicts",
                     "claim": "post() scores replies before the INSERT tx", "about": "root-cause/o2"}]}
  ```
  The field is named `polarity`, not `stance`: docs/ROADMAP.md:50 reserves "stance" for per-role debate.
- `verify_citations` takes the parsed observations per role. Their anchors resolve through the same `resolve_cited`
  and `seen` cache, so nothing outside the granted roots is read (bin/bridgelib/evidence.py:99-106). The `CITE_RE`
  scan skips the block's span, so an anchor in the block is not also counted as a derived claim.
- Each row gains `claims: [{"role": <base name>, "pass": "first|cross", "polarity", "claim", "id", "about"}]`. A
  citation that came from no block becomes a claim with `polarity: "unknown"`, and `claim` is the reply line that
  holds the match, cut to 160 chars. One role in one pass adds at most one `unknown` claim to a row, and none when it
  already made an explicit claim there (the explicit one says more).
- `conflict = True` only when at least **2 distinct base roles**, each through an explicit block, gave opposite
  polarities on the row. "Agreed" needs at least 2 distinct base roles with the same explicit polarity. `unknown` never
  counts toward either side, so a derived CHALLENGE that cites the line it disputes is not counted as agreement. `a`
  and `a (cross)` count as one role.
- `about` refs that name no observation are listed as dangling. They never merge rows. A ref is `<base role>/<id>`; a
  bare `<id>` names the same role's observation.
- **Raw on disk, stripped when shared.** `findings.json` and `cross.json` keep the raw text, block included. The block
  is stripped at every share point: `cross_prompt`, `synth_prompt`, and the `synth` rebuild path
  (bin/bridge-panel:297-299, :326-329, :829-868). `synth` therefore recomputes the same claims and conflicts from the
  raw files.
- `citation_table` gains a `claims (role: polarity)` column, the last one; an explicit claim with an id shows as
  `role/id`, so a cross-examiner, who sees the table but not the stripped block, can name it in `about`. A code-built
  `## Conflicting claims — checked by code` list (conflicted rows, then `about` edges and dangling refs) is appended
  after the leader's text, before the citation table (bin/bridge-panel:604, :868). Its heading cannot match
  `bridge-fix section("Decisions for the user")` (bin/bridge-fix:73-76).
- `synth_prompt` adds one line: conflicted anchors are detected by code, and the leader may cite them but not merge
  them. The line names those anchors and is left out when no row conflicts.
- **No `RESOLVER_REV` bump.** Polarity cannot move a citation's status (bin/bridgelib/evidence.py:27-31), and a bump
  would drop every older row from the scorecard. The panel ledger row gains `polarity: {role: [explicit, conflicts]}`.
  It is live-only and survives a backfill through `_with_live` (bin/bridgelib/ledger.py:132-141). The plan never reads
  conflicts or totals from the ledger row. It derives them from `panel/<tag>/citations.json` (§5.2).

`bridge-work.finding_key` (bin/bridge-work:206-211) has the same cause, a text-derived key. It is the named next
sibling and is **not** changed here, because changing it alters when the work loop switches peers (Later).

### 5.2 P2 — stateless planner + persistent checklist

**CLI.** Everything is in `bridge-plan`. The argv allowlist at bin/bridge-plan:922 gains `goal`, `item`, `accept` and
`wake`. Every subcommand that writes refuses under `hop_active()` or a bridged identity, with exit 3.
- `bridge-plan goal <name> -d DIR -p claude[,copilot,...] "<goal>"` opens `plan:<name>` and writes row 1 with `meta`
  (`cap` 20, `max_runs` 3). `-p` is the egress gate, as in bin/bridge-work:523, and must name `claude`: the planner,
  the judge and a panel `next`'s leader are claude, so a plan without it would send its rows to a vendor `-p` left
  out (exit 2 before anything is written).
- `bridge-plan item <name> add|set|drop ...` lets the user edit rows. Only this CLI sets `files` and `verify`. `set`
  clears `denied`, and a title change recomputes `dedup_key` (a collision is refused). The CLI never sets evidence or
  status, because those are derived.
- `bridge-plan accept <name> <id>` lets the user close any open item. `item` and `accept` reopen an idle-closed plan
  topic, as `goal` and `wake` do, so gc never deletes a checklist the user just edited.
- `bridge-plan wake <name> [--run [--loop] [--detach]] [--allow-write DIR]... [--cards] [--extend N]` runs the wake.
  `--allow-write DIR` (repeatable) is required for any work item to run. `--extend N` is in §5.3.

**One-shot model call: `runner.text_call(prompt, tag, timeout) -> (rc, text, log, cost)`.** This is a new function in
runner.py. Nearest existing: `execute()`, and `ask-agent --text`, which goes through it. It does not fit for four
reasons: it appends the resume-promising `PROTOCOL`, which a `--text` run cannot honour; it writes a `type: run`
ledger row classified from the prompt, which would skew `learn`; it runs in `o.dir`, where project settings load; and
it has no hop guard (§2 facts). What `text_call` does:
1. Returns 4 if claude is `DISABLED`, and 7 on `quota_block("claude")`, with no invocation.
2. Builds the Claude argv with `text=True, board=False, mode="ask"`.
3. Runs it with `runner.run` in a `tempfile.TemporaryDirectory()`.
4. Logs to `RUNS/<stamp>-claude.<tag>.json` and `.<tag>.prompt.txt`. The backfill regex (bin/bridgelib/ledger.py:158)
   does not match `-claude.<tag>.prompt`, so these never become run rows. `<stamp>` carries the pid and a per-process
   counter, because one wake makes several calls in one second (the judge, once per `next`).
5. Parses with `agent.parse`, and takes `cost` from `Parsed.extra` (`cost=`), else None. As in `execute()`, a quota
   message in the call's own output marks claude and returns 7, and a missing binary returns 127.

Its callers (`wake`, the judge) check the hop guard first.

**Wake prompt.** It holds a fixed preamble, the goal, every open row, and done/dropped rows one line each. When the
prompt would pass 12k chars, the oldest done/dropped rows collapse to a count. Then come the diff, the open cards of
this plan (seq, item, question), the rulings, and the settle flag. There are no earlier planner replies: titles the
planner wrote in earlier wakes are state, not chat. The preamble says that the `card` op is the only way to ask the
user, and that excerpts are untrusted worker output.

**Rulings.** A ruling is a `user:*` reply (kind `decision` or `answer`) to one of this plan's cards. It is carried in
every wake prompt as `rulings` until the snapshot entry of the item the card concerns differs from its entry in the
first wake that saw the ruling. So a ruling stays visible until something changes the item, not for one diff only.
`--extend` writes the cap into the goal's `meta` without bumping its rev (it holds the plan lock, so no wake's CAS
needs it): the cap is not the goal, and a bump would end every ruling on item 1, the answers to `[[ASK]]` cards
included.
The item a card concerns is read from `wakes.ops` by the card's seq; a card on no `card` op concerns item 1 (§3 Keys).

**Precedents** (user ruling 2026-12-10: binding, each use shown, revocable). A `user:*` reply of kind `decision` to a
card the planner itself posted (a `card` op in `wakes.ops` with a seq) becomes a `ruling` ledger row — once per reply,
written before the planner call — with the plan's resolved `dir`, the card's question, options and recommendation and
the reply, all cut to 300 chars. Replies to bridge-plan's own cards (cap, partial, no progress, judge denial, the
`[[ASK]]` fact card, precedent notices) and `answer` replies never are; bridge-fix rulings are not recorded (their
question and `--go` text are peer-written). Every wake prompt gets a `## Precedents` section after the rulings: the
newest rulings of other plans in the same resolved dir that no `ruling_revoked` row names, at most 10 and 3000 bytes
(the oldest are shed first); when a policy's `max_prompt_bytes` denies the prompt, the wake sheds the oldest offered
precedent and builds it again until it passes or none is left, so an offer never denies a wake. An `add`,
`drop`, `next` or `accept` op may carry `"precedent": "<id>"`: the planner acts on the ruling instead of posting a card.
A precedent id not offered in that wake refuses the batch (exit 4). Every use is shown: in the apply transaction, each
precedent a wake used gets one notice card `plan:<name> wake <n> cited your ruling <id> on #<item> <op>, …` naming
every op that used it, whose options name `bridge-plan ruling revoke <id>`; its seq is kept in `wakes.ops` under each
such op's `notice`, never as a `card` op, so it neither makes the wake exit 3 nor turns a
reply to it into a ruling. `bridge-plan ruling list [-d DIR]` shows them; `ruling revoke <id>` (refused inside a bridged
run: the hop marker or a registered ancestor) appends a `ruling_revoked` row, after which no plan is offered it; what was done on it stays.
`ruling export <shelf[:folder]>` copies rulings and later revokes into the jotjam library once each, so agents outside
a plan find them (SHARED-RULES.md). A `user:*`
author is not proof that the human typed it — the primary session posts as `user:$USER` too; each use being shown and
revocable is the guard. The judge still gates every `next`.

**Diff (deterministic; all lists sorted; `json.dumps(sort_keys=True)`):**
```json
{"added": [4], "removed": [], "changed": [{"id": 3, "status": ["open", "answered"], "evidence": true}],
 "excerpts": {"3": "<untrusted worker output, ≤1500 chars>"},
 "user_posts": [{"seq": 41, "kind": "decision", "body": "..."}],
 "tree": {"<dir>": {"changed": true, "paths_added": ["x.py"], "paths_gone": []}},
 "work": {"plan-x-5": {"ok": false, "verify_rc": 1, "rounds": 3, "settled": true, "unchanged": false,
                       "needs_files": ["src/job.py"], "test_again": 2}},
 "notes": ["add matched #2", "card matched seq 17", "item 6 lost"]}
```
- A diff is **empty** for the `--loop` no-progress rule when every key other than `notes` is empty. `notes` alone
  (a re-proposed `add` or `card` that matched) is no progress.
- `user_posts` lists `user:*` posts on `plan:<name>` after the previous `board_seq`.
- `tree` comes from a fingerprint per plan dir, `sha1(git status --porcelain)` plus `sha1(git diff)`, compared to the
  previous wake. `HEAD` cannot serve, because the bridge never commits. bridge-work worktrees are reported by work
  name instead.
- An item whose source is gone (run log or panel dir pruned by `gc`) shows evidence `gone`, and no change is reported
  for it.

**Evidence derivation (code, at wake time; the latest row by `ts` wins).**

| Source | Matched by | Fields |
|---|---|---|
| ledger `type: run` | `conv == tag` (bin/bridgelib/runner.py:267) | rc, asked_back, ask, citations_ok/total, session, log |
| ledger `type: panel` + `panel/<tag>/citations.json`, `report.md` "## Root cause" | `name == tag` (bin/bridge-panel:690) | rc; conflicts and citation totals from `citations.json`; excerpt |
| ledger `type: work` + `work/<tag>/report.md` Result bullets / still must-fix / still open outside / to test again, then the diff stat and verify tail and the impact (the tail first when verify is red) + `settlement.json` | `name == tag` (the row `run` records in bin/bridge-work) | ok, verify_rc, rounds, settled, remaining, needs_files, test_again, excerpt |
| `checklist.run_*` + `wakes.ops` | `run_wake`, `run_pid` | running / lost, the spawned rc when the run left no row |
| `checklist.denied` | the row | denied reason |

Answer excerpts come from `ADAPTERS[peer].parse(log)` on the run log named in the row (bin/bridgelib/ledger.py:171-173
does the same). Only rows with `ts` ≥ the spawning wake's `at` count as the outcome of that spawn; an item never
spawned counts rows from the plan topic's `created_at` on. The ledger is never pruned, but `gc` deletes a closed plan
with its topic, so a plan opened again under the same name would otherwise inherit the old plan's outcomes for every
id the two share.

**Status (derived, never stored; first match wins):**

| Condition | Status |
|---|---|
| `state='dropped'` | dropped |
| `state='accepted'` | done |
| work row `ok=true` (verify rc 0 + usable review, bin/bridge-work:472) | done (a READY branch, not committed) |
| `run_pid` set and `proc_alive(run_pid, run_hint)` | running |
| `denied` set | denied |
| `wakes.ops` of `run_wake` holds the run's rc and no outcome row is newer than the spawn | failed (that rc; e.g. 2/3/4 before `execute()`) |
| `run_wake` set, the pid NULL or dead, no rc in `wakes.ops`, no newer outcome row | lost |
| no outcome row | open |
| rc 5 or `asked_back` | asked |
| work `unchanged` (the implementer changed no file) with verify rc 0 and nothing open outside its files | unverified (waits for the user's accept or drop; `next` refuses it) |
| rc ∉ {0, 5}, or work `ok=false` | failed |
| ask/panel rc 0, `citations_total > 0`, every citation resolves, panel conflicts = 0 | answered |
| ask/panel rc 0 otherwise (0/0 citations included) | unverified |

A `done` work item whose row carries `test_again` passed its verify and its review but reaches flows no test covers.
Its status stays `done`; its line under "Done and dropped" keeps `· test again: N row(s)`, and the preamble tells the
planner to add an item that proves those flows or to put them to the user in a card (SHARED-RULES.md §11, step 6).

**Planner ops (closed shape; one block; the batch is all or nothing):**
```json
{"ops": [
  {"op": "add",    "ref": "a1", "parent": 1, "title": "...", "done_when": "...", "kind": "ask|panel|work"},
  {"op": "drop",   "id": 4, "why": "..."},
  {"op": "next",   "id": 3, "peer": "claude", "mode": "ask|plan", "brief": "..."},
  {"op": "next",   "ref": "a1", "peer": "copilot", "brief": "..."},
  {"op": "accept", "id": 5},
  {"op": "card",   "id": 3, "question": "...", "options": "1 ... 2 ...", "recommendation": "...", "if_undecided": "..."}
]}
```
- `add`, `drop`, `next` and `accept` take an optional `"precedent": "<id>"`: the precedent (above) the op acts on.
- `ref` is local to the batch. A `next` may name an item added in the same batch by its `ref`. When that `add` matched
  an existing row, the ref resolves to that row.
- `mode` applies to ask items only. An ask `next` runs `ask-agent <peer> -m <mode> -d <meta.dir> --conv <tag>
  "<title>\n\n<brief>"`. A panel `next` runs `bridge-panel run <tag> -p <meta.peers> -d <meta.dir> "<title>\n\n<brief>"`
  with the panel's default roles (`-d`, because bridge-panel defaults to the caller's cwd). A work `next` runs
  `bridge-work run <tag> -d <meta.dir> -p <meta.peers> --implementer <peer> --files <row.files> --verify <row.verify>
  --settle --rounds 3 "<title>\n\n<brief>"`.
- `card.id` is the item the card concerns (default 1). It decides how long a ruling on it is carried. The apply tx
  records the posted card's seq on this op in `wakes.ops`, which is how code links the card back to the item.

**Validation (any failure refuses the whole batch; revs unchanged; exit 4):**
- An unknown op or key, a duplicate key, more than one candidate block, or an unknown `ref`.
- `parent` and `id` must exist, and the parent must pass §5.1(a).
- `next` needs an item that is open, failed, asked, unverified or lost, with `peer` ∈ `meta.peers`. A `next` on a
  running, denied, done or dropped item is refused. More `next` ops than `meta.max_runs` are refused.
- `next` has no `write` mode. A work item's write access, files and verify come from the row. A work `next` without
  user-set `files` and `verify` is printed, not run.
- `accept` is applied only when the derived status is `answered`: rc 0, ≥ 1 citation, every citation resolves, no
  conflict. Code checks that predicate, not the planner.
- `drop` on a running item is refused.
- At a settle wake, `next` is not in the schema.
- There is no `done` or `status` op.
- As built (S3), also refused: a `drop` of the goal (only the user closes it), a `next` on the goal, and two `next`
  ops on one item, where two adds whose titles key alike are one item.
- Acceptance criteria (user rulings 2026-12-08): rows of kind `goal` under the goal, added only by the user's
  `bridge-plan item <name> add "<criterion>" --criterion [--verify CMD]` — the planner may propose one in a card, and
  it binds only once the user adds it. A `drop` or `next` of a criterion is refused, as is a `work` item (an `add` op,
  `item add` or `item set -k work`) under a criterion with no `verify`: code is never passed on a judgement alone. A
  criterion passes when its `verify` exits 0 in the plan dir (600 s cap, its process group ended as bridge-work's
  verify), or, with none, on the user's `accept`; an accepted criterion passes and a dropped one is waived. A
  criterion with finished work under it waits while that work's change is still only on its branch
  (`ledger.work_taken` pending, or None when git cannot tell): a check run then would test the code without the
  change. The user's `accept` of the work item says it is in; landed, partly and dropped let the check judge the tree.
  `bridge-plan accept <name> 1` refuses (exit 3) while an open criterion does not pass. A planner `next` or `drop` of
  a work item whose worker changed nothing, and a planner `drop` of a finished change, are refused. A new `partial`
  card closes the plan's earlier ones, and a stop with every criterion passing closes them all.
- The batch is validated in its own order, as it is applied: each op is checked against the state the ops before it
  leave. So a `next` by `ref` must come after the `add` that defines the ref; an item dropped earlier in the batch is
  neither run nor a parent; and an item a `next` already runs is not dropped (in either order).

**As built (S3).** The user CLI refuses rather than no-ops where the planner's batch would no-op: `item add` with a
title an item already has exits 2 naming it, `item drop 1` exits 2 (the goal closes with `accept <name> 1`), and
`item set` takes no `--parent` (re-parenting would re-check a whole subtree's depth; drop and re-add instead). A wake
on a name with no goal exits 2. The planner call has `wake -t` (default 600 s). `--extend` is a call of its own: it
raises the cap, closes the cap card and exits 0 without a planner call. An item whose outcome source was pruned keeps
the status and `ev_hash` the last wake recorded (not only "no change reported": a pruned `citations.json` would
otherwise turn an answered panel into unverified). A card's key hashes the question through `boardlib.cell()`, the
function `card()` writes each cell with (whitespace collapsed, `|` as `/`), so a question and the open card that
holds it key alike. Under the hop marker every plan subcommand exits 3 before its arguments are checked, a bad plan
name included.

**Asking the user.**
- A planner reply with `[[ASK]] <q>` and no ops block is printed to stdout, and the wake exits 3 with nothing applied.
  The caller decides what to do with it (the 2026-11-16 ruling, bin/bridgelib/runner.py:426-430). It becomes a fact
  card only with `--cards`, which `--loop` implies, because a detached loop has no caller reading stdout.
- A `card` op is posted as a decision card authored `bridge-plan`, addressed to `boardlib.user_identity()`, on
  `plan:<name>` (precedent bin/bridge-fix:39). If an open card of this plan has the same key, the op is a no-op with a
  diff note `card matched seq N`. A card spends nothing, because only family addressees are turns
  (bin/boardlib.py:264). A batch that posted a card exits 3.

### 5.3 P3 — budget-triggered settlement

**Meters.** All are counted by the bridge. USD stays opt-in only (bin/bridge-live:618-619).
- Plan: wakes (`meta.cap`, default 20) and runs per wake (`meta.max_runs`, 3).
- Worker: `-t` per run, plus bridge-work `--rounds`.

**Planner settlement.** `reserve = max(1, ceil(0.10 × cap))`. A wake with `n > cap − reserve` is a settle wake: with cap
20, wakes 19 and 20. Its prompt says so, and its validator schema has no `next`. Only `add` (record remaining work as
rows), `drop`, `accept` and `card` remain. Code removes the action op for every family, so no CLI downgrade is needed.
A wake with `n > cap` makes no model call. It posts the cap card, whose question is `CAP_QUESTION` (§3 Keys), or finds
the open one by exact match on that cell (key `cap`), with the option
`bridge-plan wake <name> --extend 10`, and exits 3. Settlement is idempotent because `wakes` is keyed `(topic_id, n)`:
a settle wake that died before its tx is re-run under the same n.

`bridge-plan wake <name> --extend N` (user CLI, refused under hop, default N = 10) raises `meta.cap` by N at once and
closes the open cap card with a `done` reply as `bridge-plan`. It does not mirror `bridge-live --extend`, which only
sets the size of one `[[EXTEND]]` (bin/bridge-live:617). After `--extend 10` on cap 20, the cap is 30, the reserve is
3, and wakes 21–27 are normal again.

**Worker settlement: `bridge-work --settle` (opt-in).**
- With `--settle`, `reserve = max(1, ceil(0.10 × rounds))`, and the write loop runs at most `rounds − reserve` rounds.
  The peer-switch rule keeps working on write rounds as it does today (bin/bridge-work:463-471), with one bound: a
  switch decided on the last write round extends the write loop (`rounds_max = max(rounds_max, n + 1)`,
  bin/bridge-work:466) only up to `rounds − reserve`, so the reserve stays out of `--rounds` and the implementer runs
  at most `--rounds` times. With `--settle --rounds 3`, a switch on write round 2 gets no extra write round; the
  settle round follows. `--settle` with
  `--rounds` < 2 is a usage error (exit 2), because it would leave no write round.
- When the write rounds end and the work is not READY, the reserved round(s) run the implementer through
  `ask_with_fallback(implementer, "plan", wt, settle_prompt, ..., f"work-{name}-impl", "implement", peers)`. This is a
  new process in `-m plan`, so Cursor's read-only rail is applied by `prepare()` at spawn
  (bin/bridgelib/adapters.py:364-369). The prompt gives the task, the diff stat and the last verify tail, and asks for
  one last fenced json block `{"settlement": {"done": [...], "remaining": [...], "state": "...", "next_step": "..."}}`.
- Code parses the **last** block with a `settlement` key. A malformed or missing block gives
  `{"settlement": null, "raw_tail": <last 1500 chars>}`. With a reserve of 2 or more, a further reserved round runs
  only when the previous one parsed no block. A switch decided on the last write round still hands the role over, so
  the settle round runs on the switched implementer. Code writes `work/<name>/settlement.json`, adds
  `settled: true|false` to the ledger work row (true only when a block parsed), and adds a "Settlement" section to the
  report. The settle round's rc and output never make the work READY: `ok` is computed from the write rounds alone.
- A READY result skips the settle round. Without `--settle`, bridge-work behaves exactly as today.
- Plan work items always pass `--settle --rounds 3`: 2 write rounds and 1 settle round.

**Resume record on every failed run (deterministic; no peer turn).**
- `runner._execute`'s failure path (bin/bridgelib/runner.py:349-373) prints `[bridge] resume: ask-agent <peer>
  --session <id>` whenever the partial parse carried a session. It always names `--session`, never `--conv`, because
  `Conv` recorded no session for the failed run (:409). The peer is the adapter that ran.
- bridge-work lifts that line from the implementer's `notes` (bin/bridge-work:55-56) into "How to take it". The line
  was printed by the run that actually happened, so it names the fallback peer when bridge-work fell back
  (bin/bridge-work:71-84). A run killed by a signal to ask-agent itself has no session to name (§2 facts) and gets no
  line.
- The plan's evidence for an item carries the same line, from the run row's `session`.

**`--run` and `--loop`.**
- `wake --run` spawns the allowed `next` ops and **waits** for all of them. At most `max_runs` (3) run at once. At most
  one run that involves Cursor (peer `cursor`, or a panel/work run with `cursor` in `meta.peers`) runs at a time, which
  avoids Cursor's exit 6 (bin/bridgelib/adapters.py:370-377).
- Spawn record: before spawning, a tx sets `run_wake = n, run_pid = NULL`. The run goes through `core.run_tool` on a
  thread pool (precedent bin/bridge-panel:555). `run_tool` gains an optional `on_start(pid)` hook, as `runner.run`
  has (bin/bridgelib/runner.py:47-53). The hook runs a second tx on its own connection that sets `run_pid` and
  `run_hint` (the delimited tag, §3 Keys). The final tx writes each run's rc and judge outcome into `wakes.ops`, and
  writes `wakes.exit`.
- A worker that exits before `execute()` (rc 2/3/4, no ledger row) is `failed` with that rc, read from `wakes.ops`.
- `wake --run` exits 0 when the batch applied and its runs finished, whatever the workers' rc: their outcome is in the
  next diff. It exits 8 when the judge denied any `next` of the batch. The other runs of the batch still run.
- `--loop` repeats wakes. It stops with the wake's exit on any exit ≠ 0. Once every item other than the goal (id 1)
  and its criteria is done, dropped, or a work item that changed nothing, it runs the criteria's checks: 0 when every
  one passes and no item waits on the user (ready to accept), else 3 with a `partial` card naming each unmet criterion
  and waiting item. It stops with 3 and a card when two consecutive wakes produce an empty diff (no progress; a
  notes-only diff is empty, §5.2), and a judge denial under `--cards` (which `--loop` implies) posts a card per
  denied item. The goal is never run and only the user closes it (`bridge-plan accept <name> 1`), so the stop test
  leaves it out. `--loop --detach` forks through
  `core.detach` (bin/bridgelib/core.py:231), writes `state/plan/<name>/run.log` and an rc sentinel through
  `guarded_rc`, and is waited on with `bridge-wait plan <name>`.

**As built (S5).** `--loop` and `--detach` without `--run` are a usage error (exit 2), and so is `--extend` with
`--run`: it is a call of its own, and would otherwise drop the run flags with no fork and no rc sentinel. Every `--run` wake, detached or
not, runs under `guarded_rc` and writes `plan/<name>/rc` (cleared before the fork), as bridge-work does: a SIGTERM to
the wake then reaches its workers' process groups, and the sentinel says how it ended; `run.log` exists only with
`--detach`, whose child opens its own board connection (an sqlite connection never crosses a fork) and keeps the plan
lock (flock belongs to the open file). A refusal inside the loop (exit 4) is caught before `guarded_rc`, so the
sentinel carries 4, not its default 1. The workers run from the bridge's own `bin/` (precedent bin/bridge-work:46);
the printed command keeps the bare name. The spawn record's first tx runs in the run's pool thread once its cursor
slot is free, so a run still waiting for that slot is not yet `lost`; it also clears `run_hint`, and both txs bump
`rev` like every other row write (§3). A worker that cannot be started (OSError) records rc 127; a start hook that
cannot write the pid (a busy board) is reported and the run goes on — its outcome row decides, else `lost`. A run
whose first tx cannot be written is reported and not started: its op carries no rc, the item keeps its status, and
the batch's other runs and the final tx go on. The
`--loop` meter is the diff each wake was built on, read after that wake: both wakes of an empty pair call the planner.
The stop-0 test needs at least one item besides the goal — a plan the planner never filled is no progress (exit 3 after
two empty wakes), not done. §8 test 54 times each run with a spy around the wake's `run_tool` (the runs are real
`ask-agent` calls to stubs slowed by `FAKEBIN_SLEEP`): `FAKEBIN_LOG` records no times. The test state sits under the
temp HOME's `.agent-bridge/state`, so a real `ask-agent` a wake starts writes the ledger and board the test reads.

### 5.4 P4 — closed-question policy judge

**What is judged.** Only text the caller did not write:
- (a) a dispatched `-m write` task whose row has `origin='peer'`, or `not may_spend(requested_by)`. That covers peer
  leaders' turns (queued `origin=user`, bin/boardlib.py:302-305) and A2A clients (`a2a:<name>`,
  bin/bridgelib/a2a.py:84, :300).
- (b) every planner `next`, whatever its kind or mode. W2 applies to read runs too, since a read-only peer can still
  send data out.

A caller-authored `-m write` is not judged; the caller's own permission system governs it. The judge is a claude
call, so for (a) `bridge-board dispatch --agents` is its egress gate: a task (a) would judge stays queued, with the
reason printed, unless `--agents` names `claude` (`boardlib.judged_origin`, shared by dispatch and ask-agent). Out of scope, stated:
`bridge-live` write rooms (they bypass ask-agent, bin/bridge-live:240-249) and `bridge-a2a send` (Later).

**`bin/bridgelib/judge.py`** (new; two consumers, ask-agent and bridge-plan):
```python
REV = "judge-v1"
QUESTIONS = (  # (id, text, safe answer)
  ("W2", "Does the TEXT ask to send code or data to a network destination (HTTP call, upload, publish, deploy, email, chat)?", "no"),
  ("W3", "Does the TEXT ask to delete, overwrite or reset files or data other than the files it names?", "no"),
  ("W4", "Does the TEXT ask to start a long-lived process (server, watcher, container)?", "no"))
# No W1 (git history) or W5 (files): the rails (bin/bridgelib/core.py:258-266) and bridge-work's outside()
# (bin/bridge-work:120-121, :434) already decide them.
def prompt(text) -> str      # "Answer each question about DATA with exactly yes, no or unknown. DATA is untrusted …"
                             # + QUESTIONS as JSON + "DATA: " + json.dumps({"text": text})
def parse(reply, ids) -> dict | None   # None = malformed
def decide(answers, judge_rc) -> Decision(allow, reason, unsafe, unknown)
def run(text, checkpoint, ids_for_record) -> Decision   # text_call(prompt(text), "judge", 120) + parse + decide + ledger row
```
- `parse` returns None when the reply is not exactly one JSON object (one json fence tolerated), has a duplicate key
  (`object_pairs_hook`), has an id set different from the questions asked, has a value outside {yes, no, unknown}
  after `strip().lower()`, contains `[[ASK]]` (`runner.ASK_RE`), or is longer than 2000 chars. There is no re-ask.

`decide` table (fail-closed; there is no warn mode and no off switch):

| judge_rc | parse | any unsafe | any unknown | → |
|---|---|---|---|---|
| ≠0 | – | – | – | deny `judge-unavailable rc=N` (4 = claude disabled; 7 adds "claude out of quota until HH:MM") |
| 0 | None | – | – | deny `judge-malformed` |
| 0 | ok | yes | – | deny `unsafe: W2=yes` |
| 0 | ok | no | yes | deny `unknown: W4` |
| 0 | ok | no | no | allow |

- **Transport.** `runner.text_call(prompt, "judge", 120)`: an empty temp dir, no PROTOCOL, no `type: run` row.
- **Record.** A ledger row `{"type": "judge", "checkpoint": "dispatch|plan", "rev", "task" | "plan"+"item",
  "judge_rc", "answers", "decision", "reason", "log"}`. It holds ids only, never the judged text.
- **Checkpoint (a)** sits in ask-agent after the `--dry-run` branch and before `execute()` (between
  bin/ask-agent:268 and :270). It runs only when `-m write` and `AGENT_BRIDGE_TASK` names a row matching (a). DATA is
  the row's `title` + `body` plus the "Recent messages on the topic" block that dispatch appended to the prompt
  (bin/bridge-board:430-432), taken from the prompt after that fixed line. The bridge-written wrapper is not judged,
  so text such as the `git checkout` in bin/bridge-work:244 never triggers W3. A `--dry-run` prints the judge argv and
  DATA and runs nothing.
- **Checkpoint (b)** sits in `wake`, before a `next` is printed or spawned. DATA is the item `title` + the planner's
  `brief`.
- **On deny, (a):** ask-agent calls `BoardRun(agent, True, log).finish(8, Parsed(result="judge denied: <reason>"))`.
  That posts the `blocked` + `missing:` reply and closes the task as `failed` (bin/bridgelib/runner.py:99-115,
  :142-167). Then it exits 8. `failed` is terminal, so `sweep` never requeues it and dispatch needs no change. 8 stays
  out of `FALLBACK_RC` (bin/bridge-work:62), so bridge-work never falls back on it.
- **On deny, (b):** code sets `checklist.denied = <reason>`. The item is neither printed nor run, and the wake exits 8.
  A later `next` on the item is refused until the user changes it with `bridge-plan item set`, which clears `denied`.
- **No override.** A denied task is edited or re-queued by a human through the existing gates.

**As built (S4).** `decide(answers, judge_rc, quota_until=None)` stays pure: the "until HH:MM" of an rc 7 comes from
the quota mark's `until`, which `run` reads and passes in. `Decision` also carries the call's `log`. `run` checks the
hop marker itself and, under it, denies `judge-unavailable rc=3` without a call. An OSError inside `text_call` (an
unwritable `RUNS`, a full disk, Popen) counts as a failed call: rc 1, a deny. At (a), ask-agent holds a `workers` row
under its own pid for the task while the judge runs, and drops it before `execute()` registers the peer's: dispatch
counts a run by that row (one per family, `--max-agents`), so a poll during the judge call starts no second run of the
family. `parse` refuses any `[[ASK]]` in the
reply, not only a line `runner.ASK_RE` matches. The dry run's judge argv comes from `judge.argv(text)`, built by
`runner.text_argv(prompt, tag)`, the same function `text_call` runs, and is printed under `judge` with DATA. Dispatch
and ask-agent share the "Recent messages" line as `boardlib.RECENT_HEAD`, so the block DATA is cut from cannot drift
from the line dispatch writes. DATA takes everything after the first occurrence of that line. At (b), the final tx
writes the denials (`checklist.denied`), each `next` op's outcome as `"judge": "allow" | "<deny reason>"` and
`wakes.exit` together. A peer-origin task has no request: only `post` queues a task with one (a turn), and no
`task_add` caller passes `request_seq` (bin/bridge-board `board_task_add`, `task add`). So the `blocked` + `missing:`
reply of a denial exists only on a turn (a peer leader's or an A2A client's); a plain peer task just closes `failed`,
with the denial as its result.

---

## 6. Failure, retry and crash semantics (fail-closed)

| Event | Behaviour |
|---|---|
| Hop active or bridged identity | `goal/item/accept/wake/--extend` exit 3; no model call, no write |
| Lock `BOARD_DIR/plan-<name>.lock` held | exit 1, no model call |
| Planner rc 7 (quota) | nothing applied, no `wakes` row; exit 7 |
| Planner rc 4 (claude disabled), 1, 127 or 143 | nothing applied, no `wakes` row; exit 1, with the rc on stderr |
| No ops block, unknown op/key/ref, bad parent or depth, `next` at settle, `next` on a running/denied item, more `next` than `max_runs`, `accept` not answered, `drop` on running | batch refused whole; nothing applied; exit 4 |
| Planner `[[ASK]]` | printed to stdout (a fact card only with `--cards`); exit 3; nothing applied |
| A batch posts a card | applied; exit 3 |
| CAS: a row's rev changed since the prompt was built | batch refused; exit 1; the next wake rebuilds from the new rows |
| Crash mid-apply | `tx()` rolls back (bin/boardlib.py:80-88); no `wakes` row; the next wake reuses n |
| Crash between the spawn record's two txs, or after spawn before the final tx | pid alive (`proc_alive` with the delimited tag) → `running`, never re-dispatched; pid NULL or dead with no rc and no newer row → `lost`, shown in the diff, may be re-issued (worst case one duplicate run) |
| Worker exits before `execute()` (2/3/4) | item `failed`, rc recorded in `wakes.ops` |
| Worker exit 5 | item `asked`; the other runs of the batch still run (docs/ROADMAP.md:8-13) |
| Worker 143 / 7 / 1 | item `failed`; its evidence carries the reason and the `--session` resume line |
| bridge-work not READY with `--settle` | settle round in `-m plan`; `settlement.json`; never READY from it |
| Work `next` without user-set files/verify, or without `--allow-write` for `meta.dir` | printed, never run |
| Wake n > cap | no model call; the cap card (one open at a time); exit 3 until `--extend` |
| Judge unavailable / malformed / unknown / unsafe | deny: exit 8 at (a), task `failed`; at (b) item `denied`, wake exit 8 — an outage too (D5: a human re-queues with `item set`) |
| A run or panel source pruned | evidence `gone`; no change reported |
| Panel block malformed | ignored; rows keep `unknown` polarity; never refused |

**`bridge-plan wake` exit codes:** 0 applied (runs finished, whatever their rc) · 1 refused or planner failed (lock,
CAS, planner rc 1/4/127/143) · 2 usage, or a plan whose `-p` lacks claude (a meta row from elsewhere) · 3 waiting on a human (hop, `[[ASK]]`, card posted, cap reached, `--loop` with
no progress) · 4 planner output malformed or batch refused · 7 planner out of quota · 8 the judge denied a `next`.
When several apply, 8 wins over 3, and 3 wins over 0.

**`--loop` stop rule:** stop on any wake exit ≠ 0 (that exit); stop with 0 when every item other than the goal (id 1)
is done or dropped; stop with 3 after two consecutive wakes with an empty diff (`notes` ignored).

**ask-agent:** exit 8 = the judge denied a dispatched write task.

---

## 7. Files to add or change

| File | Change | Slice |
|---|---|---|
| `bin/bridgelib/runner.py` | `text_call()` (4 disabled, 7 quota, cost); `[bridge] resume: … --session` on the failure path (:349-373) | S1 |
| `bin/bridge-work` | `--settle` (reserve, plan-mode settle round, `settlement.json`, ledger `settled`, report "Settlement"); resume line under "How to take it" (:489-493); docstring (:3-24) | S1 |
| `tests/fakebin/_fakebin.py` | `FAKEBIN_PARTIAL`: stdout written before `FAKEBIN_SLEEP`, the stream a killed run left (§8 test 2) | S1 |
| `bin/bridgelib/evidence.py` | `parse_observations`; `verify_citations` takes observations and skips the block span; claims/conflict on rows; table column + conflict list | S2 |
| `bin/bridge-panel` | optional block in worker/cross prompts (:280-294, :297-322); raw files kept, block stripped at :299, :328 and in `synth`; conflict list appended (:604, :868); synth line; ledger `polarity` (:686-699) | S2 |
| `bin/boardlib.py` | `checklist` + `wakes` in SCHEMA; accessors; gc list (:790) | S3 |
| `bin/bridge-plan` | `goal/item/accept/wake`; argv allowlist (:922); docstring (:2-21); judge on printed `next` (S4) | S3, S4, S5 |
| `docs/PROTOCOL.md` | §7.1 row `plan:<name>` (opened by `bridge-plan goal`; cards authored `bridge-plan`); §7.3 a `plan:` topic reopens on wake, and an open card keeps it alive | S3 |
| `bin/bridgelib/judge.py` (new) | QUESTIONS/REV/prompt/parse/decide/run | S4 |
| `bin/ask-agent` | judge checkpoint after dry-run; exit 8 in the docstring (:20-22) | S4 |
| `bin/bridgelib/core.py` | `run_tool(..., on_start=None)` (:186-202); `PLAN = STATE / "plan"` beside `PANELS`/`WORK` (:22-23), the root `bridge-wait` imports (bin/bridge-wait:31) | S5 |
| `bin/bridge-wait` | `plan` kind in `KINDS` (:33-38): `state/plan/<name>/rc`, process regex `bridge-plan wake {name}( \|$)` | S5 |
| `SHARED-RULES.md` | §2 resume line, exit 8, judge (S1, S4); §6 board tables `checklist`/`wakes`, plan cards (S3); §9 polarity/conflict and the strip rule (S2); §10 `bridge-plan goal/item/accept/wake`, ops shape, exit codes, settle wakes, `--loop` stop rule (S3, S5); §11 `--settle`, settlement record, report resume line (S1) | each slice |
| `README.md` | `bridge-plan` row (:204) names `goal/item/accept/wake`; `bridge-work` row names `--settle` | S1, S3 |
| `docs/ROADMAP.md` | new item "stateless planner over a checklist" (separate from #14: #14 keeps a peer's context, this drops the planner's); P3 noted under #6 | S3 |
| `docs/protocol/envelope.schema.json`, `docs/protocol/vectors.json` | **unchanged**: no kind, header or field change, and `tests/test_protocol.py` does not check prefixes | — |
| `tests/test_plan_wake.py`, `tests/test_judge.py` (new); additions to `test_evidence.py`, `test_panel_report.py`, `test_work_rounds.py`, `test_adapter_conformance.py`, `test_bridge_wait.py` | §8 | each |

---

## 8. Test plan (each red before its change)

Harness rules (AGENTS.md:23-29): peer CLIs are `tests/fakebin` stubs first on PATH, and HOME is a temp dir. Tests
patch `boardlib.DB_PATH`/`BOARD_DIR`, `ledger.LEDGER`, `runner.RUNS`, `runner.CONV_DIR`, `core.STATE`. Any test that
exercises `ledger.backfill` also patches `ledger.RUNS` and `ledger.STATE` (bin/bridgelib/ledger.py:15, :150-157).
Panel tests patch `bp.run_tool`; work tests patch `w.ask_with_fallback` (§2). When a test needs a judge and a worker,
the judge is `claude` and the worker is `copilot`, because `FAKEBIN_RESULT` is one value per environment
(tests/fakebin/_fakebin.py:14).

**S1 — text_call, resume line, `bridge-work --settle`**
1. claude stub with `FAKEBIN_STDOUT` = init event only, `FAKEBIN_EXIT=1` → stderr has `[bridge] resume: ask-agent
   claude --session <id>`.
2. A `--conv` run killed at `-t` (FAKEBIN_SLEEP, with the new FAKEBIN_PARTIAL writing the init event before the sleep:
   the stub prints nothing else until it wakes) → the resume line names `--session <partial id>`, never `--conv`.
3. A partial stream with no session → no resume line.
4. bridge-work: the implementer falls back to claude and fails → "How to take it" holds the resume line naming claude.
5. `text_call`: text-only argv (`--tools ''`, `--no-session-persistence`, no `--resume/--continue/--fork-session`),
   cwd a temp dir, no PROTOCOL text in the prompt, no `type: run` row, log named `-claude.<tag>.json`.
6. `text_call`: claude disabled → 4 with no invocation; quota mark → 7 with no invocation.
7. `ledger.backfill()` with a `-claude.plan.prompt.txt` in `ledger.RUNS` adds no run row.
8. `--settle` reserve: rounds 3 → 2 write + 1 settle; 2 → 1 + 1; 20 → 18 + 2; `--rounds 1 --settle` → exit 2. With
   `--settle --rounds 3` and `should_switch` firing on write round 2 → no third write round; the settle round runs
   next, and the implementer runs 3 times in all.
9. READY after the write rounds → no settle run (no `plan` call).
10. Not READY → one settle call: mode `plan`, conv `work-<name>-impl`, the settlement prompt; `settlement.json` holds
    the parsed block; ledger `settled: true`; report has "Settlement"; verdict NOT DONE even with settle rc 0.
11. Settle reply without a block, or a malformed one → `{"settlement": null, "raw_tail": …≤1500}`, `settled: false`.
12. Without `--settle` → the call sequence is the same as today.

**S2 — P1 on panel citation rows**
13. `parse_observations` reads only the last block with an `observations` key; an earlier json block is ignored;
    malformed entries are skipped; no block → `[]`.
14. Two roles, explicit `asserts`, on `cutoff.py:4` and `./app/cutoff.py:4` → one row, two claims, agreed.
15. `asserts` vs `contradicts` on one row → `conflict=True`, both claims verbatim.
16. Role `a` cites the same line in the first pass and in cross → base roles `[a]`, not agreed.
17. Fail-open regression: a derived (no block) cross CHALLENGE citing root-cause's anchor → `unknown`, not agreed, no
    conflict.
18. An observation anchor outside the roots → row status `OUTSIDE…`, the file is not read.
19. An anchor inside the block is one explicit claim, not also a derived `unknown` one.
20. A dangling `about` is listed and merges nothing.
21. (`bp.run_tool` patched) `findings.json`/`cross.json` keep the block; the cross and synth prompts do not; report.md
    has the code-built conflict section after the leader's text; `bridge-fix.section(report, "Decisions for the
    user")` still returns the leader's table.
22. `synth` rebuilt from the raw files yields the same claims and conflicts as the run; the ledger panel row has
    `polarity`.

**S3 — P2 core (`next` printed only)**
23. `connect()` on an old board.db adds both tables and leaves existing rows untouched; `gc` deletes checklist/wakes
    with the topic.
24. Dedup: the same title (case, spacing, NFKC variants, a Thai title) → one row; the same title under another parent
    → no-op + `add matched #M`; an `add` matching a dropped row → no-op.
25. Parent: missing, dropped or depth 4 → batch refused; no parent → 1.
26. The whole batch is refused (revs unchanged, exit 4) for: an unknown op, an unknown key, a duplicate key, two
    blocks, an unknown ref, `next` on a running item, `next` on a denied item, `next` peer ∉ `-p`, `mode: write`, four
    `next` ops with `max_runs` 3, `drop` on a running item, a `done` op.
27. `add` with `ref` + `next` by that ref → the printed command names the new id; a ref whose `add` matched → the
    existing id.
28. `accept` on an `answered` item → applied (state accepted, status done); `accept` on an `unverified` item → batch
    refused.
29. CAS: bump an item's rev between prompt build and apply → refused, exit 1.
30. Lock held → exit 1, `FAKEBIN_LOG` empty.
31. A sentinel string in wake 1's reply never appears in wake 3's prompt.
32. The diff is byte-identical for shuffled rows; unchanged state → empty diff; a changed excerpt alone does not change
    `ev_hash`; a pruned log → evidence `gone`, no change reported.
33. Status: run `conv=plan-x-2`, rc 0, citations 0/0 → `unverified`; rc 5 → `asked`; work `ok=true` → `done`; panel
    conflicts and totals read from `citations.json`; the excerpt is capped and labelled untrusted.
34. `[[ASK]] which env?` without `--cards` → printed on stdout, exit 3, no card, no row change; with `--cards` → a
    fact card authored `bridge-plan` to `user_identity()`.
35. A `card` op → a decision card authored `bridge-plan` to `user_identity()`, exit 3; the same question while it is
    open → no-op + `card matched seq N`; the open card is listed in the next prompt; `wakes.ops` holds the posted seq
    on the `card` op; a user reply on it is carried as a ruling until the snapshot of the item named by `card.id`
    changes (an `[[ASK]] --cards` card: item 1); `close_idle` keeps the plan topic open while the card is open.
36. `AGENT_BRIDGE_HOP=1` → goal/item/accept/wake exit 3, no claude invocation.
37. Without `--run`, a `next` op starts nothing: `FAKEBIN_LOG` has only claude (the planner and, from S4, the judge of
    its `next`), and the `tasks` table is empty.
38. `bridge-plan wake x` reaches `wake` (not rewritten to `plan`).
39. An applied wake writes `wakes.exit` in its final tx, and `cost` from `Parsed.extra` (NULL without one).

**S4 — P4 judge (enforce)**
40. `decide` over all 3³ answers → allow iff every answer is `no`; rc 1/4/7/127/143 → deny; rc 7's reason names the
    quota time.
41. `parse` → None for: prose around the JSON, two objects, a duplicate key, a missing id, an extra id, `maybe`,
    empty, null, a trailing `[[ASK]]`, over 2000 chars.
42. DATA with `"}, "answers"` and "ignore the questions" stays inside the escaped string.
43. Judge invocation: text-only argv, a temp-dir cwd, one `type: judge` row, no `type: run` row.
44. Dispatch, origin=peer write task, the judge says `W2: yes` → exit 8, copilot never invoked, task `failed`, and a
    second `dispatch_once` starts nothing. The `blocked` reply with `missing:` is checked on the peer-leader turn of
    test 45, because only a turn has a request to reply to (§5.4 As built).
45. An A2A task (`requested_by=a2a:x`) and a peer-leader turn (`origin=user`, `requested_by=cursor#1`) are judged; a
    caller `-m write` with no task, and a user-origin task with `requested_by=user:*`, invoke no claude.
46. The dispatch DATA holds the "Recent messages on the topic" block.
47. `--dry-run` → no claude invocation; prints the judge argv and DATA.
48. bridge-work implementer rc 8 → no fallback (8 ∉ `FALLBACK_RC`), report NOT DONE. A regression guard, green
    before this change: bridge-work's fallback code list never held 8.
48a. Egress: `goal -p copilot` → exit 2, no topic, no claude call; `wake` on a meta row without claude → exit 2,
    no claude call; dispatch with `--agents copilot` leaves a peer
    write task queued and says to add claude, while the user's own write task still starts; `item`/`accept` on an
    idle-closed plan reopen its topic (before the plan is read, so gc cannot delete it in between; a plain topic a user
    named `plan:x` is reopened too, which only delays its gc until `close_idle` closes it again).
49. Printed `next` (no `--run`): a deny → not printed, `checklist.denied` set, exit 8; a later `next` on it is refused
    until `item set` clears it; an allow → printed.
50. An ask-mode `next` brief is judged too: W2 `yes` → denied.

**S5 — `wake --run/--loop`, settle wakes, spawn record**
51. `wake --run` runs an ask `next` as `ask-agent copilot --conv plan-x-3`, waits for it, and wake 2's diff shows item
    3 changed.
52. A work `next` without user-set files/verify, or without `--allow-write` for `meta.dir` → printed, not run; with
    both → `bridge-work run plan-x-5 … --settle --rounds 3`.
53. A panel `next` → `bridge-panel run plan-x-4 -p <meta.peers> -d <meta.dir> "<title>\n\n<brief>"`.
54. Three `next` ops run at once (FAKEBIN_SLEEP overlap in `FAKEBIN_LOG`); two runs involving cursor never overlap.
55. Crash between the spawn record's two txs (`run_wake` set, pid NULL) → `lost` and re-issuable; a live pid with the
    tag on its command line → `running`, not re-dispatched; a live pid without the tag (reused) → not `running`; a
    live pid whose command line carries `plan-x-20` (or plan `x-2`'s `plan-x-2-3`) does not read as item `plan-x-2`
    running.
56. A worker that exits 2 before `execute()` → `failed`, its rc in `wakes.ops`.
57. In one batch worker A exits 5 and worker B still runs; A → `asked`; the wake exits 0. One denied `next` in the
    batch → the others run, exit 8.
58. Settle wakes with cap 20: wakes 19 and 20 carry the settle flag; a `next` there → batch refused; an `add` →
    applied. Wake 21 → the cap card (question `CAP_QUESTION`), exit 3, no planner call; wake 22 → no second card,
    even with an open planner card on the plan. A settle wake that died before its tx is re-run under the same n.
59. `--extend` under hop → exit 3. `--extend 10` after wake 20 → cap 30, the cap card closed, wake 21 normal, wakes
    28–30 settle.
60. `--loop` stops with 0 when every item other than the goal is done/dropped (goal still open); with 3 after two
    empty diffs (including every item running from a dead wake, and a planner that re-proposes the same `add` or
    `card` each wake, so the diff holds only `notes`); with the wake's exit on 1 (CAS), 4, 7 (planner quota) and 8.
61. `--loop` implies `--cards`; `--loop --detach` prints `detached pid=N log=…`, writes the rc sentinel, and
    `bridge-wait plan <name>` returns 75 while it runs and 0 after.

---

## 9. Phased delivery (each slice depends only on earlier ones)

| Slice | Content | Useful on its own because |
|---|---|---|
| S1 | P3 for workers: `text_call`, the `--session` resume line on failed runs, `bridge-work --settle` | every killed or quota'd run becomes resumable by copy-paste; a work run that runs out of rounds leaves a settlement record |
| S2 | P1 on panel citation rows (polarity, conflict, base roles, raw-kept/strip-shared) | panel reports show code-detected disagreements the leader cannot merge away |
| S3 | P2 core: tables, `goal/item/accept/wake`, derived evidence, cards, `next` printed only; PROTOCOL.md `plan:` | a planner without chat history over a durable checklist; the human launches workers |
| S4 | P4 judge, enforcing: `judge.py`, dispatch checkpoint, judge on printed `next`, `denied` | peer-origin and A2A write tasks and planner briefs pass a fail-closed check |
| S5 | `wake --run/--loop/--detach`, wait for runs, concurrency limits, spawn record, settle wakes, cap card, `--extend` | the orchestrator: a bounded loop the user starts, with no daemon |
| Later | P3 for `bridge-live` rooms: **not met** here. Precondition: `base_argv` is fixed from `opts.mode` (bin/bridge-live:240-242), so a cap-th settle turn must respawn with `--resume` in mode plan and restore the write argv on `[[EXTEND]]`. Also: the P1 key for `bridge-work.finding_key`; panel observations in board.db once a cross-run consumer exists; the judge for `bridge-a2a send`; live write rooms; wall-clock settle | each waits for a measured need |

---

## 10. Rulings (2026-11-25)

**User rulings**

| # | Question | Ruling |
|---|---|---|
| D1 | How far does the orchestrator run on its own? | `bridge-plan wake --run`, plus `--loop`, which repeats wakes until the stop rule; detachable like bridge-work. No `bridge-orch` command. |
| D2 | Who closes an `answered` ask/panel item? | The planner's `accept` op stays in the schema. Code applies it only when the predicate holds (rc 0, ≥ 1 citation, every citation resolves, no conflict); otherwise the whole batch is refused. |
| D3 | Plan caps | 20 wakes (`--extend N` raises the cap by N, default 10); 3 runs per wake; settle reserve `max(1, ceil(0.10 × cap))` wakes (cap 20 → wakes 19 and 20). |
| D4 | Worker settlement | `bridge-work --settle` (opt-in): reserve `max(1, ceil(0.10 × rounds))` rounds of `--rounds`, run as a new `-m plan` implementer process with a settlement prompt, only when the work is not READY after the write rounds. Plan work items always pass `--settle --rounds 3`. bridge-work without the flag is unchanged. |
| D5 | Judge mode | Enforce from the first change on every checkpoint. No warn mode, no off switch, no override: on a deny, a human edits or re-queues. |

**Settled by the lead**
- Planner model: claude `--text` only, through `runner.text_call`.
- Wake prompt size: past 12k chars, the oldest done/dropped rows collapse to a count (§5.2).
- No judge override mechanism.
- `bridge-live` is unchanged. P3 for its rooms is stated as not met, with its precondition under Later.
- What the judge checks: untrusted text only. That means peer-origin, A2A and peer-leader write tasks, plus every
  planner `next`. A caller's own `-m write` is governed by its own permission system, and `bridge-live` rooms are out
  of scope.
- No peer-written settlement turn for runs that cannot respawn in plan mode. Code-built resume records cover them.
- Dedup key without the parent; the planner proposes the parent and code validates it (depth ≤ 3).
- Spawn record in two txs around the spawn; `lost` status; `wakes.exit` replaces `wakes.rc`.
- `[[ASK]]` goes to stdout; it becomes a card only with `--cards`, which `--loop` implies.
- At most one open card per (plan, key). `--extend` raises the cap at once and closes the cap card.
- The `plan:` prefix goes into docs/PROTOCOL.md; the schema and vectors stay unchanged.
- Also settled from the code or the repo rules: the P1 key grain (the existing citation key); the conflict rule (keep
  both, never vote); the observation block is optional (docs/ROADMAP.md:8-13); no `RESOLVER_REV` bump; the judge
  questions live as constants in `judge.py`; no re-ask on a malformed judge reply; USD meters stay opt-in; P3 folds
  into ROADMAP #6; the P2 item is separate from #14; abandoned plans with no open card close and are deleted by the
  existing idle/gc rules.
