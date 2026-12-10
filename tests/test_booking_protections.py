import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone

import pytest

import book_badminton
from book_badminton import BookingAccountConfig


def make_account(password="secret-1"):
    return book_badminton.build_account_config(
        key="account_a",
        label="账号A",
        username="Owner@soton.ac.uk",
        password=password,
        search_window_times=("15:00",),
        court_priority=(1, 2, 3, 4),
        primary_time="15:00",
        booking_weekdays=(0, 1, 2, 3, 4, 5, 6),
        time_priority=("15:00",),
        weekday_time_priorities={},
    )


def test_lease_error_count_matches_translated_message_without_raw_key():
    body = "Book Now\nUnable to add booking to basket. This resource may no longer be available"
    assert book_badminton.lease_creation_error_count(body) == 1
    both = body + "\nACTIVITY-CALENDAR.ERRORS.CREATE-LEASE"
    assert book_badminton.lease_creation_error_count(both) == 1
    duplicate = "Unable to add booking to basket. You may already be booked onto this activity"
    assert book_badminton.lease_creation_error_count(duplicate) == 0


def test_overbooking_error_count_matches_translated_message_without_raw_key():
    body = (
        "It looks like this space may no longer be available, please go back and "
        "select a different time."
    )
    assert book_badminton.overbooking_error_count(body) == 1
    assert book_badminton.overbooking_error_count("Booking Confirmed!") == 0


def write_live_state(path, accounts):
    path.write_text(json.dumps({"version": 1, "accounts": accounts}), encoding="utf-8")


def test_live_verified_bookings_for_target_reads_only_verified_matching_dates(tmp_path):
    state = tmp_path / "live.json"
    write_live_state(
        state,
        [
            {
                "account_label": "账号A",
                "status": "verified",
                "bookings": [
                    {"account_label": "账号A", "booking_date": "2026-12-17",
                     "court_number": 1, "recipient": "owner@soton.ac.uk",
                     "start_time": "15:00"},
                    {"account_label": "账号A", "booking_date": "2026-12-18",
                     "court_number": 2, "recipient": "owner@soton.ac.uk",
                     "start_time": "15:00"},
                ],
            },
            {
                "account_label": "账号B",
                "status": "unavailable",
                "bookings": [
                    {"account_label": "账号B", "booking_date": "2026-12-17",
                     "court_number": 3, "recipient": "b@soton.ac.uk",
                     "start_time": "17:00"},
                ],
            },
        ],
    )

    bookings = book_badminton.live_verified_bookings_for_target(
        date(2026, 12, 17), state_path=state
    )

    assert [(b.account_label, b.court_number, b.source) for b in bookings] == [
        ("账号A", 1, "live")
    ]
    assert book_badminton.live_verified_bookings_for_target(
        date(2026, 12, 20), state_path=state
    ) == ()


def test_live_verified_bookings_tolerates_missing_or_corrupt_state(tmp_path):
    assert book_badminton.live_verified_bookings_for_target(
        date(2026, 12, 17), state_path=tmp_path / "missing.json"
    ) == ()
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert book_badminton.live_verified_bookings_for_target(
        date(2026, 12, 17), state_path=corrupt
    ) == ()


def test_live_booking_blocks_a_second_slot_for_the_same_owner_and_date(tmp_path):
    state = tmp_path / "live.json"
    write_live_state(
        state,
        [{
            "account_label": "账号A",
            "status": "verified",
            "bookings": [{"account_label": "账号A", "booking_date": "2026-12-17",
                          "court_number": 1, "recipient": "owner@soton.ac.uk",
                          "start_time": "15:00"}],
        }],
    )
    account = make_account()
    live = book_badminton.live_verified_bookings_for_target(
        date(2026, 12, 17), state_path=state
    )
    assert book_badminton.select_retry_accounts((account,), live) == ()


def test_login_rejection_blocks_same_credentials_until_expiry_or_password_change(tmp_path):
    state = tmp_path / "rejections.json"
    account = make_account()
    rejected_at = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

    assert book_badminton.login_rejection_blocked_until(account, path=state) is None
    book_badminton.record_login_rejection(account, path=state, now=rejected_at)

    blocked = book_badminton.login_rejection_blocked_until(
        account, path=state, now=rejected_at + timedelta(hours=1)
    )
    assert blocked == rejected_at + timedelta(hours=book_badminton.LOGIN_REJECTION_BLOCK_HOURS)
    assert book_badminton.login_rejection_blocked_until(
        account, path=state, now=rejected_at + timedelta(hours=25)
    ) is None
    assert book_badminton.login_rejection_blocked_until(
        make_account(password="secret-2"), path=state, now=rejected_at
    ) is None

    stored = state.read_text(encoding="utf-8")
    assert "secret-1" not in stored and "owner@soton.ac.uk" not in stored.lower()

    book_badminton.clear_login_rejection(account, path=state)
    assert book_badminton.login_rejection_blocked_until(
        account, path=state, now=rejected_at
    ) is None


