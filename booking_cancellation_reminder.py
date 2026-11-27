from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import smtplib
import ssl
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from booking_accounts import account_slots, configured_account_labels
from booking_attempt_records import (
    BookingAttemptRecord,
    load_booking_attempt_record,
    load_record_screenshot,
)
from booking_email import (
    MANUAL_BOOKINGS_FILENAME,
    ConfirmedBooking,
    EmailSettings,
    collect_confirmed_bookings,
    load_email_settings,
    normalize_booking_recipient,
)


PROJECT_DIR = Path(__file__).resolve().parent
ENV_FILE = PROJECT_DIR / ".env"
LOGS_DIR = PROJECT_DIR / "logs"
STATE_FILE = PROJECT_DIR / "cancellation_reminder_state.json"
DEFAULT_TIMEZONE = "Europe/London"
REMINDER_LEAD_TIME = timedelta(hours=5)
CANCELLATION_NOTICE = timedelta(hours=4)
REMINDER_SUMMARY = "Badminton Cancellation DDL (1h left)"
BOOKING_URL = "https://soton.gladstonego.cloud/account"
STATE_VERSION = 2


@dataclass(frozen=True)
class SlotReminder:
    booking_date: date
    start_time: str
    bookings: tuple[ConfirmedBooking, ...]

    @property
    def court_numbers(self) -> tuple[int, ...]:
        return tuple(sorted({booking.court_number for booking in self.bookings}))

    @property
    def account_label(self) -> str:
        account_labels = {booking.account_label for booking in self.bookings}
        if len(account_labels) != 1:
            raise ValueError(
                "Each cancellation reminder must belong to exactly one booking "
                "account"
            )
        return next(iter(account_labels))


def cancellation_reminders_enabled() -> bool:
    value = os.getenv(
        "BOOKING_CANCELLATION_REMINDER_ENABLED",
        "false",
    ).strip().lower()
    return value in {"1", "true", "yes", "on"}


def parse_recipient_list(value: str) -> tuple[str, ...]:
    recipients: list[str] = []
    seen: set[str] = set()
    for raw_address in re.split(r"[,;]", value):
        address = raw_address.strip()
        normalized = address.casefold()
        if not address or normalized in seen:
            continue
        if "\r" in address or "\n" in address or "@" not in address:
            raise ValueError(f"Invalid cancellation-reminder recipient: {address!r}")
        recipients.append(address)
        seen.add(normalized)
    return tuple(recipients)


def load_account_recipient_map() -> dict[str, str]:
    recipients: dict[str, str] = {}
    for slot in account_slots(os.environ):
        configured = os.getenv(slot.username_name, "").strip()
        if not configured:
            continue
        recipient = normalize_booking_recipient(configured)
        if recipient is not None:
            recipients[slot.account_label] = recipient
    return recipients


def resolve_reminder_recipient(
    reminder: SlotReminder,
    account_recipients: dict[str, str],
) -> str | None:
    frozen_recipients = {
        recipient
        for booking in reminder.bookings
        if (recipient := normalize_booking_recipient(booking.recipient)) is not None
    }
    if len(frozen_recipients) == 1:
        return next(iter(frozen_recipients))
    if len(frozen_recipients) > 1:
        return None
    return normalize_booking_recipient(
        account_recipients.get(reminder.account_label)
    )


def group_confirmed_bookings(
    bookings: Iterable[ConfirmedBooking],
) -> tuple[SlotReminder, ...]:
    grouped: dict[tuple[date, str, str, str], list[ConfirmedBooking]] = {}
    for booking in bookings:
        recipient = normalize_booking_recipient(booking.recipient)
        owner_identity = recipient.casefold() if recipient is not None else ""
        grouped.setdefault(
            (
                booking.booking_date,
                booking.start_time,
                booking.account_label,
                owner_identity,
            ),
            [],
        ).append(booking)

    return tuple(
        SlotReminder(
            booking_date=booking_date,
            start_time=start_time,
            bookings=tuple(
                sorted(
                    group,
                    key=lambda booking: (
                        booking.court_number,
                        booking.account_label,
                    ),
                )
            ),
        )
        for (
            booking_date,
            start_time,
            _account_label,
            _owner_identity,
        ), group in sorted(grouped.items())
    )


