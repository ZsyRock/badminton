from __future__ import annotations

import ast
import html
import json
import logging
import os
import re
import smtplib
import ssl
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

from booking_accounts import (
    account_display_name,
    account_index_for_label,
    account_slots,
    configured_account_labels,
)

ACCOUNT_LABELS = ("账号A", "账号B", "账号C")
ACCOUNT_LABEL_PATTERN = r"账号[A-Z]+"
DEFAULT_TIMEZONE = "Europe/London"
MANUAL_BOOKINGS_FILENAME = "manual_bookings.json"
REPORT_TIMES = ("15:00", "16:00", "17:00", "18:00", "19:00")
TARGET_DATE_PATTERN = re.compile(
    rf"\[({ACCOUNT_LABEL_PATTERN})\].*Target booking date is (\d{{2}}/\d{{2}}/\d{{4}})"
)
SUCCESS_PATTERN = re.compile(
    rf"\[({ACCOUNT_LABEL_PATTERN})\].*Success: confirmed booking for "
    r"(\d{2}:\d{2}) Jubilee Court (\d+)"
)
RECIPIENT_PATTERN = re.compile(
    rf"\[({ACCOUNT_LABEL_PATTERN})\].*Booking owner email is ([^\s]+)"
)
FAILURE_PATTERN = re.compile(
    rf"\[({ACCOUNT_LABEL_PATTERN})\].*Booking run failed: (.+)"
)
NO_SLOT_PATTERN = re.compile(
    rf"\[({ACCOUNT_LABEL_PATTERN})\].*No preferred slots were available to book\."
)
DRY_RUN_ENABLED_PATTERN = re.compile(r"\bDRY_RUN\s*=\s*True\b", re.IGNORECASE)
LEGACY_TARGET_DATE_PATTERN = re.compile(r"Target booking date is (\d{2}/\d{2}/\d{4})")
LEGACY_SUCCESS_PATTERN = re.compile(
    r"Success: confirmed booking for (\d{2}:\d{2}) Jubilee Court (\d+)"
)


@dataclass(frozen=True)
class ConfirmedBooking:
    booking_date: date
    account_label: str
    start_time: str
    court_number: int
    recipient: str | None = None
    source: str = "recorded"


@dataclass(frozen=True)
class AccountRunResult:
    account_label: str
    target_date: date | None
    booking: ConfirmedBooking | None
    detail: str


@dataclass(frozen=True)
class EmailSettings:
    sender: str
    password: str
    recipients: tuple[str, ...]
    smtp_host: str
    smtp_port: int


def email_notifications_enabled() -> bool:
    value = os.getenv("BOOKING_EMAIL_ENABLED", "false").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _read_legacy_string_constants(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    values: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, TypeError):
            value = None
            call = node.value
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "os"
                and call.func.attr == "getenv"
                and 1 <= len(call.args) <= 2
                and not call.keywords
            ):
                try:
                    environment_name = ast.literal_eval(call.args[0])
                    default_value = (
                        ast.literal_eval(call.args[1]) if len(call.args) == 2 else ""
                    )
                except (ValueError, TypeError):
                    continue
                if isinstance(environment_name, str) and isinstance(default_value, str):
                    value = os.getenv(environment_name, default_value)
        if isinstance(value, str):
            values[target.id] = value
    return values


