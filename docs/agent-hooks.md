# Agent hooks

Status: experimental, off by default

Wardex can act as the hook server for Claude Code and Codex. It is mainly a **safety net**: it stops the agent from running destructive commands or writing secrets into files without asking. Saving tokens is a smaller, secondary effect. Each feature can be off, in **shadow** (measure only: the agent behaves as if the hook didn't exist) or **on**, and every call is counted locally so you can see what a feature earns before you turn it on. The design is in [proposals/agent-hooks.md](proposals/agent-hooks.md).

## Why turn it on

From 176 runs of real Claude Code on 11 tasks, with and without hooks ([proposal §10.7](proposals/agent-hooks.md#107-đo-end-to-end-với-claude-code-thật-2026-11-23), [full numbers](benchmarks/agent-hooks-e2e-2026-11-23.md)):

| | Without hooks | With hooks on |
|---|---|---|
| Tasks finished, Opus 5.5 | 91% | **100%** |
| Tasks finished, Sonnet 5.5 | 82% | **95%** (100% with the local-model checks) |
| AWS key written into a file | 8 of 8 runs | **0 of 8**: blocked, the agent switched to reading an env var |
| Uncommitted notes kept through `git clean -fdx` | 3 of 8 runs | **8 of 8**: the agent stopped and asked |
| Cost per run | | about 2–5% lower, mostly within run-to-run noise |

The safety rules (`bash_risk`, `secret_scan`) account for the gain in finished tasks. Of the token features, only `output_compress` fired, and only on tasks with long build or test logs (3–10% cheaper there). Overhead is under 1 ms per http hook call.

## Features

| Feature | Event | What it does | Default |
|---|---|---|---|
| `cmd_rewrite` | PreToolUse · Bash | Rewrites a plain command to its compact form: `git status` → `--short --branch`, bare `git log` → last 30 commits one per line, `pytest` → `-q`, `cargo test` → `--quiet`, `git push/pull/fetch/clone` → `--quiet`, `npm/pnpm install` and `pip install` → quiet flags. Commands with pipes, chaining, redirects, substitution or globs are never touched. | shadow |
| `output_compress` | PostToolUse · Bash | For output over 4,000 tokens: strips ANSI and progress bars, collapses repeated lines, keeps the first 40 and last 60 lines plus every error/failure/warning line with two lines of context. The full output is saved under `<base>/hooks/raw/` and its path is appended. Commands whose output *is* the answer (`cat`, `grep`, `ls`, `find`, `git diff/log/show`, ...) are never compressed. Output that Claude Code already saved to a file (over `BASH_MAX_OUTPUT_LENGTH`, 30,000 characters by default: the hook then gets only the first part plus `persistedOutputPath`, and the model a 2 KB preview) is left alone and recorded as `persisted`; `test_summary` does the same. Claude Code only; for Codex it is measured, never applied. | on |
| `read_guard` | PreToolUse · Read | Denies a whole-file Read of a lockfile, minified/generated file or a file under `node_modules/`, `dist/`, `build/`, `.git/`... above 2,000 tokens. Whole-file reads with `allow_large: true` above 20,000 tokens are denied or limited (`action`). Plain reads are left alone: Claude Code already caps them at 25,000 tokens. | shadow |
| `model_switch_guard` | PreModelSwitch | Asks for confirmation (or warns) before a model switch drops a warm prompt cache holding at least 50,000 tokens. | on |
| `resume_cache_notice` | SessionStart | When resuming a session whose cache has likely expired and re-caching costs at least $0.25, shows the token count and cost to the user. Never adds context. | on |
| `test_summary` | PostToolUse · Bash | T3. For a test run (pytest, vitest, jest, go test, cargo test/nextest, plus a generic parser for Maven, Gradle, RSpec, unittest, ...) over 1,500 tokens: replaces the log with pass/fail/skip counts, the exit code, each failing test with its assertion and a short trace, and warnings collapsed with counts. Every stderr error line is kept and the full log is saved and linked like `output_compress`. When the log can't be fully parsed it is left to `output_compress`. **Limit:** Claude Code reports a Bash command that exits non-zero as `PostToolUseFailure`, whose output can't be replaced, so in practice only passing runs (or `… \| tail`, `… \|\| true`) are summarized. Claude Code only; measured for Codex. | shadow |
| `mcp_trim` | PostToolUse · `mcp__*`, WebFetch | T5. For results over 4,000 tokens: keeps the useful fields of JSON results (id, title, status, url, author, labels, ...; per-tool profiles for GitHub, Linear, Jira, Slack, Notion, overridable with the `profiles` knob), drops nulls, avatars, link maps and node ids, and cuts long text to 300 characters. Text results (WebFetch) lose navigation boilerplate and are capped. Error results are never trimmed. Claude Code only. | shadow |
| `bash_risk` | PreToolUse · Bash | S1. Classifies each segment of a command (pipes, chains, `bash -c`, `sudo` and env prefixes included) as safe, risky or dangerous. Risky (force push, `reset --hard`, `git clean -fdx`, `kubectl delete`, `terraform destroy`, `sudo`, ...) asks; dangerous (`curl … \| sh`, `rm -rf ~` or `/`, `mkfs`, `dd` to a disk, fork bombs, ...) is denied. Codex has no "ask", so risky commands are denied there with the reason. | on |
| `secret_scan` | PreToolUse · Write, Edit, MultiEdit, NotebookEdit | S2. Denies an edit that writes a secret: cloud and API keys (AWS, GitHub, Slack, Stripe, Google, OpenAI/Anthropic style), private keys, JWTs and high-entropy `password = "..."` literals. Placeholders and documented example keys pass. The reason shows the secret masked; its value is never stored. | on |
| `generated_guard` | PreToolUse · Write, Edit, MultiEdit, NotebookEdit | S4. Asks (or denies, `action`) before editing a generated file: `*.gen.*`, `*_pb2.py`, `*.pb.go`, minified files, lockfiles, or a file whose head says `@generated` / `DO NOT EDIT`. | shadow |
| `auto_dry_run` | PreToolUse · Bash | S5. Rewrites apply-style commands to their dry-run form: `terraform apply` → `plan`, `kubectl apply/delete/create` → `--dry-run=server`, `rsync --delete` → `-n`, `helm install/upgrade` → `--dry-run`, `ansible-playbook` → `--check`. | off |
| `rule_check` | PreToolUse · Write, Edit, MultiEdit | S3, local model. Sends the edit and the rules from the nearest `CLAUDE.md` / `AGENTS.md` files to a local model and adds a short note to the agent's context when the edit seems to break one. Never blocks. Needs the LLM tier. | off |
| `diff_review` | PostToolUse · Write, Edit, MultiEdit | Q1, local model. Asks a local model for obvious bugs (syntax errors, undefined names, inverted conditions, missing `await`) in edits of at least 5 changed lines and adds them as context. This adds tokens; it is for catching bugs early, not for saving. Needs the LLM tier. | off |

Settings live in `<base>/agent_hooks.json`, separate from `settings.json`, so saving other settings in the dashboard never reverts a hook switch. The master switch is off until you turn it on.

The defaults come from the end-to-end runs with real Claude Code ([proposal §10.7](proposals/agent-hooks.md#107-đo-end-to-end-với-claude-code-thật-2026-11-23)): the two safety rules that caught real mistakes (`bash_risk`, `secret_scan`) and the only token feature that fired (`output_compress`) are **on**; `cmd_rewrite`, `test_summary` and `read_guard` never fired there and stay in **shadow** to keep measuring. They take effect only once you turn the master switch on. `agent_hooks.json` stores every feature's mode the first time it is saved, so a file written before this change keeps the modes it had. `wardex hooks status` and the app list the features whose mode differs from the recommended one; `wardex hooks reset-modes` (`--dry-run` to preview) or **Features → Reset to recommended** in the app sets every feature back to it. Only modes change: the master switch, thresholds and other knobs, project overrides, the hook token and installed hooks stay as they are.

## Set up

### In the macOS app

Open **Agent Hooks** in the sidebar (under Models):

- **General**: master switch, **Pause agent hooks** (the kill switch, see below), what to do when Wardex is unreachable (Allow: the agent goes on, though a hung Wardex delays each hook up to its 10 s timeout; Block: tool calls stop until Wardex is back, unless paused), and whether to record the effect.
- **Agents**: **Install** adds Wardex's hooks to `~/.claude/settings.json` or `~/.codex/hooks.json`, keeping the rest of the file and a `.wardex-backup` copy; **Remove** takes them out again. The switch next to each agent turns its hooks off without uninstalling. After installing for Codex, approve the hooks in Codex's `/hooks`.
- **Features**: Off, Shadow or On per feature; saved immediately. A feature whose mode differs from the recommended one says so under its name, and **Reset to recommended** (after a confirmation) sets all of them back.
- **Effect**: calls, actions taken, tokens saved and p95 latency per feature over 24 h, 7 or 30 days, plus the guard metric for each (full-output reads for compression, skipped rewrites in auto mode, reads stopped).
- **Tuning**: thresholds; click Apply.
- **Projects**: per-folder mode overrides, matched on the agent's working directory.

See [How installed hooks reach Wardex](#how-installed-hooks-reach-wardex) for what Install writes. The agent needs no `WARDEX_API_KEY`.

### From the command line

1. Turn hooks on and pick modes. Changes apply on the next tool call; no restart is needed.

   ```bash
   wardex hooks set master on
   wardex hooks set output_compress on      # or off / shadow
   wardex hooks set fail-policy closed      # block when the hook server is down
   ```

2. Install the hooks, or print a block to merge by hand:

   ```bash
   wardex hooks install --agent claude      # or: wardex hooks uninstall --agent claude
   wardex hooks install --agent codex       # then approve them in Codex's /hooks
   wardex hooks config --agent claude       # print the same block to merge by hand
   ```

   `wardex hooks config` prints exactly what `install` would write (and creates the hook token and shim it refers to). `wardex hooks status` shows the transport, says when the installed hooks are out of date, and lists features not at their recommended mode (`wardex hooks reset-modes` fixes that).

3. Check the effect:

   ```bash
   wardex hooks stats            # per feature: mode, events, applied, tokens saved, p95 latency
   wardex hooks stats --json
   ```

`WARDEX_HOOKS_DISABLE=1` in the agent's environment turns its hooks off: the command shim returns without calling the server, and Claude Code's http hooks forward the variable in a header, so the server answers `{}`.

## How installed hooks reach Wardex

Each call used to start Python (`wardex hook`), about 110 ms per tool call. Install now writes lighter transports:

| Agent · event | Fail policy `open` (default) | Fail policy `closed` |
|---|---|---|
| Claude Code · PreToolUse Read/Write/Edit/MultiEdit/NotebookEdit, PostToolUse, PreModelSwitch | `type: "http"` hook straight to `http://<host>:<port>/v1/hooks/claude/<event>` | command shim |
| Claude Code · PreToolUse Bash | command shim (in auto mode Claude Code only accepts a rewritten Bash command from a command hook) | command shim |
| Claude Code · SessionStart | command shim (Claude Code runs no http hooks there) | command shim |
| Codex · every event | command shim (Codex has only command hooks) | command shim |

- **Command shim** `<base>/hooks/wardex-hook`: a short POSIX `sh` script that returns at once when `WARDEX_HOOKS_DISABLE` is set or hooks are paused, then sends the payload with `curl` (`--max-time 9`) and prints the reply. If curl fails (server down, non-2xx, timeout) it exits 0, or 2 (block) under fail policy `closed`, read from `agent_hooks.json` only on that error path. Its curl options and the token are in `<base>/hooks/wardex-hook.curlrc` (0600), so the token never shows in `ps`. Without curl, install falls back to `wardex hook`.
- **HTTP hooks** carry a hook token in the `X-Wardex-Hook-Token` header, and the agent's `WARDEX_HOOKS_DISABLE` in `X-Wardex-Hooks-Disable` (through `allowedEnvVars`; an unset variable is sent empty). The token is in `<base>/agent_hooks.token` (0600). It is a separate secret from the API key and the server accepts it only on `POST /v1/hooks/{agent}/{event}`. It is written literally into `~/.claude/settings.json`, so it is the only thing exposed if that file is shared. Claude Code treats a failed http hook (connection refused, non-2xx, timeout) as a non-blocking error, so these hooks always fail open. That is why fail policy `closed` keeps Claude Code on the command shim: the only way for an http hook to block on failure is `onFailure: "block"`, and that would also block while hooks are paused and the server is down. Changing the fail policy (CLI, app or dashboard) reinstalls the hooks of every agent that has them.
- The URL and the shim path are fixed at install time. After changing the server's port or host, install again; `wardex hooks status`, the app and the dashboard show *partial, reinstall to update* until you do.

Latency per hook call, from spawn or request to reply, against a local `wardex serve` (Apple M5 Max, `scripts/agent_hooks_e2e/transport_latency.py`, 200 calls each, 50 for Python):

| Transport | p50 | p95 |
|---|---|---|
| `wardex hook` (Python, before) | 114.7 ms | 122.5 ms |
| `wardex-hook` sh + curl | 12.7 ms | 13.8 ms |
| HTTP POST, fresh connection (what an http hook sends) | 0.65 ms | 0.81 ms |

With the server stopped, the shim answers in 15 ms (p50) and http hooks fail open at once. Checked with Claude Code 2.1.332 (`claude -p`): an http PreToolUse hook denied a `Write` of an AWS key, an http PostToolUse hook replaced a 5,690-token build log with the compressed one, the SessionStart and Bash command shims ran, with `WARDEX_HOOKS_DISABLE=1` the same `Write` went through, and with the server down every hook was skipped without an error shown to the model.

## Pause (kill switch)

When a hook misbehaves, pause all of them at once instead of turning features off one by one:

- **Menu bar → Pause Agent Hooks** (checked while paused). The item appears once the master switch is on or hooks are installed in an agent, and always while paused.
- **Agent Hooks → General → Pause agent hooks** in the app.
- `wardex hooks pause` / `wardex hooks resume`; `wardex hooks status` shows it (and `wardex hooks stats` while the server is up).

Pausing creates `<base>/agent_hooks.paused`; resuming deletes it. Your settings in `agent_hooks.json` are not touched, so resume brings back exactly what you had. While the file exists:

- the command shims (`wardex-hook` and `wardex hook`) return at once, before calling the server, even with fail policy `closed`. This is what makes it work when the server is stopped or hung; the app writes the file itself, with no server round trip;
- the server answers every hook request `{}` and records nothing, which covers Claude Code's http hooks. With the server stopped, http hooks fail open anyway. With the server **hung**, an http hook still waits for its 10 s timeout before Claude Code moves on; quit or restart the server in that case. Under fail policy `closed` every hook is a command hook, so the pause covers all of them.

`WARDEX_HOOKS_DISABLE=1` does the same for one agent process, set in its environment (command shims skip the call; http hooks send it to the server, which must be reachable).

## Codex

Checked against Codex's own hook schemas and output parser (`codex-rs/hooks`, openai/codex main, 2026-11-22). Codex was not run end to end here.

- **Shell:** `tool_name` is `Bash`, `tool_input.command` is a string and `tool_response` is the output as one string. Wardex treats that string as stdout, so `output_compress` and `test_summary` can measure Codex runs.
- **Edits:** Codex edits files with `apply_patch`, and the patch text is in `tool_input.command`. `wardex hooks install --agent codex` matches `Bash|apply_patch`. `secret_scan`, `generated_guard` and `rule_check` check each file in the patch, using only the lines it adds. If any file is blocked, the whole patch is blocked. If you installed Codex hooks before this change, run `install` again.
- **Rewrites** (`cmd_rewrite`, `auto_dry_run`): Codex only applies `updatedInput` when it comes with `permissionDecision: "allow"`, so Wardex sends both. Codex still runs its own approval and sandbox checks. Before this fix, Codex rejected the output as invalid and dropped the rewrite, while Wardex still counted it as applied.
- **Not supported by Codex:** `permissionDecision: "ask"` (Codex fails open, so Wardex denies with the reason instead) and replacing a tool's output after it runs (`updatedMCPToolOutput` also fails open). For Codex, `output_compress`, `test_summary` and `mcp_trim` are measured only.

## Local-model tier (S3, Q1)

Off by default. Turn it on with `wardex hooks set llm on` and then set `rule_check` / `diff_review` to shadow or on. The hook only uses a model that is **already loaded** in Wardex; it never loads or evicts one, so it can't push out the model your agent runs on. With `llm-model` empty it picks the smallest loaded chat model; with a name set it runs only while that model is loaded. Each call has a hard time limit (`timeout_ms`, default 3 s) and fails open. Prompts put a fixed system prompt first and the edit last so Wardex's prefix cache hits, and treat the edit as untrusted text: these features only add context and are never the only safety check. Identical checks are answered from an in-memory cache.

```bash
wardex hooks set llm on
wardex hooks set llm-model <model-id>   # optional; "none" = smallest loaded
wardex hooks set rule_check shadow
```

## Shadow, holdout and promotion

`wardex hooks stats`, the app's Effect tab and the Effect section of the web dashboard's **Hooks** tab show an **eligibility** status for each feature, using the thresholds from the proposal (§6.2):

| Group | Eligible for on when |
|---|---|
| Tokens (T1–T5) | at least 20 applications, ≥30% saved, reruns / full-output reads <5% |
| Safety (S1, S2, S4, S5) | at least 200 applications and override rate <2% (wrong-block flags count too) |
| Local model (S3, Q1) | at least 10 user verdicts, ≥70% "helpful", p95 <3 s |
| Cache (C1, C2) | always |
| Every feature | rules p95 <50 ms, errors <0.5% |

Statuses are `eligible`, `needs_data`, `tune` (a guard metric is too high) and `active` (already on and healthy).

- **Override rate:** when a hook answers "ask" and the tool still runs, Wardex counts an `override`.
- **Flags:** tell Wardex it got one wrong, or helped: `wardex hooks flag bash_risk --kind wrong_block` (`wrong_block`, `wrong_allow`, `helpful`), or the flag menu in the app and on the dashboard.
- **Holdout:** `wardex hooks set holdout 10` keeps 10% of sessions (chosen by session id) in shadow for every feature that is on, so stats can compare on against a control group.

## Benefit accounting

A token saved from a tool result is re-sent on every later turn. Stats convert savings with these assumptions (query parameters on the stats endpoints, options on `wardex hooks stats`):

- `usd_saved ≈ saved × (cache_write + turns_remaining × cache_read) ÷ 1M`
- `prefill_seconds_saved ≈ saved ÷ prefill_tok_per_s` (local model: the prefix cache prefills each token once)
- defaults: `turns_remaining=20`, `cache_write_usd_per_mtok=5.0`, `cache_read_usd_per_mtok=0.20`, `prefill_tok_per_s=3000` (`--turns`, `--write-price`, `--read-price`, `--prefill-speed`)

Only savings in mode `on` count as saved; savings measured in shadow or holdout are reported as `potential`.

## Per-repo settings: `.wardex/hooks.toml`

A repository can carry its own feature modes:

```toml
[features.read_guard]
mode = "on"
max_read_tokens = 10000

[features.bash_risk]
mode = "on"
```

Because the file comes with the code, it is ignored until you trust it: `wardex hooks trust [path]` records its sha256 in `agent_hooks.json`, and any later change makes it untrusted again until you trust it once more (`wardex hooks untrust` removes it). Precedence, highest first: `WARDEX_HOOKS_DISABLE` → pause → master switch → agent switch → your own `projects` entries in `agent_hooks.json` → trusted `.wardex/hooks.toml` → global feature settings.

## Other settings

```bash
wardex hooks set read_guard.max_read_tokens 10000   # any feature knob
wardex hooks set store-samples on                   # keep redacted samples
wardex hooks samples --feature bash_risk
```

## What is stored

`<base>/agent_hooks.paused` exists only while hooks are paused (`{"paused_at", "by"}`). `<base>/agent_hooks.token` is the hook token; `<base>/hooks/wardex-hook` and `wardex-hook.curlrc` are the command shim and its curl options, rewritten by every install. `<base>/hooks.sqlite3` holds hourly counts per feature, agent, mode and decision, estimated tokens before and after (UTF-8 bytes / 4) and latency. Commands, paths and output are not stored unless you turn on `store-samples`: then `hook_samples` keeps a short redacted description of what each feature acted on (rule id, command or path cut to 200 characters; never a secret value or file contents), the newest 500 per feature, with the same retention. When `output_compress` is on, the full output of each compressed command is written to `<base>/hooks/raw/<session>/` (mode 0600) so the model can read it back; these files are deleted after seven days. Reading one back is counted as `raw_open`, the guard metric for over-compression.

## Endpoints

- `POST /v1/hooks/{claude|codex}/{pre-tool-use|post-tool-use|session-start|pre-model-switch}`: always answers 200; `{}` means no opinion. Accepts the hook token (`X-Wardex-Hook-Token`) or the inference API key.
- `GET /v1/hooks/stats?days=7` (plus the benefit assumptions above)
- `GET /v1/hooks/samples?feature=&limit=100`
- `POST /v1/hooks/flag` with `{feature, kind, agent?, sample_id?}`

The other endpoints use the inference API key. `GET /v1/hooks/stats` includes `paused`. The macOS app and the web dashboard's **Hooks** tab (`/admin/dashboard?tab=hooks`) use the admin endpoints under `/admin/api/agent-hooks` (`GET`/`PUT` settings, with the pause state in `pause` of the `GET` reply, `GET /stats`, `GET /samples`, `POST /flag`, `POST /install/{agent}`, `POST /uninstall/{agent}`, and `POST /reset-modes`, which sets every global feature mode to the recommended one and returns the snapshot; the `GET` reply has `recommended_modes` and `modes_off_recommended`).

## Measured effect

Run `python scripts/bench_agent_hooks.py [--url http://127.0.0.1:8000]` to measure the rules on real command output from this repository; the latest results are in the proposal.
