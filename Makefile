COMPOSE = docker compose -f sandbox/docker-compose.yml

.PHONY: up down fault-api-stopped heal

up:
	$(COMPOSE) up -d --build --wait

down:
	$(COMPOSE) down -v

# Fault: stop the api container from outside the app (no endpoint inside it can do this).
fault-api-stopped:
	$(COMPOSE) stop api

heal:
	$(COMPOSE) up -d --wait
