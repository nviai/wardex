# SPDX-License-Identifier: Apache-2.0
"""Deterministic hook rules. Pure functions: no I/O except ``os.stat`` reads."""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from typing import Any

# --------------------------------------------------------------------------
# Token estimate
# --------------------------------------------------------------------------


def estimate_tokens(text: str | None) -> int:
    """Rough token count: UTF-8 bytes / 4, the estimate RTK and others use."""
    if not text:
        return 0
    return (len(text.encode("utf-8", "replace")) + 3) // 4


# --------------------------------------------------------------------------
# T1: command rewrite
# --------------------------------------------------------------------------

# Anything that makes the command more than one plain argv is left alone:
# pipes, chaining, redirects, substitution, globbing, escapes, newlines.
_UNSAFE_CHARS = set("|;&<>$`(){}\\\n*?[]!~#")
_PYTEST_VERBOSITY = {"-q", "-qq", "--quiet", "-v", "-vv", "-vvv", "--verbose"}
_GIT_QUIET = {"-q", "--quiet", "-v", "--verbose", "--porcelain", "--progress"}
_NPM_INSTALL = {"install", "i", "ci", "add"}


def _pytest_prefix_len(argv: list[str]) -> int:
    """Length of the pytest launcher prefix, or 0 when this isn't pytest."""
    if argv[:1] == ["pytest"]:
        return 1
    if (
        len(argv) >= 3
        and argv[0] in {"python", "python3"}
        and argv[1:3]
        == [
            "-m",
            "pytest",
        ]
    ):
        return 3
    if argv[:3] == ["uv", "run", "pytest"]:
        return 3
    return 0


def rewrite_command(command: str) -> tuple[str, str] | None:
    """Return ``(new_command, rule)`` for a compact equivalent, else None."""
    if not isinstance(command, str):
        return None
    command = command.strip()
    if not command or any(ch in _UNSAFE_CHARS for ch in command):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if not argv or any("=" in arg and not arg.startswith("-") for arg in argv[:1]):
        return None  # leading VAR=value assignments

    new: list[str] | None = None
    rule = ""
    if argv == ["git", "status"]:
        new, rule = ["git", "status", "--short", "--branch"], "git_status"
    elif argv == ["git", "log"]:
        new, rule = ["git", "log", "--oneline", "--decorate", "-n", "30"], "git_log"
    elif (
        len(argv) >= 2
        and argv[0] == "git"
        and argv[1] in {"push", "pull", "fetch", "clone"}
        and not _GIT_QUIET.intersection(argv)
    ):
        new, rule = argv[:2] + ["--quiet"] + argv[2:], f"git_{argv[1]}"
    elif (prefix := _pytest_prefix_len(argv)) and not (
        _PYTEST_VERBOSITY.intersection(argv)
        or any(a.startswith("-q") or a.startswith("-v") for a in argv[prefix:])
    ):
        new, rule = argv[:prefix] + ["-q"] + argv[prefix:], "pytest"
    elif argv[:2] == ["cargo", "test"] and not {
        "-q",
        "--quiet",
        "-v",
        "--verbose",
    }.intersection(argv):
        new, rule = ["cargo", "test", "--quiet"] + argv[2:], "cargo_test"
    elif (
        len(argv) >= 2
        and argv[0] in {"npm", "pnpm"}
        and argv[1] in _NPM_INSTALL
        and not any(a.startswith("--loglevel") or a == "--silent" for a in argv)
    ):
        extra = (
            ["--no-audit", "--no-fund", "--no-progress"]
            if argv[0] == "npm"
            else ["--reporter=silent"]
        )
        new, rule = argv + [e for e in extra if e not in argv], f"{argv[0]}_install"
    elif (
        len(argv) >= 2
        and (argv[:2] == ["pip", "install"] or argv[:3] == ["uv", "pip", "install"])
        and not {"-q", "--quiet", "-v", "--verbose"}.intersection(argv)
    ):
        cut = 2 if argv[0] == "pip" else 3
        new, rule = argv[:cut] + ["-q"] + argv[cut:], "pip_install"

    if new is None or new == argv:
        return None
    return shlex.join(new), rule


