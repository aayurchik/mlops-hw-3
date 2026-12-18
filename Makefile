.RECIPEPREFIX := >
CONFIG ?= baseline
SPLIT ?= eval
CONCURRENCY ?= 1
PROMPT_PATH ?= prompts/system_v1.txt
OUTPUT ?= results/$(CONFIG)/$(SPLIT).json
COMPOSE ?= docker compose

.PHONY: build db schema seed index up down logs health test test-db eval-db eval load validate release-check clean

build:
> docker compose build

db:
> docker compose up -d --wait db

schema: db
> docker compose exec -T db psql -v ON_ERROR_STOP=1 -U nimbus -d nimbusdesk < nimbus/storage/schema.sql

seed:
> docker compose run --rm --no-deps agent python -m nimbus.seed
> $(MAKE) index

index:
> docker compose run --rm --no-deps -e CONFIG=$(CONFIG) agent python -m nimbus.agent.retrieval

up:
> $(MAKE) build
> $(MAKE) schema
> $(MAKE) seed
> CONFIG=$(CONFIG) docker compose up -d

down:
> docker compose down

logs:
> docker compose logs -f

health:
> curl -fsS http://localhost:8000/health

test-db: db
> docker compose exec -T db psql -U nimbus -d postgres -tAc "select 1 from pg_database where datname='nimbusdesk_test'" | grep -q 1 || docker compose exec -T db createdb -U nimbus nimbusdesk_test
> docker compose exec -T db psql -v ON_ERROR_STOP=1 -U nimbus -d nimbusdesk_test < nimbus/storage/schema.sql
> docker compose run --rm --no-deps -e POSTGRES_DB=nimbusdesk_test agent python -m nimbus.seed

test:
> $(MAKE) build
> $(MAKE) test-db
> docker compose run --rm --no-deps -e POSTGRES_DB=nimbusdesk_test agent python -m pytest -q

eval-db: db
> docker compose exec -T db psql -U nimbus -d postgres -tAc "select 1 from pg_database where datname='nimbusdesk_eval'" | grep -q 1 || docker compose exec -T db createdb -U nimbus nimbusdesk_eval
> docker compose exec -T db psql -v ON_ERROR_STOP=1 -U nimbus -d nimbusdesk_eval < nimbus/storage/schema.sql
> docker compose run --rm --no-deps -e POSTGRES_DB=nimbusdesk_eval agent python -m nimbus.seed
> docker compose run --rm --no-deps -e POSTGRES_DB=nimbusdesk_eval agent python -m nimbus.agent.retrieval

eval:
> docker compose run --rm --no-deps --user "$$(id -u):$$(id -g)" -e POSTGRES_DB=nimbusdesk_eval -v "$(CURDIR)/results:/app/results" -e PROMPT_PATH=$(PROMPT_PATH) agent python -m nimbus.evaluate --config $(CONFIG) --split $(SPLIT) --output $(OUTPUT)

load:
> $(COMPOSE) run --rm --no-deps --user "$$(id -u):$$(id -g)" -e POSTGRES_DB=nimbusdesk_eval -v "$(CURDIR)/results:/app/results" agent python -m nimbus.evaluate --config $(CONFIG) --load $(CONCURRENCY)

validate:
> python3 tools/validate_data.py

release-check:
> $(MAKE) validate
> $(MAKE) test
> docker compose config --quiet
> git diff --check

clean:
> docker compose down -v
