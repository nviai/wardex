# SPDX-License-Identifier: Apache-2.0
"""Agent hooks output shaping: T3 test summary, T5 MCP / WebFetch trim."""

import json
from pathlib import Path

import pytest

from wardex.agent_hooks import AgentHooksSettings
from wardex.agent_hooks.dispatcher import Dispatcher
from wardex.agent_hooks.rules import estimate_tokens
from wardex.agent_hooks.rules_output import (
    is_test_command,
    summarize_tests,
    trim_tool_output,
)

LOGS = Path(__file__).parent / "fixtures" / "agent_hooks" / "test_logs"
T3 = {"threshold_tokens": 1500}
T5 = {"threshold_tokens": 4000}


def _bash(stdout="", stderr="", **extra):
    return {"stdout": stdout, "stderr": stderr, "interrupted": False,
            "isImage": False, **extra}  # fmt: skip


def _log(name):
    return (LOGS / name).read_text()


# --------------------------------------------------------------------- T3


class TestIsTestCommand:
    @pytest.mark.parametrize(
        "command",
        [
            "pytest", "pytest -q tests/test_x.py", "python -m pytest -x",
            "python3 -m unittest discover", "uv run pytest -k foo",
            "poetry run pytest", "npm test", "npm run test:unit", "pnpm test",
            "yarn test --watch=false", "npx vitest run", "npx jest src",
            "vitest run", "jest --ci", "bun test", "go test ./...",
            "go test -v -run TestX ./pkg", "cargo test", "cargo nextest run",
            "mvn test", "./mvnw -q verify", "gradle test", "./gradlew :app:test",
            "rspec spec/models", "bundle exec rspec", "swift test", "make test",
            "tox -e py311", "CI=1 npm test", "env FOO=1 pytest",
            "timeout 600 pytest", "cd web && npm test", "pytest 2>&1 | tail -50",
            "dotnet test", "mix test", "deno test", "xcodebuild test -scheme App",
        ],
    )  # fmt: skip
    def test_detects(self, command):
        assert is_test_command(command)

    @pytest.mark.parametrize(
        "command",
        [None, "", "git status", "npm install", "npm run build", "cargo build",
         "go build ./...", "ls tests", "cat pytest.ini", "make", "python app.py",
         "grep -r pytest .", "mvn package -DskipTests"],
    )  # fmt: skip
    def test_ignores(self, command):
        assert not is_test_command(command)


# (stdout file, stderr file, command, exit code, runner, must-keep strings)
CASES = [
    (
        "pytest_verbose_2_failed.log", None, "pytest -v", 1, "pytest",
        ["Tests: 726 passed, 2 failed, 14 skipped · exit 1",
         "tests/api/test_sessions.py::test_delete_update[case17]",
         "assert 200 == 409", "tests/api/test_sessions.py:88",
         "tests/core/test_cache.py::test_update_list[case40]",
         "ValueError: ttl must be positive", "app/core/cache.py:93",
         "(×30)", "(×12)"],
    ),
    (
        "vitest_1_failed.log", None, "npx vitest run", 1, "vitest",
        ["812 passed, 1 failed, 4 skipped",
         "src/lib/format.test.ts > formatCurrency > handles case 3",
         "expected '1.234,50 €' to be '1 234,50 €'", "src/lib/format.test.ts:42:37"],
    ),
    (
        None, "jest_1_failed.stderr.log", "npm test", 1, "jest",
        ["641 passed, 1 failed, 3 skipped",
         "orders › POST /orders › rejects duplicate idempotency key",
         "Expected: 409", "Received: 201", "src/routes/orders.test.js:56:27"],
    ),
    (
        "go_test_v_1_failed.log", None, "go test -v ./...", 1, "go_test",
        ["243 passed", "TestBucket7/burst_over_limit",
         "bucket_test.go:88: Allow() after burst = true, want false",
         "packages: 9 ok, 1 failed"],
    ),
    (
        "cargo_test_1_failed.log", "cargo_test_1_failed.stderr.log", "cargo test", 101,
        "cargo_test",
        ["309 passed, 1 failed, 10 skipped", "codec::tests::decode_truncated_frame",
         "assertion `left == right` failed: truncated frame must be rejected",
         "core/src/codec.rs:214:9", "unused variable: `retries`",
         "error: test failed, to rerun pass `-p acme-core --lib`"],
    ),
    (
        "maven_1_failed.log", None, "mvn test", 1, "tests",
        ["179 passed, 1 failed", "TaxTest.roundsHalfEven",
         "expected: <10.24> but was: <10.25>", "TaxTest.java:57"],
    ),
]  # fmt: skip


