---
name: web-research
summary: research external docs, APIs, specs, standards, or tools on the live web using search and URL fetching
level: routine
depth: deep
triggers: "\\b(research|look up online|web search|latest docs|official docs|protocol specification|external specification|compare tools|release notes|cve|prior art|literature|state of the art)\\b|\\bsearch\\s+(?:the\\s+)?(?:web|online|latest|docs?|api|release)|\\blatest\\s+\\S.*\\b(?:docs?|release|spec(?:ification)?|version)\\b|วิจัย|ค้นคว้า|ค้นเว็บ|ค้นหาข้อมูล|รีเสิร์ช|หาข้อมูลจากเว็บ|สเปคภายนอก|เทียบเครื่องมือ"
form: direct
peers: agy
alt_peers: claude
role: web-researcher
model: gemini-4-neon-high
allow_fetch: true
not_for: local-only code edits or git history forensics without web questions
inputs: objective / decision to serve (--goal) · research question · scope or target version/date · desired output format
output: cited synthesis with source URLs, verified facts vs recommendations, and remaining gaps
budget: "≈ 1–3 min"
---
Use `agy` (`--inquiry web|research --goal "<objective>" --allow-fetch` with role `web-researcher`, model `gemini-4-neon-high`)
for live web search and primary documentation retrieval (`search_web` + `read_url_content`), falling back to `claude`
(`WebSearch` + `WebFetch`) if `agy` is unavailable or out of quota. Never route web research to offline-sandboxed peers (`codex`).
