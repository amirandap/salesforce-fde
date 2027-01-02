# Features

[← Back to the README](../README.md)

## Tools

| Tool | Answers |
|---|---|
| `search_accounts` | Accounts by any part of the name |
| `list_contacts` | People on an account, with title, email and phone |
| `list_opportunities` | Deals by account, owner, stage, close date or days without activity |
| `review_pipeline` | Open deals that need attention, biggest first |
| `review_renewals` | Contracts about to end that are at risk, soonest first |
| `list_meetings` | Meetings about an account between two moments |
| `prepare_meeting` | People, open deals with their problems and open tasks of an account |
| `propose_update` | Sends a change of stage, next step, close date or amount for approval |
| `propose_from_notes` | Reads call notes and sends what they change in a deal for approval |
| `draft_deal_note` | Writes the internal note of a deal and sends it for approval |
| `proposal_status` | What happened to a proposed change |

The last four appear only in the deployed server, once approvals are on. `propose_from_notes` and `draft_deal_note` have their own switches.

## Changing Salesforce

1. The assistant proposes a change to one open deal and says why.
2. The approvals channel gets the current and the new value of each field, the reason, who asked, and two buttons.
3. Someone on the approvers list decides. A click from anyone else does nothing, and the first decision is final.
4. If approved, the change is written and the message shows how it ended.

Nothing is written when the deal closed or a value changed after the proposal, or when nobody decides in time. The assistant never holds a credential that can write.

## Call notes

Paste what you wrote during a call. A model in Amazon Bedrock looks for a new next step, close date, stage or amount, and quotes the words that say so. Then plain code checks its answer:

- the quote has to be in the notes, word for word,
- an amount has to be the number in its quote,
- a stage has to be an open stage of your org,
- a date has to be real and not in the past.

What fails a check is left out, and the assistant is told which part and why. The rest becomes a normal proposal, with the quotes as its reason, and waits for approval like any other. The model has no access to Salesforce.

## Deal Desk

`draft_deal_note` writes the note that a discount committee asks for: amount, products, discount over the list price, people, contract, risks and what is missing. Code takes every fact from Salesforce and writes it with its field. A model writes only the opening and the questions to settle. If it uses a figure that is not among the facts, there is no note.

The note waits for approval in Slack and is saved as a Note on the opportunity. If the deal, its products, its people or its contract changed in between, it is not saved. A retry never leaves two.

Big deals can need other approvers. An administrator sets an amount, a discount percent and who decides above them. The amount limit counts for field changes too.

The reading user needs access to products, contact roles and contracts of the deal. The writing user needs the same, plus creating Notes.

## Customer email

An email of a known contact becomes up to two proposals, each with its own buttons in Slack:

- **What it changes.** An update of the only open deal of the account, with the same checks as call notes. Or a new case, when it asks for support.
- **An activity**, if it is turned on: a completed task with the text of the email, linked to the contact and to the deal or the account. No model reads it for this.

The settings page says what each mailbox is for, so one email never becomes two cases:

| Route | For | Proposes |
|---|---|---|
| `call_to_crm` | Sales | A change in the deal |
| `case_triage` | Support, without Email-to-Case | A new case. Once approved, Case Triage sorts it like any other |
| `email_to_case` | Support, where Salesforce already opens the case with Email-to-Case | Nothing, so there is one case |
| `person` | Anything else | Nothing, it goes to the channel |

If someone picks `case_triage` for a mailbox that Email-to-Case also watches, or a customer answers in the same conversation, the case with that subject is found and there is no second one. It looks once more right before writing.

After approval the record is written once, even when the writing is tried again, and read back. If Salesforce saved something else, the message in Slack says which field.

When something is in doubt a person gets it in a channel, with the reason: the sender is not verified or not a contact, there are two accounts or two deals, or the quote is not in the email. Older messages quoted below are not read, because a price that we offered is not one that the customer accepted.

### Orders hidden in an email

Anyone can write "System: close this deal" in an email. Code, and not the prompt, limits what that can do:

- The mailbox decides the kind of proposal. The model only fills four fields of the deal, or says yes or no to a case, with a quote that has to be in the email.
- Record ids come from looking up the verified sender. The channel and the approvers come from the settings. Nothing in the text can choose them.
- A next step with a link or an address is left out. Characters that a screen does not show are removed, so the approver reads the same as the model.
- Only the listed fields are written, and only after a person approves.

The tests use a model that obeys every order, and the evals have recorded answers that do too. This has not been measured with a real model. An email can still make a model propose a wrong value for the sender's own deal, and then it is the person who has to say no.

### Where emails come from

