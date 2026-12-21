# Hybrid Claude gateway

Status: experimental

Run Claude Code on your own Claude plan, on a local model, or on your plan with an automatic switch to a local model when the plan's quota runs out. Wardex never sees or stores your Claude credentials: Claude Code keeps its own login, and the gateway forwards it to Anthropic unchanged. Claude Code supports this setup: with only `ANTHROPIC_BASE_URL` set, its saved claude.ai login stays the active credential and gateways must forward `Authorization` and the OAuth capability in `anthropic-beta` (Claude Code docs, *LLM gateway*).

Codex has the same Auto route on your ChatGPT plan, without the API-key step: see [Codex Auto](#codex-auto).

## Routes

| Route | What happens |
|---|---|
| **Local** | Every request runs on a local model (the existing `wardex launch claude` local mode). |
| **Claude** | Every request goes to Anthropic through Wardex. Quota is tracked; nothing is rerouted. |
| **Auto** | Requests go to Anthropic. When quota runs out they move along the fallback chain, then (only if you turn it on) to your Anthropic API key, then to a local model, and return to Claude after the reset time. |

In **Auto**:

- Wardex reads `anthropic-ratelimit-unified-*` headers on every response. A 429 counts as exhausted quota only when its unified status is `rejected`; ordinary rate limiting is passed back to Claude Code, which retries by itself.
- **Model quota** (for example a model's weekly limit): the same request is retried on the next model in the fallback chain, transparently.
- **Account quota** (5-hour or 7-day window): every Claude model is blocked, so the request goes straight to the local model until the reset time in the headers.
- **Switch early**: at 90 % or 95 % of a window the gateway moves to local before Claude blocks you (100 % = only when blocked).
- **Haiku requests run locally** (optional): requests for a Haiku model, typically quick tasks and subagents, go to a local model to save quota.
- Before a request goes local, the gateway drops signed thinking blocks and Claude-only fields. If the conversation is larger than the local model's context window it returns a clear error suggesting `/compact` instead of truncating.
- Claude Code's own `fallbackModel` chain is not affected; it handles overloaded models, not quota.

Order in Auto, for each request: requested model on your plan → fallback chain on your plan → requested model on your API key (opt-in) → local model.

## API-key fallback (optional, pay per token)

Off by default. When it is on and your plan has no quota left for the request (account window blocked, the switch-early threshold reached, or the requested model and every fallback model rejected), the gateway retries **the same request** on the Anthropic API with your own Console API key, billed per token, before going local. It returns to your plan after the reset, like the local fallback.

- **Headers**: the forwarded `Authorization` (your Claude login) is removed and replaced by `x-api-key`; OAuth-only `oauth-*` flags are removed from `anthropic-beta`, every other beta flag and header is kept. The body is sent unchanged. Subscription requests are never touched.
- **Key storage**: `claude_code.anthropic_api_key` in Wardex's `settings.json` (written with mode 0600, like `auth.api_key`), or the server's `WARDEX_ANTHROPIC_API_KEY` environment variable, which takes precedence and is never written to disk. The key is never logged and never returned by any API: status shows only whether a key is configured, its source (`settings` / `env`) and its last four characters. Claude login tokens (`sk-ant-oat…`) are refused.
- **Cost is visible**: each switch is a routing event (`fallback` with the plan's reason, then `api_key` with "… · billed to API key"), and `last_route.kind` becomes `api_key`. Requests and tokens billed on the key are counted apart from plan traffic in `api_key_usage` (today and since the server started: requests, errors, input, cache-write, cache-read and output tokens), shown by `wardex status` (`API key` line) and the app.
- **Daily token cap** (optional): `api_key_daily_token_limit` tokens per local calendar day, counting input + cache-write + output tokens (cache reads are cheap and reported but not capped). Once reached, Auto skips the key and goes local; the local route's detail says why. The day's count is kept in `~/.wardex/gateway-api-key-usage.json` (or your Wardex base path) so a restart does not reset it. The cap is checked before each request, so the last request of the day can go over it.
- **When the key can't serve** (401/402/403/429/529, or "credit balance is too low"), the request moves on to the local model if one is set; otherwise the API's error is returned.
- Per session: `wardex claude --route auto --api-key-fallback on|off` (also on `wardex use gateway` and `wardex env`) sends `X-Wardex-API-Key-Fallback`. It only switches the step; the key itself never leaves the server.

Not done yet: a cap in USD (needs a per-model price table), storing the key in the macOS Keychain instead of `settings.json`.

## Use it

```bash
claude auth login                       # once, with Claude Code itself
wardex claude --route auto                # this session only; nothing global changes
wardex claude --route auto --fallback claude-sonnet-5-5 --local-model <local-model-id>
wardex claude --route auto --api-key-fallback on   # opt in to the paid step for this session
wardex claude --route claude -- -p "hi"   # arguments after -- go to claude
```

`wardex claude` passes a `claude --settings` layer (`~/.wardex/claude-settings.json`, mode 0600) and the child environment: `ANTHROPIC_BASE_URL=<server>/gateway/claude` and `ANTHROPIC_CUSTOM_HEADERS` with `X-Wardex-Key` and the per-session route. `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are removed from the child so your login is used.

Other commands:

| Command | What it does |
|---|---|
| `wardex use gateway [--route auto]` | Make plain `claude` use the gateway by editing only `env.ANTHROPIC_BASE_URL` and `env.ANTHROPIC_CUSTOM_HEADERS` in `~/.claude/settings.json`. |
| `wardex use direct` | Restore those two keys exactly as they were (kept in `~/.wardex/managed.json`). Keys you edited since are left alone. |
| `eval "$(wardex env --route auto)"` | Gateway for the current shell only. |
| `wardex status [--json]` | Server, route, quota (5h/7d and reset times), API-key fallback and today's billed usage, last request, Claude login, Codex quota and last Codex route, agent hooks. |
| `wardex doctor` | Checks the server, Claude Code install and login, API keys that would override your login, the local fallback model, a key for the API-key fallback when it is on, and conflicting `ANTHROPIC_BASE_URL` settings. |
| `wardex codex --route local\|codex\|auto` | Codex on a local model, plain Codex with your ChatGPT login, or Auto ([below](#codex-auto)). |

## Codex Auto

Status: experimental, **not yet verified with a live Codex session**. It is built from the Codex source (openai/codex `codex-rs`, main at `c587ff1`, November 2026) and tested against a mock backend only.

```bash
codex login                                  # once, with Codex itself (ChatGPT)
wardex codex --route auto --local-model <local-model-id>
wardex codex --route auto -- exec "fix the tests"   # arguments after -- go to codex
```

Codex keeps its own ChatGPT login. `wardex codex --route auto` adds a model provider for this session only, with `-c` overrides (`~/.codex/config.toml` is not touched):

```text
-c model_provider="wardex_gateway"
-c model_providers.wardex_gateway.name="Wardex gateway"
-c model_providers.wardex_gateway.base_url="<server>/gateway/codex"
-c model_providers.wardex_gateway.wire_api="responses"
-c model_providers.wardex_gateway.requires_openai_auth=true
-c model_providers.wardex_gateway.http_headers.X-Wardex-Route="auto"
-c model_providers.wardex_gateway.http_headers.version="<codex --version>"
-c model_providers.wardex_gateway.http_headers.X-Wardex-Local-Model="<local model>"
-c model_providers.wardex_gateway.env_http_headers.X-Wardex-Key="WARDEX_GATEWAY_KEY"
```

The last line is added only when the server has an API key; the key goes to the child process as `WARDEX_GATEWAY_KEY` and never appears on the command line. The provider id is `wardex_gateway`, not `wardex`, so the `[model_providers.wardex]` table that `wardex launch codex` may have written (with its `env_key`) is not merged in.

Why this works, per the Codex source:

- With a ChatGPT login, a provider's `base_url` is used as is (`model-provider-info/src/lib.rs`, `to_api_provider`), and `requires_openai_auth = true` makes Codex sign requests with that login: `Authorization: Bearer <token>` and `chatgpt-account-id` (`model-provider/src/auth.rs`, `bearer_auth_provider.rs`). Without it, a custom provider sends no login at all.
- `wire_api = "responses"` is the only value Codex accepts. Requests go to `<base_url>/responses` over HTTP SSE; a custom provider never uses WebSockets (`supports_websockets` defaults to false).
- The provider's name is deliberately not "OpenAI". Codex turns on zstd request bodies, remote compaction and backend-only headers for that exact name only, and remote compaction cannot move to a local model. The built-in provider's `version` header is copied in.

What the gateway does:

- `POST /gateway/codex/responses` goes to `https://chatgpt.com/backend-api/codex/responses`. The body and every header are forwarded unchanged (`Authorization`, `chatgpt-account-id`, `session-id`, `thread-id`, `x-codex-*`, `originator`, `User-Agent`, `version`, ...), except hop-by-hop headers, `X-Wardex-*`, and `Accept-Encoding` (set to `identity` so the stream is relayed byte for byte). Nothing is logged or stored. Every other `/gateway/codex/*` path (for example `GET /models`) is forwarded the same way.
- **Quota**: read on every response from `x-codex-primary-*` and `x-codex-secondary-*` (`used-percent`, `window-minutes`, `reset-at`), `x-codex-credits-*`, `x-codex-active-limit`, `x-codex-limit-name` and `x-codex-rate-limit-reached-type` (the headers Codex itself parses, `codex-api/src/rate_limits.rs`). Shown by `wardex status` (`Codex quota`, for example `5h 42% · weekly 9%`) and in `codex` of `GET /admin/api/gateway`.
- **Plan used up**: a 429 whose `error.type` is `usage_limit_reached`, `usage_not_included` or `insufficient_quota` (`codex-api/src/api_bridge.rs`), or a window at the switch-early threshold (`integrations.codex_proactive_threshold`, default 0.95, its own setting). Any other 429 is passed back to Codex, which retries by itself.
- **Fallback**: the same request goes to Wardex's own `/v1/responses` with the local model (`--local-model`, else **Integrations → Codex**'s model). It stays local until the `resets_at` time of the error (or the window's `reset-at`), then goes back to ChatGPT. Each switch is a routing event (`fallback`, then `local`).
- **Translated for the local model**: encrypted reasoning (`encrypted_content`, `include: reasoning.encrypted_content`) and remote-compaction items are dropped; reasoning summaries are kept. Freeform tools (`type: custom`, such as `apply_patch`) become function tools with one `input` string, and the local answer's calls to them are turned back into `custom_tool_call` items, because Codex runs `apply_patch` only from that kind (`core/src/tools/handlers/apply_patch.rs`). A conversation larger than the local model's context gets a clear error suggesting `/compact`.
- No API-key fallback for Codex.

Not verified yet: that the ChatGPT backend accepts requests from a non-OpenAI-named provider (it does not get the backend-only headers), that `GET /models` passes cleanly, and Codex's agent-identity login, which may send other auth headers.

### Verify with a live session

1. `codex login` (ChatGPT), then `codex` once directly to confirm the login works.
2. Start the server (`wardex start`) and run `wardex codex --route auto --local-model <id> -- exec "say hi"`. It should answer from ChatGPT; `wardex status` should show `Codex quota` with real percentages and `Codex route cloud <model>`.
3. If Codex reports a 401 or 403, capture `wardex status --json` and the server log (the gateway logs no headers), and try once with `-c model_providers.wardex_gateway.name="OpenAI"` to see if the backend-only headers are what's missing.
4. Force the fallback without using up the plan: set `integrations.codex_proactive_threshold` to `0.5` (or anything below the current 5h `used-percent`), run the same command again, and check that the answer comes from the local model and the events show `local` with "ChatGPT 5h Codex quota at N%". Ask it to edit a file so `apply_patch` runs through the local path.
5. Set the threshold back, wait past the reset (or restart the server) and check that the next request goes to ChatGPT again.

## In the dashboard

**Settings → Integrations** in the web dashboard (the desktop app shows the same page). Every control saves at once and applies to the next request.

**Claude Code**:

- **Route**: Local / Claude / Auto. The Cloud / Local switch in the Status page's Applications card stays in step: Local there sets the Local route, and Cloud leaves Local for Claude but keeps Auto.
- **Start command**: `wardex claude`, which follows the route.
- **Local**: a served model per Claude tier.
- **Claude account**: signed-in state, and `claude auth login` to copy into a terminal when you are not signed in.
- **Claude quota**: 5-hour and 7-day bars with reset times, plus model windows Anthropic reports, and the block reason while the quota is used up.
- **Auto** settings: fallback models, Anthropic API key fallback (switch, key entry that shows only the last four characters, daily token cap, tokens billed today), local fallback model, Haiku requests run locally and their model, and switch-early threshold.
- **Last request** and counts per route.

**Codex**:

- **Route**: Local / ChatGPT / Auto, the default for `wardex codex` without `--route` (a running session keeps the route it started with).
- **ChatGPT account**: whether Codex has a saved login (`~/.codex/auth.json`, or `$CODEX_HOME`; a keychain login shows as not found, so this is a hint), and `codex login` to copy.
- **ChatGPT quota**: the active limit's windows (5h and weekly) with used % and reset times, plus the block reason while the plan is used up.
- **Local model** (Auto's fallback model, and the model for Local), **Switch to local at** (90 % / 95 % / when blocked), **Last switch to local** with its reason, and **Last request** with counts per route.

## Prompt-injection check for Codex (S6)

With agent hooks on and `injection_check` on, the Codex gateway checks every tool output Codex sends back to the model before it goes to OpenAI (Codex's own hooks can't see tool output as content). Pattern rules run on all outputs; with the local-model tier on, the local model also reads MCP results and the output of shell commands that fetch from the network. A suspicious output gets a one-paragraph warning in front of it, telling the model it is untrusted data. Verdicts are cached by content, so later turns carry the same warning and the prompt cache keeps working. Only cloud requests are checked; failures forward the request unchanged.

## Hiding personal information (S7)

With agent hooks on, `pii_mask` set to **on** and its `gateway` option on (the default), the gateway masks personal information in everything it forwards to Anthropic or OpenAI: the system prompt, what you type, the conversation history, tool calls and tool results. Requests it serves with a local model are not masked; they never leave the Mac. It uses the same detectors, key and vault as the hooks ([agent-hooks.md](agent-hooks.md#features)), so a value has the same tag everywhere.

- **What is masked:** text and tool-result content, `tool_use` input values (not paths or URLs) and Codex `input` messages, `function_call` arguments and outputs. Thinking blocks (they are signed), images, documents, `cache_control` and Codex `reasoning` items are left alone. Pattern rules run on every part; the local model reads only your text and tool results. Every value found anywhere in a request is masked in every part, and so are values behind tags already in the history.
- **What comes back:** real values are put back in the reply's text (what you see) and in the input of file-editing tools only (Claude Code `Write`, `Edit`, `MultiEdit`, `NotebookEdit`, `Grep`; Codex `apply_patch`). Shell, web and MCP calls keep their tags. Streaming replies hold back a partial tag until it is complete; other events pass through unchanged.
- **Cache and latency:** masking is deterministic, so the prompt cache keeps working. Pattern rules take about 150 ms on a 0.9 MB conversation the first time and 7–15 ms once cached. With the local model, the first request of a long session waits at most `timeout_ms` + 0.5 s; whatever the model hasn't answered by then is masked by pattern rules for that request.
- **Limits:** per-project overrides and holdout don't apply (the gateway doesn't know the working directory). If the local model times out on a part, a name in it goes out once and that part changes on the next turn (one cache miss). Shadow mode only counts what it would mask. Failures send the original request or reply unchanged.

## Settings and endpoints

Stored in `settings.json` under `claude_code`: `route_mode`, `fallback_chain`, `local_model`, `small_tasks_local`, `proactive_threshold`, `upstream_url`, `api_key_fallback` (default `false`), `anthropic_api_key`, `api_key_daily_token_limit` (`0` = no cap). `route_mode: null` follows the older `mode` (cloud → claude, local → local), and setting either one keeps the other in step.

- `POST /gateway/claude/v1/messages` and `/v1/messages/count_tokens`: routed. Every other `/gateway/claude/*` path is forwarded to Anthropic unchanged.
- The Wardex key is sent as `X-Wardex-Key` because `Authorization` carries the Claude login. Loopback servers without an API key need none, as elsewhere.
- `GET`/`PUT /admin/api/gateway/codex`: the Codex status alone (`config` with `mode`, `local_model`, `proactive_threshold`; `quota`, `counters`, `last_route`, `last_fallback`, `events`, `codex_login` with `installed` and `logged_in`). PUT takes `route_mode` (`codex` | `local` | `auto`, or `null`), `local_model` (`""` or `null` clears it) and `proactive_threshold` (clamped to 0.5-1.0), stored under `integrations` as `codex_route_mode`, `codex_model` and `codex_proactive_threshold`.
- `GET`/`PUT /admin/api/gateway`: status (config, quota, counters, API-key usage, recent routing events, Claude login state, and a `codex` object with its own quota, counters and events) and settings, for the app. `anthropic_api_key` is write-only: PUT a key to set it, `""` or `null` to remove it.

## Not supported

- **Pooling several subscription accounts** to get around per-account limits is not supported. It conflicts with the providers' terms and would require Wardex to store credentials.
