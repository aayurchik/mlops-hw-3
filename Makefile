.PHONY: build db schema seed up down logs test validate

build:
	docker compose build

db:
	docker compose up -d --wait db

schema:
	docker compose exec -T db psql -v ON_ERROR_STOP=1 -U nimbus -d nimbusdesk < nimbus/storage/schema.sql

seed:
	docker compose run --rm --no-deps agent python -m nimbus.seed
	$(MAKE) index

index:
	docker compose run --rm --no-deps agent python -m nimbus.agent.retrieval

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f

test:
	docker compose run --rm --no-deps -e POSTGRES_DB=nimbusdesk_test agent python -m pytest -q

validate:
	python3 tools/validate_data.py