# --------------------------------------------------------------------------
# T2: output compression
# --------------------------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_SIGNAL = re.compile(
    r"(?i)\b(error|errors|failed|failure|fail|exception|traceback|panic|fatal|"
    r"assert(?:ion)?(?:error)?|warning|denied|not found|cannot|undefined)\b"
    r"|^E\s|^\s*File \"|✗|✘|❌"
)
# Commands whose output *is* the content the model asked for. Compressing
# a diff or a file dump would drop exactly what was requested.
_CONTENT_COMMANDS = {
    "cat", "head", "tail", "sed", "awk", "less", "more", "grep", "rg", "ag",
    "jq", "yq", "diff", "nl", "xxd", "od", "bat", "curl", "wget", "echo",
    "printf", "python", "python3", "node", "ls", "find", "fd", "tree", "du",
}  # fmt: skip
_CONTENT_GIT = {
    "diff", "show", "blame", "cat-file", "ls-files", "ls-tree", "grep", "log",
    "reflog", "shortlog",
}  # fmt: skip


_SEGMENT_SPLIT = re.compile(r"\|\||&&|[;|\n]")
_SHELL_KEYWORDS = {
    "do",
    "then",
    "else",
    "elif",
    "{",
    "(",
    "!",
    "time",
    "command",
    "exec",
}
_LOOP_HEADS = {"for", "while", "until", "if", "case", "done", "fi", "esac", "}", ")"}
# Decorations around a log command (`./build.sh; echo EXIT=$?`), not content
# by themselves unless they are the whole command.
_DECORATION = {"echo", "printf", "cd", "pwd", "true", "false", "exit", "wc", "sleep"}


def _segment_argv(segment: str) -> list[str]:
    try:
        argv = shlex.split(segment)
    except ValueError:
        argv = segment.split()
    while argv and (
        argv[0] in _SHELL_KEYWORDS or ("=" in argv[0] and not argv[0].startswith("-"))
    ):
        argv = argv[1:]
    return argv


def _is_content_argv(argv: list[str]) -> bool:
    head = os.path.basename(argv[0])
    if head in _CONTENT_COMMANDS:
        # `python -m pytest` and friends are logs, not content.
        return not (head.startswith("python") and "-m" in argv[1:3])
    if head == "git" and len(argv) > 1:
        return argv[1] in _CONTENT_GIT
    return False


def is_content_command(command: str | None) -> bool:
    """True when compressing this command's output would remove the answer.

    Every segment counts, not only the first: `for f in *.py; do cat "$f";
    done` or `cd repo && git diff` print content as much as a bare `cat`.
    """
    if not command:
        return False
    first = _segment_argv(command.strip().split("|")[0])
    if first and _is_content_argv(first):
        return True
    for segment in _SEGMENT_SPLIT.split(command):
        argv = _segment_argv(segment.strip())
        if not argv or argv[0] in _LOOP_HEADS:
            continue
        if os.path.basename(argv[0]) in _DECORATION:
            continue
        if _is_content_argv(argv):
            return True
    return False


def _clean_lines(text: str) -> list[str]:
    text = _ANSI.sub("", text)
    lines = []
    for raw in text.split("\n"):
        # Carriage-return progress bars: keep only what the terminal shows last.
        if "\r" in raw:
            raw = raw.rstrip("\r").split("\r")[-1]
        lines.append(raw.rstrip())
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _collapse_repeats(lines: list[str]) -> list[str]:
    out: list[str] = []
    prev, count = None, 0
    for line in lines:
        if line == prev:
            count += 1
            continue
        if prev is not None:
            out.append(prev if count == 1 else f"{prev}  (×{count})")
        prev, count = line, 1
    if prev is not None:
        out.append(prev if count == 1 else f"{prev}  (×{count})")
    return out


