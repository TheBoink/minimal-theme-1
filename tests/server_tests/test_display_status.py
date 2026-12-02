from datetime import datetime, timedelta, timezone

import anvil.users
import pytest
from anvil.tables import app_tables
from DrinkBuddy.Display import display_status


@pytest.mark.parametrize(
    ("seconds_since_contact", "expected_online"),
    [(None, False), (20 * 60 + 30, True), (21 * 60 + 5, False)],
)
def test_display_online_status(seconds_since_contact, expected_online):
    last_seen = (
        datetime.now(timezone.utc) - timedelta(seconds=seconds_since_contact)
        if seconds_since_contact is not None
        else None
    )
    display = app_tables.displays.add_row(last_seen=last_seen)
    user = app_tables.users.add_row(
        email=f"online-status-{seconds_since_contact}@example.com",
        enabled=True,
        display=display,
    )
    anvil.users.force_login(user)
    try:
        assert display_status(None)["online"] is expected_online
    finally:
        anvil.users.logout()
