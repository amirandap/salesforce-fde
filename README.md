# salesforce-fde

Let an AI assistant work with Salesforce the way a sales team needs it: **it reads freely, and writes only after a person approves.**

Built for the problems that show up when you sit next to a sales team: deals nobody has touched, notes that never reach the CRM, meetings prepared five minutes before they start.

## What you can ask it

- *"Which open deals need attention?"*
- *"Prepare me for the meeting with this account."*
- *"Here are my call notes. What should change in the deal?"*
- *"Which contracts end soon and look at risk?"*

## How a change is made

```mermaid
flowchart LR
    A[Assistant proposes] --> B[Slack: old value, new value, reason]
    B --> C{An approver decides}
    C -- Approve --> D[Written to Salesforce]
    C -- Reject or no answer --> E[Nothing changes]
```

## What it does

| Area | Features |
|---|---|
| Ask | Search accounts, contacts and deals from any MCP client or from Slack |
| Watch | Stalled deals, renewals at risk, Stripe billing gaps, customers who stop buying, commissions |
| Prepare | Meeting briefs, deal notes, research on new leads |
| Update, with approval | Call notes and customer emails turned into proposed changes, support case triage |
| Phone | Answers calls with Amazon Connect (needs a number; no real call taken yet) |

Each one is explained in [docs/features.md](docs/features.md). Everything is off until an administrator turns it on.

## Principles

- Reads are open. Writes are proposed first and applied only after approval.
- Every change is logged with who asked, what changed and when.
- Permissions come from the Salesforce user behind the connection.
- No credentials in the repository.

## Quick start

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

Then ask your assistant: *"Which open deals need attention?"*

## Documentation

| I want to | Read |
|---|---|
| Know what each feature does and which Salesforce permissions it needs | [docs/features.md](docs/features.md) |
| Deploy it to AWS, or run it with Temporal | [docs/deployment.md](docs/deployment.md) |
| Run the tests and evals | [docs/development.md](docs/development.md) |
| Understand how it is built | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