class NeverVisitedPage:
    def __init__(self):
        self.goto_calls = []

    async def goto(self, url, **_kwargs):
        self.goto_calls.append(url)


def test_login_does_not_contact_site_while_credentials_are_blocked():
    account = make_account()
    book_badminton.record_login_rejection(account)
    config = book_badminton.AppConfig(
        booking_url="https://example.test/account",
        timezone_name="Europe/London",
        headless=True,
        dry_run=True,
        debug_pause_seconds=0,
        target_date_override=None,
        accounts=(account,),
        fallback_times=(),
    )
    page = NeverVisitedPage()

    with pytest.raises(book_badminton.AuthenticationError):
        asyncio.run(
            book_badminton.login(page, config, account, logging.getLogger("test"))
        )
    assert page.goto_calls == []


def test_authentication_failure_patterns_cover_new_login_page_messages():
    texts = (
        "Log in to continue Invalid email or password! Email Password",
        "Your account is locked. Please contact your club for more details.",
    )
    for text in texts:
        normalized = book_badminton.normalize_visible_text(text)
        assert any(
            pattern in normalized
            for pattern in book_badminton.AUTHENTICATION_FAILURE_PATTERNS
        )


def test_available_spaces_pattern_accepts_redesigned_24_hour_label():
    pattern = book_badminton.build_available_spaces_button_pattern(date(2026, 12, 16))
    assert pattern.search(
        "Badminton starts on Wed , 16th December, at 15:00:\nSee available spaces"
    )
    assert pattern.search(
        "Badminton starts on Wed, 16th December, at 3:00 PM: See available spaces"
    )
    assert not pattern.search(
        "Badminton starts on Thu , 17th December, at 07:00:\nSee available spaces"
    )


def test_slot_button_pattern_matches_redesigned_24_hour_label():
    pattern = book_badminton.build_slot_button_pattern(book_badminton.SlotPreference("15:00", 2))
    assert pattern.search("Book now: for Jubilee Court 2 at  15:00 Thursday, December 17, 2026")
    assert pattern.search("Book now: for Jubilee Court 2 at 3:00 PM Thursday, December 17, 2026")
    assert not pattern.search("Book now: for Jubilee Court 2 at  16:00 Thursday, December 17, 2026")
    assert not pattern.search("Book now: for Jubilee Court 1 at  15:00 Thursday, December 17, 2026")
    seven = book_badminton.build_slot_button_pattern(book_badminton.SlotPreference("07:00", 1))
    assert not seven.search("Book now: for Jubilee Court 1 at  17:00 Thursday, December 17, 2026")


class BasketStubLocator:
    def __init__(self, count=0, text=""):
        self._count = count
        self._text = text

    async def count(self):
        return self._count

    async def inner_text(self, **_kwargs):
        return self._text


class BasketStubPage:
    def __init__(self, items, body):
        self.items = items
        self.body = body

    def locator(self, selector):
        if selector == ".basket-item":
            return BasketStubLocator(count=self.items)
        if selector == "body":
            return BasketStubLocator(text=self.body)
        raise AssertionError(selector)

    async def wait_for_timeout(self, _ms):
        return None


def test_empty_basket_requires_the_sites_empty_message():
    empty = BasketStubPage(0, "Your Basket\nThere are no items in the basket\nBook More")
    assert asyncio.run(book_badminton.wait_for_confirmed_empty_basket(empty)) is True

    with_item = BasketStubPage(1, "Your Basket\nBadminton")
    assert asyncio.run(book_badminton.wait_for_confirmed_empty_basket(with_item)) is False

    still_rendering = BasketStubPage(0, "Your Basket\nLoading")
    with pytest.raises(book_badminton.BasketRecoveryError):
        asyncio.run(
            book_badminton.wait_for_confirmed_empty_basket(still_rendering, timeout_ms=10)
        )
