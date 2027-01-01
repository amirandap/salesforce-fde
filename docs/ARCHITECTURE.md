# AWS architecture

Status, nothing deployed yet:

- Written in `infra/`: sign in, the MCP server, the scheduled jobs, approvals with their writer, the settings page, the audit archive, call notes with Bedrock, questions from Slack, the history of evals and runs, releases with GitHub OIDC and CodeDeploy, traces, dashboard, alarms and a budget.
- Off until asked for: the phone, the intake of email, the log of what the model reads and writes, and the budget, which needs an amount.

```mermaid
flowchart LR
  client[MCP client] --> api[API Gateway]
  cognito[Cognito] -. token .-> api
  api --> mcp[Lambda: MCP server]
  mcp --> sf[(Salesforce)]
  mcp --> bedrock[Bedrock]
  settings[Lambda: settings page] --> ddb[(DynamoDB)]
  api --> settings
  ddb -. settings .-> mcp
  mcp --> flow[Step Functions: approval]
  flow --> slack[Slack]
  slack -- question --> api --> questions[Lambda: questions] --> queue
  jobs --> bedrock
  jobs --> flow
  slack -- click --> api --> decision[Lambda: decision] --> flow
  flow --> ddb
  flow --> writer[Lambda: writer]
  writer --> sf
  sched[EventBridge Scheduler] --> queue[SQS + DLQ] --> jobs[Lambda: jobs]
  jobs --> slack
  ses[SES or Gmail] -.-> mail[SQS + DLQ] -.-> intake[Lambda: mail] -.-> queue
  call[Amazon Connect and Lex] -.-> phone[Lambda: phone] -.-> phonewriter[Lambda: phone writer] -.-> sf
  phone -.-> queue
  ddb -- stream --> archiver[Lambda: archive] --> archive[(S3 Object Lock)]
  github[GitHub Actions] -- OIDC --> evals[Evals] --> bedrock
  evals --> history[(S3, Glue and Athena)]
  mcp -- runs --> firehose[Firehose] --> history
  jobs -- runs --> firehose
  github --> codedeploy[CodeDeploy] -. moves traffic .-> mcp
```

## What each service does

| Service | Job |
|---|---|
| API Gateway and Cognito | OAuth protected MCP endpoint |
| Lambda | MCP server, scheduled jobs and the writer to Salesforce |
| Step Functions | Holds a proposed change until a person approves it |
| DynamoDB | Settings with their history, proposals, which messages were already sent, what was read about each prospect, and the calls of the last 30 days |
| S3 with Object Lock | Audit archive that cannot be edited |
| EventBridge Scheduler and SQS | Weekly reports, meeting briefs, new cases, emails and questions, with retries and a dead letter queue |
| Bedrock | Reads notes, emails, cases and questions. What it returns is checked before anyone sees it |
| Secrets Manager and KMS | Salesforce and Slack credentials, encrypted with a customer key |
| CloudWatch, X-Ray and SNS | Dashboard, alarms, and traces with the time the model and Salesforce took |
| SES, SNS and S3 | Receive the emails of customers, if it is turned on, and keep them for days |
| Amazon Connect and Lex | Take the calls and turn speech into text and back, if the phone is turned on |
| Firehose | Copies every run from the logs to the history |
| CodeDeploy | Canary releases with automatic rollback on alarms |
| S3, Glue and Athena | History of the evals and of every run |
| ECR | Versioned container images |
| AWS Budgets | Emails when the month passes 80% of the amount, or is on its way to pass it |

## IAM

- One role per function, scoped to named resources. The MCP server can read one secret, start approvals, call one model, write to its own log group and send traces. The jobs function can also read the Slack secret and use its queue.
- Only the writer role can read the credential that allows Salesforce writes, and with the phone also its own writer. The function that receives Slack clicks is open to the internet, so it holds no credential for either service.
- A permissions boundary on every role. A role can only do what both its policy and the boundary allow, so a mistake in one is not enough.
- Each function can use the encryption key only through the services it needs.
- The model is reachable only through its inference profile. The policy names both, and the model alone is refused.
- GitHub signs in with OIDC, with one role to plan and one to apply per environment. Each answers to one repository by its permanent id, one branch and one GitHub environment. The first reads configuration but no table items, messages, logs or secrets. The second can create roles only under the boundary, and cannot change its own. HTTP APIs have no name to filter by, so it reaches every one in the region: give prod its own account.
- Policy checks in CI that fail on wildcard actions or resources. Exceptions are listed with a reason.

## Sign in

Cognito signs people in with a second factor and PKCE. Only an administrator adds people. The API rejects a request without a valid token and the `crm/read` scope before the function runs, and the function checks the token again. Three kinds of route are public: the one that tells a client where to sign in, the files of the settings page, and the two for Slack clicks and questions, which check Slack's signature and refuse anything older than five minutes. The intake of Gmail adds one for the notices of Google, and its function checks who signed them. A test fails if any other route becomes public.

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

### With Temporal

