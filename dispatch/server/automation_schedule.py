"""UTC calendar for pool automations. No local clock or timezone conversions."""
import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Union

UTC_STAMP = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{1,6})?)?Z$"


def utc(stamp: str) -> datetime:
    # Python 3.10's fromisoformat does not handle Z or arbitrary fractional precision.
    if not re.fullmatch(UTC_STAMP, stamp):
        raise ValueError
    whole, dot, fraction = stamp[:-1].partition(".")
    return datetime.fromisoformat(whole + (dot + fraction.ljust(6, "0") if dot else "")).replace(tzinfo=timezone.utc)


def field_values(field, low, high, names=()):
    def number(value):
        if value in names:
            return low + names.index(value)
        if not re.fullmatch("[0-9]+", value):
            raise ValueError
        return int(value)

    values = set()
    for term in field.split(","):
        span, slash, stride = term.partition("/")
        if slash and not re.fullmatch("[0-9]+", stride):
            raise ValueError
        step = int(stride) if slash else 1
        if span == "*":
            start, end = low, high
        else:
            first, dash, last = span.partition("-")
            start = number(first)
            end = number(last) if dash else high if slash else start
        if not low <= start <= end <= high or step < 1:
            raise ValueError
        values.update(range(start, end + 1, step))
    return sorted(values)


@dataclass(frozen=True)
class Calendar:
    minute: int
    hours: list[int]
    days: list[int]
    months: list[int]
    weekdays: set[int]
    either: bool

    def occurrence(self, at: datetime, *, latest=False) -> Optional[datetime]:
        """Next strictly after at, or latest at/before it. Jump by calendar fields, never by minutes."""
        step = -1 if latest else 1
        # A Gregorian cycle covers every possible date/weekday combination, including century gaps.
        for year in range(at.year, at.year + 401 * step, step):
            if not 1 <= year <= 9999:
                break
            for month in self.months[::step]:
                if year == at.year and (month - at.month) * step < 0:
                    continue
                first, length = calendar.monthrange(year, month)
                for day in (range(1, length + 1) if self.either else self.days)[::step]:
                    if day > length or (year == at.year and month == at.month and (day - at.day) * step < 0):
                        continue
                    if (first + day) % 7 not in self.weekdays and not (self.either and day in self.days):
                        continue
                    for hour in self.hours[::step]:
                        candidate = datetime(year, month, day, hour, self.minute, tzinfo=timezone.utc)
                        if (candidate <= at) == latest:
                            return candidate
        return None


def compile_rule(rule: dict) -> Union[datetime, Calendar]:
    """Compile a validated wire schedule (also the format persisted in SQLite)."""
    if rule["type"] == "once":
        return utc(rule["at"])
    if rule["type"] == "cron":
        minute, hour, day, month, weekday = rule["expr"].upper().split()
    elif rule["type"] == "hourly":
        minute, hour, day, month, weekday = str(rule.get("minute", 0)), "*", "*", "*", "*"
    else:
        hour, minute = rule["time"].split(":")
        day = month = "*"
        weekday = str(rule["weekday"]) if rule["type"] == "weekly" else "1-5" if rule["type"] == "weekdays" else "*"
    minutes = field_values(minute, 0, 59)
    # Every selected hour has the same minute set. Two distinct minutes always violate the minimum.
    if len(minutes) != 1:
        raise ValueError
    return Calendar(minutes[0], field_values(hour, 0, 23), field_values(day, 1, 31),
                    field_values(month, 1, 12, "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()),
                    {n % 7 for n in field_values(weekday, 0, 7, "SUN MON TUE WED THU FRI SAT".split())},
                    not day.startswith("*") and not weekday.startswith("*"))


def next_time(rule, at):
    if isinstance(rule, datetime):
        return rule if rule > at else None
    return rule.occurrence(at)
