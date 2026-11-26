# Hybrid Claude gateway

Status: experimental

Run Claude Code on your own Claude plan, on a local model, or on your plan with an automatic switch to a local model when the plan's quota runs out. nMLX never sees or stores your Claude credentials: Claude Code keeps its own login, and the gateway forwards it to Anthropic unchanged. Claude Code supports this setup: with only `ANTHROPIC_BASE_URL` set, its saved claude.ai login stays the active credential and gateways must forward `Authorization` and the OAuth capability in `anthropic-beta` (Claude Code docs, *LLM gateway*).

## Routes

| Route | What happens |
|---|---|
| **Local** | Every request runs on a local model (the existing `nmlx launch claude` local mode). |
| **Claude** | Every request goes to Anthropic through nMLX. Quota is tracked; nothing is rerouted. |
| **Auto** | Requests go to Anthropic. When quota runs out they move along the fallback chain, then to a local model, and return to Claude after the reset time. |

In **Auto**:

- nMLX reads `anthropic-ratelimit-unified-*` headers on every response. A 429 counts as exhausted quota only when its unified status is `rejected`; ordinary rate limiting is passed back to Claude Code, which retries by itself.
- **Model quota** (for example a model's weekly limit): the same request is retried on the next model in the fallback chain, transparently.
- **Account quota** (5-hour or 7-day window): every Claude model is blocked, so the request goes straight to the local model until the reset time in the headers.
- **Switch early**: at 90 % or 95 % of a window the gateway moves to local before Claude blocks you (100 % = only when blocked).
- **Haiku requests run locally** (optional): requests for a Haiku model, typically quick tasks and subagents, go to a local model to save quota.
- Before a request goes local, the gateway drops signed thinking blocks and Claude-only fields. If the conversation is larger than the local model's context window it returns a clear error suggesting `/compact` instead of truncating.
- Claude Code's own `fallbackModel` chain is not affected; it handles overloaded models, not quota.

## Use it

```bash
claude auth login                       # once, with Claude Code itself
nmlx claude --route auto                # this session only; nothing global changes
nmlx claude --route auto --fallback claude-sonnet-5-5 --local-model <local-model-id>
nmlx claude --route claude -- -p "hi"   # arguments after -- go to claude
```

`nmlx claude` passes a `claude --settings` layer (`~/.nmlx/claude-settings.json`, mode 0600) and the child environment: `ANTHROPIC_BASE_URL=<server>/gateway/claude` and `ANTHROPIC_CUSTOM_HEADERS` with `X-NMLX-Key` and the per-session route. `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are removed from the child so your login is used.

Other commands:

| Command | What it does |
|---|---|
| `nmlx use gateway [--route auto]` | Make plain `claude` use the gateway by editing only `env.ANTHROPIC_BASE_URL` and `env.ANTHROPIC_CUSTOM_HEADERS` in `~/.claude/settings.json`. |
| `nmlx use direct` | Restore those two keys exactly as they were (kept in `~/.nmlx/managed.json`). Keys you edited since are left alone. |
| `eval "$(nmlx env --route auto)"` | Gateway for the current shell only. |
| `nmlx status [--json]` | Server, route, quota (5h/7d and reset times), last request, Claude login, agent hooks. |
| `nmlx doctor` | Checks the server, Claude Code install and login, API keys that would override your login, the local fallback model, and conflicting `ANTHROPIC_BASE_URL` settings. |
| `nmlx codex --route local\|codex` | Codex on a local model, or plain Codex with your ChatGPT login. |

## In the app

**Integrations → Claude Code**:

- **Route**: Local / Claude / Auto, replacing the earlier Cloud / Local switch.
- **Claude account**: signed-in state and **Log In…**, which opens Terminal with `claude auth login`.
- **Claude quota**: 5-hour and 7-day bars with reset times.
- **Auto** settings: fallback models, local fallback model, Haiku requests run locally, and switch-early threshold.
- **Last request** and counts per route.

## Settings and endpoints

Stored in `settings.json` under `claude_code`: `route_mode`, `fallback_chain`, `local_model`, `small_tasks_local`, `proactive_threshold`, `upstream_url`. `route_mode: null` follows the older `mode` (cloud → claude, local → local), and setting a route keeps `mode` in step.

- `POST /gateway/claude/v1/messages` and `/v1/messages/count_tokens`: routed. Every other `/gateway/claude/*` path is forwarded to Anthropic unchanged.
- The nMLX key is sent as `X-NMLX-Key` because `Authorization` carries the Claude login. Loopback servers without an API key need none, as elsewhere.
- `GET`/`PUT /admin/api/gateway`: status (config, quota, counters, recent routing events, Claude login state) and settings, for the app.

## Not supported

- **Pooling several subscription accounts** to get around per-account limits is not supported. It conflicts with the providers' terms and would require nMLX to store credentials.
- **Codex Auto**: Codex's docs do not describe forwarding a ChatGPT sign-in through a custom base URL (unlike Claude Code's documented gateway support), so Codex offers Local or direct Codex only.
