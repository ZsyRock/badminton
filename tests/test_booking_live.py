from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from booking_email import ConfirmedBooking
from booking_live import (
    AccountVerification,
    LiveBookingSnapshot,
    UNAVAILABLE,
    VERIFIED,
    detect_booking_date_opt_outs,
    load_snapshot,
    parse_live_booking,
    prune_retired_accounts,
    reconcile_bookings,
    save_snapshot,
)
from booking_optouts import BookingDateOptOut
from booking_retired import RetiredAccount


def test_parse_live_badminton_booking_from_my_bookings_text():
    booking = parse_live_booking(
        account_label="账号A",
        recipient="owner@soton.ac.uk",
        activity_name=" Badminton ",
        date_text=" Saturday 7th November 2026 20:00 ",
        location_text="Southampton Sport - Jubilee Court 4",
    )

    assert booking == ConfirmedBooking(
        date(2026, 11, 7),
        "账号A",
        "20:00",
        4,
        "owner@soton.ac.uk",
        "live",
    )


def test_live_snapshot_replaces_verified_logs_and_keeps_unavailable_fallback():
    today = date(2026, 11, 7)
    recorded = (
        ConfirmedBooking(today, "账号A", "18:00", 1, "new-a@soton.ac.uk"),
        ConfirmedBooking(today, "账号B", "18:00", 2, "owner-b@soton.ac.uk"),
    )
    checked_at = datetime(2026, 11, 7, 9, 50, tzinfo=ZoneInfo("Europe/London"))
    live_a = ConfirmedBooking(
        today,
        "账号A",
        "20:00",
        4,
        "new-a@soton.ac.uk",
        "live",
    )
    snapshot = LiveBookingSnapshot(
        today,
        checked_at,
        "Europe/London",
        (
            AccountVerification(
                "账号A",
                "new-a@soton.ac.uk",
                VERIFIED,
                checked_at,
                (live_a,),
            ),
            AccountVerification(
                "账号B",
                None,
                UNAVAILABLE,
                checked_at,
                (),
                "credentials unavailable",
            ),
        ),
    )

    reconciled = reconcile_bookings(recorded, snapshot, today)

    assert live_a in reconciled.bookings
    assert recorded[0] not in reconciled.bookings
    assert recorded[1] in reconciled.bookings
    assert reconciled.unverified_accounts == ("账号B",)


def test_replacement_account_cannot_remove_booking_owned_by_previous_account():
    today = date(2026, 11, 7)
    checked_at = datetime(2026, 11, 7, 9, 50, tzinfo=ZoneInfo("Europe/London"))
    previous_owner_booking = ConfirmedBooking(
        today,
        "账号A",
        "17:00",
        1,
        "previous-owner@soton.ac.uk",
    )
    current_owner_booking = ConfirmedBooking(
        today,
        "账号A",
        "18:00",
        2,
        "current-owner@soton.ac.uk",
        "live",
    )
    snapshot = LiveBookingSnapshot(
        today,
        checked_at,
        "Europe/London",
        (
            AccountVerification(
                "账号A",
                "current-owner@soton.ac.uk",
                VERIFIED,
                checked_at,
                (current_owner_booking,),
            ),
        ),
    )

    reconciled = reconcile_bookings((previous_owner_booking,), snapshot, today)

    assert previous_owner_booking in reconciled.bookings
    assert current_owner_booking in reconciled.bookings
    assert reconciled.unverified_accounts == ("账号A",)


def test_two_generations_of_same_account_slot_are_reconciled_by_owner():
    today = date(2026, 11, 7)
    checked_at = datetime(2026, 11, 7, 13, 55, tzinfo=ZoneInfo("Europe/London"))
    old_record = ConfirmedBooking(
        today,
        "账号A",
        "17:00",
        1,
        "old-owner@soton.ac.uk",
    )
    current_record = ConfirmedBooking(
        today,
        "账号A",
        "18:00",
        1,
        "current-owner@soton.ac.uk",
    )
    current_live = ConfirmedBooking(
        today,
        "账号A",
        "19:00",
        2,
        "current-owner@soton.ac.uk",
        "live",
    )
    snapshot = LiveBookingSnapshot(
        today,
        checked_at,
        "Europe/London",
        (
            AccountVerification(
                "账号A",
                "old-owner@soton.ac.uk",
                VERIFIED,
                checked_at,
                (),
            ),
            AccountVerification(
                "账号A",
                "current-owner@soton.ac.uk",
                VERIFIED,
                checked_at,
                (current_live,),
            ),
        ),
    )

    reconciled = reconcile_bookings(
        (old_record, current_record),
        snapshot,
        today,
    )

    assert reconciled.bookings == (current_live,)
    assert reconciled.unverified_accounts == ()


