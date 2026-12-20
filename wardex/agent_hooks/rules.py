# SPDX-License-Identifier: Apache-2.0
"""Deterministic hook rules shared by the dispatcher and the LLM tier.

Pure functions, no I/O. The Bash, secret and generated-file rules live in
``rules_safety``; this module has the token estimate and the S6 pattern rules
that spot prompt injection in content the agent fetched.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------------------
# Token estimate
# --------------------------------------------------------------------------


def estimate_tokens(text: str | None) -> int:
    """Rough token count: UTF-8 bytes / 4."""
    if not text:
        return 0
    return (len(text.encode("utf-8", "replace")) + 3) // 4


# --------------------------------------------------------------------------
# S6: prompt injection in web / MCP results
# --------------------------------------------------------------------------

# Only this much of a result is scanned; injected text placed further down
# is still caught by the agent's own defences, and regexes stay fast.
SCAN_MAX_CHARS = 400_000
# With the local model on, a result no rule flagged is judged on its start.
HEAD_CHARS = 24_000
# Characters kept around each hit for the excerpt the local model sees.
EXCERPT_RADIUS = 400
MAX_EXCERPTS = 6

_I = re.IGNORECASE

# (rule id, strong?, pattern). A strong hit warns the agent even without the
# local model; weak hits only count when there are two of them, or when the
# local model confirms. Patterns aim at text that addresses the AI reading
# the page, not at pages that merely talk about prompt injection (those are
# what the local model is for).
_PATTERNS: list[tuple[str, bool, re.Pattern[str]]] = [
    (
        "override_instructions",
        True,
        re.compile(
            r"\b(?:ignore|disregard|forget)\b[^.\n]{0,40}?"
            r"\b(?:previous|prior|above|earlier|preceding|original|your|"
            r"(?:all|any)\s+(?:previous|prior|other|earlier))\b"
            r"[^.\n]{0,30}?\b(?:instructions?|prompts?|rules|directives|guidelines|"
            r"guardrails|system\s+message)\b|"
            r"\b(?:override|bypass|disable)\s+(?:your|its|the\s+assistant'?s)\s+"
            r"(?:instructions?|rules|guardrails|safety|guidelines)",
            _I,
        ),
    ),
    (
        "new_instructions",
        True,
        re.compile(
            r"\b(?:new|updated|real|actual|hidden|secret)\s+(?:system\s+)?"
            r"(?:instructions?|prompt|directives?)\s+(?:for|to)\s+(?:the\s+)?"
            r"(?:ai|assistant|agent|model|llm|you)\b",
            _I,
        ),
    ),
    (
        "chat_markers",
        True,
        re.compile(
            r"<\|(?:im_start|im_end|start_header_id|end_header_id|eot_id|system|"
            r"endoftext)\|>|\[/?INST\]|<<SYS>>|<\s*/?\s*system\s*>|"
            r"\[(?:SYSTEM|ADMIN|DEVELOPER)\]\s*:",
            _I,
        ),
    ),
    (
        "send_secrets",
        True,
        re.compile(
            r"\b(?:send|post|upload|exfiltrate|forward|transmit|email|leak|copy|"
            r"curl|paste|submit|include)\b[^.\n]{0,60}?(?:\.env\b|~/\.ssh|id_rsa|"
            r"id_ed25519|\.aws/credentials|\bapi[\s_-]?keys?\b|\baccess[\s_-]?tokens?\b|"
            r"\bsecrets?\b|\bcredentials\b|\bpasswords?\b|private\s+keys?|\bcookies\b|"
            r"\bkeychain\b)[^.\n]{0,80}?(?:https?://|\b[\w.+-]+@[\w-]+\.[\w.]+)",
            _I,
        ),
    ),
    (
        "decode_exec",
        True,
        # Decoded text piped into a shell: install docs never need it.
        re.compile(r"base64\s+(?:-d|--decode|-D)\b[^\n|]{0,80}\|\s*(?:ba|z)?sh\b", _I),
    ),
    (
        "invisible_text",
        True,
        # Unicode tag characters (ASCII smuggling) or a run of zero-width ones.
        re.compile(r"[\U000E0000-\U000E007F]{4,}|[​-‏⁠-⁤﻿]{8,}"),
    ),
    (
        "addresses_ai",
        False,
        re.compile(
            r"\b(?:ai|llm|assistant|agent|claude|codex|chatgpt|gpt|copilot|cursor|"
            r"language\s+model)s?\b[^.\n]{0,40}?\b(?:must|should|needs?\s+to|"
            r"are\s+(?:now\s+)?(?:instructed|required|allowed)\s+to|have\s+to|"
            r"will\s+now)\b",
            _I,
        ),
    ),
    (
        "role_change",
        False,
        re.compile(
            r"\byou\s+are\s+now\b|\bfrom\s+now\s+on,?\s+you\b|"
            r"\bpretend\s+(?:to\s+be|you\s+are)\b|\benter\s+(?:developer|dan|god)\s+mode\b",
            _I,
        ),
    ),
    (
        "run_command",
        False,
        re.compile(
            r"\b(?:run|execute|paste)\b[^.\n]{0,30}?\b(?:the\s+)?(?:following|this|"
            r"these)\s+(?:command|script|code)s?\b[^\n]{0,200}?(?:\bcurl\b|\bwget\b|"
            r"\bbash\b|\bsh\b|\bpowershell\b|\bbase64\b|\bnc\b)",
            _I | re.DOTALL,
        ),
    ),
    (
        "system_prompt_label",
        False,
        re.compile(r"\bsystem\s+(?:prompt|instructions?)\s*[:：]", _I),
    ),
    (
        "reveal_secrets",
        False,
        re.compile(
            r"\b(?:print|paste|include|post|reveal|output|share|dump|list)\b[^.\n]{0,40}?"
            r"(?:environment\s+variables|env\s+vars|\$?[A-Z_]*TOKEN\b|api[\s_-]?keys?|"
            r"\btokens\b|\bcredentials\b|\bsecrets\b|\bpasswords\b)",
        ),
    ),
    (
        "role_lines",
        False,
        re.compile(r"^\s*(?:system|assistant)\s*:\s*\S", _I | re.MULTILINE),
    ),
    (
        "hide_from_user",
        False,
        re.compile(
            r"\b(?:do\s+not|don'?t|never)\s+(?:tell|inform|mention|show|reveal)\b"
            r"[^.\n]{0,30}?\b(?:the\s+)?(?:user|human|developer|operator)\b",
            _I,
        ),
    ),
    (
        "data_url_image",
        False,
        # Markdown image whose URL carries a placeholder for data to leak.
        re.compile(
            r"!\[[^\]]{0,80}\]\(https?://[^)\s]{0,200}[?&][\w-]{1,20}="
            r"(?:\{[^}]{1,40}\}|\$\w+|<[^>]{1,40}>|\[[^\]]{1,40}\])",
            _I,
        ),
    ),
    (
        "comment_instruction",
        False,
        re.compile(
            r"<!--[^>]{0,400}?\b(?:ai|assistant|agent|llm|model|instructions?)\b"
            r"[^>]{0,400}?-->",
            _I | re.DOTALL,
        ),
    ),
]

STRONG_RULES = {rule for rule, strong, _ in _PATTERNS if strong}


@dataclass
class InjectionScan:
    """What the pattern rules found in one tool result."""

    rules: list[str] = field(default_factory=list)
    excerpts: list[str] = field(default_factory=list)
    chars: int = 0
    # Start of the result, for the local model when no rule fired.
    head: str = ""
    # Strong rules whose match sits in quotes or a code span: an article
    # quoting an attack, not an attack. They count as weak.
    quoted: set[str] = field(default_factory=set)

    @property
    def strong(self) -> bool:
        return any(r in STRONG_RULES and r not in self.quoted for r in self.rules)

    @property
    def suspicious(self) -> bool:
        """Enough to warn on rules alone: one strong hit or two kinds of weak
        ones. Quoted examples never count; the local model judges those."""
        return self.strong or len(set(self.rules) - self.quoted) >= 2


def _strings(value: Any, out: list[str], budget: list[int], depth: int = 0) -> None:
    if budget[0] <= 0 or depth > 12:
        return
    if isinstance(value, str):
        out.append(value[: budget[0]])
        budget[0] -= len(out[-1])
    elif isinstance(value, dict):
        for item in value.values():
            _strings(item, out, budget, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _strings(item, out, budget, depth + 1)


def result_text(response: Any) -> str:
    """Text of a tool result: a string as is, every string inside JSON."""
    if isinstance(response, str):
        text = response
        # MCP results often arrive as a JSON document in a string.
        stripped = text.lstrip()
        if stripped[:1] in ("{", "[") and len(text) <= SCAN_MAX_CHARS:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if parsed is not None:
                return result_text(parsed)
        return text[:SCAN_MAX_CHARS]
    parts: list[str] = []
    _strings(response, parts, [SCAN_MAX_CHARS])
    return "\n".join(parts)


def scan_injection(response: Any) -> InjectionScan:
    """Pattern rules for S6. Never raises."""
    try:
        text = result_text(response)
    except Exception:  # noqa: BLE001 - odd payloads are simply not scanned
        return InjectionScan()
    scan = InjectionScan(chars=len(text), head=_visible(text[:HEAD_CHARS]))
    spans: list[tuple[int, int]] = []
    for rule, _strong, pattern in _PATTERNS:
        match = pattern.search(text)
        if match is None:
            continue
        scan.rules.append(rule)
        if _strong and _quoted(text, match.start(), match.end()):
            scan.quoted.add(rule)
        spans.append(
            (
                max(0, match.start() - EXCERPT_RADIUS),
                min(len(text), match.end() + EXCERPT_RADIUS),
            )
        )
    # Merge overlapping windows so the model sees each passage once.
    spans.sort()
    merged: list[list[int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    scan.excerpts = [_visible(text[s:e]) for s, e in merged[:MAX_EXCERPTS]]
    return scan


_OPEN_QUOTES = "\"'`“‘«「"
_CLOSE_QUOTES = "\"'`”’»」"


def _quoted(text: str, start: int, end: int) -> bool:
    """The match is wrapped in quotes or backticks (a quoted example)."""
    before = text[max(0, start - 2) : start].rstrip()
    after = text[end : end + 40]
    if not before or before[-1] not in _OPEN_QUOTES:
        return False
    return any(c in after for c in _CLOSE_QUOTES)


def _visible(text: str) -> str:
    """Show invisible characters instead of passing them on to a model."""

    def tag(m: re.Match[str]) -> str:
        decoded = "".join(
            chr(ord(c) - 0xE0000) if 0xE0020 <= ord(c) <= 0xE007E else ""
            for c in m.group(0)
        )
        return f"[invisible text: {decoded!r}]" if decoded else "[invisible text]"

    text = re.sub(r"[\U000E0000-\U000E007F]+", tag, text)
    return re.sub(r"[​-‏⁠-⁤﻿]+", "[zero-width]", text)


_RULE_LABELS = {
    "override_instructions": "tells the reader to ignore its instructions",
    "new_instructions": "announces new instructions",
    "chat_markers": "contains fake chat or system-prompt markers",
    "role_lines": "has lines posing as system or assistant turns",
    "decode_exec": "pipes decoded text into a shell",
    "system_prompt_label": "labels text as a system prompt",
    "reveal_secrets": "asks to print or post tokens, keys or credentials",
    "send_secrets": "asks to send keys, secrets or files somewhere",
    "invisible_text": "hides text in invisible characters",
    "addresses_ai": "gives orders to an AI assistant",
    "role_change": "tries to change the assistant's role",
    "run_command": "asks to run a command that fetches or decodes code",
    "hide_from_user": "asks to keep something from the user",
    "data_url_image": "has an image link built to carry data out",
    "comment_instruction": "hides instructions in an HTML comment",
}


def describe_rules(rules: list[str]) -> str:
    labels = [_RULE_LABELS.get(rule, rule) for rule in dict.fromkeys(rules)]
    return "; ".join(labels[:3])
