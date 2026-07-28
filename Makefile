PYTHON ?= python

.PHONY: install dev test lint typecheck verify-ifind verify-deepseek refresh-sectors daily-review daily-review-mock docker-up docker-down

install:
	$(PYTHON) -m pip install -e ".[dev]"

dev:
	$(PYTHON) -m uvicorn market_review.app.main:app --reload

test:
	$(PYTHON) -m pytest

lint:
	$(PYTHON) -m ruff check market_review tests

typecheck:
	$(PYTHON) -m mypy market_review

verify-ifind:
	$(PYTHON) scripts/verify_ifind.py

verify-deepseek:
	$(PYTHON) scripts/verify_deepseek.py

refresh-sectors:
	$(PYTHON) scripts/refresh_sector_universe.py

daily-review:
	$(PYTHON) scripts/run_daily_review.py

daily-review-mock:
	$(PYTHON) scripts/run_daily_review.py --mock

docker-up:
	docker compose up --build -d

docker-down:
	docker compose down

