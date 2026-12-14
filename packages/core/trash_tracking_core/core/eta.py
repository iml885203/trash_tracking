"""Replayable arrival-estimate reducer. The caller provides the clock and timers."""

from dataclasses import dataclass, field
from datetime import datetime
from math import ceil

from trash_tracking_core.models.eta_feed import (
    ARRIVAL_AGE,
    INTERRUPTED_CODES,
    MINUTE,
    PROGRESS_AGE,
    SOURCE_AGE,
    Route,
    Target,
    active,
    candidates,
    delay,
    positive_int,
)

VALID_STATES = ("approaching", "imminent", "arrived", "passed")
STATES = (
    *VALID_STATES,
    "target_unset",
    "target_changed",
    "no_service",
    "no_data",
    "stale",
    "expired",
)
SOURCE = "ntpc_schedule_plus_live_delay"


@dataclass(frozen=True)
class Deadline:
    at: datetime
    state: str
    reason: str


@dataclass(frozen=True)
class Estimate:
    state: str
    reason: str
    source_timestamp: datetime | None = None
    arrival: datetime | None = None
    minutes: int | None = None
    deadline: Deadline | None = None

    def attributes(self):
        return {
            "reason": self.reason,
            "estimated_arrival": self.arrival.isoformat() if self.arrival else None,
            "remaining_minutes": self.minutes,
            "source_timestamp": self.source_timestamp.isoformat() if self.source_timestamp else None,
            "valid_until": self.deadline.at.isoformat() if self.deadline else None,
            "validity_end_state": self.deadline.state if self.deadline else None,
            "validity_end_reason": self.deadline.reason if self.deadline else None,
            "source": SOURCE,
        }

    def next_tick(self):
        if self.deadline is None:
            return None
        if self.state == "approaching":
            return min(self.deadline.at, self.arrival - (self.minutes - 1) * MINUTE)
        return self.deadline.at


@dataclass(frozen=True)
class Observation:
    route: Route
    window: object
    timetable: dict
    car: str
    rank: int
    diff: int
    batch: datetime
    cutoff: datetime

    @property
    def key(self):
        return self.route.line, self.car, self.window.day, self.route.signature

    def stop(self, rank):
        return self.route.stops[rank - 1]

    def arrival(self, rank):
        return self.window.arrival(self.stop(rank), self.timetable[rank])


@dataclass
class Episode:
    current: Observation
    witnessed: dict = field(default_factory=dict)
    changed: set = field(default_factory=set)

    @property
    def last_arrival(self):
        return next(reversed(self.witnessed.values()), None)

    def accept(self, current):
        """Return whether the observation continues this episode."""
        previous = self.current
        step = current.rank - previous.rank
        if current.key != previous.key or current.batch - previous.batch > SOURCE_AGE or step not in (0, 1):
            return False
        if step:
            minute = current.arrival(current.rank)
            if (
                minute is None
                or minute > current.batch
                or minute + MINUTE <= previous.batch
                or (self.last_arrival is not None and minute <= self.last_arrival)
                or current.stop(current.rank).arrival == previous.stop(current.rank).arrival
                or current.stop(current.rank).fixed != 0
            ):
                return False
            self.witnessed[current.rank] = minute
        self.changed.update(
            old.rank for old, new in zip(previous.route.stops, current.route.stops) if old.arrival != new.arrival
        )
        self.current = current
        return True

    def pending(self, stop):
        if stop.pending:
            return True
        minute = self.current.arrival(stop.rank)
        first = next(iter(self.witnessed.values()))
        return stop.rank not in self.changed and minute is not None and minute + MINUTE <= first

    def deadlines(self):
        yield Deadline(self.current.window.upper, "no_service", "outside_schedule")
        yield Deadline(self.current.cutoff, "stale", "source_expired")
        if self.last_arrival is not None:
            yield Deadline(self.last_arrival + PROGRESS_AGE, "stale", "progress_expired")