def load_email_settings(*, allow_empty_recipients: bool = False) -> EmailSettings:
    reference_path = Path(
        os.getenv(
            "BOOKING_EMAIL_REFERENCE_SCRIPT",
            str(Path.home() / "send_ip_email.py"),
        )
    ).expanduser()
    legacy = _read_legacy_string_constants(reference_path)

    sender = os.getenv("BOOKING_EMAIL_FROM", legacy.get("SENDER_EMAIL", "")).strip()
    password = os.getenv(
        "BOOKING_EMAIL_APP_PASSWORD",
        legacy.get("APP_PASSWORD", ""),
    ).strip()
    password_file_value = os.getenv(
        "BOOKING_EMAIL_APP_PASSWORD_FILE",
        "",
    ).strip()
    if not password and password_file_value:
        password_file = Path(password_file_value).expanduser()
        try:
            password = password_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ValueError(
                f"Could not read booking email app password file: {password_file}"
            ) from exc
    recipient_value = os.getenv(
        "BOOKING_EMAIL_TO",
        legacy.get("RECEIVER_EMAIL", ""),
    ).strip()
    recipients = tuple(
        address.strip()
        for address in re.split(r"[,;]", recipient_value)
        if address.strip()
    )
    smtp_host = os.getenv("BOOKING_EMAIL_SMTP_HOST", "smtp.gmail.com").strip()
    smtp_port = int(os.getenv("BOOKING_EMAIL_SMTP_PORT", "465"))

    missing = [
        name
        for name, value in (
            ("sender", sender),
            ("app password", password),
            *( () if allow_empty_recipients else (("recipient", recipients),) ),
        )
        if not value
    ]
    if missing:
        raise ValueError(
            "Missing booking email configuration: " + ", ".join(missing)
        )

    return EmailSettings(
        sender=sender,
        password=password,
        recipients=recipients,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
    )


def normalize_booking_recipient(value: str | None) -> str | None:
    """Return one usable account-owner email address, or None."""

    candidate = (value or "").strip()
    if (
        not candidate
        or "\r" in candidate
        or "\n" in candidate
        or candidate.count("@") != 1
        or any(character.isspace() for character in candidate)
    ):
        return None
    local_part, domain = candidate.rsplit("@", 1)
    if not local_part or "." not in domain or domain.startswith(".") or domain.endswith("."):
        return None
    return candidate


def active_account_recipients_from_environment() -> dict[str, str]:
    active: dict[str, str] = {}
    for slot in account_slots(os.environ):
        username = normalize_booking_recipient(os.getenv(slot.username_name))
        raw_enabled = os.getenv(slot.enabled_name)
        if raw_enabled is None:
            enabled = True if slot.position == 0 else username is not None
        else:
            enabled = raw_enabled.strip().casefold() in {"1", "true", "yes", "on"}
        if enabled and username is not None:
            active[slot.account_label] = username
    return active


def parse_run_log(log_path: Path) -> tuple[AccountRunResult, ...]:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    target_dates: dict[str, date] = {}
    bookings: dict[str, ConfirmedBooking] = {}
    details: dict[str, str] = {}
    recipients = {
        account_label: recipient
        for account_label, recipient in RECIPIENT_PATTERN.findall(text)
        if normalize_booking_recipient(recipient) is not None
    }

    for account_label, raw_date in TARGET_DATE_PATTERN.findall(text):
        target_dates[account_label] = datetime.strptime(raw_date, "%d/%m/%Y").date()

    is_legacy_single_account_log = "Configured booking accounts:" not in text
    if is_legacy_single_account_log:
        legacy_target_matches = LEGACY_TARGET_DATE_PATTERN.findall(text)
        if legacy_target_matches:
            target_dates["账号A"] = datetime.strptime(
                legacy_target_matches[-1],
                "%d/%m/%Y",
            ).date()

    for account_label, start_time, court_number in SUCCESS_PATTERN.findall(text):
        target_date = target_dates.get(account_label)
        if target_date is None:
            continue
        bookings[account_label] = ConfirmedBooking(
            booking_date=target_date,
            account_label=account_label,
            start_time=start_time,
            court_number=int(court_number),
            recipient=recipients.get(account_label),
        )
        details[account_label] = "confirmed"

    if is_legacy_single_account_log and "账号A" in target_dates:
        legacy_success_matches = LEGACY_SUCCESS_PATTERN.findall(text)
        if legacy_success_matches:
            start_time, court_number = legacy_success_matches[-1]
            bookings["账号A"] = ConfirmedBooking(
                booking_date=target_dates["账号A"],
                account_label="账号A",
                start_time=start_time,
                court_number=int(court_number),
                recipient=recipients.get("账号A"),
            )
            details["账号A"] = "confirmed"

    for account_label, failure_detail in FAILURE_PATTERN.findall(text):
        if account_label not in bookings:
            details[account_label] = f"failed: {failure_detail.strip()}"

    for account_label in NO_SLOT_PATTERN.findall(text):
        if account_label not in bookings and account_label not in details:
            details[account_label] = "no preferred slot was available"

    labels = [
        label
        for label in dict.fromkeys((*configured_account_labels(os.environ), *target_dates))
        if label in target_dates or f"[{label}]" in text
    ]
    return tuple(
        AccountRunResult(
            account_label=label,
            target_date=target_dates.get(label),
            booking=bookings.get(label),
            detail=details.get(label, "no confirmed booking was recorded"),
        )
        for label in labels
    )


