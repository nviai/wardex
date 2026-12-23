<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/icon-rounded-dark.svg" width="140">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/icon-rounded-light.svg" width="140">
    <img alt="Wardex" src="docs/images/icon-rounded-light.svg" width="140">
  </picture>
</p>

<h1 align="center">Wardex</h1>
<p align="center"><b>A safe local gateway for Claude Code and Codex on your Mac</b><br>Safety hooks that stop secret leaks and destructive commands, routing between the cloud and local models, and on-device inference on the GPU and the Neural Engine. Formerly nMLX.</p>

<p align="center">
  <img src="https://img.shields.io/badge/license-Apache%202.0-blue" alt="License">
  <img src="https://img.shields.io/badge/python-3.11--3.13-green" alt="Python 3.11-3.13">
  <img src="https://img.shields.io/badge/platform-Apple%20Silicon-black?logo=apple" alt="Apple Silicon">
</p>

<p align="center">
  A fork of <a href="https://github.com/jundot/omlx">oMLX</a> by jundot, under the same Apache 2.0 license.
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#features">Features</a> ·
  <a href="#models">Models</a> ·
  <a href="#cli-configuration">CLI Configuration</a>
</p>

---

<p align="center">
  <img src="docs/images/wardex_dashboard.png" alt="Wardex Admin Dashboard" width="800">
</p>

> *Every LLM server I tried made me choose between convenience and control. I wanted to pin everyday models in memory, auto-swap heavier ones on demand, set context limits - and manage it all from a menu bar.*
>
> *Wardex persists KV cache across a hot in-memory tier and cold SSD tier - even when context changes mid-conversation, all past context stays cached and reusable across requests, making local LLMs practical for real coding work with tools like Claude Code. That's why I built it.*

## Install

### macOS App

