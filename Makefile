.PHONY: install up down migrate api test lint bench-engine bench-e2e demo

# PYTHONPATH instead of the editable install's .pth file, which macOS can mark hidden
# (Python 3.13 then skips it).
export PYTHONPATH := .
PY := .venv/bin/python

install:
	uv venv --python 3.13 .venv && uv pip install --python $(PY) -e ".[dev]"

up:
	docker compose up -d --wait

down:
	docker compose down

migrate:
	.venv/bin/alembic upgrade head

api: migrate
	.venv/bin/uvicorn tally.api:app --port 8092

test:
	.venv/bin/pytest -q --cov=tally --cov-report=term-missing

lint:
	.venv/bin/ruff check . && .venv/bin/ruff format --check .

bench-engine:
	$(PY) bench/bench.py engine --sizes 4000,40000,200000,400000 | tee bench/engine.jsonl

bench-e2e: migrate
	$(PY) bench/bench.py e2e --orders 40000 | tee bench/e2e.jsonl

demo: migrate
	$(PY) scripts/demo.py
