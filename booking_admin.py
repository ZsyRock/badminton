from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import html
import logging
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Mapping, Sequence
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from book_badminton import (
    AccessBlockerError,
    ALL_BOOKING_WEEKDAYS,
    AppConfig,
    AuthenticationError,
    BookingAccountConfig,
    DEFAULT_BOOKING_URL,
    FALLBACK_TIMES,
    TARGET_BOOKING_TIMES,
    WEEKDAY_ENV_SUFFIXES,
    build_default_time_priority,
    compute_target_date_after_next_local_midnight,
    is_supported_booking_time,
    login,
)
from booking_accounts import (
    ACCOUNT_SLOT_COUNT_ENV,
    MAX_ACCOUNT_SLOT_COUNT,
    AccountSlotSpec,
    account_slot_count,
    account_slot_by_key,
    account_slots,
)
from booking_email import (
    build_report,
    collect_attempted_booking_dates,
    collect_confirmed_bookings,
)
from booking_retired import STATE_FILE as RETIRED_ACCOUNTS_FILE
from booking_retired import RetiredAccount, retain_account


PROJECT_DIR = Path(__file__).resolve().parent
ENV_FILE = PROJECT_DIR / ".env"
LOGS_DIR = PROJECT_DIR / "logs"
TOKEN_FILE = PROJECT_DIR / ".booking_admin_token"
PASSWORD_FILE = PROJECT_DIR / ".booking_admin_password"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_PUBLIC_PATH = ""
MAX_FORM_BYTES = 32 * 1024
PASSWORD_HASH_ITERATIONS = 600_000
LOGIN_WINDOW_SECONDS = 15 * 60
MAX_LOGIN_FAILURES = 8
MAX_CREDENTIAL_VALIDATIONS = 8
MAX_GLOBAL_CREDENTIAL_VALIDATIONS = 20
CREDENTIAL_VALIDATION_WINDOW_SECONDS = 15 * 60
PENDING_ACCOUNT_TIMEOUT_SECONDS = 10 * 60
ENV_WRITE_LOCK = threading.RLock()
OFFICIAL_BOOKING_URL = DEFAULT_BOOKING_URL

# Backward-compatible aliases for callers that address the original three
# slots directly. Runtime rendering and saving use account_slots(values).
ACCOUNT_SLOTS = account_slots({})
ACCOUNT_SLOT_BY_KEY = {slot.key: slot for slot in ACCOUNT_SLOTS}


class CredentialValidationUnavailable(RuntimeError):
    """Raised when credentials cannot be checked because the site is unavailable."""


@dataclass(frozen=True)
class PendingAccountSlotView:
    """A temporary login position that has not changed the saved account count."""

    slot: AccountSlotSpec
    token: str
    remaining_seconds: int


@dataclass
class _PendingAccountSlot:
    slot: AccountSlotSpec
    token: str
    expires_at: float
    activating: bool = False


def weekday_priority_environment_name(
    slot: AccountSlotSpec,
    weekday: int,
) -> str:
    return f"{slot.time_priority_name}_{WEEKDAY_ENV_SUFFIXES[weekday]}"


def account_weekday_time_priorities(
    slot: AccountSlotSpec,
    values: Mapping[str, str],
    weekdays: Sequence[int],
    default_priority: Sequence[str],
) -> tuple[tuple[str, ...], ...]:
    priorities: list[tuple[str, ...]] = []
    for weekday in ALL_BOOKING_WEEKDAYS:
        environment_name = weekday_priority_environment_name(slot, weekday)
        if environment_name in values:
            priorities.append(parse_time_order(values.get(environment_name), ()))
        else:
            # A disabled weekday still retains an editable preference. The
            # separate weekday checkbox decides whether that row is active.
            priorities.append(tuple(default_priority))
    return tuple(priorities)


def build_next_booking_preference_forecast(
    values: Mapping[str, str],
    *,
    now: datetime | None = None,
) -> tuple[date, dict[str, tuple[str, ...]]]:
    timezone_name = values.get("TIMEZONE", "Europe/London").strip() or "Europe/London"
    timezone = ZoneInfo(timezone_name)
    local_now = datetime.now(timezone) if now is None else now.astimezone(timezone)
    target_date = compute_target_date_after_next_local_midnight(
        timezone_name,
        now=local_now,
    )
    fallback_times = parse_time_order(
        values.get("BOOKING_FALLBACK_TIMES"),
        FALLBACK_TIMES,
    )
    forecast: dict[str, list[str]] = {}
    for slot in account_slots(values):
        if not account_is_enabled(slot, values):
            continue
        weekdays = parse_weekday_selection(values.get(slot.weekdays_name))
        if target_date.weekday() not in weekdays:
            continue
        primary = values.get(slot.primary_time_name, "").strip()
        if not is_supported_booking_time(primary):
            primary = slot.default_primary_time
        priority = parse_time_order(
            values.get(slot.time_priority_name),
            build_default_time_priority(primary, fallback_times),
        )
        weekday_priorities = account_weekday_time_priorities(
            slot,
            values,
            weekdays,
            priority,
        )
        priority = weekday_priorities[target_date.weekday()]
        if not priority:
            continue
        forecast.setdefault(priority[0], []).append(
            slot.index_name
        )
    return target_date, {
        start_time: tuple(account_indexes)
        for start_time, account_indexes in forecast.items()
    }


def render_playable_slots_summary(
    values: Mapping[str, str],
    *,
    now: datetime | None = None,
) -> str:
    timezone_name = values.get("TIMEZONE", "Europe/London").strip() or "Europe/London"
    timezone = ZoneInfo(timezone_name)
    local_now = datetime.now(timezone) if now is None else now.astimezone(timezone)
    confirmed_bookings = collect_confirmed_bookings(LOGS_DIR)
    attempted_dates = collect_attempted_booking_dates(LOGS_DIR)
    from booking_live import STATE_FILE, load_snapshot, reconcile_bookings
    from booking_optouts import load_booking_date_opt_outs

    try:
        live_snapshot = load_snapshot(STATE_FILE)
    except ValueError:
        live_snapshot = None
    reconciliation = reconcile_bookings(
        confirmed_bookings,
        live_snapshot,
        local_now.date(),
        load_booking_date_opt_outs(),
    )
    forecast_date, preference_forecast = build_next_booking_preference_forecast(
        values,
        now=local_now,
    )
    _, _, report_html = build_report(
        (),
        reconciliation.bookings,
        local_now.date(),
        timezone_name,
        attempted_booking_dates=attempted_dates,
        unverified_accounts=reconciliation.unverified_accounts,
        active_account_recipients={
            slot.account_label: username
            for slot in account_slots(values)
            if account_is_enabled(slot, values)
            and (username := values.get(slot.username_name, "").strip())
        },
        preference_forecast=preference_forecast,
        preference_forecast_date=forecast_date,
    )
    marker = "<h2>Playable Slots Summary</h2>"
    if marker not in report_html:
        raise ValueError("Playable Slots Summary table was not generated")
    # Keep the same real-time "Today's playable slots" summary that heads the
    # daily email immediately above the dashboard table.  It includes the
    # live-verification warning where one is needed.
    return report_html


