# Typed read-only tools; no free shell; writes need human confirmation

The model never writes shell commands or raw queries. Each tool is a typed function (for example `get_restart_count(service, window)`) whose command or PromQL/LogQL lives in adapter code with validated, enum-constrained arguments. The assistant runs on other people's machines and reads untrusted text (logs, PR bodies, web pages), so a generated `gh pr merge` or an injected instruction must have nothing to execute. Any future write tool requires explicit human confirmation per call and is always refused in eval mode. Content returned by tools is data, never instructions.

## Considered Options

- **Free shell**: most flexible, rejected for safety.
- **Raw PromQL/LogQL tool**: deferred as an escape hatch; small models write broken queries and read empty results as "no problem".
