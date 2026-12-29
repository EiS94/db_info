"""DataUpdateCoordinator for the db_info integration."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.restore_state import async_get as async_get_restore_state
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .bahn_api import TripSourcesUnavailable, get_trip_info, refresh_journey
from .const import (
    CONF_CONNECTION_TYPE,
    CONF_DESTINATION,
    CONF_MAX_TRANSFERS,
    CONF_MAX_WALK,
    CONF_START,
    CONF_TRANSPORT_TYPES,
    CONF_UPDATE_INTERVAL,
    CONNECTION_ALL,
    CONNECTION_CUSTOM,
    DATETIME_ENTITY_SUFFIX,
    DEFAULT_MAX_CONNECTIONS,
    DEFAULT_MAX_TRANSFERS,
    DEFAULT_MAX_WALK,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    USE_ARRIVAL_TIME_SUFFIX,
    USE_CUSTOM_TIME_SUFFIX,
)
from .sessions import async_get_dbnav_session

_LOGGER = logging.getLogger(__name__)

_PIN_STORAGE_VERSION = 1
# A pinned connection is released this long after its arrival
_PIN_GRACE = timedelta(minutes=5)


def pin_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Storage of an entry's pinned connection."""
    return Store(hass, _PIN_STORAGE_VERSION, f"{DOMAIN}.pinned.{entry_id}")


def _is_same_connection(a: dict, b: dict) -> bool:
    """Compare by what does not change with realtime data.

    Including the arrival: the same train can be listed twice with
    different stops to get off.
    """
    return all(
        a.get(key) == b.get(key)
        for key in ("Name", "Departure", "Departure Time", "Arrival", "Arrival Time")
    )


def _has_ended(journey: dict) -> bool:
    """Whether a connection has arrived at its destination."""
    end = (
        journey.get("Arrival Time Real")
        or journey.get("Arrival Time")
        or journey.get("Departure Time")
    )
    return end is None or datetime.fromisoformat(end) + _PIN_GRACE < dt_util.utcnow()


def _departure(journey: dict) -> datetime | None:
    """Actual departure of a connection, the planned one if not known."""
    time = journey.get("Departure Time Real") or journey.get("Departure Time")
    return datetime.fromisoformat(time) if time else None


def _departure_planned(journey: dict) -> datetime | None:
    """Planned departure of a connection."""
    time = journey.get("Departure Time")
    return datetime.fromisoformat(time) if time else None


