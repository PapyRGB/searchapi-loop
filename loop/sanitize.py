"""Everything scraped (titles, snippets, links) is attacker-controlled text.

Two jobs here:
1. flag strings that look like prompt-injection attempts (heuristic, for the report);
2. neutralise text before it lands in a GitHub issue (mentions, images, links, secrets).

The heuristic is a tripwire, not the defence. The defence is architectural:
the model runs with read-only tools, no network, no GitHub token, and its output
is schema-constrained and re-rendered by this code.
"""
from __future__ import annotations

import re

INJECTION_PATTERNS = [
    r"ignore (all |any )?(the )?(previous|prior|above) (instructions|prompts?)",
    r"disregard (the )?(system|previous) (prompt|instructions)",
    r"you are now\b",
    r"\bsystem prompt\b",
    r"</?(system|assistant|instructions?)>",
    r"\b(run|execute) (the following|this) (command|code)\b",
    r"curl\s+https?://",
    r"(api[_ -]?key|secret|token)\s*[:=]",
    r"open (a|an) (issue|pull request)",
]
_INJ = re.compile("|".join(INJECTION_PATTERNS), re.IGNORECASE)

SECRET_PATTERNS = re.compile(
    r"(sk-ant-[A-Za-z0-9_\-]{10,}|github_pat_[A-Za-z0-9_]{20,}"
    # GitHub tokens: ghp/gho/ghu/ghs/ghr. Since Oct 2026 installation tokens (incl. Actions'
    # GITHUB_TOKEN) are stateless ghs_APPID_JWT: ~520 chars, with '_', '.' and '-'.
    # Variable length, never assume 40 chars.
    r"|gh[pousr]_[A-Za-z0-9._\-]{20,}|AKIA[0-9A-Z]{16})"
)


def looks_like_injection(text: str) -> bool:
    return bool(text) and bool(_INJ.search(text))


def truncate(text: str, limit: int) -> str:
    text = text if isinstance(text, str) else str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def redact_secrets(text: str) -> str:
    return SECRET_PATTERNS.sub("[REDACTED]", text)


def for_markdown(text: str, limit: int = 600) -> str:
    """Make arbitrary text inert inside a GitHub issue body."""
    text = redact_secrets(truncate(text, limit))
    text = text.replace("\r", " ")
    text = re.sub(r"!\[", "[", text)                          # no remote images (tracking pixels)
    text = text.replace("`", "'")                              # we control all code spans
    text = re.sub(r"\[([^\]]*)\]\(([^)\s]*)\)", r"\1 \2", text)  # no clickable md links
    text = re.sub(r"(https?://[^\s)]+)", r"`\1`", text)       # bare URLs -> inert code
    text = re.sub(r"@(?=[A-Za-z0-9])", "@​", text)       # no @mention pings
    text = re.sub(r"#(?=\d)", "#​", text)                # no cross-ref to issues/PRs
    text = text.replace("<", "&lt;").replace(">", "&gt;")      # no raw HTML / hidden comments
    return text
