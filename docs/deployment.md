# Deployment

[← Back to the README](../README.md)

## Remote access

`salesforce-fde http` serves the tools at `/mcp`. It does not start without an identity provider, and no request reaches Salesforce unless its token is signed by that issuer, unexpired, meant for this server and carries the required scope. Any OpenID Connect provider with JWT access tokens works. The variables are in `.env.example`.

Everyone who signs in sees what the connected Salesforce user can see, so give that user the least it needs.

Run it behind HTTPS.

## Deployment

Target: AWS, with Terraform. API Gateway and Cognito are in front, EventBridge Scheduler and SQS run the jobs, Step Functions holds each change until someone approves it, Bedrock reads the call notes, and every Lambda function has its own role under a permissions boundary. A dashboard and alarms come with it. It is tested without an account and has not been applied to one yet. What comes next is in [docs/ARCHITECTURE.md](ARCHITECTURE.md).

Sizes, limits, retention and allowed clients are typed variables, with one file per environment in `infra/environments`.

Create the state bucket, once per account:

```bash
export TF_VAR_aws_account_id=<your account>
export TF_VAR_salesforce='{domain="https://yourcompany.my.salesforce.com"}'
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

Create the rest and fill the secrets. The `secrets` output says what JSON each one expects. Use two Salesforce apps: one whose user can only read, and one whose user can also edit opportunities, create and edit cases, create tasks, and add notes and comments. For the phone, the second one also creates events.

```bash
terraform -chdir=infra apply -var-file=environments/dev.tfvars
terraform -chdir=infra output secrets

for secret in salesforce-read salesforce-write slack slack-signing; do
  aws secretsmanager put-secret-value \
    --secret-id "salesforce-fde-dev/$secret" \
    --secret-string "file://$secret.json"
done
```

Delete the files afterwards. In Bedrock, the account needs access to the model in the `model` variable. Check its price there too, because the cost alarm uses it.

Then add people to the Cognito user pool, put whoever runs this in its `admins` group, and open `settings_url` to choose channels and turn things on. MCP clients need the `mcp_url` and `client_ids` outputs. Addresses in the `alarms` variable get an email when something breaks.

### Receiving email

Off by default. It adds a queue with its dead letter queue, a private encrypted bucket that forgets each email after 15 days, a function that reads them, and three alarms.

The function is a separate TypeScript package, `mail-intake`, which is not in this repository and not on npm yet. So a clone of this repository cannot build it: you bring a zip. It can also be your own, for Node.js 22, with the two handlers below and a message that fits `contract/message.schema.json`.

| Handler | Receives |
|---|---|
| `index.mail` | From its queue, the notice of SES about each email, or `{"gmail": "pull"}` and `{"gmail": "watch"}` |
| `index.notice` | The push of Pub/Sub, over the internet. Only with Gmail |

Put the zip in `infra/`, and in the file of the environment:

```hcl
mail_intake = {
  package = "mail-intake.zip"

  # Amazon SES. The domain needs its MX record there, and the rule set has to be active already.
  ses = { rule_set = "inbound", domains = ["in.yourcompany.com"] }

  # Gmail. The service account signs the notices.
  gmail = { topic = "projects/acme/topics/mail", push_account = "push@acme.iam.gserviceaccount.com" }
}
```

One of the two is enough. Then:

1. With SES, if GitHub does the releases, apply the bootstrap with `TF_VAR_receives_mail=true`. Terraform only adds a rule to the set. It never creates or activates one, because an account has a single active set. The rule asks for TLS, so a sender without it is refused.
2. With Gmail, fill the `gmail` secret, and point a push subscription with a signed token at the `notice_url` in the `mail_intake` output. Use that same address as its audience.
3. In the settings page, add the mailboxes and the domains of your customers, and turn on emails.

Turn it on in that order. While emails are off in the page, one from SES waits in the failed queue for 14 days and an alarm says so. Send it again from there with the redrive of SQS. Gmail catches up alone. The releases from GitHub need the zip too, so commit it to your copy.

With Temporal there is no intake: start the job `customer_email` from your own.

### Answering the phone

Off by default. You need an instance of Amazon Connect with contact events on, a queue with people, and a phone number. Creating the number is left out on purpose: it costs money each day and some countries ask for papers.

```hcl
phone = {
  instance_id = "11111111-2222-3333-4444-555555555555"
  queue_id    = "66666666-7777-8888-9999-000000000000"

  # Optional: speech to speech with Nova Sonic instead of Lex and Polly. The model of your region.
  # voice            = { name = "Matthew", engine = "generative" }
  # speech_model_arn = "arn:aws:bedrock:us-east-1::foundation-model/<model>"
}
```

1. If GitHub does the releases, apply the bootstrap with `TF_VAR_answers_phone=true`.
2. Apply, and in the settings page write the name of the company and the channel, and turn it on. Until then the flow sends every call to the queue.
3. In Amazon Connect, choose the flow of the `phone_flow_id` output for your number, and call it.

The user that only reads needs contacts, accounts, opportunities, cases and events. To hear recordings, the instance needs its storage for them turned on.

It has not taken a real call yet. The tests cover the conversation, the two functions, the flow and the template of the bot.

### With Temporal, without AWS

Approvals and jobs can run on Temporal instead. On one machine:

```bash
cp .env.example .env   # fill it in, with TEMPORAL_DATA_KEY=$(openssl rand -hex 32)
docker compose up --build --detach
docker compose run --rm -T jobs settings /dev/stdin < team.json
```

`team.json` has the channels, approvers and times that the settings page has on AWS. Run `docker compose run --rm jobs settings` to see them all. Put a proxy with TLS in front of port 8080 and give Slack `/slack/actions` and `/slack/events`. Runs are at `http://localhost:8233`.

An MCP client starts the server with `docker compose run --rm -T jobs stdio`. It offers the changes that need no model. Notes, emails, cases and questions use Bedrock, so they need AWS credentials in the `jobs` service. [When each one fits](ARCHITECTURE.md#with-temporal).

### Releases from GitHub

The first deployment is by hand. After it, the Deploy workflow does the rest, without any AWS key stored in GitHub:

1. Shows which resources would change.
2. Runs the evals with the real model. A result below the minimum, or clearly below the last release, stops here.
3. Waits for whoever protects the environment to approve.
4. Pushes the image and applies, if the changes are still the ones shown.
5. Moves the traffic to the new versions with CodeDeploy. In prod, 10% goes first and the rest ten minutes later. If a function starts failing, all of them go back.

To turn it on, name your repository in both configurations and apply them again:

```bash
export TF_VAR_github="$(gh api repos/<owner>/<repository> --jq \
  '{owner: .owner.login, owner_id: "\(.owner.id)", repository: .name, repository_id: "\(.id)"}')"

terraform -chdir=infra/bootstrap apply
terraform -chdir=infra apply -var-file=environments/dev.tfvars
```

In GitHub, create the environments `dev-check` and `dev`, both limited to the `main` branch and with the secrets `AWS_ACCOUNT_ID` and `SALESFORCE_DOMAIN`. Add reviewers to `dev`. For staging or prod, add them to the `environments` variable of the bootstrap and repeat.

Once an environment releases this way, a manual `apply` publishes new versions but does not send them traffic. `python scripts/release.py salesforce-fde-dev` does.