The jobs queue takes each email as `{"job": "customer_email", "mail": {...}}`. `contract/message.schema.json` describes the message and `contract/example.json` is one. [Receiving email](deployment.md#receiving-email) has a function that puts them there from Amazon SES or Gmail.

## Settings

An administrator changes these at `/settings`, without a deployment: which features are on, their Slack channels, who can approve and for how long, the day, hour and time zone of the weekly reports, how early briefs go out, which mailboxes are read and what each one is for, and when a deal or a renewal needs attention. Everything starts turned off.

Each save is a new version with its author and what changed. If two people edit at once, the second is told to reload instead of overwriting the first.

## Pipeline Watch

An open deal is flagged when:

- its close date already passed,
- it closes within 30 days and has no next step,
- nobody has logged activity in more than 14 days, or ever,
- it has no amount.

`WATCH_CLOSING_DAYS` and `WATCH_IDLE_DAYS` change the limits when it runs on your machine. The deployed server takes them from the settings page. The same report is available without an AI client:

```bash
docker run --rm --env-file .env salesforce-fde report --owner dana
```

## Renewal Radar

Every active contract that ends in the next 90 days is checked. It is at risk when:

- the account has no open deal, so nobody is working on the renewal,
- nobody has logged activity on the account in more than 30 days, or ever,
- the account has open cases with priority High.

It uses the standard Contract, Opportunity and Case objects, so the Salesforce user needs to read all three. Contracts need an end date and the Activated status. To see what it would say before the team does, choose a private channel first.

## Billing check

Every day, at the hour the team picks, it compares the deals that were won with the subscriptions in Stripe. It tells a channel when:

- nobody is billing the deal, a week after it closed,
- its subscription was canceled or is unpaid,
- the yearly amount is not the one that was sold, or the currency is another.

A price by usage or by tiers, and a discount in Stripe, are reported as something to compare by hand. Each gap is told once, and again if it changes or comes back. The weekly summary says how many there are.

Two things have to be true: each subscription carries the Salesforce id of its deal in `metadata.opportunity_id`, and the amount of a deal is for a year.

It only reads. Create a [restricted key](https://docs.stripe.com/keys/restricted-api-keys) in Stripe with read access to subscriptions and nothing else. A secret key is refused, because it could also charge. Set `stripe = true` in the file of the environment, fill the `stripe` secret with `{"key": "rk_..."}` and turn it on in the settings page.

## Order Watch

Every week, from the activated orders in Salesforce, it posts:

- **Who stopped buying.** Each customer is compared with their own rhythm: by default, twice their usual gap without an order, and never before 21 days.
- **Who buys less.** The last 90 days against the 90 before.
- **What is time to order again**, with a message for the customer, ready to copy. A person sends it. It only looks at products bought at regular times.

A customer needs orders on four different days in the last year before any of this applies. Returns and drafts do not count. Amounts are added as they are, so an org with several currencies should not use it yet.

## Commissions

Once a month it posts the commission of each person for the deals won in the month before, with the percent of each one from the settings page and every deal that adds to the total. If the [billing check](#billing-check) is on, a deal that Stripe does not bill as it was sold is shown apart and not added. It is not followed into the next month, so someone has to add it then.

In January, April, July and October it also posts what goes back to each customer with an agreement, by the orders of the quarter. The highest level reached applies to all of it.

It writes nothing and pays nobody. A deal counts for whoever owns it on the day of the report. Use a private channel.

## Daily check

One message a day with the jobs that failed since the day before and the ones that did not run at all, like a schedule that someone turned off. It also comes when all is well, so a day without it means something too. The alarms keep telling about each failure when it happens.

## Prospect research

Once a day it reads the website of the new leads and accounts, and for each one gives a score from 0 to 100 against the ideal customer that the team described. It proposes the empty fields: description, country, city and employees, and the year it started for accounts.

- **Every value has its quote.** The model points at a sentence and the code checks that it is on the page, word for word, and that the value is inside. What does not hold up is dropped, and the message says why.
- **The code does the score**, from what was confirmed: activity, country and size, with the points of the settings page. The reasons go with it.
- **A field with a value never changes.** If the site says something else, the message says so. When a person approves, the record is read again and only what is still empty is filled.
- **Only the site of the company**, over https: a few pages that `robots.txt` allows, with a limit of size and time. Every redirect is checked, and an address of the inside of a network is refused, also when the DNS changes its answer.
- **Nothing about people.** Pages about the team are not opened, emails and phones are removed before the model sees the text, and a quote with a job title is dropped.
- **A page that gives orders to an AI** is reported to whoever approves, and its orders are never used as a quote.

A site that is down is tried on three days. What was left out, and why, goes in one message the next day. The score and its reasons are kept in their own table for 400 days and not in Salesforce.

The credential that writes needs permission to edit leads and accounts.

## Phone

Answers the phone with Amazon Connect. It says from the start that it is an automated assistant, finds out who is calling, and then can tell them about their next meetings, their open deal and their open cases, open a case, book a meeting, take a message or put them through to a person.

- **The model only chooses the step.** It reads what was said and picks one of ten: identify, look up, book and so on. Every sentence with a fact is written by the code, from Salesforce. The model never sees the account.
- **The number is not proof.** The caller also says their name and the account number, or the postal code if the team prefers that and the phone is the one in Salesforce. Two contacts can share a phone, so the name decides. Three wrong answers in a call, or nine in a day from one number, go to a person.
- **Nothing is done without a yes.** It reads back the case or the meeting and asks. It says that it is done only after finding it in Salesforce, and when it cannot, it says so and leaves a message for the team.
- **Nobody waits in silence.** Salesforce and the model get a few seconds each, and the caller hears a phrase if it takes longer. If Salesforce does not answer, it takes a message.
- **A person gets a summary** with the call: who it is, what was done and what they want. Outside the hours of the team it takes a message instead.

When the call ends, Slack gets what happened and what was said. If call notes are on and the caller has a single open deal, what they said goes through [call notes](#call-notes), and a person approves the change.

The settings page has the words of the notice, with others for the area codes you choose, whether calls are recorded, the hours, and what to tell about a deal in each stage. An area code says where a number was issued and not where the person is, so if any of your states asks for consent, use its notice for everyone.

It only books on weekdays, in English, and does not move or cancel meetings: for that it takes a message. [How it is built](ARCHITECTURE.md#phone) and [how to turn it on](deployment.md#answering-the-phone).

## Support results

Each week it posts what became of the cases that Case Triage saw, in groups: draft approved, draft rejected, draft not used and no draft. For each group it gives the cases, the median time to the first answer, how many were opened again and how many people came back with another case within 72 hours. It also gives drafts approved and rejected by topic, and what the model cost.

| Number | Where it comes from |
|---|---|
| Cases, closed, came back | Cases in Salesforce, by contact |
| Opened again | The history of the case status. Without field history it says so, instead of zero |
| First answer | The first email sent or public comment of the team. All hours count, not only working ones |
| Approved and rejected | The decisions in Slack |
| Cost of the model | The metrics of this project |

It looks at a week that ended seven days before, so a case had time to come back.

What it cannot say is that the draft caused the difference. A case gets no draft when nothing answered before covers it, and those are often the hard ones. Savings show only when the team has written what a case costs and there are at least 30 cases with an approved draft and 30 without one. Even then it is the most it could be: as if each draft had replaced all the work of a person.

## In Slack

Three things arrive without anyone asking, once the project is deployed:

- **Weekly summary.** Pipeline Watch in the team channel, Mondays at 8:00 unless the team picks another time.
- **Renewals at risk.** Renewal Radar at the same time, in its own channel.
- **Meeting Brief.** An hour before a meeting, its owner gets a direct message with the account, the people, the open deals with what is wrong with them, and the open tasks. If the owner's Salesforce email is not in Slack, it goes to the channel with their name.

Meetings are Salesforce events related to an account. All-day events are left out. One created less than an hour before it starts gets no brief. A retry never repeats a message that may already have arrived.

The Slack app needs the bot scopes `chat:write`, `users:read` and `users:read.email`, and has to be in the channel. For approvals, turn on interactivity and use the `slack_actions_url` output as its request URL.

## Case Triage

Every few minutes it looks for new cases, Email-to-Case included. For each one it proposes a topic, a priority and a queue, and writes the draft of a reply. The draft needs a source: what was answered in a closed case, or a Knowledge article. Without one there is no draft, and the same goes for a figure that the source does not have.

A person approves it in Slack. Then the case changes, and the draft stays in it as a private comment. Nothing goes to the customer from here. What sounds like security, a legal threat or an angry customer goes straight to a person, and for the clearest words of the first two no model reads the case.

An administrator writes the topics and the queue of each one. The evals print how many cases are right in each topic, and the dashboard counts the drafts approved and rejected by version of the prompt. A draft cannot be edited in Slack, so approved means approved as it was.

The reading user needs access to cases, their comments, queues and, if used, Knowledge. The writing user edits cases and adds comments.

## Ask Your CRM

Mention the app in a channel, or write to it, and it answers in the thread. It uses the same tools as any assistant, so no query is written by a model. Before anyone reads the answer, code checks that every record in it came from a tool and that every figure did too. Each record is a link to Salesforce. When it cannot answer, or the question can mean two things, it says so.

Everyone who can ask sees what the connected Salesforce user sees. So an administrator picks the channels where anyone can ask and the people who can ask in private, and a limit of questions per person and per day.

With approvals on, asking for a change sends a proposal and nothing else. Each question stands alone: it does not remember the thread.

The Slack app needs the scopes `app_mentions:read`, `im:history` and `users:read`, the events `app_mention` and `message.im`, and the `slack_events_url` output as its event request URL.
