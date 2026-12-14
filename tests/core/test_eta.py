"""Replay the v3 contract with synthetic station IDs and Taipei timestamps."""

from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta

import pytest
from trash_tracking_core.core.eta import ArrivalEstimator
from trash_tracking_core.models.eta_feed import TAIPEI, RawSnapshot, Route, Schedule

MISSING = object()


def at(wall, day=14):
    return datetime.fromisoformat(f"2026-12-{day:02}T{wall}").replace(tzinfo=TAIPEI)


def stop(rank, scheduled="19:20"):
    return {
        "PointRank": rank,
        "SourcePointID": rank + 500,
        "PointID": rank + 1000,
        "PointName": f"Public example {rank}",
        "PointTime": scheduled,
        "FixedPoint": 0,
        "Arrival": "",
        "ArrivalDiff": 65535,
    }


def route(count=72):
    return {
        "LineID": "299999",
        "LineName": "Public example",
        "CarNO": "Test truck",
        "ArrivalRank": 1,
        "Diff": 9,
        "BarCode": "000005",
        "Point": [stop(rank, "19:18" if rank <= 28 else "19:36") for rank in range(1, count + 1)],
    }


def observe(machine, table, wall, rank=None, arrival=None, *, received=None, now=None):
    batch = at(wall) if isinstance(wall, str) else wall
    if rank is not None:
        table["ArrivalRank"] = rank
    if arrival is not None:
        point = table["Point"][table["ArrivalRank"] - 1]
        point.update(Arrival=arrival[0], ArrivalDiff=arrival[1])
    rows = table if isinstance(table, list) else [table]
    snapshot = RawSnapshot({"TimeStamp": batch.strftime("%Y%m%d%H%M%S"), "Line": deepcopy(rows)}, received or batch)
    return machine.update(now or batch, snapshot)


def estimator(table, target=28, schedule=None):
    parsed = Route.parse(table)
    saved = asdict(parsed.target(parsed.stops[target - 1]))
    return ArrivalEstimator(saved, schedule or Schedule([1], "19:15", "20:15", 10))


def seal(machine, table):
    assert observe(machine, table, "19:23:55", 25).state == "no_data"
    assert observe(machine, table, "19:24:24", 26, ("19:24", 6)).state == "no_data"
    return observe(machine, table, "19:25:00", 27, ("19:25", 7))


def test_public_witness_reconstruction():
    # The independent public observation supplies ranks, minutes and delay.
    # The identities, surrounding table and lead-in events are synthetic.
    table = route()
    table["Point"][46].update(Arrival="18:38", ArrivalDiff=-58)
    schedule = Schedule([1], "18:30", "20:00", 10)
    cold = estimator(table, schedule=schedule)
    assert observe(cold, table, "19:25:56", 27, ("19:25", 7)).reason == "awaiting_progress"
    table["Point"][26].update(Arrival="", ArrivalDiff=65535)
    machine = estimator(table, schedule=schedule)
    seal(machine, table)
    result = observe(machine, table, "19:25:56", 27)
    assert result.state == "approaching"
    assert (result.arrival, result.minutes) == (at("19:27:00"), 2)
    assert 47 not in machine.episode.witnessed
    far_target = estimator(route(), target=47)
    table = route()
    table["Point"][46].update(Arrival="18:38", ArrivalDiff=-58)
    assert seal(far_target, table).reason == "target_out_of_range"


@pytest.mark.parametrize("timer_first", [False, True])
def test_estimate_cutoff_and_concurrent_arrival(timer_first):
    table = route()
    machine = estimator(table)
    seal(machine, table)
    result = observe(machine, table, "19:26:00", 27)
    assert (result.state, result.minutes) == ("imminent", 1)
    assert result.deadline.reason == "estimate_elapsed"
    if timer_first:
        assert machine.tick(at("19:27:00")).state == "expired"
    result = observe(machine, table, "19:27:00", 28, ("19:27", 9))
    assert machine.tick(at("19:27:00")) == result
    assert result.state == "arrived"
    assert result.arrival is result.minutes is None


def test_cutoff_priority_and_late_callback():
    table = route()
    machine = estimator(table, schedule=Schedule([1], "19:15", "19:17", 10))
    for row in table["Point"][28:]:
        row["PointTime"] = "19:18"
    machine = estimator(table, schedule=machine.schedule)
    result = seal(machine, table)
    assert result.deadline.reason == "outside_schedule"
    assert machine.tick(at("19:27:00")).state == "no_service"
    table = route()
    machine = estimator(table)
    result = seal(machine, table)
    assert result.deadline.reason == "source_expired"
    result = observe(machine, table, "19:27:00", 28, ("19:27", 9))
    assert (result.state, result.reason) == ("stale", "source_expired")
    assert not machine.episode.witnessed
    table = route()
    table["Diff"] = 8
    machine = estimator(table)
    result = seal(machine, table)
    assert result.deadline.reason == "estimate_elapsed"
    assert machine.tick(at("19:27:02")).state == "expired"
    assert machine.episode is None