def _latest_booking_per_account_and_date(
    bookings: Iterable[ConfirmedBooking],
) -> tuple[ConfirmedBooking, ...]:
    latest_by_date_and_account: dict[
        tuple[date, str, str],
        ConfirmedBooking,
    ] = {}
    for booking in bookings:
        recipient = normalize_booking_recipient(booking.recipient)
        owner_identity = recipient.casefold() if recipient is not None else ""
        key = (booking.booking_date, booking.account_label, owner_identity)
        latest_by_date_and_account[key] = booking
    return tuple(
        sorted(
            latest_by_date_and_account.values(),
            key=lambda item: (
                item.booking_date,
                item.start_time,
                item.court_number,
                item.account_label,
            ),
        )
    )


def load_manual_bookings(path: Path) -> tuple[ConfirmedBooking, ...]:
    if not path.is_file():
        return ()

    try:
        raw_bookings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read manual booking corrections from {path}") from exc
    if not isinstance(raw_bookings, list):
        raise ValueError(f"Manual booking corrections in {path} must be a JSON list")

    bookings: list[ConfirmedBooking] = []
    for index, entry in enumerate(raw_bookings, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"Manual booking correction #{index} must be an object")
        try:
            booking_date = datetime.strptime(
                str(entry["booking_date"]),
                "%Y-%m-%d",
            ).date()
            account_label = str(entry["account_label"])
            start_time = datetime.strptime(
                str(entry["start_time"]),
                "%H:%M",
            ).strftime("%H:%M")
            court_number = int(entry["court_number"])
            recipient = normalize_booking_recipient(
                str(entry.get("recipient", ""))
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"Manual booking correction #{index} has invalid fields"
            ) from exc
        if re.fullmatch(ACCOUNT_LABEL_PATTERN, account_label) is None:
            raise ValueError(
                f"Manual booking correction #{index} has unsupported account "
                f"label {account_label!r}"
            )
        if court_number not in {1, 2, 3, 4}:
            raise ValueError(
                f"Manual booking correction #{index} has unsupported Court "
                f"number {court_number}"
            )
        bookings.append(
            ConfirmedBooking(
                booking_date=booking_date,
                account_label=account_label,
                start_time=start_time,
                court_number=court_number,
                recipient=recipient,
            )
        )
    return _latest_booking_per_account_and_date(bookings)


def apply_manual_bookings_to_run_results(
    run_results: tuple[AccountRunResult, ...],
    manual_bookings: tuple[ConfirmedBooking, ...],
) -> tuple[AccountRunResult, ...]:
    overrides = {
        (booking.booking_date, booking.account_label): booking
        for booking in manual_bookings
    }
    updated: list[AccountRunResult] = []
    for result in run_results:
        override = (
            overrides.get((result.target_date, result.account_label))
            if result.target_date is not None
            else None
        )
        if override is None:
            updated.append(result)
            continue
        updated.append(
            AccountRunResult(
                account_label=result.account_label,
                target_date=result.target_date,
                booking=override,
                detail="manually corrected",
            )
        )
    return tuple(updated)


def collect_confirmed_bookings(
    logs_dir: Path,
    manual_bookings_path: Path | None = None,
) -> tuple[ConfirmedBooking, ...]:
    collected: list[ConfirmedBooking] = []
    for log_path in sorted(logs_dir.glob("book-badminton-*.log")):
        try:
            run_results = parse_run_log(log_path)
        except (OSError, ValueError):
            continue
        for result in run_results:
            if result.booking is None:
                continue
            collected.append(result.booking)
    corrections_path = manual_bookings_path or (
        logs_dir.parent / MANUAL_BOOKINGS_FILENAME
    )
    collected.extend(load_manual_bookings(corrections_path))
    return _latest_booking_per_account_and_date(collected)