`WORKFLOW_ENGINE=temporal` keeps the approvals and the jobs in Temporal, for a team that already runs it or is not on AWS. AWS is the default. It is chosen when deploying: a run that is waiting ends where it started.

| | Step Functions and SQS | Temporal |
|---|---|---|
| Good for | Short work in bursts, on AWS | A team with Temporal, another cloud, steps longer than 15 minutes |
| To keep running | Nothing | The workers, and the server or a Temporal Cloud account |
| Cost at rest | Cents | The machines. Temporal Cloud lists $50 per million actions, as of January 2027 |
| The flow is | JSON in Terraform | Python, in `temporal/workflows.py` |
| A new version and the runs that wait | They keep the definition they started with | They are replayed with the new code, so a change in the steps goes behind `workflow.patched` |
| Same person, several questions | In order | At the same time |
| Text of the CRM at rest | Encrypted with the customer key | Encrypted before it leaves the process, with `TEMPORAL_DATA_KEY` |
| Dashboard, alarms and canaries | In `infra/` | Not written. Failed runs show in Temporal |

`engine.py` has the contract. `tests/test_engines.py` runs the same cases on both, against Step Functions Local and a real Temporal server: one start, two people clicking at once, nobody answering, an outage in the middle and a change that could not be written. The definition of Step Functions it uses is a copy, and a Terraform test fails when it stops being equal. For Temporal it also turns the workers off while a change waits.

Each queue has its worker and its credentials. Only the one of `writer` can change Salesforce, and the one that talks to Slack gets no Salesforce credential. The state of proposals and settings stays in DynamoDB, which outside AWS can be DynamoDB Local. That one is for a single machine, so a serious deployment needs a real table. The model is still Bedrock.

Losing `TEMPORAL_DATA_KEY` means losing what is waiting. There is one key and no rotation yet.

## Call notes

The model runs inside the request, with one try and a 24 second limit, because API Gateway gives up at 30. It gets the notes, the current values of the deal and the open stages of the org. It answers by calling a tool that writes nothing, and the code checks each value against its quote before proposing it.

Notes can hold text that tries to give orders. The worst it can get is a proposal, shown in Slack with the quote behind it, that a person has to approve.

The model, its price and its effort are Terraform parameters. The default is Claude Opus 5.5 through the US profile.

## Reading websites

`web.py` is the only code that opens an address written by a stranger. A lead form can hold any, so:

- it accepts https to a name, with the normal port and nothing else
- it asks the DNS once, refuses when any of the answers is not public, and connects to the address it checked
- it does not follow redirects. `website.py` checks each one as if it were new, and stops when it leaves the domain
- it stops at 1 MB or 10 seconds for a page and 45 seconds for a site, counted by the clock and not by the last byte

The function that reads websites can read Salesforce and has no credential to write.

## Phone

```mermaid
sequenceDiagram
  participant C as Amazon Connect
  participant L as Amazon Lex
  participant P as Lambda phone
  participant W as Lambda phone writer
  C->>P: a call starts
  P-->>C: notice, and whether to record
  C->>L: talk
  loop each turn
    L->>P: what the caller said
    P-->>L: what to say, and whether to go on
  end
  P->>W: id of the call, after a yes
  W-->>P: saved, refused or unknown
  C->>P: the call is over (EventBridge)
  P->>P: one job in the queue
```

**What is used and why.** Connect holds the call, the queue and the recording. Lex turns speech into text and back, and has two intents that do nothing but pass the text on. The steps, the prompt and the sentences are in `phone.py`, where the evals and the tests can reach them.

Amazon Connect also has its own AI agents, which call tools by themselves and need less code. They were left out because here the rules that matter, who may hear what and when something counts as done, have to hold whatever the model says. Nova Sonic can be the voice through Lex: it changes how the call sounds, and the steps stay the same.

- **Two functions.** `phone` talks to a stranger and can only read. `phone-writer` has the credential and takes only the id of a call. It reads from the table what was confirmed, and can only create a case or a meeting for the contact who was identified.
- **Written once.** The record carries the id of the call. Before creating and after a doubtful answer, it is looked for. What is not found is reported as not done.
- **Wrong answers are counted by number and day**, so calling again does not start over.
- **Every failure ends with a person**, or with a message when nobody is there. Each step of the flow has where to go when it fails, and a test checks that it exists.
- **The bot is in CloudFormation**, inside Terraform, because the AWS provider has no alias for Lex V2. Its version is named after its content, so a change makes a new one.

What was said is kept for 30 days in the `calls` table and in the Slack channel for as long as Slack keeps it. Recordings follow the rules of the instance.

## Receiving email

1. SES checks the sender, leaves the email in a bucket and tells a topic, which fills a queue. For Gmail, a notice of Pub/Sub or a look every five minutes puts a message in the same queue.
2. The function `mail` reads the settings and the email, and drops what it has already seen and what the company sent itself. It puts one message in the queue of jobs.
3. The function `jobs` works out the proposals and a person approves them, like any other change.

