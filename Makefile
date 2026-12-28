COMPOSE = docker compose -f sandbox/docker-compose.yml

.PHONY: up down reset fault-api-stopped fault-worker-stopped heal eval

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
