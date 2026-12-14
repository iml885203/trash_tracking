"""Exercise the real HA coordinator with the NTPC client and a local fixture server.

Run with Home Assistant 2026.12.2 installed and outbound networking disabled.
"""

import asyncio
import json
import time
import traceback
from dataclasses import asdict
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import yaml
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame
from homeassistant.helpers.template import Template

from custom_components.trash_tracking import arrival
from custom_components.trash_tracking.coordinator import TrashTrackingCoordinator
from custom_components.trash_tracking.sensor import ArrivalEtaSensor
from custom_components.trash_tracking.trash_tracking_core.clients.ntpc_api import NTPCApiClient, NTPCApiError
from custom_components.trash_tracking.trash_tracking_core.models.eta_feed import TAIPEI, Route, Schedule

ZERO = datetime(2026, 12, 14, 19, 25, tzinfo=TAIPEI)
ENTITY = "sensor.trash_tracking_arrival_estimate"


def packet(rank, now):
    points = []
    for index in range(1, 7):
        time_at = ZERO + timedelta(minutes=index - 3)
        points.append(
            dict(
                PointID=100 + index,
                SourcePointID=200 + index,
                PointRank=index,
                PointName=f"Station {index}",
                PointTime=time_at.strftime("%H:%M"),
                FixedPoint=0,
                Arrival=time_at.strftime("%H:%M") if 1 < index <= rank else "",
                ArrivalDiff=0 if 1 < index <= rank else 65535,
            )
        )
    return dict(
        TimeStamp=now.astimezone(TAIPEI).strftime("%Y%m%d%H%M%S"),
        Line=[
            dict(
                LineID="299999",
                LineName="Public fixture",
                ArrivalRank=rank,
                Diff=0,
                BarCode="000005",
                CarNO="Fixture",
                Point=points,
            )
        ],
    )


class Feed(BaseHTTPRequestHandler):
    body = b""
    status = 200
    wait = 0
    count = 0

    def log_message(self, *_args):
        pass

    def do_POST(self):
        assert self.path == "/GetAroundPoints"
        type(self).count += 1
        if self.wait:
            time.sleep(self.wait)
            return
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)


class Probe:
    def __init__(self, hass, port):
        route = Route.parse(packet(1, ZERO)["Line"][0])
        entry = ConfigEntry(
            domain="trash_tracking",
            title="Public fixture",
            data=dict(
                latitude=0.0,
                longitude=0.0,
                route_selection="Public fixture",
                enter_point="Station 2",
                exit_point="Station 5",
                schedule_weekdays=[1],
                schedule_time_start="19:15",
                schedule_time_end="19:45",
            ),
            options={"eta_target": asdict(route.target(route.stops[4]))},
            source="user",
            version=2,
            minor_version=1,
            unique_id=None,
            discovery_keys={},
            subentries_data=None,
        )
        self.hass = hass
        self.coordinator = TrashTrackingCoordinator(hass, entry)
        self.coordinator._api_client = NTPCApiClient(
            base_url=f"http://127.0.0.1:{port}", timeout=0.15, retry_delay=0, cache_enabled=False
        )
        self.sensor = ArrivalEtaSensor(self.coordinator, entry)
        self.estimator = self.coordinator.arrival.estimator
        self.estimator.schedule = Schedule([1], "19:15", "19:45", 10)

    async def refresh(self, now, body, *, available=True, count=1, status=200, wait=0):
        Feed.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        Feed.status, Feed.wait = status, wait
        before = Feed.count
        with (
            patch.object(self.coordinator, "_should_update_now", return_value=True),
            patch.object(arrival.dt_util, "utcnow", return_value=now),
        ):
            await self.coordinator.async_refresh()
        assert self.coordinator.last_update_success is available
        assert Feed.count - before == count
        return self.estimator.result

    async def seal(self, diff=0):
        for rank, shift in [(1, -80), (2, -48), (3, 13)]:
            now = ZERO + timedelta(seconds=shift)
            body = packet(rank, now)
            body["Line"][0]["Diff"] = diff
            await self.refresh(now, body)
        assert self.estimator.result.state == "approaching"

    def assert_card(self, expected):
        self.hass.states.async_set(ENTITY, self.sensor.native_value, self.sensor.extra_state_attributes)
        for lang, label in zip(("en", "zh-Hant"), expected):
            template = yaml.safe_load(Path(f"docs/arrival-card-{lang}.yaml").read_text())["content"]
            assert label in Template(template, self.hass).async_render(), label


