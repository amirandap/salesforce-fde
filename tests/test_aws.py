import json

import pytest
from botocore.exceptions import ClientError, NoCredentialsError

from salesforce_fde.aws import with_secret
from salesforce_fde.config import ConfigError, Settings

ENV = {"SF_DOMAIN": "https://acme.my.salesforce.com", "SF_SECRET_ARN": "arn:secret"}


class Secrets:
    def __init__(self, answer):
        self.answer = answer

    def get_secret_value(self, SecretId):
        assert SecretId == "arn:secret"
        if isinstance(self.answer, Exception):
            raise self.answer
        return {"SecretString": self.answer}


def test_credentials_come_from_the_secret():
    secret = json.dumps({"client_id": "id", "client_secret": "hunter2"})
    settings = Settings.from_env(with_secret(ENV, Secrets(secret)))
    assert (settings.client_id, settings.client_secret) == ("id", "hunter2")


def test_without_a_secret_the_environment_is_enough():
    assert with_secret({"SF_CLIENT_ID": "id"}) == {"SF_CLIENT_ID": "id"}


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (ClientError({"Error": {"Code": "AccessDeniedException"}}, "Get"), "AccessDenied"),
        (NoCredentialsError(), "NoCredentialsError"),
        ('{"client_id": "id"}', "client_secret"),
        ("hunter2", "must hold JSON"),
        ('["hunter2"]', "must hold JSON"),
    ],
)
def test_a_bad_secret_is_reported_without_showing_it(answer, message):
    with pytest.raises(ConfigError, match=message) as caught:
        with_secret(ENV, Secrets(answer))
    assert "hunter2" not in str(caught.value)
    assert caught.value.__suppress_context__


def test_slack_has_its_own_secret():
    env = {**ENV, "SLACK_SECRET_ARN": "arn:secret"}
    found = with_secret(env, Secrets('{"token": "hunter2"}'), source="SLACK_SECRET_ARN")
    assert found["SLACK_TOKEN"] == "hunter2"
    assert "SF_CLIENT_ID" not in found
