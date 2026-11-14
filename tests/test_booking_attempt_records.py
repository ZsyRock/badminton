from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from booking_attempt_records import (
    BookingAttemptRecord,
    load_booking_attempt_record,
    load_record_screenshot,
    relative_screenshot_path,
    save_booking_attempt_record,
)


def make_record(**overrides):
    values = {
        "booking_date": date(2026, 11, 20),
        "account_label": "账号A",
        "recipient": "owner@example.com",
        "preferred_times": ("18:00", "19:00"),
        "attempted_times": ("18:00", "19:00"),
        "outcome": "confirmed",
        "booked_start_time": "19:00",
        "booked_court_number": 2,
        "summary": (
            "The first preferred slot was unavailable, so another enabled "
            "preferred slot was booked: 19:00 at Court 2."
        ),
        "advice": "Consider adjusting this weekday's slot priority.",
        "screenshot_path": None,
        "recorded_at": datetime(
            2026,
            11,
            12,
            0,
            0,
            tzinfo=ZoneInfo("Europe/London"),
        ),
    }
    values.update(overrides)
    return BookingAttemptRecord(**values)


def test_booking_attempt_record_round_trip_uses_hashed_private_filename(tmp_path):
    record = make_record()

    path = save_booking_attempt_record(record, tmp_path)
    loaded = load_booking_attempt_record(
        record.booking_date,
        record.recipient,
        tmp_path,
    )

    assert loaded == record
    assert record.recipient not in path.name
    assert path.stat().st_mode & 0o777 == 0o600


def test_record_screenshot_loader_rejects_paths_outside_screenshot_directory(
    tmp_path: Path,
):
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"not-a-real-png")
    record = make_record(screenshot_path="outside.png")

    assert load_record_screenshot(record, tmp_path) is None

    screenshots = tmp_path / "screenshots"
    screenshots.mkdir()
    image = screenshots / "availability.png"
    image.write_bytes(b"png-bytes")
    record = make_record(screenshot_path="screenshots/availability.png")

    assert load_record_screenshot(record, tmp_path) == (
        "availability.png",
        b"png-bytes",
    )


def test_relative_screenshot_path_only_accepts_project_files(tmp_path: Path):
    assert relative_screenshot_path(tmp_path / "elsewhere.png") is None
