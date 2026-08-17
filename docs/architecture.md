# Architecture

## Pipeline

```
API Gateway (HTTP API)
      │  POST /orders
      ▼
validate_order Lambda ──(schema validation, correlation_id)──▶ SQS orders_queue
                                                                       │
                                                    (batch, ReportBatchItemFailures)
                                                                       ▼
                                                          process_order Lambda
                                                     (idempotent conditional write)
                                                                       │
                                                          ┌────────────┴────────────┐
                                                          ▼                         ▼
                                                  DynamoDB orders table    (on failure: not
                                                  + Streams (NEW_IMAGE)     deleted → redelivered
                                                          │                 → DLQ after
                                                          ▼                  maxReceiveCount)
                                                  notify Lambda
                                                          │
                                                          ▼
                                                  SNS order-notifications
```

Terraform: `infrastructure/terraform/{sqs,dynamodb,sns,lambda,api_gateway,iam,cloudwatch}.tf`.
Code: `src/handlers/{validate_order,process_order,notify}.py`, shared logic in `src/common/`.

## Sequence: a single order end-to-end

```mermaid
sequenceDiagram
    participant C as Client
    participant API as API Gateway
    participant V as validate_order
    participant Q as SQS orders_queue
    participant P as process_order
    participant D as DynamoDB
    participant S as DynamoDB Streams
    participant N as notify
    participant SNS as SNS topic

    C->>API: POST /orders
    API->>V: invoke
    V->>V: validate schema
    alt invalid
        V-->>C: 400 + errors
    else valid
        V->>Q: send_message (order + correlation_id)
        V-->>C: 202 Accepted (order_id, correlation_id)
        Q->>P: batch (poll-based event source mapping)
        P->>D: put_item (ConditionExpression: attribute_not_exists)
        alt duplicate order_id
            D-->>P: ConditionalCheckFailedException
            P->>Q: (message deleted — treated as success)
        else new order
            D-->>P: success
            P->>Q: (message deleted)
            D->>S: INSERT stream record
            S->>N: invoke
            N->>SNS: publish(order confirmed)
        end
    end
```

## Failure path

```mermaid
sequenceDiagram
    participant Q as SQS orders_queue
    participant P as process_order
    participant DLQ as SQS orders_dlq

    Q->>P: deliver (attempt 1)
    P->>P: processing raises ProcessingFailure
    P-->>Q: batchItemFailures (message NOT deleted)
    Note over Q: VisibilityTimeout expires
    Q->>P: redeliver (attempt 2)
    P-->>Q: batchItemFailures again
    Note over Q: maxReceiveCount (2) exceeded
    Q->>DLQ: moved automatically (SQS RedrivePolicy)
    Note over DLQ: CloudWatch alarm fires (ApproximateNumberOfMessagesVisible > 0)
```

## Trust boundary

```mermaid
flowchart TB
    subgraph Public
    Client
    end
    subgraph "AWS account"
    APIGW[API Gateway - public, unauthenticated]
    subgraph "Least-privilege IAM per function"
    V[validate_order]
    P[process_order]
    N[notify]
    end
    Q[(SQS)]
    Dyn[(DynamoDB)]
    Topic[(SNS)]
    end
    Client -->|HTTPS| APIGW --> V --> Q --> P --> Dyn --> N --> Topic
```

## Managed vs. custom

| Concern | Choice | Why |
|---|---|---|
| Queueing + retry/DLQ | SQS (managed) | Redrive-to-DLQ, at-least-once delivery — reimplementing this is pure risk, zero benefit |
| Idempotency | Custom (DynamoDB conditional write) | Business-specific: "what makes two orders the same" isn't something a managed service can decide for you — see ADR-001 |
| Event-driven fan-out | DynamoDB Streams + SNS (managed) | Standard AWS pattern for "notify on write" |
| Batch failure isolation | Custom (`batchItemFailures` reporting) | Application-specific: which failures are retryable is domain logic — see ADR-002 |
| API layer | API Gateway HTTP API (managed) | ~70% cheaper than REST API per request, no feature this project needs is REST-API-only |
