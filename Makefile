# Common tasks. Run `make help`.
.PHONY: help demo-lite demo-down deploy-oracle up up-payer up-auth up-chaos chaos down migrate test lint typecheck check data subscribe subscribe-payer api worker commit cql \
	verify-phase1 verify-phase2 load-module load-policies golden-data eval-golden eval-golden-offline verify-phase3 verify-phase4 verify-phase5 eval-offline-k3

help:            ## list targets
	@grep -E '^[a-z0-9-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-16s %s\n", $$1, $$2}'

demo-lite:       ## THE ONE COMMAND: everything in Docker, synthetic data loaded, console at http://localhost:8000/console
	@docker info >/dev/null 2>&1 || { echo "Docker isn't running. Start Docker Desktop (give it 5 GB of memory) and retry."; exit 1; }
	docker compose --profile demo build navigator-api
	docker compose --profile demo run --rm --no-deps --user "$$(id -u):$$(id -g)" -v "$$PWD:/repo" -w /repo --entrypoint python demo-setup scripts/keycloak_realm.py
	docker compose --profile demo up -d
	docker compose --profile demo run --rm demo-setup
demo-down:       ## stop the demo (the EHR and payer keep data in memory, so they start empty next time)
	docker compose --profile demo down

deploy-oracle:   ## the hosted demo on an Oracle Cloud VM: make deploy-oracle VM=ubuntu@<ip> (infra/oracle-vm/README.md)
	@test -n "$(VM)" || { echo "usage: make deploy-oracle VM=ubuntu@<public-ip>"; exit 1; }
	scripts/deploy_oracle.sh $(VM)

up:              ## start Postgres + EHR (HAPI)
	docker compose up -d
up-payer:        ## start Postgres + EHR + Da Vinci reference payer (br-payer)
	docker compose --profile payer up -d
up-chaos:        ## start Toxiproxy (fault injection in front of the payer) on 127.0.0.1:8474 / :18081
	docker compose --profile chaos up -d toxiproxy
up-auth:         ## start Keycloak (console login) on 127.0.0.1:8180, with this machine's own credentials
	uv run python scripts/keycloak_realm.py
	docker compose --profile auth up -d keycloak
down:            ## stop everything
	docker compose --profile payer --profile cql --profile auth --profile chaos --profile demo down

migrate:         ## apply database migrations
	uv run alembic upgrade head

lint:            ## ruff
	uv run ruff check src tests scripts migrations evals
typecheck:       ## mypy (strict)
	uv run mypy src
test:            ## unit + DB tests (needs `make up` for the DB tests)
	uv run pytest -q
check: lint typecheck test  ## everything CI runs

data:            ## load Synthea patients + scenario overlays into the EHR
	uv run python scripts/load_test_data.py
golden-data:     ## load the 15 golden-set patients into the EHR (evals/golden/cases.py)
	uv run python scripts/load_golden.py
load-module:     ## compile + publish our HomeOxygenMedicare payer module to br-payer (re-run after a payer restart)
	uv run python infra/payer/load_module.py
load-policies:   ## load NCD 240.2 as citable chunks for the Policy Critic
	uv run python scripts/load_policies.py
subscribe:       ## register the EHR -> navigator webhook subscription
	uv run python scripts/register_subscription.py
subscribe-payer: ## register our PAS Subscription at the payer (br-payer refuses it: see docs/phase4-findings.md)
	uv run python scripts/register_payer_subscription.py

api:             ## run the API, webhooks and reviewer console (http://localhost:8000/console) on :8000
	uv run uvicorn navigator.api.app:app --host 0.0.0.0 --port 8000
worker:          ## run the case worker (intake, workflow graph, PAS tracker)
	uv run python -m navigator.worker
commit:          ## run the Commit Service (the only process that submits to the payer)
	uv run python -m navigator.commit
cql:             ## run the CQL sidecar on 127.0.0.1:8090
	cd infra/cql-sidecar && npm ci --no-audit --no-fund && node server.js

verify-phase1:   ## end-to-end Phase 1 exit check against the live stack
	uv run python scripts/verify_phase1.py
verify-phase2:   ## end-to-end Phase 2 exit check: CRD -> DTR -> PAS -> A1, with a worker kill (offline model)
	uv run python scripts/verify_phase2.py
eval-golden:     ## golden set against live models (keys in .env); records answers for replay
	uv run python scripts/eval_golden.py --export-cassettes evals/golden/cassettes.jsonl
eval-golden-offline: ## golden set with the offline rule model: checks the harness, not the models
	uv run python scripts/eval_golden.py --model rules
verify-phase3:   ## Phase 3 exit check: 15/15 golden cases with live models, zero ungrounded answers
	uv run python scripts/load_golden.py && uv run python scripts/load_policies.py && \
	uv run python scripts/eval_golden.py --export-cassettes evals/golden/cassettes.jsonl
verify-phase4:   ## Phase 4 exit check: console happy path via Keycloak + Cedar denies an agent's submit (needs up-auth)
	uv run python scripts/verify_phase4.py $(ARGS)
chaos:           ## chaos scenarios 1-7 against the live stack through Toxiproxy (needs up-payer, up-chaos)
	uv run python scripts/chaos.py $(ARGS)
eval-offline-k3: ## all 40 golden cases x 3 trials on the offline rule model (pass^3 of the harness)
	uv run python scripts/eval_golden.py --model rules --k 3 --eval-id phase5-offline-k3
verify-phase5:   ## Phase 5 exit check: combine the live golden run, offline pass^3 and chaos into docs/evals
	uv run python scripts/verify_phase5.py --live $(LIVE) --offline phase5-offline-k3
