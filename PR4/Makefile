.PHONY: experiment reproduce smoke analyze down grafana grafana-down

CONFIG ?= configs/experiment.json
SUITE ?= latest
PYTHON ?= python3

experiment:
	$(PYTHON) runner/run_experiment.py experiment --config "$(CONFIG)"

reproduce: experiment

smoke:
	$(PYTHON) runner/run_experiment.py smoke --config "$(CONFIG)"

analyze:
	$(PYTHON) runner/run_experiment.py analyze --config "$(CONFIG)" --suite "$(SUITE)"

down:
	docker compose --project-name pr4-threads --profile tools down

grafana:
	mkdir -p results docs/evidence
	docker compose --project-name pr4-grafana --file monitoring/compose.yml up -d

grafana-down:
	docker compose --project-name pr4-grafana --file monitoring/compose.yml down
