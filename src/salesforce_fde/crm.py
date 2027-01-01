"""The read-only questions a sales team asks about its CRM."""

import re
from datetime import UTC, date, datetime, timedelta

from . import soql
from .client import SalesforceClient

MAX_ROWS = 200

ACCOUNT_FIELDS = "Id, Name, Industry, Type, Website, Owner.Name, LastActivityDate"
CONTACT_FIELDS = "Id, Name, Title, Email, Phone, Account.Name"
OPPORTUNITY_FIELDS = (
    "Id, Name, StageName, Amount, CloseDate, NextStep, LastActivityDate, "
    "IsClosed, AccountId, Account.Name, Owner.Name"
)
PRODUCT_FIELDS = "Id, Name, Quantity, ListPrice, UnitPrice, TotalPrice"
MEETING_FIELDS = (
    "Id, Subject, StartDateTime, EndDateTime, Location, AccountId, "
    "Account.Name, Who.Name, Owner.Name, Owner.Email"
)
CONTRACT_FIELDS = (
    "Id, ContractNumber, StartDate, EndDate, AccountId, "
    "Account.Name, Account.LastActivityDate, Owner.Name"
)
CASE_FIELDS = (
    "Id, CaseNumber, Subject, Description, Priority, IsClosed, OwnerId, Owner.Name, Account.Name"
)
PROSPECT_FIELDS = {
    "Lead": "Id, Company, Website, Description, Country, City, NumberOfEmployees, CreatedDate",
    "Account": (
        "Id, Name, Website, Description, BillingCountry, BillingCity, NumberOfEmployees, "
        "YearStarted, CreatedDate"
    ),
}
CALLER_FIELDS = (
    "Id, Name, Phone, MobilePhone, AccountId, Account.Name, Account.AccountNumber, "
    "Account.BillingPostalCode, OwnerId, Owner.Name"
)
TASK_FIELDS = "Id, Subject, Status, Priority, ActivityDate, Owner.Name"


def search_accounts(client: SalesforceClient, name: str, limit: int = 20) -> list[dict]:
    if not name.strip():
        raise ValueError("name cannot be empty")
    return _select(
        client,
        ACCOUNT_FIELDS,
        "Account",
        [f"Name LIKE {soql.contains(name.strip())}"],
        "Name ASC",
        limit,
    )


def get_account(client: SalesforceClient, account_id: str) -> dict:
    where = [f"Id = {soql.record_id(account_id)}"]
    found = _select(client, ACCOUNT_FIELDS, "Account", where, "Name ASC", 1)
    if not found:
        raise ValueError(f"No account with Id {account_id}")
    return found[0]


def list_prospects(client: SalesforceClient, tables: list[str], since: datetime) -> list[dict]:
    """New leads and accounts that have a website, the oldest first."""
    where = [f"CreatedDate >= {_moment(since)}", "Website != null"]
    found = [record for table in tables for record in _prospects(client, table, where, None)]
    return sorted(found, key=lambda record: (record["CreatedDate"], record["Id"]))


def find_prospect(client: SalesforceClient, table: str, record_id: str) -> dict | None:
    """A lead or an account. None when it was deleted, or the lead was converted."""
    return next(iter(_prospects(client, table, [f"Id = {soql.record_id(record_id)}"], 1)), None)


def prospects_with_site(client: SalesforceClient, site: str) -> list[dict]:
    """The leads and accounts that mention a domain. The caller checks that it is the same."""
    where = [f"Website LIKE {soql.contains(site)}"]
    return [one for table in PROSPECT_FIELDS for one in _prospects(client, table, where, MAX_ROWS)]


def _prospects(
    client: SalesforceClient, table: str, where: list[str], limit: int | None
) -> list[dict]:
    """`Name` is always the one of the company. The name of a lead is of a person."""
    if table == "Lead":
        where = [*where, "IsConverted = false"]
    rows = _select(client, PROSPECT_FIELDS[table], table, where, "CreatedDate ASC", limit)
    return [{**row, "Table": table, "Name": row.get("Company") or row.get("Name")} for row in rows]


def list_contacts(client: SalesforceClient, account_id: str, limit: int = 50) -> list[dict]:
    where = [f"AccountId = {soql.record_id(account_id)}"]
    return _select(client, CONTACT_FIELDS, "Contact", where, "Name ASC", limit)