def compress_text(text: str, *, head: int, tail: int, context: int = 2) -> str:
    """Strip ANSI/progress noise, collapse repeats, keep head, tail and signal."""
    lines = _collapse_repeats(_clean_lines(text))
    if len(lines) <= head + tail:
        return "\n".join(lines)
    middle = lines[head : len(lines) - tail]
    keep = [False] * len(middle)
    for i, line in enumerate(middle):
        if _SIGNAL.search(line):
            for j in range(i, min(len(middle), i + context + 1)):
                keep[j] = True
    out = lines[:head]
    skipped = 0
    for line, kept in zip(middle, keep):
        if kept:
            if skipped:
                out.append(f"… {skipped} lines omitted …")
                skipped = 0
            out.append(line)
        else:
            skipped += 1
    if skipped:
        out.append(f"… {skipped} lines omitted …")
    out.extend(lines[len(lines) - tail :])
    return "\n".join(out)


def output_persisted(response: Any) -> bool:
    """Claude Code already saved this Bash output to a file.

    Above ``BASH_MAX_OUTPUT_LENGTH`` (30,000 characters by default) Claude
    Code writes the whole output to its session's tool-results folder and
    the hook gets ``persistedOutputPath`` / ``persistedOutputSize``, with
    ``stdout`` holding only the first ~30,000 characters (sometimes plus the
    last lines). The model then sees a 2 KB preview of ``stdout`` and the
    file path, also for a replaced output that keeps those fields. So
    compressing or summarizing here would work on a partial log, save tokens
    the model never had, and the note pointing at the full log would fall
    outside the preview (checked against Claude Code 2.1.332).
    """
    return isinstance(response, dict) and bool(response.get("persistedOutputPath"))


@dataclass
class Compression:
    stdout: str
    stderr: str
    tokens_before: int
    tokens_after: int


def compress_bash_output(
    response: Any, command: str | None, config: dict[str, Any]
) -> Compression | None:
    """Compressed stdout/stderr for a Bash tool result, or None to leave it."""
    if not isinstance(response, dict) or response.get("isImage"):
        return None
    stdout = response.get("stdout")
    stderr = response.get("stderr")
    if not isinstance(stdout, str) or not isinstance(stderr, (str, type(None))):
        return None
    stderr = stderr or ""
    before = estimate_tokens(stdout) + estimate_tokens(stderr)
    if before < config["threshold_tokens"] or is_content_command(command):
        return None
    head, tail = config["keep_head_lines"], config["keep_tail_lines"]
    new_stdout = compress_text(stdout, head=head, tail=tail)
    new_stderr = compress_text(stderr, head=head, tail=tail) if stderr else ""
    after = estimate_tokens(new_stdout) + estimate_tokens(new_stderr)
    # Not worth replacing what Claude would see for a marginal cut.
    if after > before * 0.9:
        return None
    return Compression(new_stdout, new_stderr, before, after)


# --------------------------------------------------------------------------
# T4: read guard
# --------------------------------------------------------------------------

LOCKFILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock",
    "poetry.lock", "uv.lock", "Gemfile.lock", "composer.lock", "Pipfile.lock",
    "bun.lockb", "go.sum", "Package.resolved",
}  # fmt: skip
GENERATED_DIRS = {
    "node_modules", "dist", "build", ".git", "__pycache__", ".next", ".venv",
    "venv", "target", "DerivedData", ".build",
}  # fmt: skip
GENERATED_SUFFIXES = (".min.js", ".min.css", ".map", ".pyc", ".lock")
# Claude Code's Read returns at most 25,000 tokens per call by default and
# refuses whole files over 256 KB, so a plain Read can never cost more than
# this. Only ``allow_large: true`` reads bypass it (tools reference, 2026-11).
READ_TOOL_CAP_TOKENS = 25000


@dataclass
class ReadDecision:
    action: str  # "deny" | "add_limit"
    reason: str
    tokens: int
    limit: int | None = None


def _path_rule(path: str) -> str | None:
    name = os.path.basename(path)
    if name in LOCKFILES:
        return "lockfile"
    if name.endswith(GENERATED_SUFFIXES):
        return "generated file"
    parts = set(os.path.normpath(path).split(os.sep))
    hit = parts & GENERATED_DIRS
    if hit:
        return f"{sorted(hit)[0]}/ directory"
    return None


