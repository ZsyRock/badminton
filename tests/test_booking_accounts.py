from booking_accounts import (
    ACCOUNT_SLOT_COUNT_ENV,
    account_index_name,
    account_slot,
    account_slot_count,
    account_slots,
)
from book_badminton import load_config
from booking_cancellation_reminder import load_account_recipient_map
from booking_email import parse_run_log


def test_account_indexes_extend_without_renaming_existing_slots():
    assert account_index_name(0) == "A"
    assert account_index_name(25) == "Z"
    assert account_index_name(26) == "AA"
    assert account_index_name(99) == "CV"
    assert [slot.index_name for slot in account_slots({ACCOUNT_SLOT_COUNT_ENV: "4"})] == [
        "A",
        "B",
        "C",
        "D",
    ]


def test_dynamic_account_uses_private_indexed_environment_names():
    slot = account_slot(3)
    assert slot.key == "account_d"
    assert slot.account_label == "账号D"
    assert slot.display_name == "Account D"
    assert slot.username_name == "ACCOUNT_D_GYM_USERNAME"
    assert slot.password_name == "ACCOUNT_D_GYM_PASSWORD"
    assert slot.time_priority_name == "ACCOUNT_D_BOOKING_TIME_PRIORITY"


def test_slot_count_defaults_to_three_and_is_bounded():
    assert account_slot_count({}) == 3
    assert account_slot_count({ACCOUNT_SLOT_COUNT_ENV: "4"}) == 4
    assert account_slot_count({ACCOUNT_SLOT_COUNT_ENV: "-5"}) == 0
    assert account_slot_count({ACCOUNT_SLOT_COUNT_ENV: "1000"}) == 100


def test_dynamic_account_is_loaded_by_booking_and_reminder_engines(monkeypatch):
    monkeypatch.setenv("BOOKING_ACCOUNT_SLOT_COUNT", "4")
    monkeypatch.setenv("PRIMARY_BOOKING_ENABLED", "false")
    monkeypatch.setenv("SECONDARY_BOOKING_ENABLED", "false")
    monkeypatch.setenv("TERTIARY_BOOKING_ENABLED", "false")
    monkeypatch.setenv("ACCOUNT_D_BOOKING_ENABLED", "true")
    monkeypatch.setenv("ACCOUNT_D_GYM_USERNAME", "d@example.com")
    monkeypatch.setenv("ACCOUNT_D_GYM_PASSWORD", "secret-d")
    monkeypatch.setenv("ACCOUNT_D_BOOKING_WEEKDAYS", "0,1,2,3,4,5,6")
    monkeypatch.setenv("ACCOUNT_D_BOOKING_TIME_PRIORITY", "18:00,17:00")

    config = load_config()

    assert [account.key for account in config.accounts] == ["account_d"]
    assert config.accounts[0].label == "账号D"
    assert config.accounts[0].time_priority == ("18:00", "17:00")
    assert load_account_recipient_map()["账号D"] == "d@example.com"


def test_dynamic_account_booking_log_is_parsed(tmp_path):
    log_path = tmp_path / "book-badminton-20261114-000000.log"
    log_path.write_text(
        "\n".join(
            (
                "Configured booking accounts: 账号D",
                "[账号D] Target booking date is 22/11/2026",
                "[账号D] Booking owner email is d@example.com",
                "[账号D] Success: confirmed booking for 18:00 Jubilee Court 4",
            )
        ),
        encoding="utf-8",
    )

    result = parse_run_log(log_path)

    assert len(result) == 1
    assert result[0].account_label == "账号D"
    assert result[0].booking is not None
    assert result[0].booking.recipient == "d@example.com"
