from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


ACCOUNT_SLOT_COUNT_ENV = "BOOKING_ACCOUNT_SLOT_COUNT"
DEFAULT_ACCOUNT_SLOT_COUNT = 3
MAX_ACCOUNT_SLOT_COUNT = 100


@dataclass(frozen=True)
class AccountSlotSpec:
    position: int
    index_name: str
    key: str
    account_label: str
    display_name: str
    enabled_name: str
    username_name: str
    password_name: str
    search_times_name: str
    primary_time_name: str
    court_order_name: str
    weekdays_name: str
    time_priority_name: str
    default_primary_time: str
    default_court_order: tuple[int, ...]


def account_index_name(position: int) -> str:
    """Return a stable spreadsheet-style account index: A..Z, AA..CZ."""

    if position < 0 or position >= MAX_ACCOUNT_SLOT_COUNT:
        raise ValueError("Account slot position is outside the supported range")
    value = position + 1
    characters: list[str] = []
    while value:
        value, remainder = divmod(value - 1, 26)
        characters.append(chr(ord("A") + remainder))
    return "".join(reversed(characters))


def _legacy_names(index_name: str) -> tuple[str, ...] | None:
    return {
        "A": (
            "PRIMARY_BOOKING_ENABLED",
            "GYM_USERNAME",
            "GYM_PASSWORD",
            "PREFERRED_TIMES",
            "PRIMARY_BOOKING_TIME",
            "PREFERRED_COURTS",
            "BOOKING_WEEKDAYS",
            "BOOKING_TIME_PRIORITY",
        ),
        "B": (
            "SECONDARY_BOOKING_ENABLED",
            "SECONDARY_GYM_USERNAME",
            "SECONDARY_GYM_PASSWORD",
            "SECONDARY_PREFERRED_TIMES",
            "SECONDARY_PRIMARY_BOOKING_TIME",
            "SECONDARY_PREFERRED_COURTS",
            "SECONDARY_BOOKING_WEEKDAYS",
            "SECONDARY_BOOKING_TIME_PRIORITY",
        ),
        "C": (
            "TERTIARY_BOOKING_ENABLED",
            "TERTIARY_GYM_USERNAME",
            "TERTIARY_GYM_PASSWORD",
            "TERTIARY_PREFERRED_TIMES",
            "TERTIARY_PRIMARY_BOOKING_TIME",
            "TERTIARY_PREFERRED_COURTS",
            "TERTIARY_BOOKING_WEEKDAYS",
            "TERTIARY_BOOKING_TIME_PRIORITY",
        ),
    }.get(index_name)


def account_slot(position: int) -> AccountSlotSpec:
    index_name = account_index_name(position)
    legacy_names = _legacy_names(index_name)
    if legacy_names is None:
        prefix = f"ACCOUNT_{index_name}"
        names = (
            f"{prefix}_BOOKING_ENABLED",
            f"{prefix}_GYM_USERNAME",
            f"{prefix}_GYM_PASSWORD",
            f"{prefix}_PREFERRED_TIMES",
            f"{prefix}_PRIMARY_BOOKING_TIME",
            f"{prefix}_PREFERRED_COURTS",
            f"{prefix}_BOOKING_WEEKDAYS",
            f"{prefix}_BOOKING_TIME_PRIORITY",
        )
    else:
        names = legacy_names
    default_primary_time = "17:00" if index_name == "C" else "18:00"
    default_court_order = (2, 1, 3, 4) if index_name == "B" else (1, 2, 3, 4)
    return AccountSlotSpec(
        position=position,
        index_name=index_name,
        key=f"account_{index_name.casefold()}",
        account_label=f"账号{index_name}",
        display_name=f"Account {index_name}",
        enabled_name=names[0],
        username_name=names[1],
        password_name=names[2],
        search_times_name=names[3],
        primary_time_name=names[4],
        court_order_name=names[5],
        weekdays_name=names[6],
        time_priority_name=names[7],
        default_primary_time=default_primary_time,
        default_court_order=default_court_order,
    )


def account_slot_count(values: Mapping[str, str] | None = None) -> int:
    raw_value = (
        values.get(ACCOUNT_SLOT_COUNT_ENV)
        if values is not None
        else os.getenv(ACCOUNT_SLOT_COUNT_ENV)
    )
    if raw_value is None or not str(raw_value).strip():
        return DEFAULT_ACCOUNT_SLOT_COUNT
    try:
        count = int(str(raw_value).strip())
    except ValueError:
        return DEFAULT_ACCOUNT_SLOT_COUNT
    return min(MAX_ACCOUNT_SLOT_COUNT, max(0, count))


def account_slots(values: Mapping[str, str] | None = None) -> tuple[AccountSlotSpec, ...]:
    return tuple(account_slot(position) for position in range(account_slot_count(values)))


def account_slot_by_key(
    key: str,
    values: Mapping[str, str] | None = None,
) -> AccountSlotSpec | None:
    return next((slot for slot in account_slots(values) if slot.key == key), None)


def account_slot_by_label(
    label: str,
    values: Mapping[str, str] | None = None,
) -> AccountSlotSpec | None:
    return next(
        (slot for slot in account_slots(values) if slot.account_label == label),
        None,
    )


def configured_account_labels(
    values: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    return tuple(slot.account_label for slot in account_slots(values))


def account_display_name(label: str) -> str:
    if label.startswith("账号") and label[2:].isalpha():
        return f"Account {label[2:]}"
    return label


def account_index_for_label(label: str) -> str:
    if label.startswith("账号") and label[2:].isalpha():
        return label[2:]
    return label


def account_label_sort_key(label: str) -> tuple[int, str]:
    index_name = account_index_for_label(label)
    return len(index_name), index_name
