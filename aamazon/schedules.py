"""Discord schedules use EVE time (UTC), independently of the AA server clock setting."""

import re
from datetime import UTC, datetime, time, timedelta

from django import forms

DEFAULT = {"mode": "interval", "minutes": 30}
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
DAY = timedelta(days=1)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def clock(day, text):
    return datetime.combine(day, time.fromisoformat(text), tzinfo=UTC)


def window(schedule, now):
    """The most recent opening and its exclusive closing time, including overnight windows."""
    start = clock(now.date(), schedule["start"])
    end = clock(now.date(), schedule["end"])
    if end <= start:
        end += DAY
    if start > now:
        start -= DAY
        end -= DAY
    return start, end


def allowed_at(schedule, when):
    """Move delayed work and retries out of quiet hours."""
    when = when.astimezone(UTC)
    if schedule["mode"] == "window":
        start, end = window(schedule, when)
        if when >= end:
            return start + DAY
    return when


def next_slot(schedule, now):
    """First slot strictly after the event. The default slots are :00 and :30."""
    now = now.astimezone(UTC)
    mode = schedule["mode"]
    if mode == "immediate":
        return None
    if mode == "daily":
        slots = [clock(now.date(), value) for value in schedule["times"]]
        return next((slot for slot in slots if slot > now), slots[0] + DAY)
    interval = timedelta(minutes=schedule["minutes"])
    if mode == "window":
        start, end = window(schedule, now)
        slot = start + ((now - start) // interval + 1) * interval
        return slot if slot < end else start + DAY
    return EPOCH + ((now - EPOCH) // interval + 1) * interval


class ScheduleForm(forms.Form):
    mode = forms.ChoiceField(
        label="Discord delivery",
        choices=[
            ("interval", "Every X minutes"),
            ("daily", "Fixed daily times"),
            ("window", "Interval within a time window"),
            ("immediate", "Immediately, one DM per event"),
        ],
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    minutes = forms.IntegerField(
        label="Every (minutes)",
        required=False,
        min_value=1,
        max_value=1440,
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "1"}),
    )
    times = forms.CharField(
        label="Daily times (UTC)",
        required=False,
        max_length=256,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "08:00, 13:30, 20:00"}
        ),
    )
    start = forms.TimeField(
        label="From (UTC)",
        required=False,
        input_formats=["%H:%M"],
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time", "class": "form-control"}),
    )
    end = forms.TimeField(
        label="Until (UTC)",
        required=False,
        input_formats=["%H:%M"],
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time", "class": "form-control"}),
    )

    def __init__(self, data=None, *, schedule):
        initial = {"minutes": 30, "start": "08:00", "end": "22:00", **schedule}
        initial["times"] = ", ".join(schedule.get("times", []))
        super().__init__(data, prefix="discord", initial=initial)

    def clean(self):
        data = super().clean()
        mode = data.get("mode")
        if (
            mode in ("window", "interval")
            and not data.get("minutes")
            and "minutes" not in self.errors
        ):
            self.add_error("minutes", "Enter an interval from 1 to 1440 minutes.")
        if mode == "daily":
            times = re.split(r"[,\s]+", data.get("times", ""))
            if not all(CLOCK.fullmatch(value) for value in times):
                self.add_error("times", "Use 24-hour times such as 08:00, 13:30, 20:00.")
            else:
                data["times"] = sorted(set(times))
        if mode == "window":
            for key in ("start", "end"):
                if not data.get(key) and key not in self.errors:
                    self.add_error(key, "Enter a time in UTC.")
            if data.get("start") and data.get("start") == data.get("end"):
                self.add_error("end", "Choose different start and end times.")
        return data

    def schedule(self):
        data = self.cleaned_data
        mode = data["mode"]
        result = {"mode": mode}
        if mode in ("interval", "window"):
            result["minutes"] = data["minutes"]
        if mode == "window":
            for key in ("start", "end"):
                result[key] = data[key].strftime("%H:%M")
        if mode == "daily":
            result["times"] = data["times"]
        return result
