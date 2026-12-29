from datetime import date, datetime

import pytest

from evals.sample_org import SampleOrg
from salesforce_fde import crm

ACCOUNT_ID = "001000000000001AAA"


class RecordingClient:
    def __init__(self, records=()):
        self.records = records
        self.queries = []

    def query(self, soql):
        self.queries.append(soql)
        yield from self.records


def test_records_come_back_flat():
    client = RecordingClient(
        [{"attributes": {"type": "Contact"}, "Id": "1", "Account": {"Name": "Acme"}}]
    )
    assert crm.list_contacts(client, ACCOUNT_ID) == [{"Id": "1", "Account": "Acme"}]


def test_missing_relationship_stays_empty():
    client = RecordingClient([{"Id": "1", "Account": None}])
    assert crm.list_contacts(client, ACCOUNT_ID) == [{"Id": "1", "Account": None}]


def test_only_open_deals_by_default():
    client = RecordingClient()
    crm.list_opportunities(client)
    crm.list_opportunities(client, include_closed=True)
    assert "WHERE IsClosed = false" in client.queries[0]
    assert "WHERE" not in client.queries[1]


def test_filters_are_combined():
    client = RecordingClient()
    crm.list_opportunities(
        client,
        account_id=ACCOUNT_ID,
        stage="Negotiation/Review",
        closing_before=date(2027, 1, 31),
        idle_days=14,
        limit=5,
        today=date(2026, 12, 28),
    )
    assert client.queries[0].endswith(
        "WHERE IsClosed = false AND AccountId = '001000000000001AAA' "
        "AND StageName = 'Negotiation/Review' AND CloseDate < 2027-01-31 "
        "AND (LastActivityDate < 2026-12-14 OR LastActivityDate = null) "
        "ORDER BY CloseDate ASC LIMIT 5"
    )


@pytest.mark.parametrize("limit", [0, crm.MAX_ROWS + 1])
def test_limit_is_bounded(limit):
    client = RecordingClient()
    with pytest.raises(ValueError, match="limit"):
        crm.search_accounts(client, "acme", limit=limit)
    assert client.queries == []


def test_empty_search_is_rejected():
    with pytest.raises(ValueError, match="empty"):
        crm.search_accounts(RecordingClient(), "  ")


def test_a_meeting_time_needs_its_zone():
    with pytest.raises(ValueError, match="time zone"):
        crm.list_meetings(None, datetime(2026, 12, 29), datetime(2026, 12, 30))


def test_an_unknown_account_is_an_error():
    with pytest.raises(ValueError, match="No account"):
        crm.get_account(SampleOrg(), "001000000000099AAA")