def collect_attempted_booking_dates(logs_dir: Path) -> tuple[date, ...]:
    """Collect real-run target dates even when no account secured a slot."""

    attempted_dates: set[date] = set()
    for log_path in sorted(logs_dir.glob("book-badminton-*.log")):
        try:
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
            if DRY_RUN_ENABLED_PATTERN.search(log_text):
                continue
            run_results = parse_run_log(log_path)
        except (OSError, ValueError):
            continue
        attempted_dates.update(
            result.target_date
            for result in run_results
            if result.target_date is not None
        )
    return tuple(sorted(attempted_dates))


def _bookings_by_date_and_time(
    bookings: Iterable[ConfirmedBooking],
) -> dict[date, dict[str, list[ConfirmedBooking]]]:
    grouped: dict[date, dict[str, list[ConfirmedBooking]]] = {}
    for booking in bookings:
        grouped.setdefault(booking.booking_date, {}).setdefault(
            booking.start_time,
            [],
        ).append(booking)
    return grouped


def _format_slot_cell(
    bookings: Iterable[ConfirmedBooking],
    active_account_recipients: Mapping[str, str] | None = None,
) -> str:
    ordered_bookings = sorted(bookings, key=lambda booking: booking.court_number)
    if not ordered_bookings:
        return ""
    if active_account_recipients is None:
        court_numbers = sorted({booking.court_number for booking in ordered_bookings})
        return "Court " + " + ".join(str(court_number) for court_number in court_numbers)

    owner_indexes = {
        recipient.casefold(): account_index_for_label(label)
        for label, raw_recipient in active_account_recipients.items()
        if (recipient := normalize_booking_recipient(raw_recipient)) is not None
    }
    formatted_by_court: dict[int, str] = {}
    for booking in ordered_bookings:
        recipient = normalize_booking_recipient(booking.recipient)
        owner_index = (
            owner_indexes.get(recipient.casefold(), "none")
            if recipient is not None
            else "none"
        )
        formatted_by_court[booking.court_number] = (
            f"{booking.court_number}({owner_index})"
        )
    return "Court " + " + ".join(
        formatted_by_court[court_number]
        for court_number in sorted(formatted_by_court)
    )


def _time_as_minutes(start_time: str) -> int:
    parsed = datetime.strptime(start_time, "%H:%M")
    return parsed.hour * 60 + parsed.minute


def _join_with_and(parts: list[str]) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    if len(parts) == 2:
        return " and ".join(parts)
    return ", ".join(parts[:-1]) + f", and {parts[-1]}"


def _format_result_courts(court_numbers: Iterable[int]) -> str:
    ordered = sorted(set(court_numbers))
    if len(ordered) == 1:
        return f"Court {ordered[0]}"
    if len(ordered) == 2:
        return f"Court {ordered[0]} and {ordered[1]}"
    return "Court " + _join_with_and([str(number) for number in ordered])


def _has_multiple_courts_at_same_time(
    bookings: Iterable[ConfirmedBooking],
) -> bool:
    courts_by_time: dict[str, set[int]] = {}
    for booking in bookings:
        courts_by_time.setdefault(booking.start_time, set()).add(
            booking.court_number
        )
    return any(len(courts) > 1 for courts in courts_by_time.values())


def _booking_result_groups(
    bookings: Iterable[ConfirmedBooking],
) -> list[tuple[str, tuple[ConfirmedBooking, ...]]]:
    ordered = sorted(
        bookings,
        key=lambda booking: (booking.start_time, booking.court_number),
    )
    if _has_multiple_courts_at_same_time(ordered):
        bookings_by_time: dict[str, list[ConfirmedBooking]] = {}
        for booking in ordered:
            bookings_by_time.setdefault(booking.start_time, []).append(booking)
        return [
            (
                f"{start_time} at "
                f"{_format_result_courts(booking.court_number for booking in grouped)}",
                tuple(grouped),
            )
            for start_time, grouped in bookings_by_time.items()
        ]

    groups: list[tuple[str, tuple[ConfirmedBooking, ...]]] = []
    index = 0
    while index < len(ordered):
        group = [ordered[index]]
        next_index = index + 1
        while next_index < len(ordered):
            previous = group[-1]
            candidate = ordered[next_index]
            if (
                candidate.court_number != previous.court_number
                or _time_as_minutes(candidate.start_time)
                - _time_as_minutes(previous.start_time)
                != 60
            ):
                break
            group.append(candidate)
            next_index += 1

        if len(group) > 1:
            times_text = _join_with_and([booking.start_time for booking in group])
            phrase = f"{times_text} at Court {group[0].court_number}"
        else:
            booking = group[0]
            phrase = f"{booking.start_time} at Court {booking.court_number}"
        groups.append((phrase, tuple(group)))
        index = next_index

    return groups


