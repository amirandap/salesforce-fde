from datetime import date

import pytest

from evals.sample_org import SampleOrg
from salesforce_fde import renewals

TODAY = date(2026, 12, 28)
RULES = renewals.Rules()


def contract(**changes):
    healthy = {
        "Id": "800000000000001AAA",
        "ContractNumber": "00000101",
        "EndDate": "2027-01-31",
        "Account": "Northwind",
        "AccountLastActivityDate": "2026-12-22",
        "Owner": "Dana Ruiz",
    }
    return {**healthy, **changes}


@pytest.mark.parametrize(
    ("last_activity", "deals", "cases", "expected"),
    [
        ("2026-12-22", 1, 0, []),
        ("2026-11-28", 1, 0, []),
        ("2026-11-27", 1, 0, ["No activity on the account for 31 days"]),
        (None, 1, 0, ["No activity on the account"]),
        ("2026-12-22", 0, 0, ["No open deal on the account"]),
        ("2026-12-22", 1, 1, ["1 open case with high priority"]),
        ("2026-12-22", 1, 2, ["2 open cases with high priority"]),
    ],
)
def test_each_rule_and_its_edge(last_activity, deals, cases, expected):
    record = contract(AccountLastActivityDate=last_activity)
    assert renewals.check(record, deals, cases, RULES, TODAY) == expected


def test_reads_every_contract_and_asks_once_per_table():
    org = SampleOrg()
    renewals.review(org, today=TODAY)
    assert [query.split(" FROM ")[1].split()[0] for query in org.queries] == [
        "Contract",
        "Opportunity",
        "Case",
    ]
    assert not any("LIMIT" in query for query in org.queries)


def test_asks_nothing_else_when_no_contract_ends():
    org = SampleOrg()
    report = renewals.review(org, renewals.Rules(days_ahead=1), today=TODAY)
    assert (report["ending"], len(org.queries)) == (0, 1)
    assert renewals.summary(report, 1).endswith("no contract ends by tomorrow.")


def report(*contracts, ending=20):
    flagged = [{**c, "Problems": ["No open deal on the account"]} for c in contracts]
    found = {"ending": ending, "at_risk": len(flagged), "contracts": flagged}
    return {"date": "2026-12-28", **found}


@pytest.mark.parametrize(
    ("end", "words"),
    [("2026-12-28", "ends today"), ("2026-12-29", "ends tomorrow"), ("2026-12-30", "in 2 days")],
)
def test_the_summary_says_how_long_is_left(end, words):
    assert words in renewals.summary(report(contract(EndDate=end)), 90)


def test_the_summary_says_how_many_it_left_out():
    text = renewals.summary(report(*[contract() for _ in range(12)]), 90)
    assert text.startswith("Renewals on 2026-12-28: 12 of 20 that end in the next 90 days are at")
    assert text.endswith("And 2 more.")


def test_the_summary_when_all_is_well():
    text = renewals.summary(report(ending=4), 90)
    assert text == "Renewals on 2026-12-28: 4 end in the next 90 days, none at risk."


@pytest.mark.parametrize("rules", [{"days_ahead": 0}, {"idle_days": 0}])
def test_bad_rules_are_rejected(rules):
    with pytest.raises(ValueError, match="1 or more"):
        renewals.Rules(**rules)
