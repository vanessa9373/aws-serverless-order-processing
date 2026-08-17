# Interview Talking Points

## Likely questions and honest answers

**"How do you know the retry/DLQ actually works, not just that you configured it?"**
`tests/integration/test_pipeline.py::test_processing_failure_triggers_retry_then_dlq` sends a
message engineered to always fail, receives it twice against a real (moto-mocked) SQS queue
with `maxReceiveCount=2` and a 1-second visibility timeout, confirms the handler reports it as
a batch item failure both times without deleting it, then confirms a third receive attempt
returns nothing from the main queue and the message is sitting in the DLQ. That's SQS's actual
redrive behavior firing, not my code simulating it.

**"Why DynamoDB conditional writes instead of a dedup table or SQS FIFO?"**
ADR-001 covers this — the short version: a conditional write is atomic (no check-then-write
race), has no time window (SQS FIFO's dedup window is 5 minutes; a client retrying an hour
later wouldn't be caught by that), and needs one write instead of two.

**"What happens if `notify` fails to publish to SNS?"**
Honestly — this is a real gap. The DynamoDB Streams event source mapping isn't configured with
its own retry/DLQ policy in the current Terraform, so a persistent `notify` failure would retry
per Lambda's stream-processing defaults but doesn't have the same verified-in-tests redrive
path that `process_order` does. I'd add an `on_failure` destination config
(`aws_lambda_function_event_invoke_config`) before calling this production-ready — noted in
`docs/limitations.md` rather than left for someone to discover.

**"Is this actually deployed anywhere?"**
No. `terraform validate` and Checkov both pass, but `terraform apply` has never been run —
I don't have AWS spend approved for this, so I built and verified everything I could without
provisioning real resources: moto for the application logic, `terraform validate`/`fmt` and
Checkov for the IaC.

**"What would you change with another week?"**
Close the `notify` failure-handling gap above, add the missing API authentication
(`docs/security.md`), and actually deploy it once to verify the Lambda packaging works for
real — right now the zip structure is correct by inspection, not by a deploy-and-invoke test.

## Likely recruiter questions

**"Can I see it running?"**
Yes, locally: `python scripts/demo.py` runs all 7 required scenarios (valid order, invalid
order, duplicate order, processing failure, retry, DLQ, notification) against the real handler
code with mocked AWS — no deployment, no cost, no AWS account needed. `pytest tests/ -v` runs
the automated suite.
