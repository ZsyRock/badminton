from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
import pytest

import booking_admin
import booking_live
from booking_email import ConfirmedBooking


def test_update_dotenv_is_atomic_and_preserves_unrelated_values(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("KEEP='yes'\nGYM_PASSWORD='old'\n", encoding="utf-8")
    env_file.chmod(0o600)

    booking_admin.update_dotenv(
        {
            "GYM_PASSWORD": "new'password\\part",
            "PRIMARY_BOOKING_ENABLED": "false",
        },
        env_file,
    )

    values = dotenv_values(env_file)
    assert values["KEEP"] == "yes"
    assert values["GYM_PASSWORD"] == "new'password\\part"
    assert values["PRIMARY_BOOKING_ENABLED"] == "false"
    assert env_file.stat().st_mode & 0o777 == 0o600


def test_disabled_account_does_not_require_saved_credentials():
    slot = booking_admin.ACCOUNT_SLOT_BY_KEY["account_a"]

    assert not booking_admin.account_is_enabled(
        slot,
        {
            "PRIMARY_BOOKING_ENABLED": "false",
            "GYM_USERNAME": "",
            "GYM_PASSWORD": "",
        },
    )


def test_middle_logout_keeps_indexes_while_final_logout_removes_one_slot():
    values = {"BOOKING_ACCOUNT_SLOT_COUNT": "4"}
    slots = booking_admin.account_slots(values)

    assert booking_admin.account_slot_count_after_logout(slots[0], values) == 4
    assert booking_admin.account_slot_count_after_logout(slots[2], values) == 4
    assert booking_admin.account_slot_count_after_logout(slots[3], values) == 3


def test_page_renders_dynamic_account_and_trailing_add_button(monkeypatch):
    monkeypatch.setattr(
        booking_admin,
        "render_playable_slots_summary",
        lambda _values: "<h2>Playable Slots Summary</h2>",
    )
    values = {"BOOKING_ACCOUNT_SLOT_COUNT": "4"}
    page = booking_admin.render_page(values, "csrf-token")

    assert "Account A" in page
    assert "Account D" in page
    assert 'action="/account/add"' in page
    assert "Save Account D" in page


def test_schedule_table_centres_every_header_and_cell(monkeypatch):
    monkeypatch.setattr(
        booking_admin,
        "render_playable_slots_summary",
        lambda _values: "<h2>Playable Slots Summary</h2><table></table>",
    )

    page = booking_admin.render_page({}, "csrf-token")

    assert ".schedule-table th,.schedule-table td { display:flex !important;" in page
    assert "align-items:center !important; justify-content:center !important;" in page
    assert "text-align:center !important; vertical-align:middle !important;" in page
    assert ".schedule-table .coming-column { flex-direction:column;" in page


def test_add_account_slot_is_temporary_until_login_succeeds(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("BOOKING_ACCOUNT_SLOT_COUNT='3'\n", encoding="utf-8")
    now = [100.0]
    server = booking_admin.BookingAdminServer(
        ("127.0.0.1", 0),
        "test-token",
        env_file=env_file,
        monotonic_clock=lambda: now[0],
    )
    try:
        pending = server.create_pending_account_slot()

        assert pending.slot.index_name == "D"
        assert dotenv_values(env_file)["BOOKING_ACCOUNT_SLOT_COUNT"] == "3"
        assert server.pending_account_slot() is not None

        now[0] += 601
        assert server.pending_account_slot() is None
        assert dotenv_values(env_file)["BOOKING_ACCOUNT_SLOT_COUNT"] == "3"
    finally:
        server.server_close()


def test_pending_account_is_persisted_only_after_verified_activation(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("BOOKING_ACCOUNT_SLOT_COUNT='3'\n", encoding="utf-8")
    server = booking_admin.BookingAdminServer(
        ("127.0.0.1", 0),
        "test-token",
        env_file=env_file,
    )
    try:
        pending = server.create_pending_account_slot()
        assert server.begin_pending_account_activation(
            pending.slot.key,
            pending.token,
        )
        server.commit_pending_account_activation(
            pending.slot.key,
            pending.token,
            "new@example.com",
            "new-password",
        )

        values = dotenv_values(env_file)
        assert values["BOOKING_ACCOUNT_SLOT_COUNT"] == "4"
        assert values["ACCOUNT_D_BOOKING_ENABLED"] == "true"
        assert values["ACCOUNT_D_GYM_USERNAME"] == "new@example.com"
        assert values["ACCOUNT_D_GYM_PASSWORD"] == "new-password"
        assert server.pending_account_slot() is None
    finally:
        server.server_close()


def test_page_renders_pending_login_without_pending_preferences(monkeypatch):
    monkeypatch.setattr(
        booking_admin,
        "render_playable_slots_summary",
        lambda _values: "<h2>Playable Slots Summary</h2>",
    )
    pending_slot = booking_admin.account_slots(
        {"BOOKING_ACCOUNT_SLOT_COUNT": "4"}
    )[-1]
    pending = booking_admin.PendingAccountSlotView(
        pending_slot,
        "pending-token",
        600,
    )

    page = booking_admin.render_page(
        {"BOOKING_ACCOUNT_SLOT_COUNT": "3"},
        "csrf-token",
        pending_account=pending,
    )

    assert "Account D" in page
    assert "Awaiting login" in page
    assert 'name="pending_token" value="pending-token"' in page
    assert "Save Account D" not in page
    assert 'action="/account/add"' not in page
    assert "setTimeout(() => window.location.reload(), 600250);" in page


def test_logout_credentials_are_retained_for_read_only_monitoring(tmp_path):
    retired_file = tmp_path / "retired.json"
    now = datetime(2026, 11, 7, 12, 0, tzinfo=ZoneInfo("Europe/London"))
    slot = booking_admin.ACCOUNT_SLOT_BY_KEY["account_b"]

    retained = booking_admin.retain_logout_credentials(
        slot,
        {
            "TIMEZONE": "Europe/London",
            "SECONDARY_GYM_USERNAME": "owner@example.com",
            "SECONDARY_GYM_PASSWORD": "password",
        },
        now=now,
        retired_accounts_file=retired_file,
    )

    assert retained is not None
    assert retained.account_label == "账号B"
    assert retained.username == "owner@example.com"
    assert retained.retired_at == now


def test_render_page_never_displays_password():
    page = booking_admin.render_page(
        {
            "GYM_USERNAME": "owner@example.com",
            "GYM_PASSWORD": "top-secret-password",
            "PRIMARY_BOOKING_ENABLED": "true",
        },
        "csrf-token",
    )

    assert "owner@example.com" in page
    assert "top-secret-password" not in page
    assert "3 active accounts" not in page
    assert "1 active account" in page
    assert "Verify and activate" in page
    assert booking_admin.OFFICIAL_BOOKING_URL in page


def test_account_is_saved_only_after_successful_login_validation(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "PRIMARY_BOOKING_ENABLED='false'\nGYM_USERNAME='old@example.com'\nGYM_PASSWORD=''\n",
        encoding="utf-8",
    )
    calls = []

    def accepted(username, password, booking_url, timezone_name):
        calls.append((username, password, booking_url, timezone_name))

    booking_admin.activate_account_after_validation(
        booking_admin.ACCOUNT_SLOT_BY_KEY["account_a"],
        "new@example.com",
        "new-password",
        booking_url=booking_admin.OFFICIAL_BOOKING_URL,
        timezone_name="Europe/London",
        env_file=env_file,
        validator=accepted,
    )

    values = dotenv_values(env_file)
    assert calls == [
        (
            "new@example.com",
            "new-password",
            booking_admin.OFFICIAL_BOOKING_URL,
            "Europe/London",
        )
    ]
    assert values["PRIMARY_BOOKING_ENABLED"] == "true"
    assert values["GYM_USERNAME"] == "new@example.com"
    assert values["GYM_PASSWORD"] == "new-password"


def test_rejected_login_is_never_written_to_dotenv(tmp_path: Path):
    env_file = tmp_path / ".env"
    original = (
        "PRIMARY_BOOKING_ENABLED='false'\n"
        "GYM_USERNAME='old@example.com'\n"
        "GYM_PASSWORD=''\n"
    )
    env_file.write_text(original, encoding="utf-8")

    def rejected(_username, _password, _booking_url, _timezone_name):
        raise booking_admin.AuthenticationError("rejected")

    with pytest.raises(booking_admin.AuthenticationError):
        booking_admin.activate_account_after_validation(
            booking_admin.ACCOUNT_SLOT_BY_KEY["account_a"],
            "wrong@example.com",
            "wrong-password",
            env_file=env_file,
            validator=rejected,
        )

    assert env_file.read_text(encoding="utf-8") == original


def test_public_credential_validation_is_rate_limited(monkeypatch):
    monkeypatch.setattr(booking_admin, "MAX_CREDENTIAL_VALIDATIONS", 2)
    monkeypatch.setattr(booking_admin, "MAX_GLOBAL_CREDENTIAL_VALIDATIONS", 3)
    server = booking_admin.BookingAdminServer(("127.0.0.1", 0), "test-token")
    try:
        assert server.begin_credential_validation("client")
        assert server.begin_credential_validation("client")
        assert not server.begin_credential_validation("client")
        assert server.begin_credential_validation("different-client")
        assert not server.begin_credential_validation("third-client")
    finally:
        server.server_close()


def test_empty_fallback_selection_is_preserved():
    assert booking_admin.parse_time_order("", booking_admin.FALLBACK_TIMES) == ()


def test_render_page_prefixes_public_form_actions():
    page = booking_admin.render_page(
        {
            "GYM_USERNAME": "owner@example.com",
            "GYM_PASSWORD": "secret",
            "PRIMARY_BOOKING_ENABLED": "true",
        },
        "csrf-token",
        base_path="/badmintonsoton",
    )

    assert 'action="/badmintonsoton/account/logout"' in page
    assert 'action="/badmintonsoton/rules"' in page


def test_admin_password_record_round_trip():
    record = booking_admin.build_admin_password_record(
        "correct-horse-battery-staple",
        salt=b"fixed-test-salt",
    )

    assert booking_admin.verify_admin_password(
        "correct-horse-battery-staple",
        record,
    )
    assert not booking_admin.verify_admin_password("incorrect-password", record)


def test_login_page_uses_short_root_action_without_exposing_hash():
    password_hash = booking_admin.build_admin_password_record(
        "correct-horse-battery-staple",
        salt=b"fixed-test-salt",
    )
    page = booking_admin.render_login_page()

    assert 'action="/login"' in page
    assert "Admin password" in page
    assert password_hash not in page


def test_control_page_includes_cancellation_notice_and_schedule(monkeypatch):
    monkeypatch.setattr(
        booking_admin,
        "render_playable_slots_summary",
        lambda _values: "<h2>Playable Slots Summary</h2><table></table>",
    )

    page = booking_admin.render_page({}, "csrf-token")

    assert "booking badminton slots eight days ahead" in page
    assert "retry at 08:00 and 16:00" in page
    assert (
        "<strong>If you cannot attend, please cancel at least four hours "
        "before the slot starts.</strong>"
    ) in page
    assert "<h2>Playable Slots Summary</h2><table></table>" in page
    assert page.index("Playable Slots Summary") < page.index('class="grid"')
    assert 'data-refresh-url="/schedule-fragment"' in page
    assert "setInterval(refreshScheduleSummary, 30000)" in page
    assert "grid-template-columns:var(--summary-grid-columns)" in page
    assert "Current booking logic" not in page


def test_next_booking_forecast_uses_first_enabled_preference_and_target_weekday():
    values = {
        "TIMEZONE": "Europe/London",
        "PRIMARY_BOOKING_ENABLED": "true",
        "GYM_USERNAME": "a@example.com",
        "GYM_PASSWORD": "secret-a",
        "BOOKING_WEEKDAYS": "5",
        "BOOKING_TIME_PRIORITY": "16:00,18:00",
        "SECONDARY_BOOKING_ENABLED": "true",
        "SECONDARY_GYM_USERNAME": "b@example.com",
        "SECONDARY_GYM_PASSWORD": "secret-b",
        "SECONDARY_BOOKING_WEEKDAYS": "5",
        "SECONDARY_BOOKING_TIME_PRIORITY": "18:00,17:00",
        "TERTIARY_BOOKING_ENABLED": "true",
        "TERTIARY_GYM_USERNAME": "c@example.com",
        "TERTIARY_GYM_PASSWORD": "secret-c",
        "TERTIARY_BOOKING_WEEKDAYS": "4",
        "TERTIARY_BOOKING_TIME_PRIORITY": "18:00,19:00",
    }

    target_date, forecast = booking_admin.build_next_booking_preference_forecast(
        values,
        now=datetime(2026, 11, 12, 12, 0, tzinfo=ZoneInfo("Europe/London")),
    )

    assert target_date == date(2026, 11, 21)
    assert forecast == {"16:00": ("A",), "18:00": ("B",)}


def test_next_booking_forecast_uses_the_target_weekdays_own_priority():
    values = {
        "TIMEZONE": "Europe/London",
        "PRIMARY_BOOKING_ENABLED": "true",
        "GYM_USERNAME": "a@example.com",
        "GYM_PASSWORD": "secret-a",
        "BOOKING_WEEKDAYS": "5",
        "BOOKING_TIME_PRIORITY": "18:00,17:00",
        "BOOKING_TIME_PRIORITY_SAT": "15:00,16:00",
    }

    target_date, forecast = booking_admin.build_next_booking_preference_forecast(
        values,
        now=datetime(2026, 11, 12, 12, 0, tzinfo=ZoneInfo("Europe/London")),
    )

    assert target_date == date(2026, 11, 21)
    assert forecast == {"15:00": ("A",)}


def test_control_page_has_per_account_weekday_and_slot_priority_controls():
    page = booking_admin.render_page(
        {
            "GYM_USERNAME": "owner@example.com",
            "GYM_PASSWORD": "secret",
            "PRIMARY_BOOKING_ENABLED": "true",
            "BOOKING_WEEKDAYS": "0,2,4",
            "BOOKING_TIME_PRIORITY": "18:00,17:00,19:00",
        },
        "csrf-token",
    )

    assert 'name="weekdays_account_a" value="0" checked' in page
    assert 'name="weekdays_account_a" value="1" checked' not in page
    assert 'name="times_enabled_account_a_0" value="18:00" checked' in page
    assert 'name="times_enabled_account_a_0" value="16:00" checked' not in page
    assert 'name="times_account_a_0"' in page
    assert 'name="times_account_a_6"' in page
    assert page.count('class="rule-card account-rules-form"') == 3
    assert page.count('class="account-rule-details"') == 3
    assert '<details class="account-rule-details" open' not in page
    assert page.count('class="rule-summary"') == 3
    assert "Save Account A" in page
    assert "Save Account B" in page
    assert "Save Account C" in page
    assert "Primary time" not in page
    assert "weekday-rule-row inactive" in page


def test_disabled_weekday_keeps_its_slot_selection_editable():
    page = booking_admin.render_page(
        {
            "BOOKING_WEEKDAYS": "0",
            "BOOKING_TIME_PRIORITY": "18:00,17:00",
            "BOOKING_TIME_PRIORITY_TUE": "15:00,16:00",
        },
        "csrf-token",
    )

    assert 'name="weekdays_account_a" value="1" checked' not in page
    assert 'name="times_enabled_account_a_1" value="15:00" checked' in page
    assert 'name="times_enabled_account_a_1" value="16:00" checked' in page


def test_save_rules_updates_only_one_accounts_weekday_rows(monkeypatch):
    saved = {}
    redirected = []

    class FakeHandler:
        def _public_location(self, path):
            return path

        def _redirect(self, location):
            redirected.append(location)

    monkeypatch.setattr(
        booking_admin,
        "load_admin_values",
        lambda: {"BOOKING_ACCOUNT_SLOT_COUNT": "3"},
    )
    monkeypatch.setattr(booking_admin, "update_dotenv", saved.update)
    form = {
        "account": ["account_a"],
        "courts_account_a": ["2,1,3,4"],
        "weekdays_account_a": ["0", "2"],
    }
    all_times = "18:00,17:00,15:00,16:00,19:00,20:00,21:00"
    for day in booking_admin.ALL_BOOKING_WEEKDAYS:
        form[f"times_account_a_{day}"] = [all_times]
        form[f"times_enabled_account_a_{day}"] = (
            ["18:00", "17:00"] if day == 0 else ["15:00"]
        )

    booking_admin.BookingAdminHandler._save_rules(FakeHandler(), form)

    assert saved["BOOKING_TIME_PRIORITY_MON"] == "18:00,17:00"
    assert saved["BOOKING_TIME_PRIORITY_TUE"] == "15:00"
    assert saved["BOOKING_WEEKDAYS"] == "0,2"
    assert saved["PREFERRED_COURTS"] == "2,1,3,4"
    assert not any(key.startswith("SECONDARY_") for key in saved)
    assert "Account+A+booking+logic+saved" in redirected[0]


def test_web_schedule_marks_log_fallback_as_unverified(monkeypatch):
    fallback = ConfirmedBooking(
        date(2026, 11, 8),
        "账号B",
        "18:00",
        2,
        "owner-b@example.com",
    )
    monkeypatch.setattr(
        booking_admin,
        "collect_confirmed_bookings",
        lambda _logs_dir: (fallback,),
    )
    monkeypatch.setattr(
        booking_admin,
        "collect_attempted_booking_dates",
        lambda _logs_dir: (),
    )
    monkeypatch.setattr(booking_live, "load_snapshot", lambda _path: None)

    schedule = booking_admin.render_playable_slots_summary(
        {"TIMEZONE": "Europe/London"},
        now=datetime(2026, 11, 7, 9, 55, tzinfo=ZoneInfo("Europe/London")),
    )

    assert "Live verification was unavailable for Account B" in schedule
    assert "unverified" in schedule
    assert "Court 2" in schedule


def test_web_schedule_includes_todays_playable_slots_summary(monkeypatch):
    booking = ConfirmedBooking(
        date(2026, 11, 8),
        "账号A",
        "18:00",
        1,
        "owner-a@example.com",
    )
    monkeypatch.setattr(
        booking_admin,
        "collect_confirmed_bookings",
        lambda _logs_dir: (booking,),
    )
    monkeypatch.setattr(
        booking_admin,
        "collect_attempted_booking_dates",
        lambda _logs_dir: (),
    )
    monkeypatch.setattr(booking_live, "load_snapshot", lambda _path: None)

    schedule = booking_admin.render_playable_slots_summary(
        {"TIMEZONE": "Europe/London"},
        now=datetime(2026, 11, 8, 9, 55, tzinfo=ZoneInfo("Europe/London")),
    )

    assert "Today&#x27;s playable slots are:" in schedule
    assert "18:00 at Court 1" in schedule
    assert schedule.index("Today&#x27;s playable slots are:") < schedule.index(
        "Playable Slots Summary"
    )
