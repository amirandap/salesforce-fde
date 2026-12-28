"""The read-only questions a sales team asks about its CRM."""

from datetime import date, timedelta

from . import soql
from .client import SalesforceClient

MAX_ROWS = 200

ACCOUNT_FIELDS = "Id, Name, Industry, Type, Website, Owner.Name, LastActivityDate"
CONTACT_FIELDS = "Id, Name, Title, Email, Phone, Account.Name"
OPPORTUNITY_FIELDS = (
    "Id, Name, StageName, Amount, CloseDate, NextStep, LastActivityDate, "
    "IsClosed, Account.Name, Owner.Name"
)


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


def list_contacts(client: SalesforceClient, account_id: str, limit: int = 50) -> list[dict]:
    where = [f"AccountId = {soql.record_id(account_id)}"]
    return _select(client, CONTACT_FIELDS, "Contact", where, "Name ASC", limit)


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
    """Drop API metadata and turn {"Owner": {"Name": "Ana"}} into {"Owner": "Ana"}."""
    flat = {}
    for key, value in record.items():
        if key == "attributes":
            continue
        flat[key] = value.get("Name") if isinstance(value, dict) else value
    return flat