CASES = [
    ("array", [], False, 1),
    ("missing", {}, True, 1),
    ("null", {"Line": None}, False, 1),
    ("number", {"Line": 10}, False, 1),
    ("string", {"Line": "wrong"}, True, 1),
    ("invalid row", {"Line": [None]}, True, 1),
    ("non-JSON", b"not JSON", False, 3),
    ("valid empty", {"Line": []}, True, 1),
]


async def assert_recovery(probe, now, result):
    """Late packets leave the result intact. Two new transitions restore it."""
    old = packet(2, probe.estimator.watermark - timedelta(seconds=1))
    assert await probe.refresh(now, old) == result
    for rank in (1, 2, 3):
        restart = now + timedelta(minutes=rank)
        rows = packet(rank, restart)
        row = rows["Line"][0]
        row["Diff"] = 9
        if rank > 1:
            point = row["Point"][rank - 1]
            point["Arrival"] = restart.strftime("%H:%M")
            scheduled = datetime.combine(restart.date(), datetime.strptime(point["PointTime"], "%H:%M").time(), TAIPEI)
            point["ArrivalDiff"] = int((restart.replace(second=0) - scheduled).total_seconds() / 60)
        final = await probe.refresh(restart, rows)
        if rank <= 2:
            assert final.state == (result.state if result.state in ("stale", "expired") else "no_data")
    assert final.state == "approaching", final


async def assert_payload(probe, start, name, payload, available, count):
    await probe.seal(diff=1 if start == "stale" else 0)
    if start == "expired":
        # Establish a live snapshot whose ETA expires before freshness.
        renew = ZERO + timedelta(seconds=74)
        await probe.refresh(renew, packet(3, renew))
    now = ZERO + timedelta(seconds={"approaching": 30, "expired": 121, "stale": 134}[start])
    before = probe.estimator.tick(now)
    assert before.state == start, before
    watermark = probe.estimator.watermark
    body = dict(payload, TimeStamp=now.strftime("%Y%m%d%H%M%S")) if isinstance(payload, dict) else payload
    result = await probe.refresh(now, body, available=available, count=count)
    print(start, name, result.state, result.reason, flush=True)
    if name == "valid empty":
        assert (result.state, result.reason) == ("no_data", "route_missing")
        assert probe.estimator.watermark == now and probe.estimator.snapshot is not None
    else:
        assert (result.state, result.reason) == (
            (before.state, before.reason) if start != "approaching" else ("no_data", "invalid_snapshot")
        )
        assert probe.estimator.watermark == watermark and probe.estimator.snapshot is None
        if start == "expired":
            probe.assert_card(("Estimated time elapsed", "預估時間已過"))
        elif start == "stale":
            probe.assert_card(("Data expired", "資料過期"))
    assert probe.estimator.episode is None
    assert result.arrival is result.minutes is result.deadline is None
    await assert_recovery(probe, now, result)


async def matrix(hass, port):
    failures = []
    for start in ("approaching", "expired", "stale"):
        for case in CASES:
            probe = Probe(hass, port)
            try:
                await assert_payload(probe, start, *case)
            except AssertionError:
                traceback.print_exc()
                failures.append((start, case[0]))
            finally:
                probe.coordinator.arrival.stop()
    for body, status, wait in [(b"not read", 503, 0), (b"", 200, 0.3)]:
        probe = Probe(hass, port)
        try:
            await probe.seal(diff=1)
            now = ZERO + timedelta(seconds=134)
            assert probe.estimator.tick(now).state == "stale"
            watermark = probe.estimator.watermark
            result = await probe.refresh(now, body, available=False, count=3, status=status, wait=wait)
            assert (result.state, result.reason) == ("no_data", "invalid_snapshot")
            assert probe.estimator.watermark == watermark and probe.estimator.episode is None
        finally:
            probe.coordinator.arrival.stop()
    assert not failures, failures


def legacy(port):
    client = NTPCApiClient(base_url=f"http://127.0.0.1:{port}", timeout=0.15, retry_delay=0, cache_enabled=False)
    for name, payload, available, count in CASES:
        Feed.wait, Feed.status = 0, 200
        Feed.body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        before = Feed.count
        if available:
            assert type(client.get_around_points(0, 0)) is list
        else:
            try:
                client.get_around_points(0, 0)
            except NTPCApiError:
                pass
            else:
                raise AssertionError(name)
        assert Feed.count - before == count


async def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Feed)
    Thread(target=server.serve_forever, daemon=True).start()
    hass = HomeAssistant("/config")
    frame.async_setup(hass)
    port = server.server_address[1]
    try:
        await asyncio.to_thread(legacy, port)
        await matrix(hass, port)
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