def find_contacts(client: SalesforceClient, email: str) -> list[dict]:
    """Everyone with exactly this address, and the account of each one."""
    where = [f"Email = {soql.text(email)}"]
    return _select(client, f"{CONTACT_FIELDS}, AccountId", "Contact", where, "Name ASC", 50)


def find_contacts_by_phone(client: SalesforceClient, number: str) -> list[dict]:
    """Everyone with this number, however it was typed: +1 (555) 010-0199 is 555.010.0199."""
    digits = re.sub(r"\D", "", number)[-10:]
    if len(digits) < 10:  # hidden, or too short to tell people apart
        return []
    # Typed numbers always keep the last four together. The rest is compared here.
    like = soql.contains(digits[-4:])
    where = [f"(Phone LIKE {like} OR MobilePhone LIKE {like})"]
    found = _select(client, CALLER_FIELDS, "Contact", where, "Id ASC", None)
    phones = ("Phone", "MobilePhone")
    return [
        one for one in found if any(digits in re.sub(r"\D", "", one[name] or "") for name in phones)
    ]


def find_contacts_by_account_number(client: SalesforceClient, number: str) -> list[dict]:
    """The people of the accounts with these letters and digits, whatever is between them: AC104
    also finds AC-104."""
    signs = re.sub(r"[\W_]", "", number)[:20]
    if len(signs) < 4:
        return []
    pattern = soql.text("%".join(signs))
    where = [f"Account.AccountNumber LIKE {pattern}"]
    return _select(client, CALLER_FIELDS, "Contact", where, "Id ASC", None)


def list_opportunities(
    client: SalesforceClient,
    account_id: str | None = None,
    owner: str | None = None,
    stage: str | None = None,
    closing_before: date | None = None,
    idle_days: int | None = None,
    include_closed: bool = False,
    limit: int | None = 50,
    today: date | None = None,
) -> list[dict]:
    where = []
    if not include_closed:
        where.append("IsClosed = false")
    if account_id:
        where.append(f"AccountId = {soql.record_id(account_id)}")
    if owner:
        where.append(f"Owner.Name LIKE {soql.contains(owner)}")
    if stage:
        where.append(f"StageName = {soql.text(stage)}")
    if closing_before:
        where.append(f"CloseDate < {closing_before.isoformat()}")
    if idle_days is not None:
        if idle_days < 1:
            raise ValueError("idle_days must be 1 or more")
        since = (today or date.today()) - timedelta(days=idle_days)
        # A deal with no activity at all is idle too.
        where.append(f"(LastActivityDate < {since.isoformat()} OR LastActivityDate = null)")
    return _select(client, OPPORTUNITY_FIELDS, "Opportunity", where, "CloseDate ASC", limit)


def get_opportunity(client: SalesforceClient, opportunity_id: str) -> dict:
    where = [f"Id = {soql.record_id(opportunity_id)}"]
    found = _select(client, OPPORTUNITY_FIELDS, "Opportunity", where, "Name ASC", 1)
    if not found:
        raise ValueError(f"No opportunity with Id {opportunity_id}")
    return found[0]


def list_won_deals(client: SalesforceClient, since: date) -> list[dict]:
    """Every deal won from `since` on, the oldest first."""
    where = ["IsWon = true", f"CloseDate >= {since.isoformat()}"]
    return _select(client, OPPORTUNITY_FIELDS, "Opportunity", where, "CloseDate ASC", None)


def list_products(client: SalesforceClient, opportunity_id: str) -> list[dict]:
    where = [f"OpportunityId = {soql.record_id(opportunity_id)}"]
    return _select(client, PRODUCT_FIELDS, "OpportunityLineItem", where, "Id ASC", MAX_ROWS)


def list_deal_people(client: SalesforceClient, opportunity_id: str) -> list[dict]:
    """The contacts with a part in the deal. An account can have many more."""
    fields = "Id, Role, IsPrimary, Contact.Name, Contact.Title"
    where = [f"OpportunityId = {soql.record_id(opportunity_id)}"]
    return _select(client, fields, "OpportunityContactRole", where, "Id ASC", 50)


def list_active_contracts(client: SalesforceClient, account_id: str) -> list[dict]:
    where = ["StatusCode = 'Activated'", f"AccountId = {soql.record_id(account_id)}"]
    return _select(client, "Id, StartDate, EndDate", "Contract", where, "EndDate ASC", 50)