def test_verified_empty_my_bookings_removes_cancelled_recorded_slot():
    today = date(2026, 11, 7)
    checked_at = datetime(2026, 11, 7, 9, 50, tzinfo=ZoneInfo("Europe/London"))
    snapshot = LiveBookingSnapshot(
        today,
        checked_at,
        "Europe/London",
        (
            AccountVerification(
                "账号A",
                "owner@soton.ac.uk",
                VERIFIED,
                checked_at,
                (),
            ),
        ),
    )

    reconciled = reconcile_bookings(
        (ConfirmedBooking(today, "账号A", "18:00", 1),),
        snapshot,
        today,
    )

    assert reconciled.bookings == ()
    assert reconciled.unverified_accounts == ()


def test_owner_date_opt_out_removes_stale_log_when_snapshot_is_from_yesterday():
    today = date(2026, 11, 9)
    target_date = date(2026, 11, 16)
    checked_at = datetime(2026, 11, 8, 23, 55, tzinfo=ZoneInfo("Europe/London"))
    stale_booking = ConfirmedBooking(
        target_date,
        "账号B",
        "15:00",
        3,
        "owner@soton.ac.uk",
    )
    snapshot = LiveBookingSnapshot(
        checked_at.date(),
        checked_at,
        "Europe/London",
        (),
    )
    opt_out = BookingDateOptOut(
        "owner@soton.ac.uk",
        target_date,
        checked_at,
    )

    reconciled = reconcile_bookings(
        (stale_booking,),
        snapshot,
        today,
        (opt_out,),
    )

    assert reconciled.bookings == ()


def test_verified_disappearing_recorded_date_creates_owner_opt_out():
    timezone = ZoneInfo("Europe/London")
    checked_at = datetime(2026, 11, 8, 15, 55, tzinfo=timezone)
    target_date = date(2026, 11, 16)
    recorded = ConfirmedBooking(
        target_date,
        "账号B",
        "15:00",
        3,
        "owner@soton.ac.uk",
    )
    update = LiveBookingSnapshot(
        checked_at.date(),
        checked_at,
        "Europe/London",
        (
            AccountVerification(
                "账号B",
                "owner@soton.ac.uk",
                VERIFIED,
                checked_at,
                (),
            ),
        ),
    )

    opt_outs, detected = detect_booking_date_opt_outs(
        None,
        update,
        (recorded,),
        (),
    )

    expected = BookingDateOptOut(
        "owner@soton.ac.uk",
        target_date,
        checked_at,
    )
    assert opt_outs == (expected,)
    assert detected == (expected,)


def test_changed_time_on_same_date_does_not_create_owner_opt_out():
    timezone = ZoneInfo("Europe/London")
    checked_at = datetime(2026, 11, 8, 15, 55, tzinfo=timezone)
    target_date = date(2026, 11, 16)
    recorded = ConfirmedBooking(
        target_date,
        "账号A",
        "18:00",
        1,
        "owner@soton.ac.uk",
    )
    live = ConfirmedBooking(
        target_date,
        "账号A",
        "16:00",
        2,
        "owner@soton.ac.uk",
        "live",
    )
    update = LiveBookingSnapshot(
        checked_at.date(),
        checked_at,
        "Europe/London",
        (
            AccountVerification(
                "账号A",
                "owner@soton.ac.uk",
                VERIFIED,
                checked_at,
                (live,),
            ),
        ),
    )

    assert detect_booking_date_opt_outs(None, update, (recorded,), ()) == ((), ())