def _average_line_bytes(path: str, size: int) -> float:
    try:
        with open(path, "rb") as f:
            sample = f.read(65536)
    except OSError:
        return 80.0
    lines = sample.count(b"\n") or 1
    return max(1.0, min(len(sample), size) / lines)


def check_read(
    tool_input: Any, config: dict[str, Any], *, cwd: str | None = None
) -> ReadDecision | None:
    """Decide whether a Read call should be denied or limited."""
    if not isinstance(tool_input, dict):
        return None
    path = tool_input.get("file_path")
    if not isinstance(path, str) or not path:
        return None
    if tool_input.get("limit") or tool_input.get("offset"):
        return None  # already a targeted read
    if not os.path.isabs(path) and cwd:
        path = os.path.join(cwd, path)
    try:
        size = os.stat(path).st_size
    except OSError:
        return None
    tokens = (size + 3) // 4
    allow_large = tool_input.get("allow_large") is True
    # What the read would actually put in context.
    cost = tokens if allow_large else min(tokens, READ_TOOL_CAP_TOKENS)
    rule = _path_rule(path)
    action = config["action"]
    if rule and tokens >= config["path_rule_min_tokens"]:
        reason = (
            f"Wardex hooks: {os.path.basename(path)} is a {rule} (~{tokens:,} tokens). "
            "Search it with Grep, or Read a slice with offset/limit."
        )
        return ReadDecision("deny", reason, cost)
    # Plain reads are already capped by the Read tool; only whole-file reads
    # that bypass the cap can flood the window.
    if allow_large and tokens > config["max_read_tokens"]:
        limit = max(
            100, int(config["max_read_tokens"] * 4 / _average_line_bytes(path, size))
        )
        reason = (
            f"Wardex hooks: {os.path.basename(path)} is ~{tokens:,} tokens, above the "
            f"{config['max_read_tokens']:,}-token read limit. Use Grep to find the "
            "relevant part, or Read with offset/limit."
        )
        if action == "add_limit":
            return ReadDecision("add_limit", reason, tokens, limit)
        return ReadDecision("deny", reason, tokens)
    return None


# --------------------------------------------------------------------------
# C1 / C2: cache guards
# --------------------------------------------------------------------------


def as_int(value: Any) -> int:
    return (
        int(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else 0
    )


def model_switch_message(payload: dict[str, Any], config: dict[str, Any]) -> str | None:
    """Message for a PreModelSwitch that would throw away a warm cache."""
    tokens = as_int(payload.get("context_tokens"))
    if payload.get("prompt_cache_warm") is not True:
        return None
    if tokens < config["min_context_tokens"]:
        return None
    src = payload.get("from_model") or "the current model"
    dst = payload.get("to_model") or payload.get("requested_model") or "the new model"
    ttl = payload.get("cache_ttl")
    ttl_text = f" (cache TTL {ttl})" if isinstance(ttl, str) else ""
    return (
        f"Wardex hooks: switching {src} → {dst} re-sends ~{tokens:,} tokens and drops "
        f"the warm prompt cache{ttl_text}."
    )


def resume_message(payload: dict[str, Any], config: dict[str, Any]) -> str | None:
    """Notice for resuming a session whose prompt cache has likely expired."""
    if payload.get("source") not in ("resume", "fork"):
        return None
    if payload.get("prompt_cache_likely_expired") is not True:
        return None
    usd = payload.get("estimated_cache_write_usd")
    usd = (
        float(usd)
        if isinstance(usd, (int, float)) and not isinstance(usd, bool)
        else 0.0
    )
    if usd < config["min_usd"]:
        return None
    tokens = as_int(payload.get("context_tokens"))
    return (
        f"Wardex hooks: this session's prompt cache has likely expired. Resuming "
        f"re-caches ~{tokens:,} tokens (≈ ${usd:.2f}). Consider /compact or a "
        "fresh session."
    )