def find_note(client: SalesforceClient, parent_id: str, title: str) -> bool:
    where = [f"ParentId = {soql.record_id(parent_id)}", f"Title = {soql.text(title)}"]
    return bool(_select(client, "Id", "Note", where, "Id ASC", 1))


def list_open_stages(client: SalesforceClient) -> list[str]:
    """In the order the team sees them. Winning or losing a deal is left to a person."""
    where = ["IsActive = true", "IsClosed = false"]
    found = _select(client, "ApiName", "OpportunityStage", where, "SortOrder ASC", MAX_ROWS)
    return [stage["ApiName"] for stage in found]


def list_meetings(
    client: SalesforceClient, start: datetime, end: datetime, limit: int | None = 50
) -> list[dict]:
    """Meetings about an account that start from `start` up to, not including, `end`."""
    where = [
        f"StartDateTime >= {_moment(start)}",
        f"StartDateTime < {_moment(end)}",
        *_REAL_MEETINGS,
    ]
    return _select(client, MEETING_FIELDS, "Event", where, "StartDateTime ASC", limit)


def list_meetings_with(client: SalesforceClient, contact_id: str, start: datetime) -> list[dict]:
    """The next meetings of one contact, in the next 60 days."""
    where = [
        f"WhoId = {soql.record_id(contact_id)}",
        f"StartDateTime >= {_moment(start)}",
        f"StartDateTime < {_moment(start + timedelta(days=60))}",
        "IsAllDayEvent = false",
        "IsChild = false",
    ]
    fields = "Id, StartDateTime, Owner.Name"
    return _select(client, fields, "Event", where, "StartDateTime ASC", 20)


def list_busy(
    client: SalesforceClient, owner_id: str, start: datetime, end: datetime
) -> list[dict]:
    """What a person of the team has in their calendar, also what they were invited to."""
    where = [
        f"OwnerId = {soql.record_id(owner_id)}",
        f"StartDateTime < {_moment(end)}",
        f"EndDateTime > {_moment(start)}",
        "ShowAs != 'Free'",
    ]
    fields = "Id, StartDateTime, EndDateTime, IsAllDayEvent"
    return _select(client, fields, "Event", where, "StartDateTime ASC", None)


def find_meeting(client: SalesforceClient, event_id: str) -> dict | None:
    where = [f"Id = {soql.record_id(event_id)}", *_REAL_MEETINGS]
    return next(iter(_select(client, MEETING_FIELDS, "Event", where, "StartDateTime ASC", 1)), None)


def list_open_tasks(client: SalesforceClient, account_id: str, limit: int = 50) -> list[dict]:
    where = [f"AccountId = {soql.record_id(account_id)}", "IsClosed = false"]
    return _select(client, TASK_FIELDS, "Task", where, "ActivityDate ASC NULLS LAST", limit)


def list_new_cases(client: SalesforceClient, start: datetime, end: datetime) -> list[str]:
    """Ids of the cases created from `start` up to, not including, `end`."""
    where = [f"CreatedDate >= {_moment(start)}", f"CreatedDate < {_moment(end)}"]
    where.append("IsClosed = false")
    return [row["Id"] for row in _select(client, "Id", "Case", where, "CreatedDate ASC", None)]


def list_cases(client: SalesforceClient, start: datetime, end: datetime) -> list[dict]:
    """Every case created from `start` up to, not including, `end`, open or closed."""
    where = [f"CreatedDate >= {_moment(start)}", f"CreatedDate < {_moment(end)}"]
    fields = "Id, CreatedDate, ClosedDate, ContactId"
    return _select(client, fields, "Case", where, "CreatedDate ASC", None)


def first_answers(client: SalesforceClient, case_ids: list[str]) -> dict[str, datetime]:
    """When each case got its first answer: an email we sent, or a comment of ours that the
    customer can read."""
    found: dict[str, datetime] = {}
    sources = (
        ("EmailMessage", "MessageDate", ["Incoming = false", "Status = '3'"]),  # 3 is sent
        ("CaseComment", "CreatedDate", ["IsPublished = true", "CreatedBy.UserType = 'Standard'"]),
    )
    for table, when, where in sources:
        for row in _of_many(client, f"ParentId, {when}", table, "ParentId", case_ids, where):
            at = moment(row[when])
            found[row["ParentId"]] = min(at, found.get(row["ParentId"], at))
    return found


