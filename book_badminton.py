from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import sys
import tempfile
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from typing import Callable, Iterable, Sequence
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from booking_accounts import account_slot_by_key, account_slot_by_label, account_slots
from booking_attempt_records import (
    BookingAttemptRecord,
    relative_screenshot_path,
    save_booking_attempt_record,
)
from booking_email import (
    ConfirmedBooking,
    collect_confirmed_bookings,
    normalize_booking_recipient,
)
from booking_optouts import (
    BookingDateOptOut,
    account_has_booking_date_opt_out,
    load_booking_date_opt_outs,
)

DEFAULT_BOOKING_URL = "https://soton.gladstonego.cloud/account"
DEFAULT_LOGIN_PATH = "/auth/login"
# The site relabelled its submit button from "Login" to "Log In" on 2026-12-07.
# Accept any spelling of "log in" / "sign in" so a cosmetic relabel cannot stall
# every booking run; the SSO button ("Microsoft Account") must not match.
LOGIN_SUBMIT_BUTTON_NAME_PATTERN = re.compile(
    r"^\s*(?:log|sign)\s*-?\s*in\s*$",
    re.IGNORECASE,
)
DEFAULT_TIMEZONE = "Europe/London"
BADMINTON_ACTIVITY_ID = "HIFCASBADM1"
DIRECT_CALENDAR_TIMEOUT_MS = 15_000
PROJECT_DIR = Path(__file__).resolve().parent
ENV_FILE = PROJECT_DIR / ".env"
LOGS_DIR = PROJECT_DIR / "logs"
SCREENSHOTS_DIR = PROJECT_DIR / "screenshots"
LIVE_BOOKING_STATE_FILE = PROJECT_DIR / "live_booking_state.json"
LOGIN_REJECTION_STATE_FILE = PROJECT_DIR / ".login_rejections.json"
# A rejected username/password pair is not retried for this long, so a changed or
# locked password cannot pile up failed logins across the day's scheduled runs.
LOGIN_REJECTION_BLOCK_HOURS = 24
BLOCKER_PATTERNS = (
    "captcha",
    "forbidden",
    "access denied",
    "multi-factor",
    "two-factor",
    "rate limit",
    "too many requests",
    "verify you are human",
)
AUTHENTICATION_FAILURE_PATTERNS = (
    "invalid email or password",
    "incorrect email or password",
    "invalid username or password",
    "login failed",
    "credentials are incorrect",
    "account is locked",
)
MIDNIGHT_PREWARM_WINDOW_SECONDS = 120
# A normal run takes 1-3 minutes. The soft limit cancels the run cleanly; the
# hard limit kills the process if cleanup itself hangs, so the cron flock is
# always released before the next scheduled run.
RUN_TIME_LIMIT_SECONDS = 20 * 60
HARD_EXIT_GRACE_SECONDS = 2 * 60
RETRY_RELEASE_TIMES = ("08:00", "16:00")
MAX_ACCOUNT_SESSION_ATTEMPTS = 3
ACCOUNT_RETRY_DELAY_SECONDS = 2
COORDINATION_WAIT_TIMEOUT_SECONDS = 5
ACCOUNT_PRIORITY_WAIT_TIMEOUT_SECONDS = 30
ACCOUNT_A_KEY = "account_a"
ACCOUNT_B_KEY = "account_b"
ACCOUNT_C_KEY = "account_c"
ACCOUNT_A_LABEL = "账号A"
ACCOUNT_B_LABEL = "账号B"
ACCOUNT_C_LABEL = "账号C"
TARGET_BOOKING_TIMES = (
    "15:00",
    "16:00",
    "17:00",
    "18:00",
    "19:00",
    "20:00",
    "21:00",
)
# The normal plan is centred on 15:00–21:00, but an account owner may opt into
# another whole-hour session through the control page.
BOOKING_TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):00$")


def is_supported_booking_time(value: str) -> bool:
    """Return whether *value* is a valid whole-hour calendar start time."""

    return bool(BOOKING_TIME_PATTERN.fullmatch(value.strip()))


ALL_BOOKING_WEEKDAYS = tuple(range(7))
WEEKDAY_ENV_SUFFIXES = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
ACCOUNT_PRIMARY_TIMES = {
    ACCOUNT_A_KEY: "18:00",
    ACCOUNT_B_KEY: "18:00",
    ACCOUNT_C_KEY: "17:00",
}
FALLBACK_TIMES = ("19:00", "16:00", "15:00")
EXTENDED_FALLBACK_TIMES = ("16:00", "20:00", "15:00", "21:00")
ACCOUNT_ATTEMPT_TIMES = {
    account_key: tuple(
        dict.fromkeys((primary_time, *FALLBACK_TIMES, *EXTENDED_FALLBACK_TIMES))
    )
    for account_key, primary_time in ACCOUNT_PRIMARY_TIMES.items()
}
SUCCESSFUL_BOOKING_OUTCOMES = {"confirmed", "dry-run"}
BASKET_ITEM_ADDED_TEXT = "added to basket"
BASKET_SLOT_CONFLICT_TEXT = "you already have a booking for this slot in your basket"
LEASE_CREATION_ERROR_TEXT = "activity-calendar.errors.create-lease"
OVERBOOKING_ERROR_TEXT = (
    "activity-over-booking.errors.over-booking-error-shown"
)
# The site used to render the raw translation key next to the message; match
# the translated message too in case the key stops being rendered.
LEASE_CREATION_ERROR_MESSAGE = (
    "unable to add booking to basket. this resource may no longer be available"
)
OVERBOOKING_ERROR_MESSAGE = "it looks like this space may no longer be available"
# Shown in the slot panel instead of "Book Now" when the account already has a
# booking that overlaps this slot (ACTIVITY-SLOT.BOOKING-OVERLAPS). The site
# does not block a different hour on the same date, so that is enforced here.
BOOKING_OVERLAP_TEXT = "you already have a booking at this time"


@dataclass(frozen=True)
class SlotPreference:
    start_time: str
    court_number: int

    @property
    def label(self) -> str:
        return f"{self.start_time} Jubilee Court {self.court_number}"


@dataclass(frozen=True)
class BookingAccountConfig:
    key: str
    label: str
    username: str
    password: str
    search_window_times: tuple[str, ...]
    court_priority: tuple[int, ...]
    primary_time: str | None = None
    booking_weekdays: tuple[int, ...] = ALL_BOOKING_WEEKDAYS
    time_priority: tuple[str, ...] = ()
    weekday_time_priorities: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class AppConfig:
    booking_url: str
    timezone_name: str
    headless: bool
    dry_run: bool
    debug_pause_seconds: int
    target_date_override: str | None
    accounts: tuple[BookingAccountConfig, ...]
    fallback_times: tuple[str, ...] = FALLBACK_TIMES


@dataclass(frozen=True)
class BookingAttemptResult:
    slot: SlotPreference
    outcome: str


@dataclass
class BookingCoordinator:
    target_date: date
    release_at: datetime | None = None
    phase_selections: dict[tuple[str, str], SlotPreference | None] = field(
        default_factory=dict
    )
    phase_selection_ready: dict[tuple[str, str], asyncio.Event] = field(
        default_factory=dict
    )
    slot_claim_owners: dict[SlotPreference, str] = field(default_factory=dict)
    active_phase_times: dict[str, str] = field(default_factory=dict)
    fallback_time_owners: dict[str, set[str]] = field(default_factory=dict)


@dataclass
class AccountRunProgress:
    completed_times: set[str] = field(default_factory=set)
    attempted_times: list[str] = field(default_factory=list)
    pending_basket_slot: SlotPreference | None = None
    first_preference_screenshot: Path | None = None
    final_result: BookingAttemptResult | None = None
    terminal_detail: str = "No enabled preferred slot was available for this date."


class AccountLoggerAdapter(logging.LoggerAdapter):
    def process(self, msg: str, kwargs: dict[str, object]) -> tuple[str, dict[str, object]]:
        return f"[{self.extra['account_label']}] {msg}", kwargs


class BasketRecoveryError(RuntimeError):
    """Raised when a submitted slot needs another session to finish checkout."""

    def __init__(
        self,
        message: str,
        *,
        slot: SlotPreference | None = None,
    ) -> None:
        super().__init__(message)
        self.slot = slot


class AccessBlockerError(RuntimeError):
    """Raised for anti-automation or account-protection pages that must not be retried."""


class AuthenticationError(RuntimeError):
    """Raised when the site explicitly rejects an account login."""


class ExistingBookingError(RuntimeError):
    """The site says the account already holds a booking at this time that day.

    The account must keep at most one slot per date, so the run stops for it
    instead of trying another hour or logging in again.
    """


class TargetDateValidationError(RuntimeError):
    """Raised when the calendar page cannot be tied to the requested date."""


def parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Unsupported boolean value: {value!r}")


def parse_csv_strings(value: str | None, default: Sequence[str]) -> tuple[str, ...]:
    if not value:
        return tuple(default)
    return tuple(part.strip() for part in value.split(",") if part.strip())


def parse_csv_ints(value: str | None, default: Sequence[int]) -> tuple[int, ...]:
    if not value:
        return tuple(default)
    return tuple(int(part.strip()) for part in value.split(",") if part.strip())


def parse_optional_csv_strings(
    value: str | None,
    default: Sequence[str],
) -> tuple[str, ...]:
    """Preserve an explicitly empty selection while defaulting a missing setting."""

    if value is None:
        return tuple(default)
    return tuple(part.strip() for part in value.split(",") if part.strip())


def parse_booking_weekdays(
    value: str | None,
    default: Sequence[int] = ALL_BOOKING_WEEKDAYS,
) -> tuple[int, ...]:
    if value is None:
        return tuple(default)
    parsed = tuple(
        int(part.strip())
        for part in value.split(",")
        if part.strip()
    )
    if len(set(parsed)) != len(parsed) or any(day not in ALL_BOOKING_WEEKDAYS for day in parsed):
        raise ValueError("Booking weekdays must be unique values from 0 (Monday) to 6 (Sunday)")
    return parsed


def parse_optional_int(value: str | None, default: int = 0) -> int:
    if value is None or not value.strip():
        return default
    parsed = int(value.strip())
    return max(parsed, 0)


def normalize_visible_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().lower()


def sort_clock_times(times: Sequence[str]) -> list[str]:
    return sorted(dict.fromkeys(time.strip() for time in times if time.strip()), key=lambda value: datetime.strptime(value, "%H:%M"))


def build_preferred_starting_from_labels(preferred_times: Sequence[str]) -> list[str]:
    return [normalize_visible_text(f"From {time_value}") for time_value in sort_clock_times(preferred_times)]


def build_preferred_starting_from_display_label(preferred_times: Sequence[str]) -> str:
    sorted_times = sort_clock_times(preferred_times)
    if sorted_times:
        return f"From {sorted_times[0]}"
    return "From 0:00"


def pick_starting_from_select_value(
    options: Sequence[tuple[str, str, bool]],
    preferred_times: Sequence[str] = (),
) -> str | None:
    first_enabled_value: str | None = None
    desired_labels = build_preferred_starting_from_labels(preferred_times)
    normalized_to_value: dict[str, str] = {}

    for value, label, disabled in options:
        if disabled:
            continue

        normalized_label = normalize_visible_text(label or value)
        if not normalized_label:
            continue
        if normalized_label in {"starting from", "select", "please select", "choose"}:
            continue

        if first_enabled_value is None:
            first_enabled_value = value

        normalized_to_value.setdefault(normalized_label, value)

    for desired_label in desired_labels:
        if desired_label in normalized_to_value:
            return normalized_to_value[desired_label]

    for zero_label in ("starting now", "from 0:00", "from 00:00", "0:00", "00:00"):
        if zero_label in normalized_to_value:
            return normalized_to_value[zero_label]

    return first_enabled_value


def compute_target_date(
    now: datetime | None = None,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> date:
    zone = ZoneInfo(timezone_name)
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    local_now = reference.astimezone(zone)
    return local_now.date() + timedelta(days=8)


def get_local_now(
    timezone_name: str = DEFAULT_TIMEZONE,
    now: datetime | None = None,
) -> datetime:
    zone = ZoneInfo(timezone_name)
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return reference.astimezone(zone)


def seconds_until_next_local_midnight(
    timezone_name: str = DEFAULT_TIMEZONE,
    now: datetime | None = None,
) -> float:
    local_now = get_local_now(timezone_name, now=now)
    next_midnight = datetime.combine(
        local_now.date() + timedelta(days=1),
        datetime.min.time(),
        tzinfo=local_now.tzinfo,
    )
    return max((next_midnight - local_now).total_seconds(), 0.0)


def should_use_midnight_prewarm(
    timezone_name: str,
    target_date_override: str | None,
    now: datetime | None = None,
    prewarm_window_seconds: int = MIDNIGHT_PREWARM_WINDOW_SECONDS,
) -> bool:
    if target_date_override:
        return False
    seconds_until_midnight = seconds_until_next_local_midnight(timezone_name, now=now)
    return 0 < seconds_until_midnight <= prewarm_window_seconds


def next_retry_release_at(
    timezone_name: str = DEFAULT_TIMEZONE,
    now: datetime | None = None,
    prewarm_window_seconds: int = MIDNIGHT_PREWARM_WINDOW_SECONDS,
) -> datetime | None:
    """Return an imminent 08:00/16:00 release boundary for retry prewarming."""

    local_now = get_local_now(timezone_name, now=now)
    for release_time in RETRY_RELEASE_TIMES:
        parsed_time = datetime.strptime(release_time, "%H:%M").time()
        candidate = datetime.combine(
            local_now.date(),
            parsed_time,
            tzinfo=local_now.tzinfo,
        )
        seconds_until_release = (candidate - local_now).total_seconds()
        if 0 < seconds_until_release <= prewarm_window_seconds:
            return candidate
    return None


def compute_target_date_after_next_local_midnight(
    timezone_name: str = DEFAULT_TIMEZONE,
    now: datetime | None = None,
) -> date:
    local_now = get_local_now(timezone_name, now=now)
    next_midnight = datetime.combine(
        local_now.date() + timedelta(days=1),
        datetime.min.time(),
        tzinfo=local_now.tzinfo,
    )
    return compute_target_date(now=next_midnight, timezone_name=timezone_name)


def parse_target_date_override(value: str | None) -> date | None:
    if value is None or not value.strip():
        return None

    normalized = value.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(normalized, fmt).date()
        except ValueError:
            continue

    raise ValueError(
        "TARGET_DATE_OVERRIDE must be in YYYY-MM-DD or DD/MM/YYYY format"
    )


def resolve_target_date(
    timezone_name: str,
    target_date_override: str | None = None,
    now: datetime | None = None,
) -> tuple[date, bool]:
    override_date = parse_target_date_override(target_date_override)
    if override_date is not None:
        return override_date, True
    return compute_target_date(now=now, timezone_name=timezone_name), False


def format_date_for_site(target_date: date) -> str:
    return target_date.strftime("%d/%m/%Y")


def format_time_for_button_label(start_time: str) -> str:
    parsed = datetime.strptime(start_time, "%H:%M")
    return parsed.strftime("%I:%M %p").lstrip("0")


def format_slot_time_range(start_time: str) -> str:
    parsed = datetime.strptime(start_time, "%H:%M")
    end_time = parsed + timedelta(hours=1)
    return f"{parsed.strftime('%H:%M')} - {end_time.strftime('%H:%M')}"


def format_ordinal_day(day_number: int) -> str:
    if 10 <= day_number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day_number % 10, "th")
    return f"{day_number}{suffix}"


def build_available_spaces_button_pattern(target_date: date) -> re.Pattern[str]:
    weekday = target_date.strftime("%a")
    ordinal_day = format_ordinal_day(target_date.day)
    month_name = target_date.strftime("%B")
    return re.compile(
        rf"Badminton\s+starts\s+on\s*{weekday}\s*,?\s*{ordinal_day}\s+{month_name},?\s+at\s+"
        # 12-hour "3:00 PM" before 2026-12-07, 24-hour "15:00" since.
        rf"\d{{1,2}}:\d{{2}}(?:\s*[AP]M)?:\s*See\s+available\s+spaces",
        re.IGNORECASE,
    )