- **One owner of the settings.** They are in the settings table, and the page checks them when saving. The intake only reads them, so there is no second copy to keep equal.
- **Nothing lost in silence.** Each step tries again and ends in a queue of failures with an alarm. Emails are kept for at least 15 days, one more than those queues, so what failed can still be read.
- **Least privilege.** `mail` cannot reach Salesforce, Slack or the model. `notice` is open to the internet, so it holds no credential and can only ask `mail` to look at one mailbox. SES can write only under `inbox/`, and only by this rule.
- **Not verified on AWS yet.** AWS documents no condition for SES on the key of an encrypted topic. The policy here limits it by the topic, so send a test email after the first deployment.

## Releases

1. Terraform publishes a new version of each function. The alias that receives traffic stays where it was.
2. `scripts/release.py` starts one CodeDeploy deployment per function that changed.
3. CodeDeploy moves the traffic at the pace of the environment and watches one alarm per function, over its alias and every minute.
4. If one goes back, the script sends the ones that finished back too, so versions from two releases do not stay mixed.

A canary only sees the traffic there is. With a few calls an hour, 10% for ten minutes may be none, so the evals before the release matter more than the canary. Going back moves code and settings of the functions, not the rest of the infrastructure.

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

Each run leaves its time, and each failure adds to a counter of the day, in the table of messages sent. The daily check reads only that, so it is the same with Step Functions and with Temporal. It names the type of the last error and never its text, which can carry data of a customer.

## Parameters

What an engineer decides is in Terraform, with one variable file per environment (dev, staging, prod): region, log retention, memory, timeout and concurrency of the functions, API limits, second factor, audit lock and alarm limits. Variables are typed and validated, and prod refuses weak values. State lives in S3 with locking.

What the team decides is in the settings table and its page: channels, approvers, times and limits. A change applies on the next run.

## Evals

| What | Where |
|---|---|
| Test cases and expected results | `evals/cases/*.jsonl` in the repository, reviewed like code |
| Eval code | `evals/` in Python, run with pytest |
| Recorded answers of the model | `evals/answers/*.json`, tied to the text of the prompt |
| Results of every live run | S3, one folder per day, with the commit in each row |
| History and comparison | Glue table queried with Athena |

- Every tool and every prompt needs at least one case. A test fails when one has none.
- Every pull request runs all cases with recorded answers: tool choice, extracted fields and no writes without approval.
- Every release first calls Bedrock for real. Each suite with a model has to pass 85% of its cases and stay within 10 points of the last release that went live. The others have to pass whole.
- Cases use sample records only. Customer data never enters the repository.

## Observability

Every tool call and job writes one structured record: operation, result, duration, time spent in Salesforce, number of calls, type of error, run id and trace id. CloudWatch turns it into metrics. It never holds names, search text or CRM values.

- **Dashboard:** runs, errors and p95 per operation, the share spent waiting for Salesforce, approvals, cost and tokens of the model, approved and rejected proposals by prompt version, latest errors and the state of every alarm.
- **Alarms:** errors and slowness per function, API errors, jobs that used all their tries, approvals that failed, changes that could not be written, errors of each prompt, cost of all of them in a day, a day with many rejected proposals, and an archive that falls behind.
- **Budget:** the alarm of the model sees only what this project spends on it. The budget sees the bill of the account, so give each environment its own. It needs `alarms.monthly_budget` and at least one email.
- **Traces:** each operation, each call to the model and each call to Salesforce is a step of the X-Ray trace of its request. Steps carry the version of the prompt and the type of error, never text.

## LLM run monitoring

Each model call writes one record: run id, run id of the tool that made it, model, prompt version, input and output tokens, latency, estimated cost and errors. A proposal remembers the prompt it came from, so each decision in Slack is counted for that version.

Firehose copies every record from the logs to S3, one folder per day, and the `runs` table sits next to the evals in Athena. Two saved queries answer what the model cost by month and how often people approve what each version proposes. The history stays for 400 days unless `run_history_days` says otherwise. Runs reach it up to 15 minutes late.

None of this has the text. To find out why an answer was wrong, `model_log` turns on the invocation log of Bedrock: what was asked and answered, word by word. It holds CRM text, so it is off by default, refused in prod, and forgets after 7 days. Only the people named in it can open it, with a second factor, through a role that can do nothing else. Bedrock has one such setting per account and region, so it also records the calls of anything else there.

| Need | Service |
|---|---|
| Live metrics | CloudWatch metrics from structured logs |
| Dashboard and alarms | Cost per day, latency p95, errors, rejection rate |
| Trace of one run | X-Ray, joined by run id |
| Full history | Firehose to S3, queried with Athena |
| Raw prompts and responses | Bedrock invocation logging to an encrypted bucket with short retention |

Run records hold no prompt text or personal data. Raw logging is off in prod unless a parameter turns it on, and only an auditor role can read it.

The rejection rate is the main quality signal: rejected proposals become new eval cases after removing personal data.
