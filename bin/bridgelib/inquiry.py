"""Goal-driven, intent-aware inquiry classification and brief generation for agent-bridge.

Separates three distinct read-only inquiry intents so peers work with understanding and a clear objective:
  - `web`      (ค้นเว็บ): targeted external factual/doc/legal/vendor lookup with primary URL verification.
  - `concept`  (แนวคิด): offline first-principles framing, mental models, invariants, and trade-offs.
  - `research` (งานวิจัย): sub-question decomposition and multi-angle primary-source/prior-art synthesis.
"""
from __future__ import annotations

import re

INQUIRY_MODES = ("web", "concept", "research")

_LOCAL_CODE_ONLY_RE = re.compile(
    r"(?:^|[\s`'\"(])(?:src|bin|lib|app|tests?|docs?|config|packages?)/[\w./-]+\.(?:py|ts|tsx|js|jsx|java|go|rs|md|ya?ml|json)\b"
    r"|\b[\w.-]+\.(?:py|ts|tsx|js|jsx|java|go|rs|sql|md):\d+(?:-\d+)?\b"
    r"|\bagainst\s+(?:the|our|this)\s+(?:spec(?:ification)?|code(?:base)?|contract|schema)\b"
    r"|\b(?:in|across|within|inside)\s+(?:this|the|our|local)\s+(?:repo(?:sitory)?|codebase|project|checkout|workspace)\b"
    r"|\b(?:fix\s+the\s+bug\s+in|review\s+(?:this|the)\s+(?:diff|mr|pr|commit|patch))\b"
    r"|ใน\s*(?:repo|codebase|โปรเจกต์)\s*นี้",
    re.IGNORECASE,
)

_RESEARCH_RE = re.compile(
    r"\b(?:deep\s+research|prior\s+art|literature(?:\s+review)?|state\s+of\s+the\s+art|"
    r"arxiv|academic\s+papers?|whitepapers?|feasibility|poc\s+feasibility|"
    r"research\s+(?:papers?|approaches|architectures|protocols|standards|how|whether))\b"
    r"|งานวิจัย|วิจัยเชิงลึก|สำรวจงานวิจัย|ค้นคว้า(?:วิจัย|เชิงลึก)|ทฤษฎีรองรับ|ทำ\s*poc\s*ได้ไหม",
    re.IGNORECASE,
)

_RESEARCH_SOFT_RE = re.compile(
    r"\b(?:research|survey|compare\s+.{1,48}\b(?:approaches|architectures|frameworks|tools|protocols|papers?))\b"
    r"|วิจัย|ค้นคว้า|รีเสิร์ช|สรุปงานวิจัย",
    re.IGNORECASE,
)

_WEB_RE = re.compile(
    r"https?://\S+"
    r"|\b(?:web\s+search|search\s+(?:the\s+)?(?:web|online)|look\s+up\s+online|"
    r"official\s+docs?|release\s+notes|changelog|cve-\d{4}-\d+|"
    r"latest\s+(?:version|release|docs?|api|sdk|spec(?:ification)?))\b"
    r"|ค้นเว็บ|หาจากเว็บ|ค้นหาข้อมูล(?:ออนไลน์|จากเว็บ|ล่าสุด)|เช็ก(?:เว็บ|เอกสารทางการ)",
    re.IGNORECASE,
)

_CONCEPT_RE = re.compile(
    r"\b(?:conceptual(?:ly)?|mental\s+models?|first[- ]principles|design\s+paradigms?|"
    r"architectural\s+trade[- ]?offs?|domain\s+model(?:ing)?|"
    r"explore\s+(?:ideas|concepts|approaches)|conceptual\s+trade[- ]?offs?)\b"
    r"|แนวคิด|กรอบแนวคิด|เชิงแนวคิด|วิธีคิด|วางแนวคิด|เปรียบเทียบแนวคิด",
    re.IGNORECASE,
)

_GOAL_HEADER_RE = re.compile(
    r"(?im)^\s*(?:goal|objective|target\s+decision|decision(?:\s+to\s+make)?|deliverable|purpose|"
    r"เป้าหมาย|เป้าประสงค์|โจทย์(?:ที่ต้องตัดสินใจ)?|เพื่อตัดสินใจ)\s*:\s*(.+)$"
)

_GOAL_CLAUSE_RE = re.compile(
    r"\b(?:so\s+that|in\s+order\s+to|to\s+decide\s+whether|decide\s+between|evaluate\s+whether|"
    r"whether\s+(?:we|to)\s+\w+|for\s+(?:designing|choosing|building|migrating))\b"
    r"|เพื่อ(?:ตัดสินใจ|เลือก|ออกแบบ|ประเมิน|วางแผน|แก้ปัญหา)"
    r"|ว่าจะ(?:เลือก|ใช้|ออกแบบ)"
    r"|ควร(?:เลือก|ใช้|ออกแบบ).{1,40}(?:ไหม|หรือไม่|ดี)"
    r"|เทียบ.{1,50}สำหรับ",
    re.IGNORECASE,
)


