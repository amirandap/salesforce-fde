import json

import pytest

from salesforce_fde import settings_page
from salesforce_fde.aws import operating_settings
from salesforce_fde.operating import Conflict, InvalidSettings, Operating, parse

ON = {
    "approvals_enabled": True,
    "approvals_channel": "C0APPROVE1",
    "approvers": ["U0APPROVER"],
    "idle_days": 21,
}


def test_everything_starts_off(aws):
    settings = operating_settings().current()
    assert settings == Operating()
    assert not (settings.summary_enabled or settings.briefs_enabled or settings.approvals_enabled)


def test_every_save_is_a_new_version(aws):
    table = operating_settings()
    assert table.save(ON, 0, "ana@example.com") == 1
    assert table.save({**ON, "idle_days": 7}, 1, "luis@example.com") == 2
    assert table.current().idle_days == 7
    assert table.current().rules.idle_days == 7
    assert [(v["version"], v["saved_by"], v["values"]["idle_days"]) for v in table.history()] == [
        (2, "luis@example.com", 7),
        (1, "ana@example.com", 21),
    ]


@pytest.mark.parametrize("based_on", [0, 5])
def test_nobody_overwrites_what_they_did_not_see(aws, based_on):
    table = operating_settings()
    table.save(ON, 0, "ana@example.com")
    with pytest.raises(Conflict):
        table.save(ON, based_on, "luis@example.com")
    assert len(table.history()) == 1


@pytest.mark.parametrize(
    ("values", "field"),
    [
        ({"summary_channel": "#sales"}, "summary_channel"),
        ({"summary_enabled": True}, "summary_channel"),
        ({"approvals_enabled": True, "approvals_channel": "C0APPROVE1"}, "approvers"),
        ({"approvers": ["C0APPROVE1"]}, "approvers"),
        ({"renewals_enabled": True}, "renewals_channel"),
        ({"renewals_days_ahead": 6}, "renewals_days_ahead"),
        ({"timezone": "Mars/Base"}, "timezone"),
        ({"call_notes_enabled": True}, "call_notes_enabled"),
        (
            {
                "approvals_enabled": True,
                "approvals_channel": "C0APPROVE1",
                "approvers": ["U0APPROVER"],
                "emails_enabled": True,
            },
            "emails_channel",
        ),
        ({"emails_enabled": True, "emails_channel": "C0EMAILS01"}, "emails_enabled"),
        ({"mail_routes": ["sales@acme.example = accounting"]}, "mail_routes"),
        ({"mail_routes": ["a@x.example = person", "A@x.example=call_to_crm"]}, "mail_routes"),
        ({"mail_domains": ["@shop.example"]}, "mail_domains"),
        ({"mail_domains": ["shop"]}, "mail_domains"),
        ({"mail_own": ["acme.example"]}, "mail_own"),
        ({"emails_activities_enabled": True}, "emails_activities_enabled"),
        ({"summary_hour": 24}, "summary_hour"),
        ({"idle_days": None}, "idle_days"),
        ({"color": "red"}, "color"),
    ],
)
def test_a_bad_value_names_its_field(values, field):
    with pytest.raises(InvalidSettings) as caught:
        parse(values)
    assert list(caught.value.fields) == [field]


@pytest.fixture
def page(aws, monkeypatch):
    monkeypatch.setenv("SIGN_IN_URL", "https://login.example.com")
    monkeypatch.setenv("CLIENT_ID", "settings-page")

    def request(method, path, body=None, groups="[sales admins]"):
        claims = {"sub": "ana", "cognito:groups": groups}
        event = {
            "rawPath": path,
            "requestContext": {
                "http": {"method": method},
                "authorizer": {"jwt": {"claims": claims}},
            },
            "body": json.dumps(body) if body is not None else None,
        }
        response = settings_page.handler(event, None)
        if response["headers"]["content-type"] == "application/json":
            return response["statusCode"], json.loads(response["body"])
        return response["statusCode"], response

    return request


def test_an_admin_reads_and_saves(page):
    status, body = page("GET", "/api/settings")
    assert (status, body["version"], body["history"]) == (200, 0, [])
    status, body = page("PUT", "/api/settings", {"version": 0, "values": ON})
    assert (status, body["version"], body["values"]["approvers"]) == (200, 1, ["U0APPROVER"])
    assert body["history"][0]["saved_by"] == "ana"
    assert page("PUT", "/api/settings", {"version": 0, "values": ON})[0] == 409


@pytest.mark.parametrize("groups", ["", "[sales]", "[not-admins]"])
def test_others_see_nothing_and_change_nothing(page, groups):
    assert page("GET", "/api/settings", groups=groups)[0] == 403
    request = {"version": 0, "values": ON}
    assert page("PUT", "/api/settings", request, groups=groups)[0] == 403
    assert page("GET", "/api/settings")[1]["version"] == 0


def test_mistakes_come_back_by_field(page):
    status, body = page(
        "PUT", "/api/settings", {"version": 0, "values": {**ON, "approvers": ["ana"]}}
    )
    assert (status, list(body["fields"])) == (422, ["approvers"])
    assert page("PUT", "/api/settings", ["x"])[0] == 400


@pytest.mark.parametrize("name", ["", "/app.js", "/app.css"])
def test_serves_its_own_files_and_no_others(page, name):
    status, response = page("GET", f"/settings{name}")
    assert status == 200
    policy = response["headers"]["content-security-policy"]
    assert "default-src 'self'" in policy and "unsafe" not in policy
    assert page("GET", "/settings/../config.py")[0] == 404
