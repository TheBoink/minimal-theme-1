from datetime import datetime, timedelta, timezone

import anvil.users
import pytest
from anvil.tables import app_tables
from DrinkBuddy import Display


@pytest.mark.parametrize("month, day, hours_in_day", [(3, 29, 23), (10, 25, 25)])
def test_hourly_drinks_across_clock_change(monkeypatch, month, day, hours_in_day):
    transition = datetime(2026, month, day, tzinfo=Display.AMSTERDAM)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (transition + timedelta(days=1, minutes=30)).astimezone(tz)

    monkeypatch.setattr(Display, "datetime", Clock)
    display = app_tables.displays.add_row(button_count=6)
    user = app_tables.users.add_row(
        email=f"drink-chart-{month}@example.com", enabled=True, display=display
    )
    start = transition - timedelta(days=5)
    before = datetime(2026, month, day, 0, 59, tzinfo=timezone.utc)
    for timestamp, triggered, gap in [
        (start - timedelta(seconds=1), True, None),
        (start, True, 750),
        (before, True, 1500),
        (before, False, 750),
        (before + timedelta(minutes=1), True, None),
        (transition + timedelta(days=1), True, 375),
    ]:
        app_tables.button_presses.add_row(
            display=display, button="A", received_at=timestamp,
            drink_triggered=triggered, pulse_gap_ms=gap,
        )
    anvil.users.force_login(user)
    try:
        chart = Display.hourly_drink_activity(None)
    finally:
        anvil.users.logout()

    assert len(set(chart["dates"])) == 7
    assert len(chart["hours"]) == 5 * 24 + hours_in_day + 1
    assert chart["dates"].count(transition.strftime("%d %b")) == hours_in_day
    assert chart["hours"][0].startswith("00:00")
    assert chart["hours"][-1].startswith("00:00")
    i = 5 * 24 + (1 if month == 3 else 2)
    assert chart["hours"][i:i+2] == (
        ["01:00 CET", "03:00 CEST"] if month == 3 else ["02:00 CEST", "02:00 CET"]
    )
    assert chart["presses"][i:i+2] == [2, 1]
    assert chart["drinks"][i:i+2] == [1, 1]
    assert chart["millilitres"][i:i+2] == [20, 0]
    assert chart["millilitres"][0] == 10
    assert chart["millilitres"][-1] == 5
    assert sum(chart["missing_delay"]) == chart["missing_delay"][i+1] == 1
    assert sum(chart["presses"]) == 5
