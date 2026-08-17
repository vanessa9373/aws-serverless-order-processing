# Cost Analysis

**Estimate date:** 2026-08-17. AWS us-east-1 list pricing at time of writing. This
infrastructure has never been deployed — re-verify current pricing before relying on this.

## Local testing cost

$0. `pytest` runs against moto (in-process, no AWS calls). `terraform validate`/`fmt`/Checkov
require no AWS credentials at all — `-backend=false`, no state, no account.

## Target deployment — rough monthly range

Assumption: 100,000 orders/month, mostly within AWS's always-free tiers for Lambda (1M
requests), DynamoDB (25 WCU/RCU on-demand-equivalent free tier doesn't apply to
PAY_PER_REQUEST, priced per request instead), and SQS (1M requests).

| Component | Assumption | Est. monthly cost |
|---|---|---|
| Lambda (3 functions) | 300k invocations total, 256MB, ~200ms avg | ~$1–3 |
| API Gateway (HTTP API) | 100k requests | ~$0.10 |
| SQS (main + DLQ) | 100k–200k requests | ~$0.05 |
| DynamoDB (PAY_PER_REQUEST) | 100k writes + reads | ~$1–2 |
| DynamoDB Streams | 100k stream reads | ~$0.02 |
| SNS | 100k publishes | ~$0.05 |
| CloudWatch (logs + alarms) | 400-day retention, 3 alarms | ~$3–8 (log storage dominates) |
| X-Ray | 100k traces | ~$0.50 |
| **Total** | | **~$6–15/month** |

Cheap at this volume — the dominant cost is CloudWatch log storage (400-day retention is a
deliberate choice for audit trail depth, not the cheapest option; see `docs/security.md` for
why). At 10x volume (1M orders/month), expect roughly linear scaling to ~$40–80/month; nothing
in this architecture has a cost cliff before that range.

## What's NOT included

No NAT Gateway, no EKS, no GPU, no cross-region resources — none of this design needs them (see
`docs/security.md` for why Lambda isn't VPC-attached), consistent with this project's
cost-safety rules.

## Cleanup / destroy instructions

Nothing is deployed, so there is nothing to destroy today. If this configuration is ever
applied:

```bash
cd infrastructure/terraform
terraform plan -destroy   # review first
terraform destroy
```

Note: the CloudWatch log groups (`retention_in_days = 400`) are deleted with the rest of the
stack by `terraform destroy` — they are not retained after teardown despite the long retention
setting, since retention controls automatic expiry of log events, not resource lifecycle.
