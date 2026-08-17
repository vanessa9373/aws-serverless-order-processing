# ADR-003: moto for local/CI testing, not LocalStack

## Status
Accepted

## Context
The project brief allows either LocalStack (a Docker container emulating AWS APIs) or mocked
testing. Both are legitimate; they trade off differently.

## Decision
Use `moto` (`tests/integration/conftest.py`) — an in-process Python library that intercepts
boto3 calls — rather than running a LocalStack container.

## Alternatives considered
- **LocalStack.** Would let the actual `terraform apply` run against a fake AWS endpoint,
  which is a genuine advantage moto doesn't have (moto has no Terraform provider). Rejected
  for this project specifically because: (1) it requires Docker running in CI and locally,
  adding a dependency and startup time this project doesn't otherwise need; (2) moto's Python-
  native mocking integrates directly with pytest fixtures with no network hop or container
  lifecycle to manage; (3) the one behavior this project most needed to verify — SQS's
  `RedrivePolicy` actually moving a message to a DLQ after `maxReceiveCount` — moto supports
  correctly (verified in `test_processing_failure_triggers_retry_then_dlq`), which was the
  main open question before choosing.

## Consequences
- Terraform itself is never exercised in CI beyond `fmt`/`validate`/Checkov (see
  `docs/testing.md`) — moto tests the *application logic* against realistic AWS API behavior,
  it does not test the Terraform configuration's ability to actually provision that
  infrastructure. Those are two different kinds of correctness, and this project only has
  automated coverage for the first one. `terraform plan` against a real (or LocalStack) AWS
  account remains manual/future work — see `docs/limitations.md`.
- If a future AWS API behavior this project depends on isn't accurately modeled by moto,
  that gap wouldn't be caught until a real deployment. This is an accepted trade-off, not an
  unknown one.
