COMPOSE = docker compose -f sandbox/docker-compose.yml

.PHONY: up down reset fault-api-stopped heal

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

heal:
	$(COMPOSE) up -d --wait