def parse_bool(value: str | None, *, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def parse_court_order(value: str | None, default: Sequence[int]) -> tuple[int, ...]:
    try:
        parsed = tuple(int(item.strip()) for item in (value or "").split(",") if item.strip())
    except ValueError:
        return tuple(default)
    return parsed if sorted(parsed) == [1, 2, 3, 4] else tuple(default)


def parse_time_order(
    value: str | None,
    default: Sequence[str],
) -> tuple[str, ...]:
    if value is None:
        return tuple(default)
    parsed = tuple(item.strip() for item in value.split(",") if item.strip())
    if len(set(parsed)) != len(parsed):
        return tuple(default)
    if any(not is_supported_booking_time(item) for item in parsed):
        return tuple(default)
    return parsed


def parse_weekday_selection(
    value: str | None,
    default: Sequence[int] = ALL_BOOKING_WEEKDAYS,
) -> tuple[int, ...]:
    if value is None:
        return tuple(default)
    try:
        parsed = tuple(
            int(item.strip()) for item in value.split(",") if item.strip()
        )
    except ValueError:
        return tuple(default)
    if len(set(parsed)) != len(parsed) or any(day not in ALL_BOOKING_WEEKDAYS for day in parsed):
        return tuple(default)
    return parsed


def load_admin_values(env_file: Path = ENV_FILE) -> dict[str, str]:
    return {
        key: value or ""
        for key, value in dotenv_values(env_file).items()
        if key is not None
    }


def account_is_enabled(slot: AccountSlotSpec, values: Mapping[str, str]) -> bool:
    credentials_present = bool(
        values.get(slot.username_name, "").strip()
        and values.get(slot.password_name, "").strip()
    )
    default = True if slot.key == "account_a" else credentials_present
    return parse_bool(values.get(slot.enabled_name), default=default) and credentials_present


def account_slot_count_after_logout(
    slot: AccountSlotSpec,
    values: Mapping[str, str],
) -> int:
    """Remove only a logged-out trailing slot; never renumber later accounts."""

    current_count = account_slot_count(values)
    return current_count - 1 if slot.position == current_count - 1 else current_count


def retain_logout_credentials(
    slot: AccountSlotSpec,
    values: Mapping[str, str],
    *,
    now: datetime | None = None,
    retired_accounts_file: Path = RETIRED_ACCOUNTS_FILE,
) -> RetiredAccount | None:
    username = values.get(slot.username_name, "").strip()
    password = values.get(slot.password_name, "")
    if not username or not password:
        return None
    timezone_name = values.get("TIMEZONE", "Europe/London").strip()
    timezone = ZoneInfo(timezone_name or "Europe/London")
    retired_at = datetime.now(timezone) if now is None else now.astimezone(timezone)
    return retain_account(
        slot.account_label,
        username,
        password,
        retired_at,
        path=retired_accounts_file,
    )


def quote_dotenv_value(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def update_dotenv(
    changes: Mapping[str, str],
    env_file: Path = ENV_FILE,
) -> None:
    """Atomically update selected dotenv keys without exposing their values."""

    with ENV_WRITE_LOCK:
        original = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
        remaining = dict(changes)
        output: list[str] = []
        assignment = re.compile(r"^(\s*)(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
        for line in original.splitlines(keepends=True):
            match = assignment.match(line)
            key = match.group(2) if match else None
            if key not in remaining:
                output.append(line)
                continue
            newline = "\n" if line.endswith("\n") else ""
            output.append(f"{key}={quote_dotenv_value(remaining.pop(key))}{newline}")

        if output and not output[-1].endswith("\n"):
            output[-1] += "\n"
        for key, value in remaining.items():
            output.append(f"{key}={quote_dotenv_value(value)}\n")

        env_file.parent.mkdir(parents=True, exist_ok=True)
        existing_mode = (
            stat.S_IMODE(env_file.stat().st_mode) if env_file.exists() else 0o600
        )
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{env_file.name}.",
            dir=env_file.parent,
            text=True,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.writelines(output)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary_name, existing_mode & 0o600 or 0o600)
            os.replace(temporary_name, env_file)
        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)


async def _validate_booking_credentials_async(
    username: str,
    password: str,
    booking_url: str,
    timezone_name: str,
) -> None:
    """Open an isolated browser session and require a real post-login page."""

    account = BookingAccountConfig(
        key="credential_validation",
        label="Credential validation",
        username=username,
        password=password,
        search_window_times=TARGET_BOOKING_TIMES,
        court_priority=(1, 2, 3, 4),
        primary_time="18:00",
    )
    config = AppConfig(
        booking_url=booking_url,
        timezone_name=timezone_name,
        headless=True,
        dry_run=True,
        debug_pause_seconds=0,
        target_date_override=None,
        accounts=(account,),
    )
    logger = logging.getLogger("booking-admin-credential-validation")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.propagate = False

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context = await browser.new_context()
            try:
                page = await context.new_page()
                page.set_default_timeout(15_000)
                page.set_default_navigation_timeout(20_000)
                await asyncio.wait_for(
                    login(page, config, account, logger),
                    timeout=45,
                )
            finally:
                await context.close()
        finally:
            await browser.close()


def validate_booking_credentials(
    username: str,
    password: str,
    booking_url: str = OFFICIAL_BOOKING_URL,
    timezone_name: str = "Europe/London",
) -> None:
    """Validate credentials without saving them or performing a booking."""

    try:
        asyncio.run(
            _validate_booking_credentials_async(
                username,
                password,
                booking_url,
                timezone_name,
            )
        )
    except AuthenticationError:
        raise
    except AccessBlockerError as exc:
        raise CredentialValidationUnavailable(
            "The booking website presented an access-verification page."
        ) from exc
    except (
        asyncio.TimeoutError,
        PlaywrightError,
        PlaywrightTimeoutError,
        OSError,
    ) as exc:
        raise CredentialValidationUnavailable(
            "The booking website did not respond normally during login validation."
        ) from exc


def activate_account_after_validation(
    slot: AccountSlotSpec,
    username: str,
    password: str,
    *,
    booking_url: str = OFFICIAL_BOOKING_URL,
    timezone_name: str = "Europe/London",
    env_file: Path = ENV_FILE,
    validator: Callable[[str, str, str, str], None] = validate_booking_credentials,
) -> None:
    """Persist and enable an account only after the site accepts its login."""

    validator(username, password, booking_url, timezone_name)
    with ENV_WRITE_LOCK:
        if account_slot_by_key(slot.key, load_admin_values(env_file)) is None:
            raise ValueError("This account slot was removed while login was verified")
        update_dotenv(
            {
                slot.enabled_name: "true",
                slot.username_name: username,
                slot.password_name: password,
            },
            env_file,
        )


def ensure_admin_token(token_file: Path = TOKEN_FILE) -> str:
    if token_file.exists():
        token = token_file.read_text(encoding="utf-8").strip()
        if len(token) >= 32:
            os.chmod(token_file, 0o600)
            return token
    token = secrets.token_urlsafe(32)
    token_file.write_text(token + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)
    return token


def build_admin_password_record(
    password: str,
    *,
    salt: bytes | None = None,
) -> str:
    if len(password) < 12:
        raise ValueError("The admin password must contain at least 12 characters")
    actual_salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        actual_salt,
        PASSWORD_HASH_ITERATIONS,
    )
    return f"pbkdf2_sha256${PASSWORD_HASH_ITERATIONS}${actual_salt.hex()}${digest.hex()}"


def verify_admin_password(password: str, record: str) -> bool:
    try:
        algorithm, iterations_text, salt_hex, expected_hex = record.strip().split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iterations_text)
        if iterations < PASSWORD_HASH_ITERATIONS:
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(expected_hex)
    except (TypeError, ValueError):
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
    )
    return secrets.compare_digest(actual, expected)


def save_admin_password(
    password: str,
    password_file: Path = PASSWORD_FILE,
) -> None:
    record = build_admin_password_record(password)
    password_file.write_text(record + "\n", encoding="utf-8")
    os.chmod(password_file, 0o600)


def load_admin_password_record(password_file: Path = PASSWORD_FILE) -> str:
    if not password_file.exists():
        raise ValueError(
            f"Admin password file is missing: {password_file}. "
            "Create it with booking_admin.save_admin_password()."
        )
    os.chmod(password_file, 0o600)
    record = password_file.read_text(encoding="utf-8").strip()
    if not record:
        raise ValueError(f"Admin password file is empty: {password_file}")
    return record


