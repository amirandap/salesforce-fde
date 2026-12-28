# AWS architecture

Status: the encryption key, image registry and log groups are written in `infra/`. The rest is design. Nothing is deployed yet.

```mermaid
flowchart LR
  client[MCP client] --> api[API Gateway]
  cognito[Cognito] -. token .-> api
  api --> mcp[Lambda: MCP server]
  mcp --> sf[(Salesforce)]
  mcp --> ddb[(DynamoDB)]
  mcp --> flow[Step Functions: approval]
  flow --> slack[Slack]
  flow --> writer[Lambda: writer]
  writer --> sf
  sched[EventBridge Scheduler] --> queue[SQS + DLQ] --> jobs[Lambda: jobs]
  jobs --> bedrock[Bedrock]
  jobs --> slack
  ddb -- stream --> archive[(S3 Object Lock)]
```

## What each service does

| Service | Job |
|---|---|
| API Gateway and Cognito | OAuth protected MCP endpoint |
| Lambda | MCP server, scheduled jobs and the only writer to Salesforce |
| Step Functions | Holds a proposed change until a person approves it |
| DynamoDB | Pending approvals and audit entries |
| S3 with Object Lock | Audit archive that cannot be edited |
| EventBridge Scheduler and SQS | Weekly pipeline report and meeting briefs, with retries and a dead letter queue |
| Bedrock | Summaries of call notes and case classification |
| Secrets Manager and KMS | Salesforce and Slack credentials, encrypted with a customer key |
| CloudWatch, X-Ray and SNS | Dashboard, traces and alarms |
| CodeDeploy | Canary releases with automatic rollback on alarms |
| ECR | Versioned container images |
| AWS Budgets | Spend alert |

## IAM

- One role per function, scoped to named resources.
- Only the writer role can read the credential that allows Salesforce writes.
- A permissions boundary on every role the pipeline creates.
- GitHub OIDC with separate roles for plan and apply, restricted by repository, branch and environment.
- Policy checks in CI that fail on wildcard actions or resources. Exceptions are listed with a reason.

## Parameters

Terraform modules with one variable file per environment (dev, staging, prod). Variables are typed and validated: region, naming prefix, log retention, memory and concurrency per function, report schedule, canary percentage, budget limit, and switches for Bedrock, WAF and Object Lock. State lives in S3 with locking.

## Evals

| What | Where |
|---|---|
| Test cases and expected results | `evals/cases/*.jsonl` in the repository, reviewed like code |
| Eval code | `evals/` in Python, run with pytest |
| Results of every run | S3, partitioned by date and commit |
| History and comparison | Glue table queried with Athena |

- Every pull request runs the deterministic cases with recorded model responses: tool choice, extracted fields and no writes without approval.
- A scheduled and pre release run calls Bedrock for real and compares against the last accepted baseline. A drop below the threshold blocks the release.
- Cases use sample records only. Customer data never enters the repository.

## LLM run monitoring

Each model call writes one record: run id, tool, model, prompt version, input and output tokens, latency, estimated cost, errors and whether a person approved or rejected the proposal.

| Need | Service |
|---|---|
| Live metrics | CloudWatch metrics from structured logs |
| Dashboard and alarms | Cost per day, latency p95, error rate, rejection rate |
| Trace of one run | X-Ray, joined by run id |
| Full history | Firehose to S3, queried with Athena |
| Raw prompts and responses | Bedrock invocation logging to an encrypted bucket with short retention |

Run records hold no prompt text or personal data. Raw logging is off in prod unless a parameter turns it on, and only an auditor role can read it.

The rejection rate is the main quality signal: rejected proposals become new eval cases after removing personal data.
