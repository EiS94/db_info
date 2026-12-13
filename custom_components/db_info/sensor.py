from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEFAULT_MAX_CONNECTIONS, PINNED_SUFFIX
from .entity import build_device_info


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    sensors = []

    for i in range(DEFAULT_MAX_CONNECTIONS):
        sensors.append(DBTrainSensor(coordinator, entry, i))

    # No update_before_add: the coordinator already holds fresh data from
    # async_config_entry_first_refresh, and update_before_add would make
    # every sensor request yet another refresh (= extra API round trips).
    async_add_entities([*sensors, DBPinnedSensor(coordinator, entry)])

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service("pin_connection", None, "async_pin")
    platform.async_register_entity_service("unpin_connection", None, "async_unpin")


class _DBConnectionSensor(CoordinatorEntity, Entity):
    """Sensor showing the connection returned by _journey()."""

    _attr_has_entity_name = True

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self.entry = entry
        self._attr_device_info = build_device_info(entry)

    def _journey(self):
        raise NotImplementedError

    @property
    def state(self):
        journey = self._journey()
        if journey:
            return journey.get("Departure Time Real") or journey.get("Departure Time")
        return None

    @property
    def extra_state_attributes(self):
        journey = self._journey()
        if not journey:
            return {}

        return {
            "Departure": journey.get("Departure"),
            "Arrival": journey.get("Arrival"),
            "Departure Time": journey.get("Departure Time"),
            "Departure Time Real": journey.get("Departure Time Real"),
            "Arrival Time": journey.get("Arrival Time"),
            "Arrival Time Real": journey.get("Arrival Time Real"),
            "Duration": journey.get("Duration"),
            "Name": journey.get("Name"),
            "Transfers": journey.get("Transfers"),
            "Problems": journey.get("Problems"),
            # Walks to the first and from the last stop
            "Walk Before": journey.get("Walk Before"),
            "Walk Before Distance": journey.get("Walk Before Distance"),
            "Walk After": journey.get("Walk After"),
            "Walk After Distance": journey.get("Walk After Distance"),
            "Leave At": journey.get("Leave At"),
            "Arrive At Destination": journey.get("Arrive At Destination"),
            "Duration Door To Door": journey.get("Duration Door To Door"),
            "Details": journey.get("Details"),
            "Source": journey.get("Source"),
        }

    async def async_pin(self):
        """Pin the connection this sensor shows right now."""
        journey = self._journey()
        if not journey:
            raise ServiceValidationError(
                f"{self.entity_id} shows no connection that could be pinned"
            )
        await self.coordinator.async_set_pinned(journey)

    async def async_unpin(self):
        """Release the pinned connection of this entry."""
        await self.coordinator.async_set_pinned(None)


class DBTrainSensor(_DBConnectionSensor):
    """One of the next connections found by the search."""

    def __init__(self, coordinator, entry, index):
        super().__init__(coordinator, entry)
        self.index = index
        self._attr_icon = "mdi:train"
        self._attr_name = f"Verbindung {index + 1}"
        self._attr_unique_id = f"db_info_{entry.entry_id}_{index + 1}"

    def _journey(self):
        data = self.coordinator.data or {}
        return (data.get("journeys") or {}).get(self.index)


class DBPinnedSensor(_DBConnectionSensor):
    """The pinned connection, kept up to date until it has arrived."""

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_icon = "mdi:pin"
        self._attr_name = "Angepinnte Verbindung"
        self._attr_unique_id = f"db_info_{entry.entry_id}{PINNED_SUFFIX}"

    def _journey(self):
        return self.coordinator.pinned

    @property
    def available(self):
        # Independent of the search: the pin is updated on its own, and it
        # must stay possible to release it (HA skips unavailable entities).
        return True

    @property
    def extra_state_attributes(self):
        # db-info-card recognises this sensor by the "Pinned" attribute
        return {**super().extra_state_attributes, "Pinned": self._journey() is not None}
