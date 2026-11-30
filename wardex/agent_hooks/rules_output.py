# SPDX-License-Identifier: Apache-2.0
"""Output shaping after a tool ran: T3 test-failure summary, T5 MCP/WebFetch
trim. Pure functions: no I/O.

Both rules lean conservative ("over-compression costs more"): when a log or
result can't be parsed with confidence, they return None and leave it to T2
or to Claude unchanged.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .rules import _clean_lines, estimate_tokens


@dataclass
class Shaped:
    output: Any  # replacement tool output, same shape as the original
    tokens_before: int
    tokens_after: int
    rule: str


# ==========================================================================
# T3: test command detection
# ==========================================================================

# Launchers that run the real command given after them.
_WRAPPERS = {
    "env",
    "time",
    "nice",
    "nohup",
    "command",
    "exec",
    "xvfb-run",
    "caffeinate",
}
_RUN_WRAPPERS = {  # (tool, subcommand) pairs that run argv[2:]
    ("uv", "run"), ("poetry", "run"), ("pipenv", "run"), ("pdm", "run"),
    ("hatch", "run"), ("rye", "run"), ("bundle", "exec"), ("pnpm", "exec"),
    ("yarn", "exec"), ("npm", "exec"), ("dotenv", "--"), ("conda", "run"),
}  # fmt: skip
_JS_PM = {"npm", "pnpm", "yarn", "bun"}
_PLAIN_RUNNERS = {
    "pytest", "py.test", "tox", "nox", "vitest", "jest", "mocha", "ava",
    "rspec", "phpunit", "gotestsum", "ctest", "nextest", "karma", "tap",
}  # fmt: skip
_SUB_RUNNERS = {  # tool -> subcommands that run tests
    "go": {"test"}, "cargo": {"test", "nextest", "t"}, "swift": {"test"},
    "dotnet": {"test"}, "mix": {"test"}, "deno": {"test"}, "rake": {"test", "spec"},
    "rails": {"test"}, "flutter": {"test"}, "dart": {"test"}, "zig": {"test"},
    "playwright": {"test"}, "bazel": {"test"}, "sbt": {"test"}, "lein": {"test"},
    "stack": {"test"}, "cabal": {"test"}, "elixir": set(), "php": set(),
}  # fmt: skip
_SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\n")


def _strip_prefix(argv: list[str]) -> list[str]:
    """Drop VAR=value assignments and launcher wrappers in front of a command."""
    while argv:
        head = os.path.basename(argv[0])
        if "=" in argv[0] and not argv[0].startswith("-"):
            argv = argv[1:]
        elif head in _WRAPPERS:
            argv = argv[1:]
            while argv and (argv[0].startswith("-") or "=" in argv[0]):
                argv = argv[1:]
        elif head == "timeout" and len(argv) > 1:
            argv = argv[1:]
            while argv and argv[0].startswith("-"):
                argv = argv[1:]
            argv = argv[1:]  # the duration
        elif len(argv) > 1 and (head, argv[1]) in _RUN_WRAPPERS:
            argv = argv[2:]
            while argv and argv[0].startswith("-") and argv[0] != "--":
                argv = argv[1:]
            if argv[:1] == ["--"]:
                argv = argv[1:]
        elif head in {"npx", "bunx", "pnpx"}:
            argv = argv[1:]
            while argv and argv[0].startswith("-"):
                argv = argv[1:]
        else:
            return argv
    return argv


def _is_test_argv(argv: list[str]) -> bool:
    argv = _strip_prefix(argv)
    if not argv:
        return False
    head = os.path.basename(argv[0])
    rest = [a for a in argv[1:] if not a.startswith("-")]
    sub = rest[0] if rest else ""
    if head in _PLAIN_RUNNERS:
        return True
    if head.startswith("python") and "-m" in argv[1:3]:
        mod = argv[argv.index("-m") + 1] if argv.index("-m") + 1 < len(argv) else ""
        return mod in {"pytest", "unittest", "tox", "nox", "nose2", "green"}
    if head in _JS_PM:
        if sub in {"test", "t", "tst"} or sub.startswith("test:"):
            return True
        if sub == "run" and len(rest) > 1:
            return rest[1] == "test" or rest[1].startswith(("test:", "test-"))
        return sub in {"vitest", "jest", "mocha"}
    if head in {"mvn", "mvnw", "./mvnw"}:
        return any(a in {"test", "verify", "integration-test"} for a in rest)
    if head in {"gradle", "gradlew", "./gradlew"}:
        return any(a == "test" or a.endswith(":test") or a == "check" for a in rest)
    if head in {"make", "gmake", "just", "task"}:
        return any(
            a in {"test", "tests", "check"} or a.startswith("test-") for a in rest
        )
    if head == "xcodebuild":
        return "test" in argv[1:]
    if head in _SUB_RUNNERS:
        return sub in _SUB_RUNNERS[head]
    return False


def is_test_command(command: str | None) -> bool:
    """True when the command runs a test suite (any segment of a && chain)."""
    if not isinstance(command, str) or not command.strip():
        return False
    for segment in _SEGMENT_SPLIT.split(command):
        first = segment.split("|")[0].strip()
        if not first:
            continue
        try:
            argv = shlex.split(first)
        except ValueError:
            argv = first.split()
        if _is_test_argv(argv):
            return True
    return False


# ==========================================================================
# T3: log parsing
# ==========================================================================

_INTERNAL_FRAME = re.compile(
    r"node_modules|site-packages|dist-packages|node:internal|internal/(?:process|modules)"
    r"|/_pytest/|/pluggy/|<frozen |/lib/python3\.\d+/(?!site-packages)"
    r"|/usr/local/go/src/|/go/src/(?:runtime|testing)/|\bruntime\.|\btesting\.tRunner"
    r"|/rustc/|library/(?:std|core|test)/|\.cargo/registry/|/vitest/|/jest-circus/"
    r"|\bat (?:java\.|jdk\.|sun\.|org\.junit\.|org\.apache\.maven\.|org\.gradle\."
    r"|kotlin\.coroutines\.)|/gems/|/rubygems/|/ruby/\d"
)
_ERROR_LINE = re.compile(
    r"(?i)\b(error|errors|err!|failed|failure|exception|traceback|panic(?:ked)?|fatal|"
    r"segmentation fault|core dumped|denied|cannot|could not|not found|undefined|"
    r"killed|timed out|timeout)\b|✗|✘|❌"
)
_LOCATION_NEXT = re.compile(r"^\s*(-->|at |File \"|\S+:\d+)")
_COUNT_WORDS = (
    "passed", "failed", "errors", "skipped", "xfailed", "xpassed", "todo",
)  # fmt: skip
_MAX_FAILURES = 30
_MAX_FAILURE_LINES = 20
_MAX_FRAMES = 4


@dataclass
class _Failure:
    name: str
    lines: list[str] = field(default_factory=list)


@dataclass
class _Parsed:
    runner: str
    counts: dict[str, int] = field(default_factory=dict)
    failures: list[_Failure] = field(default_factory=list)
    warnings: Counter = field(default_factory=Counter)
    extra: str = ""  # e.g. "suites: 1 failed, 40 passed"

    @property
    def found(self) -> bool:
        return bool(self.counts or self.failures)


def _is_internal(line: str) -> bool:
    return bool(_INTERNAL_FRAME.search(line))


def _add_counts(counts: dict[str, int], pairs) -> None:
    for num, word in pairs:
        word = word.lower()
        word = {
            "error": "errors", "failures": "failed", "failure": "failed",
            "failing": "failed", "passing": "passed", "pending": "skipped",
            "ignored": "skipped", "skips": "skipped", "skip": "skipped",
            "warning": "warnings",
        }.get(word, word)  # fmt: skip
        counts[word] = counts.get(word, 0) + int(num)


def _dedupe(lines: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out


# ---------------------------------------------------------------- pytest

_PY_SECTION = re.compile(r"^={3,} (.+?) ={3,}$")
_PY_BLOCK = re.compile(r"^_{3,} (.+?) _{3,}$")
_PY_SUB = re.compile(r"^-{3,} (.+?) -{3,}$")
_PY_FINAL = re.compile(
    r"^=*\s*((?:\d+ (?:passed|failed|skipped|errors?|xfailed|xpassed|warnings?|"
    r"deselected|rerun)(?:, )?)+)(?:\s+in [\d.]+s|\s*=)"
)
_PY_PAIR = re.compile(
    r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed|warnings?|deselected)"
)
_PY_LOC = re.compile(r"^(\S+\.py):(\d+):(?: |$)")
_PY_SHORT = re.compile(r"^(FAILED|ERROR) (\S+)(?: - (.*))?$")
_PY_VERBOSE_FAIL = re.compile(r"^(\S+::\S+) (FAILED|ERROR)\b")
_PY_WARN = re.compile(r"^\s+(\S+:\d+): (\w*Warning): (.*)$")
_PY_WARN_FILE = re.compile(r"^(\S+): (\d+) warnings?$")


def _pytest_block(name: str, block: list[str]) -> _Failure:
    out: list[str] = []
    frames: list[str] = []
    errors = 0
    captured = False
    source: str | None = None
    for line in block:
        if _PY_SUB.match(line):
            captured = "captured" in line.lower()
            continue
        if captured:
            continue
        if line.startswith(">"):
            source = line.rstrip()
        elif line.startswith("E "):
            if source:
                out.append(source)
                source = None
            if errors < 12:
                out.append(line.rstrip())
            errors += 1
        elif _PY_LOC.match(line) and not _is_internal(line):
            frames.append(line.strip())
    if errors > 12:
        out.append(f"E   … {errors - 12} more lines")
    if len(frames) > _MAX_FRAMES:
        frames = frames[:1] + frames[-(_MAX_FRAMES - 1) :]
    return _Failure(name, out + frames)


def _parse_pytest(lines: list[str]) -> _Parsed:
    parsed = _Parsed("pytest")
    section = ""
    blocks: list[tuple[str, list[str]]] = []
    short: list[tuple[str, str, str]] = []
    verbose_fails: list[str] = []
    warn_pending = 0
    for line in lines:
        m = _PY_SECTION.match(line)
        if m:
            title = m.group(1).strip().lower()
            if _PY_PAIR.search(title) and " in " in title:
                parsed.counts.clear()
                _add_counts(parsed.counts, _PY_PAIR.findall(title))
                section = "end"
            else:
                section = title
            continue
        if section in ("failures", "errors"):
            m = _PY_BLOCK.match(line)
            if m:
                blocks.append((m.group(1).strip(), []))
            elif blocks:
                blocks[-1][1].append(line)
            continue
        if section == "warnings summary":
            m = _PY_WARN.match(line)
            if m:
                key = f"{m.group(2)}: {m.group(3)[:160]} ({m.group(1)})"
                parsed.warnings[key] += max(1, warn_pending)
                warn_pending = 0
                continue
            m = _PY_WARN_FILE.match(line)
            if m:
                warn_pending += int(m.group(2))
            elif line and not line.startswith((" ", "-- Docs")):
                warn_pending += 1
            continue
        m = _PY_SHORT.match(line)
        if m and (section == "short test summary info" or "::" in m.group(2)):
            short.append((m.group(1), m.group(2), m.group(3) or ""))
            continue
        m = _PY_VERBOSE_FAIL.match(line)
        if m:
            verbose_fails.append(m.group(1))
            continue
        m = _PY_FINAL.match(line.strip())
        if m and not parsed.counts:
            _add_counts(parsed.counts, _PY_PAIR.findall(m.group(1)))
    parsed.counts.pop("warnings", None)
    parsed.counts.pop("deselected", None)

    by_tail = {}
    for _kind, nodeid, _msg in short:
        tail = nodeid.split("::", 1)[-1].replace("::", ".")
        by_tail.setdefault(tail, nodeid)
    used: set[str] = set()
    for title, block in blocks:
        name = title
        if title.startswith("ERROR at ") or title.startswith("ERROR collecting "):
            name = title
        elif title in by_tail:
            name = by_tail[title]
            used.add(name)
        parsed.failures.append(_pytest_block(name, block))
    # Short summary entries with no traceback block (--tb=no, collection errors).
    for kind, nodeid, msg in short:
        if nodeid in used or any(f.name.endswith(nodeid) for f in parsed.failures):
            continue
        if blocks and kind == "FAILED":
            continue  # already covered by a block under a different title
        parsed.failures.append(_Failure(nodeid, [f"{kind}: {msg}"] if msg else []))
    if not parsed.failures:
        parsed.failures = [_Failure(n) for n in _dedupe(verbose_fails)]
    return parsed


# ---------------------------------------------------------------- jest / vitest

_CODE_FRAME = re.compile(r"^\s*>?\s*\d+\s*\|")
_CARET = re.compile(r"^\s*\|\s*[\^~]")
_JEST_BLOCK = re.compile(r"^\s*● (.+)$")
_JEST_FILE = re.compile(r"^\s*(PASS|FAIL)\s+\S+")
_JEST_TESTS = re.compile(r"^Tests:\s+(.*)$")
_JEST_SUITES = re.compile(r"^Test Suites:\s+(.*)$")
_JS_PAIR = re.compile(r"(\d+) (failed|passed|skipped|todo|pending)")
_VITEST_TESTS = re.compile(r"^\s*Tests\s+(\d+ .*)$")
_VITEST_FILES = re.compile(r"^\s*Test Files\s+(\d+ .*)$")
_VITEST_FAIL = re.compile(r"^\s*FAIL\s+(.+?)\s*$")
_VITEST_SECTION = re.compile(r"⎯{2,}\s*(Failed Tests|Failed Suites|Unhandled Errors?)")
_VITEST_SEP = re.compile(r"^\s*⎯{3,}")


def _js_block(name: str, block: list[str]) -> _Failure:
    out: list[str] = []
    frames = 0
    messages = 0
    for line in block:
        s = line.strip()
        if not s:
            continue
        if _CODE_FRAME.match(line):
            if s.startswith(">"):
                out.append(line.rstrip())
            continue
        if _CARET.match(line):
            continue
        if s.startswith(("at ", "❯ ")):
            if _is_internal(s) or frames >= _MAX_FRAMES:
                continue
            frames += 1
            out.append(line.rstrip())
            continue
        if messages < _MAX_FAILURE_LINES:
            out.append(line.rstrip())
        messages += 1
    if messages > _MAX_FAILURE_LINES:
        out.append(f"  … {messages - _MAX_FAILURE_LINES} more lines")
    return _Failure(name, out)


def _parse_jest(lines: list[str]) -> _Parsed:
    parsed = _Parsed("jest")
    blocks: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    for line in lines:
        m = _JEST_TESTS.match(line)
        if m:
            parsed.counts.clear()
            _add_counts(parsed.counts, _JS_PAIR.findall(m.group(1)))
            current = None
            continue
        m = _JEST_SUITES.match(line)
        if m:
            parsed.extra = "suites: " + m.group(1).strip()
            current = None
            continue
        m = _JEST_BLOCK.match(line)
        if m:
            title = m.group(1).strip()
            if title.startswith("Console"):
                current = None
                continue
            current = []
            blocks.append((title, current))
            continue
        if _JEST_FILE.match(line) or line.startswith("Summary of all failing"):
            current = None
            continue
        if current is not None:
            current.append(line)
    seen: set[str] = set()
    for title, block in blocks:
        if title in seen:
            continue  # repeated under "Summary of all failing tests"
        seen.add(title)
        parsed.failures.append(_js_block(title, block))
    return parsed


def _parse_vitest(lines: list[str]) -> _Parsed:
    parsed = _Parsed("vitest")
    blocks: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    in_failed = False
    for line in lines:
        m = _VITEST_SECTION.search(line)
        if m:
            in_failed = True
            current = None
            if m.group(1).startswith("Unhandled"):
                current = []
                blocks.append(("Unhandled error", current))
            continue
        m = _VITEST_TESTS.match(line)
        if m:
            parsed.counts.clear()
            _add_counts(parsed.counts, _JS_PAIR.findall(m.group(1)))
            current, in_failed = None, False
            continue
        m = _VITEST_FILES.match(line)
        if m:
            parsed.extra = "files: " + m.group(1).strip()
            current, in_failed = None, False
            continue
        if in_failed:
            m = _VITEST_FAIL.match(line)
            if m:
                current = []
                blocks.append((m.group(1), current))
                continue
            if _VITEST_SEP.match(line):
                current = None
                continue
            if current is not None:
                current.append(line)
    for title, block in blocks:
        parsed.failures.append(_js_block(title, block))
    return parsed


# ---------------------------------------------------------------- go test

_GO_RUN = re.compile(r"^=== (?:RUN|CONT|PAUSE|NAME)\s+(\S+)")
_GO_RESULT = re.compile(r"^(\s*)--- (PASS|FAIL|SKIP): (\S+) \(([\d.]+)s\)")
_GO_PKG_OK = re.compile(r"^ok\s+\S+")
_GO_PKG_FAIL = re.compile(r"^FAIL\s+\S+\s+(?:[\d.]+s|\[)")
_GO_BUILD = re.compile(r"^(?:\./|\S+/)?\S+\.go:\d+:\d+: ")


def _parse_go(lines: list[str]) -> _Parsed:
    parsed = _Parsed("go test")
    counts = {"passed": 0, "failed": 0, "skipped": 0}
    pkg_ok = pkg_fail = 0
    own: dict[str, list[str]] = {}
    current: str | None = None
    collecting: tuple[_Failure, int] | None = None
    panic: _Failure | None = None
    build: list[str] = []
    for line in lines:
        if panic is not None:
            s = line.strip()
            if not s or _GO_PKG_FAIL.match(line) or s.startswith("exit status"):
                panic = None
            elif "\t" in line or s.startswith("/"):
                if not _is_internal(s) and len(panic.lines) < 8:
                    panic.lines.append("  " + s)
            elif s.startswith("goroutine ") or s.startswith("[recovered]"):
                pass
            continue
        if line.startswith("panic: "):
            panic = _Failure(f"panic in {current or 'test binary'}", [line.strip()])
            parsed.failures.append(panic)
            collecting = None
            continue
        m = _GO_RUN.match(line)
        if m:
            current, collecting = m.group(1), None
            own.setdefault(current, [])
            continue
        m = _GO_RESULT.match(line)
        if m:
            indent, status, name = m.group(1), m.group(2), m.group(3)
            counts[{"PASS": "passed", "FAIL": "failed", "SKIP": "skipped"}[status]] += 1
            collecting = None
            if status == "FAIL":
                failure = _Failure(name, [s.strip() for s in own.get(name, [])])
                parsed.failures.append(failure)
                collecting = (failure, len(indent))
            current = None
            continue
        if collecting and line.startswith(" " * (collecting[1] + 4)):
            collecting[0].lines.append(line.strip())
            continue
        collecting = None
        if _GO_PKG_OK.match(line):
            pkg_ok += 1
        elif _GO_PKG_FAIL.match(line):
            pkg_fail += 1
        elif _GO_BUILD.match(line):
            build.append(line.strip())
        elif current and line.startswith("    "):
            own[current].append(line)
    # A parent test fails because its subtest did; keep only the subtest.
    names = [f.name for f in parsed.failures]
    parsed.failures = [
        f
        for f in parsed.failures
        if f.lines or not any(n.startswith(f.name + "/") for n in names)
    ]
    for f in parsed.failures:
        f.lines = _dedupe(f.lines)[:_MAX_FAILURE_LINES]
    if build:
        parsed.failures.append(_Failure("build failed", _dedupe(build)[:15]))
    if any(counts.values()):
        parsed.counts = counts
    elif parsed.failures:
        parsed.counts = {"failed": len(parsed.failures)}
    if pkg_ok or pkg_fail:
        parsed.extra = f"packages: {pkg_ok} ok, {pkg_fail} failed"
        if not parsed.counts and not pkg_fail:
            parsed.counts = {"failed": 0}
    return parsed


# ---------------------------------------------------------------- cargo test

_CARGO_RESULT = re.compile(r"^test result: (?:ok|FAILED)\. (.*)$")
_CARGO_PAIR = re.compile(r"(\d+) (passed|failed|ignored)")
_CARGO_STDOUT = re.compile(r"^---- (\S+) std(?:out|err) ----$")
_NEXTEST_FAIL = re.compile(
    r"^\s*(?:FAIL|TIMEOUT|SIGSEGV|SIGABRT) \[\s*[\d.]+s\] (.+?)\s*$"
)
_NEXTEST_OUT = re.compile(r"^-{2,} STD(?:OUT|ERR):\s+(.+?)\s+-{2,}$")
_NEXTEST_SUMMARY = re.compile(r"^\s*Summary \[.*?\]\s+(\d+ tests? run: .*)$")
_NEXTEST_PAIR = re.compile(r"(\d+) (passed|failed|skipped|timed out)")
_CARGO_WARN = re.compile(r"^warning: (.+)$")
_RUST_FRAME = re.compile(r"^\d+: (\S+)")
_RUST_INTERNAL_SYMBOL = re.compile(
    r"^(?:std::|core::|alloc::|test::|rust_begin_unwind|__rust|<\w+ as core::|"
    r"<alloc::|<core::)"
)


def _cargo_lines(block: list[str]) -> list[str]:
    out = []
    for line in block:
        s = line.strip()
        if not s or s.startswith(("note:", "stack backtrace:")):
            continue
        frame = _RUST_FRAME.match(s)
        if frame and _RUST_INTERNAL_SYMBOL.match(frame.group(1)):
            continue
        if s.startswith("at ") and _is_internal(s):
            continue
        out.append(s)
    return out[:_MAX_FAILURE_LINES]


def _parse_cargo(lines: list[str]) -> _Parsed:
    parsed = _Parsed("cargo test")
    blocks: dict[str, list[str]] = {}
    order: list[str] = []
    current: list[str] | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _CARGO_RESULT.match(line)
        if m:
            _add_counts(parsed.counts, _CARGO_PAIR.findall(m.group(1)))
            current = None
        elif m := _NEXTEST_SUMMARY.match(line):
            parsed.counts.clear()
            _add_counts(parsed.counts, _NEXTEST_PAIR.findall(m.group(1)))
            parsed.runner = "cargo nextest"
            current = None
        elif m := (_CARGO_STDOUT.match(line) or _NEXTEST_OUT.match(line)):
            name = m.group(1).split()[-1] if " " in m.group(1) else m.group(1)
            if name not in blocks:
                blocks[name] = []
                order.append(name)
            current = blocks[name]
        elif m := _NEXTEST_FAIL.match(line):
            name = m.group(1).split()[-1]
            if name not in blocks:
                blocks[name] = []
                order.append(name)
            current = None
        elif line.strip() == "failures:" or line.startswith("test result"):
            current = None
        elif m := _CARGO_WARN.match(line):
            text = m.group(1)
            if not re.search(r"generated \d+ warnings?", text):
                loc = ""
                if i + 1 < len(lines) and "-->" in lines[i + 1]:
                    loc = " (" + lines[i + 1].split("-->", 1)[1].strip() + ")"
                parsed.warnings[f"warning: {text}{loc}"] += 1
        elif current is not None:
            current.append(line)
        i += 1
    for name in order:
        parsed.failures.append(_Failure(name, _cargo_lines(blocks[name])))
    return parsed


# ---------------------------------------------------------------- generic

_GENERIC_COUNTS = [
    # maven / surefire
    (re.compile(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)"),
     ("total", "failed", "errors", "skipped")),
    # gradle
    (re.compile(r"(\d+) tests? completed, (\d+) failed(?:, (\d+) skipped)?"),
     ("total", "failed", "skipped")),
    # rspec / minitest
    (re.compile(r"(\d+) (?:examples?|runs?|tests?), (\d+) failures?(?:, (\d+) (?:pending|errors?))?"),
     ("total", "failed", "skipped")),
    # swift XCTest
    (re.compile(r"Executed (\d+) tests?, with (\d+) failures?"), ("total", "failed")),
    # phpunit
    (re.compile(r"Tests: (\d+), Assertions: \d+(?:, Errors: (\d+))?(?:, Failures: (\d+))?(?:, Skipped: (\d+))?"),
     ("total", "errors", "failed", "skipped")),
    # dotnet
    (re.compile(r"Failed:\s+(\d+), Passed:\s+(\d+), Skipped:\s+(\d+), Total:\s+(\d+)"),
     ("failed", "passed", "skipped", "total")),
    # unittest
    (re.compile(r"^Ran (\d+) tests? in"), ("total",)),
    (re.compile(r"^FAILED \((?:failures=(\d+))?(?:, )?(?:errors=(\d+))?(?:, )?(?:skipped=(\d+))?"),
     ("failed", "errors", "skipped")),
    # mocha
    (re.compile(r"^\s*(\d+) passing\b"), ("passed",)),
    (re.compile(r"^\s*(\d+) failing\b"), ("failed",)),
    (re.compile(r"^\s*(\d+) pending\b"), ("skipped",)),
]  # fmt: skip
_GENERIC_ANCHOR = re.compile(
    r"<<< (?:FAILURE|ERROR)!"  # surefire
    r"|^(?:FAIL|ERROR): \S+ \("  # unittest
    r"|^\S+ > .+ FAILED$"  # gradle
    r"|^\s+\d+\) \S"  # rspec / mocha
    r"|^\s*(?:✘|✗|×) "  # swift-testing and friends
    r"|error: .*(?:XCTAssert\w*|failed)"  # XCTest
    r"|^\[ERROR\]\s+\S+[.:]\S+:\d+ "  # surefire "Failures:" list
)
_LOG_PREFIX = re.compile(r"^\[[A-Z]+\]")  # [INFO] / [ERROR] build-tool log lines
_GENERIC_STOP = re.compile(
    r"^(?:=+|-{5,}|Finished in |Failed examples:|Results ?:|\[INFO\] -+)"
)


def _parse_generic(lines: list[str]) -> _Parsed:
    parsed = _Parsed("tests")
    for line in lines:
        for regex, names in _GENERIC_COUNTS:
            m = regex.search(line)
            if m:
                for name, value in zip(names, m.groups()):
                    if value is not None:
                        parsed.counts[name] = int(value)
    if "total" in parsed.counts and "passed" not in parsed.counts:
        parsed.counts["passed"] = max(
            0,
            parsed.counts["total"]
            - sum(parsed.counts.get(k, 0) for k in ("failed", "errors", "skipped")),
        )
    parsed.counts.pop("total", None)
    i = 0
    seen: set[str] = set()
    while i < len(lines) and len(parsed.failures) < _MAX_FAILURES:
        line = lines[i]
        if not _GENERIC_ANCHOR.search(line) or "Tests run:" in line:
            i += 1
            continue
        name = line.strip()
        block: list[str] = []
        frames = 0
        j = i + 1
        while j < len(lines) and len(block) < 12:
            nxt = lines[j]
            if (
                _GENERIC_ANCHOR.search(nxt)
                or _GENERIC_STOP.match(nxt.strip())
                or _LOG_PREFIX.match(nxt)
            ):
                break
            s = nxt.strip()
            if s and not _is_internal(s):
                is_frame = s.startswith(("at ", "# ", 'File "')) or bool(
                    re.match(r"^\S+:\d+", s)
                )
                if not is_frame or frames < _MAX_FRAMES:
                    frames += is_frame
                    block.append("  " + s)
            j += 1
        if name not in seen:
            seen.add(name)
            parsed.failures.append(_Failure(name, block))
        i = j
    return parsed


# ---------------------------------------------------------------- dispatch

_PYTEST_HINT = re.compile(r"^={3,} (?:test session starts|FAILURES|short test summary)|^\S+\.py::\S+ (?:PASSED|FAILED)|^\S+\.py [.FEsxX]+\s+\[\s*\d+%\]", re.M)  # fmt: skip
_JEST_HINT = re.compile(
    r"^Test Suites:\s|^\s*● |^(?:PASS|FAIL)\s+\S+\.(?:[jt]sx?|mjs)", re.M
)
_VITEST_HINT = re.compile(r"^\s*Test Files\s+\d|⎯{3,} Failed Tests|^\s*RUN\s+v\d", re.M)
_GO_HINT = re.compile(
    r"^(?:=== RUN|--- (?:PASS|FAIL)|ok\s+\S+\s+[\d.]+s|FAIL\s+\S+\s+[\d.]+s)", re.M
)
_CARGO_HINT = re.compile(r"^(?:running \d+ tests?$|test result: |test \S+ \.\.\. (?:ok|FAILED|ignored)|\s*Summary \[.*tests? run)", re.M)  # fmt: skip


def _parse(text: str, lines: list[str], command: str | None) -> _Parsed | None:
    candidates = []
    if _PYTEST_HINT.search(text):
        candidates.append(_parse_pytest)
    if _VITEST_HINT.search(text):
        candidates.append(_parse_vitest)
    if _JEST_HINT.search(text):
        candidates.append(_parse_jest)
    if _GO_HINT.search(text):
        candidates.append(_parse_go)
    if _CARGO_HINT.search(text):
        candidates.append(_parse_cargo)
    if not candidates and command and re.search(r"\bpytest\b", command):
        candidates.append(_parse_pytest)  # -q logs carry no section headers
    candidates.append(_parse_generic)
    for parser in candidates:
        parsed = parser(lines)
        if parsed.found:
            return parsed
    return None


_EXIT_KEYS = ("exit_code", "exitCode", "returncode", "returnCode", "return_code")
_EXIT_LINE = re.compile(r"^Exit code (\d+)\s*$")


def _exit_code(response: dict[str, Any], stdout: str) -> int | None:
    for key in _EXIT_KEYS:
        value = response.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    m = _EXIT_LINE.match(stdout.split("\n", 1)[0])
    return int(m.group(1)) if m else None


def _counts_line(parsed: _Parsed, exit_code: int | None, interrupted: bool) -> str:
    c = parsed.counts
    parts = [f"{c.get('passed', 0)} passed", f"{c.get('failed', 0)} failed"]
    for key in _COUNT_WORDS[2:]:
        if c.get(key):
            parts.append(f"{c[key]} {'errors' if key == 'errors' else key}")
    if "failed" not in c and parsed.failures and not c.get("errors"):
        parts[1] = f"{len(parsed.failures)} failed"
    line = "Tests: " + ", ".join(parts)
    if parsed.extra:
        line += f" · {parsed.extra}"
    if exit_code is not None:
        line += f" · exit {exit_code}"
    if interrupted:
        line += " · interrupted"
    return line


_COUNT_LINE = re.compile(
    r"^\s*(?:Tests:|Test Suites:|Test Files\s|Tests\s+\d|test result:|=+ .*\bin [\d.]+s)"
)


def _stderr_errors(stderr: str, summary: str) -> list[str]:
    if not stderr:
        return []
    lines = _clean_lines(stderr)
    kept: list[str] = []
    counts: Counter = Counter()
    present = {line.strip() for line in summary.split("\n")}
    for i, line in enumerate(lines):
        if not _ERROR_LINE.search(line) or line.strip() in present:
            continue
        if _CODE_FRAME.match(line) or _CARET.match(line) or _COUNT_LINE.match(line):
            continue  # runner chrome already folded into the summary
        if counts[line] == 0:
            kept.append(line)
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if nxt and _LOCATION_NEXT.match(nxt) and not _ERROR_LINE.search(nxt):
                kept.append(nxt)
        counts[line] += 1
    out = [f"{line}  (×{counts[line]})" if counts[line] > 1 else line for line in kept]
    if len(out) > 150:
        out = out[:150] + [f"… {len(out) - 150} more error lines in the full log"]
    return out


def summarize_tests(
    response: Any, command: str | None, config: dict[str, Any]
) -> Shaped | None:
    """T3. Bash tool_response -> summary with counts + each failure, exit code
    and every stderr/error line kept. None when not a test log or too short."""
    if not isinstance(response, dict) or response.get("isImage"):
        return None
    stdout = response.get("stdout")
    stderr = response.get("stderr")
    if not isinstance(stdout, str) or not isinstance(stderr, (str, type(None))):
        return None
    stderr = stderr or ""
    before = estimate_tokens(stdout) + estimate_tokens(stderr)
    if before < config["threshold_tokens"]:
        return None
    text = "\n".join(_clean_lines(stdout + "\n" + stderr))
    lines = text.split("\n")
    parsed = _parse(text, lines, command)
    if parsed is None:
        return None
    exit_code = _exit_code(response, stdout)
    counted = parsed.counts.get("failed", 0) + parsed.counts.get("errors", 0)
    failed = counted or len(parsed.failures)
    missing = failed - len(parsed.failures)
    if failed and (not parsed.failures or (missing > 0 and parsed.runner != "go test")):
        # Failures counted but not all found in the log: a summary would hide
        # some of them. Leave it to T2, which keeps every failure line.
        return None
    if failed == 0 and exit_code not in (None, 0):
        # Tests passed but the command still failed (coverage gate, crash at
        # teardown...): a counts-only summary would hide why. Leave it to T2.
        return None
    out = [_counts_line(parsed, exit_code, bool(response.get("interrupted")))]
    if failed:
        for failure in parsed.failures[:_MAX_FAILURES]:
            out.append(f"FAILED {failure.name}")
            out.extend(
                ("  " + line if not line.startswith("  ") else line)
                for line in failure.lines[:_MAX_FAILURE_LINES]
            )
        if len(parsed.failures) > _MAX_FAILURES:
            more = len(parsed.failures) - _MAX_FAILURES
            out.append(f"… {more} more failures in the full log")
        if parsed.warnings:
            total = sum(parsed.warnings.values())
            out.append(f"Warnings ({total}):")
            for text_, n in parsed.warnings.most_common(10):
                out.append(f"  {text_}" + (f"  (×{n})" if n > 1 else ""))
            if len(parsed.warnings) > 10:
                out.append(f"  … {len(parsed.warnings) - 10} more kinds")
    summary = "\n".join(out)
    errors = _stderr_errors(stderr, summary)
    new_stderr = "\n".join(errors)
    after = estimate_tokens(summary) + estimate_tokens(new_stderr) + 20
    if after > before * 0.8:
        return None  # not worth replacing; T2 can still trim it
    summary += (
        f"\n[Wardex hooks: {parsed.runner} log summarized from ~{before:,} to "
        f"~{after:,} tokens]"
    )
    after = estimate_tokens(summary) + estimate_tokens(new_stderr)
    output = {**response, "stdout": summary, "stderr": new_stderr}
    return Shaped(output, before, after, parsed.runner.replace(" ", "_"))


# ==========================================================================
# T5: MCP / WebFetch trim
# ==========================================================================

_PERSON_KEYS = {
    "user", "author", "assignee", "creator", "owner", "reporter", "sender",
    "committer", "merged_by", "closed_by", "requested_by", "lead",
}  # fmt: skip
_PERSON_LIST_KEYS = {"assignees", "requested_reviewers", "reviewers", "members"}
_LABEL_KEYS = {"labels", "tags", "components", "fixVersions", "topics"}
_PERSON_FIELDS = ("login", "username", "displayName", "display_name", "name", "real_name", "email")  # fmt: skip
_NAME_FIELDS = ("name", "key", "title", "value", "ref", "login", "id")
_NOISE_KEY = re.compile(
    r"(?i)^(node_id|gravatar_id|avatar.*|.*_avatar.*|etag|_links|links|reactions|"
    r"performed_via_github_app|sub_issues_summary|issue_dependencies_summary|"
    r"author_association|timeline_url|events_url|.*_template|self|expand|"
    r"active_lock_reason|locked|icon.*|image_\d+|blocks|attachments)$"
)
_URL_KEEP = {"url", "html_url", "web_url", "permalink", "webUrl", "browse_url"}
_STRING_CAP = 300


@dataclass(frozen=True)
class _Profile:
    name: str
    keep: frozenset[str] | None  # None: keep everything that isn't noise
    recurse: frozenset[str] = frozenset()  # nested records kept as records


_COMMON = {
    "id", "key", "number", "identifier", "title", "name", "summary", "status",
    "state", "url", "html_url", "web_url", "created_at", "updated_at",
    "createdAt", "updatedAt", "author", "user", "labels", "assignee", "assignees",
    "body", "description", "type", "priority",
}  # fmt: skip
_PROFILES = [
    _Profile("github", frozenset(_COMMON | {
        "full_name", "closed_at", "merged_at", "comments", "draft", "merged",
        "head", "base", "sha", "message", "commit", "path", "milestone",
        "state_reason", "private", "default_branch", "language",
        "stargazers_count", "conclusion", "pull_request", "requested_reviewers",
        "total_count", "incomplete_results", "items", "body_text",
    }), frozenset({"commit", "items"})),
    _Profile("linear", frozenset(_COMMON | {
        "team", "project", "cycle", "estimate", "dueDate", "completedAt",
        "parent", "nodes", "issues", "pageInfo", "hasNextPage", "endCursor",
        "data",
    }), frozenset({"nodes", "issues", "data", "parent"})),
    _Profile("jira", frozenset(_COMMON | {
        "fields", "issuetype", "resolution", "created", "updated", "duedate",
        "reporter", "components", "fixVersions", "issues", "total",
        "startAt", "maxResults", "parent", "comment", "comments",
    }), frozenset({"fields", "issues", "comment", "comments", "parent"})),
    _Profile("slack", frozenset({
        "id", "ts", "thread_ts", "user", "user_name", "username", "real_name",
        "text", "channel", "name", "topic", "purpose", "num_members",
        "reply_count", "permalink", "messages", "channels", "members",
        "is_private", "has_more", "response_metadata", "next_cursor", "ok",
        "subtype", "files", "title",
    }), frozenset({"messages", "channels", "files", "response_metadata"})),
    _Profile("notion", frozenset({
        "id", "object", "url", "created_time", "last_edited_time", "archived",
        "properties", "title", "results", "has_more", "next_cursor", "parent",
        "type", "plain_text", "name", "status", "select", "multi_select",
    }), frozenset({"results", "parent"})),
]  # fmt: skip
_DEFAULT_PROFILE = _Profile("default", None)


def _profile_for(tool_name: str, config: dict[str, Any]) -> _Profile:
    custom = config.get("profiles")
    if isinstance(custom, dict):
        for pattern, keep in custom.items():
            if isinstance(pattern, str) and pattern in tool_name:
                if isinstance(keep, dict):
                    keep = keep.get("keep")
                if isinstance(keep, list) and all(isinstance(k, str) for k in keep):
                    return _Profile(pattern, frozenset(keep))
    lowered = tool_name.lower()
    for profile in _PROFILES:
        if profile.name in lowered:
            return profile
    return _DEFAULT_PROFILE


def _cap(text: str) -> str:
    return text if len(text) <= _STRING_CAP else text[:_STRING_CAP].rstrip() + "…"


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _name_of(value: Any, fields=_NAME_FIELDS) -> Any:
    if isinstance(value, dict):
        for key in fields:
            if isinstance(value.get(key), (str, int)) and not isinstance(
                value.get(key), bool
            ):
                return value[key]
        # Notion-style typed property: {"type": "select", "select": {...}}
        typed = value.get("type")
        if isinstance(typed, str) and typed in value:
            return _flatten_typed(value[typed])
        return None
    return value


def _flatten_typed(value: Any) -> Any:
    if isinstance(value, list):
        texts = [v.get("plain_text") for v in value if isinstance(v, dict)]
        if texts and all(isinstance(t, str) for t in texts):
            return _cap("".join(texts))
        names = [_name_of(v) for v in value]
        return [n for n in names if n is not None]
    if isinstance(value, dict):
        return _name_of(value)
    return value


def _names(value: Any, fields=_NAME_FIELDS) -> Any:
    if isinstance(value, dict) and isinstance(value.get("nodes"), list):
        value = value["nodes"]  # GraphQL connection
    if isinstance(value, list):
        out = [_name_of(v, fields) for v in value]
        return [v for v in out if v is not None]
    return _name_of(value, fields)


def _prune(value: Any, profile: _Profile, depth: int = 0, key: str = "") -> Any:
    if isinstance(value, str):
        return _cap(value)
    if isinstance(value, list):
        items = [_prune(v, profile, depth + 1, key) for v in value]
        return [v for v in items if not _empty(v)]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for k, v in value.items():
        if _empty(v) or _NOISE_KEY.match(k):
            continue
        if (k.endswith("_url") or k.endswith("Url")) and k not in _URL_KEEP:
            continue
        if k == "url" and ("html_url" in value or "web_url" in value):
            continue  # the API url is redundant next to the browser link
        if profile.keep is not None and k not in profile.keep:
            continue
        if k in _PERSON_KEYS or k in _PERSON_LIST_KEYS:
            v = _names(v, _PERSON_FIELDS)
        elif k in _LABEL_KEYS:
            v = _names(v)
        elif k == "properties" and isinstance(v, dict):
            v = {
                pk: _flatten_typed(pv.get(pv.get("type"), pv))
                if isinstance(pv, dict)
                else pv
                for pk, pv in v.items()
            }
            v = {pk: pv for pk, pv in v.items() if not _empty(pv)}
        elif isinstance(v, dict):
            if profile.keep is not None and k not in profile.recurse:
                v = _name_of(v)  # status/team/state objects -> their name
            elif depth >= 4:
                v = _name_of(v)  # deep blob
            else:
                v = _prune(v, profile, depth + 1, k)
        else:
            v = _prune(v, profile, depth + 1, k)
        if not _empty(v):
            out[k] = v
    return out


def _is_error(response: Any) -> bool:
    if isinstance(response, dict):
        if response.get("isError") is True or response.get("is_error") is True:
            return True
        if not _empty(response.get("error")) or not _empty(response.get("errors")):
            return True
        code = response.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and code >= 400:
            return True
    if isinstance(response, str):
        head = response.lstrip()[:200].lower()
        if head.startswith(("error", "mcp error", "failed")):
            return True
    return False


def _measure(value: Any) -> int:
    if isinstance(value, str):
        return estimate_tokens(value)
    if isinstance(value, list) and all(isinstance(b, dict) for b in value):
        total = 0
        for block in value:
            text = block.get("text")
            total += estimate_tokens(
                text if isinstance(text, str) else json.dumps(block)
            )
        return total
    try:
        return estimate_tokens(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError):
        return estimate_tokens(str(value))


_WS = re.compile(r"[ \t ]+")
_LINK_ONLY = re.compile(r"^(?:[*\-+|]\s*)?(?:!?\[[^\]]*\]\([^)]*\)\s*[|·•/]?\s*)+$")
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")


def _trim_text(text: str, cap_tokens: int) -> str:
    """Whitespace collapse, nav/boilerplate drop, then keep the head."""
    raw = [_WS.sub(" ", line).strip() for line in text.replace("\r", "").split("\n")]
    freq = Counter(line for line in raw if line and len(line) < 120)
    lines: list[str] = []
    run: list[str] = []

    def flush_run():
        if len(run) < 4:  # a short link list is content; a long run is a menu
            lines.extend(run)
        run.clear()

    seen_short: set[str] = set()
    for line in raw:
        line = _IMAGE.sub(lambda m: m.group(1), line).strip()
        if _LINK_ONLY.match(line):
            run.append(line)
            continue
        flush_run()
        if not line:
            if lines and lines[-1] == "":
                continue
            lines.append("")
            continue
        if freq[line] >= 3 and len(line) < 120:
            if line in seen_short:
                continue  # repeated header/footer/nav text
            seen_short.add(line)
        lines.append(line)
    flush_run()
    budget = cap_tokens * 4
    out: list[str] = []
    used = 0
    for line in lines:
        size = len(line.encode("utf-8", "replace")) + 1
        if used + size > budget:
            break
        out.append(line)
        used += size
    return "\n".join(out).strip()


def _trim_string(text: str, profile: _Profile, cap_tokens: int) -> tuple[str, bool]:
    """Returns (trimmed, is_json)."""
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if data is not None:
            if _is_error(data):
                raise _KeepError
            pruned = _prune(data, profile)
            return json.dumps(pruned, ensure_ascii=False, separators=(",", ":")), True
    return _trim_text(text, cap_tokens), False


class _KeepError(Exception):
    pass


def _note(before: int, after: int) -> str:
    return f"[Wardex hooks: trimmed from ~{before:,} to ~{after:,} tokens]"


def trim_tool_output(
    tool_name: str, response: Any, config: dict[str, Any]
) -> Shaped | None:
    """T5. Large MCP (mcp__*) / WebFetch results -> trimmed copy."""
    if not isinstance(tool_name, str) or not (
        tool_name == "WebFetch" or tool_name.startswith("mcp__")
    ):
        return None
    if _is_error(response):
        return None
    before = _measure(response)
    threshold = config["threshold_tokens"]
    if before < threshold:
        return None
    profile = _profile_for(tool_name, config)
    cap = min(before // 2, max(2 * threshold, before // 4))
    try:
        if isinstance(response, str):
            text, is_json = _trim_string(response, profile, cap)
            output: Any = text
        elif isinstance(response, list):
            output = []
            for block in response:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    text, _ = _trim_string(block["text"], profile, cap)
                    output.append({**block, "text": text})
                else:
                    output.append(block)
        elif isinstance(response, dict):
            if isinstance(response.get("content"), list):  # CallToolResult
                inner = trim_tool_output(
                    tool_name, response["content"], {**config, "threshold_tokens": 0}
                )
                content = inner.output if inner else response["content"]
                output = {**response, "content": content}
                if isinstance(response.get("structuredContent"), (dict, list)):
                    output["structuredContent"] = _prune(
                        response["structuredContent"], profile
                    )
            elif isinstance(response.get("result"), str):  # WebFetch
                text, _ = _trim_string(response["result"], profile, cap)
                output = {**response, "result": text}
            else:
                output = _prune(response, profile)
        else:
            return None
    except _KeepError:
        return None
    after = _measure(output)
    if after > before * 0.8:
        return None
    note = _note(before, after)
    if isinstance(output, str):
        output = f"{output}\n{note}"
    elif isinstance(output, list):
        if not any(
            isinstance(b, dict)
            and b.get("type") == "text"
            and b.get("text", "").startswith("[Wardex hooks:")
            for b in output
        ):
            output = output + [{"type": "text", "text": note}]
    elif isinstance(output, dict) and isinstance(output.get("result"), str):
        output = {**output, "result": f"{output['result']}\n{note}"}
    elif isinstance(output, dict) and "content" not in output:
        output = {**output, "_wardex_hooks": note}
    after = _measure(output)
    return Shaped(
        output,
        before,
        after,
        f"mcp_{profile.name}" if tool_name != "WebFetch" else "webfetch",
    )
