from datetime import date

import pytest

import book_badminton
import booking_live
from book_badminton import SlotPreference


def test_slot_button_pattern_tolerates_spacing_and_case():
    pattern = book_badminton.build_slot_button_pattern(SlotPreference("15:00", 2))
    assert pattern.search("Book now: for Jubilee Court 2 at  15:00 Thursday")
    assert pattern.search("BOOK NOW:for  Jubilee   Court 2 at 15:00 Thursday")
    assert pattern.search("Book now: for Jubilee Court 2 at 3:00  PM Thursday")
    assert not pattern.search("Book now: for Jubilee Court 22 at 15:00 Thursday")
    assert not pattern.search("Book now: for Jubilee Court 2 at 16:00 Thursday")


def test_slot_card_pattern_tolerates_spacing():
    pattern = book_badminton.build_slot_card_pattern(SlotPreference("15:00", 1))
    assert pattern.search("Jubilee  Court 1\n15:00  -  16:00\nThu 17th Dec")
    assert not pattern.search("Jubilee Court 12\n15:00 - 16:00")


def test_available_spaces_and_legacy_final_patterns_tolerate_spacing():
    spaces = book_badminton.build_available_spaces_button_pattern(date(2026, 12, 16))
    assert spaces.search("Badminton  starts on Wed , 16th December, at 15:00:\nSee  available spaces")
    legacy = book_badminton.build_final_confirmation_pattern()
    assert legacy.search("Book  Badminton for £ 0.00 at Southampton Sport")
    assert legacy.search("book badminton for £0.00 at")


def test_flexible_spaces_escapes_regex_characters():
    import re

    assert re.fullmatch(book_badminton.flexible_spaces("3:00 PM"), "3:00   PM")
    assert re.fullmatch(book_badminton.flexible_spaces("a.b c"), "a.b c")
    assert not re.fullmatch(book_badminton.flexible_spaces("a.b c"), "axb c")


@pytest.mark.parametrize(
    "date_text, expected",
    [
        ("Wednesday 16th December 2026 15:00", (date(2026, 12, 16), "15:00")),
        ("Wed 16 Dec 2026, 15:00", (date(2026, 12, 16), "15:00")),
        ("wednesday  16th  december 2026 at 3:00 pm", (date(2026, 12, 16), "15:00")),
        ("Thu, 17th Dec 2026 9:00 AM", (date(2026, 12, 17), "09:00")),
        ("Thursday 17th Sept 2026 12:00 PM", (date(2026, 9, 17), "12:00")),
        ("Thursday 17th Smarch 2026 12:00", None),
    ],
)
def test_parse_live_booking_accepts_common_date_formats(date_text, expected):
    booking = booking_live.parse_live_booking(
        account_label="账号A",
        recipient="a@soton.ac.uk",
        activity_name="  BADMINTON ",
        date_text=date_text,
        location_text="Southampton Sport - Jubilee  Court 1",
    )
    if expected is None:
        assert booking is None
    else:
        assert (booking.booking_date, booking.start_time, booking.court_number) == (*expected, 1)


def test_my_bookings_read_problem_never_mistakes_a_broken_page_for_no_bookings():
    problem = booking_live.my_bookings_read_problem
    assert problem(reported_total=2, empty_message_shown=False, card_count=2, unreadable_badminton_cards=0) is None
    assert problem(reported_total=None, empty_message_shown=True, card_count=0, unreadable_badminton_cards=0) is None
    assert "reports 2" in problem(reported_total=2, empty_message_shown=False, card_count=0, unreadable_badminton_cards=0)
    assert "neither" in problem(reported_total=None, empty_message_shown=False, card_count=0, unreadable_badminton_cards=0)
    assert "could not be parsed" in problem(reported_total=1, empty_message_shown=False, card_count=1, unreadable_badminton_cards=1)


def test_run_time_limits_are_bounded():
    assert 0 < book_badminton.RUN_TIME_LIMIT_SECONDS <= 30 * 60
    assert 0 < booking_live.LIVE_RUN_HARD_LIMIT_SECONDS <= 30 * 60


def test_stuck_booking_run_is_cancelled_by_the_time_limit(monkeypatch):
    import argparse
    import asyncio

    cancelled = []

    async def stuck_run(**_kwargs):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(book_badminton, "run_booking", stuck_run)
    monkeypatch.setattr(book_badminton, "RUN_TIME_LIMIT_SECONDS", 0.05)
    args = argparse.Namespace(retry_missing=False, prewarm_retry=False, no_catch_up=True)

    assert asyncio.run(book_badminton._run_with_time_limit(args)) == 1
    assert cancelled == [True]
