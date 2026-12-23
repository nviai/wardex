# Changelog

Versions before 1.0.0 are releases of [oMLX](https://github.com/jundot/omlx), which Wardex is forked from (at 0.8.1). The `v0.*` history in this repository is oMLX's.

## 1.0.0rc1 (unreleased)

First Wardex release candidate. Compared with oMLX 0.8.1:

### Added

- **Agent hooks** for Claude Code and Codex: ask before risky commands, refuse dangerous ones, block edits that would write secrets to a file, warn about instructions hidden in web pages and MCP results, and mask personal information. Off by default. See [docs/agent-hooks.md](docs/agent-hooks.md).
- **Hybrid gateway**: route Claude Code and Codex between the cloud and local models. See [docs/hybrid-gateway.md](docs/hybrid-gateway.md).
- **ANEMLL Forge engine**: serve Core AI bundles on the Apple Neural Engine. See [docs/anemll-forge.md](docs/anemll-forge.md).
- **New macOS app** built with Tauri: a menu bar icon, a server supervisor and the web dashboard in a window. You can move the data folder from its menu.
- Claude Code and Codex routing in the dashboard, under Settings > Integrations.
- Support for `qwen4_moe` models such as Qwen4-35B-A3B.

### Changed

- The project, command, data folder and environment variables are now `wardex`, `~/.wardex` and `WARDEX_*`.
- MLX backends upgraded: mlx-lm `c4c9c76`, mlx-vlm 0.8.4, mlx-audio 0.6.10, transformers 5.27. MLX stays at 0.32.4.
- The interface is available in English and Vietnamese.
- The upstream community site (omlx.ai) is off unless `WARDEX_ENABLE_OMLX_AI=1` is set.

### Removed

- The Swift macOS app, with its Ask AI, menu bar metrics and self-updater. Update by downloading the new DMG.
- Interface languages other than English and Vietnamese.