class TestSummarizeTests:
    @pytest.mark.parametrize(
        ("stdout", "stderr", "command", "code", "runner", "keep"),
        CASES,
        ids=[c[0] or c[1] for c in CASES],
    )
    def test_runner_fixture(self, stdout, stderr, command, code, runner, keep):
        response = _bash(
            _log(stdout) if stdout else "", _log(stderr) if stderr else "",
            exit_code=code, extra_key="kept",
        )  # fmt: skip
        shaped = summarize_tests(response, command, T3)
        assert shaped is not None and shaped.rule == runner
        out = shaped.output
        # Same dict shape: every original key kept, only stdout/stderr replaced.
        assert set(out) == set(response) and out["extra_key"] == "kept"
        text = out["stdout"] + "\n" + out["stderr"]
        for needle in keep:
            assert needle in text, needle
        assert out["stdout"].startswith("Tests: ")
        assert shaped.tokens_before == estimate_tokens(
            response["stdout"]
        ) + estimate_tokens(response["stderr"])
        assert shaped.tokens_after <= shaped.tokens_before * 0.3  # ≥70% saved

    def test_all_passed_is_just_the_counts(self):
        response = _bash(_log("pytest_all_passed.log"))
        shaped = summarize_tests(response, "pytest", T3)
        lines = shaped.output["stdout"].splitlines()
        assert lines[0] == "Tests: 9026 passed, 0 failed, 94 skipped"
        assert len(lines) == 2 and lines[1].startswith("[Wardex hooks:")
        assert shaped.tokens_after <= shaped.tokens_before * 0.3

    def test_exit_code_from_first_line(self):
        log = "Exit code 1\n" + _log("pytest_verbose_2_failed.log")
        shaped = summarize_tests(_bash(log), "pytest", T3)
        assert shaped.output["stdout"].startswith("Tests: 726 passed, 2 failed")
        assert "· exit 1" in shaped.output["stdout"].splitlines()[0]

    def test_below_threshold_untouched(self):
        small = "tests/test_a.py F\nFAILED tests/test_a.py::test_x\n=== 1 failed in 0.1s ==="
        assert summarize_tests(_bash(small), "pytest", T3) is None

    def test_not_a_test_log(self):
        build = "\n".join(f"Compiling module_{i} ... done" for i in range(2000))
        assert summarize_tests(_bash(build), "npm test", T3) is None

    def test_pass_with_nonzero_exit_left_alone(self):
        # e.g. a coverage gate failed after all tests passed: don't hide why.
        response = _bash(_log("pytest_all_passed.log"), exit_code=2)
        assert summarize_tests(response, "pytest", T3) is None

    def test_counted_failure_without_detail_left_alone(self):
        log = "\n".join(f"tests/test_m.py::test_{i} PASSED" for i in range(800))
        log += "\n=== 1 failed, 800 passed in 3.0s ==="
        assert summarize_tests(_bash(log), "pytest", T3) is None

    def test_stderr_errors_kept(self):
        response = _bash(
            _log("pytest_verbose_2_failed.log"),
            "INFO starting\nERROR: database connection refused\n  at db.py:12\n"
            "ERROR: database connection refused\n",
        )
        shaped = summarize_tests(response, "pytest", T3)
        assert shaped.output["stderr"].splitlines() == [
            "ERROR: database connection refused  (×2)",
            "  at db.py:12",
        ]

    def test_bad_shapes(self):
        assert summarize_tests("text", "pytest", T3) is None
        assert summarize_tests({"stdout": 1}, "pytest", T3) is None
        log = _log("pytest_verbose_2_failed.log")
        assert summarize_tests(_bash(log, isImage=True), "pytest", T3) is None

    def test_fast(self):
        import time

        response = _bash(_log("pytest_verbose_2_failed.log") * 3)
        start = time.perf_counter()
        summarize_tests(response, "pytest", T3)
        assert time.perf_counter() - start < 0.2


