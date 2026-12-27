# AWS architecture

Status: design. Nothing here is deployed yet.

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
