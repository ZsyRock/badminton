from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from booking_email import normalize_booking_recipient


PROJECT_DIR = Path(__file__).resolve().parent
RECORDS_DIR = PROJECT_DIR / ".booking_attempt_records"
STATE_VERSION = 1


@dataclass(frozen=True)
class BookingAttemptRecord:
    booking_date: date
    account_label: str
    recipient: str
    preferred_times: tuple[str, ...]
    attempted_times: tuple[str, ...]
    outcome: str
    booked_start_time: str | None
    booked_court_number: int | None
    summary: str
    advice: str
    screenshot_path: str | None
    recorded_at: datetime


def _record_path(
    booking_date: date,
    recipient: str,
    records_dir: Path,
) -> Path:
    normalized = normalize_booking_recipient(recipient)
    if normalized is None:
        raise ValueError("A valid booking-owner email is required")
    owner_hash = hashlib.sha256(normalized.casefold().encode("utf-8")).hexdigest()[:20]
    return records_dir / f"{booking_date.isoformat()}-{owner_hash}.json"


def save_booking_attempt_record(
    record: BookingAttemptRecord,
    records_dir: Path = RECORDS_DIR,
) -> Path:
    normalized = normalize_booking_recipient(record.recipient)
    if normalized is None:
        raise ValueError("A valid booking-owner email is required")
    path = _record_path(record.booking_date, normalized, records_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(record)
    payload["version"] = STATE_VERSION
    payload["booking_date"] = record.booking_date.isoformat()
    payload["recorded_at"] = record.recorded_at.isoformat()
    payload["preferred_times"] = list(record.preferred_times)
    payload["attempted_times"] = list(record.attempted_times)
    temporary_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(temporary_path, 0o600)
        temporary_path.replace(path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
    return path


def _parse_record(payload: Any, path: Path) -> BookingAttemptRecord:
    if not isinstance(payload, dict) or payload.get("version") != STATE_VERSION:
        raise ValueError(f"Unsupported booking-attempt record: {path}")
    try:
        booking_date = date.fromisoformat(payload["booking_date"])
        recorded_at = datetime.fromisoformat(payload["recorded_at"])
        recipient = str(payload["recipient"])
        preferred_times = tuple(str(value) for value in payload["preferred_times"])
        attempted_times = tuple(str(value) for value in payload["attempted_times"])
        booked_start_time = payload.get("booked_start_time")
        booked_court_number = payload.get("booked_court_number")
        screenshot_path = payload.get("screenshot_path")
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Malformed booking-attempt record: {path}") from exc
    if normalize_booking_recipient(recipient) is None:
        raise ValueError(f"Malformed booking-attempt recipient: {path}")
    if booked_start_time is not None and not isinstance(booked_start_time, str):
        raise ValueError(f"Malformed booked time in booking-attempt record: {path}")
    if booked_court_number is not None and (
        not isinstance(booked_court_number, int)
        or booked_court_number not in {1, 2, 3, 4}
    ):
        raise ValueError(f"Malformed Court in booking-attempt record: {path}")
    if screenshot_path is not None and not isinstance(screenshot_path, str):
        raise ValueError(f"Malformed screenshot path in booking-attempt record: {path}")
    return BookingAttemptRecord(
        booking_date=booking_date,
        account_label=str(payload["account_label"]),
        recipient=recipient,
        preferred_times=preferred_times,
        attempted_times=attempted_times,
        outcome=str(payload["outcome"]),
        booked_start_time=booked_start_time,
        booked_court_number=booked_court_number,
        summary=str(payload["summary"]),
        advice=str(payload["advice"]),
        screenshot_path=screenshot_path,
        recorded_at=recorded_at,
    )


def load_booking_attempt_record(
    booking_date: date,
    recipient: str,
    records_dir: Path = RECORDS_DIR,
) -> BookingAttemptRecord | None:
    path = _record_path(booking_date, recipient, records_dir)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read booking-attempt record: {path}") from exc
    return _parse_record(payload, path)


def relative_screenshot_path(path: Path | None) -> str | None:
    if path is None:
        return None
    resolved = path.resolve()
    try:
        return str(resolved.relative_to(PROJECT_DIR.resolve()))
    except ValueError:
        return None


def load_record_screenshot(
    record: BookingAttemptRecord,
    project_dir: Path = PROJECT_DIR,
) -> tuple[str, bytes] | None:
    if not record.screenshot_path:
        return None
    screenshots_root = (project_dir / "screenshots").resolve()
    candidate = (project_dir / record.screenshot_path).resolve()
    try:
        candidate.relative_to(screenshots_root)
    except ValueError:
        return None
    if candidate.suffix.casefold() != ".png" or not candidate.is_file():
        return None
    return candidate.name, candidate.read_bytes()