# --------------------------------------------------------------------- T5


def _gh_user(login, i):
    base = f"https://api.github.com/users/{login}"
    return {
        "login": login, "id": 1000 + i, "node_id": f"MDQ6VXNlcj{i:04d}",
        "avatar_url": f"https://avatars.githubusercontent.com/u/{1000 + i}?v=4",
        "gravatar_id": "", "url": base, "html_url": f"https://github.com/{login}",
        "followers_url": f"{base}/followers",
        "following_url": f"{base}/following{{/other_user}}",
        "gists_url": f"{base}/gists{{/gist_id}}",
        "starred_url": f"{base}/starred{{/owner}}{{/repo}}",
        "subscriptions_url": f"{base}/subscriptions",
        "organizations_url": f"{base}/orgs", "repos_url": f"{base}/repos",
        "events_url": f"{base}/events{{/privacy}}",
        "received_events_url": f"{base}/received_events", "type": "User",
        "user_view_type": "public", "site_admin": False,
    }  # fmt: skip


def _gh_issue(i):
    repo = "https://api.github.com/repos/acme/server"
    body = (
        f"### Describe the bug\n\nWhen calling `/v1/chat/completions` with stream=true "
        f"the server drops the final chunk (case {i}).\n\n### Steps\n1. Start server\n"
        "2. Send a long prompt\n3. Observe the missing `[DONE]`\n\n### Logs\n```\n"
        + "INFO stream chunk sent\n" * 12
        + "```\n"
    )
    return {
        "url": f"{repo}/issues/{i}", "repository_url": repo,
        "labels_url": f"{repo}/issues/{i}/labels{{/name}}",
        "comments_url": f"{repo}/issues/{i}/comments",
        "events_url": f"{repo}/issues/{i}/events",
        "html_url": f"https://github.com/acme/server/issues/{i}",
        "id": 2_500_000_000 + i, "node_id": f"I_kwDOLx{i:06d}", "number": i,
        "title": f"Streaming drops final chunk in case {i}",
        "user": _gh_user(f"dev{i % 7}", i),
        "labels": [
            {"id": 7_000_000 + i, "node_id": "LA_kwDO", "url": f"{repo}/labels/bug",
             "name": "bug", "color": "d73a4a", "default": True,
             "description": "Something isn't working"},
            {"id": 7_100_000 + i, "node_id": "LA_kwDP", "url": f"{repo}/labels/api",
             "name": "area/api", "color": "0e8a16", "default": False,
             "description": None},
        ],
        "state": "open", "locked": False,
        "assignee": _gh_user("maintainer", 1) if i % 3 == 0 else None,
        "assignees": [_gh_user("maintainer", 1)] if i % 3 == 0 else [],
        "milestone": None, "comments": i % 5,
        "created_at": f"2026-10-{1 + i % 28:02d}T10:00:00Z",
        "updated_at": f"2026-11-{1 + i % 20:02d}T12:30:00Z", "closed_at": None,
        "author_association": "CONTRIBUTOR", "type": None,
        "active_lock_reason": None,
        "sub_issues_summary": {"total": 0, "completed": 0, "percent_completed": 0},
        "issue_dependencies_summary": {"blocked_by": 0, "total_blocked_by": 0,
                                       "blocking": 0, "total_blocking": 0},
        "body": body,
        "closed_by": None,
        "reactions": {"url": f"{repo}/issues/{i}/reactions", "total_count": 0,
                      "+1": 0, "-1": 0, "laugh": 0, "hooray": 0, "confused": 0,
                      "heart": 0, "rocket": 0, "eyes": 0},
        "timeline_url": f"{repo}/issues/{i}/timeline",
        "performed_via_github_app": None, "state_reason": None,
    }  # fmt: skip


