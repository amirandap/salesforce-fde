# salesforce-fde

Tools that let an AI assistant work with Salesforce the way a sales team needs it: read freely, write only after a person approves.

Built around the problems that show up when an engineer sits next to a sales team: deals nobody has touched, notes that never reach the CRM, meetings prepared five minutes before they start.

## Principles

- Reads are open. Writes are proposed first and applied only after approval.
- Every change is logged with who asked, what changed and when.
- Permissions come from the Salesforce user behind the connection.
- No credentials in the repository.

## Roadmap

| Tool | What it does | Status |
|---|---|---|
| Connection | OAuth 2.0 client credentials and SOQL queries with pagination | Done |
| MCP server | Search accounts, list contacts and filter opportunities, read-only | Done |
| Remote access | The same tools over HTTP, with an access token on every request | Done |
| Pipeline Watch | Flags stalled or incomplete opportunities, with the reasons | Done |
| Monday summary | Posts the Pipeline Watch report in Slack every week | Done |
| Meeting Brief | Account, contacts and open items in Slack before a meeting | Done |
| Call-to-CRM | Turns call notes into proposed opportunity updates | Planned |
| Deal Desk | Drafts the internal deal note and saves it once approved | Planned |
| Ask Your CRM | Read-only questions from Slack | Planned |
| Renewal Radar | Renewals at risk, 90 days ahead | Planned |
| Case Triage | Classifies support cases and drafts the reply | Planned |

All of them sit on one MCP server, so any MCP client can use them.

## Setup

1. In Salesforce, create an External Client App, enable the client credentials flow and pick the user it runs as. That user's permissions are the limit of what the tools can see.
2. Copy `.env.example` to `.env` and fill it in.
3. Build the image:

```bash
docker build -t salesforce-fde .
```

4. Add it to your MCP client:

```json
{
  "mcpServers": {
    "salesforce": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "--env-file", "/path/to/.env", "salesforce-fde"]
    }
  }
}
```

## Tools

| Tool | Answers |
|---|---|
| `search_accounts` | Accounts by any part of the name |
| `list_contacts` | People on an account, with title, email and phone |
| `list_opportunities` | Deals by account, owner, stage, close date or days without activity |
| `review_pipeline` | Open deals that need attention, biggest first |
| `list_meetings` | Meetings about an account between two moments |
| `prepare_meeting` | People, open deals with their problems and open tasks of an account |

## Pipeline Watch

An open deal is flagged when:

- its close date already passed,
- it closes within 30 days and has no next step,
- nobody has logged activity in more than 14 days, or ever,
- it has no amount.

`WATCH_CLOSING_DAYS` and `WATCH_IDLE_DAYS` change the limits. The same report is available without an AI client:

```bash
docker run --rm --env-file .env salesforce-fde report --owner dana
```

## In Slack

Two things arrive without anyone asking, once the project is deployed:

- **Monday summary.** Pipeline Watch in the team channel, Mondays at 8:00.
- **Meeting Brief.** An hour before a meeting, its owner gets a direct message with the account, the people, the open deals with what is wrong with them, and the open tasks. If the owner's Salesforce email is not in Slack, it goes to the channel with their name.

Meetings are Salesforce events related to an account. All-day events are left out. One created less than an hour before it starts gets no brief.

The Slack app needs the bot scopes `chat:write`, `users:read` and `users:read.email`, and has to be in the channel. Times, time zone and switches are the `pipeline_summary` and `meeting_briefs` variables in `infra/environments`.

## Remote access

`salesforce-fde http` serves the tools at `/mcp`. It does not start without an identity provider, and no request reaches Salesforce unless its token is signed by that issuer, unexpired, meant for this server and carries the required scope. Any OpenID Connect provider with JWT access tokens works. The variables are in `.env.example`.

Everyone who signs in sees what the connected Salesforce user can see, so give that user the least it needs.

Run it behind HTTPS.

## Development

```bash
pip install -e '.[dev]'
pytest
python -m evals.run
```

The evals ask the server real questions against the sample records in `evals/` and check which records come back. Each case is one line in `evals/cases/`. They cover the tools, not yet a model choosing between them.

## Deployment

Target: AWS, with Terraform. The remote server and the scheduled jobs are ready to deploy: API Gateway and Cognito in front, EventBridge Scheduler and SQS behind the jobs, one Lambda function for each with its own role and permissions boundary, and the credentials in Secrets Manager. It is tested without an account and has not been applied to one yet. What comes next is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

Sizes, limits, retention and allowed clients are typed variables, with one file per environment in `infra/environments`.

Create the state bucket, once per account:

```bash
export TF_VAR_aws_account_id=<your account>
export TF_VAR_salesforce='{domain="https://yourcompany.my.salesforce.com"}'
export TF_VAR_slack_channel=<channel id>
export TF_VAR_image_tag=$(git rev-parse --short HEAD)

terraform -chdir=infra/bootstrap init
terraform -chdir=infra/bootstrap apply
```

Create the registry and push the image. The function needs it to exist:

```bash
terraform -chdir=infra init \
  -backend-config=environments/dev.backend.hcl \
  -backend-config="bucket=salesforce-fde-tfstate-$TF_VAR_aws_account_id"
terraform -chdir=infra apply -var-file=environments/dev.tfvars -target=module.registry

repository=$(terraform -chdir=infra output -raw repository_url)
aws ecr get-login-password | docker login --username AWS --password-stdin "${repository%%/*}"
docker build --platform linux/amd64 --provenance=false -t "$repository:$TF_VAR_image_tag" .
docker push "$repository:$TF_VAR_image_tag"
```

Create the rest and store the credentials in two JSON files, `client_id` and `client_secret` for Salesforce and `token` for Slack:

```bash
terraform -chdir=infra apply -var-file=environments/dev.tfvars
aws secretsmanager put-secret-value \
  --secret-id "$(terraform -chdir=infra output -raw salesforce_secret)" \
  --secret-string file://salesforce.json
aws secretsmanager put-secret-value \
  --secret-id "$(terraform -chdir=infra output -raw slack_secret)" \
  --secret-string file://slack.json
```

Delete both files afterwards. In `dev` the schedules start turned off. Then add people to the Cognito user pool and give the MCP client the `mcp_url` and `client_ids` outputs.
