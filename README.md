# sre-agent

A self-hosted command-line assistant for incident triage. Give it an alert, and it reads your containers and metrics, checks what it finds against runbooks you have reviewed, and writes a triage report.

It diagnoses only. It never restarts, changes or fixes anything, and by default the model runs on your own machine through [Ollama](https://ollama.com).

> **Status:** early (v0.1 in progress). It has been evaluated on one incident so far. See [Limits](#limits).

## How it works

```mermaid
flowchart TD
    A[Alert: free text or Alertmanager JSON] --> S[Supervisor]
    S -->|one hypothesis at a time| I[Infra Specialist]
    S --> K[Knowledge Specialist]
    S -.->|planned| P[App Specialist]
    I <--> D[(Docker, Prometheus)]
    K <--> R[(Knowledge Base: reviewed runbooks)]
    I --> B[Evidence Board]
    K --> B
    B --> G{Gate}
    G --> T[Triage Report: Markdown and JSON]
```

- **The Gate decides, not the model.** A cause counts as supported only with both evidence from a tool, compared with the time before the alert, and a citation from a reviewed document. Anything less is reported as inconclusive. ([ADR-0003](docs/adr/0003-gate-requires-evidence-and-citation.md))
- **Read-only, typed tools.** The model never writes shell commands or raw queries. ([ADR-0004](docs/adr/0004-typed-read-only-tools.md))
- **One Supervisor, separate Specialists.** They share facts through the Evidence Board and never call each other. ([ADR-0002](docs/adr/0002-supervisor-with-evidence-board.md))

The project's terms are defined in [GLOSSARY.md](GLOSSARY.md), and the design decisions are in [docs/adr](docs/adr).

## Quick start

You need [uv](https://docs.astral.sh/uv/), [Ollama](https://ollama.com), Docker with Compose, and `make`. The default model, `qwen2.5:7b`, is a download of about 4.7 GB.

```bash
git clone https://github.com/lama-try-code/sre-agent.git
cd sre-agent
uv sync

# The model, with a larger context than Ollama's default
ollama pull qwen2.5:7b
ollama create sre-qwen2.5:7b -f Modelfile

# The Sandbox: a small app with Prometheus and Loki, to break on purpose
make up

# Runbooks the assistant may cite, and who vetted them
uv run sre-agent kb load sandbox/runbooks --reviewer "Your name"
```

Stop the api, then ask for a triage:

```bash
make fault-api-stopped
uv run sre-agent triage "api does not answer"
make heal
```

The report is written to `reports/report.md` and `reports/report.json`. To triage an Alertmanager webhook payload instead, use `--alert payload.json`.

`make down` stops the Sandbox, and `make reset` also deletes its data.

## Use it on your own services

Edit `sre-agent.toml`: list your containers under `[sources.docker]`, your Prometheus URL and jobs under `[sources.prometheus]`, and load your own Markdown runbooks with `kb load`. The assistant can only ask about the services named there.

`[model]` accepts any OpenAI-compatible endpoint. With a hosted model, the alert and the evidence leave your machine.

## Evaluation

`make eval` breaks the Sandbox, lets the assistant triage it, scores the report with code against an answer key written by a person, and then heals the Sandbox.

| Scenario | Model | Commit | Passed |
|---|---|---|---|
| `api` stopped | `qwen2.5:7b`, 8k context | `1dda3af` | 3 of 3 runs |

Source: [PR 36](https://github.com/lama-try-code/sre-agent/pull/36). Three runs show that the measurement works, not that the assistant is reliable.

By default `make eval` expects [Phoenix](https://github.com/Arize-ai/phoenix) at `127.0.0.1:6006` for tracing. To run without it:

```bash
make eval ARGS=--no-trace
```

The model was chosen with a small tool-calling benchmark: [results/t1-model-benchmark.md](results/t1-model-benchmark.md).

## Limits

- It names the nearest cause its tools can show, not the deeper one a postmortem looks for.
- It sees only the services in `sre-agent.toml`. If a database it does not know about is down, it may blame the service that depends on it.
- It reads container state and metrics. Logs, code changes and suggested fixes are not covered yet.
- Without a runbook that matches, nothing can be supported. This is intended.
- A citation can point to the wrong line of a runbook ([issue 31](https://github.com/lama-try-code/sre-agent/issues/31)), so read the quoted passage before you act on a report.

## Development

```bash
uv run pytest -q
uv run ruff check .
uv run ast-grep scan
```

- **New incidents** are added as a Scenario Pack under `scenarios/`, without changing the agents. A person writes the answer key, not a coding agent ([ADR-0007](docs/adr/0007-code-scored-evals-human-written-answer-keys.md)).
- **New data sources** go in an adapter, and provider details stay there ([ADR-0008](docs/adr/0008-provider-details-stay-in-adapters.md)).
- **Prompt changes** need `make eval` results from before and after.

This is a personal project by [Lam Do](https://github.com/lama-try-code), built with Claude as a coding assistant.