def reopened_cases(client: SalesforceClient, case_ids: list[str]) -> set[str] | None:
    """Cases whose status went from a closed one to an open one. None when Salesforce does not
    keep that history."""
    fields = "CaseId, OldValue, NewValue"
    where = ["Field = 'Status'"]
    changes = _of_many(client, fields, "CaseHistory", "CaseId", case_ids, where)
    if case_ids and not changes:
        return None
    statuses = _select(client, "ApiName, MasterLabel", "CaseStatus", ["IsClosed = true"], "Id", 200)
    closed = {name for status in statuses for name in (status["ApiName"], status["MasterLabel"])}
    return {
        change["CaseId"]
        for change in changes
        if change["OldValue"] in closed and change["NewValue"] not in closed
    }


def cases_of_contacts(
    client: SalesforceClient, contact_ids: list[str], since: datetime
) -> list[dict]:
    where = [f"CreatedDate >= {_moment(since)}"]
    return _of_many(client, "Id, ContactId, CreatedDate", "Case", "ContactId", contact_ids, where)


def _of_many(
    client: SalesforceClient, fields: str, table: str, parent: str, ids: list[str], where: list[str]
) -> list[dict]:
    """A query has a maximum length, so many parents take several."""
    found = []
    for start in range(0, len(ids), MAX_ROWS):
        some = ", ".join(soql.record_id(one) for one in ids[start : start + MAX_ROWS])
        found += _select(client, fields, table, [f"{parent} IN ({some})", *where], "Id ASC", None)
    return found


def get_case(client: SalesforceClient, case_id: str) -> dict:
    where = [f"Id = {soql.record_id(case_id)}"]
    found = _select(client, CASE_FIELDS, "Case", where, "Id ASC", 1)
    if not found:
        raise ValueError(f"No case with Id {case_id}")
    return found[0]


def list_open_cases_of(client: SalesforceClient, contact_id: str) -> list[dict]:
    where = [f"ContactId = {soql.record_id(contact_id)}", "IsClosed = false"]
    fields = "Id, CaseNumber, Subject, CreatedDate"
    return _select(client, fields, "Case", where, "CreatedDate DESC", 20)


def list_of_contact(
    client: SalesforceClient, table: str, contact_id: str, since: datetime, fields: tuple[str, ...]
) -> list[dict]:
    """Every task, meeting or case of a person created from `since` on, with its text."""
    who = {"Task": "WhoId", "Event": "WhoId", "Case": "ContactId"}[table]
    where = [f"{who} = {soql.record_id(contact_id)}", f"CreatedDate >= {_moment(since)}"]
    return _select(client, ", ".join(("Id", *fields)), table, where, "CreatedDate ASC", None)


def find_queue(client: SalesforceClient, name: str) -> dict | None:
    where = ["Type = 'Queue'", f"Name = {soql.text(name)}"]
    return next(iter(_select(client, "Id, Name", "Group", where, "Id ASC", 1)), None)


def search_solved_cases(client: SalesforceClient, words: list[str], limit: int) -> list[dict]:
    where = ["IsClosed = true", _any_word("Subject", words)]
    return _select(client, "Id, CaseNumber, Subject", "Case", where, "CreatedDate DESC", limit)


def search_articles(
    client: SalesforceClient, words: list[str], language: str, limit: int
) -> list[dict]:
    """Published ones, in one language."""
    where = [
        "PublishStatus = 'Online'",
        f"Language = {soql.text(language)}",
        _any_word("Title", words),
    ]
    fields = "Id, Title, Summary"
    return _select(client, fields, "KnowledgeArticleVersion", where, "Title ASC", limit)


def list_comments(client: SalesforceClient, case_ids: list[str], public: bool) -> list[str]:
    """`public` are the ones that the customer could read."""
    ids = ", ".join(soql.record_id(one) for one in case_ids)
    where = [f"ParentId IN ({ids})", f"IsPublished = {str(public).lower()}"]
    fields = "Id, CommentBody"
    found = _select(client, fields, "CaseComment", where, "CreatedDate ASC", MAX_ROWS)
    return [row["CommentBody"] or "" for row in found]