def _gh_list(n=30):
    return json.dumps([_gh_issue(i) for i in range(1, n + 1)], indent=2)


class TestTrimToolOutput:
    def test_github_content_blocks(self):
        response = [{"type": "text", "text": _gh_list()}]
        shaped = trim_tool_output("mcp__github__list_issues", response, T5)
        assert shaped is not None and shaped.rule == "mcp_github"
        assert shaped.tokens_after <= shaped.tokens_before * 0.5
        out = shaped.output
        assert isinstance(out, list) and out[0]["type"] == "text"
        assert out[-1]["text"].startswith("[Wardex hooks: trimmed from ~")
        items = json.loads(out[0]["text"])
        assert len(items) == 30
        first = items[0]
        assert first["number"] == 1
        assert first["title"] == "Streaming drops final chunk in case 1"
        assert first["html_url"] == "https://github.com/acme/server/issues/1"
        assert first["user"] == "dev1" and first["labels"] == ["bug", "area/api"]
        assert first["state"] == "open" and first["created_at"].startswith("2026-10")
        assert first["body"].endswith("…") and len(first["body"]) <= 301
        assert items[2]["assignee"] == "maintainer"
        text = out[0]["text"]
        for gone in ("avatar_url", "node_id", "followers_url", "reactions", "null"):
            assert gone not in text

    def test_dict_and_string_shapes(self):
        data = {"total_count": 30, "items": [_gh_issue(i) for i in range(30)]}
        shaped = trim_tool_output("mcp__github__search_issues", data, T5)
        assert isinstance(shaped.output, dict)
        assert shaped.output["total_count"] == 30
        assert shaped.output["items"][0]["title"].startswith("Streaming")
        assert shaped.tokens_after <= shaped.tokens_before * 0.5

        shaped = trim_tool_output("mcp__github__list_issues", _gh_list(), T5)
        assert isinstance(shaped.output, str)
        assert "Streaming drops final chunk in case 30" in shaped.output

    def test_call_tool_result_shape(self):
        response = {"content": [{"type": "text", "text": _gh_list()}], "isError": False}
        shaped = trim_tool_output("mcp__github__list_issues", response, T5)
        assert set(shaped.output) == {"content", "isError"}
        assert shaped.tokens_after <= shaped.tokens_before * 0.5

    def test_default_profile_keeps_unknown_fields(self):
        rows = [
            {"id": i, "customer": f"c{i}", "amount_cents": 1000 + i,
             "avatar_url": "https://x/a.png", "node_id": "N", "notes": None,
             "meta": {"source": "import", "raw": "x" * 600}}
            for i in range(200)
        ]  # fmt: skip
        shaped = trim_tool_output(
            "mcp__postgres__query", json.dumps(rows, indent=2), T5
        )
        row = json.loads(shaped.output.split("\n[Wardex")[0])[5]
        assert row["customer"] == "c5" and row["amount_cents"] == 1005
        assert "avatar_url" not in row and "notes" not in row
        assert row["meta"]["raw"].endswith("…")

    def test_linear_and_jira_profiles(self):
        linear = {"data": {"issues": {"nodes": [
            {"id": f"uuid-{i}", "identifier": f"ENG-{i}", "title": f"Fix {i}",
             "url": f"https://linear.app/acme/issue/ENG-{i}",
             "state": {"id": "s1", "name": "In Progress", "color": "#f2c94c", "type": "started"},
             "assignee": {"id": "u1", "name": "Ana", "email": "ana@x.dev", "avatarUrl": "https://a"},
             "labels": {"nodes": [{"id": "l1", "name": "bug", "color": "#eb5757"}]},
             "description": "d" * 2000, "sortOrder": -123.5, "boardOrder": 0,
             "subIssueSortOrder": None, "trashed": None, "snoozedUntilAt": None}
            for i in range(40)
        ]}}}  # fmt: skip
        shaped = trim_tool_output("mcp__linear__list_issues", json.dumps(linear), T5)
        node = json.loads(shaped.output.split("\n[Wardex")[0])["data"]["issues"]["nodes"][
            0
        ]
        assert node == {
            "id": "uuid-0", "identifier": "ENG-0", "title": "Fix 0",
            "url": "https://linear.app/acme/issue/ENG-0", "state": "In Progress",
            "assignee": "Ana", "labels": ["bug"], "description": "d" * 300 + "…",
        }  # fmt: skip

        jira = {"total": 50, "issues": [
            {"id": str(i), "key": f"OPS-{i}", "self": "https://jira/rest/api/2/issue/1",
             "expand": "renderedFields,names",
             "fields": {"summary": f"Disk full {i}", "status": {"name": "Open", "self": "x"},
                        "assignee": {"displayName": "Bo", "avatarUrls": {"48x48": "a"}},
                        "customfield_10010": {"x": "y" * 500}, "description": "z" * 1500,
                        "created": "2026-11-01T00:00:00.000+0000"}}
            for i in range(50)
        ]}  # fmt: skip
        shaped = trim_tool_output("mcp__atlassian__jira_search", jira, T5)
        issue = shaped.output["issues"][0]
        assert issue["key"] == "OPS-0" and "self" not in issue
        assert issue["fields"]["summary"] == "Disk full 0"
        assert (
            issue["fields"]["status"] == "Open" and issue["fields"]["assignee"] == "Bo"
        )
        assert "customfield_10010" not in issue["fields"]

    def test_webfetch_text(self):
        nav = "\n".join(f"* [Section {i}](/docs/s{i})" for i in range(40))
        footer = "© 2026 Example Inc. All rights reserved."
        body = "\n\n".join(
            f"## Topic {i}\n\nThe   value   of {i} is   documented here.   " * 3
            for i in range(400)
        )
        page = f"{nav}\n{footer}\n{body}\n{footer}\n{footer}\n{nav}"
        response = {"bytes": len(page), "code": 200, "codeText": "OK",
                    "result": page, "durationMs": 120, "url": "https://example.com/docs"}  # fmt: skip
        shaped = trim_tool_output("WebFetch", response, T5)
        out = shaped.output
        assert set(out) == set(response) and shaped.rule == "webfetch"
        assert "[Section 3]" not in out["result"]  # nav menu dropped
        assert out["result"].count(footer) == 1
        assert out["result"].startswith("© 2026") or "## Topic 0" in out["result"]
        assert "The value of 0 is documented here." in out["result"]
        assert out["result"].rstrip().endswith("tokens]")
        assert shaped.tokens_after <= shaped.tokens_before * 0.5

    @pytest.mark.parametrize(
        "response",
        [
            {"isError": True, "content": [{"type": "text", "text": "x" * 40000}]},
            [{"type": "text", "text": json.dumps({"error": "rate limited", "detail": "x" * 40000})}],
            "Error: upstream 502 " + "x" * 40000,
            {"code": 404, "codeText": "Not Found", "result": "x" * 40000},
        ],
    )  # fmt: skip
    def test_errors_never_trimmed(self, response):
        assert trim_tool_output("mcp__github__get_issue", response, T5) is None

    def test_small_and_other_tools_untouched(self):
        small = [{"type": "text", "text": json.dumps([_gh_issue(1)])}]
        assert trim_tool_output("mcp__github__list_issues", small, T5) is None
        assert trim_tool_output("Read", _gh_list(), T5) is None

    def test_custom_profile(self):
        config = {**T5, "profiles": {"list_issues": {"keep": ["number", "title"]}}}
        shaped = trim_tool_output("mcp__github__list_issues", _gh_list(), config)
        items = json.loads(shaped.output.split("\n[Wardex")[0])
        assert items[0] == {
            "number": 1,
            "title": "Streaming drops final chunk in case 1",
        }


