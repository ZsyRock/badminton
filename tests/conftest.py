import pytest

import book_badminton


@pytest.fixture(autouse=True)
def isolate_login_and_live_state(monkeypatch, tmp_path):
    monkeypatch.setattr(
        book_badminton,
        "LOGIN_REJECTION_STATE_FILE",
        tmp_path / "login-rejections.json",
    )
    monkeypatch.setattr(
        book_badminton,
        "LIVE_BOOKING_STATE_FILE",
        tmp_path / "live-booking-state.json",
    )
