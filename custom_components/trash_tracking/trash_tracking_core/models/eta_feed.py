"""Strict interpretation of the uncoerced NTPC feed for arrival estimates."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
SOURCE_AGE = timedelta(seconds=120)
PROGRESS_AGE = timedelta(seconds=180)
ARRIVAL_AGE = timedelta(seconds=120)
FUTURE_TOLERANCE = timedelta(seconds=5)
MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)
INTERRUPTED_CODES = ("000003", "000004", "000006", "000013", "000014", "000015")


def clock(value):
    if isinstance(value, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        return time.fromisoformat(value)
    return None


def line_id(value):
    return isinstance(value, str) and re.fullmatch(r"2[0-9]{5}", value) is not None


def positive_int(value):
    return type(value) is int and value > 0


def delay(value):
    return type(value) is int and -120 <= value <= 120


@dataclass(frozen=True)
class RawSnapshot:
    body: object
    received: datetime

    def batch(self, now):
        if not isinstance(self.body, dict):
            return None
        rows = self.body.get("Line")
        stamp = self.body.get("TimeStamp")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return None
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{14}", stamp):
            return None
        try:
            batch = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=TAIPEI).astimezone(timezone.utc)
        except ValueError:
            return None
        if batch > min(now, self.received) + FUTURE_TOLERANCE or now >= self.cutoff(batch):
            return None
        return batch

    def cutoff(self, batch):
        return min(batch, self.received) + SOURCE_AGE


@dataclass(frozen=True)
class Target:
    line_id: str
    source_point_id: int
    point_id: int
    route_signature: str

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict):
            return None
        route = value.get("line_id")
        source = value.get("source_point_id")
        point = value.get("point_id")
        signature = value.get("route_signature")
        if (
            line_id(route)
            and positive_int(source)
            and positive_int(point)
            and isinstance(signature, str)
            and re.fullmatch(r"[a-f0-9]{64}", signature)
        ):
            return cls(route, source, point, signature)
        return None


@dataclass(frozen=True)
class Stop:
    rank: int
    source_id: int
    point_id: int
    scheduled: str
    fixed: int
    name: str
    raw: dict

    @classmethod
    def parse(cls, row):
        if not isinstance(row, dict):
            return None
        rank, source, point = (row.get(key) for key in ("PointRank", "SourcePointID", "PointID"))
        scheduled, fixed = row.get("PointTime"), row.get("FixedPoint")
        if not all(map(positive_int, (rank, source, point))) or clock(scheduled) is None:
            return None
        if type(fixed) is not int or fixed < 0:
            return None
        name = row.get("PointName")
        return cls(
            rank,
            source,
            point,
            scheduled,
            fixed,
            name if isinstance(name, str) else "",
            row,
        )

    @property
    def arrival(self):
        # Keep presence and JSON type, including bool versus int.
        return tuple(
            (key in self.raw, type(self.raw.get(key)), self.raw.get(key)) for key in ("Arrival", "ArrivalDiff")
        )

    @property
    def pending(self):
        return self.arrival == ((True, str, ""), (True, int, 65535))


@dataclass(frozen=True)
class Route:
    line: str
    stops: tuple[Stop, ...]
    signature: str

    @classmethod
    def parse(cls, row):
        line, rows = row.get("LineID"), row.get("Point")
        if not line_id(line) or not isinstance(rows, list) or not rows:
            return None
        stops = [Stop.parse(point) for point in rows]
        if any(stop is None for stop in stops):
            return None
        stops.sort(key=lambda stop: stop.rank)
        count = len(stops)
        if (
            [stop.rank for stop in stops] != list(range(1, count + 1))
            or len({stop.source_id for stop in stops}) != count
            or len({stop.point_id for stop in stops}) != count
        ):
            return None
        sequence = [(stop.rank, stop.source_id, stop.point_id, stop.scheduled, stop.fixed) for stop in stops]
        signature = hashlib.sha256(json.dumps(sequence, separators=(",", ":")).encode("ascii")).hexdigest()
        return cls(line, tuple(stops), signature)

    def target(self, stop):
        return Target(self.line, stop.source_id, stop.point_id, self.signature)


def active(row):
    barcode = row.get("BarCode")
    return isinstance(barcode, str) and barcode in ("000005", "000007", row.get("LineID")) and bool(barcode)


def candidates(snapshot, route_name, now):
    """Return a unique current observation for the configured route name."""
    if snapshot is None or snapshot.batch(now) is None:
        return None
    rows = [row for row in snapshot.body["Line"] if row.get("LineName") == route_name]
    tables = [Route.parse(row) for row in rows]
    if not tables or any(table is None for table in tables):
        return None
    first = tables[0]
    if all((table.line, table.signature) == (first.line, first.signature) for table in tables):
        return first
    return None


@dataclass(frozen=True)
class ServiceWindow:
    day: date
    start: datetime
    end: datetime
    lower: datetime
    upper: datetime

    def timetable(self, route):
        """Expand ordered station times within one observed service window."""
        offsets = {}
        offset = timedelta()
        previous = None
        for stop in route.stops:
            wall = clock(stop.scheduled)
            if previous is not None and wall < previous:
                offset += DAY
                if offset > DAY:
                    return None
            offsets[stop.rank] = datetime.combine(self.day, wall, TAIPEI) + offset
            previous = wall
        first, last = offsets[1], offsets[len(offsets)]
        shifts = [
            shift for shift in (-DAY, timedelta(), DAY) if self.lower <= first + shift <= last + shift < self.upper
        ]
        if len(shifts) != 1:
            return None
        return {rank: at + shifts[0] for rank, at in offsets.items()}

    def arrival(self, stop, scheduled):
        wall, difference = clock(stop.raw.get("Arrival")), stop.raw.get("ArrivalDiff")
        if wall is None or not delay(difference):
            return None
        instant = scheduled + timedelta(minutes=difference)
        if instant.time() == wall and self.lower <= instant < self.upper:
            return instant
        return None


class Schedule:
    """Resolve a unique service day using the entry's official weekday convention."""

    def __init__(self, weekdays, start, end, buffer_minutes):
        self.weekdays = weekdays
        self.start, self.end = clock(start), clock(end)
        self.buffer = timedelta(minutes=buffer_minutes)
        self.complete = (
            isinstance(weekdays, (list, tuple))
            and bool(weekdays)
            and all(type(day) is int and 0 <= day <= 6 for day in weekdays)
            and self.start is not None
            and self.end is not None
            and self.start != self.end
        )

    def windows(self, now):
        if not self.complete:
            return []
        local_day = now.astimezone(TAIPEI).date()
        windows = []
        for offset in (-1, 0, 1):
            day = local_day + timedelta(days=offset)
            if (day.weekday() + 1) % 7 not in self.weekdays:
                continue
            start = datetime.combine(day, self.start, TAIPEI)
            end = datetime.combine(day, self.end, TAIPEI)
            if end < start:
                end += DAY
            window = ServiceWindow(day, start, end, start - self.buffer, end + self.buffer)
            if window.lower <= now < window.upper:
                windows.append(window)
        return windows