def format_booking_result(bookings: Iterable[ConfirmedBooking]) -> str:
    phrases = [phrase for phrase, _ in _booking_result_groups(bookings)]
    return _join_with_and(phrases)


def _get_consecutive_times(start_times: Iterable[str]) -> set[str]:
    ordered_times = sorted(set(start_times), key=_time_as_minutes)
    consecutive: set[str] = set()
    for earlier_time, later_time in zip(ordered_times, ordered_times[1:]):
        if _time_as_minutes(later_time) - _time_as_minutes(earlier_time) == 60:
            consecutive.update((earlier_time, later_time))
    return consecutive


def _format_nonconsecutive_gap(
    earlier_time: str,
    later_time: str,
) -> str | None:
    gap_minutes = _time_as_minutes(later_time) - _time_as_minutes(earlier_time)
    if gap_minutes <= 60:
        return None
    hours, minutes = divmod(gap_minutes, 60)
    if minutes:
        return f"{hours}h {minutes}m gap"
    return f"{hours}h gap"


def format_booking_result_html(bookings: Iterable[ConfirmedBooking]) -> str:
    return _join_with_and(_format_booking_result_html_groups(bookings))


def _format_booking_result_html_groups(
    bookings: Iterable[ConfirmedBooking],
) -> list[str]:
    groups = _booking_result_groups(bookings)
    consecutive_times = _get_consecutive_times(
        booking.start_time
        for _, grouped_bookings in groups
        for booking in grouped_bookings
    )
    coloured_phrases: list[str] = []
    for phrase, grouped_bookings in groups:
        is_consecutive = any(
            booking.start_time in consecutive_times for booking in grouped_bookings
        )
        colour = "#e2f0d9" if is_consecutive else "#fff2cc"
        coloured_phrases.append(
            f'<span style="background:{colour};padding:3px 6px">'
            f"{html.escape(phrase)}</span>"
        )

    return coloured_phrases


