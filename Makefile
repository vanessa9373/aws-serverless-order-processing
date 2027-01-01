.PHONY: install install-loadtest install-tools test lint locust-validate smoke audit tf-fmt tf-validate tf-checkov demo load-test

install:
	pip install -r requirements.txt

install-loadtest:
	pip install -r requirements-loadtest.txt

install-tools:
	pip install pip-audit==2.10.1 checkov==3.4.20

test:
	pytest tests/ -v

lint:
	ruff check src tests scripts loadtests

locust-validate:
	python -m locust -f loadtests/locustfile.py --list

smoke:
	python scripts/smoke_lambda_package.py

audit:
	python -m pip_audit -r requirements.txt -r requirements-loadtest.txt --strict --progress-spinner off

tf-fmt:
	cd infrastructure/terraform && terraform fmt -check -recursive
	cd infrastructure/bootstrap && terraform fmt -check -recursive

tf-validate:
	cd infrastructure/terraform && terraform init -backend=false -input=false && terraform validate
	cd infrastructure/bootstrap && terraform init -backend=false -input=false && terraform validate

tf-checkov:
	checkov -d infrastructure/terraform --compact --quiet
	checkov -d infrastructure/bootstrap --compact --quiet

demo:
	python scripts/demo.py

load-test:
	python scripts/load_test.py --requests 500 --concurrency 20
