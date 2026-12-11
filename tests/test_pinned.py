"""Tests for pinning a connection (entity services, refresh, release)."""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.db_info import bahn_api
from custom_components.db_info.bahn_api import TripSourcesUnavailable
from custom_components.db_info.const import CONF_DESTINATION, CONF_START, DOMAIN
from custom_components.db_info.Stop import format_time

COORDINATOR = "custom_components.db_info.coordinator"


def _journey(name, dep=10, arr=40, **changes):
    """Journey departing/arriving that many minutes from now."""
    now = dt_util.utcnow()
    return {
        "Name": name,
        "Departure": "A",
        "Arrival": "B",
        "Departure Time": format_time(now + timedelta(minutes=dep)),
        "Departure Time Real": None,
        "Arrival Time": format_time(now + timedelta(minutes=arr)),
        "Arrival Time Real": None,
        "Details": "[]",
        "Source": "app.services-bahn.de",
        "Refresh Token": f"token {name}",
        **changes,
    }


class _Setup:
    """A loaded entry with two connections and faked sources."""

    def __init__(self, hass, search, refresh):
        self.hass = hass
        self.search = search
        self.refresh = refresh
        self.entry = MockConfigEntry(
            domain=DOMAIN,
            title="Home -> Work",
            data={CONF_START: "zone.home", CONF_DESTINATION: "zone.work"},
        )

    def entity_id(self, suffix):
        return er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"db_info_{self.entry.entry_id}_{suffix}"
        )

    @property
    def pinned(self):
        return self.hass.states.get(self.entity_id("pinned"))

    async def call(self, service, suffix):
        await self.hass.services.async_call(
            DOMAIN, service, {"entity_id": self.entity_id(suffix)}, blocking=True
        )

    async def update(self):
        await self.entry.runtime_data.async_refresh()
        await self.hass.async_block_till_done()


@pytest.fixture
async def setup(hass):
    for zone in ("zone.home", "zone.work"):
        hass.states.async_set(zone, "0", {"latitude": 49.8, "longitude": 9.9})
    search = AsyncMock(
        return_value={"journeys": {0: _journey("RE 1"), 1: _journey("RE 2", 20, 50)}}
    )
    refresh = AsyncMock(return_value=None)
    with patch(f"{COORDINATOR}.get_trip_info", search), patch(
        f"{COORDINATOR}.refresh_journey", refresh
    ), patch(f"{COORDINATOR}.async_get_dbnav_session", MagicMock()):
        result = _Setup(hass, search, refresh)
        result.entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(result.entry.entry_id)
        await hass.async_block_till_done()
        yield result


async def test_nothing_pinned_by_default(setup):
    assert setup.pinned.state == "unknown"
    assert setup.pinned.attributes["Pinned"] is False
    assert "Departure" not in setup.pinned.attributes
    await setup.update()
    setup.refresh.assert_not_awaited()


async def test_pin_shows_connection_without_exposing_the_token(setup):
    await setup.call("pin_connection", "2")
    attributes = setup.pinned.attributes
    assert attributes["Pinned"] is True
    assert attributes["Name"] == "RE 2"
    assert "Refresh Token" not in attributes


async def test_pinned_connection_stays_and_updates_after_leaving_the_list(setup):
    await setup.call("pin_connection", "1")
    late = _journey("RE 1", -5, 25)
    late["Arrival Time Real"] = _journey("", arr=35)["Arrival Time"]
    setup.search.return_value = {"journeys": {0: _journey("RE 3")}}
    setup.refresh.return_value = late

    await setup.update()

    assert setup.refresh.await_args.args == ("app.services-bahn.de", "token RE 1")
    assert setup.pinned.attributes["Name"] == "RE 1"
    assert setup.pinned.attributes["Arrival Time Real"] == late["Arrival Time Real"]


async def test_pinned_connection_updates_while_the_search_fails(setup):
    await setup.call("pin_connection", "1")
    setup.search.side_effect = TripSourcesUnavailable("down")
    setup.refresh.return_value = _journey("RE 1", Problems="TrainProblem.DELAY")

    # twice: the coordinator only informs entities about the first failure
    await setup.update()
    setup.refresh.return_value = _journey("RE 1", Problems="TrainProblem.CANCELED")
    await setup.update()

    assert setup.pinned.attributes["Problems"] == "TrainProblem.CANCELED"
    assert setup.hass.states.get(setup.entity_id("1")).state == "unavailable"

    await setup.call("unpin_connection", "pinned")
    assert setup.pinned.attributes["Pinned"] is False


