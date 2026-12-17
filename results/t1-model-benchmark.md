# T1: tool-calling benchmark (#7)

Run on 2026-12-17 with `uv run python -m sre_agent.benchmark` (config: `sre-agent.toml`).
Machine: RTX 4070 12 GB, 16 GB RAM, Windows 11. Runtime: Ollama, OpenAI-compatible API at `/v1`, temperature 0.
10 cases, all 11 stub tools bound at once, one run each.

| model | correct tool | args correct | malformed | mean latency (s) |
|---|---|---|---|---|
| qwen2.5:7b via Ollama | 100% | 100% | 0% | 0.37 |
| llama3.1:8b via Ollama | 90% | 80% | 10% | 0.31 |

- "args correct" means the arguments pass the tool's typed schema and match the expected values given in the case.
- Latency is measured with both models already loaded (second run). A first run after a cold start gave 8.19 s and 4.21 s, because loading into VRAM is counted. Calls that fail are included in the mean.

**Chosen:** `qwen2.5:7b` through Ollama, recorded under `[model]` in `sre-agent.toml`.

## Finding: LookAtMyQuant

LookAtMyQuant installed under WSL2 on an RTX 4070 (SM 89) but served no model: the Qwen3.5-4B Turbo4 build failed because its kernels target SM 90 only (NVRTC_ERROR_INVALID_OPTION), and the Inkling-2-Mini 3.9GB build failed at Triton compile time (no C compiler in WSL; `build-essential` might fix it). Dropped for time; Ollama used as the runtime.