def slot_start_datetime(
    reminder: SlotReminder,
    timezone_name: str,
) -> datetime:
    parsed_time = datetime.strptime(reminder.start_time, "%H:%M").time()
    return datetime.combine(
        reminder.booking_date,
        time(parsed_time.hour, parsed_time.minute),
        tzinfo=ZoneInfo(timezone_name),
    )


def cancellation_window(
    reminder: SlotReminder,
    timezone_name: str,
) -> tuple[datetime, datetime]:
    slot_start = slot_start_datetime(reminder, timezone_name)
    return (
        slot_start - REMINDER_LEAD_TIME,
        slot_start - CANCELLATION_NOTICE,
    )


def reminder_is_due(
    reminder: SlotReminder,
    now: datetime,
    timezone_name: str,
) -> bool:
    if now.tzinfo is None:
        raise ValueError("Reminder evaluation time must be timezone-aware")
    local_now = now.astimezone(ZoneInfo(timezone_name))
    reminder_at, cancellation_deadline = cancellation_window(
        reminder,
        timezone_name,
    )
    return reminder_at <= local_now < cancellation_deadline


def _format_courts(court_numbers: Sequence[int]) -> str:
    labels = [f"Court {court}" for court in court_numbers]
    if len(labels) <= 1:
        return labels[0]
    if len(labels) == 2:
        return " and ".join(labels)
    return ", ".join(labels[:-1]) + f", and {labels[-1]}"


def _ical_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _fold_ical_line(line: str) -> list[str]:
    """Fold one iCalendar line without splitting a UTF-8 code point."""

    folded: list[str] = []
    current = ""
    byte_limit = 75
    for character in line:
        candidate = current + character
        if current and len(candidate.encode("utf-8")) > byte_limit:
            folded.append(current)
            current = " " + character
        else:
            current = candidate
    folded.append(current)
    return folded


def reminder_delivery_key(reminder: SlotReminder, recipient: str) -> str:
    return "|".join(
        (
            reminder.booking_date.isoformat(),
            reminder.start_time,
            reminder.account_label,
            recipient.strip().casefold(),
        )
    )


def reminder_uid(
    reminder: SlotReminder,
    recipient: str,
    namespace: str = "production",
) -> str:
    digest = hashlib.sha256(
        f"{namespace}|{reminder_delivery_key(reminder, recipient)}".encode("utf-8")
    ).hexdigest()[:24]
    return f"badminton-cancellation-{digest}@badminton-slots.local"