# ---------------------------------------------------------------- dispatcher


def _settings(**features):
    return AgentHooksSettings.from_dict(
        {"enabled": True, "features": {k: {"mode": v} for k, v in features.items()}}
    )


def _post(tool, tool_input, response):
    return {
        "hook_event_name": "PostToolUse", "tool_name": tool, "session_id": "s1",
        "tool_use_id": "toolu_9", "tool_input": tool_input, "tool_response": response,
    }  # fmt: skip


class TestDispatch:
    def _pytest_payload(self):
        return _post(
            "Bash", {"command": "pytest -v"},
            _bash(_log("pytest_verbose_2_failed.log")),
        )  # fmt: skip

    def test_test_summary_on(self, tmp_path):
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "PostToolUse", self._pytest_payload(),
            _settings(test_summary="on"),
        )  # fmt: skip
        out = result.response["hookSpecificOutput"]
        assert out["hookEventName"] == "PostToolUse"
        updated = out["updatedToolOutput"]
        assert set(updated) == {"stdout", "stderr", "interrupted", "isImage"}
        assert updated["stdout"].startswith("Tests: 726 passed, 2 failed")
        raw = tmp_path / "s1" / "toolu_9.log"
        assert f"full log: {raw}" in updated["stdout"] and raw.exists()
        record = result.records[0]
        assert (record.feature, record.mode, record.decision) == (
            "test_summary", "on", "summarize",
        )  # fmt: skip
        assert record.tokens_after <= record.tokens_before * 0.3

    def test_test_summary_shadow_measures_only(self, tmp_path):
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "PostToolUse", self._pytest_payload(),
            _settings(test_summary="shadow", output_compress="off"),
        )  # fmt: skip
        assert result.response == {}
        assert [(r.feature, r.mode, r.decision) for r in result.records] == [
            ("test_summary", "shadow", "summarize"),
        ]
        assert not (tmp_path / "s1").exists()

    def test_codex_measured_only(self, tmp_path):
        payload = self._pytest_payload()
        payload["tool_name"] = "shell"
        payload["tool_input"] = {"command": ["bash", "-lc", "pytest -v"]}
        result = Dispatcher(tmp_path).dispatch(
            "codex", "PostToolUse", payload,
            _settings(test_summary="on", output_compress="off"),
        )  # fmt: skip
        assert result.response == {}
        record = result.records[0]
        assert (record.feature, record.mode, record.decision) == (
            "test_summary", "shadow", "summarize",
        )  # fmt: skip

    def test_mcp_trim_on(self, tmp_path):
        payload = _post(
            "mcp__github__list_issues", {"repo": "acme/server"},
            [{"type": "text", "text": _gh_list()}],
        )  # fmt: skip
        result = Dispatcher(tmp_path).dispatch(
            "claude_code", "PostToolUse", payload, _settings(mcp_trim="on")
        )
        out = result.response["hookSpecificOutput"]
        assert isinstance(out["updatedToolOutput"], list)
        assert json.loads(out["updatedToolOutput"][0]["text"])[0]["number"] == 1
        record = result.records[0]
        assert (record.feature, record.decision) == ("mcp_trim", "trim")
        assert record.tokens_after <= record.tokens_before * 0.5

    def test_mcp_trim_shadow_and_codex(self, tmp_path):
        payload = _post(
            "mcp__github__list_issues", {}, [{"type": "text", "text": _gh_list()}]
        )
        shadow = Dispatcher(tmp_path).dispatch(
            "claude_code", "PostToolUse", payload, _settings(mcp_trim="shadow")
        )
        assert shadow.response == {} and shadow.records[0].decision == "trim"
        codex = Dispatcher(tmp_path).dispatch(
            "codex", "PostToolUse", payload, _settings(mcp_trim="on")
        )
        assert codex.response == {} and codex.records[0].mode == "shadow"
