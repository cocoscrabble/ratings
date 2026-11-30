# Convenience targets. Requires uv (see CLAUDE.md); the web extra pulls in Django.
.PHONY: run test check deploy deploy-rebuild local-setup local-start local-stop local-deploy local-e2e

# Dev server port; override with `make run PORT=9000`.
PORT ?= 8001

# Start the Django dev server on a freshly seeded DB: migrate, import player
# identity (so build_db can match them), rebuild the ratings projection.
run:
	uv run --extra web python web/manage.py migrate --noinput
	uv run --extra web python web/manage.py import_csv --current data/players.csv
	uv run --extra web python web/manage.py build_db
	uv run --extra web python web/manage.py runserver $(PORT)

# Run all tests: the engine's unittest suite and both Django apps' suites.
test:
	uv run --extra web python -m unittest
	uv run --extra web python web/manage.py test accounts players ratings submissions

# Check the tournament list and results files: run after adding a tournament.
check:
	uv run coco-rate check

# Manual deploy: test, then push straight to Dokku. Only needed when GitHub
# Actions is unavailable — normally a push to main deploys by itself.
deploy:
	./scripts/deploy.sh

# Re-run the server's release phase (migrate + import_csv + build_db) without
# deploying new code.
deploy-rebuild:
	./scripts/deploy.sh --rebuild

# Baxter and cocodb together on this machine, for the ratings interchange end
# to end (scripts/local-interchange.sh; GitHub and Dokku replaced locally).
local-setup:
	scripts/local-interchange.sh setup
local-start:
	scripts/local-interchange.sh start
local-stop:
	scripts/local-interchange.sh stop
local-deploy:
	scripts/local-interchange.sh deploy

# The interchange end to end on a fresh local stack: refusal, sign-off to
# rated, correction, withdrawal, each checked on both sides. Stops the stack
# afterwards; `scripts/local_e2e/run.py --keep` leaves it up.
local-e2e:
	uv run --extra web python scripts/local_e2e/run.py
