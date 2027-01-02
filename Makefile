COMPOSE = docker compose -f sandbox/docker-compose.yml

.PHONY: up down reset fault-api-stopped fault-worker-stopped heal eval eval-matrix

up:
	$(COMPOSE) up -d --build --wait

down:
	$(COMPOSE) down

# Also deletes the database, metrics and logs.
reset:
	$(COMPOSE) down -v

# Fault: stop the api container from outside the app (no endpoint inside it can do this).
fault-api-stopped:
	$(COMPOSE) stop api

# Fault: the same for the worker. It does not react to the stop signal, so Docker ends it by force after 10 s (exit 137).
fault-worker-stopped:
	$(COMPOSE) stop worker

heal:
	$(COMPOSE) up -d --wait

# Every Scenario against the running Sandbox (`make up`), with Phoenix on; results in reports/eval/.
# Other options: make eval RUNS=1 ARGS=--no-trace
RUNS ?= 3
eval:
	uv run --locked --group eval python -m sre_agent.evaluate --runs $(RUNS) --commit $(shell git rev-parse HEAD) $(if $(shell git status --porcelain),,--clean) $(ARGS)

# The stress matrix (issue #32). The Alerts of alerts.<set>.json in each folder of scenarios/stress-matrix, by default "development".
# A short one: make eval-matrix ARGS="--runs 2 --short-waits"; after an interruption: ARGS="--continue <eval id>" and the same options.
eval-matrix:
	uv run --locked --group eval python -m sre_agent.evaluate --matrix --commit $(shell git rev-parse HEAD) $(if $(shell git status --porcelain),,--clean) $(ARGS)
