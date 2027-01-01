import boto3
import pytest
from moto import mock_aws


@pytest.fixture
def aws(monkeypatch):
    """An AWS account in memory, with the tables the project uses."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("SETTINGS_TABLE", "settings")
    monkeypatch.setenv("PROPOSALS_TABLE", "proposals")
    monkeypatch.setenv("DELIVERIES_TABLE", "deliveries")
    monkeypatch.setenv("PROSPECTS_TABLE", "prospects")
    monkeypatch.setenv("CALLS_TABLE", "calls")
    with mock_aws():
        database = boto3.resource("dynamodb")
        _table(database, "settings", scope="S", version="N")
        _table(database, "proposals", id="S")
        _table(database, "deliveries", id="S")
        _table(database, "prospects", id="S")
        _table(database, "calls", id="S")
        yield


def _table(database, name, **keys):
    kinds = zip(keys, ("HASH", "RANGE"), strict=False)
    database.create_table(
        TableName=name,
        KeySchema=[{"AttributeName": key, "KeyType": kind} for key, kind in kinds],
        AttributeDefinitions=[
            {"AttributeName": key, "AttributeType": kind} for key, kind in keys.items()
        ],
        BillingMode="PAY_PER_REQUEST",
    )