class ArrivalEstimator:
    """Own each entry's feed watermark, episode and presentation state."""

    def __init__(self, target, schedule, *, configured=False):
        self.target = Target.parse(target)
        self.configured = configured or target is not None
        self.schedule = schedule
        self.watermark = None
        self.episode = None
        self.snapshot = None
        self.elapsed_progress = None
        if not self.configured:
            self.result = Estimate("target_unset", "target_unset")
        elif self.target is None:
            self.result = Estimate("target_changed", "target_invalid")
        else:
            self.result = Estimate("no_data", "awaiting_progress")

    def selection(self, route_name, now):
        return candidates(self.snapshot, route_name, now)

    def _set(self, state, reason):
        self.result = Estimate(state, reason, self.watermark)
        return self.result

    def _withdraw(self, reason, *, weak=False):
        if weak and self.result.state in ("stale", "expired"):
            return self.result
        return self._set("no_data", reason)

    def _scope(self, now):
        if self.target is None:
            return self.result
        if self.schedule.complete and not self.schedule.windows(now):
            self.episode = None
            return self._set("no_service", "outside_schedule")
        return None

    def tick(self, now):
        """Apply due cutoffs even when the display has no scheduled timer."""
        result = self.result
        if result.deadline and now >= result.deadline.at:
            self._set(result.deadline.state, result.deadline.reason)
            if result.deadline.reason == "estimate_elapsed":
                self.elapsed_progress = self.episode.last_arrival
        if self.episode and any(now >= deadline.at for deadline in self.episode.deadlines()):
            self.episode = None
            self.elapsed_progress = None
        scoped = self._scope(now)
        if scoped is not None:
            return scoped
        if result.deadline and now < result.deadline.at and result.arrival is not None:
            return self._publish(now, result.arrival)
        return self.result

    def failure(self, now):
        self.tick(now)
        self.snapshot = None
        self.episode = None
        if self.target is not None and self._scope(now) is None:
            return self._withdraw("invalid_snapshot")
        return self.result

    def skip(self, now):
        self.tick(now)
        if self.target is not None and self._scope(now) is None:
            self.episode = None
            return self._withdraw("invalid_snapshot", weak=True)
        return self.result

    def update(self, now, snapshot):
        self.tick(now)
        batch = snapshot.batch(now) if snapshot is not None else None
        if batch is None:
            self.snapshot = None
            self.episode = None
            if self.target is not None and self._scope(now) is None:
                return self._withdraw("invalid_snapshot", weak=True)
            return self.result
        if self.watermark is not None and batch <= self.watermark:
            return self.result
        self.watermark = batch
        self.snapshot = snapshot
        scoped = self._scope(now)
        if scoped is not None:
            return self._set(scoped.state, scoped.reason)
        observation, target_rank, reason = self._observation(snapshot, batch, now)
        if observation is None:
            self.episode = None
            if reason == "target_invalid":
                return self._set("target_changed", reason)
            return self._withdraw(reason)
        if self.episode is None or not self.episode.accept(observation):
            self.episode = Episode(observation)
            return self._withdraw("awaiting_progress", weak=True)
        if len(self.episode.witnessed) < 2:
            return self._withdraw("awaiting_progress", weak=True)
        return self._evaluate(now, target_rank)

    def _observation(self, snapshot, batch, now):  # noqa: C901
        target = self.target
        rows = [row for row in snapshot.body["Line"] if row.get("LineID") == target.line_id]
        if not rows:
            return None, None, "route_missing"
        possible = [row for row in rows if row.get("BarCode") not in INTERRUPTED_CODES]
        if len(possible) > 1:
            return None, None, "ambiguous_vehicle"
        if not possible:
            return None, None, "vehicle_unconfirmed"
        row = possible[0]
        route = Route.parse(row)
        if route is None:
            return None, None, "invalid_snapshot"
        if route.signature != target.route_signature:
            return None, None, "route_table_changed"
        stops = [stop for stop in route.stops if route.target(stop) == target and stop.fixed == 0]
        if len(stops) != 1:
            return None, None, "target_invalid"
        if not active(row):
            return None, None, "vehicle_unconfirmed"
        car, rank, diff = (row.get(key) for key in ("CarNO", "ArrivalRank", "Diff"))
        if not isinstance(car, str) or not car or car.strip() != car:
            return None, None, "vehicle_unconfirmed"
        if not positive_int(rank) or rank > len(route.stops) or not delay(diff):
            return None, None, "invalid_snapshot"
        windows = self.schedule.windows(batch)
        current = self.schedule.windows(now)
        if len(windows) != 1 or len(current) != 1 or current[0] != windows[0]:
            return None, None, "schedule_unconfirmed"
        window = windows[0]
        timetable = window.timetable(route)
        if timetable is None:
            return None, None, "invalid_timetable"
        return (
            Observation(route, window, timetable, car, rank, diff, batch, snapshot.cutoff(batch)),
            stops[0].rank,
            None,
        )

    def _evaluate(self, now, target_rank):
        episode = self.episode
        current = episode.current
        distance = target_rank - current.rank
        if distance <= 0:
            arrived = episode.witnessed.get(target_rank)
            if arrived is None:
                return self._withdraw("target_arrival_unconfirmed")
            return self._publish(now, target_event=arrived, passed=distance < 0)
        if distance > 15:
            return self._withdraw("target_out_of_range")
        if not episode.pending(current.stop(target_rank)):
            return self._withdraw("target_arrival_unconfirmed")
        if self.elapsed_progress is not None and episode.last_arrival <= self.elapsed_progress:
            return self._set("expired", "estimate_elapsed")
        return self._publish(now, current.timetable[target_rank] + current.diff * MINUTE)

    def _publish(self, now, arrival=None, *, target_event=None, passed=False):
        deadlines = list(self.episode.deadlines())
        minutes = None
        if arrival is not None:
            deadlines.append(Deadline(arrival, "expired", "estimate_elapsed"))
            minutes = ceil((arrival - now) / MINUTE)
            state = "imminent" if minutes <= 1 else "approaching"
        elif passed:
            state = "passed"
        else:
            deadlines.append(Deadline(target_event + ARRIVAL_AGE, "stale", "arrival_display_elapsed"))
            state = "arrived"
        deadline = min(deadlines, key=lambda item: item.at)
        if now >= deadline.at:
            if deadline.reason == "estimate_elapsed":
                self.elapsed_progress = self.episode.last_arrival
            return self._set(deadline.state, deadline.reason)
        self.result = Estimate(state, state, self.watermark, arrival, minutes, deadline)
        return self.result
