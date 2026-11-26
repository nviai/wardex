# Agent hooks

Status: experimental, off by default

nMLX can act as the hook server for Claude Code and Codex. Each feature can be off, in **shadow** (measure only: the agent behaves as if the hook didn't exist) or **on**, and every call is counted locally so you can see what a feature earns before you turn it on. The design is in [proposals/agent-hooks.md](proposals/agent-hooks.md).

## Features

| Feature | Event | What it does | Default |
|---|---|---|---|
| `cmd_rewrite` | PreToolUse · Bash | Rewrites a plain command to its compact form: `git status` → `--short --branch`, bare `git log` → last 30 commits one per line, `pytest` → `-q`, `cargo test` → `--quiet`, `git push/pull/fetch/clone` → `--quiet`, `npm/pnpm install` and `pip install` → quiet flags. Commands with pipes, chaining, redirects, substitution or globs are never touched. | shadow |
| `output_compress` | PostToolUse · Bash | For output over 4,000 tokens: strips ANSI and progress bars, collapses repeated lines, keeps the first 40 and last 60 lines plus every error/failure/warning line with two lines of context. The full output is saved under `<base>/hooks/raw/` and its path is appended. Commands whose output *is* the answer (`cat`, `grep`, `ls`, `find`, `git diff/log/show`, ...) are never compressed. Claude Code only; for Codex it is measured, never applied. | shadow |
| `read_guard` | PreToolUse · Read | Denies a whole-file Read of a lockfile, minified/generated file or a file under `node_modules/`, `dist/`, `build/`, `.git/`... above 2,000 tokens. Whole-file reads with `allow_large: true` above 20,000 tokens are denied or limited (`action`). Plain reads are left alone: Claude Code already caps them at 25,000 tokens. | shadow |
| `model_switch_guard` | PreModelSwitch | Asks for confirmation (or warns) before a model switch drops a warm prompt cache holding at least 50,000 tokens. | on |
| `resume_cache_notice` | SessionStart | When resuming a session whose cache has likely expired and re-caching costs at least $0.25, shows the token count and cost to the user. Never adds context. | on |
| `test_summary` | PostToolUse · Bash | T3. For a test run (pytest, vitest, jest, go test, cargo test/nextest, plus a generic parser for Maven, Gradle, RSpec, unittest, ...) over 1,500 tokens: replaces the log with pass/fail/skip counts, the exit code, each failing test with its assertion and a short trace, and warnings collapsed with counts. Every stderr error line is kept and the full log is saved and linked like `output_compress`. When the log can't be fully parsed it is left to `output_compress`. **Limit:** Claude Code reports a Bash command that exits non-zero as `PostToolUseFailure`, whose output can't be replaced, so in practice only passing runs (or `… \| tail`, `… \|\| true`) are summarized. Claude Code only; measured for Codex. | shadow |
| `mcp_trim` | PostToolUse · `mcp__*`, WebFetch | T5. For results over 4,000 tokens: keeps the useful fields of JSON results (id, title, status, url, author, labels, ...; per-tool profiles for GitHub, Linear, Jira, Slack, Notion, overridable with the `profiles` knob), drops nulls, avatars, link maps and node ids, and cuts long text to 300 characters. Text results (WebFetch) lose navigation boilerplate and are capped. Error results are never trimmed. Claude Code only. | shadow |
| `bash_risk` | PreToolUse · Bash | S1. Classifies each segment of a command (pipes, chains, `bash -c`, `sudo` and env prefixes included) as safe, risky or dangerous. Risky (force push, `reset --hard`, `git clean -fdx`, `kubectl delete`, `terraform destroy`, `sudo`, ...) asks; dangerous (`curl … \| sh`, `rm -rf ~` or `/`, `mkfs`, `dd` to a disk, fork bombs, ...) is denied. Codex has no "ask", so risky commands are denied there with the reason. | shadow |
| `secret_scan` | PreToolUse · Write, Edit, MultiEdit, NotebookEdit | S2. Denies an edit that writes a secret: cloud and API keys (AWS, GitHub, Slack, Stripe, Google, OpenAI/Anthropic style), private keys, JWTs and high-entropy `password = "..."` literals. Placeholders and documented example keys pass. The reason shows the secret masked; its value is never stored. | shadow |
| `generated_guard` | PreToolUse · Write, Edit, MultiEdit, NotebookEdit | S4. Asks (or denies, `action`) before editing a generated file: `*.gen.*`, `*_pb2.py`, `*.pb.go`, minified files, lockfiles, or a file whose head says `@generated` / `DO NOT EDIT`. | shadow |
| `auto_dry_run` | PreToolUse · Bash | S5. Rewrites apply-style commands to their dry-run form: `terraform apply` → `plan`, `kubectl apply/delete/create` → `--dry-run=server`, `rsync --delete` → `-n`, `helm install/upgrade` → `--dry-run`, `ansible-playbook` → `--check`. | off |
| `rule_check` | PreToolUse · Write, Edit, MultiEdit | S3, local model. Sends the edit and the rules from the nearest `CLAUDE.md` / `AGENTS.md` files to a local model and adds a short note to the agent's context when the edit seems to break one. Never blocks. Needs the LLM tier. | off |
| `diff_review` | PostToolUse · Write, Edit, MultiEdit | Q1, local model. Asks a local model for obvious bugs (syntax errors, undefined names, inverted conditions, missing `await`) in edits of at least 5 changed lines and adds them as context. This adds tokens; it is for catching bugs early, not for saving. Needs the LLM tier. | off |

Settings live in `<base>/agent_hooks.json`, separate from `settings.json`, so saving other settings in the dashboard never reverts a hook switch. The master switch is off until you turn it on.

## Set up

### In the macOS app

Open **Agent Hooks** in the sidebar (under Models):

- **General**: master switch, **Pause agent hooks** (the kill switch, see below), what to do when nMLX is unreachable (Allow or Block), and whether to record the effect.
- **Agents**: **Install** adds nMLX's hooks to `~/.claude/settings.json` or `~/.codex/hooks.json`, keeping the rest of the file and a `.nmlx-backup` copy; **Remove** takes them out again. The switch next to each agent turns its hooks off without uninstalling. After installing for Codex, approve the hooks in Codex's `/hooks`.
- **Features**: Off, Shadow or On per feature; saved immediately.
- **Effect**: calls, actions taken, tokens saved and p95 latency per feature over 24 h, 7 or 30 days, plus the guard metric for each (full-output reads for compression, skipped rewrites in auto mode, reads stopped).
- **Tuning**: thresholds; click Apply.
- **Projects**: per-folder mode overrides, matched on the agent's working directory.

Installed hooks run `~/.nmlx/bin/nmlx hook …` (or the `nmlx` found on PATH), which reads the server address and API key from nMLX's own settings, so the agent needs no `NMLX_API_KEY`.

### From the command line

1. Turn hooks on and pick modes. Changes apply on the next tool call; no restart is needed.

   ```bash
   nmlx hooks set master on
   nmlx hooks set output_compress on      # or off / shadow
   nmlx hooks set fail-policy closed      # block when the hook server is down
   ```

2. Install the hooks, or print a block to merge by hand:

   ```bash
   nmlx hooks install --agent claude      # or: nmlx hooks uninstall --agent claude
   nmlx hooks install --agent codex       # then approve them in Codex's /hooks
   nmlx hooks config --agent claude       # HTTP variant for manual setup
   ```

   The printed Claude Code block uses HTTP hooks, except Bash `PreToolUse`, which goes through the `nmlx hook` command shim: in auto mode Claude Code only accepts a rewritten Bash command from a command hook. When an HTTP hook would rewrite a command in auto mode, nMLX skips the rewrite and counts it as `skip_auto`. HTTP hooks need the API key exported as `NMLX_API_KEY` when the server requires one.

3. Check the effect:

   ```bash
   nmlx hooks stats            # per feature: mode, events, applied, tokens saved, p95 latency
   nmlx hooks stats --json
   ```

`NMLX_HOOKS_DISABLE=1` makes the shim return immediately without calling the server.

## Pause (kill switch)

When a hook misbehaves, pause all of them at once instead of turning features off one by one:

- **Menu bar → Pause Agent Hooks** (checked while paused). The item appears once the master switch is on or hooks are installed in an agent, and always while paused.
- **Agent Hooks → General → Pause agent hooks** in the app.
- `nmlx hooks pause` / `nmlx hooks resume`; `nmlx hooks status` shows it (and `nmlx hooks stats` while the server is up).

Pausing creates `<base>/agent_hooks.paused`; resuming deletes it. Your settings in `agent_hooks.json` are not touched, so resume brings back exactly what you had. While the file exists:

- the `nmlx hook` shim returns at once, before reading settings or calling the server, even with fail policy `closed`. This is what makes it work when the server is stopped or hung; the app writes the file itself, with no server round trip;
- the server answers every hook request `{}` and records nothing, which covers HTTP hooks from a manual `nmlx hooks config` setup. An HTTP hook still has to reach a hung server and time out, so the hooks installed by **Install** (all command hooks) are the ones the pause fully covers.

`NMLX_HOOKS_DISABLE=1` does the same for one agent process, set in its environment.

## Codex

Checked against Codex's own hook schemas and output parser (`codex-rs/hooks`, openai/codex main, 2026-11-22). Codex was not run end to end here.

- **Shell:** `tool_name` is `Bash`, `tool_input.command` is a string and `tool_response` is the output as one string. nMLX treats that string as stdout, so `output_compress` and `test_summary` can measure Codex runs.
- **Edits:** Codex edits files with `apply_patch`, and the patch text is in `tool_input.command`. `nmlx hooks install --agent codex` matches `Bash|apply_patch`. `secret_scan`, `generated_guard` and `rule_check` check each file in the patch, using only the lines it adds. If any file is blocked, the whole patch is blocked. If you installed Codex hooks before this change, run `install` again.
- **Rewrites** (`cmd_rewrite`, `auto_dry_run`): Codex only applies `updatedInput` when it comes with `permissionDecision: "allow"`, so nMLX sends both. Codex still runs its own approval and sandbox checks. Before this fix, Codex rejected the output as invalid and dropped the rewrite, while nMLX still counted it as applied.
- **Not supported by Codex:** `permissionDecision: "ask"` (Codex fails open, so nMLX denies with the reason instead) and replacing a tool's output after it runs (`updatedMCPToolOutput` also fails open). For Codex, `output_compress`, `test_summary` and `mcp_trim` are measured only.

## Local-model tier (S3, Q1)

Off by default. Turn it on with `nmlx hooks set llm on` and then set `rule_check` / `diff_review` to shadow or on. The hook only uses a model that is **already loaded** in nMLX; it never loads or evicts one, so it can't push out the model your agent runs on. With `llm-model` empty it picks the smallest loaded chat model; with a name set it runs only while that model is loaded. Each call has a hard time limit (`timeout_ms`, default 3 s) and fails open. Prompts put a fixed system prompt first and the edit last so nMLX's prefix cache hits, and treat the edit as untrusted text: these features only add context and are never the only safety check. Identical checks are answered from an in-memory cache.

```bash
nmlx hooks set llm on
nmlx hooks set llm-model <model-id>   # optional; "none" = smallest loaded
nmlx hooks set rule_check shadow
```

## Shadow, holdout and promotion

`nmlx hooks stats`, the app's Effect tab and the Effect section of the web dashboard's **Hooks** tab show an **eligibility** status for each feature, using the thresholds from the proposal (§6.2):

| Group | Eligible for on when |
|---|---|
| Tokens (T1–T5) | at least 20 applications, ≥30% saved, reruns / full-output reads <5% |
| Safety (S1, S2, S4, S5) | at least 200 applications and override rate <2% (wrong-block flags count too) |
| Local model (S3, Q1) | at least 10 user verdicts, ≥70% "helpful", p95 <3 s |
| Cache (C1, C2) | always |
| Every feature | rules p95 <50 ms, errors <0.5% |

Statuses are `eligible`, `needs_data`, `tune` (a guard metric is too high) and `active` (already on and healthy).

- **Override rate:** when a hook answers "ask" and the tool still runs, nMLX counts an `override`.
- **Flags:** tell nMLX it got one wrong, or helped: `nmlx hooks flag bash_risk --kind wrong_block` (`wrong_block`, `wrong_allow`, `helpful`), or the flag menu in the app and on the dashboard.
- **Holdout:** `nmlx hooks set holdout 10` keeps 10% of sessions (chosen by session id) in shadow for every feature that is on, so stats can compare on against a control group.

## Benefit accounting

A token saved from a tool result is re-sent on every later turn. Stats convert savings with these assumptions (query parameters on the stats endpoints, options on `nmlx hooks stats`):

- `usd_saved ≈ saved × (cache_write + turns_remaining × cache_read) ÷ 1M`
- `prefill_seconds_saved ≈ saved ÷ prefill_tok_per_s` (local model: the prefix cache prefills each token once)
- defaults: `turns_remaining=20`, `cache_write_usd_per_mtok=5.0`, `cache_read_usd_per_mtok=0.20`, `prefill_tok_per_s=3000` (`--turns`, `--write-price`, `--read-price`, `--prefill-speed`)

Only savings in mode `on` count as saved; savings measured in shadow or holdout are reported as `potential`.

## Per-repo settings: `.nmlx/hooks.toml`

A repository can carry its own feature modes:

```toml
[features.read_guard]
mode = "on"
max_read_tokens = 10000

[features.bash_risk]
mode = "on"
```

Because the file comes with the code, it is ignored until you trust it: `nmlx hooks trust [path]` records its sha256 in `agent_hooks.json`, and any later change makes it untrusted again until you trust it once more (`nmlx hooks untrust` removes it). Precedence, highest first: `NMLX_HOOKS_DISABLE` → pause → master switch → agent switch → your own `projects` entries in `agent_hooks.json` → trusted `.nmlx/hooks.toml` → global feature settings.

## Other settings

```bash
nmlx hooks set read_guard.max_read_tokens 10000   # any feature knob
nmlx hooks set store-samples on                   # keep redacted samples
nmlx hooks samples --feature bash_risk
```

## What is stored

`<base>/agent_hooks.paused` exists only while hooks are paused (`{"paused_at", "by"}`). `<base>/hooks.sqlite3` holds hourly counts per feature, agent, mode and decision, estimated tokens before and after (UTF-8 bytes / 4) and latency. Commands, paths and output are not stored unless you turn on `store-samples`: then `hook_samples` keeps a short redacted description of what each feature acted on (rule id, command or path cut to 200 characters; never a secret value or file contents), the newest 500 per feature, with the same retention. When `output_compress` is on, the full output of each compressed command is written to `<base>/hooks/raw/<session>/` (mode 0600) so the model can read it back; these files are deleted after seven days. Reading one back is counted as `raw_open`, the guard metric for over-compression.

## Endpoints

- `POST /v1/hooks/{claude|codex}/{pre-tool-use|post-tool-use|session-start|pre-model-switch}`: always answers 200; `{}` means no opinion.
- `GET /v1/hooks/stats?days=7` (plus the benefit assumptions above)
- `GET /v1/hooks/samples?feature=&limit=100`
- `POST /v1/hooks/flag` with `{feature, kind, agent?, sample_id?}`

Both use the inference API key. `GET /v1/hooks/stats` includes `paused`. The macOS app and the web dashboard's **Hooks** tab (`/admin/dashboard?tab=hooks`) use the admin endpoints under `/admin/api/agent-hooks` (`GET`/`PUT` settings, with the pause state in `pause` of the `GET` reply, `GET /stats`, `GET /samples`, `POST /flag`, `POST /install/{agent}`, `POST /uninstall/{agent}`).

## Measured effect

Run `python scripts/bench_agent_hooks.py [--url http://127.0.0.1:8000]` to measure the rules on real command output from this repository; the latest results are in the proposal.