def calendar_activity_date_from_url(
    calendar_url: str,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> date:
    activity_dates = parse_qs(urlsplit(calendar_url).query).get("activityDate", [])
    if len(activity_dates) != 1 or not activity_dates[0].strip():
        raise TargetDateValidationError(
            "The available-spaces URL did not contain exactly one activityDate."
        )

    raw_value = activity_dates[0].strip()
    if raw_value.endswith(("Z", "z")):
        raw_value = f"{raw_value[:-1]}+00:00"
    try:
        activity_datetime = datetime.fromisoformat(raw_value)
    except ValueError as exc:
        raise TargetDateValidationError(
            f"The calendar activityDate was not a valid ISO timestamp: {activity_dates[0]!r}."
        ) from exc
    if activity_datetime.tzinfo is None:
        raise TargetDateValidationError(
            "The calendar activityDate did not include a timezone offset."
        )
    return activity_datetime.astimezone(ZoneInfo(timezone_name)).date()


def validate_calendar_target_date(
    calendar_url: str,
    target_date: date,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> None:
    actual_date = calendar_activity_date_from_url(calendar_url, timezone_name)
    if actual_date != target_date:
        raise TargetDateValidationError(
            "The available-spaces calendar date did not match the requested date: "
            f"expected {target_date.isoformat()}, found {actual_date.isoformat()}."
        )


def flexible_spaces(literal: str) -> str:
    """Regex for a literal where any run of whitespace may vary."""

    return r"\s+".join(re.escape(part) for part in literal.split())


def build_slot_button_pattern(slot: SlotPreference) -> re.Pattern[str]:
    button_time = format_time_for_button_label(slot.start_time)
    # The site labels slots "at 3:00 PM" (older) or "at  15:00" (since 2026-12-07);
    # match either directly so the slower card-scan fallback is not needed.
    return re.compile(
        rf"Book\s+now:\s*for\s+Jubilee\s+Court\s+{slot.court_number}\s+at\s+"
        rf"(?:{flexible_spaces(button_time)}|{re.escape(slot.start_time)})\b",
        re.IGNORECASE,
    )


def build_slot_card_pattern(slot: SlotPreference) -> re.Pattern[str]:
    time_range = format_slot_time_range(slot.start_time)
    return re.compile(
        rf"Jubilee\s+Court\s+{slot.court_number}\b.*{flexible_spaces(time_range)}|"
        rf"{flexible_spaces(time_range)}.*Jubilee\s+Court\s+{slot.court_number}\b",
        re.IGNORECASE | re.DOTALL,
    )


def slot_card_text_matches(card_text: str, slot: SlotPreference) -> bool:
    normalized = normalize_visible_text(card_text)
    if not normalized:
        return False

    court_label = normalize_visible_text(f"Jubilee Court {slot.court_number}")
    time_range = normalize_visible_text(format_slot_time_range(slot.start_time))
    return court_label in normalized and time_range in normalized


def build_final_confirmation_pattern() -> re.Pattern[str]:
    return re.compile(r"^\s*Book\s+Badminton\s+for\s+£\s*0\.00\s+at", re.IGNORECASE)


# Until 2026-12-07 the slot panel's submit button was named
# "Book Badminton for £0.00 at ...". The redesign labels it "Book Now" and moves
# that sentence into its aria-describedby text; the element id is unchanged.
FINAL_BOOK_BUTTON_SELECTOR = "#add-to-basket-btn, [data-qa-id='add-to-basket-btn']"
PRICE_PATTERN = re.compile(r"£\s*(\d+(?:\.\d{1,2})?)")


def nonzero_prices_in_text(text: str) -> list[str]:
    return [amount for amount in PRICE_PATTERN.findall(text) if float(amount) > 0]


def derive_login_url(booking_url: str) -> str:
    if "/account" in booking_url:
        return booking_url.replace("/account", DEFAULT_LOGIN_PATH)
    return booking_url.rstrip("/") + DEFAULT_LOGIN_PATH


def derive_site_url(reference_url: str, path: str) -> str:
    parsed_url = urlsplit(reference_url)
    if not parsed_url.scheme or not parsed_url.netloc:
        raise ValueError(f"Cannot derive a site URL from {reference_url!r}.")
    return f"{parsed_url.scheme}://{parsed_url.netloc}/{path.lstrip('/')}"


def is_book_page_url(url: str) -> bool:
    return "/book" in url.lower()


def post_login_success_detected(
    current_url: str,
    activity_form_visible: bool,
    make_booking_visible: bool,
    book_nav_visible: bool,
) -> bool:
    return any(
        (
            is_book_page_url(current_url),
            activity_form_visible,
            make_booking_visible,
            book_nav_visible,
        )
    )


def build_slot_priority(
    preferred_times: Iterable[str],
    preferred_courts: Iterable[int],
) -> list[SlotPreference]:
    slots: list[SlotPreference] = []
    seen: set[tuple[str, int]] = set()
    for start_time in preferred_times:
        normalized_time = start_time.strip()
        for court_number in preferred_courts:
            key = (normalized_time, int(court_number))
            if key in seen:
                continue
            seen.add(key)
            slots.append(SlotPreference(*key))
    return slots


def build_account_slot_priority(
    account: BookingAccountConfig,
    preferred_times: Sequence[str],
) -> list[SlotPreference]:
    return build_slot_priority(preferred_times, account.court_priority)


def pick_best_available_slot(
    available_slot_labels: Iterable[str],
    preferences: Sequence[SlotPreference],
) -> SlotPreference | None:
    available = {label.strip().lower() for label in available_slot_labels}
    for slot in preferences:
        if slot.label.lower() in available:
            return slot
    return None


def booking_attempt_succeeded(result: BookingAttemptResult | None) -> bool:
    return result is not None and result.outcome in SUCCESSFUL_BOOKING_OUTCOMES


def get_account_attempt_times(account_key: str) -> tuple[str, ...]:
    primary_time = get_account_primary_time(account_key)
    return tuple(
        dict.fromkeys((primary_time, *FALLBACK_TIMES, *EXTENDED_FALLBACK_TIMES))
    )


def get_account_primary_time(
    account: str | BookingAccountConfig,
) -> str:
    if isinstance(account, BookingAccountConfig):
        if account.primary_time is not None:
            return account.primary_time
        account_key = account.key
    else:
        account_key = account
    if account_key in ACCOUNT_PRIMARY_TIMES:
        return ACCOUNT_PRIMARY_TIMES[account_key]
    slot = account_slot_by_key(account_key, os.environ)
    if slot is None:
        raise ValueError(f"Unsupported account key: {account_key}")
    return slot.default_primary_time


def get_required_search_window_times(account_key: str) -> tuple[str, ...]:
    get_account_primary_time(account_key)
    return TARGET_BOOKING_TIMES


def build_search_window_times(
    account_key: str,
    configured_times: Sequence[str],
) -> tuple[str, ...]:
    merged_times = list(configured_times) + list(get_required_search_window_times(account_key))
    return tuple(sort_clock_times(merged_times))


def build_default_time_priority(
    primary_time: str,
    fallback_times: Sequence[str],
) -> tuple[str, ...]:
    """Translate the established primary/fallback behavior into an editable order."""

    return tuple(dict.fromkeys((primary_time, *fallback_times)))


def load_weekday_time_priorities(
    environment_base: str,
    booking_weekdays: Sequence[int],
    default_priority: Sequence[str],
) -> tuple[tuple[str, ...], ...]:
    priorities: list[tuple[str, ...]] = []
    for weekday, suffix in enumerate(WEEKDAY_ENV_SUFFIXES):
        raw_value = os.getenv(f"{environment_base}_{suffix}")
        if raw_value is None:
            # Keep an editable priority even for an inactive weekday. Runtime
            # scheduling is gated independently by booking_weekdays.
            priorities.append(tuple(default_priority))
        else:
            priorities.append(parse_optional_csv_strings(raw_value, ()))
    return tuple(priorities)


def booking_confirmation_detected(current_url: str, body_text: str) -> bool:
    normalized_url = current_url.lower()
    normalized_text = " ".join(body_text.split()).lower()

    has_heading = "booking confirmed" in normalized_text
    has_reference = "booking ref:" in normalized_text or "booking reference" in normalized_text
    has_receipt_message = "booking confirmation and receipt has been sent" in normalized_text
    has_follow_up_action = "make another booking" in normalized_text
    has_confirmation_url = any(
        fragment in normalized_url
        for fragment in ("/confirmation", "/receipt", "/complete", "/success")
    )

    if has_heading and (has_reference or has_receipt_message or has_follow_up_action):
        return True

    if has_confirmation_url and (has_reference or has_receipt_message):
        return True

    return False


def basket_item_added_detected(body_text: str) -> bool:
    return BASKET_ITEM_ADDED_TEXT in " ".join(body_text.split()).lower()


def booking_overlap_detected(body_text: str) -> bool:
    return BOOKING_OVERLAP_TEXT in " ".join(body_text.split()).lower()


def basket_slot_conflict_detected(body_text: str) -> bool:
    return BASKET_SLOT_CONFLICT_TEXT in " ".join(body_text.split()).lower()


def lease_creation_error_count(body_text: str) -> int:
    """Count the site's explicit temporary-reservation failure marker."""

    normalized = " ".join(body_text.split()).lower()
    return max(
        normalized.count(LEASE_CREATION_ERROR_TEXT),
        normalized.count(LEASE_CREATION_ERROR_MESSAGE),
    )


def overbooking_error_count(body_text: str) -> int:
    """Count the site's explicit final overbooking-rejection marker."""

    normalized = " ".join(body_text.split()).lower()
    return max(
        normalized.count(OVERBOOKING_ERROR_TEXT),
        normalized.count(OVERBOOKING_ERROR_MESSAGE),
    )


def basket_contains_expected_slot(
    basket_item_text: str,
    slot: SlotPreference,
    target_date: date,
) -> bool:
    normalized_text = re.sub(
        r"[^a-z0-9]+",
        " ",
        normalize_visible_text(basket_item_text).lower(),
    ).strip()
    court_label = f"jubilee court {slot.court_number}"
    time_range = re.sub(
        r"[^a-z0-9]+",
        " ",
        format_slot_time_range(slot.start_time).lower(),
    ).strip()
    date_label = (
        f"{target_date:%a} {target_date.day} {target_date:%B} {target_date.year}"
    ).lower()
    return all(
        expected in normalized_text
        for expected in ("badminton", court_label, time_range, date_label)
    )


def build_account_config(
    *,
    key: str,
    label: str,
    username: str,
    password: str,
    search_window_times: Sequence[str],
    court_priority: Sequence[int],
    primary_time: str | None = None,
    booking_weekdays: Sequence[int] = ALL_BOOKING_WEEKDAYS,
    time_priority: Sequence[str] = (),
    weekday_time_priorities: Sequence[Sequence[str]] = (),
) -> BookingAccountConfig:
    normalized_username = username.strip()
    normalized_password = password.strip()
    if not normalized_username:
        raise ValueError(f"{label} username is required in .env")
    if not normalized_password:
        raise ValueError(f"{label} password is required in .env")
    normalized_primary_time = primary_time or get_account_primary_time(key)
    if not is_supported_booking_time(normalized_primary_time):
        raise ValueError(
            f"{label} primary booking time must be a whole-hour value such as 14:00"
        )
    normalized_weekdays = tuple(booking_weekdays)
    if len(set(normalized_weekdays)) != len(normalized_weekdays) or any(
        day not in ALL_BOOKING_WEEKDAYS for day in normalized_weekdays
    ):
        raise ValueError(f"{label} booking weekdays are invalid")
    normalized_time_priority = tuple(time_priority)
    if len(set(normalized_time_priority)) != len(normalized_time_priority):
        raise ValueError(f"{label} booking time priority must not contain duplicates")
    invalid_times = [
        value for value in normalized_time_priority if not is_supported_booking_time(value)
    ]
    if invalid_times:
        raise ValueError(
            f"{label} booking time priority contains unsupported values: "
            + ", ".join(invalid_times)
        )
    if weekday_time_priorities:
        normalized_weekday_priorities = tuple(
            tuple(priority) for priority in weekday_time_priorities
        )
        if len(normalized_weekday_priorities) != len(ALL_BOOKING_WEEKDAYS):
            raise ValueError(f"{label} weekday priorities must contain seven rows")
    else:
        normalized_weekday_priorities = tuple(
            normalized_time_priority if weekday in normalized_weekdays else ()
            for weekday in ALL_BOOKING_WEEKDAYS
        )
    for priority in normalized_weekday_priorities:
        if len(set(priority)) != len(priority):
            raise ValueError(f"{label} weekday time priority contains duplicates")
        invalid_weekday_times = [
            value for value in priority if not is_supported_booking_time(value)
        ]
        if invalid_weekday_times:
            raise ValueError(
                f"{label} weekday time priority contains unsupported values: "
                + ", ".join(invalid_weekday_times)
            )

    return BookingAccountConfig(
        key=key,
        label=label,
        username=normalized_username,
        password=normalized_password,
        search_window_times=build_search_window_times(key, search_window_times),
        court_priority=tuple(court_priority),
        primary_time=normalized_primary_time,
        booking_weekdays=normalized_weekdays,
        time_priority=normalized_time_priority,
        weekday_time_priorities=normalized_weekday_priorities,
    )


def load_config() -> AppConfig:
    load_dotenv(dotenv_path=ENV_FILE)
    booking_url = os.getenv("BOOKING_URL", DEFAULT_BOOKING_URL).strip() or DEFAULT_BOOKING_URL
    timezone_name = os.getenv("TIMEZONE", DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    headless = parse_bool(os.getenv("HEADLESS"), default=False)
    dry_run = parse_bool(os.getenv("DRY_RUN"), default=True)
    debug_pause_seconds = parse_optional_int(os.getenv("DEBUG_PAUSE_SECONDS"), default=0)
    target_date_override = os.getenv("TARGET_DATE_OVERRIDE", "").strip() or None
    fallback_times_value = os.getenv("BOOKING_FALLBACK_TIMES")
    if fallback_times_value is None:
        fallback_times = FALLBACK_TIMES
    else:
        fallback_times = tuple(
            value
            for value in parse_csv_strings(fallback_times_value, default=())
            if value
        )
        invalid_fallback_times = [
            value for value in fallback_times if not is_supported_booking_time(value)
        ]
        if invalid_fallback_times:
            raise ValueError(
                "BOOKING_FALLBACK_TIMES contains unsupported values: "
                + ", ".join(invalid_fallback_times)
            )
        if len(set(fallback_times)) != len(fallback_times):
            raise ValueError("BOOKING_FALLBACK_TIMES must not contain duplicates")
    accounts: list[BookingAccountConfig] = []
    for slot in account_slots(os.environ):
        username = os.getenv(slot.username_name, "")
        password = os.getenv(slot.password_name, "")
        enabled_default = (
            True if slot.position == 0 else bool(username.strip() or password.strip())
        )
        if not parse_bool(os.getenv(slot.enabled_name), default=enabled_default):
            continue
        primary_time = (
            os.getenv(slot.primary_time_name, "").strip()
            or slot.default_primary_time
        )
        weekdays = parse_booking_weekdays(os.getenv(slot.weekdays_name))
        priority = parse_optional_csv_strings(
            os.getenv(slot.time_priority_name),
            build_default_time_priority(primary_time, fallback_times),
        )
        accounts.append(
            build_account_config(
                key=slot.key,
                label=slot.account_label,
                username=username,
                password=password,
                search_window_times=parse_csv_strings(
                    os.getenv(slot.search_times_name),
                    default=get_account_attempt_times(slot.key),
                ),
                court_priority=parse_csv_ints(
                    os.getenv(slot.court_order_name),
                    default=slot.default_court_order,
                ),
                primary_time=primary_time,
                booking_weekdays=weekdays,
                time_priority=priority,
                weekday_time_priorities=load_weekday_time_priorities(
                    slot.time_priority_name,
                    weekdays,
                    priority,
                ),
            )
        )

    return AppConfig(
        booking_url=booking_url,
        timezone_name=timezone_name,
        headless=headless,
        dry_run=dry_run,
        debug_pause_seconds=debug_pause_seconds,
        target_date_override=target_date_override,
        accounts=tuple(accounts),
        fallback_times=fallback_times,
    )


def setup_logging(timezone_name: str) -> tuple[logging.Logger, Path]:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

    run_stamp = datetime.now(ZoneInfo(timezone_name)).strftime("%Y%m%d-%H%M%S")
    log_path = LOGS_DIR / f"book-badminton-{run_stamp}.log"

    logger = logging.getLogger("book_badminton")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False

    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03d | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    return logger, log_path


def sanitize_filename(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-") or "screenshot"


async def save_failure_screenshot(
    page: Page | None,
    reason: str,
    timezone_name: str,
    logger: logging.Logger,
) -> Path | None:
    if page is None:
        return None

    timestamp = datetime.now(ZoneInfo(timezone_name)).strftime("%Y%m%d-%H%M%S")
    screenshot_path = SCREENSHOTS_DIR / f"{timestamp}-{sanitize_filename(reason)}.png"
    try:
        await page.screenshot(path=str(screenshot_path), full_page=True)
        logger.info("Saved failure screenshot to %s", screenshot_path)
        return screenshot_path
    except PlaywrightError as exc:
        logger.warning("Failed to save screenshot for %s: %s", reason, exc)
        return None


async def save_named_screenshot(
    page: Page | None,
    prefix: str,
    timezone_name: str,
    logger: logging.Logger,
) -> Path | None:
    if page is None:
        return None

    timestamp = datetime.now(ZoneInfo(timezone_name)).strftime("%Y%m%d-%H%M%S")
    screenshot_path = SCREENSHOTS_DIR / f"{sanitize_filename(prefix)}-{timestamp}.png"
    try:
        await page.screenshot(path=str(screenshot_path), full_page=True)
        logger.info("Saved screenshot to %s", screenshot_path)
        return screenshot_path
    except PlaywrightError as exc:
        logger.warning("Failed to save screenshot for %s: %s", prefix, exc)
        return None


async def check_for_access_blockers(
    page: Page,
    config: AppConfig,
    logger: logging.Logger,
) -> None:
    content = (await page.locator("body").inner_text(timeout=5_000)).lower()
    current_url = page.url.lower()
    for pattern in BLOCKER_PATTERNS:
        if pattern in content or pattern in current_url:
            await save_failure_screenshot(
                page,
                f"blocked-{pattern}",
                config.timezone_name,
                logger,
            )
            raise AccessBlockerError(
                f"Encountered blocker '{pattern}'. Stopping without attempting to bypass site protections."
            )


async def check_for_authentication_failure(page: Page) -> None:
    try:
        content = normalize_visible_text(
            await page.locator("body").inner_text(timeout=2_000)
        )
    except PlaywrightError:
        return

    for pattern in AUTHENTICATION_FAILURE_PATTERNS:
        if pattern in content:
            raise AuthenticationError(
                "The site explicitly rejected the login. Stopping without repeated "
                "password attempts."
            )


def credential_fingerprint(username: str, password: str) -> str:
    return hashlib.sha256(
        f"{username.strip().casefold()}\0{password}".encode("utf-8")
    ).hexdigest()


def _login_rejection_path(path: Path | None) -> Path:
    return path or LOGIN_REJECTION_STATE_FILE


def load_login_rejections(path: Path | None = None) -> dict[str, datetime]:
    state_path = _login_rejection_path(path)
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
        raw_rejections = payload["rejections"]
        parsed = {
            str(fingerprint): datetime.fromisoformat(str(rejected_at))
            for fingerprint, rejected_at in raw_rejections.items()
        }
        return {
            fingerprint: rejected_at
            for fingerprint, rejected_at in parsed.items()
            if rejected_at.tzinfo is not None
        }
    except FileNotFoundError:
        return {}
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        return {}


def save_login_rejections(
    rejections: dict[str, datetime],
    path: Path | None = None,
) -> None:
    state_path = _login_rejection_path(path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{state_path.name}.",
        dir=state_path.parent,
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(
                {
                    "rejections": {
                        fingerprint: rejected_at.isoformat()
                        for fingerprint, rejected_at in sorted(rejections.items())
                    }
                },
                stream,
                indent=2,
            )
            stream.write("\n")
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, state_path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def login_rejection_blocked_until(
    account: BookingAccountConfig,
    *,
    path: Path | None = None,
    now: datetime | None = None,
) -> datetime | None:
    rejected_at = load_login_rejections(path).get(
        credential_fingerprint(account.username, account.password)
    )
    if rejected_at is None:
        return None
    blocked_until = rejected_at + timedelta(hours=LOGIN_REJECTION_BLOCK_HOURS)
    current = now or datetime.now(timezone.utc)
    return blocked_until if current < blocked_until else None


def record_login_rejection(
    account: BookingAccountConfig,
    *,
    path: Path | None = None,
    now: datetime | None = None,
) -> None:
    current = now or datetime.now(timezone.utc)
    cutoff = current - timedelta(hours=LOGIN_REJECTION_BLOCK_HOURS)
    rejections = {
        fingerprint: rejected_at
        for fingerprint, rejected_at in load_login_rejections(path).items()
        if rejected_at > cutoff
    }
    rejections[credential_fingerprint(account.username, account.password)] = current
    save_login_rejections(rejections, path)


def clear_login_rejection(
    account: BookingAccountConfig,
    *,
    path: Path | None = None,
) -> None:
    rejections = load_login_rejections(path)
    fingerprint = credential_fingerprint(account.username, account.password)
    if rejections.pop(fingerprint, None) is not None:
        save_login_rejections(rejections, path)


async def is_visible(locator: Locator) -> bool:
    if not await locator.count():
        return False
    try:
        return await locator.first.is_visible()
    except PlaywrightError:
        return False


async def get_locator_name(locator: Locator) -> str:
    try:
        aria_label = await locator.get_attribute("aria-label")
        if aria_label and aria_label.strip():
            return aria_label.strip()
        text = await locator.inner_text()
        if text and text.strip():
            return " ".join(text.split())
    except PlaywrightError:
        return ""
    return ""


def get_activity_textbox(page: Page) -> Locator:
    # Since 2026-12-07 the activity field is a combobox (input#activityIds)
    # rather than a plain textbox; accept either role.
    name = re.compile(r"what are you looking to do", re.IGNORECASE)
    return (
        page.get_by_role("combobox", name=name)
        .or_(page.get_by_role("textbox", name=name))
        .first
    )


def get_date_input(page: Page) -> Locator:
    return page.locator(
        "input[name='date'], input[id='activityDate'], input[data-qa-id='activityDate']"
    ).first


def get_make_booking_button(page: Page) -> Locator:
    return page.get_by_role(
        "button", name=re.compile(r"^\s*make\s+a\s+booking\s*$", re.IGNORECASE)
    ).first


def get_book_nav_locator(page: Page) -> Locator:
    return page.get_by_role("link", name=re.compile(r"^book$", re.IGNORECASE)).first


def login_button_name_matches(name: str) -> bool:
    return bool(LOGIN_SUBMIT_BUTTON_NAME_PATTERN.match(name))


def get_login_email_input(page: Page) -> Locator:
    return (
        page.get_by_placeholder(re.compile(r"enter\s+your\s+email", re.IGNORECASE))
        .or_(page.locator("input[type='email'], input[name='email']"))
        .first
    )


def get_login_password_input(page: Page) -> Locator:
    return (
        page.get_by_placeholder(re.compile(r"enter\s+your\s+password", re.IGNORECASE))
        .or_(page.locator("input[type='password']"))
        .first
    )


def get_login_submit_button(page: Page) -> Locator:
    # Prefer the visible "Log In" label; fall back to the submit button of the
    # form that holds the password field if the label changes again.
    named_button = page.get_by_role("button", name=LOGIN_SUBMIT_BUTTON_NAME_PATTERN)
    password_form_submit = page.locator(
        "form:has(input[type='password']) button[type='submit']"
    )
    return named_button.or_(password_form_submit).first


async def wait_for_booking_entrypoint(
    page: Page,
    config: AppConfig,
    logger: logging.Logger,
    timeout_ms: int = 20_000,
) -> str:
    deadline = asyncio.get_running_loop().time() + (timeout_ms / 1000)

    while asyncio.get_running_loop().time() < deadline:
        await check_for_access_blockers(page, config, logger)
        await check_for_authentication_failure(page)
        activity_form_visible = await is_visible(get_activity_textbox(page))
        make_booking_visible = await is_visible(get_make_booking_button(page))
        book_nav_visible = await is_visible(get_book_nav_locator(page))
        current_url = page.url

        if post_login_success_detected(
            current_url=current_url,
            activity_form_visible=activity_form_visible,
            make_booking_visible=make_booking_visible,
            book_nav_visible=book_nav_visible,
        ):
            if is_book_page_url(current_url) or activity_form_visible:
                logger.info("Detected booking search page after login: %s", current_url)
                return "book-form"
            if make_booking_visible:
                logger.info("Detected dashboard booking entrypoint after login: %s", current_url)
                return "make-booking"
            logger.info("Detected top navigation Book entrypoint after login: %s", current_url)
            return "book-nav"

        await page.wait_for_timeout(250)

    raise PlaywrightTimeoutError("Timed out waiting for a valid post-login booking entrypoint.")


async def login(
    page: Page,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> None:
    blocked_until = login_rejection_blocked_until(account)
    if blocked_until is not None:
        raise AuthenticationError(
            "The site rejected these credentials earlier; skipping the login until "
            f"{blocked_until.astimezone(ZoneInfo(config.timezone_name)):%Y-%m-%d %H:%M} "
            "or until the password is changed, to avoid an account lockout."
        )

    login_url = derive_login_url(config.booking_url)
    logger.info("Opening login page: %s", login_url)
    await page.goto(login_url, wait_until="domcontentloaded")
    await check_for_access_blockers(page, config, logger)

    if await is_visible(get_activity_textbox(page)):
        logger.info("Already on the booking search page.")
        return

    if await is_visible(get_make_booking_button(page)) or await is_visible(get_book_nav_locator(page)):
        logger.info("Already logged in and at a booking entrypoint.")
        return

    logger.info("Logging in as %s", account.username)
    username_input = get_login_email_input(page)
    password_input = get_login_password_input(page)

    await username_input.wait_for(state="visible")
    await username_input.fill(account.username)
    await password_input.fill(account.password)
    submit_button = get_login_submit_button(page)
    await submit_button.click()
    await page.wait_for_load_state("networkidle")
    try:
        entrypoint = await wait_for_booking_entrypoint(page, config, logger)
    except AuthenticationError:
        try:
            record_login_rejection(account)
        except OSError as exc:
            logger.warning("Could not record the rejected login: %s", exc)
        logger.error(
            "The site rejected the login for %s; automatic logins with this password "
            "are paused for %d hours or until the password is changed.",
            account.username,
            LOGIN_REJECTION_BLOCK_HOURS,
        )
        raise
    try:
        clear_login_rejection(account)
    except OSError as exc:
        logger.warning("Could not clear an earlier login rejection: %s", exc)
    logger.info("Login successful via %s state.", entrypoint)
    logger.info("Login successful.")


async def open_booking_search(page: Page, config: AppConfig, logger: logging.Logger) -> None:
    logger.info("Opening the booking search page.")

    activity_field = get_activity_textbox(page)
    if await is_visible(activity_field) and is_book_page_url(page.url):
        logger.info("Already on the booking search page; no navigation needed.")
        return

    make_booking_button = get_make_booking_button(page)
    if await is_visible(make_booking_button):
        await make_booking_button.click()
    else:
        book_nav = get_book_nav_locator(page)
        if await is_visible(book_nav):
            await book_nav.click()
        else:
            raise RuntimeError("Could not find booking entry controls after login.")

    await page.wait_for_load_state("networkidle")
    await check_for_access_blockers(page, config, logger)
    await activity_field.wait_for(state="visible", timeout=20_000)
    logger.info("Booking search page opened.")


async def try_select_starting_from(
    page: Page,
    preferred_times: Sequence[str],
    logger: logging.Logger,
) -> None:
    starting_from = page.get_by_label(re.compile(r"starting from", re.I)).first
    await starting_from.wait_for(state="visible")
    preferred_labels = build_preferred_starting_from_labels(preferred_times)
    target_label = build_preferred_starting_from_display_label(preferred_times)

    tag_name = (await starting_from.evaluate("(el) => el.tagName")).lower()
    if tag_name == "select":
        raw_options = await starting_from.evaluate(
            """
            (el) => Array.from(el.options).map((option) => ({
                value: option.value,
                label: (option.label || option.textContent || "").trim(),
                disabled: option.disabled,
            }))
            """
        )
        option_tuples = [
            (
                str(option.get("value", "")),
                str(option.get("label", "")),
                bool(option.get("disabled", False)),
            )
            for option in raw_options
        ]
        selected_value = pick_starting_from_select_value(option_tuples, preferred_times=preferred_times)
        if selected_value is None:
            raise RuntimeError("Could not determine a usable 'Starting from' select option.")

        await starting_from.select_option(value=selected_value)
        logger.info(
            "Selected 'Starting from' using native select value %r for preferred times %s.",
            selected_value,
            ", ".join(preferred_times),
        )
        return

    try:
        await starting_from.select_option(label=target_label)
        logger.info("Selected '%s' using select_option.", target_label)
        return
    except PlaywrightError:
        pass

    await starting_from.click()
    option_patterns = [re.compile(re.escape(label), re.IGNORECASE) for label in preferred_labels]
    option_patterns.extend(
        [
            re.compile(r"starting now", re.IGNORECASE),
            re.compile(r"from 0:00", re.IGNORECASE),
            re.compile(r"from 00:00", re.IGNORECASE),
        ]
    )
    for pattern in option_patterns:
        option = page.get_by_role("option", name=pattern).first
        if await option.count():
            await option.click()
            logger.info("Selected 'Starting from' option using option click pattern %r.", pattern.pattern)
            return

    is_text_entry = await starting_from.evaluate(
        "(el) => ['INPUT', 'TEXTAREA'].includes(el.tagName) || el.isContentEditable"
    )
    if is_text_entry:
        await starting_from.fill(target_label)
        logger.info("Filled 'Starting from' as text fallback with %s.", target_label)
        return

    raise RuntimeError("Could not set the 'Starting from' control using any supported strategy.")


async def close_calendar_overlay(page: Page, logger: logging.Logger) -> None:
    overlay_backdrop = page.locator(".cdk-overlay-backdrop")
    overlay_table = page.locator(".mat-calendar-table")

    if not await overlay_backdrop.count() and not await overlay_table.count():
        return

    try:
        await overlay_backdrop.first.wait_for(state="hidden", timeout=1_500)
        return
    except PlaywrightTimeoutError:
        pass

    await page.keyboard.press("Escape")
    try:
        await overlay_backdrop.first.wait_for(state="hidden", timeout=2_000)
        logger.info("Closed calendar overlay with Escape.")
        return
    except PlaywrightTimeoutError:
        logger.warning("Calendar overlay remained open after Escape; continuing with best effort.")


async def select_target_date_from_calendar(
    page: Page,
    target_date: date,
    logger: logging.Logger,
) -> None:
    logger.info("Selecting date from calendar for %s", format_date_for_site(target_date))
    await page.get_by_role(
        "button", name=re.compile(r"open\s+calendar", re.IGNORECASE)
    ).first.click()

    month_year_pattern = re.compile(
        rf"{target_date.strftime('%B')}\s+{target_date.year}",
        re.IGNORECASE,
    )
    next_month_button = page.get_by_role(
        "button",
        name=re.compile(r"(next month|go to next month|next)", re.IGNORECASE),
    ).first

    for _ in range(12):
        month_header = page.get_by_text(month_year_pattern).first
        if await month_header.count():
            break
        if not await next_month_button.count():
            break
        await next_month_button.click()
    else:
        logger.warning("Could not confirm the target month header in the calendar.")

    day_with_month_patterns = [
        re.compile(
            rf"{format_ordinal_day(target_date.day)}\s+{target_date.strftime('%B')}\s+{target_date.year}",
            re.IGNORECASE,
        ),
        re.compile(
            rf"{target_date.strftime('%B')}\s+{target_date.day}(?:st|nd|rd|th)?(?:,)?\s+{target_date.year}",
            re.IGNORECASE,
        ),
    ]
    for pattern in day_with_month_patterns:
        button = page.get_by_role("button", name=pattern).first
        if await button.count():
            await button.click()
            await close_calendar_overlay(page, logger)
            logger.info("Selected calendar day using accessible date label.")
            return

    exact_day_text = page.get_by_text(str(target_date.day), exact=True)
    count = await exact_day_text.count()
    for index in range(count):
        candidate = exact_day_text.nth(index)
        if await candidate.is_visible():
            await candidate.click()
            await close_calendar_overlay(page, logger)
            logger.info("Selected calendar day using visible exact day text.")
            return

    raise RuntimeError(f"Could not select target date {format_date_for_site(target_date)} in the calendar.")


async def set_target_date(
    page: Page,
    target_date: date,
    logger: logging.Logger,
) -> None:
    formatted_date = format_date_for_site(target_date)
    date_input = get_date_input(page)

    if await is_visible(date_input):
        try:
            await date_input.click()
            await date_input.fill(formatted_date)
            await date_input.press("Tab")
            current_value = await date_input.input_value()
            if current_value.strip() == formatted_date:
                logger.info("Set target date by filling the date input directly.")
                return
            logger.warning(
                "Date input value after fill was %r instead of %r; falling back to calendar.",
                current_value,
                formatted_date,
            )
        except PlaywrightError as exc:
            logger.warning("Direct date input fill failed (%s); falling back to calendar.", exc)

    await select_target_date_from_calendar(page, target_date, logger)


async def log_available_spaces_diagnostics(
    page: Page,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> None:
    logger.info("Available spaces page URL: %s", page.url)
    try:
        logger.info("Available spaces page title: %s", await page.title())
    except PlaywrightError as exc:
        logger.warning("Could not read page title: %s", exc)

    visible_button_names: list[str] = []
    buttons = page.get_by_role("button")
    button_count = await buttons.count()
    for index in range(button_count):
        button = buttons.nth(index)
        if not await is_visible(button):
            continue
        name = await get_locator_name(button)
        if name:
            visible_button_names.append(name)

    if visible_button_names:
        logger.info("Visible button accessible names on available spaces page:")
        for name in visible_button_names:
            logger.info("BUTTON | %s", name)
    else:
        logger.info("No visible buttons were detected on the available spaces page.")

    keywords = [
        "Jubilee Court",
        "Book now",
        "This slot is unavailable",
        "Available to book from",
    ]
    for preferred_time in account.search_window_times:
        keywords.append(preferred_time)
        keywords.append(format_time_for_button_label(preferred_time))
        keywords.append(format_slot_time_range(preferred_time))
    try:
        body_text = await page.locator("body").inner_text()
    except PlaywrightError as exc:
        logger.warning("Could not read page text for diagnostics: %s", exc)
        body_text = ""

    matching_lines: list[str] = []
    for line in body_text.splitlines():
        normalized = " ".join(line.split())
        if not normalized:
            continue
        if any(keyword.lower() in normalized.lower() for keyword in keywords):
            matching_lines.append(normalized)

    if matching_lines:
        logger.info("Visible text snippets matching slot diagnostics:")
        for line in matching_lines:
            logger.info("TEXT | %s", line)
    else:
        logger.info("No matching visible text snippets were found for slot diagnostics.")

    if config.dry_run:
        await save_named_screenshot(
            page,
            f"{account.label}-available-spaces",
            config.timezone_name,
            logger,
        )


async def log_available_spaces_diagnostics_best_effort(
    page: Page,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> None:
    try:
        await log_available_spaces_diagnostics(page, config, account, logger)
    except Exception as exc:  # noqa: BLE001 - diagnostics must never disrupt booking
        logger.warning("Could not collect available-spaces diagnostics: %s", exc)


async def wait_for_available_spaces_content(
    page: Page,
    config: AppConfig,
    logger: logging.Logger,
    timeout_ms: int = 30_000,
    priority_preferences: Sequence[SlotPreference] = (),
) -> bool:
    logger.info("Waiting for available spaces content to finish loading.")
    deadline = asyncio.get_running_loop().time() + (timeout_ms / 1000)

    spinner_locators = [
        page.locator(".loading-spinner, .spinner, .mat-progress-spinner"),
        page.locator("svg[role='progressbar'], [role='progressbar']"),
    ]
    content_patterns = (
        re.compile(r"Jubilee\s+Court", re.IGNORECASE),
        re.compile(r"Book\s+now", re.IGNORECASE),
        re.compile(r"This\s+slot\s+is\s+unavailable", re.IGNORECASE),
        re.compile(r"Available\s+to\s+book\s+from", re.IGNORECASE),
    )

    while asyncio.get_running_loop().time() < deadline:
        await check_for_access_blockers(page, config, logger)

        for slot in priority_preferences:
            early_button = page.get_by_role(
                "button",
                name=build_slot_button_pattern(slot),
            ).first
            if await early_button.count() and await early_button.is_visible():
                logger.info(
                    "Detected highest-priority booking button as soon as it rendered: %s",
                    slot.label,
                )
                return True

        body_text = ""
        try:
            body_text = await page.locator("body").inner_text(timeout=500)
        except PlaywrightError:
            pass

        if any(pattern.search(body_text) for pattern in content_patterns):
            logger.info("Detected available spaces content in page text.")
            return True

        spinner_visible = False
        for locator in spinner_locators:
            if await is_visible(locator):
                spinner_visible = True
                break

        if not spinner_visible:
            slot_card_candidates = page.locator("article, section, li, div").filter(
                has_text=re.compile(r"Jubilee\s+Court", re.IGNORECASE)
            )
            if await slot_card_candidates.count():
                logger.info("Detected slot card candidates after spinner disappeared.")
                return True

        await page.wait_for_timeout(100)

    logger.warning(
        "Timed out waiting for available spaces content. Proceeding with diagnostics on current page state."
    )
    return False


async def find_slot_card(page: Page, slot: SlotPreference) -> Locator | None:
    candidate_sets = (
        page.locator(".activity-calendar-timetable-slot"),
        page.locator("[data-qa-id^='slot-']"),
        page.locator("article, section, li"),
    )

    best_candidate: Locator | None = None
    best_text_length: int | None = None

    for candidates in candidate_sets:
        count = await candidates.count()
        for index in range(count):
            candidate = candidates.nth(index)
            if not await is_visible(candidate):
                continue

            try:
                candidate_text = await candidate.inner_text()
            except PlaywrightError:
                continue

            if not slot_card_text_matches(candidate_text, slot):
                continue

            candidate_text_length = len(normalize_visible_text(candidate_text))
            if best_text_length is None or candidate_text_length < best_text_length:
                best_candidate = candidate
                best_text_length = candidate_text_length

        if best_candidate is not None:
            return best_candidate

    return None


async def search_badminton(
    page: Page,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> None:
    formatted_date = format_date_for_site(target_date)
    logger.info("Searching for Badminton on %s", formatted_date)

    await prepare_badminton_search_form(page, target_date, config, account, logger)
    await submit_badminton_search(page, config, logger)


def build_direct_calendar_url(
    booking_url: str,
    target_date: date,
    timezone_name: str,
    preferred_times: Sequence[str],
) -> str:
    """Build the authenticated badminton calendar URL for a validated target date."""

    parsed = urlsplit(booking_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("BOOKING_URL must be an absolute HTTP(S) URL")
    earliest_time = min(
        preferred_times or TARGET_BOOKING_TIMES,
        key=lambda value: datetime.strptime(value, "%H:%M"),
    )
    hour, minute = (int(part) for part in earliest_time.split(":"))
    local_start = datetime(
        target_date.year,
        target_date.month,
        target_date.day,
        hour,
        minute,
        tzinfo=ZoneInfo(timezone_name),
    )
    utc_stamp = local_start.astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    query = urlencode({"activityDate": utc_stamp})
    return (
        f"{parsed.scheme}://{parsed.netloc}/book/calendar/"
        f"{BADMINTON_ACTIVITY_ID}?{query}"
    )


def first_phase_preferences(account: BookingAccountConfig) -> list[SlotPreference]:
    priority = account.time_priority or (get_account_primary_time(account),)
    return build_account_slot_priority(account, (priority[0],))


async def open_direct_available_spaces(
    page: Page,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
    *,
    refresh: bool = False,
    content_timeout_ms: int = 30_000,
    require_content: bool = True,
) -> None:
    """Open or refresh the exact badminton calendar without the search-results hop."""

    direct_started_at = perf_counter()
    direct_url = build_direct_calendar_url(
        config.booking_url,
        target_date,
        config.timezone_name,
        account.time_priority or account.search_window_times,
    )
    if refresh and "/book/calendar/" in urlsplit(page.url).path:
        logger.info(
            "Refreshing the preloaded direct Court page at release time: %s",
            direct_url,
        )
        await page.reload(
            wait_until="domcontentloaded",
            timeout=DIRECT_CALENDAR_TIMEOUT_MS,
        )
    else:
        logger.info("Opening direct Court page: %s", direct_url)
        await page.goto(
            direct_url,
            wait_until="domcontentloaded",
            timeout=DIRECT_CALENDAR_TIMEOUT_MS,
        )
    await check_for_access_blockers(page, config, logger)
    validate_calendar_target_date(
        page.url,
        target_date,
        config.timezone_name,
    )
    content_ready = await wait_for_available_spaces_content(
        page,
        config,
        logger,
        timeout_ms=content_timeout_ms,
        priority_preferences=first_phase_preferences(account),
    )
    if require_content and not content_ready:
        raise RuntimeError("The direct Court page did not render availability content")
    validate_calendar_target_date(
        page.url,
        target_date,
        config.timezone_name,
    )
    logger.info(
        "Direct Court page is ready and validated for %s in %.3fs.",
        format_date_for_site(target_date),
        perf_counter() - direct_started_at,
    )


async def try_open_direct_available_spaces(
    page: Page,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
    *,
    refresh: bool = False,
    content_timeout_ms: int = 30_000,
    require_content: bool = True,
) -> bool:
    """Use the fast calendar route, returning False so callers can use the stable route."""

    try:
        await open_direct_available_spaces(
            page,
            target_date,
            config,
            account,
            logger,
            refresh=refresh,
            content_timeout_ms=content_timeout_ms,
            require_content=require_content,
        )
        return True
    except AccessBlockerError:
        raise
    except (
        AttributeError,
        PlaywrightError,
        TargetDateValidationError,
        RuntimeError,
        ValueError,
    ) as exc:
        logger.warning(
            "Direct Court-page fast path was unavailable (%s); falling back to the established search flow.",
            exc,
        )
        return False


async def prepare_badminton_search_form(
    page: Page,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> None:
    activity_field = get_activity_textbox(page)

    await activity_field.wait_for(state="visible")
    await activity_field.click()
    await activity_field.fill("badminton")
    # The option used to be named "Select Badminton option"; since 2026-12-07 it
    # is plain "Badminton". Match it exactly so club sessions such as
    # "A U Colours Badminton" are never chosen.
    badminton_option = (
        page.get_by_role(
            "option",
            name=re.compile(r"^\s*select\s+badminton\s+option\s*$", re.IGNORECASE),
        )
        .or_(page.get_by_role("option", name=re.compile(r"^\s*badminton\s*$", re.IGNORECASE)))
        .first
    )
    await badminton_option.click()

    await set_target_date(page, target_date, logger)
    await try_select_starting_from(page, account.search_window_times, logger)


async def submit_badminton_search(
    page: Page,
    config: AppConfig,
    logger: logging.Logger,
) -> None:
    search_button = (
        page.get_by_role("button", name=re.compile(r"search\s+for\s+activities", re.IGNORECASE))
        .or_(page.locator("#submit-filters-btn"))
        .first
    )
    logger.info("Timing milestone | dispatching booking search click.")
    await search_button.click()
    await page.wait_for_load_state("networkidle")
    await check_for_access_blockers(page, config, logger)
    logger.info("Search submitted.")


async def open_available_spaces(
    page: Page,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> None:
    logger.info("Opening available spaces for %s", format_date_for_site(target_date))

    see_spaces = page.get_by_role(
        "button",
        name=build_available_spaces_button_pattern(target_date),
    ).first
    await see_spaces.wait_for(state="visible", timeout=20_000)
    logger.info(
        "Timing milestone | dispatching exact-date available-spaces click for %s.",
        format_date_for_site(target_date),
    )
    await see_spaces.click()
    await page.wait_for_load_state("networkidle")
    await check_for_access_blockers(page, config, logger)
    await wait_for_available_spaces_content(
        page,
        config,
        logger,
        priority_preferences=first_phase_preferences(account),
    )
    validate_calendar_target_date(
        page.url,
        target_date,
        config.timezone_name,
    )
    logger.info(
        "Verified available-spaces calendar date: %s",
        format_date_for_site(target_date),
    )
    logger.info("Available spaces page opened.")
    if config.dry_run:
        await log_available_spaces_diagnostics_best_effort(
            page,
            config,
            account,
            logger,
        )


async def get_visible_slot_button(page: Page, slot: SlotPreference) -> Locator | None:
    explicit_button = page.get_by_role("button", name=build_slot_button_pattern(slot)).first
    if await explicit_button.count() and await explicit_button.is_visible():
        return explicit_button

    card = await find_slot_card(page, slot)
    if card is None:
        return None

    plain_book_button = card.get_by_role("button", name=re.compile(r"^Book now$", re.IGNORECASE)).first
    if await plain_book_button.count() and await plain_book_button.is_visible():
        return plain_book_button

    generic_book_button = card.get_by_role("button", name=re.compile(r"book now", re.IGNORECASE)).first
    if await generic_book_button.count() and await generic_book_button.is_visible():
        return generic_book_button

    return None


async def list_visible_bookable_slots(
    page: Page,
    preferences: Sequence[SlotPreference],
) -> list[str]:
    available: list[str] = []
    for slot in preferences:
        button = await get_visible_slot_button(page, slot)
        if button is not None:
            available.append(slot.label)
    return available


async def find_final_book_button(page: Page) -> Locator:
    by_id = page.locator(FINAL_BOOK_BUTTON_SELECTOR)
    by_legacy_name = page.get_by_role("button", name=build_final_confirmation_pattern())
    return by_id.or_(by_legacy_name).first


async def read_final_book_button_text(button: Locator) -> str:
    """Return the button's label plus its aria-describedby text (price lives there)."""

    try:
        text = await button.evaluate(
            """(el) => {
                const ids = (el.getAttribute('aria-describedby') || '').split(/\\s+/);
                const described = ids
                    .map((id) => (id && document.getElementById(id)?.textContent) || '')
                    .join(' ');
                return [el.getAttribute('aria-label') || '', el.innerText || '', described].join(' ');
            }"""
        )
    except PlaywrightError:
        return ""
    return " ".join(str(text or "").split())


async def log_post_confirmation_state(
    page: Page,
    slot: SlotPreference,
    logger: logging.Logger,
    body_text: str | None = None,
) -> bool:
    logger.info("Post-confirmation page URL: %s", page.url)

    try:
        logger.info("Post-confirmation page title: %s", await page.title())
    except PlaywrightError as exc:
        logger.warning("Could not read post-confirmation page title for %s: %s", slot.label, exc)

    success_keywords = (
        "you are booked",
        "booking confirmed",
        "your booking is confirmed",
        "booking reference",
        "my bookings",
        "reservation",
        "booked activities",
    )
    diagnostic_keywords = success_keywords + (
        "confirmed",
        "basket",
        "unable",
        "unavailable",
        "error",
    )
    if body_text is None:
        try:
            body_text = await page.locator("body").inner_text(timeout=5_000)
        except PlaywrightError as exc:
            logger.warning("Could not read post-confirmation page text for %s: %s", slot.label, exc)
            return False

    success_detected = booking_confirmation_detected(page.url, body_text)
    matching_lines: list[str] = []
    for line in body_text.splitlines():
        normalized = " ".join(line.split())
        if not normalized:
            continue
        if any(keyword.lower() in normalized.lower() for keyword in diagnostic_keywords):
            matching_lines.append(normalized)

    if matching_lines:
        logger.info("Post-confirmation text snippets for %s:", slot.label)
        for line in matching_lines[:20]:
            logger.info("CONFIRM | %s", line)

    if success_detected:
        logger.info("Detected explicit booking confirmation text for %s", slot.label)

    return success_detected


async def wait_for_booking_confirmation_page(
    page: Page,
    slot: SlotPreference,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
    timeout_ms: int = 20_000,
    lease_error_baseline: int | None = None,
    overbooking_error_baseline: int | None = None,
) -> bool:
    logger.info("Waiting for booking confirmation page for %s", slot.label)
    deadline = asyncio.get_running_loop().time() + (timeout_ms / 1000)

    while asyncio.get_running_loop().time() < deadline:
        await check_for_access_blockers(page, config, logger)
        try:
            body_text = await page.locator("body").inner_text(timeout=1_000)
        except PlaywrightError:
            body_text = ""

        if booking_confirmation_detected(page.url, body_text):
            logger.info("Detected booking confirmation page for %s", slot.label)
            await log_post_confirmation_state(page, slot, logger, body_text=body_text)
            return True

        if (
            lease_error_baseline is not None
            and lease_creation_error_count(body_text) > lease_error_baseline
        ):
            logger.warning(
                "The site explicitly rejected temporary reservation creation for %s; "
                "stopping the confirmation wait early.",
                slot.label,
            )
            await log_post_confirmation_state(page, slot, logger, body_text=body_text)
            await save_named_screenshot(
                page,
                f"{account.label}-lease-rejected-{slot.start_time}-court-{slot.court_number}",
                config.timezone_name,
                logger,
            )
            return False

        if (
            overbooking_error_baseline is not None
            and overbooking_error_count(body_text) > overbooking_error_baseline
        ):
            logger.warning(
                "The site explicitly rejected final checkout for %s because the "
                "space was no longer available; stopping the confirmation wait "
                "early.",
                slot.label,
            )
            await log_post_confirmation_state(page, slot, logger, body_text=body_text)
            await save_named_screenshot(
                page,
                f"{account.label}-overbooking-rejected-{slot.start_time}-court-{slot.court_number}",
                config.timezone_name,
                logger,
            )
            return False

        await page.wait_for_timeout(250)

    logger.warning("Timed out waiting for booking confirmation page for %s", slot.label)
    await log_post_confirmation_state(page, slot, logger)
    await save_named_screenshot(
        page,
        f"{account.label}-missing-confirmation-{slot.start_time}-court-{slot.court_number}",
        config.timezone_name,
        logger,
    )
    return False


async def read_page_body_text(page: Page, timeout_ms: int = 5_000) -> str:
    try:
        return await page.locator("body").inner_text(timeout=timeout_ms)
    except PlaywrightError:
        return ""


async def read_lease_creation_error_count(
    page: Page,
    timeout_ms: int = 2_000,
) -> int | None:
    """Return the current lease-error count, or None when the page is unreadable."""

    try:
        body_text = await page.locator("body").inner_text(timeout=timeout_ms)
    except PlaywrightError:
        return None
    return lease_creation_error_count(body_text)


async def wait_for_network_idle_best_effort(
    page: Page,
    logger: logging.Logger,
    description: str,
    timeout_ms: int = 5_000,
) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        logger.info(
            "Network did not reach idle after %s; continuing with visible page-state checks.",
            description,
        )


async def refresh_available_spaces_after_rejection(
    page: Page,
    target_date: date,
    config: AppConfig,
    logger: logging.Logger,
) -> None:
    """Clear stale SPA errors and revalidate the booking date before continuing."""

    logger.info(
        "Refreshing available spaces after an explicit lease rejection for %s.",
        format_date_for_site(target_date),
    )
    await page.reload()
    await wait_for_network_idle_best_effort(
        page,
        logger,
        "refreshing after an explicit lease rejection",
    )
    await check_for_access_blockers(page, config, logger)
    await wait_for_available_spaces_content(page, config, logger)
    validate_calendar_target_date(page.url, target_date, config.timezone_name)
    logger.info(
        "Revalidated available-spaces calendar date after lease rejection: %s",
        format_date_for_site(target_date),
    )


async def require_single_expected_zero_price_basket_item(
    page: Page,
    slot: SlotPreference,
    target_date: date,
) -> Locator:
    """Return the sole expected basket item, or stop before mutating the basket."""

    basket_items = page.locator(".basket-item")
    basket_item = basket_items.first
    await basket_item.wait_for(state="visible", timeout=10_000)
    basket_item_count = await basket_items.count()
    if basket_item_count != 1:
        raise BasketRecoveryError(
            f"Expected exactly one basket item for {slot.label}, but found "
            f"{basket_item_count}. Retrying in a fresh session without changing "
            "an unrelated item."
        )

    basket_item_text = await basket_item.inner_text(timeout=5_000)
    if not basket_contains_expected_slot(basket_item_text, slot, target_date):
        raise BasketRecoveryError(
            f"The basket item did not match {slot.label}. Retrying in a fresh "
            "session without changing an unrelated item."
        )
    if "£0.00" not in basket_item_text:
        raise BasketRecoveryError(
            f"The basket for {slot.label} was not explicitly shown as £0.00. "
            "Retrying without changing a paid basket item."
        )
    return basket_item


async def remove_expected_zero_price_basket_item(
    page: Page,
    slot: SlotPreference,
    target_date: date,
    basket_url: str,
    config: AppConfig,
    logger: logging.Logger,
) -> None:
    """Remove the one expected zero-price item without touching other baskets."""

    logger.warning(
        "Removing the rejected basket item for %s before trying another slot.",
        slot.label,
    )
    try:
        await page.goto(basket_url, wait_until="domcontentloaded")
        await wait_for_network_idle_best_effort(
            page,
            logger,
            "reopening the basket after an explicit overbooking rejection",
        )
        await check_for_access_blockers(page, config, logger)
        if "/book/basket" not in page.url.lower():
            raise BasketRecoveryError(
                f"Could not reopen the basket after {slot.label} was rejected.",
                slot=slot,
            )

        basket_item = await require_single_expected_zero_price_basket_item(
            page,
            slot,
            target_date,
        )
        remove_button = basket_item.locator(
            "button[id^='remove-basket-item-btn']"
        ).first
        await remove_button.wait_for(state="visible", timeout=10_000)
        await remove_button.click(timeout=10_000)
        try:
            await basket_item.wait_for(state="detached", timeout=10_000)
        except PlaywrightTimeoutError:
            # Count verification below remains the source of truth in case the SPA
            # hides or reuses the card node instead of detaching it immediately.
            pass
        await wait_for_network_idle_best_effort(
            page,
            logger,
            "removing the explicitly rejected basket item",
        )
        remaining_basket_items = await page.locator(".basket-item").count()
        if remaining_basket_items != 0:
            raise BasketRecoveryError(
                f"The rejected basket item for {slot.label} did not disappear. "
                "Retrying in a fresh session.",
                slot=slot,
            )
        logger.info("Removed the explicitly rejected basket item for %s.", slot.label)
    except AccessBlockerError:
        raise
    except BasketRecoveryError as exc:
        if exc.slot is None:
            exc.slot = slot
        raise
    except Exception as exc:  # noqa: BLE001 - basket mutation is a recovery boundary
        raise BasketRecoveryError(
            f"Could not clear the rejected basket item for {slot.label}.",
            slot=slot,
        ) from exc


async def discard_overbooked_basket_item_and_restore_calendar(
    page: Page,
    slot: SlotPreference,
    target_date: date,
    calendar_url: str,
    config: AppConfig,
    logger: logging.Logger,
) -> None:
    """Remove one explicitly rejected item, then restore the validated calendar."""

    parsed_calendar_url = urlsplit(calendar_url)
    if not parsed_calendar_url.scheme or not parsed_calendar_url.netloc:
        raise BasketRecoveryError(
            f"Could not safely return to the calendar after {slot.label} was rejected.",
            slot=slot,
        )
    try:
        validate_calendar_target_date(
            calendar_url,
            target_date,
            config.timezone_name,
        )
    except TargetDateValidationError as exc:
        raise BasketRecoveryError(
            f"The saved calendar URL for {slot.label} did not match the target date.",
            slot=slot,
        ) from exc

    basket_url = derive_site_url(calendar_url, "/book/basket")
    try:
        await remove_expected_zero_price_basket_item(
            page,
            slot,
            target_date,
            basket_url,
            config,
            logger,
        )

        await page.goto(calendar_url, wait_until="domcontentloaded")
        await wait_for_network_idle_best_effort(
            page,
            logger,
            "restoring the available-spaces calendar after basket cleanup",
        )
        await check_for_access_blockers(page, config, logger)
        await wait_for_available_spaces_content(page, config, logger)
        validate_calendar_target_date(
            page.url,
            target_date,
            config.timezone_name,
        )
        logger.info(
            "Revalidated available-spaces calendar date after basket cleanup: %s",
            format_date_for_site(target_date),
        )
    except AccessBlockerError:
        raise
    except BasketRecoveryError as exc:
        if exc.slot is None:
            exc.slot = slot
        raise
    except Exception as exc:  # noqa: BLE001 - basket mutation is a safety boundary
        raise BasketRecoveryError(
            f"Could not safely clear the rejected basket item for {slot.label} and "
            "restore the booking calendar.",
            slot=slot,
        ) from exc


async def complete_pending_zero_price_basket_checkout(
    page: Page,
    slot: SlotPreference,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
    *,
    calendar_url: str | None,
) -> str:
    """Complete one validated zero-price basket item from the basket page."""

    try:
        if "/book/basket" not in page.url.lower():
            raise BasketRecoveryError(
                f"The recovery for {slot.label} did not reach the expected basket page.",
                slot=slot,
            )

        await require_single_expected_zero_price_basket_item(
            page,
            slot,
            target_date,
        )

        continue_to_payment = page.locator("#continue-to-payment-btn").first
        await continue_to_payment.wait_for(state="visible", timeout=10_000)
        await continue_to_payment.click(timeout=10_000)
        await page.wait_for_url(
            re.compile(r"/book/(?:checkout|success)(?:[/?#]|$)", re.IGNORECASE),
            timeout=10_000,
        )
        logger.info("Opened zero-price checkout for %s from the basket.", slot.label)
        await wait_for_network_idle_best_effort(
            page,
            logger,
            "opening zero-price checkout",
        )
        await check_for_access_blockers(page, config, logger)

        checkout_body = await read_page_body_text(page)
        if booking_confirmation_detected(page.url, checkout_body):
            logger.info(
                "Booking confirmation appeared while opening checkout for %s.",
                slot.label,
            )
            return "confirmed"

        if "/book/checkout" not in page.url.lower():
            raise BasketRecoveryError(
                f"The basket checkout for {slot.label} did not open the expected "
                "checkout page.",
                slot=slot,
            )

        submit_no_price = page.locator("#submit-no-price-btn").first
        await submit_no_price.wait_for(state="visible", timeout=10_000)
        overbooking_error_baseline = overbooking_error_count(checkout_body)
        await submit_no_price.click(timeout=10_000)
        logger.info("Submitted zero-price basket confirmation for %s.", slot.label)
        await wait_for_network_idle_best_effort(
            page,
            logger,
            "submitting zero-price basket confirmation",
        )
    except BasketRecoveryError as exc:
        if exc.slot is None:
            exc.slot = slot
        raise
    except PlaywrightError as exc:
        raise BasketRecoveryError(
            f"Could not complete the basket recovery controls for {slot.label}: {exc}",
            slot=slot,
        ) from exc

    if await wait_for_booking_confirmation_page(
        page,
        slot,
        config,
        account,
        logger,
        overbooking_error_baseline=overbooking_error_baseline,
    ):
        logger.info("Recovered and confirmed %s through the basket.", slot.label)
        return "confirmed"

    post_checkout_body = await read_page_body_text(page)
    if booking_confirmation_detected(page.url, post_checkout_body):
        logger.info(
            "Recovered an explicit booking confirmation for %s after the checkout "
            "wait completed.",
            slot.label,
        )
        return "confirmed"

    if overbooking_error_count(post_checkout_body) > overbooking_error_baseline:
        logger.warning(
            "Final checkout explicitly rejected %s because the space was no longer "
            "available.",
            slot.label,
        )
        if calendar_url is not None:
            await discard_overbooked_basket_item_and_restore_calendar(
                page,
                slot,
                target_date,
                calendar_url,
                config,
                logger,
            )
        else:
            await remove_expected_zero_price_basket_item(
                page,
                slot,
                target_date,
                derive_site_url(config.booking_url, "/book/basket"),
                config,
                logger,
            )
        return "overbooking-rejected"

    raise BasketRecoveryError(
        f"Basket checkout for {slot.label} was submitted, but no explicit booking "
        "confirmation was detected. Retrying with a fresh login.",
        slot=slot,
    )


EMPTY_BASKET_TEXT = "there are no items in the basket"


def empty_basket_message_detected(body_text: str) -> bool:
    return EMPTY_BASKET_TEXT in " ".join(body_text.split()).lower()


async def wait_for_confirmed_empty_basket(page: Page, timeout_ms: int = 8_000) -> bool:
    """True only when the basket shows no items and the site's empty message."""

    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    while True:
        if await page.locator(".basket-item").count():
            return False
        if empty_basket_message_detected(await read_page_body_text(page, 2_000)):
            return True
        if asyncio.get_running_loop().time() >= deadline:
            raise BasketRecoveryError(
                "The basket page showed neither basket items nor the empty-basket "
                "message; refusing to assume it is empty."
            )
        await page.wait_for_timeout(250)


async def recover_pending_basket_booking(
    page: Page,
    slot: SlotPreference,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> str:
    """Open and complete the zero-price basket created by the current session."""

    calendar_url = page.url
    logger.warning(
        "%s was added to the basket without reaching confirmation; attempting the "
        "site's zero-price basket checkout.",
        slot.label,
    )

    try:
        go_to_basket = page.locator("#go-to-basket-btn").first
        await go_to_basket.wait_for(state="visible", timeout=5_000)
        await go_to_basket.click()
        await page.wait_for_url(
            re.compile(r"/book/(?:basket|success)(?:[/?#]|$)", re.IGNORECASE),
            timeout=10_000,
        )
        await wait_for_network_idle_best_effort(page, logger, "opening the basket")
        await check_for_access_blockers(page, config, logger)

        arrival_body = await read_page_body_text(page)
        if booking_confirmation_detected(page.url, arrival_body):
            logger.info(
                "Booking confirmation appeared while opening the basket for %s.",
                slot.label,
            )
            return "confirmed"
        if "/book/basket" not in page.url.lower():
            raise BasketRecoveryError(
                f"The basket link for {slot.label} did not open the expected basket page.",
                slot=slot,
            )
    except BasketRecoveryError:
        raise
    except PlaywrightError as exc:
        raise BasketRecoveryError(
            f"Could not open the basket recovery controls for {slot.label}: {exc}",
            slot=slot,
        ) from exc

    return await complete_pending_zero_price_basket_checkout(
        page,
        slot,
        target_date,
        config,
        account,
        logger,
        calendar_url=calendar_url,
    )


async def resume_pending_basket_booking_after_login(
    page: Page,
    slot: SlotPreference,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> str:
    """Retry an unfinished basket first after creating a fresh authenticated session."""

    logger.warning(
        "Fresh session will resume the unfinished basket checkout for %s before "
        "searching for another slot.",
        slot.label,
    )
    try:
        basket_url = derive_site_url(config.booking_url, "/book/basket")
        await page.goto(basket_url, wait_until="domcontentloaded")
        await wait_for_network_idle_best_effort(
            page,
            logger,
            "resuming the basket after a fresh login",
        )
        await check_for_access_blockers(page, config, logger)
        if "/book/basket" not in page.url.lower():
            raise BasketRecoveryError(
                f"Could not reopen the unfinished basket for {slot.label}.",
                slot=slot,
            )

        await page.locator("body").wait_for(state="visible", timeout=10_000)
        # Only trust "empty" once the site says so: the item list renders
        # asynchronously, and a premature "empty" could let the account book a
        # second slot while the first one is still waiting in the basket.
        if await wait_for_confirmed_empty_basket(page):
            logger.warning(
                "The unfinished basket item for %s is no longer present; resuming "
                "the normal slot priority from the incomplete phase.",
                slot.label,
            )
            return "basket-empty"
    except BasketRecoveryError:
        raise
    except (PlaywrightError, ValueError) as exc:
        raise BasketRecoveryError(
            f"Could not reopen the unfinished basket for {slot.label}: {exc}",
            slot=slot,
        ) from exc

    return await complete_pending_zero_price_basket_checkout(
        page,
        slot,
        target_date,
        config,
        account,
        logger,
        calendar_url=None,
    )


async def recover_basket_state_if_present(
    page: Page,
    slot: SlotPreference,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> str | None:
    try:
        body_text = await page.locator("body").inner_text(timeout=5_000)
    except PlaywrightError as exc:
        raise BasketRecoveryError(
            f"Could not inspect the page after the unconfirmed attempt for "
            f"{slot.label}. Retrying with a fresh login."
        ) from exc
    if not body_text.strip():
        raise BasketRecoveryError(
            f"The page was blank after the unconfirmed attempt for {slot.label}. "
            "Retrying with a fresh login."
        )

    if booking_confirmation_detected(page.url, body_text):
        logger.info(
            "Recovered an explicit booking confirmation for %s while checking the "
            "post-submit page state.",
            slot.label,
        )
        return "confirmed"

    if basket_item_added_detected(body_text):
        return await recover_pending_basket_booking(
            page,
            slot,
            target_date,
            config,
            account,
            logger,
        )

    if basket_slot_conflict_detected(body_text):
        raise BasketRecoveryError(
            f"The site reports that the {slot.start_time} slot is already in the "
            "basket, but it was not added by this recoverable attempt. Retrying the "
            "existing basket with a fresh login."
        )

    return None


async def recover_or_stop_after_unknown_final_action(
    page: Page,
    slot: SlotPreference,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
    cause: Exception,
    lease_error_baseline: int | None = None,
) -> str:
    try:
        recovered_outcome = await recover_basket_state_if_present(
            page,
            slot,
            target_date,
            config,
            account,
            logger,
        )
    except (AccessBlockerError, BasketRecoveryError):
        raise
    except Exception as recovery_exc:  # noqa: BLE001 - final-submit safety boundary
        raise BasketRecoveryError(
            f"The final booking action for {slot.label} ended in an unknown state, "
            "and the page could not be inspected. Retrying with a fresh login."
        ) from recovery_exc

    if recovered_outcome is not None:
        return recovered_outcome

    post_submit_lease_error_count = await read_lease_creation_error_count(page)
    if (
        lease_error_baseline is not None
        and post_submit_lease_error_count is not None
        and post_submit_lease_error_count > lease_error_baseline
    ):
        logger.warning(
            "The final click for %s raised an error, but the site explicitly rejected "
            "temporary reservation creation and no confirmation or basket item exists; "
            "continuing safely.",
            slot.label,
        )
        await close_open_slot_panel(page, slot, logger)
        return "lease-rejected"

    raise BasketRecoveryError(
        f"The final booking action for {slot.label} ended in an unknown state. "
        "Retrying with a fresh login."
    ) from cause


async def current_slot_is_unavailable(page: Page, slot: SlotPreference) -> bool:
    card = await find_slot_card(page, slot)
    if card is None:
        return False
    try:
        card_text = " ".join((await card.inner_text()).split()).lower()
    except PlaywrightError:
        return False
    return any(
        message in card_text
        for message in (
            "this slot is unavailable",
            "no additional spaces available",
        )
    )


async def close_open_slot_panel(page: Page, slot: SlotPreference, logger: logging.Logger) -> None:
    close_patterns = (
        re.compile(r"cancel.*close activity slot form", re.IGNORECASE),
        re.compile(r"close activity slot", re.IGNORECASE),
    )
    for pattern in close_patterns:
        button = page.get_by_role("button", name=pattern).first
        if not await button.count():
            continue
        try:
            if not await button.is_visible():
                continue
            await button.click()
            logger.info("Closed open slot panel after unconfirmed attempt for %s", slot.label)
            await page.wait_for_timeout(500)
            return
        except PlaywrightError as exc:
            logger.warning("Failed to close slot panel for %s using %s: %s", slot.label, pattern.pattern, exc)

    logger.warning("Could not find a close button for the open slot panel after unconfirmed attempt for %s", slot.label)


async def try_book_slot(
    page: Page,
    start_time: str,
    court_number: int,
    target_date: date,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
    claim_slot: Callable[[SlotPreference], bool] | None = None,
) -> str | None:
    slot = SlotPreference(start_time=start_time, court_number=court_number)
    logger.info("Trying preferred slot: %s", slot.label)

    initial_button = await get_visible_slot_button(page, slot)
    if initial_button is None:
        logger.info(
            "Slot button not found for %s (labels %s / %s)",
            slot.label,
            format_time_for_button_label(slot.start_time),
            slot.start_time,
        )
        return None

    if claim_slot is not None:
        if not claim_slot(slot):
            logger.info(
                "Skipping %s because another account already claimed that exact slot.",
                slot.label,
            )
            return None
        logger.info(
            "Selected and claimed %s; coordinated accounts may now choose another court.",
            slot.label,
        )

    await initial_button.click()
    logger.info("Opened details panel for %s", slot.label)
    await check_for_access_blockers(page, config, logger)

    if config.dry_run:
        logger.info("DRY_RUN=true so booking stops before final confirmation for %s", slot.label)
        return "dry-run"

    final_button = await find_final_book_button(page)
    try:
        await final_button.wait_for(state="visible", timeout=15_000)
    except PlaywrightTimeoutError:
        if booking_overlap_detected(await read_page_body_text(page)):
            await close_open_slot_panel(page, slot, logger)
            raise ExistingBookingError(
                f"The site reports that this account already has a booking at "
                f"{slot.start_time} on {format_date_for_site(target_date)}; "
                "not booking another slot for that date."
            )
        recovered_outcome = await recover_basket_state_if_present(
            page,
            slot,
            target_date,
            config,
            account,
            logger,
        )
        if recovered_outcome is not None:
            return recovered_outcome

        if await current_slot_is_unavailable(page, slot):
            logger.info(
                "The final booking button disappeared because %s became unavailable; "
                "continuing to the next preference.",
                slot.label,
            )
            await close_open_slot_panel(page, slot, logger)
            return "unconfirmed"
        raise

    final_button_text = await read_final_book_button_text(final_button)
    logger.info(
        "Final booking button for %s: %s",
        slot.label,
        final_button_text or "(no readable label)",
    )
    paid_amounts = nonzero_prices_in_text(final_button_text)
    if paid_amounts:
        logger.warning(
            "The final booking button for %s shows a non-zero price (£%s); refusing "
            "to book a paid slot and continuing to the next preference.",
            slot.label,
            ", £".join(paid_amounts),
        )
        await close_open_slot_panel(page, slot, logger)
        return "unconfirmed"

    lease_error_baseline = await read_lease_creation_error_count(page)
    if lease_error_baseline is None:
        logger.warning(
            "Could not establish the pre-submit lease-error state for %s; any "
            "unconfirmed result will use the bounded fresh-session recovery path.",
            slot.label,
        )

    try:
        await final_button.click()
    except Exception as exc:  # noqa: BLE001 - click may already have reached the site
        return await recover_or_stop_after_unknown_final_action(
            page,
            slot,
            target_date,
            config,
            account,
            logger,
            exc,
            lease_error_baseline=lease_error_baseline,
        )
    logger.info("Clicked final Book Badminton confirmation for %s", slot.label)
    try:
        try:
            await page.wait_for_load_state("networkidle", timeout=5_000)
        except PlaywrightTimeoutError:
            logger.info(
                "Network did not reach idle promptly after confirming %s; "
                "continuing to wait for confirmation page.",
                slot.label,
            )
        confirmation_detected = await wait_for_booking_confirmation_page(
            page,
            slot,
            config,
            account,
            logger,
            lease_error_baseline=lease_error_baseline,
        )
        if confirmation_detected:
            return "confirmed"

        recovered_outcome = await recover_basket_state_if_present(
            page,
            slot,
            target_date,
            config,
            account,
            logger,
        )
        if recovered_outcome is not None:
            return recovered_outcome

        post_submit_lease_error_count = await read_lease_creation_error_count(page)
        if (
            lease_error_baseline is not None
            and post_submit_lease_error_count is not None
            and post_submit_lease_error_count > lease_error_baseline
        ):
            logger.warning(
                "The site explicitly rejected temporary reservation creation for %s, "
                "and no confirmation or basket item exists; continuing safely.",
                slot.label,
            )
            await close_open_slot_panel(page, slot, logger)
            return "lease-rejected"

        if await current_slot_is_unavailable(page, slot):
            logger.info(
                "%s became unavailable without a confirmation or basket item; "
                "continuing to the next preference.",
                slot.label,
            )
            await close_open_slot_panel(page, slot, logger)
            return "unconfirmed"

        raise BasketRecoveryError(
            f"The final booking action for {slot.label} produced neither a "
            "confirmation nor a recoverable basket item. Retrying with a fresh login."
        )
    except (AccessBlockerError, BasketRecoveryError):
        raise
    except Exception as exc:  # noqa: BLE001 - submission has already been sent
        return await recover_or_stop_after_unknown_final_action(
            page,
            slot,
            target_date,
            config,
            account,
            logger,
            exc,
            lease_error_baseline=lease_error_baseline,
        )


async def book_best_available_slot(
    page: Page,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
    target_date: date,
    preferences: Sequence[SlotPreference],
    phase_name: str,
    booking_flow_started_at: float | None = None,
    claim_slot: Callable[[SlotPreference], bool] | None = None,
    release_slot: Callable[[SlotPreference], bool] | None = None,
) -> BookingAttemptResult | None:
    if not preferences:
        logger.info("No slot preferences were configured for the %s phase.", phase_name)
        return None

    logger.info("Checking %s slots in priority order.", phase_name)
    visible_slots = await list_visible_bookable_slots(page, preferences)
    if booking_flow_started_at is not None:
        logger.info(
            "Timing | login page open -> preferred slot availability resolved: %.3fs",
            perf_counter() - booking_flow_started_at,
        )
    if visible_slots:
        logger.info("Currently bookable preferred slots: %s", ", ".join(visible_slots))
    else:
        logger.info("No preferred slots appear bookable from the current page state.")

    planned_slot = pick_best_available_slot(visible_slots, preferences)
    if planned_slot is not None:
        logger.info("Best currently available %s slot: %s", phase_name, planned_slot.label)

    last_unconfirmed_slot: SlotPreference | None = None
    for slot in preferences:
        try:
            outcome = await try_book_slot(
                page,
                slot.start_time,
                slot.court_number,
                target_date,
                config,
                account,
                logger,
                claim_slot,
            )
        except BasketRecoveryError as exc:
            if exc.slot is None:
                exc.slot = slot
            raise
        if outcome in {
            "unconfirmed",
            "lease-rejected",
            "overbooking-rejected",
        }:
            if release_slot is not None and release_slot(slot):
                logger.info(
                    "Released the coordinated claim for %s after a definitive failed attempt.",
                    slot.label,
                )
            last_unconfirmed_slot = slot
            if outcome == "lease-rejected":
                logger.warning(
                    "Temporary reservation creation was explicitly rejected for %s; "
                    "refreshing and continuing to the next preferred slot.",
                    slot.label,
                )
                await refresh_available_spaces_after_rejection(
                    page,
                    target_date,
                    config,
                    logger,
                )
            elif outcome == "overbooking-rejected":
                logger.warning(
                    "Final checkout was explicitly rejected for %s; the matching "
                    "basket item was cleared and the calendar restored, so "
                    "continuing to the next preferred slot.",
                    slot.label,
                )
            else:
                logger.warning(
                    "No booking confirmation page was detected for %s, so continuing to the next preferred slot.",
                    slot.label,
                )
            continue
        if outcome is not None:
            return BookingAttemptResult(slot=slot, outcome=outcome)
    if last_unconfirmed_slot is not None:
        return BookingAttemptResult(slot=last_unconfirmed_slot, outcome="unconfirmed")
    return None


def get_account_logger(
    base_logger: logging.Logger,
    account: BookingAccountConfig,
) -> AccountLoggerAdapter:
    return AccountLoggerAdapter(base_logger, {"account_label": account.label})


def _phase_selection_key(account_key: str, start_time: str) -> tuple[str, str]:
    return account_key, start_time


def get_phase_selection_event(
    coordinator: BookingCoordinator,
    account_key: str,
    start_time: str,
) -> asyncio.Event:
    key = _phase_selection_key(account_key, start_time)
    return coordinator.phase_selection_ready.setdefault(key, asyncio.Event())


def publish_phase_selection(
    coordinator: BookingCoordinator,
    account_key: str,
    start_time: str,
    selection: SlotPreference | None,
) -> None:
    key = _phase_selection_key(account_key, start_time)
    ready_event = get_phase_selection_event(coordinator, account_key, start_time)

    if ready_event.is_set():
        return
    coordinator.phase_selections[key] = selection
    ready_event.set()


def release_remaining_account_phases(
    coordinator: BookingCoordinator,
    account_key: str,
    attempt_times: Sequence[str] | None = None,
) -> None:
    for start_time in attempt_times or get_account_attempt_times(account_key):
        publish_phase_selection(coordinator, account_key, start_time, None)


async def wait_for_phase_selection(
    coordinator: BookingCoordinator,
    account_key: str,
    start_time: str,
    logger: logging.Logger,
) -> SlotPreference | None:
    ready_event = get_phase_selection_event(coordinator, account_key, start_time)

    logger.info(
        "Waiting for Account A to select a %s court before Account B starts the same time.",
        start_time,
    )
    try:
        await asyncio.wait_for(
            ready_event.wait(),
            timeout=COORDINATION_WAIT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "Account A did not publish a %s selection within %ss; Account B "
            "will proceed, while exact-slot claims still prevent a collision.",
            start_time,
            COORDINATION_WAIT_TIMEOUT_SECONDS,
        )
    return coordinator.phase_selections.get(
        _phase_selection_key(account_key, start_time)
    )


async def wait_for_higher_priority_accounts(
    config: AppConfig,
    coordinator: BookingCoordinator,
    account: BookingAccountConfig,
    start_time: str,
    logger: logging.Logger,
) -> None:
    """Give A, then B, then C first choice when enabled time preferences overlap."""

    account_index = next(
        index for index, candidate in enumerate(config.accounts) if candidate.key == account.key
    )
    for higher_account in config.accounts[:account_index]:
        if start_time not in higher_account.time_priority:
            continue
        ready_event = get_phase_selection_event(
            coordinator,
            higher_account.key,
            start_time,
        )
        if ready_event.is_set():
            continue
        logger.info(
            "Waiting for %s to select or exhaust %s before %s tries the same hour.",
            higher_account.label,
            start_time,
            account.label,
        )
        try:
            await asyncio.wait_for(
                ready_event.wait(),
                timeout=ACCOUNT_PRIORITY_WAIT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "%s did not resolve %s within %ss; %s will continue, while "
                "exact-slot claims still prevent duplicate Court selection.",
                higher_account.label,
                start_time,
                ACCOUNT_PRIORITY_WAIT_TIMEOUT_SECONDS,
                account.label,
            )


def claim_slot_for_account(
    coordinator: BookingCoordinator,
    account_key: str,
    slot: SlotPreference,
) -> bool:
    owner = coordinator.slot_claim_owners.get(slot)
    if owner is not None and owner != account_key:
        return False
    coordinator.slot_claim_owners.setdefault(slot, account_key)
    publish_phase_selection(
        coordinator,
        account_key,
        slot.start_time,
        slot,
    )
    return True


def release_slot_for_account(
    coordinator: BookingCoordinator,
    account_key: str,
    slot: SlotPreference,
) -> bool:
    """Release an exact-slot claim only when it is owned by this account."""

    if coordinator.slot_claim_owners.get(slot) != account_key:
        return False
    del coordinator.slot_claim_owners[slot]
    return True


def _clock_hour(start_time: str) -> int:
    return int(start_time.split(":", 1)[0])


def _longest_consecutive_run(start_times: Iterable[str]) -> int:
    hours = sorted({_clock_hour(start_time) for start_time in start_times})
    if not hours:
        return 0
    longest = current = 1
    for previous, current_hour in zip(hours, hours[1:]):
        if current_hour == previous + 1:
            current += 1
            longest = max(longest, current)
        else:
            current = 1
    return longest


def _fallback_time_score(
    start_time: str,
    occupied_time_counts: dict[str, int],
    fallback_times: Sequence[str] = FALLBACK_TIMES,
) -> tuple[int, int, int, int, int, int]:
    """Rank a fallback by continuity first and the requested edge order last."""

    expanded_counts = dict(occupied_time_counts)
    expanded_counts[start_time] = expanded_counts.get(start_time, 0) + 1
    expanded = set(expanded_counts)
    hours = {_clock_hour(value) for value in expanded}
    adjacent_edges = sum(hour + 1 in hours for hour in hours)
    available_pairs = [
        (first, second, priority)
        for (first, second), priority in {
            (17, 18): 6,
            (18, 19): 5,
            (16, 17): 4,
            (19, 20): 3,
            (15, 16): 2,
            (20, 21): 1,
        }.items()
        if first in hours and second in hours
    ]
    pair_priority = max(
        (priority for _, _, priority in available_pairs),
        default=0,
    )
    duplicate_in_pair = int(
        any(
            expanded_counts.get(f"{first:02d}:00", 0) >= 2
            or expanded_counts.get(f"{second:02d}:00", 0) >= 2
            for first, second, _ in available_pairs
        )
    )
    requested_tie_break = len(fallback_times) - fallback_times.index(start_time)
    return (
        int(bool(available_pairs)),
        pair_priority,
        duplicate_in_pair,
        _longest_consecutive_run(expanded),
        adjacent_edges,
        requested_tie_break,
    )


def get_coordinated_time_counts(
    coordinator: BookingCoordinator,
) -> dict[str, int]:
    """Count confirmed/provisional account assignments for each booking hour."""

    account_time_pairs = {
        (owner, slot.start_time)
        for slot, owner in coordinator.slot_claim_owners.items()
    }
    account_time_pairs.update(coordinator.active_phase_times.items())
    account_time_pairs.update(
        (owner, start_time)
        for start_time, owners in coordinator.fallback_time_owners.items()
        for owner in owners
    )
    counts: dict[str, int] = {}
    for _, start_time in account_time_pairs:
        counts[start_time] = counts.get(start_time, 0) + 1
    return counts


def reserve_next_fallback_time(
    coordinator: BookingCoordinator,
    account_key: str,
    completed_times: set[str],
    fallback_times: Sequence[str] = FALLBACK_TIMES,
) -> str | None:
    """Atomically reserve the best remaining fallback hour for one account."""

    for start_time, owners in coordinator.fallback_time_owners.items():
        if (
            start_time in fallback_times
            and account_key in owners
            and start_time not in completed_times
        ):
            return start_time

    occupied_time_counts = get_coordinated_time_counts(coordinator)
    candidates = [
        start_time
        for start_time in fallback_times
        if start_time not in completed_times
        and occupied_time_counts.get(start_time, 0) < 2
    ]
    if not candidates:
        return None

    if occupied_time_counts:
        candidates.sort(
            key=lambda value: _fallback_time_score(
                value,
                occupied_time_counts,
                fallback_times,
            ),
            reverse=True,
        )
    else:
        if tuple(fallback_times) == FALLBACK_TIMES:
            # Preserve the established no-anchor plan: 16:00 gives the other
            # unbooked accounts the best chance to create a 15:00-17:00 pair.
            empty_plan_priority = {"16:00": 3, "15:00": 2, "19:00": 1}
            candidates.sort(
                key=lambda value: empty_plan_priority[value],
                reverse=True,
            )
        else:
            # A deliberately edited pool uses the administrator's drag order
            # when there is no primary anchor to coordinate around.
            candidates.sort(key=fallback_times.index)

    selected_time = candidates[0]
    coordinator.fallback_time_owners.setdefault(selected_time, set()).add(account_key)
    return selected_time


def release_fallback_time_for_account(
    coordinator: BookingCoordinator,
    account_key: str,
    start_time: str,
) -> bool:
    owners = coordinator.fallback_time_owners.get(start_time)
    if owners is None or account_key not in owners:
        return False
    owners.remove(account_key)
    if not owners:
        del coordinator.fallback_time_owners[start_time]
    return True


def release_all_fallback_times_for_account(
    coordinator: BookingCoordinator,
    account_key: str,
) -> None:
    """Remove logical reservations after an account reaches a terminal outcome."""

    for start_time in tuple(coordinator.fallback_time_owners):
        release_fallback_time_for_account(coordinator, account_key, start_time)


def _configured_account(
    config: AppConfig,
    account_key: str,
) -> BookingAccountConfig | None:
    return next(
        (account for account in config.accounts if account.key == account_key),
        None,
    )


async def wait_for_primary_phase_decisions(
    config: AppConfig,
    coordinator: BookingCoordinator,
    logger: logging.Logger,
) -> None:
    """Wait for fast primary selections/exhaustion, never full confirmations."""

    events = [
        get_phase_selection_event(
            coordinator,
            configured_account.key,
            get_account_primary_time(configured_account),
        )
        for configured_account in config.accounts
    ]
    pending_count = sum(not event.is_set() for event in events)
    if pending_count:
        logger.info(
            "Waiting for %s remaining primary selection decision(s) before "
            "coordinating fallback time.",
            pending_count,
        )
        try:
            await asyncio.wait_for(
                asyncio.gather(*(event.wait() for event in events)),
                timeout=COORDINATION_WAIT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Primary coordination timed out after %ss; choosing from the "
                "currently known provisional assignments.",
                COORDINATION_WAIT_TIMEOUT_SECONDS,
            )


def build_phase_preferences(
    account: BookingAccountConfig,
    start_time: str,
    coordinator: BookingCoordinator | None = None,
) -> list[SlotPreference]:
    preferences = build_account_slot_priority(account, (start_time,))
    if coordinator is not None:
        preferences = [
            slot
            for slot in preferences
            if coordinator.slot_claim_owners.get(slot) in (None, account.key)
        ]
    return preferences


async def run_account_booking_session(
    browser,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
    coordinator: BookingCoordinator,
    progress: AccountRunProgress,
    attempt_number: int,
) -> BookingAttemptResult | None:
    context = None
    page = None
    target_date = coordinator.target_date
    try:
        context = await browser.new_context(
            locale="en-GB",
            timezone_id=config.timezone_name,
        )
        page = await context.new_page()
        booking_flow_started_at = perf_counter()

        await login(page, config, account, logger)
        logger.info(
            "Timing | session %s login page open -> login complete: %.3fs",
            attempt_number,
            perf_counter() - booking_flow_started_at,
        )

        if progress.pending_basket_slot is not None:
            pending_slot = progress.pending_basket_slot
            recovery_outcome = await resume_pending_basket_booking_after_login(
                page,
                pending_slot,
                target_date,
                config,
                account,
                logger,
            )
            if recovery_outcome == "confirmed":
                progress.pending_basket_slot = None
                return BookingAttemptResult(
                    slot=pending_slot,
                    outcome="confirmed",
                )
            if recovery_outcome in {"basket-empty", "overbooking-rejected"}:
                release_slot_for_account(
                    coordinator,
                    account.key,
                    pending_slot,
                )
                progress.pending_basket_slot = None
                logger.info(
                    "The unfinished basket for %s no longer blocks another attempt; "
                    "continuing the normal slot priority.",
                    pending_slot.label,
                )

        availability_ready = False
        local_now = get_local_now(config.timezone_name)
        if coordinator.release_at is not None and local_now < coordinator.release_at:
            logger.info(
                "Prewarming the direct Court page for %s before the scheduled release.",
                format_date_for_site(target_date),
            )
            direct_preloaded = await try_open_direct_available_spaces(
                page,
                target_date,
                config,
                account,
                logger,
                content_timeout_ms=10_000,
                require_content=False,
            )
            if not direct_preloaded:
                await open_booking_search(page, config, logger)
                logger.info(
                    "Direct preloading was unavailable; prewarming the established search form instead."
                )
                await prepare_badminton_search_form(
                    page,
                    target_date,
                    config,
                    account,
                    logger,
                )
            wait_seconds = max(
                (coordinator.release_at - get_local_now(config.timezone_name)).total_seconds(),
                0.0,
            )
            if wait_seconds > 0:
                logger.info(
                    "Release-time prewarm mode is waiting %.3fs before the refresh or search.",
                    wait_seconds,
                )
                await page.wait_for_timeout(int(wait_seconds * 1000))
            if direct_preloaded:
                availability_ready = await try_open_direct_available_spaces(
                    page,
                    target_date,
                    config,
                    account,
                    logger,
                    refresh=True,
                )
            if not availability_ready:
                if direct_preloaded:
                    await open_booking_search(page, config, logger)
                    await search_badminton(
                        page,
                        target_date,
                        config,
                        account,
                        logger,
                    )
                else:
                    await submit_badminton_search(page, config, logger)
                await open_available_spaces(
                    page,
                    target_date,
                    config,
                    account,
                    logger,
                )
                availability_ready = True
        else:
            availability_ready = await try_open_direct_available_spaces(
                page,
                target_date,
                config,
                account,
                logger,
            )
            if not availability_ready:
                await open_booking_search(page, config, logger)
                await search_badminton(page, target_date, config, account, logger)
                await open_available_spaces(
                    page,
                    target_date,
                    config,
                    account,
                    logger,
                )
                availability_ready = True

        logger.info(
            "Timing | session %s login page open -> availability route ready: %.3fs",
            attempt_number,
            perf_counter() - booking_flow_started_at,
        )
        if not availability_ready:
            raise RuntimeError("No validated availability route was opened")
        logger.info(
            "Timing | session %s login page open -> available spaces page opened: %.3fs",
            attempt_number,
            perf_counter() - booking_flow_started_at,
        )

        last_result: BookingAttemptResult | None = None
        primary_time = get_account_primary_time(account)
        explicit_time_priority = account.time_priority
        extended_fallback_announced = False
        while True:
            if explicit_time_priority:
                start_time = next(
                    (
                        value
                        for value in explicit_time_priority
                        if value not in progress.completed_times
                    ),
                    None,
                )
                if start_time is None:
                    logger.info("No untried enabled account-specific time remains.")
                    break
                is_primary_phase = start_time == explicit_time_priority[0]
                logger.info(
                    "Using %s from the account-specific slot priority.",
                    start_time,
                )
            else:
                is_primary_phase = primary_time not in progress.completed_times
                if is_primary_phase:
                    start_time = primary_time
                else:
                    await wait_for_primary_phase_decisions(config, coordinator, logger)
                    start_time = reserve_next_fallback_time(
                        coordinator,
                        account.key,
                        progress.completed_times,
                        config.fallback_times,
                    )
                    if start_time is None:
                        if not extended_fallback_announced:
                            logger.info(
                                "Configured fallback hours are exhausted; extending "
                                "from the 18:00 anchor in this order: %s.",
                                " -> ".join(EXTENDED_FALLBACK_TIMES),
                            )
                            extended_fallback_announced = True
                        start_time = reserve_next_fallback_time(
                            coordinator,
                            account.key,
                            progress.completed_times,
                            EXTENDED_FALLBACK_TIMES,
                        )
                        if start_time is None:
                            logger.info(
                                "No untried configured or extended fallback time remains."
                            )
                            break
                        logger.info(
                            "Coordinator assigned %s from the extended 18:00-anchor "
                            "fallback based on the currently selected hours.",
                            start_time,
                        )
                    else:
                        logger.info(
                            "Coordinator assigned %s as the next fallback based on the "
                            "currently selected hours.",
                            start_time,
                        )

            coordinator.active_phase_times[account.key] = start_time
            if explicit_time_priority and start_time not in explicit_time_priority:
                raise AssertionError(
                    f"Refusing to attempt disabled time {start_time} for {account.label}"
                )
            if start_time not in progress.attempted_times:
                progress.attempted_times.append(start_time)

            if explicit_time_priority:
                await wait_for_higher_priority_accounts(
                    config,
                    coordinator,
                    account,
                    start_time,
                    logger,
                )
            elif (
                is_primary_phase
                and account.key == ACCOUNT_B_KEY
                and (
                    account_a := _configured_account(config, ACCOUNT_A_KEY)
                ) is not None
                and get_account_primary_time(account_a) == start_time
            ):
                account_a_selection = await wait_for_phase_selection(
                    coordinator,
                    ACCOUNT_A_KEY,
                    start_time,
                    logger,
                )
                if account_a_selection is not None:
                    logger.info(
                        "Account A selected %s, so Account B will skip that exact slot without waiting for confirmation.",
                        account_a_selection.label,
                    )

            preferences = build_phase_preferences(
                account,
                start_time,
                coordinator,
            )

            logger.info(
                "%s booking phase targets: %s",
                start_time,
                ", ".join(slot.label for slot in preferences),
            )
            phase_result = await book_best_available_slot(
                page,
                config,
                account,
                logger,
                target_date=target_date,
                preferences=preferences,
                phase_name=start_time,
                booking_flow_started_at=(
                    booking_flow_started_at
                    if not progress.completed_times
                    else None
                ),
                claim_slot=lambda slot: claim_slot_for_account(
                    coordinator,
                    account.key,
                    slot,
                ),
                release_slot=lambda slot: release_slot_for_account(
                    coordinator,
                    account.key,
                    slot,
                ),
            )
            progress.completed_times.add(start_time)
            if coordinator.active_phase_times.get(account.key) == start_time:
                del coordinator.active_phase_times[account.key]
            if phase_result is not None:
                if booking_attempt_succeeded(phase_result):
                    if not claim_slot_for_account(
                        coordinator,
                        account.key,
                        phase_result.slot,
                    ):
                        raise AssertionError(
                            f"{account.label} returned a successful result for "
                            f"{phase_result.slot.label} without owning the coordinated "
                            "slot claim."
                        )
                last_result = phase_result
            if (
                explicit_time_priority
                and is_primary_phase
                and not booking_attempt_succeeded(phase_result)
            ):
                if progress.first_preference_screenshot is None:
                    progress.first_preference_screenshot = await save_named_screenshot(
                        page,
                        (
                            f"first-preference-unavailable-{target_date.isoformat()}-"
                            f"{account.key}-{start_time}"
                        ),
                        config.timezone_name,
                        logger,
                    )
                key = _phase_selection_key(account.key, start_time)
                coordinator.phase_selections[key] = None
                get_phase_selection_event(
                    coordinator,
                    account.key,
                    start_time,
                ).set()
            elif phase_result is None:
                publish_phase_selection(
                    coordinator,
                    account.key,
                    start_time,
                    None,
                )
            if booking_attempt_succeeded(phase_result):
                break
            if not explicit_time_priority and not is_primary_phase:
                if release_fallback_time_for_account(
                    coordinator,
                    account.key,
                    start_time,
                ):
                    logger.info(
                        "Released the coordinated fallback-time reservation for %s "
                        "after the phase was exhausted.",
                        start_time,
                    )

        if not config.dry_run and not booking_attempt_succeeded(last_result):
            await log_available_spaces_diagnostics_best_effort(
                page,
                config,
                account,
                logger,
            )

        if config.debug_pause_seconds > 0:
            logger.info(
                "DEBUG_PAUSE_SECONDS=%s so pausing on the available spaces page.",
                config.debug_pause_seconds,
            )
            await page.wait_for_timeout(config.debug_pause_seconds * 1000)
        return last_result
    except Exception:
        if page is not None:
            await save_failure_screenshot(
                page,
                f"{account.label}-session-{attempt_number}-failure",
                config.timezone_name,
                logger,
            )
        raise
    finally:
        if page is not None:
            try:
                await page.close()
                logger.info("Page closed for session attempt %s.", attempt_number)
            except PlaywrightError as exc:
                logger.warning("Failed to close page cleanly: %s", exc)
        if context is not None:
            try:
                await context.close()
                logger.info("Browser context closed for session attempt %s.", attempt_number)
            except PlaywrightError as exc:
                logger.warning("Failed to close browser context cleanly: %s", exc)


async def run_account_booking(
    browser,
    config: AppConfig,
    account: BookingAccountConfig,
    base_logger: logging.Logger,
    coordinator: BookingCoordinator,
) -> int:
    logger = get_account_logger(base_logger, account)
    progress = AccountRunProgress()
    logger.info(
        "HEADLESS=%s DRY_RUN=%s TIMEZONE=%s",
        config.headless,
        config.dry_run,
        config.timezone_name,
    )
    logger.info("Target booking date is %s", format_date_for_site(coordinator.target_date))
    booking_owner_email = normalize_booking_recipient(account.username)
    if booking_owner_email is not None:
        logger.info("Booking owner email is %s", booking_owner_email)
    else:
        logger.warning(
            "The account username is not an email address; a cancellation-reminder "
            "recipient cannot be frozen for this booking."
        )
    logger.info(
        "Booking time priority is %s; active target weekdays are %s; court order is %s.",
        " -> ".join(account.time_priority) or "none",
        ", ".join(str(day + 1) for day in account.booking_weekdays) or "none",
        " -> ".join(str(court) for court in account.court_priority),
    )
    if coordinator.release_at is not None:
        logger.info(
            "Release-time prewarm mode is active for %s. Retries will keep "
            "the fixed target date %s.",
            coordinator.release_at.strftime("%H:%M:%S"),
            format_date_for_site(coordinator.target_date),
        )
    if config.target_date_override:
        logger.warning(
            "TARGET_DATE_OVERRIDE is active. Using override date %s instead of Europe/London today + 8 days.",
            format_date_for_site(coordinator.target_date),
        )

    try:
        for attempt_number in range(1, MAX_ACCOUNT_SESSION_ATTEMPTS + 1):
            logger.info(
                "Starting browser session attempt %s/%s.",
                attempt_number,
                MAX_ACCOUNT_SESSION_ATTEMPTS,
            )
            try:
                booking_result = await run_account_booking_session(
                    browser,
                    config,
                    account,
                    logger,
                    coordinator,
                    progress,
                    attempt_number,
                )
            except BasketRecoveryError as exc:
                if exc.slot is not None:
                    progress.pending_basket_slot = exc.slot
                if attempt_number >= MAX_ACCOUNT_SESSION_ATTEMPTS:
                    logger.exception(
                        "Booking run failed after %s basket recovery sessions: %s",
                        MAX_ACCOUNT_SESSION_ATTEMPTS,
                        exc,
                    )
                    return 1
                logger.exception(
                    "Basket recovery session %s/%s did not finish: %s",
                    attempt_number,
                    MAX_ACCOUNT_SESSION_ATTEMPTS,
                    exc,
                )
                logger.info(
                    "Closing the stuck checkout and retrying the unfinished booking "
                    "with a fresh login in %ss.",
                    ACCOUNT_RETRY_DELAY_SECONDS,
                )
                await asyncio.sleep(ACCOUNT_RETRY_DELAY_SECONDS)
                continue
            except ExistingBookingError as exc:
                progress.terminal_detail = (
                    "The account already holds a booking on this date, so no "
                    "further slot was booked."
                )
                logger.warning("Booking skipped: %s", exc)
                return 0
            except (
                AccessBlockerError,
                AuthenticationError,
                ValueError,
                TypeError,
                AssertionError,
                KeyError,
            ) as exc:
                logger.exception("Booking run failed: %s", exc)
                return 1
            except Exception as exc:  # noqa: BLE001 - bounded recovery boundary
                if attempt_number >= MAX_ACCOUNT_SESSION_ATTEMPTS:
                    logger.exception(
                        "Booking run failed: exhausted %s browser session attempts: %s",
                        MAX_ACCOUNT_SESSION_ATTEMPTS,
                        exc,
                    )
                    return 1
                logger.exception(
                    "Browser session attempt %s/%s failed: %s",
                    attempt_number,
                    MAX_ACCOUNT_SESSION_ATTEMPTS,
                    exc,
                )
                logger.info(
                    "Closing the failed session and retrying with a fresh login in %ss.",
                    ACCOUNT_RETRY_DELAY_SECONDS,
                )
                await asyncio.sleep(ACCOUNT_RETRY_DELAY_SECONDS)
                continue

            if booking_result is None:
                progress.terminal_detail = (
                    "No enabled preferred slot was available for this date."
                )
                logger.info("No preferred slots were available to book.")
            elif booking_result.outcome == "dry-run":
                progress.final_result = booking_result
                progress.terminal_detail = "Dry-run only; no booking was submitted."
                logger.info("Success: would book %s", booking_result.slot.label)
            elif booking_result.outcome == "confirmed":
                progress.final_result = booking_result
                if (
                    account.time_priority
                    and booking_result.slot.start_time == account.time_priority[0]
                ):
                    progress.terminal_detail = (
                        "The first preferred slot was booked immediately: "
                        f"{booking_result.slot.start_time} at Court "
                        f"{booking_result.slot.court_number}."
                    )
                else:
                    progress.terminal_detail = (
                        "The first preferred slot was unavailable, so another enabled "
                        f"preferred slot was booked: {booking_result.slot.start_time} "
                        f"at Court {booking_result.slot.court_number}."
                    )
                logger.info("Success: confirmed booking for %s", booking_result.slot.label)
            elif booking_result.outcome == "unconfirmed":
                progress.final_result = booking_result
                progress.terminal_detail = (
                    "An enabled preferred slot was submitted, but the booking site did "
                    "not provide explicit confirmation."
                )
                logger.warning(
                    "Tried all preferred slots in order, but none reached the booking confirmation page. Last unconfirmed attempt: %s",
                    booking_result.slot.label,
                )
            else:
                progress.final_result = booking_result
                progress.terminal_detail = (
                    "An enabled preferred slot was submitted, but its final state was "
                    "unclear."
                )
                logger.warning(
                    "Booking was submitted for %s, but no explicit confirmation signal was detected. Verify it in the site.",
                    booking_result.slot.label,
                )
            return 0

        logger.error("Booking run failed: no browser session attempt was executed.")
        return 1
    finally:
        recipient = normalize_booking_recipient(account.username)
        if recipient is not None and account.time_priority:
            first_preference_missed = bool(
                account.time_priority
                and account.time_priority[0] in progress.completed_times
                and (
                    progress.final_result is None
                    or progress.final_result.slot.start_time != account.time_priority[0]
                    or progress.final_result.outcome != "confirmed"
                )
            )
            advice = (
                "The first preferred slot may already have been taken before this "
                "booking run. Consider adjusting this weekday's slot priority if this "
                "pattern continues."
                if first_preference_missed
                else ""
            )
            final_result = progress.final_result
            try:
                record_path = save_booking_attempt_record(
                    BookingAttemptRecord(
                        booking_date=coordinator.target_date,
                        account_label=account.label,
                        recipient=recipient,
                        preferred_times=tuple(account.time_priority),
                        attempted_times=tuple(progress.attempted_times),
                        outcome=(
                            final_result.outcome
                            if final_result is not None
                            else "not-booked"
                        ),
                        booked_start_time=(
                            final_result.slot.start_time
                            if final_result is not None
                            and final_result.outcome == "confirmed"
                            else None
                        ),
                        booked_court_number=(
                            final_result.slot.court_number
                            if final_result is not None
                            and final_result.outcome == "confirmed"
                            else None
                        ),
                        summary=progress.terminal_detail,
                        advice=advice,
                        screenshot_path=relative_screenshot_path(
                            progress.first_preference_screenshot
                        ),
                        recorded_at=datetime.now(ZoneInfo(config.timezone_name)),
                    )
                )
                logger.info("Saved booking-attempt record to %s", record_path)
            except Exception as exc:  # noqa: BLE001 - recording must not change booking outcome
                logger.warning(
                    "Could not save the booking-attempt record: %s",
                    type(exc).__name__,
                )
        coordinator.active_phase_times.pop(account.key, None)
        release_all_fallback_times_for_account(coordinator, account.key)
        release_remaining_account_phases(
            coordinator,
            account.key,
            account.time_priority or None,
        )


def confirmed_bookings_for_target(
    target_date: date,
    *,
    logs_dir: Path = LOGS_DIR,
) -> tuple[ConfirmedBooking, ...]:
    """Return the latest durable confirmations for one target date."""

    return tuple(
        booking
        for booking in collect_confirmed_bookings(logs_dir)
        if booking.booking_date == target_date
    )


def live_verified_bookings_for_target(
    target_date: date,
    *,
    state_path: Path | None = None,
) -> tuple[ConfirmedBooking, ...]:
    """Bookings for one date that booking_live.py last saw on My bookings.

    A stale entry only ever errs towards not booking: it either still exists or
    the owner cancelled it, and a cancelled date must not be rebooked either.
    """

    state_path = state_path or LIVE_BOOKING_STATE_FILE
    if not state_path.is_file():
        return ()
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
        bookings: list[ConfirmedBooking] = []
        for raw_account in payload.get("accounts", []):
            if raw_account.get("status") != "verified":
                continue
            for raw in raw_account.get("bookings", []):
                if date.fromisoformat(raw["booking_date"]) != target_date:
                    continue
                bookings.append(
                    ConfirmedBooking(
                        booking_date=target_date,
                        account_label=str(raw["account_label"]),
                        start_time=str(raw["start_time"]),
                        court_number=int(raw["court_number"]),
                        recipient=normalize_booking_recipient(raw.get("recipient")),
                        source="live",
                    )
                )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return ()
    return tuple(bookings)


def select_retry_accounts(
    accounts: Sequence[BookingAccountConfig],
    confirmed_bookings: Iterable[ConfirmedBooking],
) -> tuple[BookingAccountConfig, ...]:
    """Keep only account slots without a confirmed booking for the target date."""

    confirmed = tuple(confirmed_bookings)

    def account_has_confirmation(account: BookingAccountConfig) -> bool:
        account_owner = normalize_booking_recipient(account.username)
        for booking in confirmed:
            frozen_owner = normalize_booking_recipient(booking.recipient)
            if frozen_owner is not None and account_owner is not None:
                if frozen_owner.casefold() == account_owner.casefold():
                    return True
                continue
            if booking.account_label == account.label:
                return True
        return False

    return tuple(
        account for account in accounts if not account_has_confirmation(account)
    )


def account_is_opted_out_for_date(
    account: BookingAccountConfig,
    target_date: date,
    opt_outs: Sequence[BookingDateOptOut],
) -> bool:
    return account_has_booking_date_opt_out(
        account.username,
        target_date,
        opt_outs,
    )


def account_is_scheduled_for_target(
    account: BookingAccountConfig,
    target_date: date,
) -> bool:
    return bool(account_time_priority_for_target(account, target_date))


def account_time_priority_for_target(
    account: BookingAccountConfig,
    target_date: date,
) -> tuple[str, ...]:
    weekday = target_date.weekday()
    if weekday not in account.booking_weekdays:
        return ()
    if len(account.weekday_time_priorities) == len(ALL_BOOKING_WEEKDAYS):
        return tuple(account.weekday_time_priorities[weekday])
    return tuple(account.time_priority)


def account_config_for_target(
    account: BookingAccountConfig,
    target_date: date,
) -> BookingAccountConfig:
    priority = account_time_priority_for_target(account, target_date)
    return replace(
        account,
        time_priority=priority,
        primary_time=(priority[0] if priority else account.primary_time),
    )


def booking_belongs_to_date_opt_out(
    booking: ConfirmedBooking,
    opted_out_accounts: Sequence[BookingAccountConfig],
) -> bool:
    frozen_owner = normalize_booking_recipient(booking.recipient)
    for account in opted_out_accounts:
        account_owner = normalize_booking_recipient(account.username)
        if frozen_owner is not None and account_owner is not None:
            if frozen_owner.casefold() == account_owner.casefold():
                return True
            continue
        if booking.account_label == account.label:
            return True
    return False


def seed_coordinator_with_confirmed_bookings(
    coordinator: BookingCoordinator,
    confirmed_bookings: Iterable[ConfirmedBooking],
) -> None:
    """Preserve earlier-round time and Court choices during a retry round."""

    for booking in confirmed_bookings:
        slot = account_slot_by_label(booking.account_label, os.environ)
        if slot is None:
            continue
        claim_slot_for_account(
            coordinator,
            slot.key,
            SlotPreference(booking.start_time, booking.court_number),
        )


async def run_booking(
    *,
    retry_missing: bool = False,
    prewarm_retry: bool = False,
) -> int:
    config = load_config()
    logger, log_path = setup_logging(config.timezone_name)
    logger.info("Log file: %s", log_path)

    browser = None
    run_now = datetime.now(timezone.utc)
    midnight_prewarm = should_use_midnight_prewarm(
        timezone_name=config.timezone_name,
        target_date_override=config.target_date_override,
        now=run_now,
    )
    retry_release_at = (
        next_retry_release_at(config.timezone_name, now=run_now)
        if retry_missing and prewarm_retry
        else None
    )
    release_at: datetime | None = None
    if retry_release_at is not None:
        release_at = retry_release_at
        coordinator_target_date, _ = resolve_target_date(
            timezone_name=config.timezone_name,
            target_date_override=config.target_date_override,
            now=run_now,
        )
        logger.info(
            "Scheduled retry prewarm will refresh at %s.",
            release_at.strftime("%Y-%m-%d %H:%M:%S %Z"),
        )
    elif midnight_prewarm:
        local_now = get_local_now(config.timezone_name, now=run_now)
        release_at = datetime.combine(
            local_now.date() + timedelta(days=1),
            datetime.min.time(),
            tzinfo=local_now.tzinfo,
        )
        coordinator_target_date = compute_target_date_after_next_local_midnight(
            config.timezone_name,
            now=run_now,
        )
    else:
        coordinator_target_date, _ = resolve_target_date(
            timezone_name=config.timezone_name,
            target_date_override=config.target_date_override,
            now=run_now,
        )
    coordinator = BookingCoordinator(
        target_date=coordinator_target_date,
        release_at=release_at,
    )
    configured_accounts = tuple(
        account_config_for_target(account, coordinator_target_date)
        for account in config.accounts
    )
    config = replace(config, accounts=configured_accounts)
    weekday_accounts = tuple(
        account
        for account in configured_accounts
        if account_is_scheduled_for_target(account, coordinator_target_date)
    )
    skipped_by_schedule = tuple(
        account for account in configured_accounts if account not in weekday_accounts
    )
    if skipped_by_schedule:
        config = replace(config, accounts=weekday_accounts)
        logger.info(
            "Accounts skipped by their weekday/time selection for %s: %s",
            format_date_for_site(coordinator_target_date),
            ", ".join(account.label for account in skipped_by_schedule),
        )
    configured_accounts = config.accounts
    date_opt_outs = load_booking_date_opt_outs()
    opted_out_accounts = tuple(
        account
        for account in configured_accounts
        if account_is_opted_out_for_date(
            account,
            coordinator_target_date,
            date_opt_outs,
        )
    )
    if opted_out_accounts:
        config = replace(
            config,
            accounts=tuple(
                account
                for account in configured_accounts
                if account not in opted_out_accounts
            ),
        )
        logger.info(
            "Owner-cancelled account/date slots skipped for %s: %s",
            format_date_for_site(coordinator_target_date),
            ", ".join(account.label for account in opted_out_accounts),
        )
    # One slot per account per date: every run (midnight, retries and manual
    # runs) skips accounts that already hold a booking for the target date,
    # whether it was recorded in our logs or seen on the site's My bookings.
    earlier_confirmations = (
        *confirmed_bookings_for_target(coordinator_target_date),
        *live_verified_bookings_for_target(coordinator_target_date),
    )
    earlier_confirmations = tuple(
        booking
        for booking in earlier_confirmations
        if not booking_belongs_to_date_opt_out(
            booking,
            opted_out_accounts,
        )
    )
    original_accounts = config.accounts
    remaining_accounts = select_retry_accounts(
        original_accounts,
        earlier_confirmations,
    )
    skipped_labels = [
        account.label
        for account in original_accounts
        if account not in remaining_accounts
    ]
    config = replace(config, accounts=remaining_accounts)
    if retry_missing:
        logger.info(
            "Scheduled retry mode is active for target date %s.",
            format_date_for_site(coordinator_target_date),
        )
    logger.info(
        "Already confirmed account slots skipped: %s",
        ", ".join(skipped_labels) or "none",
    )
    seed_coordinator_with_confirmed_bookings(
        coordinator,
        earlier_confirmations,
    )

    logger.info(
        "Configured booking accounts: %s",
        ", ".join(account.label for account in config.accounts) or "none",
    )
    if not config.accounts:
        if skipped_labels:
            logger.info(
                "Every enabled account slot already has a confirmed booking for %s; "
                "this run exits without opening a browser.",
                format_date_for_site(coordinator_target_date),
            )
        else:
            logger.info(
                "No booking accounts require this run; exiting without opening a browser."
            )
        logger.info("Booking run completed; exit_code=0")
        return 0

    exit_code = 1
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=config.headless)
            results = await asyncio.gather(
                *[
                    run_account_booking(browser, config, account, logger, coordinator)
                    for account in config.accounts
                ]
            )
            if any(result != 0 for result in results):
                exit_code = 1
            else:
                exit_code = 0
        finally:
            if browser is not None:
                try:
                    await browser.close()
                    logger.info("Browser closed.")
                except PlaywrightError as exc:
                    logger.warning("Failed to close browser cleanly: %s", exc)

    logger.info("Booking run completed; exit_code=%d", exit_code)
    return exit_code


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Book preferred Southampton badminton slots",
    )
    parser.add_argument(
        "--retry-missing",
        action="store_true",
        help=(
            "skip account slots already confirmed for the target date and retry "
            "only the remaining enabled accounts"
        ),
    )
    parser.add_argument(
        "--prewarm-retry",
        action="store_true",
        help=(
            "when started shortly before 08:00 or 16:00, log in and preload "
            "the Court page before refreshing exactly at the boundary"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)
    if args.prewarm_retry and not args.retry_missing:
        parser.error("--prewarm-retry requires --retry-missing")
    signal.signal(signal.SIGALRM, _hard_exit_after_limit)
    signal.alarm(RUN_TIME_LIMIT_SECONDS + HARD_EXIT_GRACE_SECONDS)
    try:
        return asyncio.run(_run_with_time_limit(args))
    finally:
        signal.alarm(0)


def _hard_exit_after_limit(signum, frame) -> None:  # noqa: ARG001 - signal API
    logging.getLogger("book_badminton").error(
        "Booking run did not finish within %ss even after cancellation; exiting "
        "so the cron lock is released.",
        RUN_TIME_LIMIT_SECONDS + HARD_EXIT_GRACE_SECONDS,
    )
    logging.shutdown()
    os._exit(124)


async def _run_with_time_limit(args: argparse.Namespace) -> int:
    try:
        return await asyncio.wait_for(
            _run_booking_from_args(args),
            timeout=RUN_TIME_LIMIT_SECONDS,
        )
    except asyncio.TimeoutError:
        logging.getLogger("book_badminton").error(
            "Booking run exceeded %ss and was cancelled.",
            RUN_TIME_LIMIT_SECONDS,
        )
        return 1


async def _run_booking_from_args(args: argparse.Namespace) -> int:
    return await (
        run_booking(
            retry_missing=args.retry_missing,
            prewarm_retry=args.prewarm_retry,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