def test_arrived_lifetime_passed_and_source_cutoff():
    table = route()
    machine = estimator(table, target=27)
    result = seal(machine, table)
    assert result.state == "arrived"
    assert observe(machine, table, "19:26:30", 27).deadline.at == at("19:27:00")
    assert machine.tick(at("19:27:00")).reason == "arrival_display_elapsed"
    assert machine.result.deadline is None
    result = observe(machine, table, "19:27:10", 28, ("19:27", 9))
    assert result.state == "passed"
    assert result.deadline.at == at("19:29:10")
    assert machine.tick(at("19:29:10")).reason == "source_expired"


def test_progress_cutoff_through_new_batches_and_first_new_transition():
    table = route()
    table["Point"][27]["PointTime"] = "19:35"
    machine = estimator(table)
    seal(machine, table)
    observe(machine, table, "19:26:35", 27)
    observe(machine, table, "19:27:40", 27)
    result = observe(machine, table, "19:28:01", 27)
    assert (result.state, result.reason) == ("stale", "progress_expired")
    assert observe(machine, table, "19:28:35", 28, ("19:28", -7)) == result
    assert observe(machine, table, "19:29:04", 29, ("19:29", -7)).state == "passed"


def test_expired_does_not_revive_with_diff_and_checks_hidden_deadlines():
    table = route()
    table["Diff"] = 8
    machine = estimator(table)
    seal(machine, table)
    result = machine.tick(at("19:26:00"))
    assert result.state == "expired"
    table["Diff"] = 25
    assert observe(machine, table, "19:26:30", 27).state == "expired"
    assert observe(machine, table, "19:28:01", 28, ("19:28", 10)).state == "expired"
    assert not machine.episode.witnessed


def test_invalid_envelopes_watermark_and_older_packets():
    table = route()
    machine = estimator(table)
    result = seal(machine, table)
    original_batch = machine.watermark
    assert observe(machine, [], "19:24:58", now=at("19:25:10")) == result
    assert observe(machine, [], "19:25:00", now=at("19:25:10")) == result
    assert machine.update(at("19:25:10"), RawSnapshot([], at("19:25:10"))).reason == "invalid_snapshot"
    assert machine.watermark == original_batch
    assert observe(machine, table, "20:15:00", now=at("19:25:11")).state == "no_data"
    assert machine.watermark == original_batch
    assert observe(machine, table, "19:25:12").reason == "awaiting_progress"
    assert machine.watermark == at("19:25:12")
    machine = estimator(table)
    assert observe(machine, table, "19:25:12", now=at("19:27:12")).reason == "invalid_snapshot"
    assert machine.watermark is None


def test_timeout_invalidates_but_does_not_move_watermark():
    table = route()
    machine = estimator(table)
    seal(machine, table)
    assert machine.selection("Public example", at("19:25:10")) is not None
    assert machine.failure(at("19:25:15")).reason == "invalid_snapshot"
    assert machine.watermark == at("19:25:00")
    assert machine.selection("Public example", at("19:25:15")) is None
    assert machine.episode is None


def test_truncated_table_recovery_and_reordered_rows():
    table = route()
    machine = estimator(table)
    target = machine.target
    seal(machine, table)
    flipped = deepcopy(table)
    flipped["Point"].reverse()
    assert observe(machine, flipped, "19:25:05").state == "approaching"
    cropped = deepcopy(table)
    cropped["Point"] = cropped["Point"][:-2]
    assert observe(machine, cropped, "19:25:10").reason == "route_table_changed"
    assert machine.target == target
    assert observe(machine, table, "19:25:20").reason == "awaiting_progress"
    assert observe(machine, table, "19:26:20", 28, ("19:26", 8)).reason == "awaiting_progress"
    assert observe(machine, table, "19:27:20", 29, ("19:27", -9)).state == "passed"


def test_arrival_leads_rank_and_same_minute_cannot_seal():
    table = route()
    machine = estimator(table)
    observe(machine, table, "19:23:50", 25)
    table["Point"][25].update(Arrival="19:24", ArrivalDiff=6)
    observe(machine, table, "19:24:04", 25)
    assert observe(machine, table, "19:24:24", 26).reason == "awaiting_progress"
    assert not machine.episode.witnessed
    observe(machine, table, "19:24:35", 27, ("19:24", 6))
    assert observe(machine, table, "19:24:55", 28, ("19:24", 6)).reason == "awaiting_progress"
    assert not machine.episode.witnessed


@pytest.mark.parametrize("change", ["rewind", "jump", "car", "old_event"])
def test_new_episode_resets_evidence(change):
    table = route()
    machine = estimator(table)
    seal(machine, table)
    if change == "rewind":
        table["ArrivalRank"] = 2
    elif change == "jump":
        table["ArrivalRank"] = 29
    elif change == "car":
        table["CarNO"] = "Another truck"
    else:
        table["ArrivalRank"] = 28
        table["Point"][27].update(Arrival="19:21", ArrivalDiff=3)
    assert observe(machine, table, "19:25:30").reason == "awaiting_progress"
    assert not machine.episode.witnessed