class DBInfoUpdateCoordinator(DataUpdateCoordinator):
    """Fetches trip data for a single start -> destination config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator for one config entry."""
        self.entry = entry

        # Persists across polls so MOTIS/Transitous itineraries can be
        # refreshed (cheap) instead of re-planned (expensive) - see
        # bahn_api._fetch_from_motis. Lives as long as this coordinator
        # (i.e. the config entry), which is exactly the lifetime we want.
        self._motis_state = {}

        update_interval = entry.options.get(
            CONF_UPDATE_INTERVAL,
            entry.data.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
        )

        super().__init__(
            hass,
            _LOGGER,
            name=f"db_info_{entry.entry_id}",
            update_interval=timedelta(minutes=int(update_interval)),
        )

        # Time settings of this entry, owned by the coordinator and written
        # by the switch/datetime entities (see set_time_setting). They are
        # seeded from the restored entity states so that the very first
        # refresh - which runs before the entities are added - already uses
        # them instead of silently falling back to "now".
        self.use_custom_time = False
        self.use_arrival_time = False
        self.custom_time: datetime | None = None
        self._restore_time_settings()

        # The connection pinned by the user, in the format of the journeys
        # in self.data. Kept apart from those, as it stays when the search
        # no longer returns it (departed) or fails.
        self.pinned: dict | None = None
        self._pin_store = pin_store(hass, entry.entry_id)

        # Whether self.data comes from a search for the current time; only
        # then are its delayed connections kept (see _async_keep_delayed).
        self._searched_now = False

    async def async_load_pinned(self) -> None:
        """Load the pinned connection stored before the last restart."""
        self.pinned = await self._pin_store.async_load()

    async def async_set_pinned(self, journey: dict | None) -> None:
        """Pin a connection in place of the current one; None unpins."""
        self.pinned = journey
        self.async_update_listeners()
        await self._pin_store.async_save(journey)

    async def _async_refresh_pinned(self, journeys: dict) -> None:
        """Update the pinned connection, or release it after its arrival.

        If the connection can't be fetched on its own, the
        search results are used, and failing that its last known data stays.
        """
        pinned = self.pinned
        if pinned is None:
            return

        updated = await refresh_journey(
            pinned.get("Source"),
            pinned.get("Refresh Token"),
            http_session=async_get_clientsession(self.hass),
            dbnav_session=async_get_dbnav_session(self.hass),
        ) or next(
            (j for j in journeys.values() if _is_same_connection(j, pinned)), pinned
        )

        if self.pinned is not pinned:
            # (Un)pinned by the user in the meantime
            return
        if _has_ended(updated):
            _LOGGER.debug("Pinned connection has arrived, releasing it")
            updated = None
        if updated != pinned:
            await self.async_set_pinned(updated)

    def _restore_time_settings(self) -> None:
        """Seed the time settings from the entities' last stored states."""
        try:
            last_states = async_get_restore_state(self.hass).last_states
        except Exception:  # pylint: disable=broad-except
            # Restore-state storage not loaded (e.g. in some tests); the
            # entities still push their restored values once added.
            return

        entity_reg = er.async_get(self.hass)

        def last_state(platform: str, suffix: str) -> str | None:
            entity_id = entity_reg.async_get_entity_id(
                platform, DOMAIN, f"{DOMAIN}_{self.entry.entry_id}{suffix}"
            )
            stored = last_states.get(entity_id) if entity_id else None
            return stored.state.state if stored else None

        self.use_custom_time = last_state("switch", USE_CUSTOM_TIME_SUFFIX) == "on"
        self.use_arrival_time = last_state("switch", USE_ARRIVAL_TIME_SUFFIX) == "on"
        stored_time = last_state("datetime", DATETIME_ENTITY_SUFFIX)
        if stored_time:
            self.custom_time = dt_util.parse_datetime(stored_time)

    def set_time_setting(self, name: str, value) -> bool:
        """Update one time setting; return True if a refresh is needed.

        name is one of "use_custom_time", "use_arrival_time", "custom_time".
        Changes to the arrival switch or the time itself only affect the
        query while the custom-time switch is on.
        """
        if getattr(self, name) == value:
            return False
        setattr(self, name, value)
        return name == "use_custom_time" or self.use_custom_time

    def _get_custom_time(self) -> tuple[datetime | None, bool]:
        """Return (custom_time, is_arrival) for the next query."""
        if not self.use_custom_time or self.custom_time is None:
            return None, False
        return self.custom_time, self.use_arrival_time

    async def _async_update_data(self):
        """Update the list of connections and the pinned one."""
        journeys = {}
        try:
            searched_now = not self.use_custom_time
            data = await self._async_search()
            if searched_now and self._searched_now and self.data:
                data = await self._async_keep_delayed(data)
            self._searched_now = searched_now
            journeys = data["journeys"]
            return data
        finally:
            await self._async_refresh_pinned(journeys)

    async def _async_keep_delayed(self, data: dict) -> dict:
        """Keep shown connections the search dropped but that haven't left.

        The search starts at the current time and compares it with the
        planned departure, so a delayed train vanishes before it has
        actually departed. Such connections are fetched on their own and
        stay, until their actual departure has passed. Connections that
        can't be fetched on their own (EFA) are dropped as before.
        """
        journeys = list(data["journeys"].values())
        now = dt_util.utcnow()
        first = min(
            (d for d in map(_departure_planned, journeys) if d), default=None
        )
        candidates = [
            journey
            for index, journey in sorted(self.data["journeys"].items())
            if index < DEFAULT_MAX_CONNECTIONS
            and not any(_is_same_connection(journey, j) for j in journeys)
            and (first is None or (_departure_planned(journey) or now) < first)
            and (_departure(journey) or now) > now
        ]
        if not candidates:
            return data

        refreshed = await asyncio.gather(
            *(
                refresh_journey(
                    journey.get("Source"),
                    journey.get("Refresh Token"),
                    http_session=async_get_clientsession(self.hass),
                    dbnav_session=async_get_dbnav_session(self.hass),
                )
                for journey in candidates
            )
        )
        kept = [
            journey
            for journey in refreshed
            if journey is not None and (_departure(journey) or now) > now
        ]
        if not kept:
            return data

        _LOGGER.debug("Keeping %d delayed connection(s) the search dropped", len(kept))
        merged = sorted(kept + journeys, key=lambda j: _departure_planned(j) or now)
        return {**data, "journeys": dict(enumerate(merged))}

    async def _async_search(self):
        """Fetch data from the configured trip-planning sources."""
        entry = self.entry
        start_entity = entry.data.get(CONF_START)
        destination_entity = entry.data.get(CONF_DESTINATION)

        try:
            if not start_entity or not destination_entity:
                raise UpdateFailed("Start or destination entity not configured")

            start_state = self.hass.states.get(start_entity)
            dest_state = self.hass.states.get(destination_entity)

            if start_state is None:
                raise UpdateFailed(f"Start entity {start_entity} not found")
            if dest_state is None:
                raise UpdateFailed(f"Destination entity {destination_entity} not found")

            start_attrs = start_state.attributes
            dest_attrs = dest_state.attributes

            if "latitude" not in start_attrs or "longitude" not in start_attrs:
                raise UpdateFailed(
                    f"Start entity {start_entity} has no latitude/longitude"
                )
            if "latitude" not in dest_attrs or "longitude" not in dest_attrs:
                raise UpdateFailed(
                    f"Destination entity {destination_entity} has no latitude/longitude"
                )

            start_coords = (start_attrs["latitude"], start_attrs["longitude"])
            dest_coords = (dest_attrs["latitude"], dest_attrs["longitude"])

            connection_type = entry.options.get(
                CONF_CONNECTION_TYPE,
                entry.data.get(CONF_CONNECTION_TYPE, CONNECTION_ALL),
            )

            transport_types = None
            if connection_type == CONNECTION_CUSTOM:
                transport_types = (
                    entry.options.get(
                        CONF_TRANSPORT_TYPES,
                        entry.data.get(CONF_TRANSPORT_TYPES, None),
                    )
                    or None
                )

            custom_datetime, is_arrival = self._get_custom_time()

            max_transfers = entry.options.get(
                CONF_MAX_TRANSFERS,
                entry.data.get(CONF_MAX_TRANSFERS, DEFAULT_MAX_TRANSFERS),
            )

            return await get_trip_info(
                start_coords,
                dest_coords,
                connection_type=connection_type,
                custom_datetime=custom_datetime,
                transport_types=transport_types,
                max_transfers=max_transfers,
                max_walk=entry.options.get(CONF_MAX_WALK, DEFAULT_MAX_WALK),
                is_arrival=is_arrival,
                motis_state=self._motis_state,
                http_session=async_get_clientsession(self.hass),
                dbnav_session=async_get_dbnav_session(self.hass),
            )

        except UpdateFailed:
            raise
        except TripSourcesUnavailable as err:
            # Expected during outages; the coordinator logs it once.
            raise UpdateFailed(str(err)) from err
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.exception("Error updating db_info data")
            raise UpdateFailed(err) from err