def test_unavailable_live_check_never_creates_owner_opt_out():
    timezone = ZoneInfo("Europe/London")
    checked_at = datetime(2026, 11, 8, 15, 55, tzinfo=timezone)
    target_date = date(2026, 11, 16)
    recorded = ConfirmedBooking(
        target_date,
        "账号A",
        "18:00",
        1,
        "owner@soton.ac.uk",
    )
    update = LiveBookingSnapshot(
        checked_at.date(),
        checked_at,
        "Europe/London",
        (
            AccountVerification(
                "账号A",
                "owner@soton.ac.uk",
                UNAVAILABLE,
                checked_at,
                (),
                "site unavailable",
            ),
        ),
    )

    assert detect_booking_date_opt_outs(None, update, (recorded,), ()) == ((), ())


def test_live_snapshot_round_trip_keeps_owner_and_source(tmp_path):
    today = date(2026, 11, 7)
    checked_at = datetime(2026, 11, 7, 9, 50, tzinfo=ZoneInfo("Europe/London"))
    booking = ConfirmedBooking(
        today,
        "账号A",
        "20:00",
        4,
        "owner@soton.ac.uk",
        "live",
    )
    snapshot = LiveBookingSnapshot(
        today,
        checked_at,
        "Europe/London",
        (
            AccountVerification(
                "账号A",
                "owner@soton.ac.uk",
                VERIFIED,
                checked_at,
                (booking,),
            ),
        ),
    )
    path = tmp_path / "live_booking_state.json"

    save_snapshot(snapshot, path)

    assert load_snapshot(path) == snapshot
    assert path.stat().st_mode & 0o777 == 0o600


def test_retired_account_is_kept_for_at_least_seven_days():
    timezone = ZoneInfo("Europe/London")
    retired_at = datetime(2026, 11, 1, 13, 0, tzinfo=timezone)
    now = retired_at + timedelta(days=6, hours=23)
    account = RetiredAccount(
        "账号B",
        "owner@example.com",
        "password",
        retired_at,
        retired_at + timedelta(days=7),
    )
    snapshot = LiveBookingSnapshot(
        now.date(),
        now,
        "Europe/London",
        (
            AccountVerification(
                "账号B",
                "owner@example.com",
                VERIFIED,
                now,
                (),
            ),
        ),
    )

    assert prune_retired_accounts((account,), snapshot, now) == (account,)


def test_retired_account_is_kept_until_last_slot_has_ended():
    timezone = ZoneInfo("Europe/London")
    retired_at = datetime(2026, 11, 1, 13, 0, tzinfo=timezone)
    now = retired_at + timedelta(days=8)
    account = RetiredAccount(
        "账号C",
        "owner@example.com",
        "password",
        retired_at,
        retired_at + timedelta(days=7),
    )
    future_booking = ConfirmedBooking(
        now.date(),
        "账号C",
        "18:00",
        2,
        "owner@example.com",
        "live",
    )
    snapshot = LiveBookingSnapshot(
        now.date(),
        now,
        "Europe/London",
        (
            AccountVerification(
                "账号C",
                "owner@example.com",
                VERIFIED,
                now,
                (future_booking,),
            ),
        ),
    )

    assert prune_retired_accounts((account,), snapshot, now) == (account,)


def test_retired_account_is_removed_after_seven_days_with_no_slots():
    timezone = ZoneInfo("Europe/London")
    retired_at = datetime(2026, 11, 1, 13, 0, tzinfo=timezone)
    now = retired_at + timedelta(days=8)
    account = RetiredAccount(
        "账号B",
        "owner@example.com",
        "password",
        retired_at,
        retired_at + timedelta(days=7),
    )
    snapshot = LiveBookingSnapshot(
        now.date(),
        now,
        "Europe/London",
        (
            AccountVerification(
                "账号B",
                "owner@example.com",
                VERIFIED,
                now,
                (),
            ),
        ),
    )

    assert prune_retired_accounts((account,), snapshot, now) == ()


def test_retired_account_is_not_removed_when_live_check_fails():
    timezone = ZoneInfo("Europe/London")
    retired_at = datetime(2026, 11, 1, 13, 0, tzinfo=timezone)
    now = retired_at + timedelta(days=8)
    account = RetiredAccount(
        "账号B",
        "owner@example.com",
        "password",
        retired_at,
        retired_at + timedelta(days=7),
    )
    snapshot = LiveBookingSnapshot(
        now.date(),
        now,
        "Europe/London",
        (
            AccountVerification(
                "账号B",
                "owner@example.com",
                UNAVAILABLE,
                now,
                (),
            ),
        ),
    )

    assert prune_retired_accounts((account,), snapshot, now) == (account,)
