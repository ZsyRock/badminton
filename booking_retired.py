from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

from booking_email import ACCOUNT_LABEL_PATTERN, normalize_booking_recipient


PROJECT_DIR = Path(__file__).resolve().parent
STATE_FILE = PROJECT_DIR / ".retired_booking_accounts.json"
STATE_VERSION = 1
MINIMUM_RETENTION = timedelta(days=7)


@dataclass(frozen=True)
class RetiredAccount:
    account_label: str
    username: str
    password: str
    retired_at: datetime
    retain_until: datetime

    @property
    def identity(self) -> tuple[str, str]:
        return self.account_label, self.username.casefold()


def _validate_account(account: RetiredAccount) -> RetiredAccount:
    if re.fullmatch(ACCOUNT_LABEL_PATTERN, account.account_label) is None:
        raise ValueError("Unsupported retired account label")
    username = normalize_booking_recipient(account.username)
    if username is None:
        raise ValueError("Retired account username must be an email address")
    if not account.password:
        raise ValueError("Retired account password is required")
    if account.retired_at.tzinfo is None or account.retain_until.tzinfo is None:
        raise ValueError("Retired account timestamps must be timezone-aware")
    if account.retain_until < account.retired_at + MINIMUM_RETENTION:
        raise ValueError("Retired account retention must be at least seven days")
    return RetiredAccount(
        account_label=account.account_label,
        username=username,
        password=account.password,
        retired_at=account.retired_at,
        retain_until=account.retain_until,
    )


def load_retired_accounts(path: Path = STATE_FILE) -> tuple[RetiredAccount, ...]:
    if not path.is_file():
        return ()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") != STATE_VERSION:
            raise ValueError("unsupported version")
        accounts = tuple(
            _validate_account(
                RetiredAccount(
                    account_label=str(raw["account_label"]),
                    username=str(raw["username"]),
                    password=str(raw["password"]),
                    retired_at=datetime.fromisoformat(raw["retired_at"]),
                    retain_until=datetime.fromisoformat(raw["retain_until"]),
                )
            )
            for raw in payload.get("accounts", [])
        )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read retired-account state safely: {path}") from exc
    identities = [account.identity for account in accounts]
    if len(identities) != len(set(identities)):
        raise ValueError(f"Duplicate retired-account identity in: {path}")
    return accounts


def save_retired_accounts(
    accounts: Iterable[RetiredAccount],
    path: Path = STATE_FILE,
) -> None:
    validated = tuple(_validate_account(account) for account in accounts)
    identities = [account.identity for account in validated]
    if len(identities) != len(set(identities)):
        raise ValueError("Duplicate retired-account identity")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
        text=True,
    )
    try:
        payload = {
            "version": STATE_VERSION,
            "accounts": [
                {
                    **asdict(account),
                    "retired_at": account.retired_at.isoformat(),
                    "retain_until": account.retain_until.isoformat(),
                }
                for account in sorted(validated, key=lambda item: item.identity)
            ],
        }
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def retain_account(
    account_label: str,
    username: str,
    password: str,
    retired_at: datetime,
    *,
    path: Path = STATE_FILE,
) -> RetiredAccount:
    account = _validate_account(
        RetiredAccount(
            account_label=account_label,
            username=username,
            password=password,
            retired_at=retired_at,
            retain_until=retired_at + MINIMUM_RETENTION,
        )
    )
    accounts = {
        existing.identity: existing for existing in load_retired_accounts(path)
    }
    accounts[account.identity] = account
    save_retired_accounts(accounts.values(), path)
    return account
