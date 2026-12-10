from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from booking_accounts import account_label_sort_key, configured_account_labels
from booking_email import (
    ACCOUNT_LABEL_PATTERN,
    ConfirmedBooking,
    collect_confirmed_bookings,
    normalize_booking_recipient,
)
from booking_optouts import (
    STATE_FILE as OPT_OUT_STATE_FILE,
    BookingDateOptOut,
    booking_owner_has_date_opt_out,
    load_booking_date_opt_outs,
    save_booking_date_opt_outs,
)
from book_badminton import (
    AccessBlockerError,
    AppConfig,
    AuthenticationError,
    BookingAccountConfig,
    check_for_access_blockers,
    check_for_authentication_failure,
    derive_site_url,
    load_config,
    login,
)
from booking_retired import (
    RetiredAccount,
    load_retired_accounts,
    save_retired_accounts,
)


PROJECT_DIR = Path(__file__).resolve().parent
STATE_FILENAME = "live_booking_state.json"
STATE_FILE = PROJECT_DIR / STATE_FILENAME
STATE_VERSION = 1
VERIFIED = "verified"
UNAVAILABLE = "unavailable"
BOOKINGS_PATH = "account/bookings"
DATE_PATTERN = re.compile(
    r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\.?,?\s+)?"
    r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,})\.?,?\s+(\d{4}),?\s+(?:at\s+)?"
    r"(\d{1,2}[:.]\d{2})\s*([AaPp]\.?[Mm]\.?)?",
    re.IGNORECASE,
)
NO_UPCOMING_BOOKINGS_TEXT = "you have no upcoming bookings"
# A run that stalls must not hold the cron lock: kill it after this long.
LIVE_RUN_HARD_LIMIT_SECONDS = 15 * 60


class LiveBookingReadError(RuntimeError):
    """My bookings could not be read reliably; never treat that as "no bookings"."""
COURT_PATTERN = re.compile(r"\bJubilee Court\s+(\d+)\b", re.IGNORECASE)


@dataclass(frozen=True)
class AccountVerification:
    account_label: str
    recipient: str | None
    status: str
    checked_at: datetime
    bookings: tuple[ConfirmedBooking, ...]
    detail: str = ""


@dataclass(frozen=True)
class LiveBookingSnapshot:
    verification_date: date
    generated_at: datetime
    timezone_name: str
    accounts: tuple[AccountVerification, ...]


@dataclass(frozen=True)
class ReconciledBookings:
    bookings: tuple[ConfirmedBooking, ...]
    unverified_accounts: tuple[str, ...]
    verified_at: datetime | None


def _parse_booking_day(day: str, month: str, year: str) -> date | None:
    for month_format in ("%B", "%b"):
        candidate = month if month_format == "%B" else month[:3]
        try:
            return datetime.strptime(f"{day} {candidate} {year}", f"%d {month_format} %Y").date()
        except ValueError:
            continue
    return None


