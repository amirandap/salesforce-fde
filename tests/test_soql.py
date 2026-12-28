import pytest

from salesforce_fde import soql


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Acme", "'Acme'"),
        ("O'Neil", r"'O\'Neil'"),
        ("x' OR Name != '", r"'x\' OR Name != \''"),
        ("back\\slash", r"'back\\slash'"),
        ("two\nlines", r"'two\nlines'"),
    ],
)
def test_text_is_escaped(value, expected):
    assert soql.text(value) == expected


def test_like_wildcards_from_the_caller_are_literal():
    assert soql.contains("100%_a") == r"'%100\%\_a%'"


@pytest.mark.parametrize("value", ["001000000000001", "001000000000001AAA"])
def test_accepts_15_and_18_character_ids(value):
    assert soql.record_id(value) == f"'{value}'"


@pytest.mark.parametrize("value", ["", "001", "001000000000001' OR Id != '", "001000000000001\n"])
def test_rejects_anything_that_is_not_an_id(value):
    with pytest.raises(ValueError, match="record id"):
        soql.record_id(value)
