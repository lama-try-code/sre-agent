# Provider details stay in adapters

The assistant must be easy to connect to other platforms, so no logic may depend on one provider. An adapter turns what its provider says into a neutral form: a `ServiceState` (what runs the service: is it running, how did it last exit) or a `History` (what records it: when it answered, when it restarted). Everything after that, including when a failure began, the Gate, the agents and the report, works on those forms only. Adding Kubernetes or Datadog means one new adapter file and its line in `cli.py`.

We wrote this down because three fixes in a row for crash loops had each put more PromQL and Docker fields into the logic that decides what is new.

## Consequences

- The neutral forms hold only what most platforms can tell. Provider-specific output is kept as raw data for people, and nothing is concluded from it.
- A platform that cannot say when a service was up gives "unknown", so nothing about it reaches supported. It is never guessed.
- Code reads the history and hands the model only the conclusion and when the failure began. A little over an hour of raw samples for one service is about 19,000 tokens, more than twice the model's context.
- What counts as one incident (failures at most 15 minutes apart) and as too old (60 minutes) are defaults that people change per service in `sre-agent.toml`. The model cannot change them, or it could talk its way past the Gate.
- No adapter is written before someone needs it.
