"""Tests for keeping delayed connections the search no longer returns."""
import pytest
from homeassistant.util import dt as dt_util

from .test_pinned import _journey, setup  # noqa: F401  (fixture)


def _delayed(name, dep, delay, arr=60):
    """Journey planned to leave in dep minutes, delay minutes late."""
    return _journey(
        name, dep, arr, **{"Departure Time Real": _journey("", dep + delay)["Departure Time"]}
    )


def _names(setup):
    names = []
    for index in range(1, 6):
        state = setup.hass.states.get(setup.entity_id(str(index)))
        names.append(state.attributes.get("Name"))
    return names


async def _search_returns(setup, *journeys):
    setup.search.return_value = {"journeys": dict(enumerate(journeys))}
    await setup.update()


async def test_delayed_connection_stays_until_its_actual_departure(setup):
    await _search_returns(setup, _delayed("ICE 1", 5, 30), _journey("RE 2", 20))

    # Planned departure has passed: the search no longer returns it
    setup.refresh.return_value = _delayed("ICE 1", -2, 30)
    await _search_returns(setup, _journey("RE 2", 20), _journey("RE 3", 40))

    assert _names(setup)[:3] == ["ICE 1", "RE 2", "RE 3"]
    assert setup.refresh.await_args.args == ("app.services-bahn.de", "token ICE 1")
    state = setup.hass.states.get(setup.entity_id("1"))
    assert state.attributes["Departure Time Real"] == _journey("", 28)["Departure Time"]

    # Kept at the next update too, with the latest data
    setup.refresh.return_value = _delayed("ICE 1", -2, 35)
    await _search_returns(setup, _journey("RE 2", 20), _journey("RE 3", 40))
    assert _names(setup)[0] == "ICE 1"

    # Gone once it has actually departed
    setup.refresh.return_value = _delayed("ICE 1", -40, 30)
    await _search_returns(setup, _journey("RE 2", 20), _journey("RE 3", 40))
    assert _names(setup)[:2] == ["RE 2", "RE 3"]


async def test_connection_that_left_on_time_is_not_kept(setup):
    await _search_returns(setup, _journey("RE 1", 1), _journey("RE 2", 20))
    setup.refresh.reset_mock()
    # Left on time: its planned departure was also the actual one
    setup.entry.runtime_data.data["journeys"][0] = _journey("RE 1", -1)
    await _search_returns(setup, _journey("RE 2", 20))
    assert _names(setup)[0] == "RE 2"
    setup.refresh.assert_not_awaited()


async def test_not_kept_if_it_cannot_be_fetched(setup):
    """E.g. EFA, or a failed request."""
    await _search_returns(setup, _delayed("ICE 1", 5, 30), _journey("RE 2", 20))
    setup.refresh.return_value = None
    await _search_returns(setup, _journey("RE 2", 20))
    assert _names(setup)[0] == "RE 2"


async def test_later_connections_are_not_kept(setup):
    """A connection after the first result was dropped for another reason."""
    await _search_returns(setup, _journey("RE 1", 10), _delayed("ICE 2", 20, 30))
    setup.refresh.reset_mock()
    setup.refresh.return_value = _delayed("ICE 2", 20, 30)
    await _search_returns(setup, _journey("RE 1", 10))
    assert _names(setup)[:2] == ["RE 1", None]
    setup.refresh.assert_not_awaited()


async def test_not_kept_with_a_custom_time(setup):
    await _search_returns(setup, _delayed("ICE 1", 5, 30), _journey("RE 2", 20))
    setup.refresh.reset_mock()
    setup.entry.runtime_data.use_custom_time = True
    setup.entry.runtime_data.custom_time = dt_util.utcnow()
    setup.refresh.return_value = _delayed("ICE 1", -2, 30)
    await _search_returns(setup, _journey("RE 2", 20))
    assert _names(setup)[0] == "RE 2"

    # Nor right after switching back: the shown list was for another time
    setup.entry.runtime_data.use_custom_time = False
    await _search_returns(setup, _journey("RE 2", 20))
    assert _names(setup)[0] == "RE 2"
    setup.refresh.assert_not_awaited()


async def test_kept_connections_count_towards_the_sensors(setup):
    shown = [_delayed("ICE 1", 2, 30)] + [_journey(f"RE {i}", 10 * i) for i in range(2, 7)]
    await _search_returns(setup, *shown)
    setup.refresh.return_value = _delayed("ICE 1", -1, 30)
    await _search_returns(setup, *shown[1:])
    assert _names(setup) == ["ICE 1", "RE 2", "RE 3", "RE 4", "RE 5"]


def _move(setup, zone, meters):
    latitude = 49.8 + meters / 111_000
    setup.hass.states.async_set(zone, "0", {"latitude": latitude, "longitude": 9.9})


@pytest.mark.parametrize(
    ("zone", "stop"), [("zone.home", "Departure"), ("zone.work", "Arrival")]
)
async def test_connections_of_the_old_location_are_not_kept(setup, zone, stop):
    """E.g. a person as start: the earlier connections leave from elsewhere."""
    await _search_returns(setup, _journey("Bus 1", 5), _journey("Bus 2", 8))
    setup.refresh.return_value = _journey("Bus 1", 5)
    _move(setup, zone, 5000)
    await _search_returns(setup, _journey("RE 2", 20, **{stop: "Elsewhere"}))
    assert _names(setup)[:2] == ["RE 2", None]
    setup.refresh.assert_not_awaited()


async def test_delayed_connection_from_the_same_stop_is_kept_after_moving(setup):
    """E.g. a person on the way to the station."""
    await _search_returns(setup, _delayed("ICE 1", 5, 30), _journey("RE 2", 20))
    setup.refresh.return_value = _delayed("ICE 1", -2, 30)
    _move(setup, "zone.home", 5000)
    await _search_returns(setup, _journey("RE 2", 20))
    assert _names(setup)[:2] == ["ICE 1", "RE 2"]


async def test_moving_in_small_steps_adds_up(setup):
    old = _delayed("ICE 1", 5, 30)
    new = _journey("RE 2", 20, Departure="Elsewhere")
    await _search_returns(setup, old, new)
    setup.refresh.return_value = old
    names = []
    for meters in (200, 400, 600):
        _move(setup, "zone.home", meters)
        await _search_returns(setup, new)
        names.append(_names(setup)[0])
    assert names == ["ICE 1", "ICE 1", "RE 2"]
