.PHONY: install test lint tf-fmt tf-validate tf-checkov demo load-test

install:
	pip install -r requirements.txt

test:
	pytest tests/ -v

lint:
	ruff check src tests scripts

tf-fmt:
	cd infrastructure/terraform && terraform fmt -check -recursive

tf-validate:
	cd infrastructure/terraform && terraform init -backend=false && terraform validate

tf-checkov:
	checkov -d infrastructure/terraform --compact --quiet

demo:
	python scripts/demo.py

load-test:
	python scripts/load_test.py --requests 500 --concurrency 20
