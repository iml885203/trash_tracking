"""Event-loop ownership of ETA reductions and display deadlines."""

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .const import DOMAIN, ETA_TARGET
from .trash_tracking_core.core.eta import ArrivalEstimator


class ArrivalRuntime:
    """Publish independently of the legacy coordinator state and availability."""

    def __init__(self, hass, entry, schedule):
        self.hass = hass
        self.entry_id = entry.entry_id
        self.configured_target = entry.options.get(ETA_TARGET)
        self.estimator = ArrivalEstimator(
            self.configured_target,
            schedule,
            configured=ETA_TARGET in entry.options,
        )
        self.active = True
        self._generation = 0
        self._cancel_timer = None
        self._listeners = set()

    @callback
    def subscribe(self, listener):
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _invalidate_timer(self):
        self._generation += 1
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None

    @callback
    def stop(self):
        self.active = False
        self._invalidate_timer()

    @callback
    def reduce(self, operation, *args):
        if not self.active:
            return
        previous = self.estimator.result
        result = operation(dt_util.utcnow(), *args)
        # A replayed batch may leave the currently armed boundary intact.
        if result == previous and self._cancel_timer is not None:
            return
        self._invalidate_timer()
        tick = result.next_tick()
        if tick is not None:
            generation = self._generation

            @callback
            def wake(_scheduled):
                coordinator = self.hass.data.get(DOMAIN, {}).get(self.entry_id)
                if (
                    self.active
                    and generation == self._generation
                    and coordinator is not None
                    and coordinator.arrival is self
                ):
                    self._cancel_timer = None
                    self.reduce(self.estimator.tick)

            self._cancel_timer = async_track_point_in_utc_time(self.hass, wake, tick)
        if result != previous:
            for listener in tuple(self._listeners):
                listener()

    @callback
    def selection(self, route_name):
        if self.active:
            return self.estimator.selection(route_name, dt_util.utcnow())
        return None
