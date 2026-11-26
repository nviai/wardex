# Hybrid Claude gateway

Status: experimental

Run Claude Code on your own Claude plan, on a local model, or on your plan with an automatic switch to a local model when the plan's quota runs out. nMLX never sees or stores your Claude credentials: Claude Code keeps its own login, and the gateway forwards it to Anthropic unchanged. Claude Code supports this setup: with only `ANTHROPIC_BASE_URL` set, its saved claude.ai login stays the active credential and gateways must forward `Authorization` and the OAuth capability in `anthropic-beta` (Claude Code docs, *LLM gateway*).

## Routes

| Route | What happens |
|---|---|
| **Local** | Every request runs on a local model (the existing `nmlx launch claude` local mode). |
| **Claude** | Every request goes to Anthropic through nMLX. Quota is tracked; nothing is rerouted. |
| **Auto** | Requests go to Anthropic. When quota runs out they move along the fallback chain, then (only if you turn it on) to your Anthropic API key, then to a local model, and return to Claude after the reset time. |

In **Auto**:

- nMLX reads `anthropic-ratelimit-unified-*` headers on every response. A 429 counts as exhausted quota only when its unified status is `rejected`; ordinary rate limiting is passed back to Claude Code, which retries by itself.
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
- **Key storage**: `claude_code.anthropic_api_key` in nMLX's `settings.json` (written with mode 0600, like `auth.api_key`), or the server's `NMLX_ANTHROPIC_API_KEY` environment variable, which takes precedence and is never written to disk. The key is never logged and never returned by any API: status shows only whether a key is configured, its source (`settings` / `env`) and its last four characters. Claude login tokens (`sk-ant-oat…`) are refused.
- **Cost is visible**: each switch is a routing event (`fallback` with the plan's reason, then `api_key` with "… · billed to API key"), and `last_route.kind` becomes `api_key`. Requests and tokens billed on the key are counted apart from plan traffic in `api_key_usage` (today and since the server started: requests, errors, input, cache-write, cache-read and output tokens), shown by `nmlx status` (`API key` line) and the app.
- **Daily token cap** (optional): `api_key_daily_token_limit` tokens per local calendar day, counting input + cache-write + output tokens (cache reads are cheap and reported but not capped). Once reached, Auto skips the key and goes local; the local route's detail says why. The day's count is kept in `~/.nmlx/gateway-api-key-usage.json` (or your nMLX base path) so a restart does not reset it. The cap is checked before each request, so the last request of the day can go over it.
- **When the key can't serve** (401/402/403/429/529, or "credit balance is too low"), the request moves on to the local model if one is set; otherwise the API's error is returned.
- Per session: `nmlx claude --route auto --api-key-fallback on|off` (also on `nmlx use gateway` and `nmlx env`) sends `X-NMLX-API-Key-Fallback`. It only switches the step; the key itself never leaves the server.

Not done yet: a cap in USD (needs a per-model price table), storing the key in the macOS Keychain instead of `settings.json`.

## Use it

```bash
claude auth login                       # once, with Claude Code itself
nmlx claude --route auto                # this session only; nothing global changes
nmlx claude --route auto --fallback claude-sonnet-5-5 --local-model <local-model-id>
nmlx claude --route auto --api-key-fallback on   # opt in to the paid step for this session
nmlx claude --route claude -- -p "hi"   # arguments after -- go to claude
```

`nmlx claude` passes a `claude --settings` layer (`~/.nmlx/claude-settings.json`, mode 0600) and the child environment: `ANTHROPIC_BASE_URL=<server>/gateway/claude` and `ANTHROPIC_CUSTOM_HEADERS` with `X-NMLX-Key` and the per-session route. `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are removed from the child so your login is used.

Other commands:

| Command | What it does |
|---|---|
| `nmlx use gateway [--route auto]` | Make plain `claude` use the gateway by editing only `env.ANTHROPIC_BASE_URL` and `env.ANTHROPIC_CUSTOM_HEADERS` in `~/.claude/settings.json`. |
| `nmlx use direct` | Restore those two keys exactly as they were (kept in `~/.nmlx/managed.json`). Keys you edited since are left alone. |
| `eval "$(nmlx env --route auto)"` | Gateway for the current shell only. |
| `nmlx status [--json]` | Server, route, quota (5h/7d and reset times), API-key fallback and today's billed usage, last request, Claude login, agent hooks. |
| `nmlx doctor` | Checks the server, Claude Code install and login, API keys that would override your login, the local fallback model, a key for the API-key fallback when it is on, and conflicting `ANTHROPIC_BASE_URL` settings. |
| `nmlx codex --route local\|codex` | Codex on a local model, or plain Codex with your ChatGPT login. |

## In the app

**Integrations → Claude Code**:

- **Route**: Local / Claude / Auto, replacing the earlier Cloud / Local switch.
- **Claude account**: signed-in state and **Log In…**, which opens Terminal with `claude auth login`.
- **Claude quota**: 5-hour and 7-day bars with reset times.
- **Auto** settings: fallback models, Anthropic API key fallback (switch, key entry that shows only the last four characters, daily token cap, tokens billed today), local fallback model, Haiku requests run locally, and switch-early threshold.
- **Last request** and counts per route.

## Settings and endpoints

Stored in `settings.json` under `claude_code`: `route_mode`, `fallback_chain`, `local_model`, `small_tasks_local`, `proactive_threshold`, `upstream_url`, `api_key_fallback` (default `false`), `anthropic_api_key`, `api_key_daily_token_limit` (`0` = no cap). `route_mode: null` follows the older `mode` (cloud → claude, local → local), and setting a route keeps `mode` in step.

- `POST /gateway/claude/v1/messages` and `/v1/messages/count_tokens`: routed. Every other `/gateway/claude/*` path is forwarded to Anthropic unchanged.
- The nMLX key is sent as `X-NMLX-Key` because `Authorization` carries the Claude login. Loopback servers without an API key need none, as elsewhere.
- `GET`/`PUT /admin/api/gateway`: status (config, quota, counters, API-key usage, recent routing events, Claude login state) and settings, for the app. `anthropic_api_key` is write-only: PUT a key to set it, `""` or `null` to remove it.

## Not supported

- **Pooling several subscription accounts** to get around per-account limits is not supported. It conflicts with the providers' terms and would require nMLX to store credentials.
- **Codex Auto**: Codex's docs do not describe forwarding a ChatGPT sign-in through a custom base URL (unlike Claude Code's documented gateway support), so Codex offers Local or direct Codex only.
