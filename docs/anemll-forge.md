# ANEMLL Forge engine

[ANEMLL Forge](https://github.com/Anemll/anemll-forge) runs Qwen3.8-27B on the Apple Neural Engine from Apple Core AI `.aimodel` packages, with a DFlash2 speculative drafter. Wardex can serve a Forge bundle as an external engine: the model is listed in Wardex's model list, API, dashboard and usage statistics like any other, and Forge's own server runs the inference in a separate process.

Forge bundles are neither MLX nor GGUF checkpoints, so only this engine serves them. Wardex recognises a bundle in a model directory by its layout and serves it through Forge without a per-model setting.

The bundle this page is written for is [`anemll/anemll-forge-qwen3.8-27B-192K`](https://huggingface.co/anemll/anemll-forge-qwen3.8-27B-192K) (release 0.2.1, up to 192K context, M6 only). The release 0.2 bundle [`anemll/anemll-forge-qwen3.8-27B`](https://huggingface.co/anemll/anemll-forge-qwen3.8-27B) (8K to 64K context, M5 family and M6) works the same way.

## Requirements

| | 192K bundle (release 0.2.1) | 64K bundle (release 0.2) |
| --- | --- | --- |
| Chip | M6 only: its attention uses FP8, which the M5 Neural Engine compiler rejects | M5, M5 Pro, M5 Max or M6 (the M5 derives its own build once on first start) |
| macOS | macOS 27 with a matching Xcode 27 / Core AI SDK (the Swift bridge needs `CoreAI`) | same |
| Memory | 32 GB or more; 128K is the comfortable maximum on 32 GB | 32 GB or more |
| Disk | 15.6 GB download, about 10 GB more per compiled context cap, plus the ANE compile cache | about 16 GB |
| Python | Python 3.11 in Forge's own virtual environment | same |

## Setup on the M6

1. Clone Forge and create its inference environment. It needs its own Python 3.11; Wardex never installs Forge's packages into its own environment.

   ```sh
   git clone https://github.com/Anemll/anemll-forge.git ~/anemll-forge
   cd ~/anemll-forge
   python3.11 -m venv .venv
   .venv/bin/python -m pip install --upgrade pip
   .venv/bin/python -m pip install -r requirements-inference.txt
   .venv/bin/python forge.py doctor
   ```

2. Build the Swift bridge the server needs:

   ```sh
   xcrun swiftc --version
   bash coreai/swift_bridge/build.sh
   ```

3. Download the bundle into one of Wardex's model directories (the default is `~/.wardex/models`; use your own if you configured another). The smaller `gu2a3` drafter is optional.

   ```sh
   export FORGE_192K="$HOME/.wardex/models/anemll-forge-qwen3.8-27B-192K"
   hf download anemll/anemll-forge-qwen3.8-27B-192K \
     --local-dir "$FORGE_192K" --exclude "drafter/gu2a3/*"
   ```

   `hf` comes with `huggingface_hub`, which Forge's requirements install (`~/anemll-forge/.venv/bin/hf`).

4. Point Wardex at the checkout: **Settings → Integrations → ANEMLL Forge** in the macOS app or the web admin, or the environment:

   ```sh
   export WARDEX_ANEMLL_FORGE_PATH="$HOME/anemll-forge"
   # Only when Forge's Python is not <checkout>/.venv/bin/python:
   export WARDEX_ANEMLL_FORGE_PYTHON="$HOME/anemll-forge/.venv/bin/python"
   ```

   `~/anemll-forge` is also where Wardex looks when nothing is configured.

5. Check what Wardex sees:

   ```sh
   wardex forge doctor
   ```

   It prints the chip, the checkout, Python and Swift bridge it would use, each Forge bundle in the model directories with its builds and context entries, the build, context cap and drafter Wardex would serve it with, and the matching compile command; then it runs `forge.py doctor` with Forge's Python.

6. Compile the bundle for this Mac's Neural Engine, once per context cap and per macOS version:

   ```sh
   wardex forge compile anemll-forge-qwen3.8-27B-192K            # the configured cap (16K by default)
   wardex forge compile anemll-forge-qwen3.8-27B-192K --ctx 64K
   ```

   This runs, with Forge's Python and the same build and drafter Wardex serves:

   ```sh
   cd ~/anemll-forge && .venv/bin/python forge.py compile --ctx 16K \
     --build "$FORGE_192K/coreai/m6-192k" \
     --draft "$FORGE_192K/drafter/all3/dflash2_lut4_gptq_nohead.aimodel"
   ```

   Ctrl-C is safe: finished packages stay compiled and a rerun resumes. `--dry-run` prints the command without running it, and `--force` recompiles every package.

7. Start Wardex (`wardex serve`, or the app) and use the model like any other, for example:

   ```sh
   curl http://127.0.0.1:8000/v1/chat/completions -H 'Content-Type: application/json' \
     -d '{"model":"anemll-forge-qwen3.8-27B-192K","messages":[{"role":"user","content":"Hello"}]}'
   ```

   The first request starts Forge (`forge.py serve`) on a free loopback port and waits until its `/health` answers. Loading compiled packages takes seconds to a few minutes.

## Settings

All under **Settings → Integrations → ANEMLL Forge** (`integrations` in `settings.json`):

| Setting | Default | Meaning |
| --- | --- | --- |
| `anemll_forge_path` | `~/anemll-forge` | The Forge checkout (`forge.py`). `WARDEX_ANEMLL_FORGE_PATH` overrides it. |
| `anemll_forge_python` | `<checkout>/.venv/bin/python` | Python of Forge's inference environment. `WARDEX_ANEMLL_FORGE_PYTHON` overrides it. Compile and serve must use the same Python: Forge's compile cache is keyed by the Python executable. |
| `anemll_forge_ctx` | 16K | Context cap. Wardex uses the largest context entry of the build at or below it (8K, 16K, 32K, 64K, 96K, 128K, 192K for the 192K bundle). A model's own **Max context window** setting takes precedence. Each cap is compiled separately. |
| `anemll_forge_drafter` | `auto` | `auto` (the release default: `drafter/all3` in the 192K bundle, `drafter/dflash2_lut4_gptq.aimodel` in the 64K bundle), `off` (plain decoding, slower), a drafter folder of the bundle such as `gu2a3`, or a path to a `.aimodel` package. |
| `anemll_forge_port` | a free port | Fixed loopback port for Forge's server. |
| `anemll_forge_startup_timeout_s` | 900 | How long Wardex waits for Forge to serve after launch. |
| `anemll_forge_allow_compile` | off | Let a load compile what is not compiled yet instead of failing (then Wardex waits up to 4 hours). Never applies to the pinned-model preload at startup: an uncompiled pinned model fails to preload with the compile command, so an app start is never held for hours. |
| `anemll_forge_skip_chip_check` | off | Skip Wardex's chip check. `WARDEX_ANEMLL_FORGE_SKIP_CHIP_CHECK=1` does the same. |

## How Wardex runs Forge

- **Discovery.** A folder with `model/config.json`, `model/tokenizer.json` and a Core AI build (`coreai/manifest.json`, or `coreai/<name>/manifest.json` such as `coreai/m6-192k`) whose chunk packages are present is a Forge bundle. Its context length is the largest entry of its manifest, and it is listed as a text model whose engine is ANEMLL Forge. The Qwen `config.json` at the top of the bundle does not make it an MLX model. `/v1/models` lists the bundle only while Forge can serve it (checkout configured, chip supported); the admin model list shows it with the reason otherwise.
- **Launch.** Wardex runs `forge.py serve --runtime coreai --model <bundle>/model --build <build> --ctx <cap> --host 127.0.0.1 --port <port>` with `--draft <package> --drafter <its folder>` (or `--plain`), from the checkout, in a process group a watchdog stops if Wardex exits. Its output goes to `<log dir>/anemll-forge/<model>.log`. Unloading the model stops the process.
- **Not compiled yet.** When Forge reports that packages still need compiling (`[ANE compile] N of M packages are not compiled yet`), Wardex stops it and fails the load with the exact `forge.py compile` command and `wardex forge compile <model>`, instead of waiting hours for the compile. This also catches a cap with no compiled capped build, where Forge would otherwise compile the full 192K build (2 h 11 min).
- **Chip check.** A build whose attention uses FP8 without an M5 function set (the 192K release) fails on an M5 or earlier with that reason; builds that carry M5 functions (release 0.2) load on the M5 family. Chips before the M5 are refused. The chip comes from `sysctl` (`machdep.cpu.brand_string`, else `hw.model`); an unknown chip is left to Forge's own check.
- **One request at a time.** Forge serves one request at a time. Wardex queues requests to it; the model's stats show `queued_requests`, `max_queued_requests` and `max_concurrent_requests: 1`, and a queued request keeps the model from being unloaded as idle.
- **Requests.** Wardex forwards `max_tokens`, `temperature`, `top_p`, `top_k`, `min_p`, `presence_penalty`, `stop`, `seed` and `tools`, and from `chat_template_kwargs` the keys `enable_thinking`, `reasoning_effort` and `preserve_thinking`. With thinking on, Wardex's thinking budget goes to Forge as `thinking_budget`. Forge has no repetition or frequency penalty; those are dropped. Thinking is off unless the request or the model's settings turn it on, as in Forge. Images are refused: the model serves text only. Plain completions (`/v1/completions`) are refused; chat, Responses and Messages requests work.
- **Responses.** Forge returns thinking as `reasoning_content`; Wardex puts it back inside `<think>` tags for its reasoning parser, so clients get it the usual way. Tool calls come back structured and keep their ids. Prompt, completion and cached token counts come from Forge's usage report. A request Forge rejects (for example a prompt longer than the context cap) comes back as a 400 error with Forge's message.

## Measured on an M6

Apple M6, 32 GB, macOS 27.2.1, `anemll-forge-qwen3.8-27B-192K` served through Wardex at the default 16K cap with the `all3` drafter (2026-11-29):

| | Result |
|---|---|
| Compile, 16K cap (18 packages) | 5 min 48 s, once |
| First load of the Forge server | about 40–46 s |
| Decode, prose (500 tokens) | 21.7 tok/s |
| Decode, code (500 tokens) | 41.1 tok/s |
| Prefill, 8,207-token prompt | 27.1 s to first token (about 300 tok/s) |
| Streaming, thinking on/off, tool calls | work through `/v1/chat/completions` |

The first request right after compiling once failed inside Forge with `BridgeError … ANEProgramProcessRequestDirect() Failed … Request cancelled`; the same request worked after a restart. Wardex now reports such a failure as an error with the Forge log line instead of an empty answer.

## Limits

- **M6 only for 192K.** The release 0.2.1 packages do not run on the M5 family. Use the release 0.2 bundle (up to 64K) there.
- **Compile times.** Measured on M6 by the Forge authors: about 9 minutes for a 16K cap, about 46 minutes for 96K, 2 h 11 min for all entries up to 192K. Each cap is compiled once and takes about 10 GB more disk in `~/.anemll-forge/builds/`.
- **Recompile after macOS updates.** The ANE compile cache is per macOS build and per Python executable. After a macOS update, or with another Python, the next start reports the packages as not compiled; run `wardex forge compile` again.
- **One client.** Requests queue; concurrent users wait for each other. The admin benchmark talks to Forge directly and also runs one request at a time.
- **No authentication.** Forge's API has none. Wardex binds it to 127.0.0.1 and does not expose it.
- **Memory.** The weights live in Forge's process. Wardex counts that process group's footprint, and at least the build's size on disk, as the model's memory.

## Troubleshooting

- *ANEMLL Forge is not configured*: set the checkout path (step 4).
- *No Python environment for ANEMLL Forge*: create `<checkout>/.venv` (step 1) or set the Forge Python.
- *The ANEMLL Forge Swift bridge is not built*: run `bash coreai/swift_bridge/build.sh` in the checkout.
- *uses FP8 attention, which only the M6 Neural Engine compiles*: the 192K bundle on an M5; use the 64K bundle.
- *has not compiled … for this Mac*: run the printed command, or `wardex forge compile <model>`.
- Anything else Forge reports at startup is in the error and in `<log dir>/anemll-forge/<model>.log`; `wardex forge doctor` runs Forge's own checks.

## Tests

`tests/test_anemll_forge_engine.py` runs against a fake `forge.py` that serves Forge's API shapes (health, streamed `reasoning_content`, tool calls streamed name first, usage), can announce a first-start compile or fail at startup, and runs requests concurrently so the engine's queue is what keeps them one at a time. No Forge checkout, model download or Neural Engine is needed:

```sh
python -m pytest -q tests/test_anemll_forge_engine.py
```
