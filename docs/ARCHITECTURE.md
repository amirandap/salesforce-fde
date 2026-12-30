# AWS architecture

Status, nothing deployed yet:

- Written in `infra/`: sign in, the MCP server, the scheduled jobs, approvals with the only writer, the settings page, the audit archive, dashboard and alarms.
- Design: Bedrock, CodeDeploy, GitHub OIDC, Budgets, Athena and Firehose.

The diagram shows the finished system.

```mermaid
flowchart LR
  client[MCP client] --> api[API Gateway]
  cognito[Cognito] -. token .-> api
  api --> mcp[Lambda: MCP server]
  mcp --> sf[(Salesforce)]
  settings[Lambda: settings page] --> ddb[(DynamoDB)]
  api --> settings
  ddb -. settings .-> mcp
  mcp --> flow[Step Functions: approval]
  flow --> slack[Slack]
  slack -- click --> api --> decision[Lambda: decision] --> flow
  flow --> ddb
  flow --> writer[Lambda: writer]
  writer --> sf
  sched[EventBridge Scheduler] --> queue[SQS + DLQ] --> jobs[Lambda: jobs]
  jobs --> bedrock[Bedrock]
  jobs --> slack
  ddb -- stream --> archiver[Lambda: archive] --> archive[(S3 Object Lock)]
```

## What each service does

| Service | Job |
|---|---|
| API Gateway and Cognito | OAuth protected MCP endpoint |
| Lambda | MCP server, scheduled jobs and the only writer to Salesforce |
| Step Functions | Holds a proposed change until a person approves it |
| DynamoDB | Settings with their history, proposals, and which messages were already sent |
| S3 with Object Lock | Audit archive that cannot be edited |
| EventBridge Scheduler and SQS | Weekly pipeline report and meeting briefs, with retries and a dead letter queue |
| Bedrock | Summaries of call notes and case classification |
| Secrets Manager and KMS | Salesforce and Slack credentials, encrypted with a customer key |
| CloudWatch, X-Ray and SNS | Dashboard, traces and alarms |
| CodeDeploy | Canary releases with automatic rollback on alarms |
| ECR | Versioned container images |
| AWS Budgets | Spend alert |

## IAM

- One role per function, scoped to named resources. The MCP server can read one secret, write to its own log group and send traces. The jobs function can also read the Slack secret and use its queue.
- Only the writer role can read the credential that allows Salesforce writes. The function that receives Slack clicks is open to the internet, so it holds no credential for either service.
- A permissions boundary on every role. A role can only do what both its policy and the boundary allow, so a mistake in one is not enough.
- Each function can use the encryption key only through the services it needs.
- GitHub OIDC with separate roles for plan and apply, restricted by repository, branch and environment.
- Policy checks in CI that fail on wildcard actions or resources. Exceptions are listed with a reason.

## Sign in

Cognito signs people in with a second factor and PKCE. Only an administrator adds people. The API rejects a request without a valid token and the `crm/read` scope before the function runs, and the function checks the token again. Three kinds of route are public: the one that tells a client where to sign in, the files of the settings page, and the one for Slack clicks, which checks Slack's signature and refuses anything older than five minutes. A test fails if any other route becomes public.

Changing settings takes the `crm/settings` scope, which only the settings page can ask for, and membership in the `admins` group. An assistant's token has neither.

## Approvals

1. The MCP server starts one execution per proposal. The execution is named after the proposal, so a repeated request cannot start two.
2. The workflow asks in Slack and waits, for hours if needed. Waiting costs nothing and no process stays up.
3. A click is saved in the table first and then wakes the workflow. If the second half fails, pressing the button again finishes it.
4. The workflow passes the writer only an id. The writer reads the approval and the change from the table, so no input can make it write something else.
5. A change that could not be written ends the execution as failed, which raises an alarm.

Every status change goes from the table to S3 through its stream, under Object Lock. In prod nobody can delete an entry for a year, administrators included.

### Why Step Functions and Lambda

The work is short and arrives in bursts, and the only long part is waiting for a person. Step Functions keeps that wait, its retries and its timeout outside the code, and shows each run step by step. A workflow engine with its own workers would add servers to run and patch for no gain here. It would earn its place with steps longer than 15 minutes, a rate high enough to keep machines busy, or workflows that must run outside AWS. Then the workers would fit on ECS Fargate, scaled by queue depth.

## What it guards against

- **A retry that repeats a message.** One claim per message, one external effect per step.
- **A failure that looks like success.** Runs that did not do their job end as failed.
- **Large or private data in the workflow history.** Execution data is left out of the logs. The writer gets an id.
- **A setting that breaks a job hours later.** Values are checked when saved, and a missing channel cannot be saved with its feature on.
- **An alarm nobody reads.** Each one says what broke in plain words and goes to named people.

## Scheduled jobs

1. EventBridge Scheduler puts a message in the queue with the time it was scheduled for.
2. The jobs function takes one message at a time. Looking for meetings queues one more message for each meeting found, so a brief that fails is retried without repeating the others.
3. After three failed tries the message moves to the dead letter queue and stays there for 14 days.

The time window comes from the scheduled time, not from the clock, so a late run sees the same meetings and no meeting falls between two runs. The queue drops equal messages that arrive within five minutes, which covers a schedule delivered twice. Each message is claimed in a table before it is sent. If Slack refuses it, a retry sends it. If the answer is lost, it is not sent again and the error shows up in the alarms.

## Parameters

What an engineer decides is in Terraform, with one variable file per environment (dev, staging, prod): region, log retention, memory, timeout and concurrency of the functions, API limits, second factor, audit lock and alarm limits. Variables are typed and validated, and prod refuses weak values. State lives in S3 with locking.

What the team decides is in the settings table and its page: channels, approvers, times and limits. A change applies on the next run.

## Evals

| What | Where |
|---|---|
| Test cases and expected results | `evals/cases/*.jsonl` in the repository, reviewed like code |
| Eval code | `evals/` in Python, run with pytest |
| Results of every run | S3, partitioned by date and commit |
| History and comparison | Glue table queried with Athena |

- Every tool and every prompt needs at least one case. A test fails when one has none.
- Every pull request runs the deterministic cases with recorded model responses: tool choice, extracted fields and no writes without approval.
- A scheduled and pre release run calls Bedrock for real and compares against the last accepted baseline. A drop below the threshold blocks the release.
- Cases use sample records only. Customer data never enters the repository.

## Observability

Every tool call and job writes one structured record: operation, result, duration, time spent in Salesforce, number of calls, type of error, run id and trace id. CloudWatch turns it into metrics. It never holds names, search text or CRM values.

- **Dashboard:** runs, errors and p95 per operation, the share spent waiting for Salesforce, approvals, latest errors and the state of every alarm.
- **Alarms:** errors and slowness per function, API errors, jobs that used all their tries, approvals that failed, changes that could not be written, and an archive that falls behind.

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