def render_login_page(
    base_path: str = "",
    *,
    error: str = "",
) -> str:
    action = html.escape(base_path.rstrip("/") + "/login")
    error_html = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Badminton Booking Login</title>
<style>
  *{{box-sizing:border-box}} body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#eef3f7;color:#182534;font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}}
  main{{width:min(420px,calc(100% - 32px));background:white;border:1px solid #d8e0e8;border-radius:18px;padding:28px;box-shadow:0 14px 40px rgba(23,50,77,.12)}}
  h1{{margin:0 0 8px;color:#17324d;font-size:28px}} p{{color:#617184}} form{{display:grid;gap:14px;margin-top:22px}} label{{display:grid;gap:7px;font-weight:700}} input{{width:100%;border:1px solid #bdc9d5;border-radius:10px;padding:12px;font:inherit}} button{{border:0;border-radius:10px;padding:12px 16px;background:#2563eb;color:white;font:inherit;font-weight:800;cursor:pointer}} .error{{color:#b42318;background:#fff1f0;border:1px solid #ffc9c5;border-radius:10px;padding:10px 12px}}
</style></head><body><main><h1>Badminton Booking Control</h1><p>Enter the shared admin password to continue.</p>{error_html}
<form method="post" action="{action}"><label>Admin password<input name="admin_password" type="password" autocomplete="current-password" required maxlength="256" autofocus></label><button type="submit">Log in</button></form>
</main></body></html>"""


def _render_draggable_list(
    *,
    list_id: str,
    values: Sequence[str],
    hidden_name: str,
    checkable: bool = False,
    checked_values: Sequence[str] = (),
    checkbox_name: str = "fallback_enabled",
    removable: bool = False,
) -> str:
    items: list[str] = []
    for value in values:
        escaped = html.escape(value)
        checkbox = (
            f'<input type="checkbox" name="{html.escape(checkbox_name)}" value="{escaped}"'
            f'{" checked" if value in checked_values else ""}>'
            if checkable
            else ""
        )
        label = f"Court {escaped}" if value.isdigit() else escaped
        remove_button = (
            '<button class="remove-slot" type="button" aria-label="Remove preferred slot">×</button>'
            if removable
            else ""
        )
        items.append(
            f'<li draggable="true" data-value="{escaped}"><span class="handle">⋮⋮</span>'
            f"{checkbox}<span>{label}</span>{remove_button}</li>"
        )
    return (
        f'<ul class="sortable" id="{html.escape(list_id)}">{"".join(items)}</ul>'
        f'<input type="hidden" name="{html.escape(hidden_name)}" '
        f'value="{html.escape(",".join(values))}">'
    )


def render_page(
    values: Mapping[str, str],
    csrf_token: str,
    message: str = "",
    base_path: str = "",
    *,
    message_is_error: bool = False,
    pending_account: PendingAccountSlotView | None = None,
) -> str:
    action_prefix = html.escape(base_path.rstrip("/"))
    official_booking_url = html.escape(OFFICIAL_BOOKING_URL, quote=True)
    preferred_slot_options = "".join(
        f'<option value="{hour:02d}:00"{ " selected" if hour == 14 else ""}>'
        f"{hour:02d}:00</option>"
        for hour in range(6, 23)
    )
    fallback_times = parse_time_order(
        values.get("BOOKING_FALLBACK_TIMES"),
        FALLBACK_TIMES,
    )
    account_states: list[
        tuple[
            AccountSlotSpec,
            bool,
            str,
            str,
            tuple[int, ...],
            tuple[int, ...],
            tuple[str, ...],
            tuple[tuple[str, ...], ...],
        ]
    ] = []
    visible_slots = account_slots(values)
    for slot in visible_slots:
        enabled = account_is_enabled(slot, values)
        username = values.get(slot.username_name, "").strip()
        primary = values.get(slot.primary_time_name, "").strip()
        if not is_supported_booking_time(primary):
            primary = slot.default_primary_time
        courts = parse_court_order(
            values.get(slot.court_order_name),
            slot.default_court_order,
        )
        weekdays = parse_weekday_selection(values.get(slot.weekdays_name))
        time_priority = parse_time_order(
            values.get(slot.time_priority_name),
            build_default_time_priority(primary, fallback_times),
        )
        weekday_priorities = account_weekday_time_priorities(
            slot,
            values,
            weekdays,
            time_priority,
        )
        account_states.append(
            (
                slot,
                enabled,
                username,
                primary,
                courts,
                weekdays,
                time_priority,
                weekday_priorities,
            )
        )

    enabled_count = sum(enabled for _, enabled, _, _, _, _, _, _ in account_states)

    cards: list[str] = []
    rule_rows: list[str] = []
    weekday_labels = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    for (
        slot,
        enabled,
        username,
        _primary,
        courts,
        weekdays,
        _time_priority,
        weekday_priorities,
    ) in account_states:
        status_class = "online" if enabled else "offline"
        status_text = "Active" if enabled else "Logged out"
        if enabled:
            action = f"""
              <p class="identity">{html.escape(username)}</p>
              <p class="hint">Logging out stops future automated bookings. It does not cancel slots already confirmed.</p>
              <form method="post" action="{action_prefix}/account/logout" onsubmit="return confirm('Log out {slot.display_name}? Future booking runs will stop using this account and its saved password will be removed.');">
                <input type="hidden" name="csrf" value="{html.escape(csrf_token)}">
                <input type="hidden" name="account" value="{slot.key}">
                <button class="danger" type="submit">Log out</button>
              </form>
            """
        else:
            action = f"""
              <form method="post" action="{action_prefix}/account/login" class="login-form">
                <input type="hidden" name="csrf" value="{html.escape(csrf_token)}">
                <input type="hidden" name="account" value="{slot.key}">
                <label>Email or username<input name="username" type="text" autocomplete="username" required maxlength="254"></label>
                <label>Password<input name="password" type="password" autocomplete="current-password" required maxlength="512"></label>
                <button type="submit">Verify and activate</button>
                <p class="credential-help">The account will be saved only after a successful login test. Check your details on the <a href="{official_booking_url}" target="_blank" rel="noopener noreferrer">Southampton Sport booking website</a>.</p>
              </form>
            """
        cards.append(
            f"""
            <article class="account-card">
              <div class="account-heading"><h3>{slot.display_name}</h3><span class="status {status_class}">{status_text}</span></div>
              {action}
            </article>
            """
        )

        weekday_rule_rows: list[str] = []
        for day in ALL_BOOKING_WEEKDAYS:
            day_priority = weekday_priorities[day]
            time_display_order = tuple(day_priority)
            inactive_class = " inactive" if day not in weekdays else ""
            weekday_rule_rows.append(
                f"""
                <div class="weekday-rule-row{inactive_class}" data-weekday-row>
                  <label class="weekday-toggle">
                    <input type="checkbox" name="weekdays_{slot.key}" value="{day}"{" checked" if day in weekdays else ""}>
                    <strong>{weekday_labels[day]}</strong>
                  </label>
                  <div class="weekday-priority">
                    <span class="hint">Preferred slots · tick to enable; drag to reorder</span>
                    {_render_draggable_list(list_id=f'times-{slot.key}-{day}', values=time_display_order, hidden_name=f'times_{slot.key}_{day}', checkable=True, checked_values=day_priority, checkbox_name=f'times_enabled_{slot.key}_{day}', removable=True)}
                    <div class="slot-add-control">
                      <select class="preferred-slot-select" aria-label="Preferred slot time">{preferred_slot_options}</select>
                      <button type="button" class="add-preferred-slot">Add preferred slot</button>
                    </div>
                  </div>
                </div>
                """
            )
        rule_rows.append(
            f"""
            <form method="post" action="{action_prefix}/rules" class="rule-card account-rules-form">
              <input type="hidden" name="csrf" value="{html.escape(csrf_token)}">
              <input type="hidden" name="account" value="{slot.key}">
              <details class="account-rule-details">
                <summary class="rule-summary"><span><strong>{slot.display_name}</strong><small>{status_text}</small></span><span class="expand-label">Preferences <span class="chevron" aria-hidden="true">⌄</span></span></summary>
                <div class="rule-content">
                  <p class="hint rule-help">A day applies only when its weekday box is ticked.</p>
                  <div class="weekday-rules">{''.join(weekday_rule_rows)}</div>
                  <div class="rule-footer">
                    <label>Court order <span class="hint">drag to reorder</span>
                      {_render_draggable_list(list_id=f'courts-{slot.key}', values=tuple(str(c) for c in courts), hidden_name=f'courts_{slot.key}')}
                    </label>
                    <button class="save" type="submit">Save {slot.display_name}</button>
                  </div>
                </div>
              </details>
            </form>
            """
        )

    if pending_account is not None:
        pending_slot = pending_account.slot
        cards.append(
            f"""
            <article class="account-card pending-account-card">
              <div class="account-heading"><h3>{pending_slot.display_name}</h3><span class="status offline">Awaiting login</span></div>
              <form method="post" action="{action_prefix}/account/login" class="login-form">
                <input type="hidden" name="csrf" value="{html.escape(csrf_token)}">
                <input type="hidden" name="account" value="{pending_slot.key}">
                <input type="hidden" name="pending_token" value="{html.escape(pending_account.token)}">
                <label>Email or username<input name="username" type="text" autocomplete="username" required maxlength="254"></label>
                <label>Password<input name="password" type="password" autocomplete="current-password" required maxlength="512"></label>
                <button type="submit">Verify and activate</button>
                <p class="credential-help">This temporary login box closes automatically after 10 minutes. The account position is created only after a successful login test. Check your details on the <a href="{official_booking_url}" target="_blank" rel="noopener noreferrer">Southampton Sport booking website</a>.</p>
              </form>
            </article>
            """
        )
    elif len(visible_slots) < MAX_ACCOUNT_SLOT_COUNT:
        cards.append(
            f"""
            <form method="post" action="{action_prefix}/account/add" class="account-card add-account-card">
              <input type="hidden" name="csrf" value="{html.escape(csrf_token)}">
              <button class="add-account" type="submit" aria-label="Add another booking account">
                <span aria-hidden="true">＋</span>
                <strong>Add account</strong>
              </button>
            </form>
            """
        )

    flash_class = "flash error" if message_is_error else "flash"
    flash = f'<div class="{flash_class}">{html.escape(message)}</div>' if message else ""
    try:
        playable_slots_summary = render_playable_slots_summary(values)
    except Exception:  # noqa: BLE001 - keep the control page usable if a log is corrupt
        playable_slots_summary = (
            "<h2>Playable Slots Summary</h2>"
            '<p class="hint">The booking history is temporarily unavailable.</p>'
        )
    pending_expiry_script = (
        "setTimeout(() => window.location.reload(), "
        f"{pending_account.remaining_seconds * 1000 + 250});"
        if pending_account is not None
        else ""
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Badminton Booking Control</title>
  <style>
    :root {{ color-scheme: light; --navy:#17324d; --blue:#2563eb; --green:#15803d; --red:#b42318; --line:#d8e0e8; --soft:#f4f7fa; }}
    * {{ box-sizing:border-box; }} body {{ margin:0; font:15px/1.5 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; color:#182534; background:#eef3f7; }}
    main {{ width:min(1080px,calc(100% - 32px)); margin:40px auto 80px; }}
    header {{ margin-bottom:24px; }} h1 {{ margin:0 0 6px; color:var(--navy); font-size:clamp(28px,5vw,42px); }} h2 {{ margin:0 0 16px; color:var(--navy); }} h3 {{ margin:0; }}
    .subtitle,.hint,small {{ color:#617184; }} .summary {{ display:inline-flex; gap:10px; align-items:center; padding:9px 13px; border-radius:999px; background:#dbeafe; color:#1e40af; font-weight:700; }}
    .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr)); gap:16px; }} .account-card,.panel,.rule-card {{ background:white; border:1px solid var(--line); border-radius:16px; box-shadow:0 8px 28px rgba(23,50,77,.06); }}
    .account-card {{ padding:20px; min-height:210px; }} .account-heading {{ display:flex; justify-content:space-between; gap:12px; align-items:center; }}
    .add-account-card {{ padding:0; border-style:dashed; box-shadow:none; }} .add-account {{ width:100%; min-height:208px; display:grid; place-content:center; gap:8px; background:#f8fafc; color:var(--blue); border-radius:15px; }} .add-account span {{ font-size:46px; line-height:1; font-weight:400; }}
    .status {{ padding:4px 9px; border-radius:999px; font-size:12px; font-weight:800; }} .online {{ background:#dcfce7; color:#166534; }} .offline {{ background:#f1f5f9; color:#64748b; }}
    .identity {{ overflow-wrap:anywhere; min-height:48px; margin:20px 0; }} .panel {{ margin-top:20px; padding:24px; }}
    label {{ display:grid; gap:6px; font-weight:650; }} input,select,button {{ font:inherit; }} input,select {{ width:100%; border:1px solid #bdc9d5; border-radius:9px; padding:10px 11px; background:white; }}
    button {{ border:0; border-radius:9px; padding:10px 14px; background:var(--blue); color:white; font-weight:750; cursor:pointer; }} button:hover {{ filter:brightness(.94); }} button:disabled {{ cursor:wait; opacity:.7; }} button.danger {{ background:white; color:var(--red); border:1px solid #f2b8b5; }}
    .login-form {{ display:grid; gap:11px; margin-top:16px; }} .rules {{ display:grid; gap:12px; }} .rule-card {{ display:block; padding:0; box-shadow:none; overflow:hidden; }} .rule-card small {{ display:block; }} .account-rule-details>summary {{ list-style:none; }} .account-rule-details>summary::-webkit-details-marker {{ display:none; }} .rule-summary {{ display:flex; align-items:center; justify-content:space-between; gap:18px; padding:17px 18px; cursor:pointer; user-select:none; }} .rule-summary:hover {{ background:#f8fafc; }} .expand-label {{ display:flex; align-items:center; gap:9px; color:#475569; font-weight:700; }} .chevron {{ display:inline-block; font-size:20px; line-height:1; transition:transform .15s ease; }} .account-rule-details[open] .chevron {{ transform:rotate(180deg); }} .rule-content {{ padding:0 18px 18px; border-top:1px solid var(--line); }} .rule-help {{ margin:13px 0 0; }}
    .rule-footer {{ display:flex; align-items:end; justify-content:space-between; gap:18px; }} .weekday-rules {{ display:grid; gap:8px; margin-top:14px; }} .weekday-rule-row {{ display:grid; grid-template-columns:76px minmax(0,1fr); gap:12px; align-items:center; padding:10px 12px; border:1px solid var(--line); border-radius:11px; background:#fff; transition:background .15s,color .15s; }} .weekday-rule-row.inactive {{ background:#edf1f4; color:#687789; }} .weekday-toggle {{ display:flex; align-items:center; gap:8px; }} .weekday-toggle input {{ width:auto; }} .weekday-priority {{ min-width:0; }} .rule-footer {{ margin-top:15px; }} .rule-footer label {{ min-width:0; }} .rule-footer .save {{ flex:0 0 auto; }}
    .sortable {{ display:flex; flex-wrap:wrap; gap:8px; list-style:none; margin:4px 0 0; padding:0; }} .sortable li {{ display:flex; align-items:center; gap:7px; border:1px solid #cbd5e1; border-radius:9px; background:var(--soft); padding:8px 10px; cursor:grab; user-select:none; }} .sortable li.dragging {{ opacity:.35; }} .sortable input {{ width:auto; }} .handle {{ color:#8291a3; letter-spacing:-4px; margin-right:3px; }} .remove-slot {{ display:inline-grid; place-items:center; width:20px; height:20px; padding:0; border-radius:50%; background:#e2e8f0; color:#475569; font-size:17px; line-height:1; }} .remove-slot:hover {{ background:#fecaca; color:#991b1b; }} .slot-add-control {{ display:flex; align-items:center; gap:8px; margin-top:8px; }} .slot-add-control select {{ width:112px; padding:6px 8px; }} .slot-add-control button {{ padding:7px 10px; font-size:13px; }}
    .flash {{ background:#ecfdf3; color:#166534; border:1px solid #bbf7d0; padding:12px 15px; border-radius:12px; margin-bottom:18px; }} .flash.error {{ background:#fff1f0; color:#9f1c13; border-color:#f3b7b2; }} .save {{ margin-top:18px; min-width:180px; }}
    .notice {{ margin:16px 0 20px; padding:16px 18px; background:white; border:1px solid var(--line); border-radius:14px; }} .notice p {{ margin:0; }} .notice .urgent {{ margin-top:10px; padding:10px 12px; border-radius:9px; background:#fff2cc; color:#7a4b00; }}
    .schedule-table {{ overflow:hidden; margin-bottom:20px; }} .schedule-table table {{ width:100%; min-width:0 !important; table-layout:fixed; font-size:clamp(10px,1.25vw,14px) !important; }} .schedule-table .booking-summary-table {{ display:grid; grid-template-columns:var(--summary-grid-columns); }} .schedule-table .booking-summary-table colgroup {{ display:none; }} .schedule-table .booking-summary-table thead,.schedule-table .booking-summary-table tbody,.schedule-table .booking-summary-table tr {{ display:contents; }} .schedule-table .booking-summary-table thead th {{ background:#d9eaf7; }} .schedule-table .booking-summary-table .forecast-row td {{ border-top:3px solid #64748b !important; }} .schedule-table th,.schedule-table td {{ display:flex !important; align-items:center !important; justify-content:center !important; text-align:center !important; vertical-align:middle !important; padding:6px 3px !important; overflow-wrap:anywhere; }} .schedule-table .date-column {{ width:auto !important; max-width:none !important; min-width:0 !important; white-space:nowrap !important; }} .schedule-table .coming-column {{ flex-direction:column; white-space:normal !important; font-size:inherit !important; }} .schedule-table .slot-column {{ width:auto !important; min-width:0 !important; }} .schedule-table .gap-column {{ width:auto !important; min-width:0 !important; padding:1px 0 !important; font-size:7px !important; line-height:1 !important; overflow-wrap:normal; }} .schedule-table th.gap-column {{ font-size:clamp(9px,.9vw,11px) !important; font-weight:700; }}
    .security,.credential-help {{ font-size:13px; color:#64748b; margin-top:18px; }} .credential-help {{ margin:2px 0 0; }} a {{ color:#155eef; }}
    @media(max-width:780px) {{ .grid {{ grid-template-columns:1fr; }} main {{ width:min(100% - 16px,1080px); margin-top:16px; }} .panel {{ padding:14px; }} .rule-summary {{ padding:14px; }} .rule-content {{ padding:0 12px 14px; }} .weekday-rule-row {{ grid-template-columns:58px minmax(0,1fr); padding:8px; gap:7px; }} .sortable {{ gap:5px; }} .sortable li {{ padding:6px 7px; }} .weekday-priority .sortable li {{ gap:4px; padding:5px 6px; font-size:12px; }} .weekday-priority .handle {{ margin-right:0; font-size:10px; }} .weekday-priority>.hint {{ font-size:12px; }} .rule-footer {{ align-items:stretch; flex-direction:column; }} .rule-footer .save {{ width:100%; }} .schedule-table table {{ font-size:9px !important; }} }}
  </style>
</head>
<body><main>
  <header><h1>Badminton Booking Control</h1>
    <div class="notice"><p>The accounts currently logged in will participate in booking badminton slots eight days ahead shortly after midnight each day. Accounts without a confirmed slot will retry at 08:00 and 16:00.</p><p class="urgent"><strong>If you cannot attend, please cancel at least four hours before the slot starts.</strong></p></div>
    <span class="summary">{enabled_count} active account{'s' if enabled_count != 1 else ''}</span>
  </header>
  {flash}
  <section class="panel schedule-table" id="schedule-summary" data-refresh-url="{action_prefix}/schedule-fragment">{playable_slots_summary}</section>
  <section class="grid">{''.join(cards)}</section>
  <section class="panel"><h2>Edit booking logic</h2>
    <div class="rules">{''.join(rule_rows)}</div>
    <p class="security">Changes are written atomically to the private local configuration and are used by the next booking run. Passwords are never displayed by this page.</p>
  </section>
</main>
<script>
  document.querySelectorAll('.sortable').forEach(list => {{
    let dragged = null;
    list.addEventListener('dragstart', event => {{ dragged = event.target.closest('li'); if (dragged) dragged.classList.add('dragging'); }});
    list.addEventListener('dragend', () => {{ if (dragged) dragged.classList.remove('dragging'); dragged = null; sync(list); }});
    list.addEventListener('dragover', event => {{
      event.preventDefault(); if (!dragged) return;
      const target = event.target.closest('li'); if (!target || target === dragged) return;
      const box = target.getBoundingClientRect();
      list.insertBefore(dragged, event.clientX < box.left + box.width / 2 ? target : target.nextSibling);
    }});
    function sync(node) {{ node.nextElementSibling.value = [...node.querySelectorAll('li')].map(item => item.dataset.value).join(','); }}
  }});
  function syncSortable(list) {{
    list.nextElementSibling.value = [...list.querySelectorAll('li')].map(item => item.dataset.value).join(',');
  }}
  document.querySelectorAll('.sortable').forEach(list => list.addEventListener('click', event => {{
    const remove = event.target.closest('.remove-slot');
    if (!remove) return;
    event.preventDefault();
    remove.closest('li').remove();
    syncSortable(list);
  }}));
  document.querySelectorAll('.slot-add-control').forEach(control => {{
    control.querySelector('.add-preferred-slot').addEventListener('click', () => {{
      const timeSelect = control.querySelector('.preferred-slot-select');
      const value = timeSelect.value;
      const priority = control.parentElement.querySelector('ul.sortable');
      if (!priority) return;
      if ([...priority.querySelectorAll('li')].some(item => item.dataset.value === value)) return;
      const item = document.createElement('li');
      item.draggable = true; item.dataset.value = value;
      const handle = document.createElement('span'); handle.className = 'handle'; handle.textContent = '⋮⋮';
      const enabled = document.createElement('input'); enabled.type = 'checkbox'; enabled.name = priority.id.replace(/^times-/, 'times_enabled_').replace('-', '_'); enabled.value = value; enabled.checked = true;
      const label = document.createElement('span'); label.textContent = value;
      const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'remove-slot'; remove.setAttribute('aria-label', 'Remove preferred slot'); remove.textContent = '×';
      item.append(handle, enabled, label, remove); priority.append(item); syncSortable(priority);
    }});
  }});
  document.querySelectorAll('.weekday-toggle input[type="checkbox"]').forEach(input => {{
    const update = () => input.closest('[data-weekday-row]').classList.toggle('inactive', !input.checked);
    input.addEventListener('change', update); update();
  }});
  document.querySelectorAll('.account-rules-form').forEach(form => form.addEventListener('submit', () => {{
    form.querySelectorAll('.sortable').forEach(list => {{ list.nextElementSibling.value = [...list.querySelectorAll('li')].map(item => item.dataset.value).join(','); }});
    const button = form.querySelector('button[type="submit"]'); button.disabled = true; button.textContent = 'Saving…';
  }}));
  document.querySelectorAll('.login-form').forEach(form => form.addEventListener('submit', () => {{ const button = form.querySelector('button[type="submit"]'); button.disabled = true; button.textContent = 'Verifying login…'; }}));
  {pending_expiry_script}
  const scheduleSummary = document.getElementById('schedule-summary');
  async function refreshScheduleSummary() {{
    if (!scheduleSummary || document.hidden) return;
    try {{
      const response = await fetch(scheduleSummary.dataset.refreshUrl, {{ cache:'no-store', credentials:'same-origin' }});
      if (response.ok) scheduleSummary.innerHTML = await response.text();
    }} catch (_error) {{}}
  }}
  setInterval(refreshScheduleSummary, 30000);
  document.addEventListener('visibilitychange', () => {{ if (!document.hidden) refreshScheduleSummary(); }});
</script></body></html>"""


class BookingAdminHandler(BaseHTTPRequestHandler):
    server_version = "BadmintonAdmin/1.0"

    @property
    def admin_token(self) -> str:
        return self.server.admin_token  # type: ignore[attr-defined]

    @property
    def public_base_path(self) -> str:
        return self.server.public_base_path  # type: ignore[attr-defined]

    @property
    def admin_password_record(self) -> str:
        return self.server.admin_password_record  # type: ignore[attr-defined]

    @property
    def password_required(self) -> bool:
        return self.server.password_required  # type: ignore[attr-defined]

    def _internal_path(self, path: str) -> str:
        base_path = self.public_base_path
        if base_path and (path == base_path or path.startswith(base_path + "/")):
            stripped = path[len(base_path) :]
            return stripped or "/"
        return path

    def _public_location(self, path: str) -> str:
        normalized = "/" + path.lstrip("/")
        return self.public_base_path + normalized

    def log_message(self, format: str, *args: object) -> None:
        # Capability URLs contain the private access token. Do not copy request
        # targets into systemd or reverse-proxy-adjacent logs.
        return

    def _is_authenticated(self) -> bool:
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get("badminton_admin")
        return bool(morsel and secrets.compare_digest(morsel.value, self.admin_token))

    def _login_client_key(self) -> str:
        forwarded = self.headers.get("X-Forwarded-For", "").split(",", 1)[0].strip()
        return forwarded[:128] or self.client_address[0]

    def _login_is_rate_limited(self) -> bool:
        return self.server.login_is_rate_limited(  # type: ignore[attr-defined]
            self._login_client_key()
        )

    def _record_login_failure(self) -> None:
        self.server.record_login_failure(self._login_client_key())  # type: ignore[attr-defined]

    def _clear_login_failures(self) -> None:
        self.server.clear_login_failures(self._login_client_key())  # type: ignore[attr-defined]

    def _send_control_error(
        self,
        message: str,
        *,
        status: HTTPStatus,
    ) -> None:
        values = load_admin_values()
        self._send_html(
            render_page(
                values,
                self.admin_token,
                message,
                self.public_base_path,
                message_is_error=True,
                pending_account=self.server.pending_account_slot(values),  # type: ignore[attr-defined]
            ),
            status=status,
        )

    def _send_html(
        self,
        content: str,
        *,
        status: HTTPStatus = HTTPStatus.OK,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        body = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=()",
        )
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        )
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str, *, set_cookie: bool = False) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        if set_cookie:
            secure = (
                self.headers.get("X-Forwarded-Proto", "").lower() == "https"
                or self.headers.get("Host", "").split(":", 1)[0].endswith(".ts.net")
            )
            self.send_header(
                "Set-Cookie",
                f"badminton_admin={self.admin_token}; HttpOnly; SameSite=Strict; "
                f"Path=/; Max-Age=2592000{'; Secure' if secure else ''}",
            )
        self.end_headers()

    def _require_authentication(self) -> bool:
        if self._is_authenticated():
            return True
        self._send_html(
            render_login_page(
                self.public_base_path,
                error="Please log in before changing booking settings.",
            ),
            status=HTTPStatus.UNAUTHORIZED,
        )
        return False

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlsplit(self.path)
        internal_path = self._internal_path(parsed.path)
        if internal_path.startswith("/access/"):
            supplied_token = internal_path.removeprefix("/access/").strip("/")
            if supplied_token and secrets.compare_digest(
                supplied_token,
                self.admin_token,
            ):
                self._redirect(self._public_location("/"), set_cookie=True)
                return
            self._send_html(
                "<!doctype html><title>Invalid access link</title>"
                "<h1>Invalid or expired access link</h1>"
                "<p>Ask the owner for the latest complete URL.</p>",
                status=HTTPStatus.UNAUTHORIZED,
            )
            return
        if internal_path == "/health":
            self._send_html("ok")
            return
        if internal_path == "/schedule-fragment":
            if self.password_required and not self._is_authenticated():
                self._send_html(
                    "Authentication required",
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return
            self._send_html(
                render_playable_slots_summary(load_admin_values())
            )
            return
        if internal_path != "/":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        query = parse_qs(parsed.query)
        supplied_token = query.get("token", [""])[0]
        if supplied_token and secrets.compare_digest(supplied_token, self.admin_token):
            self._redirect(self._public_location("/"), set_cookie=True)
            return
        if self.password_required and not self._is_authenticated():
            self._send_html(render_login_page(self.public_base_path))
            return
        message = query.get("message", [""])[0][:240]
        values = load_admin_values()
        self._send_html(
            render_page(
                values,
                self.admin_token,
                message,
                self.public_base_path,
                pending_account=self.server.pending_account_slot(values),  # type: ignore[attr-defined]
            )
        )

    def _read_form(self) -> dict[str, list[str]] | None:
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return None
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return None
        if content_length <= 0 or content_length > MAX_FORM_BYTES:
            self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return None
        return parse_qs(
            self.rfile.read(content_length).decode("utf-8"),
            keep_blank_values=True,
        )

    def _validate_post(self, form: Mapping[str, list[str]]) -> bool:
        supplied = form.get("csrf", [""])[0]
        if not secrets.compare_digest(supplied, self.admin_token):
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        return True

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        path = self._internal_path(urlsplit(self.path).path)
        if path == "/login":
            form = self._read_form()
            if form is not None:
                self._admin_login(form)
            return
        if self.password_required and not self._require_authentication():
            return
        form = self._read_form()
        if form is None or not self._validate_post(form):
            return
        try:
            if path == "/account/logout":
                self._logout_account(form)
            elif path == "/account/login":
                self._login_account(form)
            elif path == "/account/add":
                self._add_account_slot()
            elif path == "/rules":
                self._save_rules(form)
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_html(
                f"<!doctype html><title>Invalid request</title><h1>Invalid request</h1><p>{html.escape(str(exc))}</p>",
                status=HTTPStatus.BAD_REQUEST,
            )

    def _admin_login(self, form: Mapping[str, list[str]]) -> None:
        if self._login_is_rate_limited():
            self._send_html(
                render_login_page(
                    self.public_base_path,
                    error="Too many failed attempts. Try again in 15 minutes.",
                ),
                status=HTTPStatus.TOO_MANY_REQUESTS,
            )
            return
        password = form.get("admin_password", [""])[0]
        if len(password) > 256 or not verify_admin_password(
            password,
            self.admin_password_record,
        ):
            self._record_login_failure()
            self._send_html(
                render_login_page(
                    self.public_base_path,
                    error="Incorrect admin password.",
                ),
                status=HTTPStatus.UNAUTHORIZED,
            )
            return
        self._clear_login_failures()
        self._redirect(self._public_location("/"), set_cookie=True)

    @staticmethod
    def _slot_from_form(form: Mapping[str, list[str]]) -> AccountSlotSpec:
        key = form.get("account", [""])[0]
        slot = account_slot_by_key(key, load_admin_values())
        if slot is None:
            raise ValueError("Unknown account slot")
        return slot

    def _add_account_slot(self) -> None:
        pending = self.server.create_pending_account_slot()  # type: ignore[attr-defined]
        self._redirect(
            self._public_location("/?")
            + urlencode(
                {
                    "message": (
                        f"{pending.slot.display_name} login opened for 10 minutes."
                    )
                }
            )
        )

    def _logout_account(self, form: Mapping[str, list[str]]) -> None:
        slot = self._slot_from_form(form)
        with ENV_WRITE_LOCK:
            values = load_admin_values()
            retain_logout_credentials(slot, values)
            changes = {
                slot.enabled_name: "false",
                slot.password_name: "",
            }
            current_count = account_slot_count(values)
            if slot.position == current_count - 1:
                changes[ACCOUNT_SLOT_COUNT_ENV] = str(
                    account_slot_count_after_logout(slot, values)
                )
            update_dotenv(changes)
        self._redirect(
            self._public_location("/?")
            + urlencode(
                {
                    "message": (
                        f"{slot.display_name} logged out. Future runs will not use it."
                    )
                }
            )
        )

    def _login_account(self, form: Mapping[str, list[str]]) -> None:
        account_key = form.get("account", [""])[0]
        slot = account_slot_by_key(account_key, load_admin_values())
        pending_token = form.get("pending_token", [""])[0]
        is_pending = slot is None
        if is_pending:
            pending = self.server.pending_account_slot()  # type: ignore[attr-defined]
            if (
                pending is None
                or pending.slot.key != account_key
                or not pending_token
                or not secrets.compare_digest(pending.token, pending_token)
            ):
                raise ValueError(
                    "This temporary account login has expired. Click Add account again."
                )
            slot = pending.slot
        username = form.get("username", [""])[0].strip()
        password = form.get("password", [""])[0]
        if not username or len(username) > 254:
            raise ValueError("A valid username is required")
        if not password or len(password) > 512:
            raise ValueError("A valid password is required")
        if any(character in username for character in "\r\n"):
            raise ValueError("The username contains an invalid character")

        validation_lock = self.server.credential_validation_execution_lock  # type: ignore[attr-defined]
        if not validation_lock.acquire(blocking=False):
            self._send_control_error(
                "Another account login is being verified. No credentials were saved; please try again shortly.",
                status=HTTPStatus.TOO_MANY_REQUESTS,
            )
            return
        pending_activation_started = False
        pending_committed = False
        try:
            client_key = self._login_client_key()
            if not self.server.begin_credential_validation(client_key):  # type: ignore[attr-defined]
                self._send_control_error(
                    "Too many login tests were requested from this device. No credentials were saved; please try again in 15 minutes.",
                    status=HTTPStatus.TOO_MANY_REQUESTS,
                )
                return

            if is_pending:
                pending_activation_started = self.server.begin_pending_account_activation(  # type: ignore[attr-defined]
                    slot.key,
                    pending_token,
                )
                if not pending_activation_started:
                    self._send_control_error(
                        "This temporary account login expired or is already being verified. No credentials were saved; click Add account again if needed.",
                        status=HTTPStatus.CONFLICT,
                    )
                    return

            values = load_admin_values()
            booking_url = (
                values.get("BOOKING_URL", "").strip() or OFFICIAL_BOOKING_URL
            )
            timezone_name = (
                values.get("TIMEZONE", "").strip() or "Europe/London"
            )
            try:
                if is_pending:
                    validate_booking_credentials(
                        username,
                        password,
                        booking_url,
                        timezone_name,
                    )
                    self.server.commit_pending_account_activation(  # type: ignore[attr-defined]
                        slot.key,
                        pending_token,
                        username,
                        password,
                    )
                    pending_committed = True
                else:
                    activate_account_after_validation(
                        slot,
                        username,
                        password,
                        booking_url=booking_url,
                        timezone_name=timezone_name,
                    )
            except AuthenticationError:
                self._send_control_error(
                    "Login failed: the username or password was rejected. Check the credentials on the Southampton Sport booking website and try again. No credentials were saved.",
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            except CredentialValidationUnavailable:
                self._send_control_error(
                    "The login could not be verified because the Southampton Sport booking website did not respond normally. No credentials were saved; please try again later.",
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return
            except Exception:  # noqa: BLE001 - keep credentials unsaved on any validator fault
                self._send_control_error(
                    "The login test could not be completed. No credentials were saved; please try again later.",
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return
        finally:
            if pending_activation_started and not pending_committed:
                self.server.release_pending_account_activation(  # type: ignore[attr-defined]
                    slot.key,
                    pending_token,
                )
            validation_lock.release()

        self._redirect(
            self._public_location("/?")
            + urlencode({"message": f"{slot.display_name} added and activated."})
        )

    def _save_rules(self, form: Mapping[str, list[str]]) -> None:
        account_key = form.get("account", [""])[0]
        slot = account_slot_by_key(account_key, load_admin_values())
        if slot is None:
            raise ValueError("Invalid account")

        changes: dict[str, str] = {}
        court_order = parse_court_order(
            form.get(f"courts_{slot.key}", [""])[0],
            (),
        )
        if sorted(court_order) != [1, 2, 3, 4]:
            raise ValueError(f"Invalid court order for {slot.display_name}")

        raw_weekdays = form.get(f"weekdays_{slot.key}", [])
        try:
            weekdays = tuple(int(value) for value in raw_weekdays)
        except ValueError as exc:
            raise ValueError(f"Invalid weekday for {slot.display_name}") from exc
        if len(set(weekdays)) != len(weekdays) or any(
            day not in ALL_BOOKING_WEEKDAYS for day in weekdays
        ):
            raise ValueError(f"Invalid weekday for {slot.display_name}")

        weekday_priorities: list[tuple[str, ...]] = []
        for day in ALL_BOOKING_WEEKDAYS:
            raw_time_value = form.get(f"times_{slot.key}_{day}", [""])[0]
            raw_time_order = tuple(
                value.strip()
                for value in raw_time_value.split(",")
                if value.strip()
            )
            if len(set(raw_time_order)) != len(raw_time_order) or any(
                not is_supported_booking_time(value) for value in raw_time_order
            ):
                raise ValueError(
                    f"Invalid {WEEKDAY_ENV_SUFFIXES[day]} slot order for "
                    f"{slot.display_name}"
                )
            enabled_times = set(
                form.get(f"times_enabled_{slot.key}_{day}", [])
            )
            if any(
                not is_supported_booking_time(time) for time in enabled_times
            ) or not enabled_times.issubset(raw_time_order):
                raise ValueError(
                    f"Invalid enabled slot for {slot.display_name}"
                )
            ordered_times = tuple(
                time for time in raw_time_order if time in enabled_times
            )
            weekday_priorities.append(ordered_times)
            changes[weekday_priority_environment_name(slot, day)] = ",".join(
                ordered_times
            )

        compatibility_priority = next(
            (
                weekday_priorities[day]
                for day in weekdays
                if weekday_priorities[day]
            ),
            (),
        )
        changes[slot.primary_time_name] = (
            compatibility_priority[0]
            if compatibility_priority
            else slot.default_primary_time
        )
        changes[slot.court_order_name] = ",".join(
            str(court) for court in court_order
        )
        changes[slot.weekdays_name] = ",".join(str(day) for day in weekdays)
        changes[slot.time_priority_name] = ",".join(compatibility_priority)
        update_dotenv(changes)
        self._redirect(
            self._public_location("/?")
            + urlencode(
                {
                    "message": (
                        f"{slot.display_name} booking logic saved for the next run."
                    )
                }
            )
        )


class BookingAdminServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        token: str,
        password_record: str = "",
        public_base_path: str = DEFAULT_PUBLIC_PATH,
        password_required: bool = False,
        *,
        env_file: Path = ENV_FILE,
        monotonic_clock: Callable[[], float] = time.monotonic,
        pending_account_timeout_seconds: int = PENDING_ACCOUNT_TIMEOUT_SECONDS,
    ):
        self.admin_token = token
        self.admin_password_record = password_record
        self.password_required = password_required
        self.public_base_path = public_base_path.rstrip("/")
        self.env_file = env_file
        self.monotonic_clock = monotonic_clock
        self.pending_account_timeout_seconds = pending_account_timeout_seconds
        self.pending_account_lock = threading.RLock()
        self._pending_account: _PendingAccountSlot | None = None
        self.login_failures: dict[str, list[float]] = {}
        self.login_failure_lock = threading.Lock()
        self.credential_validation_attempts: dict[str, list[float]] = {}
        self.credential_validation_attempt_lock = threading.Lock()
        self.credential_validation_execution_lock = threading.Lock()
        super().__init__(address, BookingAdminHandler)

    def _pending_account_view_locked(
        self,
        values: Mapping[str, str],
    ) -> PendingAccountSlotView | None:
        pending = self._pending_account
        if pending is None:
            return None
        current_count = account_slot_count(values)
        now = self.monotonic_clock()
        if pending.slot.position != current_count or (
            not pending.activating and now >= pending.expires_at
        ):
            self._pending_account = None
            return None
        return PendingAccountSlotView(
            pending.slot,
            pending.token,
            max(1, int(pending.expires_at - now + 0.999)),
        )

    def pending_account_slot(
        self,
        values: Mapping[str, str] | None = None,
    ) -> PendingAccountSlotView | None:
        with self.pending_account_lock:
            return self._pending_account_view_locked(
                load_admin_values(self.env_file) if values is None else values
            )

    def create_pending_account_slot(self) -> PendingAccountSlotView:
        """Open a temporary next-index login without changing saved config."""

        with self.pending_account_lock:
            values = load_admin_values(self.env_file)
            existing = self._pending_account_view_locked(values)
            if existing is not None:
                return existing
            current_count = account_slot_count(values)
            if current_count >= MAX_ACCOUNT_SLOT_COUNT:
                raise ValueError("The maximum supported account count has been reached")
            slot = account_slots(
                {ACCOUNT_SLOT_COUNT_ENV: str(current_count + 1)}
            )[-1]
            self._pending_account = _PendingAccountSlot(
                slot=slot,
                token=secrets.token_urlsafe(24),
                expires_at=(
                    self.monotonic_clock()
                    + self.pending_account_timeout_seconds
                ),
            )
            return self._pending_account_view_locked(values)  # type: ignore[return-value]

    def begin_pending_account_activation(self, key: str, token: str) -> bool:
        with self.pending_account_lock:
            pending = self._pending_account
            view = self._pending_account_view_locked(
                load_admin_values(self.env_file)
            )
            if (
                pending is None
                or view is None
                or view.slot.key != key
                or not secrets.compare_digest(view.token, token)
                or pending.activating
            ):
                return False
            pending.activating = True
            return True

    def release_pending_account_activation(self, key: str, token: str) -> None:
        with self.pending_account_lock:
            pending = self._pending_account
            if (
                pending is not None
                and pending.slot.key == key
                and secrets.compare_digest(pending.token, token)
            ):
                pending.activating = False
                self._pending_account_view_locked(
                    load_admin_values(self.env_file)
                )

    def commit_pending_account_activation(
        self,
        key: str,
        token: str,
        username: str,
        password: str,
    ) -> None:
        """Atomically turn the verified temporary position into a real account."""

        with self.pending_account_lock, ENV_WRITE_LOCK:
            pending = self._pending_account
            values = load_admin_values(self.env_file)
            if (
                pending is None
                or not pending.activating
                or pending.slot.key != key
                or not secrets.compare_digest(pending.token, token)
                or pending.slot.position != account_slot_count(values)
            ):
                raise ValueError("The temporary account position is no longer available")
            update_dotenv(
                {
                    ACCOUNT_SLOT_COUNT_ENV: str(account_slot_count(values) + 1),
                    pending.slot.enabled_name: "true",
                    pending.slot.username_name: username,
                    pending.slot.password_name: password,
                },
                self.env_file,
            )
            self._pending_account = None

    def _recent_login_failures(self, client_key: str) -> list[float]:
        cutoff = time.monotonic() - LOGIN_WINDOW_SECONDS
        return [
            attempt
            for attempt in self.login_failures.get(client_key, [])
            if attempt >= cutoff
        ]

    def login_is_rate_limited(self, client_key: str) -> bool:
        with self.login_failure_lock:
            recent = self._recent_login_failures(client_key)
            self.login_failures[client_key] = recent
            return len(recent) >= MAX_LOGIN_FAILURES

    def record_login_failure(self, client_key: str) -> None:
        with self.login_failure_lock:
            recent = self._recent_login_failures(client_key)
            recent.append(time.monotonic())
            self.login_failures[client_key] = recent

    def clear_login_failures(self, client_key: str) -> None:
        with self.login_failure_lock:
            self.login_failures.pop(client_key, None)

    def begin_credential_validation(self, client_key: str) -> bool:
        """Rate-limit public login tests before they reach the booking website."""

        cutoff = time.monotonic() - CREDENTIAL_VALIDATION_WINDOW_SECONDS
        with self.credential_validation_attempt_lock:
            client_attempts_key = f"client:{client_key}"
            global_attempts_key = "global"
            recent_client_attempts = [
                attempt
                for attempt in self.credential_validation_attempts.get(
                    client_attempts_key,
                    [],
                )
                if attempt >= cutoff
            ]
            recent_global_attempts = [
                attempt
                for attempt in self.credential_validation_attempts.get(
                    global_attempts_key,
                    [],
                )
                if attempt >= cutoff
            ]
            if (
                len(recent_client_attempts) >= MAX_CREDENTIAL_VALIDATIONS
                or len(recent_global_attempts)
                >= MAX_GLOBAL_CREDENTIAL_VALIDATIONS
            ):
                self.credential_validation_attempts[client_attempts_key] = (
                    recent_client_attempts
                )
                self.credential_validation_attempts[global_attempts_key] = (
                    recent_global_attempts
                )
                return False
            attempt_time = time.monotonic()
            recent_client_attempts.append(attempt_time)
            recent_global_attempts.append(attempt_time)
            self.credential_validation_attempts[client_attempts_key] = (
                recent_client_attempts
            )
            self.credential_validation_attempts[global_attempts_key] = (
                recent_global_attempts
            )
            return True


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local badminton booking account control")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--base-path", default=DEFAULT_PUBLIC_PATH)
    parser.add_argument(
        "--allow-network",
        action="store_true",
        help="allow a non-loopback bind (not recommended without a reverse proxy)",
    )
    parser.add_argument("--print-url", action="store_true")
    parser.add_argument(
        "--set-password",
        action="store_true",
        help="prompt for and replace the shared admin password, then exit",
    )
    parser.add_argument(
        "--require-password",
        action="store_true",
        help="require the shared admin password before showing the control page",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_argument_parser().parse_args(argv)
    if args.set_password:
        password = getpass.getpass("New admin password: ")
        confirmation = getpass.getpass("Confirm admin password: ")
        if password != confirmation:
            raise SystemExit("Passwords did not match")
        save_admin_password(password)
        print("Admin password updated.")
        return 0
    if args.host not in {"127.0.0.1", "::1", "localhost"} and not args.allow_network:
        raise SystemExit("Refusing a non-loopback bind without --allow-network")
    token = ensure_admin_token()
    password_record = load_admin_password_record() if args.require_password else ""
    base_path = "/" + args.base_path.strip("/") if args.base_path.strip("/") else ""
    server = BookingAdminServer(
        (args.host, args.port),
        token,
        password_record,
        base_path,
        args.require_password,
    )
    private_url = (
        f"http://{args.host}:{server.server_port}{base_path}/access/{token}"
    )
    if args.print_url:
        print(private_url, flush=True)
    else:
        print(
            f"Badminton booking control is listening on {args.host}:{server.server_port}",
            flush=True,
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
