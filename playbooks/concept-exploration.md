---
name: concept-exploration
summary: explore concepts, mental models, first-principles framing, and architectural trade-offs toward a concrete decision
level: routine
depth: deep
triggers: "\\b(conceptual(?:ly)?|mental models?|first[- ]principles|design paradigms?|architectural trade[- ]?offs?|domain model(?:ing)?|explore (?:ideas|concepts|approaches))\\b|แนวคิด|กรอบแนวคิด|เชิงแนวคิด|วิธีคิด|วางแนวคิด"
form: direct
peers: claude,agy
alt_peers: copilot
mode: plan
allow_fetch: false
not_for: live external fact verification or editing repository files
inputs: clear objective / decision to serve (--goal) · constraints & invariants · candidate concepts (if any)
output: problem framing & assumptions, 2–3 distinct conceptual models with mechanisms/invariants/failure modes, decisive recommendation & boundary conditions
budget: "≈ 1–3 min"
---
Use `claude` or `agy` (`-m plan --depth deep --inquiry concept --goal "<objective>"`, offline by default) to reason
from first principles before touching files. Separate core invariants from accidental complexity, compare 2–3 distinct
conceptual models (`1, 2, 3`), and anchor every trade-off to the stated objective.