def _normalize_start_time(raw_time: str, meridiem: str | None) -> str | None:
    hour_text, minute_text = re.split(r"[:.]", raw_time)
    hour, minute = int(hour_text), int(minute_text)
    if meridiem:
        is_pm = meridiem.lower().startswith("p")
        if not 1 <= hour <= 12:
            return None
        hour = (hour % 12) + (12 if is_pm else 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def my_bookings_read_problem(
    *,
    reported_total: int | None,
    empty_message_shown: bool,
    card_count: int,
    unreadable_badminton_cards: int,
) -> str | None:
    """Why a My bookings read cannot be trusted, or None when it is consistent."""

    if unreadable_badminton_cards:
        return f"{unreadable_badminton_cards} badminton booking card(s) could not be parsed"
    if reported_total is not None and reported_total != card_count:
        return (
            f"the page reports {reported_total} upcoming booking(s) but "
            f"{card_count} booking card(s) were found"
        )
    if reported_total is None and card_count == 0 and not empty_message_shown:
        return "neither booking cards nor the 'no upcoming bookings' message were found"
    return None


def parse_live_booking(
    *,
    account_label: str,
    recipient: str | None,
    activity_name: str,
    date_text: str,
    location_text: str,
) -> ConfirmedBooking | None:
    if " ".join(activity_name.split()).casefold() != "badminton":
        return None
    date_match = DATE_PATTERN.search(" ".join(date_text.split()))
    court_match = COURT_PATTERN.search(" ".join(location_text.split()))
    if date_match is None or court_match is None:
        return None
    day, month, year, raw_time, meridiem = date_match.groups()
    booking_date = _parse_booking_day(day, month, year)
    start_time = _normalize_start_time(raw_time, meridiem)
    if booking_date is None or start_time is None:
        return None
    court_number = int(court_match.group(1))
    if court_number not in {1, 2, 3, 4}:
        return None
    return ConfirmedBooking(
        booking_date=booking_date,
        account_label=account_label,
        start_time=start_time,
        court_number=court_number,
        recipient=normalize_booking_recipient(recipient),
        source="live",
    )


async def read_upcoming_bookings(
    page,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
) -> tuple[ConfirmedBooking, ...]:
    bookings_url = derive_site_url(config.booking_url, BOOKINGS_PATH)
    await page.goto(bookings_url, wait_until="networkidle")
    await check_for_access_blockers(page, config, logger)
    await check_for_authentication_failure(page)
    await (
        page.get_by_text(re.compile(r"^\s*upcoming\s+bookings\s*$", re.IGNORECASE))
        .or_(page.locator(".future-activities-list"))
        .first
    ).wait_for(state="visible", timeout=20_000)
    # The list can render a moment after its heading; re-read briefly until the
    # page agrees with itself, and refuse to report anything otherwise.
    problem = "not read yet"
    bookings: list[ConfirmedBooking] = []
    for _ in range(10):
        bookings, problem = await _read_my_bookings_once(page, account)
        if problem is None:
            return _latest_per_account_and_date(bookings)
        await page.wait_for_timeout(500)
    raise LiveBookingReadError(f"My bookings for {account.label} is unreliable: {problem}")


async def _read_my_bookings_once(page, account: BookingAccountConfig):
    cards = page.locator(".future-activities-list .activity")
    card_count = await cards.count()
    bookings: list[ConfirmedBooking] = []
    unreadable_badminton_cards = 0
    for index in range(card_count):
        card = cards.nth(index)
        try:
            activity_name = await card.locator("h2").first.inner_text(timeout=2_000)
        except PlaywrightError:
            unreadable_badminton_cards += 1
            continue
        if " ".join(activity_name.split()).casefold() != "badminton":
            continue
        try:
            date_text = await card.locator(".activity-date").inner_text(timeout=2_000)
            location_text = await card.locator(".activity-location").inner_text(timeout=2_000)
        except PlaywrightError:
            unreadable_badminton_cards += 1
            continue
        booking = parse_live_booking(
            account_label=account.label,
            recipient=account.username,
            activity_name=activity_name,
            date_text=date_text,
            location_text=location_text,
        )
        if booking is None:
            unreadable_badminton_cards += 1
        else:
            bookings.append(booking)
    reported_total: int | None = None
    count_locator = page.locator(".future-activities-count")
    if await count_locator.count():
        try:
            reported_total = int(
                re.sub(r"\D", "", await count_locator.first.inner_text(timeout=2_000)) or "-1"
            )
        except (PlaywrightError, ValueError):
            reported_total = -1
    try:
        body_text = await page.locator("body").inner_text(timeout=2_000)
    except PlaywrightError:
        body_text = ""
    problem = my_bookings_read_problem(
        reported_total=reported_total,
        empty_message_shown=NO_UPCOMING_BOOKINGS_TEXT in " ".join(body_text.split()).lower(),
        card_count=card_count,
        unreadable_badminton_cards=unreadable_badminton_cards,
    )
    return bookings, problem


async def _verify_one_account(
    browser,
    config: AppConfig,
    account: BookingAccountConfig,
    logger: logging.Logger,
    checked_at: datetime,
) -> AccountVerification:
    context = await browser.new_context()
    try:
        page = await context.new_page()
        page.set_default_timeout(20_000)
        page.set_default_navigation_timeout(25_000)
        await login(page, config, account, logger)
        bookings = await read_upcoming_bookings(page, config, account, logger)
        return AccountVerification(
            account_label=account.label,
            recipient=normalize_booking_recipient(account.username),
            status=VERIFIED,
            checked_at=checked_at,
            bookings=bookings,
        )
    except AuthenticationError:
        return AccountVerification(
            account_label=account.label,
            recipient=normalize_booking_recipient(account.username),
            status=UNAVAILABLE,
            checked_at=checked_at,
            bookings=(),
            detail="login rejected",
        )
    except AccessBlockerError:
        return AccountVerification(
            account_label=account.label,
            recipient=normalize_booking_recipient(account.username),
            status=UNAVAILABLE,
            checked_at=checked_at,
            bookings=(),
            detail="access verification required",
        )
    except Exception as exc:  # noqa: BLE001 - one account must not block the others
        logger.warning(
            "Live verification failed for %s: %s",
            account.label,
            type(exc).__name__,
        )
        return AccountVerification(
            account_label=account.label,
            recipient=normalize_booking_recipient(account.username),
            status=UNAVAILABLE,
            checked_at=checked_at,
            bookings=(),
            detail=f"site check failed ({type(exc).__name__})",
        )
    finally:
        try:
            await context.close()
        except PlaywrightError:
            pass


async def verify_accounts(
    config: AppConfig,
    account_labels: Sequence[str],
    logger: logging.Logger,
    *,
    extra_accounts: Sequence[BookingAccountConfig] = (),
    now: datetime | None = None,
) -> LiveBookingSnapshot:
    timezone = ZoneInfo(config.timezone_name)
    checked_at = datetime.now(timezone) if now is None else now.astimezone(timezone)
    accounts_by_label: dict[str, list[BookingAccountConfig]] = {
        label: [] for label in account_labels
    }
    seen_accounts: set[tuple[str, str]] = set()
    for account in (*config.accounts, *extra_accounts):
        identity = (account.label, account.username.casefold())
        if account.label not in accounts_by_label or identity in seen_accounts:
            continue
        accounts_by_label[account.label].append(account)
        seen_accounts.add(identity)
    results: list[AccountVerification] = []
    available_accounts = [
        account
        for label in account_labels
        for account in accounts_by_label.get(label, ())
    ]
    missing_labels = [
        label for label in account_labels if not accounts_by_label.get(label)
    ]

    if available_accounts:
        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                try:
                    for account in available_accounts:
                        results.append(
                            await _verify_one_account(
                                browser,
                                config,
                                account,
                                logger,
                                checked_at,
                            )
                        )
                finally:
                    try:
                        await browser.close()
                    except PlaywrightError:
                        logger.warning("Live-verification browser did not close cleanly.")
        except Exception as exc:  # noqa: BLE001 - snapshot must record the fallback
            logger.warning(
                "Live booking browser could not start: %s",
                type(exc).__name__,
            )
            completed_identities = {
                (result.account_label, (result.recipient or "").casefold())
                for result in results
            }
            results.extend(
                AccountVerification(
                    account_label=account.label,
                    recipient=normalize_booking_recipient(account.username),
                    status=UNAVAILABLE,
                    checked_at=checked_at,
                    bookings=(),
                    detail=f"browser unavailable ({type(exc).__name__})",
                )
                for account in available_accounts
                if (
                    account.label,
                    (normalize_booking_recipient(account.username) or "").casefold(),
                )
                not in completed_identities
            )

    results.extend(
        AccountVerification(
            account_label=label,
            recipient=None,
            status=UNAVAILABLE,
            checked_at=checked_at,
            bookings=(),
            detail="credentials unavailable",
        )
        for label in missing_labels
    )
    result_order = {label: index for index, label in enumerate(account_labels)}
    return LiveBookingSnapshot(
        verification_date=checked_at.date(),
        generated_at=checked_at,
        timezone_name=config.timezone_name,
        accounts=tuple(
            sorted(
                results,
                key=lambda item: (
                    result_order[item.account_label],
                    (item.recipient or "").casefold(),
                ),
            )
        ),
    )


def _latest_per_account_and_date(
    bookings: Iterable[ConfirmedBooking],
) -> tuple[ConfirmedBooking, ...]:
    latest: dict[tuple[date, str, str], ConfirmedBooking] = {}
    for booking in bookings:
        recipient = normalize_booking_recipient(booking.recipient)
        owner_identity = recipient.casefold() if recipient is not None else ""
        latest[
            (booking.booking_date, booking.account_label, owner_identity)
        ] = booking
    return tuple(
        sorted(
            latest.values(),
            key=lambda item: (
                item.booking_date,
                item.start_time,
                item.court_number,
                item.account_label,
            ),
        )
    )


def _booking_to_json(booking: ConfirmedBooking) -> dict[str, object]:
    return {
        "booking_date": booking.booking_date.isoformat(),
        "account_label": booking.account_label,
        "start_time": booking.start_time,
        "court_number": booking.court_number,
        "recipient": booking.recipient,
        "source": booking.source,
    }


def _snapshot_to_json(snapshot: LiveBookingSnapshot) -> dict[str, object]:
    return {
        "version": STATE_VERSION,
        "verification_date": snapshot.verification_date.isoformat(),
        "generated_at": snapshot.generated_at.isoformat(),
        "timezone_name": snapshot.timezone_name,
        "accounts": [
            {
                "account_label": account.account_label,
                "recipient": account.recipient,
                "status": account.status,
                "checked_at": account.checked_at.isoformat(),
                "detail": account.detail,
                "bookings": [
                    _booking_to_json(booking) for booking in account.bookings
                ],
            }
            for account in snapshot.accounts
        ],
    }


def save_snapshot(
    snapshot: LiveBookingSnapshot,
    path: Path = STATE_FILE,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(_snapshot_to_json(snapshot), stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def load_snapshot(path: Path = STATE_FILE) -> LiveBookingSnapshot | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") != STATE_VERSION:
            raise ValueError("unsupported version")
        timezone_name = str(payload["timezone_name"])
        verification_date = date.fromisoformat(payload["verification_date"])
        generated_at = datetime.fromisoformat(payload["generated_at"])
        accounts: list[AccountVerification] = []
        for raw_account in payload["accounts"]:
            label = str(raw_account["account_label"])
            if re.fullmatch(ACCOUNT_LABEL_PATTERN, label) is None:
                raise ValueError("unsupported account label")
            status = str(raw_account["status"])
            if status not in {VERIFIED, UNAVAILABLE}:
                raise ValueError("unsupported verification status")
            bookings = tuple(
                ConfirmedBooking(
                    booking_date=date.fromisoformat(raw["booking_date"]),
                    account_label=str(raw["account_label"]),
                    start_time=datetime.strptime(
                        str(raw["start_time"]),
                        "%H:%M",
                    ).strftime("%H:%M"),
                    court_number=int(raw["court_number"]),
                    recipient=normalize_booking_recipient(raw.get("recipient")),
                    source="live",
                )
                for raw in raw_account.get("bookings", [])
            )
            accounts.append(
                AccountVerification(
                    account_label=label,
                    recipient=normalize_booking_recipient(
                        raw_account.get("recipient")
                    ),
                    status=status,
                    checked_at=datetime.fromisoformat(raw_account["checked_at"]),
                    bookings=bookings,
                    detail=str(raw_account.get("detail", "")),
                )
            )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read live-booking state safely: {path}") from exc
    return LiveBookingSnapshot(
        verification_date=verification_date,
        generated_at=generated_at,
        timezone_name=timezone_name,
        accounts=tuple(accounts),
    )


def merge_snapshots(
    existing: LiveBookingSnapshot | None,
    update: LiveBookingSnapshot,
    *,
    replace_labels: Iterable[str] = (),
) -> LiveBookingSnapshot:
    if existing is None or existing.verification_date != update.verification_date:
        return update
    replaced = set(replace_labels)

    def identity(item: AccountVerification) -> tuple[str, str]:
        return item.account_label, (item.recipient or "").casefold()

    accounts = {
        identity(item): item
        for item in existing.accounts
        if item.account_label not in replaced
    }
    accounts.update({identity(item): item for item in update.accounts})
    labels = tuple(
        dict.fromkeys(
            (*configured_account_labels(os.environ), *(item.account_label for item in accounts.values()))
        )
    )
    order = {label: index for index, label in enumerate(labels)}
    return LiveBookingSnapshot(
        verification_date=update.verification_date,
        generated_at=max(existing.generated_at, update.generated_at),
        timezone_name=update.timezone_name,
        accounts=tuple(
            sorted(
                accounts.values(),
                key=lambda item: (
                    order[item.account_label],
                    (item.recipient or "").casefold(),
                ),
            )
        ),
    )


def reconcile_bookings(
    recorded_bookings: Iterable[ConfirmedBooking],
    snapshot: LiveBookingSnapshot | None,
    as_of_date: date,
    booking_date_opt_outs: Sequence[BookingDateOptOut] = (),
) -> ReconciledBookings:
    recorded = tuple(
        booking
        for booking in recorded_bookings
        if not booking_owner_has_date_opt_out(
            booking.recipient,
            booking.booking_date,
            booking_date_opt_outs,
        )
    )
    future_labels = {
        booking.account_label
        for booking in recorded
        if booking.booking_date >= as_of_date
    }
    if snapshot is None or snapshot.verification_date != as_of_date:
        return ReconciledBookings(
            bookings=_latest_per_account_and_date(recorded),
            unverified_accounts=tuple(
                label
                for label in sorted(future_labels, key=account_label_sort_key)
            ),
            verified_at=None,
        )

    account_results: dict[str, list[AccountVerification]] = {}
    for item in snapshot.accounts:
        account_results.setdefault(item.account_label, []).append(item)

    def result_verifies_booking(
        results: Sequence[AccountVerification],
        booking: ConfirmedBooking,
    ) -> bool:
        frozen_owner = normalize_booking_recipient(booking.recipient)
        if frozen_owner is None:
            # Legacy logs did not freeze an owner, so account position is the
            # only identity available for reconciliation.
            return bool(results) and all(
                result.status == VERIFIED for result in results
            )
        for result in results:
            checked_owner = normalize_booking_recipient(result.recipient)
            if (
                checked_owner is not None
                and checked_owner.casefold() == frozen_owner.casefold()
            ):
                return result.status == VERIFIED
        return False

    reconciled = []
    for booking in recorded:
        if booking.booking_date < as_of_date:
            reconciled.append(booking)
            continue
        results = account_results.get(booking.account_label, [])
        if not result_verifies_booking(results, booking):
            reconciled.append(booking)
    for results in account_results.values():
        for result in results:
            if result.status == VERIFIED:
                reconciled.extend(
                    booking
                    for booking in result.bookings
                    if booking.booking_date >= as_of_date
                )
    unverified_labels = {
        booking.account_label
        for booking in reconciled
        if booking.booking_date >= as_of_date
        and not result_verifies_booking(
            account_results.get(booking.account_label, []),
            booking,
        )
    }
    return ReconciledBookings(
        bookings=_latest_per_account_and_date(reconciled),
        unverified_accounts=tuple(
            label
            for label in sorted(unverified_labels, key=account_label_sort_key)
        ),
        verified_at=snapshot.generated_at,
    )


def _retired_account_config(account: RetiredAccount) -> BookingAccountConfig:
    return BookingAccountConfig(
        key=f"retired:{account.username.casefold()}",
        label=account.account_label,
        username=account.username,
        password=account.password,
        search_window_times=("15:00", "16:00", "17:00", "18:00", "19:00"),
        court_priority=(1, 2, 3, 4),
        primary_time="18:00",
    )


def _booking_has_not_ended(
    booking: ConfirmedBooking,
    now: datetime,
) -> bool:
    start_time = datetime.strptime(booking.start_time, "%H:%M").time()
    slot_end = datetime.combine(
        booking.booking_date,
        start_time,
        tzinfo=now.tzinfo,
    ) + timedelta(hours=1)
    return slot_end > now


def detect_booking_date_opt_outs(
    previous: LiveBookingSnapshot | None,
    update: LiveBookingSnapshot,
    recorded_bookings: Iterable[ConfirmedBooking],
    existing_opt_outs: Iterable[BookingDateOptOut],
) -> tuple[tuple[BookingDateOptOut, ...], tuple[BookingDateOptOut, ...]]:
    """Remember verified booking dates that disappeared for one account owner."""

    checked_at = update.generated_at
    baseline_dates: dict[str, set[date]] = {}

    if previous is not None:
        for result in previous.accounts:
            owner = normalize_booking_recipient(result.recipient)
            if owner is None or result.status != VERIFIED:
                continue
            baseline_dates.setdefault(owner.casefold(), set()).update(
                booking.booking_date
                for booking in result.bookings
                if _booking_has_not_ended(booking, checked_at)
            )

    for booking in recorded_bookings:
        owner = normalize_booking_recipient(booking.recipient)
        if owner is None or not _booking_has_not_ended(booking, checked_at):
            continue
        baseline_dates.setdefault(owner.casefold(), set()).add(booking.booking_date)

    retained = {
        opt_out.identity: opt_out
        for opt_out in existing_opt_outs
        if opt_out.booking_date >= checked_at.date()
    }
    detected: list[BookingDateOptOut] = []
    for result in update.accounts:
        owner = normalize_booking_recipient(result.recipient)
        if owner is None or result.status != VERIFIED:
            continue
        current_dates = {
            booking.booking_date
            for booking in result.bookings
            if _booking_has_not_ended(booking, checked_at)
        }
        for missing_date in sorted(
            baseline_dates.get(owner.casefold(), set()) - current_dates
        ):
            candidate = BookingDateOptOut(owner, missing_date, checked_at)
            if candidate.identity in retained:
                continue
            retained[candidate.identity] = candidate
            detected.append(candidate)

    return (
        tuple(
            sorted(
                retained.values(),
                key=lambda item: (item.booking_date, item.username.casefold()),
            )
        ),
        tuple(detected),
    )


def prune_retired_accounts(
    accounts: Sequence[RetiredAccount],
    verification: LiveBookingSnapshot,
    now: datetime,
) -> tuple[RetiredAccount, ...]:
    results = {
        (
            item.account_label,
            (normalize_booking_recipient(item.recipient) or "").casefold(),
        ): item
        for item in verification.accounts
    }
    retained: list[RetiredAccount] = []
    for account in accounts:
        result = results.get(account.identity)
        minimum_period_complete = now >= account.retain_until
        verification_succeeded = result is not None and result.status == VERIFIED
        has_unexpired_booking = bool(
            result
            and any(
                _booking_has_not_ended(booking, now)
                for booking in result.bookings
            )
        )
        if (
            not minimum_period_complete
            or not verification_succeeded
            or has_unexpired_booking
        ):
            retained.append(account)
    return tuple(retained)


def run_live_verification(
    *,
    account_labels: Sequence[str] | None = None,
    state_path: Path = STATE_FILE,
    opt_out_state_path: Path = OPT_OUT_STATE_FILE,
    logger: logging.Logger | None = None,
    now: datetime | None = None,
) -> LiveBookingSnapshot:
    effective_logger = logger or logging.getLogger("booking_live")
    config = load_config()
    retired_accounts = load_retired_accounts()
    known_labels = tuple(
        dict.fromkeys(
            (
                *configured_account_labels(os.environ),
                *(account.account_label for account in retired_accounts),
            )
        )
    )
    requested = tuple(account_labels or known_labels)
    if any(
        re.fullmatch(ACCOUNT_LABEL_PATTERN, label) is None
        or label not in known_labels
        for label in requested
    ):
        raise ValueError("Unsupported account label requested for live verification")
    active_identities = {
        (account.label, account.username.casefold()) for account in config.accounts
    }
    retired_configs = tuple(
        _retired_account_config(account)
        for account in retired_accounts
        if account.account_label in requested
        and account.identity not in active_identities
    )
    update = asyncio.run(
        verify_accounts(
            config,
            requested,
            effective_logger,
            extra_accounts=retired_configs,
            now=now,
        )
    )
    existing = load_snapshot(state_path)
    opt_outs, newly_detected_opt_outs = detect_booking_date_opt_outs(
        existing,
        update,
        collect_confirmed_bookings(PROJECT_DIR / "logs"),
        load_booking_date_opt_outs(opt_out_state_path),
    )
    save_booking_date_opt_outs(opt_outs, opt_out_state_path)
    for opt_out in newly_detected_opt_outs:
        effective_logger.info(
            "Detected removed booking for %s on %s; future automatic booking "
            "attempts for this account and date are disabled.",
            opt_out.username,
            opt_out.booking_date.isoformat(),
        )
    snapshot = merge_snapshots(
        existing,
        update,
        replace_labels=requested,
    )
    save_snapshot(snapshot, state_path)
    checked_at = update.generated_at
    retained_accounts = prune_retired_accounts(
        retired_accounts,
        update,
        checked_at,
    )
    if retained_accounts != retired_accounts:
        save_retired_accounts(retained_accounts)
        effective_logger.info(
            "Removed %d expired monitor-only account(s).",
            len(retired_accounts) - len(retained_accounts),
        )
    for result in update.accounts:
        effective_logger.info(
            "Live booking verification for %s: %s (%d upcoming badminton booking(s)).",
            result.account_label,
            result.status,
            len(result.bookings),
        )
    return snapshot


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify upcoming badminton bookings against My Bookings."
    )
    parser.add_argument(
        "--account",
        action="append",
        dest="accounts",
        help="verify only this account label; may be repeated",
    )
    return parser


def _hard_exit_after_limit(signum, frame) -> None:  # noqa: ARG001 - signal API
    logging.getLogger("booking_live").error(
        "Live booking verification exceeded %ss; exiting so the cron lock is released.",
        LIVE_RUN_HARD_LIMIT_SECONDS,
    )
    logging.shutdown()
    os._exit(124)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_argument_parser().parse_args(argv)
    signal.signal(signal.SIGALRM, _hard_exit_after_limit)
    signal.alarm(LIVE_RUN_HARD_LIMIT_SECONDS)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    try:
        run_live_verification(account_labels=args.accounts)
    except Exception as exc:  # noqa: BLE001 - cron needs a non-zero status
        logging.getLogger("booking_live").exception(
            "Live booking verification failed: %s",
            exc,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