def build_report(
    run_results: tuple[AccountRunResult, ...],
    confirmed_bookings: tuple[ConfirmedBooking, ...],
    report_date: date,
    timezone_name: str = DEFAULT_TIMEZONE,
    attempted_booking_dates: Iterable[date] = (),
    unverified_accounts: Iterable[str] = (),
    active_account_recipients: Mapping[str, str] | None = None,
    preference_forecast: Mapping[str, Iterable[str]] | None = None,
    preference_forecast_date: date | None = None,
) -> tuple[str, str, str]:
    confirmed_bookings = _latest_booking_per_account_and_date(confirmed_bookings)
    grouped = _bookings_by_date_and_time(confirmed_bookings)
    future_schedule_dates = [
        booking.booking_date
        for booking in confirmed_bookings
        if booking.booking_date >= report_date
    ]
    future_schedule_dates.extend(
        attempted_date
        for attempted_date in attempted_booking_dates
        if attempted_date >= report_date
    )
    future_schedule_dates.extend(
        result.target_date
        for result in run_results
        if result.target_date is not None and result.target_date >= report_date
    )
    latest_schedule_date = max(future_schedule_dates, default=report_date)
    subject = (
        f"[Badminton Booking Report] {report_date:%a %d %b} - "
        f"{latest_schedule_date:%a %d %b}"
    )
    schedule_dates = [
        report_date + timedelta(days=offset)
        for offset in range((latest_schedule_date - report_date).days + 1)
    ]
    times = tuple(
        sorted(
            {
                *REPORT_TIMES,
                *(preference_forecast or {}),
                *(
                    booking.start_time
                    for booking in confirmed_bookings
                    if booking.booking_date >= report_date
                    and booking.source == "live"
                ),
            },
            key=_time_as_minutes,
        )
    )

    today_bookings = sorted(
        (
            booking
            for booking in confirmed_bookings
            if booking.booking_date == report_date
        ),
        key=lambda booking: (booking.start_time, booking.court_number),
    )
    if today_bookings:
        if _has_multiple_courts_at_same_time(today_bookings):
            result_groups = _booking_result_groups(today_bookings)
            html_groups = _format_booking_result_html_groups(today_bookings)
            result_detail_lines = [
                f"{phrase}{',' if index < len(result_groups) - 1 else '.'}"
                for index, (phrase, _) in enumerate(result_groups)
            ]
            result_detail_html = "<br>".join(
                f"{phrase}{',' if index < len(html_groups) - 1 else '.'}"
                for index, phrase in enumerate(html_groups)
            )
        else:
            booking_text = format_booking_result(today_bookings)
            result_detail_lines = [f"{booking_text}."]
            result_detail_html = f"{format_booking_result_html(today_bookings)}."
    else:
        result_detail_lines = ["No slots are booked for today."]
        result_detail_html = (
            '<span style="background:#fff2cc;padding:3px 6px">'
            "No slots are booked for today.</span>"
        )
    result_prefix = "Today's playable slots are:"
    unverified_labels = tuple(dict.fromkeys(unverified_accounts))
    if unverified_labels:
        display_names = ", ".join(
            account_display_name(label) for label in unverified_labels
        )
        verification_notice = (
            f"Live verification was unavailable for {display_names}. "
            "Their slots are shown from local booking records and are unverified."
        )
        verification_notice_html = (
            '<p style="background:#fff2cc;padding:10px 12px">'
            f"{html.escape(verification_notice)}</p>"
        )
    else:
        verification_notice = ""
        verification_notice_html = ""

    plain_lines = [
        result_prefix,
        *result_detail_lines,
        "",
        *([verification_notice, ""] if verification_notice else []),
        "Playable Slots Summary",
        "",
    ]
    table_rows: list[str] = []
    forecast_table_row: str | None = None
    forecast_plain_line: str | None = None
    if preference_forecast is not None and preference_forecast_date is not None:
        forecast_cells: list[str] = []
        forecast_plain_slots: list[str] = []
        previous_time: str | None = None
        grey_by_count = {
            1: "#e5e7eb",
            2: "#cbd5e1",
            3: "#94a3b8",
        }
        for start_time in times:
            if previous_time is not None:
                gap_label = _format_nonconsecutive_gap(previous_time, start_time)
                if gap_label is not None:
                    forecast_cells.append(
                        '<td class="gap-column" style="width:21px;min-width:0;padding:0;'
                        'border-left:0;border-right:0;border-top:1px solid #bbb;'
                        'border-bottom:1px solid #bbb;text-align:center;'
                        'background:#edf1f5;color:#8b949d;font-size:8px">'
                        '⋯</td>'
                    )
            account_indexes = tuple(
                dict.fromkeys(preference_forecast.get(start_time, ()))
            )
            label = (
                f"{'/'.join(account_indexes)} prefer"
                if account_indexes
                else "—"
            )
            cell_colour = grey_by_count.get(
                min(len(account_indexes), 3),
                "#ffffff",
            )
            text_colour = "#17202a" if len(account_indexes) < 3 else "#0f172a"
            forecast_plain_slots.append(f"{start_time}: {label}")
            forecast_cells.append(
                f'<td class="slot-column" style="padding:8px;border:1px solid #bbb;text-align:center;'
                f'background:{cell_colour};color:{text_colour};font-weight:700">'
                f"{html.escape(label)}</td>"
            )
            previous_time = start_time
        forecast_plain_line = (
            f"Next booking preferences ({preference_forecast_date:%a %d %b}): "
            + " | ".join(forecast_plain_slots)
        )
        forecast_table_row = (
            '<tr class="forecast-row" style="border-top:3px solid #64748b">'
            '<td class="date-column coming-column" style="padding:8px;border:1px solid #bbb;'
            'font-weight:700;background:#f1f5f9">Coming slots<br>'
            f'<span style="color:#475569">'
            f"{preference_forecast_date:%a %d %b}</span></td>"
            + "".join(forecast_cells)
            + "</tr>"
        )
    for schedule_date in schedule_dates:
        by_time = grouped.get(schedule_date, {})
        consecutive_times = _get_consecutive_times(
            start_time for start_time in times if by_time.get(start_time)
        )
        plain_slots = []
        html_cells = []
        previous_time: str | None = None
        for start_time in times:
            if previous_time is not None:
                gap_label = _format_nonconsecutive_gap(
                    previous_time,
                    start_time,
                )
                if gap_label is not None:
                    html_cells.append(
                        '<td class="gap-column" style="width:21px;min-width:0;padding:0;'
                        'border-left:0;border-right:0;border-top:1px solid #bbb;'
                        'border-bottom:1px solid #bbb;text-align:center;'
                        'background:#edf1f5;color:#8b949d;font-size:8px">'
                        '⋯</td>'
                    )
            slot_bookings = by_time.get(start_time, [])
            formatted_slot = _format_slot_cell(
                slot_bookings,
                active_account_recipients,
            )
            plain_value = formatted_slot or "—"
            html_value = html.escape(formatted_slot) if formatted_slot else "—"
            if start_time in consecutive_times:
                cell_colour = "#e2f0d9"
            elif slot_bookings:
                cell_colour = "#fff2cc"
            else:
                cell_colour = "#ffffff"
            plain_slots.append(f"{start_time}: {plain_value}")
            html_cells.append(
                f'<td class="slot-column" style="padding:8px;border:1px solid #bbb;text-align:center;'
                f'background:{cell_colour}">{html_value}</td>'
            )
            previous_time = start_time

        plain_lines.append(
            f"{schedule_date:%a %d %b}: " + " | ".join(plain_slots)
        )
        table_rows.append(
            "<tr>"
            f'<td class="date-column" style="padding:8px;border:1px solid #bbb;white-space:nowrap">{schedule_date:%a %d %b}</td>'
            + "".join(html_cells)
            + "</tr>"
        )

    if forecast_plain_line is not None:
        plain_lines.append(forecast_plain_line)
    if forecast_table_row is not None:
        table_rows.append(forecast_table_row)

    header_cells: list[str] = []
    previous_time = None
    for start_time in times:
        if previous_time is not None:
            gap_label = _format_nonconsecutive_gap(previous_time, start_time)
            if gap_label is not None:
                header_cells.append(
                    '<th class="gap-column" style="width:21px;min-width:0;padding:2px 0;'
                    'border-left:0;border-right:0;border-top:1px solid #bbb;'
                    'border-bottom:1px solid #bbb;background:#edf1f5;'
                    'color:#66717c;font-size:8px;line-height:1.1;'
                    'white-space:nowrap">gap</th>'
                )
        header_cells.append(
            f'<th class="slot-column" style="padding:8px;border:1px solid #bbb">{start_time}</th>'
        )
        previous_time = start_time

    column_elements = ['<col class="date-column">']
    column_grid_tracks = ["11ch"]
    previous_time = None
    for start_time in times:
        if previous_time is not None and _format_nonconsecutive_gap(
            previous_time,
            start_time,
        ) is not None:
            column_elements.append('<col class="gap-column">')
            column_grid_tracks.append("minmax(0,.5fr)")
        column_elements.append('<col class="slot-column">')
        column_grid_tracks.append("minmax(0,1fr)")
        previous_time = start_time

    colour_legend = (
        "Consecutive slots are shown in green; encouraged slots are shown in yellow."
    )
    forecast_legend = (
        " Darker grey means more active accounts currently share that first preference."
        if preference_forecast is not None
        else ""
    )
    plain_lines.extend(("", colour_legend))
    if forecast_legend:
        plain_lines.append(forecast_legend.strip())
    html_body = (
        '<p style="font-size:20px;line-height:1.6">'
        f"{html.escape(result_prefix)}<br>{result_detail_html}</p>"
        + verification_notice_html
        + "<h2>Playable Slots Summary</h2>"
        '<table class="booking-summary-table" '
        f'style="--summary-grid-columns:{" ".join(column_grid_tracks)};'
        'border-collapse:collapse;'
        'font-family:Arial,sans-serif;font-size:14px">'
        '<colgroup>'
        + "".join(column_elements)
        + "</colgroup>"
        '<thead><tr style="background:#d9eaf7">'
        '<th class="date-column" style="padding:8px;border:1px solid #bbb">Date</th>'
        + "".join(header_cells)
        + "</tr></thead><tbody>"
        + "".join(table_rows)
        + "</tbody></table>"
        '<p style="margin:10px 0 0;font-family:Arial,sans-serif;font-size:12px;'
        'color:#555">'
        '<span style="background:#e2f0d9;padding:2px 5px">Green</span> indicates '
        'consecutive slots; '
        '<span style="background:#fff2cc;padding:2px 5px">yellow</span> indicates '
        "encouraged slots."
        + forecast_legend
        + "</p>"
    )
    return subject, "\n".join(plain_lines), html_body


