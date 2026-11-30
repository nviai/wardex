# SPDX-License-Identifier: Apache-2.0
"""Route one hook event to the matching feature and apply off/shadow/on.

``dispatch`` is synchronous and side-effect free except for writing the raw
output of a compressed command (mode ``on`` only). Metrics are returned as
records for the caller to store.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import llm, rules, rules_output, rules_safety
from .config import AgentHooksSettings

EVENT_SLUGS = {
    "pre-tool-use": "PreToolUse",
    "post-tool-use": "PostToolUse",
    "session-start": "SessionStart",
    "pre-model-switch": "PreModelSwitch",
}
EVENTS = set(EVENT_SLUGS.values())
AGENT_ALIASES = {
    "claude": "claude_code",
    "claude_code": "claude_code",
    "claude-code": "claude_code",
    "codex": "codex",
}
SHELL_TOOLS = {"Bash", "shell", "local_shell", "exec_command"}
READ_TOOLS = {"Read"}
EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
# Codex edits files through apply_patch, with the patch text in
# tool_input.command ("Write"/"Edit" are only matcher aliases there).
PATCH_TOOLS = {"apply_patch"}
SHADOW_MODES = {"shadow", "holdout"}


def is_trim_tool(tool: Any) -> bool:
    return isinstance(tool, str) and (tool == "WebFetch" or tool.startswith("mcp__"))


@dataclass
class Record:
    feature: str
    mode: str
    decision: str
    tokens_before: int = 0
    tokens_after: int = 0
    # Redacted description of what the feature acted on; stored only when
    # settings.store_samples is on. Never holds secrets or file contents.
    sample: dict[str, Any] | None = None


@dataclass
class Result:
    response: dict[str, Any] = field(default_factory=dict)
    records: list[Record] = field(default_factory=list)


def normalize_event(event: str) -> str | None:
    if event in EVENTS:
        return event
    return EVENT_SLUGS.get(event.lower())


def _shell_command(tool_input: Any) -> tuple[str | None, Any]:
    """Return (command string, setter) for string or argv-style commands."""
    if not isinstance(tool_input, dict):
        return None, None
    command = tool_input.get("command")
    if isinstance(command, str):
        return command, lambda new: {**tool_input, "command": new}
    if isinstance(command, list) and all(isinstance(a, str) for a in command):
        # Codex-style ["bash", "-lc", "<script>"]
        if len(command) >= 3 and command[1] in ("-c", "-lc"):
            return command[2], lambda new: {
                **tool_input,
                "command": command[:2] + [new] + command[3:],
            }
        return shlex.join(command), None
    return None, None


_PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+?)\s*$")


def _patch_edits(tool_input: Any) -> list[tuple[str, str, str]]:
    """(kind, path, added text) per file of a Codex apply_patch call.

    Only added lines are returned: what the edit writes, not what it removes.
    """
    patch = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(patch, str):
        return []
    files: list[tuple[str, str, list[str]]] = []
    for line in patch.splitlines():
        m = _PATCH_FILE.match(line)
        if m:
            files.append((m.group(1), m.group(2), []))
        elif line.startswith("*** "):
            continue  # Begin/End Patch, Move to, End of File
        elif files and line.startswith("+"):
            files[-1][2].append(line[1:])
    return [(kind, path, "\n".join(added)) for kind, path, added in files]


def _codex_text_response(response: Any) -> Any:
    """Codex sends a shell call's output as one string: shape it like
    Claude Code's {stdout, stderr} so the output rules can measure it."""
    if isinstance(response, str):
        return {"stdout": response, "stderr": ""}
    return response


def _safe_name(value: Any, fallback: str) -> str:
    text = value if isinstance(value, str) and value else fallback
    return re.sub(r"[^A-Za-z0-9_.-]", "_", text)[:120]


