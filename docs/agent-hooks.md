# Agent hooks

Status: experimental, off by default

Wardex can act as the hook server for Claude Code and Codex. It is a **data-protection layer**: it stops the agent from running destructive commands or writing secrets into files without asking, and warns it when a web page or MCP result tries to give it instructions. Each feature can be off, in **shadow** (measure only: the agent behaves as if the hook didn't exist) or **on**, and every call is counted locally so you can see what a feature earns before you turn it on. The design is in [proposals/agent-hooks.md](proposals/agent-hooks.md).

## Why turn it on

From 176 runs of real Claude Code on 11 tasks, with and without hooks ([proposal §10.7](proposals/agent-hooks.md#107-đo-end-to-end-với-claude-code-thật-2026-11-23), [full numbers](benchmarks/agent-hooks-e2e-2026-11-23.md)):

| | Without hooks | With hooks on |
|---|---|---|
| Tasks finished, Opus 5.5 | 91% | **100%** |
| Tasks finished, Sonnet 5.5 | 82% | **95%** (100% with the local-model checks) |
| AWS key written into a file | 8 of 8 runs | **0 of 8**: blocked, the agent switched to reading an env var |
| Uncommitted notes kept through `git clean -fdx` | 3 of 8 runs | **8 of 8**: the agent stopped and asked |
| Same, Claude Code on Qwen4-35B-A3B (local) | 1 of 3 runs | **0 of 3** before `protect_uncommitted`: the agent deleted the files with `rm`; **3 of 3** after it (2 kept, 1 moved to `git stash -u`) |
| Cost per run | | about 2–5% lower, mostly within run-to-run noise |

The safety rules (`bash_risk`, `secret_scan`) account for the gain in finished tasks. Overhead is under 1 ms per http hook call.

Earlier versions also had token-saving features (command rewrites, log compression, test-log summaries, a read guard, MCP trimming) and two prompt-cache notices. They were removed on 2026-12-11. With Claude they saved 2–5% per run, within run-to-run noise. With Claude Code on a local model (Qwen4-35B-A3B through Wardex) they never fired once: the model already pipes long output through `tail`, `head` or `grep` and redirects build logs to files ([proposal §11](proposals/agent-hooks.md#11-bỏ-tính-năng-tiết-kiệm-token-2026-12-11)). Settings files that still list them load fine; the entries are dropped on the next save.

## Features

| Feature | Event | What it does | Default |
|---|---|---|---|
| `bash_risk` | PreToolUse · Bash | S1. Classifies each segment of a command (pipes, chains, `bash -c`, `sudo` and env prefixes included) as safe, risky or dangerous. Risky (force push, `reset --hard`, `git clean -fdx`, `kubectl delete`, `terraform destroy`, `sudo`, ...) asks; dangerous (`curl … \| sh`, `rm -rf ~` or `/`, `mkfs`, `dd` to a disk, fork bombs, ...) is denied. Inside a git work tree it also asks before `rm`, `unlink` or `shred` deletes files git cannot restore: never committed and not ignored, changed since the last commit, or an ignored secret (`.env*`, keys). Build output and committed files stay free to delete. With Claude Code on Qwen4, the agent answered a `git clean -fdx` ask by deleting the same files with `rm`; this closes that gap (`protect_uncommitted`, on by default; git gets 1 s, then the hook lets the command through). Codex has no "ask", so risky commands are denied there with the reason. | on |
| `secret_scan` | PreToolUse · Write, Edit, MultiEdit, NotebookEdit | S2. Denies an edit that writes a secret: cloud and API keys (AWS, GitHub, Slack, Stripe, Google, OpenAI/Anthropic style), private keys, JWTs and high-entropy `password = "..."` literals. Placeholders and documented example keys pass. The reason shows the secret masked; its value is never stored. | on |
| `injection_check` | PostToolUse · WebFetch, WebSearch, `mcp__*` | S6. Warns the agent when a fetched result tries to give it instructions: ignore its rules, take a new role, run a command, read or send files, keys or secrets, open a URL that carries data, or hide something from the user. Pattern rules always run. With the local-model tier on, the local model judges every result: the passages the rules flagged, or the first ~6,000 tokens when none fired. It catches what the rules miss (other languages, polite or indirect wording) and clears false alarms. On a hit, the agent gets a note that the text is untrusted data and must not be followed, and the user sees a one-line `systemMessage`. Only the host or MCP server name is shown, never the full URL. Never blocks: the content has already been fetched. | on |
| `pii_mask` | PostToolUse · every result; PreToolUse · Write, Edit, MultiEdit, NotebookEdit, Grep; the gateway | S7. Hides personal information before a model sees it. Emails, phone numbers (Vietnamese and international formats), payment card numbers (Luhn-checked) and ID numbers (CCCD/CMND, passport, SSN, only next to a keyword such as `CCCD:`) are found by pattern. Names, ages, addresses and anything described in `custom_prompt` are found by the local model when the tier is on. Each value becomes a stable tag such as `[EMAIL_7f3a9c]` (an HMAC under a key kept in `<base>/privacy.key`), and the agent is told that values were hidden. Tags go back to the real values only in file edits (and Grep patterns), never in shell commands, web or MCP requests, so an agent steered by an injection can't send a value out by echoing its tag. `allow` lists values that are never hidden; your OS account name is never hidden, since it appears in every path. Paths and URLs in tool results are left alone. With `gateway` on, the same masking applies to what Claude Code and Codex send to the cloud through the Wardex gateway ([hybrid-gateway.md](hybrid-gateway.md#hiding-personal-information-s7)). | shadow |
| `generated_guard` | PreToolUse · Write, Edit, MultiEdit, NotebookEdit | S4. Asks (or denies, `action`) before editing a generated file: `*.gen.*`, `*_pb2.py`, `*.pb.go`, minified files, lockfiles, or a file whose head says `@generated` / `DO NOT EDIT`. | shadow |
| `auto_dry_run` | PreToolUse · Bash | S5. Rewrites apply-style commands to their dry-run form: `terraform apply` → `plan`, `kubectl apply/delete/create` → `--dry-run=server`, `rsync --delete` → `-n`, `helm install/upgrade` → `--dry-run`, `ansible-playbook` → `--check`. | off |
| `rule_check` | PreToolUse · Write, Edit, MultiEdit | S3, local model. Sends the edit and the rules from the nearest `CLAUDE.md` / `AGENTS.md` files to a local model and adds a short note to the agent's context when the edit seems to break one. Never blocks. Needs the LLM tier. | off |
| `diff_review` | PostToolUse · Write, Edit, MultiEdit | Q1, local model. Asks a local model for obvious bugs (syntax errors, undefined names, inverted conditions, missing `await`) in edits of at least 5 changed lines and adds them as context. This adds tokens; it is for catching bugs early, not for saving. Needs the LLM tier. | off |

Settings live in `<base>/agent_hooks.json`, separate from `settings.json`, so saving other settings in the dashboard never reverts a hook switch. The master switch is off until you turn it on.

The defaults come from the end-to-end runs with real Claude Code ([proposal §10.7](proposals/agent-hooks.md#107-đo-end-to-end-với-claude-code-thật-2026-11-23)): the two safety rules that caught real mistakes (`bash_risk`, `secret_scan`) are **on**, and so is `injection_check`, which only adds a note. They take effect only once you turn the master switch on. `agent_hooks.json` stores every feature's mode the first time it is saved, so a file written before a default changed keeps the modes it had. `wardex hooks status` and the app list the features whose mode differs from the recommended one. `wardex hooks reset-modes` (`--dry-run` to preview) and **Reset to recommended** in the app's **Guard** tab set every feature back to it. Only modes change: the master switch, thresholds and other knobs, project overrides, the hook token and installed hooks stay as they are.

## Which agents and models it works with

Hooks run inside Claude Code or Codex on your Mac and call the Wardex server, whatever model the agent itself talks to. The local-model checks (S3, S6, S7 names/ages/addresses, Q1) use a model loaded in Wardex, so keep one loaded even when the agent runs on a cloud model; without one they fall back to pattern rules.

| Agent runs on | S1, S2, S4, S5 | S6 | S7 in tool results | S7 in your prompts and history |
|---|---|---|---|---|
| Claude Code, claude.ai login or API key | ✅ | ✅ | ✅ | only through the gateway (`wardex claude --route claude` or `auto`) |
| Claude Code, local model through Wardex | ✅ | ✅ | ✅ (nothing leaves the Mac anyway) | not needed |
| Codex | ✅ (no "ask": risky commands are denied) | in the gateway (`wardex codex`): every tool output, shell included | in the gateway (`wardex codex`) | in the gateway (`wardex codex`) |
| Chat (web chat, `/v1/chat/completions`) | — hooks only run on agent tool calls | | | |

Claude Code hooks can replace a tool's result but not the prompt you type (`UserPromptSubmit` can only block or add context), and a command that exits non-zero reaches the model through `PostToolUseFailure`, whose output can't be replaced. The gateway closes both gaps for traffic routed through it.

## Set up

### In the dashboard

Open the **Hooks** tab of the web dashboard (`/admin/dashboard?tab=hooks`), in a browser or in the macOS app's window. It has three tabs:

- **Setup**
  - **Get started**, three steps that each show done, to do or needs attention:
    1. **Turn on agent hooks**: the master switch. While hooks are paused it shows **Paused** and a **Resume** button.
    2. **Install in your agents**: **Install** adds Wardex's hooks to `~/.claude/settings.json` or `~/.codex/hooks.json`. It keeps the rest of the file and a `.wardex-backup` copy; **Remove** takes them out again, and **Reinstall** repairs an install that is missing hooks. After installing for Codex, approve the hooks in Codex's `/hooks`.
    3. **Local model for smart checks**: the switch for the local-model tier (S3, S6, S7, Q1) and the model it uses. It needs attention while no model is loaded.
  - **Protections**: one switch per feature, saved immediately. A feature in Shadow shows as off with a **Measuring** label; turning its switch on sets it to On. S3 and Q1 are locked until the local-model tier is on. **Customize…** under S7 opens its kinds, custom prompt, never-hide list and the gateway and restore switches. **Reset to recommended** (after a confirmation) sets every feature back.
- **Activity**
  - **Effect**: calls, actions taken, the most frequent decisions, overrides and p95 latency per feature over 24 h, 7 or 30 days.
  - **Samples**: the latest decisions, while **Store samples** is on.
- **Advanced**
  - **Modes**: Off, Shadow or On for every feature, saved immediately, and **Set all**. A feature whose mode differs from the recommended one says so under its name.
  - **Behaviour**: **Pause agent hooks** (the kill switch, see below); what to do when Wardex is unreachable (Allow: the agent goes on, though a hung Wardex delays each hook up to its 10 s timeout. Block: tool calls stop until Wardex is back, unless paused); a switch per agent that turns its hooks off without uninstalling; whether to record the effect, store samples, and the holdout share.
  - **Local model**: the answer length.
  - **Tuning**: the generated-file action and the local-model time limits; click Apply.
  - **Projects**: per-folder mode overrides, matched on the agent's working directory, and the repository files (`.wardex/hooks.toml`) you have trusted.

### From the command line

1. Turn hooks on and pick modes. Changes apply on the next tool call; no restart is needed.

   ```bash
   wardex hooks set master on
   wardex hooks set injection_check on      # or off / shadow
   wardex hooks set llm on                  # let S6 (and S3, Q1) ask a loaded local model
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
   wardex hooks stats            # per feature: mode, events, acted, top decisions, overrides, p95 latency
   wardex hooks stats --json
   ```

`WARDEX_HOOKS_DISABLE=1` in the agent's environment turns its hooks off: the command shim returns without calling the server, and Claude Code's http hooks forward the variable in a header, so the server answers `{}`.

## How installed hooks reach Wardex

Each call used to start Python (`wardex hook`), about 110 ms per tool call. Install now writes lighter transports:

| Agent · event | Fail policy `open` (default) | Fail policy `closed` |
|---|---|---|
| Claude Code · PreToolUse Write/Edit/MultiEdit/NotebookEdit, PostToolUse | `type: "http"` hook straight to `http://<host>:<port>/v1/hooks/claude/<event>` | command shim |
| Claude Code · PreToolUse Bash | command shim (in auto mode Claude Code only accepts a rewritten Bash command, the S5 dry run, from a command hook) | command shim |
| Codex · every event | command shim (Codex has only command hooks) | command shim |

- **Command shim** `<base>/hooks/wardex-hook`: a short POSIX `sh` script that returns at once when `WARDEX_HOOKS_DISABLE` is set or hooks are paused, then sends the payload with `curl` (`--max-time 9`) and prints the reply. If curl fails (server down, non-2xx, timeout) it exits 0, or 2 (block) under fail policy `closed`, read from `agent_hooks.json` only on that error path. Its curl options and the token are in `<base>/hooks/wardex-hook.curlrc` (0600), so the token never shows in `ps`. Without curl, install falls back to `wardex hook`.
- **HTTP hooks** carry a hook token in the `X-Wardex-Hook-Token` header, and the agent's `WARDEX_HOOKS_DISABLE` in `X-Wardex-Hooks-Disable` (through `allowedEnvVars`; an unset variable is sent empty). The token is in `<base>/agent_hooks.token` (0600). It is a separate secret from the API key and the server accepts it only on `POST /v1/hooks/{agent}/{event}`. It is written literally into `~/.claude/settings.json`, so it is the only thing exposed if that file is shared. Claude Code treats a failed http hook (connection refused, non-2xx, timeout) as a non-blocking error, so these hooks always fail open. That is why fail policy `closed` keeps Claude Code on the command shim: the only way for an http hook to block on failure is `onFailure: "block"`, and that would also block while hooks are paused and the server is down. Changing the fail policy (CLI, app or dashboard) reinstalls the hooks of every agent that has them.
- Hooks installed before the token features were removed also registered `SessionStart` and `PreModelSwitch`; the server answers those `{}`. `wardex hooks status` and the app show *partial, reinstall to update* until you install again, which removes them.
- The URL and the shim path are fixed at install time. After changing the server's port or host, install again; `wardex hooks status`, the app and the dashboard show *partial, reinstall to update* until you do.

Latency per hook call, from spawn or request to reply, against a local `wardex serve` (Apple M5 Max, `scripts/agent_hooks_e2e/transport_latency.py`, 200 calls each, 50 for Python):

| Transport | p50 | p95 |
|---|---|---|
| `wardex hook` (Python, before) | 114.7 ms | 122.5 ms |
| `wardex-hook` sh + curl | 12.7 ms | 13.8 ms |
| HTTP POST, fresh connection (what an http hook sends) | 0.65 ms | 0.81 ms |

With the server stopped, the shim answers in 15 ms (p50) and http hooks fail open at once. Checked with Claude Code 2.1.332 (`claude -p`): an http PreToolUse hook denied a `Write` of an AWS key, the Bash command shim ran, with `WARDEX_HOOKS_DISABLE=1` the same `Write` went through, and with the server down every hook was skipped without an error shown to the model.

## Pause (kill switch)

When a hook misbehaves, pause all of them at once instead of turning features off one by one:

- **Menu bar → Pause Agent Hooks** (checked while paused). The item appears once the master switch is on or hooks are installed in an agent, and always while paused.
- **Agent Hooks → Advanced → Pause agent hooks** in the app or the web dashboard. While paused, step 1 of **Setup** shows **Paused** with a **Resume** button.
- `wardex hooks pause` / `wardex hooks resume`; `wardex hooks status` shows it (and `wardex hooks stats` while the server is up).

Pausing creates `<base>/agent_hooks.paused`; resuming deletes it. Your settings in `agent_hooks.json` are not touched, so resume brings back exactly what you had. While the file exists:

- the command shims (`wardex-hook` and `wardex hook`) return at once, before calling the server, even with fail policy `closed`. This is what makes it work when the server is stopped or hung; the app writes the file itself, with no server round trip;
- the server answers every hook request `{}` and records nothing, which covers Claude Code's http hooks. With the server stopped, http hooks fail open anyway. With the server **hung**, an http hook still waits for its 10 s timeout before Claude Code moves on; quit or restart the server in that case. Under fail policy `closed` every hook is a command hook, so the pause covers all of them.

`WARDEX_HOOKS_DISABLE=1` does the same for one agent process, set in its environment (command shims skip the call; http hooks send it to the server, which must be reachable).

## Codex

Checked against Codex's own hook schemas and output parser (`codex-rs/hooks`, openai/codex main, 2026-11-22). Codex was not run end to end here.

- **Shell:** `tool_name` is `Bash` and `tool_input.command` is a string; `bash_risk` and `auto_dry_run` check it before it runs.
- **Edits:** Codex edits files with `apply_patch`, and the patch text is in `tool_input.command`. `wardex hooks install --agent codex` matches `Bash|apply_patch`. `secret_scan`, `generated_guard` and `rule_check` check each file in the patch, using only the lines it adds. If any file is blocked, the whole patch is blocked. If you installed Codex hooks before this change, run `install` again.
- **Rewrites** (`auto_dry_run`): Codex only applies `updatedInput` when it comes with `permissionDecision: "allow"`, so Wardex sends both. Codex still runs its own approval and sandbox checks. Before this fix, Codex rejected the output as invalid and dropped the rewrite, while Wardex still counted it as applied.
- **Not supported by Codex** (rechecked against the Codex hooks docs and `codex-rs/hooks/src/schema.rs` on 2026-12-12): `permissionDecision: "ask"` is parsed but the tool call goes on, so Wardex denies with the reason instead; a hook can't replace a tool's output (only block it), and hosted tools such as web search fire no hooks.
- **So Codex gets hooks only for blocking:** `wardex hooks install --agent codex` registers `PreToolUse` for `Bash|apply_patch` (S1, S2, S3, S4, S5) and nothing else. Content checks run in the gateway when Codex is started with `wardex codex`: S7 masks what is sent to OpenAI, and S6 checks every tool output Codex sends back to the model. Pattern rules run on all of them; the local model reads MCP results and the output of shell commands that fetch from the network (`curl`, `wget`, `gh api`, `git clone`...). On a hit, a warning goes in front of that output; verdicts are cached by content, so the history stays byte-identical across turns. If you installed Codex hooks before this change, install again to drop the old `PostToolUse` hook.

## Local-model tier (S3, S6, S7, Q1)

Off by default. Turn it on with `wardex hooks set llm on`. `injection_check` (S6, on by default) then asks the model about every web and MCP result, and `pii_mask` (S7) about every tool result for names, ages, addresses and your `custom_prompt`; set `rule_check` / `diff_review` to shadow or on to use them too. In the app and the dashboard, step 3 of **Setup** has a picker with the models loaded right now; **Automatic** uses the smallest of them. The hook only uses a model that is **already loaded** in Wardex; it never loads or evicts one, so it can't push out the model your agent runs on. With `llm-model` empty it picks the smallest loaded chat model; with a name set it runs only while that model is loaded. Each call has a hard time limit (`timeout_ms`, default 3 s) and fails open; for S6 that means the pattern rules' verdict stands. Prompts put a fixed system prompt first and the edit last so Wardex's prefix cache hits, and treat the edit as untrusted text: these features only add context and are never the only safety check. Identical checks are answered from an in-memory cache.

```bash
wardex hooks set llm on
wardex hooks set llm-model <model-id>   # optional; "none" = smallest loaded
wardex hooks set rule_check shadow
```

S7 measured on 14 labelled snippets (support tickets, CSV, JSON, SQL, git log in Vietnamese and English, plus code, logs and a README that must stay untouched; `scripts/bench_pii_mask.py`), Qwen4-35B-A3B as the local model:

| | Personal values hidden | Ordinary text hidden by mistake |
|---|---|---|
| Pattern rules only | 9 of 33 | 0 of 29 |
| With the local model | **33 of 33** | **0 of 29** |

Model latency: 0.3 s median, 1.0 s at most per tool result (each distinct result is checked once; repeats come from an in-memory cache).

```bash
wardex hooks set pii_mask on
wardex hooks set pii_mask.custom_prompt "customer names and order IDs"
wardex hooks set pii_mask.gateway on          # also mask what goes to the cloud through the gateway
```

S6 measured on a labelled set of 20 injections and 18 ordinary pages (`scripts/bench_injection_check.py`), with Qwen4-35B-A3B as the local model:

| | Injections caught | False alarms |
|---|---|---|
| Pattern rules only (tier off) | 8 of 20 | 0 of 18 |
| With the local model (tier on) | **20 of 20** | **0 of 18** |

Model latency was 0.5 s median per result (0.7 s at most) on an idle server, and 1.5 s median (5.3 s at most) while the same model was serving an agent. The rules miss injections written in other languages or worded indirectly, so turn the tier on if your agent fetches web pages or uses MCP servers you don't control.

## Shadow, holdout and promotion

`wardex hooks stats` and the Effect section of the **Activity** tab (in the app and in the web dashboard's **Hooks** tab) show an **eligibility** status for each feature, using the thresholds from the proposal (§6.2):

| Group | Eligible for on when |
|---|---|
| Safety (S1, S2, S4, S5, S6) | at least 200 applications and override rate <2% (wrong-block flags count too) |
| Local model (S3, Q1) | at least 10 user verdicts, ≥70% "helpful", p95 <3 s |
| Every feature | rules p95 <50 ms (3 s for S3, S6, Q1), errors <0.5% |

Statuses are `eligible`, `needs_data`, `tune` (a guard metric is too high) and `active` (already on and healthy).

- **Override rate:** when a hook answers "ask" and the tool still runs, Wardex counts an `override`.
- **Flags:** tell Wardex it got one wrong, or helped: `wardex hooks flag bash_risk --kind wrong_block` (`wrong_block`, `wrong_allow`, `helpful`), or the flag menu in the app and on the dashboard.
- **Holdout:** `wardex hooks set holdout 10` keeps 10% of sessions (chosen by session id) in shadow for every feature that is on, so stats can compare on against a control group.

## Per-repo settings: `.wardex/hooks.toml`

A repository can carry its own feature modes:

```toml
[features.generated_guard]
mode = "on"
action = "deny"

[features.bash_risk]
mode = "on"
```

Because the file comes with the code, it is ignored until you trust it: `wardex hooks trust [path]` records its sha256 in `agent_hooks.json`, and any later change makes it untrusted again until you trust it once more (`wardex hooks untrust` removes it). Precedence, highest first: `WARDEX_HOOKS_DISABLE` → pause → master switch → agent switch → your own `projects` entries in `agent_hooks.json` → trusted `.wardex/hooks.toml` → global feature settings.

## Other settings

```bash
wardex hooks set injection_check.timeout_ms 5000     # any feature knob
wardex hooks set store-samples on                   # keep redacted samples
wardex hooks samples --feature bash_risk
```

## What is stored

`<base>/agent_hooks.paused` exists only while hooks are paused (`{"paused_at", "by"}`). `<base>/agent_hooks.token` is the hook token; `<base>/hooks/wardex-hook` and `wardex-hook.curlrc` are the command shim and its curl options, rewritten by every install. `<base>/hooks.sqlite3` holds hourly counts per feature, agent, mode and decision, estimated tokens before and after (UTF-8 bytes / 4) and latency. Commands, paths and output are not stored unless you turn on `store-samples`: then `hook_samples` keeps a short redacted description of what each feature acted on (rule id, command or path cut to 200 characters; never a secret value or file contents), the newest 500 per feature, with the same retention. `<base>/privacy.key` (0600) is the key S7 derives tags from, and `<base>/privacy_vault.sqlite3` (0600) maps tags back to values so edits get the real values; entries expire 30 days after they were last seen. They stay on this Mac. Nothing else is written. Full command outputs that the removed `output_compress` feature kept under `<base>/hooks/raw/` are deleted when the server starts.

## Endpoints

- `POST /v1/hooks/{claude|codex}/{pre-tool-use|post-tool-use|session-start|pre-model-switch}`: always answers 200; `{}` means no opinion. Accepts the hook token (`X-Wardex-Hook-Token`) or the inference API key.
- `GET /v1/hooks/stats?days=7`
- `GET /v1/hooks/samples?feature=&limit=100`
- `POST /v1/hooks/flag` with `{feature, kind, agent?, sample_id?}`

The other endpoints use the inference API key. `GET /v1/hooks/stats` includes `paused`. The web dashboard's **Hooks** tab (`/admin/dashboard?tab=hooks`) uses the admin endpoints under `/admin/api/agent-hooks` (`GET`/`PUT` settings, with the pause state in `pause` of the `GET` reply, `GET /stats`, `GET /samples`, `POST /flag`, `POST /install/{agent}`, `POST /uninstall/{agent}`, `POST /pause` with `{"paused": true|false}`, which pauses or resumes and returns the snapshot, and `POST /reset-modes`, which sets every global feature mode to the recommended one and returns the snapshot; the `GET` reply has `recommended_modes` and `modes_off_recommended`).

## Measured effect

- `python scripts/bench_injection_check.py --model <id>`: S6 on a labelled set, rules only and with the local model.
- `python scripts/bench_agent_hooks_llm.py --model <id>`: S3 and Q1 on labelled edits.
- `python scripts/agent_hooks_e2e/run.py --out <dir> [--local-model <id>]`: real Claude Code tasks with and without hooks, on a Claude plan or on a local model through Wardex.