def build_email_message(
    settings: EmailSettings,
    subject: str,
    plain_body: str,
    html_body: str,
) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = f"Badminton Slots <{settings.sender}>"
    message["To"] = ", ".join(settings.recipients)
    message.set_content(plain_body)
    message.add_alternative(html_body, subtype="html")
    return message


def send_booking_report(
    current_log_path: Path,
    logs_dir: Path,
    timezone_name: str,
    logger: logging.Logger,
    recipients_override: Iterable[str] | None = None,
    active_account_recipients: Mapping[str, str] | None = None,
) -> None:
    settings = load_email_settings()
    if recipients_override is not None:
        if isinstance(recipients_override, str):
            raw_recipients = (recipients_override,)
        else:
            raw_recipients = tuple(recipients_override)
        override_recipients: list[str] = []
        seen_recipients: set[str] = set()
        for raw_recipient in raw_recipients:
            recipient = raw_recipient.strip()
            normalized_recipient = recipient.casefold()
            if not recipient or normalized_recipient in seen_recipients:
                continue
            if "\r" in recipient or "\n" in recipient or "@" not in recipient:
                raise ValueError(f"Invalid booking-report recipient: {recipient!r}")
            override_recipients.append(recipient)
            seen_recipients.add(normalized_recipient)
        if not override_recipients:
            raise ValueError("Booking-report recipient override cannot be empty")
        settings = replace(settings, recipients=tuple(override_recipients))
    manual_bookings_path = logs_dir.parent / MANUAL_BOOKINGS_FILENAME
    manual_bookings = load_manual_bookings(manual_bookings_path)
    run_results = apply_manual_bookings_to_run_results(
        parse_run_log(current_log_path),
        manual_bookings,
    )
    confirmed_bookings = collect_confirmed_bookings(
        logs_dir,
        manual_bookings_path=manual_bookings_path,
    )
    attempted_booking_dates = collect_attempted_booking_dates(logs_dir)
    report_date = datetime.now(ZoneInfo(timezone_name)).date()
    from booking_live import STATE_FILENAME, load_snapshot, reconcile_bookings
    from booking_optouts import load_booking_date_opt_outs

    try:
        live_snapshot = load_snapshot(logs_dir.parent / STATE_FILENAME)
    except ValueError as exc:
        logger.warning("Ignoring unreadable live-booking state: %s", exc)
        live_snapshot = None
    reconciliation = reconcile_bookings(
        confirmed_bookings,
        live_snapshot,
        report_date,
        load_booking_date_opt_outs(logs_dir.parent / ".booking_date_optouts.json"),
    )
    subject, plain_body, html_body = build_report(
        run_results,
        reconciliation.bookings,
        report_date,
        timezone_name,
        attempted_booking_dates=attempted_booking_dates,
        unverified_accounts=reconciliation.unverified_accounts,
        active_account_recipients=active_account_recipients,
    )

    message = build_email_message(
        settings,
        subject,
        plain_body,
        html_body,
    )

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(
        settings.smtp_host,
        settings.smtp_port,
        timeout=20,
        context=context,
    ) as server:
        server.login(settings.sender, settings.password)
        refused_recipients = server.send_message(message)
        if refused_recipients:
            refused = ", ".join(sorted(refused_recipients))
            raise RuntimeError(
                f"SMTP refused booking-report recipients: {refused}"
            )
    logger.info(
        "Booking report email sent successfully to %s",
        ", ".join(settings.recipients),
    )
