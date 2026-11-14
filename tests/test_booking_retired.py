from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from booking_retired import (
    MINIMUM_RETENTION,
    RetiredAccount,
    load_retired_accounts,
    retain_account,
    save_retired_accounts,
)


def test_retired_account_round_trip_is_private(tmp_path):
    path = tmp_path / "retired.json"
    retired_at = datetime(2026, 11, 7, 13, 0, tzinfo=ZoneInfo("Europe/London"))

    retained = retain_account(
        "账号B",
        "owner@example.com",
        "password",
        retired_at,
        path=path,
    )

    assert load_retired_accounts(path) == (retained,)
    assert retained.retain_until == retired_at + MINIMUM_RETENTION
    assert path.stat().st_mode & 0o777 == 0o600


def test_retaining_same_owner_again_restarts_seven_day_period(tmp_path):
    path = tmp_path / "retired.json"
    first = datetime(2026, 11, 1, 12, 0, tzinfo=ZoneInfo("Europe/London"))
    second = first + timedelta(days=2)
    retain_account("账号C", "owner@example.com", "old", first, path=path)

    replacement = retain_account(
        "账号C",
        "owner@example.com",
        "new",
        second,
        path=path,
    )

    assert load_retired_accounts(path) == (replacement,)


def test_corrupt_retired_account_file_fails_closed(tmp_path):
    path = tmp_path / "retired.json"
    path.write_text("not-json", encoding="utf-8")

    with pytest.raises(ValueError, match="Could not read retired-account state"):
        load_retired_accounts(path)


def test_rejects_retention_shorter_than_seven_days(tmp_path):
    path = tmp_path / "retired.json"
    retired_at = datetime(2026, 11, 7, 13, 0, tzinfo=ZoneInfo("Europe/London"))
    account = RetiredAccount(
        "账号A",
        "owner@example.com",
        "password",
        retired_at,
        retired_at + timedelta(days=6),
    )

    with pytest.raises(ValueError, match="at least seven days"):
        save_retired_accounts((account,), path)
