from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Sequence

from booking_email import normalize_booking_recipient


PROJECT_DIR = Path(__file__).resolve().parent
STATE_FILE = PROJECT_DIR / ".booking_date_optouts.json"
STATE_VERSION = 1


@dataclass(frozen=True)
class BookingDateOptOut:
    username: str
    booking_date: date
    detected_at: datetime

    @property
    def identity(self) -> tuple[str, date]:
        return self.username.casefold(), self.booking_date


def _validate_opt_out(opt_out: BookingDateOptOut) -> BookingDateOptOut:
    username = normalize_booking_recipient(opt_out.username)
    if username is None:
        raise ValueError("Booking-date opt-out username must be an email address")
    if opt_out.detected_at.tzinfo is None:
        raise ValueError("Booking-date opt-out timestamp must be timezone-aware")
    return BookingDateOptOut(
        username=username,
        booking_date=opt_out.booking_date,
        detected_at=opt_out.detected_at,
    )


def load_booking_date_opt_outs(
    path: Path = STATE_FILE,
) -> tuple[BookingDateOptOut, ...]:
    if not path.is_file():
        return ()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") != STATE_VERSION:
            raise ValueError("unsupported version")
        opt_outs = tuple(
            _validate_opt_out(
                BookingDateOptOut(
                    username=str(raw["username"]),
                    booking_date=date.fromisoformat(raw["booking_date"]),
                    detected_at=datetime.fromisoformat(raw["detected_at"]),
                )
            )
            for raw in payload.get("opt_outs", [])
        )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read booking-date opt-out state: {path}") from exc
    identities = [opt_out.identity for opt_out in opt_outs]
    if len(identities) != len(set(identities)):
        raise ValueError(f"Duplicate booking-date opt-out in: {path}")
    return opt_outs


def save_booking_date_opt_outs(
    opt_outs: Iterable[BookingDateOptOut],
    path: Path = STATE_FILE,
) -> None:
    validated_by_identity: dict[tuple[str, date], BookingDateOptOut] = {}
    for raw_opt_out in opt_outs:
        opt_out = _validate_opt_out(raw_opt_out)
        existing = validated_by_identity.get(opt_out.identity)
        if existing is None or opt_out.detected_at < existing.detected_at:
            validated_by_identity[opt_out.identity] = opt_out
    validated = tuple(
        sorted(
            validated_by_identity.values(),
            key=lambda item: (item.booking_date, item.username.casefold()),
        )
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(
                {
                    "version": STATE_VERSION,
                    "opt_outs": [
                        {
                            "username": opt_out.username,
                            "booking_date": opt_out.booking_date.isoformat(),
                            "detected_at": opt_out.detected_at.isoformat(),
                        }
                        for opt_out in validated
                    ],
                },
                stream,
                indent=2,
                sort_keys=True,
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def account_has_booking_date_opt_out(
    username: str,
    booking_date: date,
    opt_outs: Sequence[BookingDateOptOut],
) -> bool:
    normalized_username = normalize_booking_recipient(username)
    if normalized_username is None:
        return False
    identity = normalized_username.casefold(), booking_date
    return any(opt_out.identity == identity for opt_out in opt_outs)


def booking_owner_has_date_opt_out(
    recipient: str | None,
    booking_date: date,
    opt_outs: Sequence[BookingDateOptOut],
) -> bool:
    normalized_recipient = normalize_booking_recipient(recipient)
    if normalized_recipient is None:
        return False
    identity = normalized_recipient.casefold(), booking_date
    return any(opt_out.identity == identity for opt_out in opt_outs)