def _any_word(field: str, words: list[str]) -> str:
    return f"({' OR '.join(f'{field} LIKE {soql.contains(word)}' for word in words)})"


def list_ending_contracts(
    client: SalesforceClient, start: date, end: date, owner: str | None = None
) -> list[dict]:
    """Active contracts whose last day is from `start` to `end`, both included."""
    where = _ending(start, end)
    if owner:
        where.append(f"Owner.Name LIKE {soql.contains(owner)}")
    return _select(client, CONTRACT_FIELDS, "Contract", where, "EndDate ASC", None)


def accounts_with_open_deals(client: SalesforceClient, start: date, end: date) -> list[str]:
    """Among the accounts with a contract that ends in the period, once per deal."""
    return _accounts(client, "Opportunity", ["IsClosed = false"], start, end)


def accounts_with_urgent_cases(client: SalesforceClient, start: date, end: date) -> list[str]:
    """Among the accounts with a contract that ends in the period, once per case."""
    return _accounts(client, "Case", ["IsClosed = false", "Priority = 'High'"], start, end)


def list_orders(client: SalesforceClient, start: date, end: date) -> list[dict]:
    """The orders that are firm, without returns, the oldest first."""
    fields = "Id, AccountId, Account.Name, Owner.Name, EffectiveDate, TotalAmount"
    where = [
        "StatusCode = 'Activated'",
        "IsReductionOrder = false",
        "AccountId != null",
        f"EffectiveDate >= {start.isoformat()}",
        f"EffectiveDate <= {end.isoformat()}",
    ]
    return _select(client, fields, "Order", where, "EffectiveDate ASC", None)


def list_ordered_products(client: SalesforceClient, start: date, end: date) -> list[dict]:
    """What those orders carried."""
    fields = "Id, Order.AccountId, Order.EffectiveDate, Product2.Name, Quantity"
    where = [
        "Order.StatusCode = 'Activated'",
        "Order.IsReductionOrder = false",
        f"Order.EffectiveDate >= {start.isoformat()}",
        f"Order.EffectiveDate <= {end.isoformat()}",
    ]
    return _select(client, fields, "OrderItem", where, "Id ASC", None)


def _accounts(
    client: SalesforceClient, table: str, where: list[str], start: date, end: date
) -> list[str]:
    ending = f"SELECT AccountId FROM Contract WHERE {' AND '.join(_ending(start, end))}"
    where = [*where, f"AccountId IN ({ending})"]
    return [row["AccountId"] for row in _select(client, "AccountId", table, where, "Id ASC", None)]


def _ending(start: date, end: date) -> list[str]:
    # The names of the statuses can be changed in each org. Their codes cannot.
    return [
        "StatusCode = 'Activated'",
        f"EndDate >= {start.isoformat()}",
        f"EndDate <= {end.isoformat()}",
    ]


# Salesforce keeps one more copy of the event for every person invited, marked IsChild.
_REAL_MEETINGS = ("AccountId != null", "IsAllDayEvent = false", "IsChild = false")


def moment(text: str) -> datetime:
    """A time as Salesforce writes it, 2026-12-29T14:00:00.000+0000."""
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%f%z")


def _moment(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("a meeting time needs its time zone")
    return f"{value.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"


def _select(
    client: SalesforceClient,
    fields: str,
    table: str,
    where: list[str],
    order: str,
    limit: int | None,
) -> list[dict]:
    """Pass limit=None only for reports that need every record."""
    if limit is not None and not 1 <= limit <= MAX_ROWS:
        raise ValueError(f"limit must be between 1 and {MAX_ROWS}")
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    query = f"SELECT {fields} FROM {table}{clause} ORDER BY {order}"
    if limit is not None:
        query += f" LIMIT {limit}"
    return [_flatten(record) for record in client.query(query)]


def _flatten(record: dict) -> dict:
    """Drop API metadata and turn {"Owner": {"Name": "Ana", "Email": "a@b.c"}} into
    {"Owner": "Ana", "OwnerEmail": "a@b.c"}."""
    flat = {}
    for key, value in record.items():
        if key == "attributes":
            continue
        if isinstance(value, dict):
            flat[key] = value.get("Name")
            flat |= {key + k: v for k, v in value.items() if k not in ("attributes", "Name")}
        else:
            flat[key] = value
    return flat