def build_calendar_invitation(
    reminder: SlotReminder,
    recipient: str,
    sender: str,
    timezone_name: str,
    generated_at: datetime | None = None,
    uid_namespace: str = "production",
    unverified: bool = False,
) -> str:
    generated = generated_at or datetime.now(timezone.utc)
    if generated.tzinfo is None:
        raise ValueError("Calendar generation time must be timezone-aware")

    slot_start = slot_start_datetime(reminder, timezone_name)
    reminder_at, cancellation_deadline = cancellation_window(
        reminder,
        timezone_name,
    )
    courts = _format_courts(reminder.court_numbers)
    description = (
        f"Badminton starts at {slot_start:%H:%M} on {slot_start:%A, %d %B %Y} "
        f"at {courts}. Cancel before {cancellation_deadline:%H:%M} if you will "
        "not play; this event is the final one-hour cancellation window. "
        f"Manage bookings: {BOOKING_URL}"
    )
    if unverified:
        description += (
            " Live verification was unavailable; this reminder uses local "
            "booking records and is unverified."
        )
    lines = [
        "BEGIN:VCALENDAR",
        "PRODID:-//Badminton Slots//Cancellation Reminder//EN",
        "VERSION:2.0",
        "CALSCALE:GREGORIAN",
        "METHOD:REQUEST",
        "BEGIN:VEVENT",
        f"UID:{reminder_uid(reminder, recipient, uid_namespace)}",
        f"DTSTAMP:{generated.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}",
        f"DTSTART:{reminder_at.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}",
        f"DTEND:{cancellation_deadline.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}",
        f"SUMMARY:{_ical_escape(REMINDER_SUMMARY)}",
        f"DESCRIPTION:{_ical_escape(description)}",
        "LOCATION:Online cancellation reminder",
        f"URL:{BOOKING_URL}",
        f"ORGANIZER;CN=Badminton Slots:mailto:{sender}",
        (
            "ATTENDEE;CN="
            f"{_ical_escape(recipient)};ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;"
            f"RSVP=TRUE:mailto:{recipient}"
        ),
        "SEQUENCE:0",
        "STATUS:CONFIRMED",
        "CLASS:PRIVATE",
        "TRANSP:TRANSPARENT",
        "X-MICROSOFT-CDO-BUSYSTATUS:FREE",
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        "TRIGGER:PT0M",
        f"DESCRIPTION:{_ical_escape(REMINDER_SUMMARY)}",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(
        folded_line
        for line in lines
        for folded_line in _fold_ical_line(line)
    ) + "\r\n"


def build_reminder_message(
    settings: EmailSettings,
    reminder: SlotReminder,
    recipient: str,
    timezone_name: str,
    generated_at: datetime | None = None,
    uid_namespace: str = "production",
    unverified: bool = False,
    attempt_record: BookingAttemptRecord | None = None,
    attempt_screenshot: tuple[str, bytes] | None = None,
) -> EmailMessage:
    slot_start = slot_start_datetime(reminder, timezone_name)
    _reminder_at, cancellation_deadline = cancellation_window(
        reminder,
        timezone_name,
    )
    courts = _format_courts(reminder.court_numbers)
    subject = (
        f"{REMINDER_SUMMARY} — {slot_start:%a %d %b, %H:%M}"
    )
    verification_note = (
        "\n\nLive verification was unavailable. This reminder uses local "
        "booking records and is unverified."
        if unverified
        else ""
    )
    verification_note_html = (
        '<p style="background:#fff2cc;padding:10px 12px">Live verification '
        "was unavailable. This reminder uses local booking records and is "
        "unverified.</p>"
        if unverified
        else ""
    )
    attempt_note = ""
    attempt_note_html = ""
    if attempt_record is not None:
        preferred_order = " → ".join(attempt_record.preferred_times) or "none"
        attempted_order = " → ".join(attempt_record.attempted_times) or "none"
        advice_line = (
            f"\nAdvice: {attempt_record.advice}"
            if attempt_record.advice
            else ""
        )
        advice_html = (
            f"<p><strong>Advice:</strong> {html.escape(attempt_record.advice)}</p>"
            if attempt_record.advice
            else ""
        )
        screenshot_line = (
            "\nAn availability screenshot from the booking attempt is attached."
            if attempt_screenshot is not None
            else ""
        )
        screenshot_html = (
            "<p>An availability screenshot from the booking attempt is attached.</p>"
            if attempt_screenshot is not None
            else ""
        )
        attempt_note = (
            "\n\nBooking attempt record:\n"
            f"Preferred slot order: {preferred_order}\n"
            f"Attempted slot order: {attempted_order}\n"
            f"Result: {attempt_record.summary}"
            f"{advice_line}{screenshot_line}"
        )
        attempt_note_html = (
            '<div style="margin-top:18px;padding:12px 14px;border:1px solid #d8e0e8;'
            'border-radius:10px;background:#f8fafc">'
            "<p><strong>Booking attempt record</strong></p>"
            f"<p><strong>Preferred slot order:</strong> {html.escape(preferred_order)}<br>"
            f"<strong>Attempted slot order:</strong> {html.escape(attempted_order)}</p>"
            f"<p><strong>Result:</strong> {html.escape(attempt_record.summary)}</p>"
            f"{advice_html}{screenshot_html}</div>"
        )
    plain_body = (
        f"{REMINDER_SUMMARY}\n\n"
        f"Booked slot: {slot_start:%A, %d %B %Y at %H:%M}, {courts}.\n"
        f"Cancel before {cancellation_deadline:%H:%M} if you will not play.\n"
        f"Manage bookings: {BOOKING_URL}\n\n"
        "Accept this invitation to place the one-hour cancellation window in "
        f"your calendar.{verification_note}{attempt_note}"
    )
    html_body = (
        f'<p style="font-size:20px"><strong>{html.escape(REMINDER_SUMMARY)}</strong></p>'
        f"<p>Booked slot: <strong>{slot_start:%A, %d %B %Y at %H:%M}</strong>, "
        f"{html.escape(courts)}.</p>"
        f"<p>Cancel before <strong>{cancellation_deadline:%H:%M}</strong> if you "
        "will not play.</p>"
        f'<p><a href="{html.escape(BOOKING_URL)}">Manage badminton bookings</a></p>'
        "<p>Accept this invitation to place the one-hour cancellation window "
        "in your calendar.</p>"
        + verification_note_html
        + attempt_note_html
    )
    calendar_body = build_calendar_invitation(
        reminder,
        recipient,
        settings.sender,
        timezone_name,
        generated_at=generated_at,
        uid_namespace=uid_namespace,
        unverified=unverified,
    )

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = f"Badminton Slots <{settings.sender}>"
    message["To"] = recipient
    message.set_content(plain_body)
    message.add_alternative(html_body, subtype="html")
    message.add_alternative(
        calendar_body,
        subtype="calendar",
        params={"method": "REQUEST", "name": "badminton-cancellation.ics"},
    )
    calendar_part = message.get_payload()[-1]
    calendar_part["Content-Class"] = "urn:content-classes:calendarmessage"
    calendar_part["Content-Disposition"] = (
        'inline; filename="badminton-cancellation.ics"'
    )
    if attempt_screenshot is not None:
        filename, screenshot_bytes = attempt_screenshot
        message.add_attachment(
            screenshot_bytes,
            maintype="image",
            subtype="png",
            filename=filename,
        )
    return message


def load_sent_reminders(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        raw_state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read reminder state safely: {path}") from exc
    if (
        not isinstance(raw_state, dict)
        or raw_state.get("version") != STATE_VERSION
        or not isinstance(raw_state.get("sent"), list)
        or not all(isinstance(item, str) for item in raw_state["sent"])
    ):
        raise ValueError(f"Reminder state has an unsupported format: {path}")
    return set(raw_state["sent"])


def save_sent_reminders(path: Path, sent_reminders: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = {
        "version": STATE_VERSION,
        "sent": sorted(sent_reminders),
    }
    try:
        temporary_path.write_text(
            json.dumps(payload, indent=2) + "\n",
            encoding="utf-8",
        )
        os.chmod(temporary_path, 0o600)
        temporary_path.replace(path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _open_smtp(settings: EmailSettings):
    context = ssl.create_default_context()
    return smtplib.SMTP_SSL(
        settings.smtp_host,
        settings.smtp_port,
        timeout=20,
        context=context,
    )


def send_due_cancellation_reminders(
    logs_dir: Path,
    timezone_name: str,
    logger: logging.Logger,
    *,
    now: datetime | None = None,
    state_path: Path = STATE_FILE,
    settings: EmailSettings | None = None,
    account_recipients: dict[str, str] | None = None,
) -> int:
    # Cancellation invitations address the actual booking owner directly, so a
    # group-report recipient list is not required for this notification type.
    effective_settings = settings or load_email_settings(allow_empty_recipients=True)
    effective_account_recipients = (
        dict(account_recipients)
        if account_recipients is not None
        else load_account_recipient_map()
    )

    local_now = now or datetime.now(ZoneInfo(timezone_name))
    if local_now.tzinfo is None:
        raise ValueError("Reminder send time must be timezone-aware")
    from booking_live import (
        STATE_FILENAME as LIVE_STATE_FILENAME,
        load_snapshot,
        reconcile_bookings,
        run_live_verification,
    )
    from booking_optouts import load_booking_date_opt_outs

    manual_bookings_path = logs_dir.parent / MANUAL_BOOKINGS_FILENAME
    recorded_bookings = collect_confirmed_bookings(
        logs_dir,
        manual_bookings_path=manual_bookings_path,
    )
    live_state_path = logs_dir.parent / LIVE_STATE_FILENAME
    try:
        live_snapshot = load_snapshot(live_state_path)
    except ValueError as exc:
        logger.warning("Ignoring unreadable live-booking state: %s", exc)
        live_snapshot = None
    reconciliation = reconcile_bookings(
        recorded_bookings,
        live_snapshot,
        local_now.date(),
        load_booking_date_opt_outs(logs_dir.parent / ".booking_date_optouts.json"),
    )
    reminder_groups = group_confirmed_bookings(reconciliation.bookings)
    due_groups = tuple(
        reminder
        for reminder in reminder_groups
        if reminder_is_due(reminder, local_now, timezone_name)
    )
    if not due_groups:
        return 0

    precheck_failed_accounts: set[str] = set()
    if state_path.resolve() == STATE_FILE.resolve():
        due_labels = {reminder.account_label for reminder in due_groups}
        labels_to_verify = tuple(sorted(due_labels))
        try:
            live_snapshot = run_live_verification(
                account_labels=labels_to_verify,
                state_path=live_state_path,
                logger=logger,
                now=local_now,
            )
        except Exception as exc:  # noqa: BLE001 - send an explicitly unverified fallback
            precheck_failed_accounts.update(labels_to_verify)
            logger.warning(
                "Pre-reminder live verification was unavailable: %s",
                type(exc).__name__,
            )
        reconciliation = reconcile_bookings(
            recorded_bookings,
            live_snapshot,
            local_now.date(),
            load_booking_date_opt_outs(
                logs_dir.parent / ".booking_date_optouts.json"
            ),
        )
        reminder_groups = group_confirmed_bookings(reconciliation.bookings)
        due_groups = tuple(
            reminder
            for reminder in reminder_groups
            if reminder_is_due(reminder, local_now, timezone_name)
        )
        if not due_groups:
            return 0

    sent_reminders = load_sent_reminders(state_path)
    unverified_accounts = set(reconciliation.unverified_accounts)
    unverified_accounts.update(precheck_failed_accounts)
    pending: list[tuple[SlotReminder, str, bool]] = []
    for reminder in due_groups:
        recipient = resolve_reminder_recipient(
            reminder,
            effective_account_recipients,
        )
        if recipient is None:
            logger.error(
                "Skipping cancellation reminder for %s %s %s because its actual "
                "booking-owner email is unavailable or ambiguous.",
                reminder.booking_date.isoformat(),
                reminder.start_time,
                reminder.account_label,
            )
            continue
        if reminder_delivery_key(reminder, recipient) in sent_reminders:
            continue
        pending.append(
            (
                reminder,
                recipient,
                reminder.account_label in unverified_accounts,
            )
        )
    if not pending:
        return 0

    sent_count = 0
    failures: list[str] = []
    with _open_smtp(effective_settings) as server:
        server.login(effective_settings.sender, effective_settings.password)
        for reminder, recipient, unverified in pending:
            try:
                try:
                    attempt_record = load_booking_attempt_record(
                        reminder.booking_date,
                        recipient,
                    )
                except ValueError as exc:
                    logger.warning(
                        "Ignoring unreadable booking-attempt record for %s: %s",
                        recipient,
                        exc,
                    )
                    attempt_record = None
                if attempt_record is not None and (
                    attempt_record.outcome != "confirmed"
                    or attempt_record.booked_start_time != reminder.start_time
                    or attempt_record.booked_court_number not in reminder.court_numbers
                ):
                    attempt_record = None
                attempt_screenshot = (
                    load_record_screenshot(attempt_record)
                    if attempt_record is not None
                    else None
                )
                message = build_reminder_message(
                    effective_settings,
                    reminder,
                    recipient,
                    timezone_name,
                    generated_at=local_now,
                    unverified=unverified,
                    attempt_record=attempt_record,
                    attempt_screenshot=attempt_screenshot,
                )
                server.send_message(message)
            except Exception as exc:  # noqa: BLE001 - isolate recipient delivery
                logger.exception(
                    "Failed to send cancellation reminder for %s %s to %s: %s",
                    reminder.booking_date.isoformat(),
                    reminder.start_time,
                    recipient,
                    exc,
                )
                failures.append(recipient)
                continue

            delivery_key = reminder_delivery_key(reminder, recipient)
            sent_reminders.add(delivery_key)
            save_sent_reminders(state_path, sent_reminders)
            sent_count += 1
            logger.info(
                "Cancellation reminder sent for %s %s %s (%s) to %s.",
                reminder.booking_date.isoformat(),
                reminder.start_time,
                reminder.account_label,
                _format_courts(reminder.court_numbers),
                recipient,
            )

    if failures:
        raise RuntimeError(
            "Cancellation reminder delivery failed for: " + ", ".join(failures)
        )
    return sent_count


def send_test_cancellation_invitation(
    logs_dir: Path,
    timezone_name: str,
    logger: logging.Logger,
    recipient: str,
    booking_date: date,
    start_time: str,
    account_label: str | None = None,
) -> None:
    settings = load_email_settings()
    normalized_recipient = parse_recipient_list(recipient)
    if len(normalized_recipient) != 1:
        raise ValueError("The test requires exactly one recipient")

    reminders = group_confirmed_bookings(
        collect_confirmed_bookings(
            logs_dir,
            manual_bookings_path=logs_dir.parent / MANUAL_BOOKINGS_FILENAME,
        )
    )
    matches = tuple(
        candidate
        for candidate in reminders
        if candidate.booking_date == booking_date
        and candidate.start_time == start_time
        and (account_label is None or candidate.account_label == account_label)
    )
    if not matches:
        raise ValueError(
            f"No confirmed booking exists for {booking_date.isoformat()} {start_time}"
        )
    if len(matches) != 1:
        raise ValueError(
            "More than one account booked that time; use --test-account to select one"
        )
    reminder = matches[0]

    target_recipient = normalized_recipient[0]
    message = build_reminder_message(
        settings,
        reminder,
        target_recipient,
        timezone_name,
        uid_namespace="test",
    )
    with _open_smtp(settings) as server:
        server.login(settings.sender, settings.password)
        server.send_message(message)
    logger.info(
        "Test cancellation invitation sent for %s %s to %s only.",
        booking_date.isoformat(),
        start_time,
        target_recipient,
    )


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Send five-hour badminton cancellation reminders."
    )
    parser.add_argument("--test-recipient")
    parser.add_argument("--test-date")
    parser.add_argument("--test-time")
    parser.add_argument(
        "--test-account",
        choices=configured_account_labels(os.environ),
    )
    return parser


def _parse_test_arguments(
    args: argparse.Namespace,
) -> tuple[str, date, str, str | None] | None:
    values = (args.test_recipient, args.test_date, args.test_time)
    if not any(values):
        if args.test_account is not None:
            raise ValueError("--test-account requires the other test arguments")
        return None
    if not all(values):
        raise ValueError(
            "--test-recipient, --test-date, and --test-time must be used together"
        )
    booking_date = datetime.strptime(args.test_date, "%Y-%m-%d").date()
    start_time = datetime.strptime(args.test_time, "%H:%M").strftime("%H:%M")
    return args.test_recipient, booking_date, start_time, args.test_account


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("booking_cancellation_reminder")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s.%(msecs)03d | %(levelname)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(handler)
    return logger


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv(ENV_FILE, override=True)
    args = build_argument_parser().parse_args(argv)
    logger = setup_logging()
    timezone_name = os.getenv("TIMEZONE", DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE

    try:
        test_arguments = _parse_test_arguments(args)
        if test_arguments is not None:
            recipient, booking_date, start_time, account_label = test_arguments
            send_test_cancellation_invitation(
                LOGS_DIR,
                timezone_name,
                logger,
                recipient,
                booking_date,
                start_time,
                account_label,
            )
            return 0

        if not cancellation_reminders_enabled():
            return 0
        send_due_cancellation_reminders(
            LOGS_DIR,
            timezone_name,
            logger,
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - command boundary for cron logging
        logger.exception("Cancellation reminder run failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
