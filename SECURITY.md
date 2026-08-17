# Security Policy

See [`docs/security.md`](./docs/security.md) for the full breakdown of what's implemented
(least-privilege IAM, encryption, structured logging) vs. deliberately deferred (no request
authentication — see below).

## Known, documented gap: the API has no authentication

`POST /orders` has `authorization_type = "NONE"` in Terraform, deliberately, with an inline
justification comment. This project demonstrates the order-processing pipeline (validation,
queueing, idempotent processing, DLQ, notification) — adding a Cognito/JWT authorizer is
straightforward but out of scope for what this repo is showing. **Do not treat this as
production-ready without adding one.**

## Reporting a vulnerability

This is a portfolio project with no live deployment (nothing is running — see
`docs/deployment.md`). If you find a genuine security issue in the code itself, open an issue.

## Scope

No secrets, credentials, or real account IDs exist in this repository. `terraform apply` has
never been run against this configuration.
