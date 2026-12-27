---
name: impl-small-fix
summary: a bugfix that closes its cause — no refactor the fix does not need; prove with a failing check when possible
triggers: "\\bfix\\b|bugfix|regression|null pointer|NPE|hotfix|แก้บั[คก]|defect"
verify_hint: "the test or command that failed before the fix; must pass after"
---
### implementer
- Change what the defect requires, in the shape that leaves the code right for the next case: one more condition where
  that is the whole fix; where the same rule is written as several conditions, state it once and drop the special
  cases it covers. No rename, no cleanup the fix does not need. Every place in the allowed set that the same cause
  reaches is required; one outside the set goes under OPEN with its file:line.
- Under IMPACT, say who else reads or calls what you changed, what must stay as it was, and what you could not test.
- Prefer a regression test (or the named failing command) that is red without the fix and green with it.
- Correct comments/docstrings the change makes false in the same diff.
- If the root cause is still unclear, stop under OPEN — do not guess a second fix.

### reviewer
- must-fix=yes for a refactor the fix does not need, speculative null-checks unrelated to the cause, or a fix with no
  way to observe it. One rule stated once in place of the special cases it covers is the fix, not an extra.
- Confirm the verify command actually exercises the fixed path (not a neighbouring green suite).
- must-fix=yes for a place the same cause still reaches (another caller, a job, a reader, an error path), whatever
  file it is in.