async def test_without_refresh_the_search_results_are_used(setup):
    """E.g. EFA, which can't refresh single connections."""
    await setup.call("pin_connection", "1")
    journey = dict(setup.entry.runtime_data.pinned, Problems="TrainProblem.DELAY")
    setup.search.return_value = {"journeys": {0: _journey("RE 3"), 1: journey}}
    await setup.update()
    assert setup.pinned.attributes["Problems"] == "TrainProblem.DELAY"

    # No longer listed either: keep the last known data
    setup.search.return_value = {"journeys": {}}
    await setup.update()
    assert setup.pinned.attributes["Name"] == "RE 1"


async def test_released_after_the_actual_arrival(setup):
    await setup.call("pin_connection", "1")
    delayed = _journey("RE 1", -60, -20)
    delayed["Arrival Time Real"] = _journey("", arr=3)["Arrival Time"]
    setup.refresh.return_value = delayed
    await setup.update()
    assert setup.pinned.attributes["Pinned"] is True

    setup.refresh.return_value = _journey("RE 1", -60, -20)
    await setup.update()
    assert setup.pinned.attributes["Pinned"] is False


async def test_unpinning_during_an_update_wins(setup):
    await setup.call("pin_connection", "1")

    async def unpin_meanwhile(*args, **kwargs):
        await setup.call("unpin_connection", "pinned")
        return _journey("RE 1", Problems="TrainProblem.DELAY")

    setup.refresh.side_effect = unpin_meanwhile
    await setup.update()
    assert setup.pinned.attributes["Pinned"] is False


async def test_pin_survives_reload_and_is_removed_with_the_entry(setup, hass_storage):
    await setup.call("pin_connection", "1")
    await setup.hass.config_entries.async_reload(setup.entry.entry_id)
    await setup.hass.async_block_till_done()
    assert setup.pinned.attributes["Name"] == "RE 1"

    key = f"{DOMAIN}.pinned.{setup.entry.entry_id}"
    assert key in hass_storage
    await setup.hass.config_entries.async_remove(setup.entry.entry_id)
    assert key not in hass_storage


async def test_pinning_an_empty_sensor_is_refused(setup):
    with pytest.raises(ServiceValidationError):
        await setup.call("pin_connection", "5")


def _response(json_data, status=200):
    return MagicMock(status_code=status, text="", json=lambda: json_data)


async def test_refresh_journey_queries_db_navigator_with_the_token():
    session = MagicMock()
    session.post = AsyncMock(return_value=_response({
        "kontext": "changed",
        "verbindungsAbschnitte": [{
            "mitteltext": "RE 1",
            "halte": [
                {"ort": {"name": "A"}, "abgangsDatum": "2026-07-28T10:00:00+02:00"},
                {"ort": {"name": "B"}, "ankunftsDatum": "2026-07-28T11:00:00+02:00"},
            ],
        }],
    }))
    journey = await bahn_api.refresh_journey(
        "app.services-bahn.de", "abc", http_session=MagicMock(), dbnav_session=session
    )
    assert session.post.await_args.args == (bahn_api.DBNAV_REFRESH_URL,)
    assert session.post.await_args.kwargs["json"] == {"reconCtx": "abc"}
    assert journey["Name"] == "RE 1"
    assert journey["Source"] == "app.services-bahn.de"
    assert journey["Refresh Token"] == "abc"


@pytest.mark.parametrize("response", [
    _response({}, status=500),
    _response({"verbindungsAbschnitte": []}),
    _response({"verbindungsAbschnitte": [{"halte": "broken"}]}),
    _response(["unexpected"]),
])
async def test_refresh_journey_returns_none_for_unusable_answers(response):
    session = MagicMock(post=AsyncMock(return_value=response))
    assert await bahn_api.refresh_journey(
        "app.services-bahn.de", "abc", http_session=MagicMock(), dbnav_session=session
    ) is None


@pytest.mark.parametrize("source, token", [("efa.de", "x"), ("app.services-bahn.de", None)])
async def test_refresh_journey_without_support_sends_no_request(source, token):
    session = MagicMock(post=AsyncMock(), get=MagicMock())
    assert await bahn_api.refresh_journey(
        source, token, http_session=session, dbnav_session=session
    ) is None
    session.post.assert_not_awaited()
    session.get.assert_not_called()
