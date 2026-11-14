from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from booking_optouts import (
    BookingDateOptOut,
    account_has_booking_date_opt_out,
    load_booking_date_opt_outs,
    save_booking_date_opt_outs,
)


def test_booking_date_opt_out_state_round_trip_is_private(tmp_path):
    path = tmp_path / "opt-outs.json"
    detected_at = datetime(
        2026,
        11,
        8,
        15,
        55,
        tzinfo=ZoneInfo("Europe/London"),
    )
    opt_out = BookingDateOptOut(
        "Owner@Soton.ac.uk",
        date(2026, 11, 16),
        detected_at,
    )

    save_booking_date_opt_outs((opt_out,), path)

    assert load_booking_date_opt_outs(path) == (opt_out,)
    assert path.stat().st_mode & 0o777 == 0o600
    assert account_has_booking_date_opt_out(
        "owner@soton.ac.uk",
        date(2026, 11, 16),
        load_booking_date_opt_outs(path),
    )
    assert not account_has_booking_date_opt_out(
        "owner@soton.ac.uk",
        date(2026, 11, 17),
        load_booking_date_opt_outs(path),
    )


def test_corrupt_booking_date_opt_out_state_fails_closed(tmp_path):
    path = tmp_path / "opt-outs.json"
    path.write_text("not-json", encoding="utf-8")

    with pytest.raises(ValueError, match="Could not read booking-date opt-out"):
        load_booking_date_opt_outs(path)
