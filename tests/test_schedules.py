from datetime import UTC, datetime, timedelta

import pytest

from aamazon import schedules

NOW = datetime(2026, 12, 29, tzinfo=UTC)
DAILY = {"mode": "daily", "times": ["07:15", "19:30"]}
WINDOW = {"mode": "window", "minutes": 30, "start": "08:00", "end": "16:00"}
NIGHT = WINDOW | {"start": "21:15", "end": "02:00"}


@pytest.mark.parametrize(
    ("schedule", "time", "expected"),
    [
        (schedules.DEFAULT, "07:10", "07:30"),
        (schedules.DEFAULT, "07:30", "08:00"),
        (schedules.DEFAULT, "23:59", "00:00"),
        ({"mode": "interval", "minutes": 15}, "09:31", "09:45"),
        (DAILY, "00:01", "07:15"),
        (DAILY, "07:15", "19:30"),
        (DAILY, "19:30", "07:15"),
        (WINDOW, "07:59", "08:00"),
        (WINDOW, "08:00", "08:30"),
        (WINDOW, "15:30", "08:00"),
        (WINDOW, "16:00", "08:00"),
        (NIGHT, "00:00", "00:15"),
        (NIGHT, "02:00", "21:15"),
        (NIGHT, "20:00", "21:15"),
        (NIGHT, "21:15", "21:45"),
        (NIGHT, "23:55", "00:15"),
    ],
)
def test_scheduled_time(schedule, time, expected):
    now = schedules.clock(NOW.date(), time)
    due = schedules.next_slot(schedule, now)
    assert due == schedules.clock((now + timedelta(days=int(expected <= time))).date(), expected)
    assert schedules.allowed_at(schedule, due) == due


def test_window_gates_delayed_tasks():
    assert schedules.next_slot({"mode": "immediate"}, NOW) is None
    assert schedules.allowed_at(NIGHT, NOW) == NOW
    assert schedules.allowed_at(NIGHT, NOW + timedelta(hours=2)) == NOW.replace(hour=21, minute=15)
    assert schedules.allowed_at(WINDOW, NOW + timedelta(hours=16)) == (
        NOW + timedelta(days=1)
    ).replace(hour=8)


@pytest.mark.parametrize(
    "data",
    [
        {"mode": "bad"},
        {"mode": "daily", "times": "26:30"},
        {"mode": "daily", "times": "09:00, abc"},
        {"mode": "daily", "times": ""},
        {"mode": "interval", "minutes": 0},
        {"mode": "interval", "minutes": 1441},
        {"mode": "window", "minutes": "10", "start": "12:00", "end": "12:00"},
        {"mode": "window", "minutes": "5", "end": "12:00"},
    ],
)
def test_invalid_schedule(data):
    form = schedules.ScheduleForm(
        {"discord-" + key: value for key, value in data.items()}, schedule=schedules.DEFAULT
    )
    assert not form.is_valid()
