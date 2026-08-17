# Known Limitations

Read this before trusting any claim in the README — it's the honest counterweight to it.

## Never deployed

No AWS account has run this Terraform. `terraform validate`, `fmt`, and Checkov are all
verified (`docs/testing.md`); an actual `terraform apply` succeeding — correct IAM trust
policy, correct Lambda packaging, service quotas, region availability — is unverified. The
Lambda `handler` path (`handlers.validate_order.lambda_handler`) is inspected by eye against
the zip's structure (`data.archive_file.lambda_package`, whose `source_dir` is `src/`), not
confirmed by an automated deploy-and-invoke check.

## Load test is narrow

`scripts/load_test.py` measures `validate_order`'s business logic (schema validation + SQS
send) under up to 20 concurrent Python threads, against a moto-mocked queue, in a single
process. Real measured result: 500 requests, 20 concurrent, **427.8 req/s, p50=44ms,
p95=70ms** (2026-08-17, this developer's laptop). This does **not** measure:
- API Gateway → Lambda cold starts or concurrency scaling behavior
- Network latency
- `process_order` or `notify` under load (only `validate_order` is exercised)
- Real SQS/DynamoDB throughput limits or throttling behavior

## No IAM policy simulation

Least-privilege is achieved by construction (each role's policy document only lists the
actions/resources that handler's code calls — verifiable by reading `iam.tf` next to the
handler file it's paired with) and asserted in `docs/security.md`, but not verified by
`aws iam simulate-principal-policy` or an automated policy-linting test.

## Checkov skips are judgment calls, not free passes

18 Checkov findings are skipped with inline justification (VPC placement, customer-managed
KMS keys, Lambda-level DLQ config, code signing — see `docs/security.md`). These are
defensible trade-offs for this project's scope and threat model, not universally "safe to
ignore" — a different deployment context (e.g., actually handling payment card data) would
need to revisit several of them, especially the missing API authentication.

## Order total validation is simplistic

`validate_order` checks `sum(quantity * unit_price) == total` within a $0.01 tolerance. It
does not model tax, shipping, discounts, or currency — a real order system would need all of
those, and this schema would need to change to support them.

## moto vs. real AWS (ADR-003)

The SQS redrive-to-DLQ behavior, DynamoDB conditional writes, and SNS→SQS delivery are all
verified against moto's simulation of those APIs, not real AWS. moto is generally accurate for
these specific behaviors (that's why ADR-003 chose it), but "generally accurate" is not "AWS
itself" — see ADR-003 for the explicit trade-off.