@pytest.mark.parametrize("arrival", ["unchanged", "changed", "intersection"])
def test_old_arrival_must_be_unchanged_and_strictly_earlier(arrival):
    table = route()
    minute = ("19:24", 6) if arrival == "intersection" else ("19:21", 3)
    table["Point"][27].update(Arrival=minute[0], ArrivalDiff=minute[1])
    machine = estimator(table)
    if arrival == "changed":
        observe(machine, table, "19:23:55", 25)
        table["Point"][27].update(Arrival="19:22", ArrivalDiff=4)
        observe(machine, table, "19:24:24", 26, ("19:24", 6))
        result = observe(machine, table, "19:25:00", 27, ("19:25", 7))
    else:
        result = seal(machine, table)
    assert result.state == ("approaching" if arrival == "unchanged" else "no_data")


@pytest.mark.parametrize(
    "key, value",
    [
        ("Diff", True),
        ("Diff", MISSING),
        ("Diff", None),
        ("Diff", "9"),
        ("Diff", 9.0),
        ("Diff", 65535),
        ("Diff", -121),
        ("Diff", 121),
        ("ArrivalRank", 0),
        ("ArrivalRank", -1),
        ("ArrivalRank", True),
        ("ArrivalRank", None),
        ("BarCode", "000001"),
        ("BarCode", ""),
        ("BarCode", "000006"),
        ("BarCode", "299998"),
        ("BarCode", MISSING),
        ("CarNO", " padded "),
    ],
)
def test_invalid_vehicle_inputs(key, value):
    table = route()
    machine = estimator(table)
    seal(machine, table)
    if value is MISSING:
        del table[key]
    else:
        table[key] = value
    assert observe(machine, table, "19:25:30").state == "no_data"
    assert machine.episode is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("Arrival", MISSING),
        ("Arrival", None),
        ("Arrival", " "),
        ("Arrival", "9:00"),
        ("ArrivalDiff", MISSING),
        ("ArrivalDiff", None),
        ("ArrivalDiff", "65535"),
        ("ArrivalDiff", True),
        ("ArrivalDiff", 65535.0),
        ("ArrivalDiff", 0),
    ],
)
def test_unknown_is_not_explicitly_pending(field, value):
    table = route()
    target = table["Point"][27]
    if value is MISSING:
        target.pop(field)
    else:
        target[field] = value
    assert seal(estimator(table), table).reason == "target_arrival_unconfirmed"


@pytest.mark.parametrize(
    "difference, target_rank, outcome",
    [
        (-120, 28, "expired"),
        (-1, 28, "expired"),
        (0, 28, "expired"),
        (120, 28, "approaching"),
        (9, 42, "approaching"),
        (9, 43, "no_data"),
    ],
)
def test_delay_and_station_range_boundaries(difference, target_rank, outcome):
    table = route()
    table["Diff"] = difference
    result = seal(estimator(table, target_rank), table)
    assert result.state == outcome
    if result.minutes is not None:
        assert result.minutes > 0


def test_options_snapshot_ambiguity_and_expiry():
    table = route()
    machine = estimator(table)
    seal(machine, table)
    assert machine.selection("Public example", at("19:26:59")).signature == machine.target.route_signature
    assert machine.selection("Public example", at("19:27:00")) is None
    another = deepcopy(table)
    another["LineID"] = "299998"
    observe(machine, [table, another], "19:25:10")
    assert machine.selection("Public example", at("19:25:10")) is None
    another["LineID"] = table["LineID"]
    another["CarNO"] = "Other vehicle"
    another.pop("BarCode")
    assert observe(machine, [table, another], "19:25:20").reason == "ambiguous_vehicle"


def test_midnight_service_day_and_ambiguous_buffer():
    table = route(4)
    for item, wall in zip(table["Point"], ("23:57", "23:59", "00:00", "00:04")):
        item["PointTime"] = wall
    table["Diff"] = 0
    machine = estimator(table, 4, Schedule([1], "23:55", "00:09", 10))
    observe(machine, table, at("23:58:40"), 1)
    observe(machine, table, at("23:59:25"), 2, ("23:59", 0))
    result = observe(machine, table, at("00:00:08", 15), 3, ("00:00", 0))
    assert result.arrival == at("00:04:00", 15)
    assert machine.episode.current.window.day == at("23:55:00").date()
    table["Point"][3].update(Arrival="23:59", ArrivalDiff=-5)
    assert observe(machine, table, at("00:00:24", 15), 3).reason == "target_arrival_unconfirmed"
    overlap = estimator(table, 4, Schedule([1, 2], "00:01", "23:59", 10))
    assert observe(overlap, table, at("00:00:30", 15), 3).reason == "schedule_unconfirmed"
    assert observe(machine, table, at("23:58:40", 15), 1).state == "no_service"