def classify_inquiry(
    prompt: str,
    *,
    explicit_inquiry: str = "",
    explicit_research: bool = False,
    kind: str = "",
    role: str = "",
) -> str:
    """Classify a prompt into `web`, `concept`, `research`, or `''` (non-inquiry / local code task)."""
    exp = str(explicit_inquiry or "").strip().lower()
    if exp in INQUIRY_MODES:
        return exp
    if explicit_research:
        return "research"
    if kind == "concept-exploration":
        return "concept"

    text = prompt or ""
    has_research = bool(_RESEARCH_RE.search(text))
    has_web = bool(_WEB_RE.search(text))
    has_concept = bool(_CONCEPT_RE.search(text))
    has_soft_research = bool(_RESEARCH_SOFT_RE.search(text))

    # Avoid hijacking local code review / spec checks that merely mention "specification" or "benchmark".
    if (
        _LOCAL_CODE_ONLY_RE.search(text)
        and role != "web-researcher"
        and kind != "web-research"
        and not (has_research or has_web or has_concept)
    ):
        return ""

    if has_research:
        return "research"
    if kind == "web-research" and has_soft_research:
        return "research"
    if has_web:
        return "web"
    if has_concept:
        return "concept"
    if has_soft_research and not _LOCAL_CODE_ONLY_RE.search(text):
        return "research"
    if role == "web-researcher" or kind == "web-research":
        return "web"
    return ""


def extract_goal(prompt: str, explicit_goal: str = "") -> tuple[str, str]:
    """Return `(objective_text, source)` where source is `'flag'`, `'header'`, `'inferred'`, or `''`."""
    exp = str(explicit_goal or "").strip()
    if exp:
        return exp, "flag"

    text = (prompt or "").strip()
    if not text:
        return "", ""

    m_hdr = _GOAL_HEADER_RE.search(text)
    if m_hdr:
        val = m_hdr.group(1).strip()
        if val:
            return val, "header"

    if _GOAL_CLAUSE_RE.search(text):
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), text)
        return first_line[:240], "inferred"

    words = text.split()
    has_question = "?" in text or bool(re.search(r"(?:ไหม|หรือไม่|ดี|อย่างไร|ยังไง)\s*$", text))
    has_multi_sentence = len(re.findall(r"[.!?\n]+", text)) >= 2
    if len(words) >= 18 and (has_question or has_multi_sentence):
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), text)
        return first_line[:240], "inferred"

    return "", ""


def build_inquiry_brief(
    mode: str,
    goal: str,
    goal_source: str,
    *,
    allow_fetch: bool,
    restricted_dir: bool,
) -> str:
    """Build a concise, goal-anchored Inquiry Brief prepended ahead of the user prompt."""
    mode_key = str(mode or "").strip().lower()
    if not mode_key and not goal:
        return ""
    if mode_key not in INQUIRY_MODES:
        mode_key = "concept"

    if goal:
        obj_line = (
            f"Objective ({goal_source}): {goal}\n"
            "Anchor every search, read, and trade-off to this objective — discard tangential background that does not help settle it."
        )
    else:
        obj_line = (
            "Objective missing: The caller named a topic without an explicit decision objective. "
            "First infer the concrete engineering objective from context and open with `Assumed Objective: <1 sentence>`; "
            "if two plausible readings lead to materially different answers or searches, STOP before broad searching "
            "and end with `[[ASK]] <1 sharp question clarifying the goal/use-case>`."
        )

    if mode_key == "web":
        fetch_note = (
            "Web fetch is enabled: craft generic public queries (NEVER leak repo code, internal file paths, or "
            "proprietary project names to search engines) and read primary pages rather than stopping at snippets."
            if allow_fetch
            else (
                "Web fetch is OFF (company-restricted repo requires explicit user approval): do not fabricate URLs; "
                "use only verified local/provided material and list the exact public primary URLs/clauses still needing verification."
                if restricted_dir
                else "Web fetch is OFF: do not fabricate URLs or live claims; report what could not be verified online."
            )
        )
        method = (
            f"Method: Identify the exact external fact, rule, API, or version clause needed for the objective. {fetch_note}\n"
            "Output structure: 1) Direct Answer (to Objective), 2) Verified Primary Sources (exact URL + version/clause/date), "
            "3) Application to Objective, 4) Unverified / Unreachable."
        )
    elif mode_key == "concept":
        method = (
            "Method: Reason from first principles before touching files (read local files only if named or defining "
            "domain constraints — do not fish through unrelated files). Separate core invariants from accidental complexity, "
            "and evaluate 2–3 distinct conceptual models (numbered 1, 2, 3) on mechanism, invariants, failure modes, and cost.\n"
            "Output structure: 1) Core Problem & Hidden Assumptions, 2) Conceptual Models & Trade-offs (1, 2, 3), "
            "3) Recommendation & Boundary Conditions (when this breaks), 4) Open Decisions."
        )
    else:  # research
        fetch_note = (
            "Web fetch is enabled: search multiple angles including counter-evidence, limitations, and failure cases, "
            "and open full primary papers, RFCs, or specs (NEVER leak repo code, internal paths, or confidential project names in queries)."
            if allow_fetch
            else (
                "Web fetch is OFF (company-restricted repo requires explicit user approval): ground analysis in local/provided "
                "evidence and list the exact external papers/RFCs/primary docs still needed for live verification."
                if restricted_dir
                else "Web fetch is OFF: do not fabricate citations; separate known facts from external sources still needing verification."
            )
        )
        method = (
            "Method: Decompose the objective into 2–4 falsifiable sub-questions and evaluation axes BEFORE searching. "
            f"{fetch_note}\n"
            "Output structure: 1) Executive Verdict (against Objective), 2) Research Sub-Questions & Evaluation Axes, "
            "3) Primary Evidence & Comparative Synthesis (URLs/papers/dates + local file:line if hybrid), "
            "4) Trade-offs, Failure Modes & Fit for Objective, 5) Open Gaps / Unproven."
        )

    return f"(Inquiry Brief — mode={mode_key}\n{obj_line}\n{method})\n\n"