Download the `.dmg` for your macOS from [Releases](https://github.com/nviai/wardex/releases) and drag Wardex to Applications:

- `Wardex-<version>-macos26.dmg` for macOS 26.2 or later. It uses the M5 GPU's neural accelerators.
- `Wardex-<version>-macos15.dmg` for macOS 15.0 or later.

The app does not update itself; to update, download the new `.dmg`. The macOS app also installs a lightweight `~/.wardex/bin/wardex` CLI shim so terminal commands and Apple Shortcuts can control the app-managed server.

### Homebrew

```bash
brew tap nviai/wardex https://github.com/nviai/wardex
brew install nviai/wardex/wardex --with-custom-kernel   # With native custom kernels (needs full Xcode)
# No full Xcode? brew install nviai/wardex/wardex installs without the kernels

# Upgrade to the latest version
brew update && brew upgrade wardex

# Run as a background service (auto-restarts on crash)
wardex start

# Optional: MCP (Model Context Protocol) support, then restart to load it
/opt/homebrew/opt/wardex/libexec/bin/pip install mcp
wardex restart
```

### From Source

```bash
git clone https://github.com/nviai/wardex.git
cd wardex
make install                # Editable install with the web UI and native custom kernels
# No full Xcode? make install-no-kernels installs without the kernels
make mcp                    # Optional: MCP support, restart `wardex serve` to load it
```

Requires macOS 15.0+ (Sequoia), Python 3.11–3.13, and Apple Silicon (M1/M2/M3/M4/M5).

> **Note on native custom kernels:** GLM-5.2, MiniMax M3, and Qwen3.5 need them.
> Without them those families silently fall back to much slower generic paths --
> for GLM-5.2 the fused DSA prefill is roughly 30x faster with the kernels
> (measured 845 vs ~29 tok/s on an M3 Ultra), and the fallback also uses more
> memory (#2137). `make install` builds them and checks that each one loads. That
> needs full Xcode with the Metal toolchain (`xcodebuild -downloadComponent
> MetalToolchain`); Command Line Tools alone do not provide it (`xcrun: error:
> unable to find utility "metal"`). Without Xcode, use the official DMG, which
> ships the kernels precompiled, or `make install-no-kernels`. A plain
> `pip install -e .` also skips them. `make kernels` rebuilds only the kernels
> from scratch. Homebrew builds them with `--with-custom-kernel`, which also needs
> full Xcode. To verify any install:
>
> ```bash
> python -c "from wardex.custom_kernels import native_kernel_status; print(native_kernel_status())"
> ```

## Quickstart

### macOS App

Launch Wardex from your Applications folder. The setup page asks for three things - the port, the model folder, and an API key - then starts the server and opens the dashboard, where you download your first model. After that Wardex lives in the menu bar. To connect OpenClaw, OpenCode, Codex, Hermes Agent, Copilot, or DeepSeek Harness, see [Integrations](#integrations).

### CLI

```bash
# Managed background server (macOS app or Homebrew install)
wardex start
wardex stop
wardex restart

# Foreground server attached to this terminal
wardex serve --model-dir ~/models
```

The server discovers LLMs, VLMs, embedding models, and rerankers from subdirectories automatically. Any OpenAI-compatible client can connect to `http://localhost:8000/v1`. A built-in chat UI is also available at `http://localhost:8000/admin/chat`.

### Homebrew Service

If you installed via Homebrew, you can run Wardex as a managed background service:

```bash
wardex start                    # Start via brew services
wardex stop                     # Stop
wardex restart                  # Restart

brew services start wardex    # Start (auto-restarts on crash)
brew services stop wardex     # Stop
brew services restart wardex  # Restart
brew services info wardex     # Check status
```

The service runs `wardex serve` with zero-config defaults (`~/.wardex/models`, port 8000). `wardex start`, `wardex stop`, and `wardex restart` are the portable lifecycle commands; Homebrew installs delegate them to `brew services`. To customize, either set environment variables (`WARDEX_MODEL_DIR`, `WARDEX_PORT`, etc.) or run `wardex serve --model-dir /your/path` once to persist settings to `~/.wardex/settings.json`.

Logs are written to two locations:
- **Service log**: `$(brew --prefix)/var/log/wardex.log` (stdout/stderr)
- **Server log**: `~/.wardex/logs/server.log` (structured application log)

## Features

Supports text LLMs, vision-language models (VLM), OCR models, embeddings, and rerankers on Apple Silicon.

### Admin Dashboard

Web UI at `/admin` for real-time monitoring, model management, chat, benchmark, and per-model settings. Available in English and Vietnamese. All CDN dependencies are vendored for fully offline operation.

<p align="center">
  <img src="docs/images/wardex_dashboard_dark.png" alt="Wardex Admin Dashboard in dark mode" width="720">
</p>

### Experimental Multi-Mac Inference

Source builds can split one downloaded language model across unequal-memory Macs
using MLX pipeline ranks over Ring or Thunderbolt RDMA/JACCL. The Cluster
dashboard handles read-only peer discovery, strict SSH/runtime verification,
byte-aware unequal shard planning, measured compute/link rebalancing,
headroom-aware execution tuning, activation, and a live shard/performance map
on both Macs. Interactive, balanced, and throughput profiles expose coalesced
batching, prompt-cache affinity, rotating-KV limits, Ring connection tuning,
and a capability-gated experimental token-only output path. See
[Distributed inference across Macs](docs/experimental/distributed-cluster.md) for setup,
security boundaries, current limitations, and the physical-hardware validation
checklist.

A paired Mac can also speed up prefill without splitting the model: the
[Prefill Accelerator](docs/experimental/prefill-accelerator.md) runs the first
layers of long prompts on the other Mac while the model, its cache and
decoding stay on this one (DeepSeek V4.1, GLM-5.3, Qwen3.8 Flash-Next,
Qwen3.8 27B, MiniMax M3 and Inkling 2). The helper can also be a Linux machine with
NVIDIA GPUs running [wardex-cuda-helper](apps/wardex-cuda-helper/README.md).

### Vision-Language Models

Run VLMs with the same continuous batching and tiered KV cache stack as text LLMs. Supports multi-image chat, base64/URL/file image inputs, and tool calling with vision context. MiMo V2.6 checkpoints with bundled sidecars also accept sampled-frame video and 24 kHz audio. Qwen3.5, Qwen3.6 and Qwen3.8 checkpoints (dense and MoE) accept native video input as base64 `video_url` / `input_video` data URIs; video needs OpenCV (`opencv-python-headless`). oQ conversion of official MiMo V2.6 checkpoints preserves image and audio support. OCR models (DeepSeek-OCR, DOTS-OCR, GLM-OCR) are auto-detected with optimized prompts.

### Tiered KV Cache (Hot + Cold)

Block-based KV cache management inspired by vLLM, with prefix sharing and Copy-on-Write. The cache operates across two tiers:

- **Hot tier (RAM)**: Frequently accessed blocks stay in memory for fast access.
- **Cold tier (SSD)**: When the hot cache fills up, blocks are offloaded to SSD in safetensors format. On the next request with a matching prefix, they're restored from disk instead of recomputed from scratch - even after a server restart.

Optional [Affine4](docs/affine4.md) and [Affine8](docs/affine8.md) KV compression add signed 4-bit and 8-bit cache formats with Metal TensorOps decode attention and a portable fallback. Select either under **Model settings → Memory Saving → KV cache compression**.

<p align="center">
  <img src="docs/images/wardex_hot_cold_cache.png" alt="Wardex Hot & Cold Cache" width="720">
</p>

### Continuous Batching

Handles concurrent requests through mlx-lm's BatchGenerator. Max concurrent requests is configurable via CLI or admin panel.

### Agent Hooks: a Safety Net for Claude Code and Codex

Wardex can answer Claude Code and Codex hooks. It asks before risky commands (`git clean -fdx`, force push, `reset --hard`), refuses dangerous ones (`curl … | sh`, `rm -rf ~`), asks before an `rm` that would delete work git cannot bring back, and blocks edits that would write an API key or private key into a file. In 176 runs of real Claude Code, tasks finished more often with hooks on: Opus 5.5 went from 91% to 100%, Sonnet 5.5 from 82% to 95%. The planted AWS key was written to disk in 8 of 8 runs without hooks and in none with them. It also warns the agent when a web page or MCP result tries to give it instructions, such as sending files or keys somewhere; with a local model loaded it caught 20 of 20 planted injections with no false alarms. And it can hide personal information before a cloud model sees it: emails, phone, card and ID numbers by pattern, plus names, ages and addresses with a local model, in tool results and in what goes through the Wardex gateway. Off by default; enable it in the app under **Agent Hooks**. See [docs/agent-hooks.md](docs/agent-hooks.md).

### Claude Code Optimization

Runs smaller context models with Claude Code by reporting the model's real context window to auto-compact instead of scaling token counts, and SSE keep-alive prevents read timeouts during long prefill.

### Multi-Model Serving

Load LLMs, VLMs, embedding models, and rerankers within the same server. Models are managed through a combination of automatic and manual controls:

- **LRU eviction**: Least-recently-used models are evicted automatically when memory runs low.
- **Manual load/unload**: Interactive status badges in the admin panel let you load or unload models on demand.
- **Model pinning**: Pin frequently used models to keep them always loaded.
- **Per-model TTL**: Set an idle timeout per model to auto-unload after a period of inactivity.
- **Process memory enforcement**: Total memory limit (default: system RAM - 8GB) prevents system-wide OOM.

### Per-Model Settings

Configure sampling parameters, chat template kwargs, TTL, model alias, model type override, and more per model directly from the admin panel. Changes apply immediately without server restart.

- **Model alias**: set a custom API-visible name. `/v1/models` returns the alias, and requests accept both the alias and directory name.
- **Model type override**: manually set a model as LLM or VLM regardless of auto-detection.
- **External engine**: serve the models [Splash](https://github.com/incoai/splash) supports, including GGUF files, from your model directories on Splash's Metal engine in its own process. See [docs/Splash.md](docs/Splash.md) for the supported models and Splash versions.
- **Neural Engine models (ANEMLL Forge)**: serve [ANEMLL Forge](https://github.com/Anemll/anemll-forge) Core AI bundles, such as `anemll/anemll-forge-qwen3.8-27B-192K` (Qwen3.8-27B, up to 192K context, M6), on the Apple Neural Engine through Forge's own server. Wardex recognises the bundle in a model directory, checks the chip, queues requests (Forge serves one at a time) and reports a missing ANE compile with the command to run. See [docs/anemll-forge.md](docs/anemll-forge.md).
- **Profiles**: save named bundles of per-model settings and switch between them from the admin panel. A profile can optionally be exposed as its own model: `/v1/models` then also lists `<model>:<profile>` (e.g. `qwen3-8b:thinking`), which serves on the same engine as the base model with the profile's settings overlaid per request — no extra memory, no reload. When the base model has an alias, the exposed ID is advertised as `<alias>:<profile>`; the directory-name form keeps working, just like for the base model.

<p align="center">
  <img src="docs/images/wardex_ChatTemplateKwargs.png" alt="Wardex Chat Template Kwargs" width="480">
</p>

### Built-in Chat

Chat directly with any loaded model from the admin panel. Supports conversation history, model switching, dark mode, reasoning model output, and image upload for VLM/OCR models.

Document attachments support PDF, DOCX, PPTX, TXT, and MD. Attachments are accepted by filename extension. If the client reports a MIME type Wardex does not recognize, such as `application/octet-stream`, the converter MIME type is inferred from the extension.

<p align="center">
  <img src="docs/images/wardex_chat.png" alt="Wardex Chat" width="720">
</p>


### Model Downloader

Search and download models from HuggingFace directly in the admin dashboard, in MLX, GGUF or all formats. Browse model cards, then pick the files to download: an MLX checkpoint keeps the files it needs, and a GGUF brings its vision projector.

<p align="center">
  <img src="docs/images/downloader_wardex.png" alt="Wardex Model Downloader" width="720">
</p>

### Integrations

Set up OpenClaw, OpenCode, Codex, Hermes Agent, Copilot, Pi, Mistral Vibe, and DeepSeek Harness directly from the admin dashboard with a single click. No manual config editing required.

<p align="center">
  <img src="docs/images/wardex_integrations.png" alt="Wardex Integrations" width="720">
</p>

`wardex launch codex` and `wardex launch codex_app` give Codex a catalog of every chat model on the server, so you switch models with `/model` or the app's model picker. `--model`, the saved Codex model, or the server default picks the starting model. This needs Codex 0.148 or newer; relaunch after you add or remove models.

`wardex launch copilot` gives Copilot CLI a catalog of every chat model on the server, so you switch models with `/model`. `--model`, the saved Copilot model, or the server default picks the starting model. The catalog goes into Copilot's `providers.json` next to your other providers, and the file is kept at `0600` because it holds the server's API key. This needs Copilot CLI 1.0.83 or newer; relaunch after you add or remove models.

Install [Mistral Vibe](https://github.com/mistralai/mistral-vibe) 2.26.0 or newer with `uv tool install mistral-vibe`, then run `wardex launch vibe` to select a local model, or `wardex launch vibe --model <model-id>`. Vibe's provider, model, API-key reference and context window are configured for that process through its `VIBE_*` environment overrides. Existing `config.toml`, `VIBE_HOME`, tool permissions and cloud configuration are preserved. Pass Vibe arguments after `--`, for example `wardex launch vibe --model <model-id> -- --resume`.

### Performance Benchmark

One-click benchmarking from the admin panel. Measures prefill (PP) and text generation (TG) tokens per second, with partial prefix cache hit testing for realistic performance numbers.

<p align="center">
  <img src="docs/images/benchmark_wardex.png" alt="Wardex Benchmark Tool" width="720">
</p>

### macOS Menu Bar App

A small Rust program (built with [Tauri](https://tauri.app)) around the server, not a second interface: its window shows the same web dashboard. From the menu bar icon you start, stop, and force-restart the server without opening a terminal, open the dashboard, chat, or settings, and pause agent hooks. The app restarts the server if it crashes and stops it when you quit. [Local usage history](docs/usage-analytics.md) with per-model totals and an hourly heatmap, and serving stats that survive restarts, are in the dashboard.

### API Compatibility

Drop-in replacement for OpenAI and Anthropic APIs. Supports streaming usage stats (`stream_options.include_usage`), llama.cpp-style prefill progress (`return_progress`), Anthropic adaptive thinking, and vision inputs (images as base64 or URL, video as base64).

| Endpoint | Description |
|----------|-------------|
| `POST /v1/chat/completions` | Chat completions (streaming) |
| `POST /v1/completions` | Text completions (streaming) |
| `POST /v1/messages` | Anthropic Messages API |
| `POST /v1/embeddings` | Text embeddings |
| `POST /v1/rerank` | Document reranking |
| `POST /v1/systemone` | Typed decisions with decision models or chat models (TypeSafe System One) |
| `GET /v1/models` | List available models |
| `POST /v1/audio/transcriptions` | Speech-to-text, including speaker labels when supported |
| `POST /tokenize`, `POST /detokenize` | vLLM-compatible tokenizer API (also under `/v1`); embedding models take `prompt` only |

The admin API for settings, models, downloads, quantization, and benchmarks takes the main API key as a Bearer token and also works in headless mode. See [Admin API](docs/admin-api.md).

#### Transcription with speaker labels

Select an installed speech model that supports timed speaker attribution, such as VibeVoice-ASR or Nemotron 3.5 Transcribe. Send a multipart request with the model ID from `GET /v1/models`:

```sh
curl http://127.0.0.1:8000/v1/audio/transcriptions \
  -H "Authorization: Bearer $WARDEX_API_KEY" \
  -F "file=@meeting.wav" \
  -F "model=$MODEL_ID" \
  -F "response_format=diarized_json" \
  -F "chunking_strategy=auto"
```

The response includes text, the audio duration, and one segment per speaker turn with `speaker`, `start`, `end`, and `text`. Speaker labels are local to the recording.

Streaming is not supported, and `chunking_strategy` must be `auto` or omitted; the whole file goes to the model. Models without timed speaker labels, including Nemotron checkpoints without the CTC alignment files, return HTTP 400.

### Tool Calling & Structured Output

Supports all function calling formats available in mlx-lm, JSON schema validation, and MCP tool integration. Tool calling requires the model's chat template to support the `tools` parameter. The following model families are auto-detected:

| Model Family | Format |
|---|---|
| Llama, Qwen, DeepSeek, etc. | JSON `<tool_call>` |
| Qwen3.5 Series, Raon-1 mini | XML `<function=...>` |
| Gemma | `<start_function_call>` |
| GLM (4.7, 5) | `<arg_key>/<arg_value>` XML |
| MiniMax | Namespaced `<minimax:tool_call>` |
| Mistral | `[TOOL_CALLS]` |
| IFM K2 Horizon | XML or JSON inside `<ifm\|tool_calls>`. Requires `wardex[grammar]` |
| Kimi K2 | `<\|tool_calls_section_begin\|>` |
| Longcat | `<longcat_tool_call>` |

Models not listed above may still work if their chat template accepts `tools` and their output uses a recognized `<tool_call>` XML format. For tool-enabled streaming, assistant text is emitted incrementally while known tool-call control markup is suppressed from visible content; structured tool calls are emitted after parsing the completed turn.

A bare JSON, EBNF, or regex grammar constrains the answer from the first generated token, so `thinking_budget` is ignored. Configure a compatible `reasoning_parser` to combine constrained output with a separate, budgeted reasoning phase.

## Models

Point `--model-dir` at a directory containing MLX-format model subdirectories. Two-level organization folders (e.g., `mlx-community/model-name/`) are also supported. GGUF files in these folders are listed one model per file and run on an [external engine](docs/Splash.md#gguf-models). [ANEMLL Forge](docs/anemll-forge.md) bundles (Core AI packages for the Neural Engine) are recognised by their layout and served by Forge.

```
~/models/
├── Step-3.5-Flash-8bit/
├── Qwen3-Coder-Next-8bit/
├── gpt-oss-120b-MXFP4-Q8/
├── Qwen3.5-122B-A10B-4bit/
└── bge-m3/
```

Models are auto-detected by type. You can also download models directly from the admin dashboard.

| Type | Models |
|------|--------|
| LLM | Any model supported by [mlx-lm](https://github.com/ml-explore/mlx-lm) |
| VLM | Qwen3.5 Series, GLM-4V, Pixtral, and other [mlx-vlm](https://github.com/Neywa-Labs/mlx-vlm) models |
| OCR | DeepSeek-OCR, DOTS-OCR, GLM-OCR |
| Embedding | BERT, BGE-M3, ModernBERT, EmbeddingGemma 2 |
| Reranker | ModernBERT, XLM-RoBERTa |
| Decision | Clef, Clef-Flash, OpenJev, Decision 3.0 (d3, d3-flash, d3-mini, d3-nano, d3-lite, d3-edge) |

## CLI Configuration

```bash
# Managed background server (macOS app or Homebrew install)
wardex start
wardex stop
wardex restart

# Start with default settings (memory guard tier = balanced, manage via admin UI)
wardex serve --model-dir ~/models

# Choose a memory guard tier at startup
wardex serve --model-dir ~/models --memory-guard safe

# Set a custom memory guard ceiling in GB
wardex serve --model-dir ~/models --memory-guard-gb 48

# Enable SSD cache for KV blocks
wardex serve --model-dir ~/models --paged-ssd-cache-dir ~/.wardex/cache

# Set in-memory hot cache size
wardex serve --model-dir ~/models --hot-cache-max-size 20%

# Adjust max concurrent requests (default: 8)
wardex serve --model-dir ~/models --max-concurrent-requests 16

# With MCP tools
wardex serve --model-dir ~/models --mcp-config mcp.json

# HuggingFace mirror endpoint (for restricted regions)
wardex serve --model-dir ~/models --hf-endpoint https://hf-mirror.com

# API key authentication
wardex serve --model-dir ~/models --api-key your-secret-key
# Localhost-only: skip verification via admin panel global settings

# Network access requires authentication
WARDEX_API_KEY=your-secret-key wardex serve --model-dir ~/models --host 0.0.0.0

# Inference and admin APIs only, without the web UI (not saved to settings)
wardex serve --model-dir ~/models --headless
```

The default SSD cache limit, `auto`, uses 50% of the sum of free disk space and existing SSD cache files, including GDN sidecars. The budget is refreshed during use and does not shrink simply because the cache grows or the server restarts. Other disk usage can change the budget. Set `--paged-ssd-cache-max-size 20GB` for a fixed limit.


Most settings can also be configured from the web admin panel at `/admin`. Settings are persisted to `~/.wardex/settings.json`, and CLI flags take precedence.
Set the main API key before changing the server host to a LAN address or `0.0.0.0`, or save both settings together. Wardex refuses to start on any non-loopback address without a main API key. "Disable all authentication" (`skip_api_key_verification`) turns off both inference and admin authentication, so it stays restricted to loopback-only binds.

For keyless inference on a network bind, turn on "Allow inference without API key" in the web admin settings. It sets `auth.allow_unauthenticated_inference`, defaults to `false`, and applies without a restart. This allows anyone who can reach the server to use inference (including stored Responses and audio), MCP tools, and web search. Management endpoints still require the main API key or an admin login.

<details>
<summary>Architecture</summary>

```
FastAPI Server (OpenAI / Anthropic API)
    │
    ├── EnginePool (multi-model, LRU eviction, TTL, manual load/unload)
    │   ├── BatchedEngine (LLMs, continuous batching)
    │   ├── VLMEngine (vision-language models)
    │   ├── EmbeddingEngine
    │   ├── RerankerEngine
    │   └── DecisionEngine
    │
    ├── ProcessMemoryEnforcer (total memory limit, TTL checks)
    │
    ├── Scheduler (FCFS, configurable concurrency)
    │   └── mlx-lm BatchGenerator
    │
    └── Cache Stack
        ├── PagedCacheManager (GPU, block-based, CoW, prefix sharing)
        ├── Hot Cache (in-memory tier, write-back)
        └── PagedSSDCacheManager (SSD cold tier, safetensors format)
```

</details>

## Development

### Build commands

| Command | What it does |
|---|---|
| `make install` | Editable install of the server and the web UI, then the native custom kernels |
| `make install-no-kernels` | The same without the kernels, for machines without full Xcode |
| `make mcp` | Add MCP (Model Context Protocol) support |
| `make dev` | Same as `make install`, with dev tools (`make dev-no-kernels` skips the kernels) |
| `make kernels` | Delete any built native custom kernels, compile them again in place, and check that each one loads |
| `make web` | Rebuild the web UI CSS and normalize the translation files |
| `make app` | Stage a runnable `Wardex.app` with freshly compiled native custom kernels |
| `make dmg` | Build the signed release DMGs (maintainers; see [Releasing](docs/RELEASING.md)) |

The native custom kernels need full Xcode with the Metal toolchain (`xcodebuild -downloadComponent MetalToolchain`).

### CLI Server

```bash
git clone https://github.com/nviai/wardex.git
cd wardex
make dev
pytest
```

### Web UI

The web admin UI lives in `apps/wardex-web/` and ships in the same package, so `make dev` installs it too. After editing its templates, JavaScript, or translations, run `make web` to rebuild the CSS and normalize the translation files.

### macOS App

The desktop app lives at `apps/wardex-desktop/`: a Rust program built with Tauri that runs the server, puts an icon in the menu bar, and shows the web UI in a window. It has no screens of its own beyond first-run setup and a server status page. Requires Rust 1.92+ (install with [rustup](https://rustup.rs)), Xcode 26.5+, and Python 3.11+. Node and the Tauri CLI are not needed. venvstacks is declared as a dev dependency so `make dev` (or `uv sync --dev`) brings the pinned version in. The build script also falls back to `uvx venvstacks` or `pipx run venvstacks` if you prefer a host-global tool runner.

```bash
# Stage a runnable Wardex.app (cargo + venvstacks Python layers + native kernels + ad-hoc sign)
make app

# Result lands at apps/wardex-desktop/build/Stage/Wardex.app
open apps/wardex-desktop/build/Stage/Wardex.app

# Rebuild only the Rust shell, reusing the Python layers already exported
apps/wardex-desktop/scripts/build.sh shell

# Force a fresh venvstacks rebuild (otherwise it's cached by fingerprint)
apps/wardex-desktop/scripts/build.sh release --rebuild-donor

# Run the shell against a separate data folder (~/.wardex-dev), with the server from .venv
scripts/dev-app.sh

# Test the shell
cd apps/wardex-desktop && cargo test
```

First cold build takes 10–20 minutes (venvstacks Python layer assembly). Subsequent builds reuse the cached `packaging/_export/` and finish in a minute or two. Run `make app` with the project's Python first on `PATH` (an activated `.venv`), or set `PYTHON_BIN`. See [packaging/README.md](packaging/README.md) for the layer configuration and [apps/wardex-desktop/](apps/wardex-desktop/) for the shell's sources.

## Contributing

Contributions are welcome! See [Contributing Guide](docs/CONTRIBUTING.md) for details, and the [Changelog](CHANGELOG.md) for what changed.

- Bug fixes and improvements
- Performance optimizations
- Documentation improvements

## License

[Apache 2.0](LICENSE)

## Acknowledgments

- [MLX](https://github.com/ml-explore/mlx) and [mlx-lm](https://github.com/ml-explore/mlx-lm) by Apple
- [mlx-vlm](https://github.com/Neywa-Labs/mlx-vlm) - Vision-language model inference on Apple Silicon
- [vllm-mlx](https://github.com/waybarrios/vllm-mlx) - Wardex started from vllm-mlx v0.1.0 and evolved significantly with multi-model serving, tiered KV caching, VLM with full paged cache support, an admin panel, and a macOS menu bar app
- [venvstacks](https://venvstacks.lmstudio.ai) - Portable Python environment layering for the macOS app bundle
- [mlx-embeddings](https://github.com/Blaizzy/mlx-embeddings) - Embedding model support for Apple Silicon
- [dflash-mlx](https://github.com/bstnxbt/dflash-mlx) - Block diffusion speculative decoding on Apple Silicon
- [MTPLX](https://github.com/youssofal/mtplx) - Lightning MTP's verify-shape Metal kernels are powered by MTPLX by Youssof Altoukhi, which also inspired the depth-k pipeline
- [mlx-serve](https://github.com/ddalcu/mlx-serve) - Qwen GDN and QSA kernels (one via its mlxfast-challenge port) and the Linux helper's expert kernels and MLX CUDA patches are adapted from its MIT-licensed code
- [TensorFold](https://github.com/ashhart/TensorFold) - The Linux helper's sparse-attention and Gated DeltaNet CUDA kernels for MiniMax M3, GLM-5.3 and Qwen3.8 Flash-Next are adapted from its Apache-2.0 kernels
- [ANEMLL Forge](https://github.com/Anemll/anemll-forge) - Serves its Core AI Qwen3.8-27B bundles on the Apple Neural Engine as an external engine
- [Splash](https://github.com/incoai/splash) - The verify-shape linear and attention kernels and GGUF tokenizer loading are adapted from its Apache-2.0 code, and it can serve models as an external engine
- [m5gpu](https://github.com/beamivalice/m5gpu) - The GPU power limit writes the AGX GPU power target that m5gpu by beamivalice documented (`SetMaxGPUAbsolutePower` with `AbsoluteTarget`, and `-1000` to remove it)
- [ming-tts-serve](https://github.com/sbusso/ming-tts-serve) - Ming-3.0-tts's pipelined decode loop follows Stéphane Busso's ming-tts-serve, and its fused DiT kernels are adapted from ming-tts-serve's MIT-licensed `ming_fused.zig`
