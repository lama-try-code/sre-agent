# Self-hosted, local-first, CLI-first; MCP is optional

The assistant runs on the user's own machine or server, never as a hosted service: it is a community project, and a SaaS would mean holding other people's credentials, multi-tenancy and model costs, while contributors could not run what they change. Data sources are reached through CLIs and HTTP APIs the user already has (`gh`, Prometheus, Loki); MCP is a connection a user may configure, not the default, and the repo ships no MCP server. Models are configuration, so a user brings their own (local or paid).

## Considered Options

- **SaaS**: rejected for the reasons above; the core is kept separate from the CLI so another front end can be added later.
- **MCP-first**: rejected; most sources already have a CLI, and requiring MCP adds a moving part for every user.