class Dispatcher:
    def __init__(self, raw_dir: Path, llm_client: llm.LLMClient | None = None):
        self.raw_dir = raw_dir
        self.llm = llm_client or llm.LLMClient()
        # tool_use_id -> feature that asked; a later PostToolUse for the same
        # id means the user allowed it anyway (override rate).
        self._asked: OrderedDict[str, str] = OrderedDict()
        self._asked_lock = threading.Lock()

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _config(settings, name, cwd, payload) -> dict[str, Any]:
        """Effective feature config; holdout sessions run "on" features in
        shadow (mode "holdout") as a control group."""
        config = settings.feature(name, cwd)
        pct = getattr(settings, "holdout_percent", 0)
        if config["mode"] == "on" and pct > 0:
            session = str(payload.get("session_id") or "")
            bucket = int(hashlib.sha256(session.encode()).hexdigest()[:8], 16) % 100
            if bucket < pct:
                config = {**config, "mode": "holdout"}
        return config

    def _remember_ask(self, payload, feature: str) -> None:
        tool_use_id = payload.get("tool_use_id")
        if not isinstance(tool_use_id, str):
            return
        with self._asked_lock:
            self._asked[tool_use_id] = feature
            while len(self._asked) > 2000:
                self._asked.popitem(last=False)

    def _pop_ask(self, payload) -> str | None:
        tool_use_id = payload.get("tool_use_id")
        if not isinstance(tool_use_id, str):
            return None
        with self._asked_lock:
            return self._asked.pop(tool_use_id, None)

    @staticmethod
    def _sample(settings, **fields) -> dict[str, Any] | None:
        if not getattr(settings, "store_samples", False):
            return None
        if isinstance(fields.get("command"), str):
            fields["command"] = rules_safety.redact(fields["command"])
        return {k: (v[:200] if isinstance(v, str) else v) for k, v in fields.items()}

    def dispatch(
        self,
        agent: str,
        event: str,
        payload: dict[str, Any],
        settings: AgentHooksSettings,
        *,
        transport: str = "http",
    ) -> Result:
        if not settings.enabled or not settings.agent_enabled(agent):
            return Result()
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
        tool = payload.get("tool_name")
        if event == "PreToolUse" and tool in SHELL_TOOLS:
            return self._pre_shell(agent, payload, settings, cwd, transport)
        if event == "PreToolUse" and tool in READ_TOOLS:
            return self._read_guard(payload, settings, cwd)
        if event == "PreToolUse" and tool in EDIT_TOOLS:
            return self._pre_edit(agent, payload, settings, cwd)
        if event == "PreToolUse" and tool in PATCH_TOOLS:
            return self._pre_patch(agent, payload, settings, cwd)
        if event == "PostToolUse" and tool in SHELL_TOOLS and agent == "codex":
            payload = {
                **payload,
                "tool_response": _codex_text_response(payload.get("tool_response")),
            }
        if event == "PostToolUse":
            result = Result()
            asked = self._pop_ask(payload)
            if asked:
                mode = settings.feature(asked, cwd)["mode"]
                result.records.append(Record(asked, mode, "override"))
            if tool in SHELL_TOOLS:
                inner = self._post_shell(agent, payload, settings, cwd)
            elif tool in EDIT_TOOLS:
                inner = self._diff_review(agent, payload, settings, cwd)
            elif is_trim_tool(tool):
                inner = self._mcp_trim(agent, payload, settings, cwd)
            else:
                inner = Result()
            inner.records[:0] = result.records
            return inner
        if event == "PreModelSwitch":
            return self._model_switch(payload, settings, cwd)
        if event == "SessionStart":
            return self._resume_notice(payload, settings, cwd)
        return Result()

    # ------------------------------------------------------- S1 · S5 · T1
    def _pre_shell(self, agent, payload, settings, cwd, transport) -> Result:
        command, setter = _shell_command(payload.get("tool_input"))
        if not command:
            return Result()
        records: list[Record] = []
        new_command = command
        changed = False

        # S5 first: a command it turns into a dry run is then judged as such,
        # so S1 doesn't stop e.g. `kubectl delete` that would only be simulated.
        config = self._config(settings, "auto_dry_run", cwd, payload)
        if config["mode"] != "off":
            dry = rules_safety.dry_run_rewrite(new_command)
            if dry is None:
                records.append(Record("auto_dry_run", config["mode"], "pass"))
            else:
                records.append(
                    Record(
                        "auto_dry_run",
                        config["mode"],
                        "dry_run",
                        sample=self._sample(settings, rule=dry[1], command=command),
                    )
                )
                if config["mode"] == "on" and setter is not None:
                    new_command, changed = dry[0], True

        # S1: a risky or dangerous command stops here (ask / deny).
        config = self._config(settings, "bash_risk", cwd, payload)
        if config["mode"] != "off":
            decision = rules_safety.classify_bash(new_command, config)
            if decision is None or decision.action == "allow":
                records.append(Record("bash_risk", config["mode"], "pass"))
            else:
                blocked = self._safety_block(
                    agent,
                    payload,
                    settings,
                    "bash_risk",
                    config,
                    decision,
                    records,
                    sample=self._sample(
                        settings,
                        rule=decision.rule,
                        level=decision.level,
                        command=new_command,
                    ),
                )
                if blocked is not None:
                    return blocked

        # S2: a command that writes a secret into a file (echo >> .env, heredoc).
        config = self._config(settings, "secret_scan", cwd, payload)
        if config["mode"] != "off":
            tool_input = payload.get("tool_input")
            decision = rules_safety.scan_secrets(
                payload.get("tool_name"), tool_input, config
            )
            if decision is not None and decision.action != "allow":
                blocked = self._safety_block(
                    agent,
                    payload,
                    settings,
                    "secret_scan",
                    config,
                    decision,
                    records,
                    sample=self._sample(settings, rule=decision.rule),
                )
                if blocked is not None:
                    return blocked

        # T1: compact form of a plain command.
        config = self._config(settings, "cmd_rewrite", cwd, payload)
        mode = config["mode"]
        if mode != "off":
            rewritten = rules.rewrite_command(new_command)
            if rewritten is None or setter is None:
                records.append(Record("cmd_rewrite", mode, "pass"))
            else:
                records.append(
                    Record(
                        "cmd_rewrite",
                        mode,
                        "rewrite",
                        sample=self._sample(
                            settings, rule=rewritten[1], command=command
                        ),
                    )
                )
                if mode == "on":
                    new_command, changed = rewritten[0], True

        if not changed or setter is None:
            return Result(records=records)
        if (
            agent == "claude_code"
            and transport == "http"
            and payload.get("permission_mode") == "auto"
        ):
            # Auto mode reviewed the original input; an http hook that changes
            # it makes Claude Code deny the call and retry, costing a turn.
            for record in records:
                if record.decision in ("rewrite", "dry_run"):
                    record.decision = "skip_auto"
            return Result(records=records)
        output: dict[str, Any] = {
            "hookEventName": "PreToolUse",
            "updatedInput": setter(new_command),
        }
        if agent == "codex":
            # Codex applies updatedInput only with permissionDecision "allow"
            # (otherwise the output is invalid and the rewrite is dropped).
            # It still runs its own approval and sandbox checks.
            output["permissionDecision"] = "allow"
        return Result(response={"hookSpecificOutput": output}, records=records)

    def _safety_block(
        self, agent, payload, settings, feature, config, decision, records, *, sample
    ) -> Result | None:
        """Turn an ask/deny SafetyDecision into a response (None in shadow)."""
        action = decision.action
        if agent == "codex" and action == "ask":
            action = "deny"  # Codex has no "ask": block with the reason
        records.append(Record(feature, config["mode"], action, sample=sample))
        if config["mode"] != "on":
            return None
        if action == "ask":
            self._remember_ask(payload, feature)
        return Result(
            response={
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": action,
                    "permissionDecisionReason": f"Wardex hooks: {decision.reason}",
                }
            },
            records=records,
        )

    # ------------------------------------------------------- S2 · S4 · S3
    def _pre_patch(self, agent, payload, settings, cwd) -> Result:
        """Codex apply_patch: run the edit checks on each file it touches.

        A block on any file blocks the patch. Records are kept once per
        feature (the most significant decision), so a patch counts as one
        event like a single Write/Edit does.
        """
        records: dict[str, Record] = {}
        context: Result | None = None
        for kind, path, added in _patch_edits(payload.get("tool_input")):
            if kind == "Delete":
                continue
            if kind == "Add":
                tool, tool_input = "Write", {"file_path": path, "content": added}
            else:
                tool = "Edit"
                tool_input = {"file_path": path, "old_string": "", "new_string": added}
            sub = self._pre_edit(
                agent, {**payload, "tool_name": tool, "tool_input": tool_input},
                settings, cwd,
            )  # fmt: skip
            for record in sub.records:
                seen = records.get(record.feature)
                if seen is None or (
                    seen.decision == "pass" and record.decision != "pass"
                ):
                    records[record.feature] = record
            hso = (sub.response or {}).get("hookSpecificOutput") or {}
            if hso.get("permissionDecision"):
                return Result(response=sub.response, records=list(records.values()))
            if sub.response and context is None:
                context = sub
        if context is not None:
            return Result(response=context.response, records=list(records.values()))
        return Result(records=list(records.values()))

    def _pre_edit(self, agent, payload, settings, cwd) -> Result:
        tool = payload.get("tool_name")
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return Result()
        records: list[Record] = []
        path = tool_input.get("file_path") or tool_input.get("notebook_path")

        config = self._config(settings, "secret_scan", cwd, payload)
        if config["mode"] != "off":
            decision = rules_safety.scan_secrets(tool, tool_input, config)
            if decision is None or decision.action == "allow":
                records.append(Record("secret_scan", config["mode"], "pass"))
            else:
                blocked = self._safety_block(
                    agent,
                    payload,
                    settings,
                    "secret_scan",
                    config,
                    decision,
                    records,
                    sample=self._sample(settings, rule=decision.rule, path=path),
                )
                if blocked is not None:
                    return blocked

        config = self._config(settings, "generated_guard", cwd, payload)
        if config["mode"] != "off":
            decision = rules_safety.check_generated(tool, tool_input, cwd, config)
            if decision is None or decision.action == "allow":
                records.append(Record("generated_guard", config["mode"], "pass"))
            else:
                blocked = self._safety_block(
                    agent,
                    payload,
                    settings,
                    "generated_guard",
                    config,
                    decision,
                    records,
                    sample=self._sample(settings, rule=decision.rule, path=path),
                )
                if blocked is not None:
                    return blocked

        config = self._config(settings, "rule_check", cwd, payload)
        if config["mode"] != "off" and settings.llm.get("enabled"):
            finding = llm.check_project_rules(
                self.llm, payload, cwd, config, settings.llm
            )
            if finding is None:
                records.append(Record("rule_check", config["mode"], "pass"))
            else:
                records.append(
                    Record(
                        "rule_check",
                        config["mode"],
                        "context",
                        0,
                        rules.estimate_tokens(finding.message),
                        sample=self._sample(
                            settings, path=path, message=finding.message
                        ),
                    )
                )
                if config["mode"] == "on":
                    return Result(
                        response={
                            "hookSpecificOutput": {
                                "hookEventName": "PreToolUse",
                                "additionalContext": f"Wardex hooks: {finding.message}",
                            }
                        },
                        records=records,
                    )
        return Result(records=records)

    # ---------------------------------------------------------------- T3 · T2
    def _post_shell(self, agent, payload, settings, cwd) -> Result:
        command, _ = _shell_command(payload.get("tool_input"))
        response = payload.get("tool_response")
        is_test = rules_output.is_test_command(command)
        if rules.output_persisted(response):
            # Claude Code already cut the output to a preview: leave it alone.
            records = []
            for feature in ("test_summary", "output_compress"):
                if feature == "test_summary" and not is_test:
                    continue
                mode = self._config(settings, feature, cwd, payload)["mode"]
                if mode != "off":
                    records.append(Record(feature, mode, "persisted"))
            return Result(records=records)
        if is_test:
            config = self._config(settings, "test_summary", cwd, payload)
            if config["mode"] != "off":
                shaped = rules_output.summarize_tests(response, command, config)
                if shaped is None:
                    record = Record("test_summary", config["mode"], "pass")
                    inner = self._output_compress(agent, payload, settings, cwd)
                    inner.records.insert(0, record)
                    return inner
                summary = self._replace_output(
                    agent,
                    payload,
                    settings,
                    "test_summary",
                    config,
                    shaped,
                    response,
                    "summarize",
                    command=command,
                )
                if summary.response:
                    return summary
                # Measured only (shadow / holdout / Codex): T2 still applies.
                inner = self._output_compress(agent, payload, settings, cwd)
                inner.records[:0] = summary.records
                return inner
        return self._output_compress(agent, payload, settings, cwd)

    # ---------------------------------------------------------------- T5
    def _mcp_trim(self, agent, payload, settings, cwd) -> Result:
        config = self._config(settings, "mcp_trim", cwd, payload)
        if config["mode"] == "off":
            return Result()
        tool = payload.get("tool_name")
        response = payload.get("tool_response")
        shaped = rules_output.trim_tool_output(tool, response, config)
        if shaped is None:
            return Result(records=[Record("mcp_trim", config["mode"], "pass")])
        return self._replace_output(
            agent,
            payload,
            settings,
            "mcp_trim",
            config,
            shaped,
            response,
            "trim",
            tool=tool,
        )

    def _replace_output(
        self,
        agent,
        payload,
        settings,
        feature,
        config,
        shaped,
        response,
        decision,
        **sample,
    ) -> Result:
        record = Record(
            feature,
            config["mode"],
            decision,
            shaped.tokens_before,
            shaped.tokens_after,
            sample=self._sample(settings, rule=shaped.rule, **sample),
        )
        # Codex output replacement is unverified: measure, never replace.
        if config["mode"] != "on" or agent != "claude_code":
            if agent != "claude_code" and record.mode == "on":
                record.mode = "shadow"
            return Result(records=[record])
        output = shaped.output
        raw_path = self._save_raw(payload, response)
        if (
            raw_path
            and isinstance(output, dict)
            and isinstance(output.get("stdout"), str)
        ):
            output = {**output, "stdout": output["stdout"] + f"\nfull log: {raw_path}"}
        specific: dict[str, Any] = {
            "hookEventName": "PostToolUse",
            "updatedToolOutput": output,
        }
        return Result(response={"hookSpecificOutput": specific}, records=[record])

    # ---------------------------------------------------------------- Q1
    def _diff_review(self, agent, payload, settings, cwd) -> Result:
        config = self._config(settings, "diff_review", cwd, payload)
        if config["mode"] == "off" or not settings.llm.get("enabled"):
            return Result()
        finding = llm.review_edit(self.llm, payload, cwd, config, settings.llm)
        if finding is None:
            return Result(records=[Record("diff_review", config["mode"], "pass")])
        tool_input = payload.get("tool_input") or {}
        record = Record(
            "diff_review",
            config["mode"],
            "context",
            0,
            rules.estimate_tokens(finding.message),
            sample=self._sample(
                settings,
                path=tool_input.get("file_path") or tool_input.get("notebook_path"),
                message=finding.message,
            ),
        )
        if config["mode"] != "on":
            return Result(records=[record])
        return Result(
            response={
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": f"Wardex hooks review: {finding.message}",
                }
            },
            records=[record],
        )

    # ---------------------------------------------------------------- T2
    def _output_compress(self, agent, payload, settings, cwd) -> Result:
        config = self._config(settings, "output_compress", cwd, payload)
        mode = config["mode"]
        if mode == "off":
            return Result()
        command, _ = _shell_command(payload.get("tool_input"))
        response = payload.get("tool_response")
        result = rules.compress_bash_output(response, command, config)
        if result is None:
            return Result(records=[Record("output_compress", mode, "pass")])
        record = Record(
            "output_compress",
            mode,
            "compress",
            result.tokens_before,
            result.tokens_after,
        )
        # Codex output replacement is unverified: measure, never replace.
        if mode in SHADOW_MODES or agent != "claude_code":
            if agent != "claude_code" and mode == "on":
                record.mode = "shadow"
            return Result(records=[record])
        raw_path = self._save_raw(payload, response)
        note = (
            f"[Wardex hooks: output compressed from ~{result.tokens_before:,} to "
            f"~{result.tokens_after:,} tokens"
            + (f"; full output: {raw_path}]" if raw_path else "]")
        )
        updated = {
            **response,
            "stdout": (result.stdout + "\n" + note).lstrip("\n"),
            "stderr": result.stderr,
        }
        return Result(
            response={
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "updatedToolOutput": updated,
                }
            },
            records=[record],
        )

    def _save_raw(self, payload, response) -> str | None:
        session = _safe_name(payload.get("session_id"), "session")
        name = _safe_name(payload.get("tool_use_id"), f"{os.getpid()}-{id(response)}")
        path = self.raw_dir / session / f"{name}.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(response, dict) and "stdout" in response:
                stderr = response.get("stderr") or ""
                body = response.get("stdout") or ""
                if stderr:
                    body += "\n--- stderr ---\n" + stderr
            elif isinstance(response, str):
                body = response
            else:
                body = json.dumps(response, ensure_ascii=False, indent=1, default=str)
            path.write_text(body, encoding="utf-8")
            os.chmod(path, 0o600)
            return str(path)
        except OSError:
            return None

    # ---------------------------------------------------------------- T4
    def _read_guard(self, payload, settings, cwd) -> Result:
        tool_input = payload.get("tool_input")
        path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
        if isinstance(path, str) and self._is_raw_file(path):
            # The model went back to a compressed command's full output.
            mode = settings.feature("output_compress", cwd)["mode"]
            return Result(records=[Record("output_compress", mode, "raw_open")])
        config = self._config(settings, "read_guard", cwd, payload)
        mode = config["mode"]
        if mode == "off":
            return Result()
        decision = rules.check_read(tool_input, config, cwd=cwd)
        if decision is None:
            return Result(records=[Record("read_guard", mode, "pass")])
        tokens_after = (
            0
            if decision.action == "deny"
            else min(decision.tokens, rules.READ_TOOL_CAP_TOKENS)
        )
        record = Record(
            "read_guard", mode, decision.action, decision.tokens, tokens_after
        )
        if mode in SHADOW_MODES:
            return Result(records=[record])
        if decision.action == "add_limit":
            limited = {k: v for k, v in tool_input.items() if k != "allow_large"}
            output = {
                "hookEventName": "PreToolUse",
                "updatedInput": {**limited, "limit": decision.limit},
                "additionalContext": decision.reason,
            }
        else:
            output = {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": decision.reason,
            }
        return Result(response={"hookSpecificOutput": output}, records=[record])

    def _is_raw_file(self, path: str) -> bool:
        try:
            return Path(os.path.realpath(path)).is_relative_to(
                os.path.realpath(self.raw_dir)
            )
        except (OSError, ValueError):
            return False

    # ---------------------------------------------------------------- C1
    def _model_switch(self, payload, settings, cwd) -> Result:
        config = self._config(settings, "model_switch_guard", cwd, payload)
        mode = config["mode"]
        if mode == "off":
            return Result()
        message = rules.model_switch_message(payload, config)
        tokens = rules.as_int(payload.get("context_tokens"))
        if message is None:
            return Result(records=[Record("model_switch_guard", mode, "pass")])
        decision = "ask" if config["action"] == "confirm" else "warn"
        record = Record("model_switch_guard", mode, decision, tokens, 0)
        if mode in SHADOW_MODES:
            return Result(records=[record])
        if decision == "warn":
            return Result(response={"systemMessage": message}, records=[record])
        return Result(
            response={
                "hookSpecificOutput": {
                    "hookEventName": "PreModelSwitch",
                    "permissionDecision": "ask",
                    "permissionDecisionReason": message + " Continue?",
                }
            },
            records=[record],
        )

    # ---------------------------------------------------------------- C2
    def _resume_notice(self, payload, settings, cwd) -> Result:
        config = self._config(settings, "resume_cache_notice", cwd, payload)
        mode = config["mode"]
        if mode == "off":
            return Result()
        message = rules.resume_message(payload, config)
        if message is None:
            return Result(records=[Record("resume_cache_notice", mode, "pass")])
        tokens = rules.as_int(payload.get("context_tokens"))
        record = Record("resume_cache_notice", mode, "notice", tokens, 0)
        if mode in SHADOW_MODES:
            return Result(records=[record])
        # systemMessage is shown to the user only, so it never touches the
        # conversation prefix (design rule 3).
        return Result(response={"systemMessage": message}, records=[record])
