"""scripts/check_fill_payload.py: what it prints, and what it must not."""
from unittest.mock import patch

import pytest

from schwab_client.auth import SchwabLoginRequired
from scripts import check_fill_payload

ACCOUNT = "123456789"


def _payload(**changes):
    return {
        "orderId": 1, "accountNumber": ACCOUNT, "status": "FILLED", "filledQuantity": 3,
        "orderActivityCollection": [{"executionLegs": [
            {"quantity": 1, "price": 10.0, "time": "2027-01-06T14:36:00+0000"},
            {"quantity": 2, "price": 13.0, "time": "2027-01-06T14:35:00+0000"},
        ]}],
        **changes,
    }


def _run(capsys, **fetch):
    with patch.object(check_fill_payload, "fetch_order", **fetch):
        code = check_fill_payload.main(["42"])
    return code, capsys.readouterr().out


def test_it_prints_what_the_bot_would_record(capsys):
    code, out = _run(capsys, return_value=_payload())
    assert code == 0
    assert "FILLED" in out
    assert "Filled shares:  3" in out
    assert "$12.0000" in out
    assert "2027-01-06 14:35:00 UTC (purchase date 2027-01-06)" in out
    assert "Trusted:        yes" in out
    assert ACCOUNT not in out


@pytest.mark.parametrize("changes, expected", [
    ({"filledQuantity": 4}, "Trusted:        no: the executions add up to 3"),
    ({"status": "WORKING"}, "still open"),
    ({"status": "PENDING_REPLACE"}, "still open"),
    ({"status": "REPLACED"}, "not identified"),
    ({"orderActivityCollection": []}, "not found"),
])
def test_it_says_what_is_wrong(capsys, changes, expected):
    code, out = _run(capsys, return_value=_payload(**changes))
    assert code == 0
    assert expected in out


@pytest.mark.parametrize("error, expected", [
    (RuntimeError(f"401 for url https://api/accounts/{ACCOUNT}/orders/42"), "RuntimeError"),
    (SchwabLoginRequired("run scripts/schwab_login.py"), "schwab_login.py"),
])
def test_a_failed_read_exits_1_without_naming_the_account(capsys, error, expected):
    code, out = _run(capsys, side_effect=error)
    assert code == 1
    assert expected in out
    assert ACCOUNT not in out


def test_a_reply_that_cannot_be_read_is_reported(capsys):
    code, out = _run(capsys, return_value=_payload(filledQuantity="lots"))
    assert code == 0
    assert "unreadable" in out and "record nothing" in out


def test_a_reply_without_a_status_is_reported(capsys):
    code, out = _run(capsys, return_value={"orderId": 1})
    assert code == 1
    assert "no status" in out
