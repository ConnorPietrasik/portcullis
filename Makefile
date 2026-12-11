.PHONY: preflight secrets deploy api panel-do ddns promote stack status logs verify doctor update rollback autoupdate test lint openapi typecheck shellcheck go-check

preflight:
	bash setup/00-preflight.sh

secrets:
	bash setup/01-secrets.sh

deploy:
	bash setup/02-deploy-stack.sh

api:
	bash setup/03-panel-api.sh

panel-do:
	bash setup/04-panel-do.sh

ddns:
	bash setup/05-ddns.sh

## flip ACME staging → prod (idempotent; normally automatic after make deploy)
promote:
	bash setup/06-acme-promote.sh

## stack = the README quickstart sequence (phases 2–4) in one shot, for
## RE-RUNS. First deploy follows the RUNBOOK step by step so UFW lands
## between deploy and api (make api is gated on it and stops the chain).
stack:
	bash setup/02-deploy-stack.sh
	bash setup/05-ddns.sh
	bash setup/04-panel-do.sh
	bash setup/03-panel-api.sh

status:
	cd /opt/panel && sudo docker compose ps

logs:
	cd /opt/panel && sudo docker compose logs -f --tail=100

## post-deploy smoke test — every RUNBOOK check as one pass/fail report (read-only)
doctor:
	bash setup/07-doctor.sh

## update: the ONE Day-2 command — sync the repo's configs AND float the
## whole stack within its declared lines. Doctor precondition, snapshot,
## change, gate on health + full doctor, auto-rollback on failure.
update:
	bash setup/08-update.sh

## rollback [WHAT=...]: no WHAT — restore the whole stack to the snapshot
## taken at the last `make update`. WITH WHAT — a service name (gpu-tp2), a
## prefix (gpu), or an image name (radiance) — roll back ONLY those services'
## images; everything else stays in place.
rollback:
	bash setup/09-rollback.sh $(WHAT)

## autoupdate: install the daily auto-update timer (DISABLED by default — the
## gated make-update via panel-do; enable from the panel's Settings or with
## systemctl enable --now panel-autoupdate.timer). Idempotent.
autoupdate:
	bash setup/11-autoupdate.sh

## behavioral tests for the pure panel-api logic (dev-only: pytest in a local
## venv — never deployed, never touches the state files; needs network once;
## PANEL_DEV scrubbed — the dev-only route would break the contract tests)
test:
	@test -x .venv-test/bin/python && .venv-test/bin/python -m pip --version >/dev/null 2>&1 || { rm -rf .venv-test; python3 -m venv .venv-test; }
	@.venv-test/bin/pip install --quiet -r requirements-dev.txt
	@env -u PANEL_DEV .venv-test/bin/python -m pytest
	@rm -rf panel-api/__pycache__ tests/__pycache__
	@echo "test: ok"

## shellcheck over the setup/ + tools/ bash (dev-only; -S warning, -x to
## follow literal sources; clean on 0.9–0.11 — newer releases may add checks)
shellcheck:
	@command -v shellcheck >/dev/null || { echo "shellcheck: not installed — arch: sudo pacman -S shellcheck"; exit 1; }
	@shellcheck -x -S warning setup/*.sh tools/*.sh
	@echo "shellcheck: ok"

## ruff over the python (dev-only: .venv-test, policy in ruff.toml)
lint:
	@test -x .venv-test/bin/python && .venv-test/bin/python -m pip --version >/dev/null 2>&1 || { rm -rf .venv-test; python3 -m venv .venv-test; }
	@.venv-test/bin/pip install --quiet -r requirements-dev.txt
	@.venv-test/bin/python -m ruff check .
	@echo "lint: ok"

## the panel-api contract for client codegen (dev-only: .venv-test builds the
## app in-process, so no server and no .env). Committed — the diff of this
## file is the review surface for an API change (make test fails on a stale
## export).
openapi:
	@test -x .venv-test/bin/python && .venv-test/bin/python -m pip --version >/dev/null 2>&1 || { rm -rf .venv-test; python3 -m venv .venv-test; }
	@.venv-test/bin/pip install --quiet -r requirements-dev.txt
	@.venv-test/bin/python tools/export_openapi.py
	@rm -rf panel-api/__pycache__
	@echo "openapi: ok"

## panel-frontend typecheck (dev-only: the checkout's node_modules — one-time
## `npm install` in compose/panel-frontend; the same tsc runs in the Docker
## build at step 5/7 of `make update`, so a failure there costs a full update
## + rollback)
typecheck:
	@test -x compose/panel-frontend/node_modules/.bin/tsc || { echo "typecheck: no node_modules — run: (cd compose/panel-frontend && npm install)"; exit 1; }
	@(cd compose/panel-frontend && ./node_modules/.bin/tsc --noEmit)
	@echo "typecheck: ok"

## local sanity checks (no server needed): shell syntax + shellcheck + python syntax + gofmt/vet
verify:
	@set -e; for f in setup/*.sh tools/*.sh; do bash -n "$$f"; done
	@make --no-print-directory shellcheck
	@python3 -m py_compile panel-api/main.py panel-api/drm.py panel-api/gpu_pool.py panel-api/gpu_autostart.py panel-api/gen_jobs.py panel-api/schemas.py ddns/ddns.py tools/export_openapi.py
	@rm -rf panel-api/__pycache__ ddns/__pycache__ tools/__pycache__  # py_compile always writes bytecode — don't litter
	@make --no-print-directory go-check
	@echo "verify: ok"

## gofmt + vet over panel-do (dev-only; the same checks run in setup/04-panel-do.sh
## before install — this is the local half, since 04 needs root and never runs in dev)
go-check:
	@command -v go >/dev/null || { echo "go-check: go not installed — arch: sudo pacman -S go"; exit 1; }
	@out=$$(cd panel-do && gofmt -l .) || exit 1; test -z "$$out" || { echo "$$out"; echo "gofmt: unformatted files above — run: gofmt -w panel-do/"; exit 1; }
	@(cd panel-do && go vet ./...)
	@echo "go-check: ok"
