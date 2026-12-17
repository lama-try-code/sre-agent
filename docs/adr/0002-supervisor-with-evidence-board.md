# Supervisor topology; specialists share an Evidence Board, never call each other

One Supervisor routes Hypotheses to three Specialists (Infra, App, Knowledge), each with its own responsibility, prompt and tools; Specialists never call each other. They share facts through the Evidence Board: every entry has an id, each Specialist reads all of it and writes only its own entries. This keeps control in one place (step limit, one report writer) while facts travel verbatim instead of through the Supervisor's summaries, and lets the Gate reject any cited id that is not on the board.

## Considered Options

- **Swarm (peer hand-offs)**: rejected for v0.1; with small local models hand-offs loop and no one clearly owns the report.
- **Supervisor relays everything**: rejected; summarizing loses the exact log line or timestamp the next Specialist needs.
- **Specialists suggest the next agent (`suggest_next`)**: deferred; it lets model output steer control flow, so an injected log line could redirect routing. Add only if evals show routing suffers without it.

## Consequences

The Evidence Board entry schema is the contract every adapter and contributor writes to; changing it touches every tool.
