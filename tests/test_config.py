import pytest

from salesforce_fde.config import ConfigError, Settings

ENV = {
    "SF_DOMAIN": "https://acme.my.salesforce.com/",
    "SF_CLIENT_ID": "id",
    "SF_CLIENT_SECRET": "s3cret",
}


def test_reads_env_and_trims_domain():
    settings = Settings.from_env(ENV)
    assert settings.domain == "https://acme.my.salesforce.com"
    assert settings.api_version == "66.0"


def test_secret_is_hidden_from_repr():
    assert "s3cret" not in repr(Settings.from_env(ENV))


def test_lists_missing_variables():
    with pytest.raises(ConfigError, match="SF_CLIENT_ID, SF_CLIENT_SECRET"):
        Settings.from_env({"SF_DOMAIN": "https://acme.my.salesforce.com"})


def test_rejects_plain_http():
    with pytest.raises(ConfigError, match="https"):
        Settings.from_env({**ENV, "SF_DOMAIN": "http://acme.my.salesforce.com"})
