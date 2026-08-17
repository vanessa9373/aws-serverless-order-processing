# Deployment

## Local testing (supported today)

```bash
pip install -r requirements.txt
pytest tests/ -v          # moto-mocked pipeline
python scripts/demo.py    # runnable demonstration of all 7 scenarios
```

## AWS (design validated, never applied)

```bash
cd infrastructure/terraform
terraform init
terraform fmt -check
terraform validate
terraform plan             # always review before apply — this provisions real, billed resources
# terraform apply — never run without explicit sign-off
```

Estimated cost: `docs/cost-analysis.md` (~$6–15/month at 100k orders/month). Cleanup:
`terraform destroy` (same doc).

## What's verified vs. what deploying would additionally verify

Verified today, without any AWS account: `terraform fmt`, `terraform validate`, Checkov (106
passed / 0 failed / 18 justified skips — `docs/testing.md`), and all application logic against
moto-mocked AWS behavior.

**Not verified**: that `terraform apply` actually succeeds against a real AWS account (IAM
permissions, service quotas, region availability are all untested), and that the deployed
Lambda zip (`data.archive_file.lambda_package`) actually contains a working, importable package
— the Lambda `handler` path (`handlers.validate_order.lambda_handler`) matches the zip's
structure by inspection, not by an automated check. See `docs/limitations.md`.
