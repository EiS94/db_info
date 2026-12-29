"""Maximum walk to the first stop: filter, loading more, configuration."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries, data_entry_flow
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.db_info import bahn_api
from custom_components.db_info.const import (
    CONF_CONNECTION_TYPE,
    CONF_DESTINATION,
    CONF_MAX_WALK,
    CONF_START,
    CONF_TRANSPORT_TYPES,
    CONF_UPDATE_INTERVAL,
    CONNECTION_ALL,
    CONNECTION_CUSTOM,
    DOMAIN,
)
from custom_components.db_info.coordinator import DBInfoUpdateCoordinator
from custom_components.db_info.Journey import Journey, Walk
from custom_components.db_info.Stop import Stop
from custom_components.db_info.Train import Train

T = datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc)


def _connection(minute, walk, trains=1):
    """DB Navigator connection leaving at 14:<minute> after a walk."""
    def time(m):
        return (T + timedelta(minutes=m)).isoformat()

    sections = []
    if walk:
        sections.append({
            "typ": "FUSSWEG",
            "halte": [],
            "abschnittsDauer": walk * 60,
            "abgangsDatum": time(minute - walk),
            "ankunftsDatum": time(minute),
        })
    for i in range(trains):
        sections.append({
            "typ": "FAHRZEUG",
            "langtext": f"Bus {i}",
            "halte": [
                {"ort": {"name": "A"}, "abgangsDatum": time(minute + 10 * i)},
                {"ort": {"name": "B"}, "ankunftsDatum": time(minute + 10 * i + 5)},
            ],
        })
    return {"kontext": f"{minute}/{walk}", "verbindungsAbschnitte": sections}


def _page(*connections):
    return {
        "verbindungen": list(connections),
        "frueherContext": "EARLIER",
        "spaeterContext": "LATER",
    }


FIRST = _page(*(_connection(m, w) for m, w in
                ((0, 1), (1, 9), (2, 3), (3, 4), (4, 9))))


async def _search(pages, **kwargs):
    """Run a search answered by the DB; returns (walks/tokens, requests)."""
    post = AsyncMock(side_effect=pages)
    fallback = AsyncMock(return_value=None)
    with patch.object(bahn_api, "_dbnav_post", post), \
            patch.object(bahn_api, "_fetch_from_api", fallback), \
            patch.object(bahn_api, "_fetch_from_motis", fallback):
        result = await bahn_api.get_trip_info(
            (49.79, 9.95), (49.80, 9.96), custom_datetime=T,
            http_session=MagicMock(), dbnav_session=MagicMock(), **kwargs,
        )
    fallback.assert_not_called()
    assert list(result["journeys"]) == list(range(len(result["journeys"])))
    tokens = [j["Refresh Token"] for j in result["journeys"].values()]
    return tokens, [call.args[2]["reiseHin"]["wunsch"] for call in post.await_args_list]


async def test_no_limit_changes_nothing():
    tokens, requests = await _search([FIRST])
    assert tokens == ["0/1", "1/9", "2/3", "3/4", "4/9"]
    assert len(requests) == 1


async def test_nothing_filtered_loads_no_more():
    tokens, requests = await _search([FIRST], max_walk=9)
    assert len(tokens) == 5
    assert len(requests) == 1


async def test_later_connections_fill_up_the_list():
    """The limit is inclusive, duplicates are dropped, 5 connections stay."""
    more = _page(*(_connection(m, w) for m, w in
                   ((3, 4), (5, 9), (6, 0), (7, 4), (8, 1))))
    tokens, requests = await _search([FIRST, more], max_walk=4)
    assert tokens == ["0/1", "2/3", "3/4", "6/0", "7/4"]

    first, second = requests
    assert "context" not in first
    assert second == {**first, "context": "LATER"}


async def test_arrival_search_loads_earlier_connections():
    """Later ones would arrive too late; the latest matching ones are kept."""
    more = _page(*(_connection(m, 1) for m in (-5, -4, -3, -2, -1)))
    tokens, requests = await _search([FIRST, more], max_walk=4, is_arrival=True)
    assert tokens == ["-2/1", "-1/1", "0/1", "2/3", "3/4"]
    assert requests[1]["context"] == "EARLIER"


@pytest.mark.parametrize("more", [None, {}, {"verbindungen": []}])
async def test_failed_second_request_keeps_the_first_result(more):
    tokens, _ = await _search([FIRST, more], max_walk=4)
    assert tokens == ["0/1", "2/3", "3/4"]


async def test_missing_context_keeps_the_first_result():
    page = {"verbindungen": FIRST["verbindungen"]}
    tokens, requests = await _search([page], max_walk=4)
    assert tokens == ["0/1", "2/3", "3/4"]
    assert len(requests) == 1


async def test_no_match_is_empty_without_asking_other_sources():
    """At most one more page is loaded (_search checks the fallbacks)."""
    far = _page(_connection(9, 9))
    tokens, requests = await _search([far, _page(_connection(10, 9))], max_walk=4)
    assert tokens == []
    assert len(requests) == 2


async def test_works_together_with_max_transfers():
    page = _page(_connection(0, 1), _connection(1, 1, trains=3), _connection(2, 9))
    more = _page(_connection(3, 1, trains=3), _connection(4, 1))
    tokens, _ = await _search([page, more], max_walk=4, max_transfers=0)
    assert tokens == ["0/1", "4/1"]


def _journey(name, walk):
    stops = [
        Stop("A", None, None, T, T, None, []),
        Stop("B", T + timedelta(minutes=5), None, None, None, None, []),
    ]
    return Journey([Train(name, None, stops, [])], walk_before=walk)


def test_unknown_walking_time_is_kept():
    journeys = [_journey("Bus", Walk())]
    assert bahn_api._filter_walk(journeys, 1) == journeys


@pytest.mark.parametrize(
    ("max_walk", "seconds"), [(None, None), (4, "240"), (30, "900")]
)
async def test_fallback_sources_are_filtered(max_walk, seconds):
    """A source left without connections must not win over the other one."""
    far = {"name": "efa", "journeys": [_journey("far", Walk(duration=timedelta(minutes=40)))]}
    near = {"name": "motis", "journeys": [_journey("near", None)]}
    # Without a limit the source with the shorter first connection wins, and
    # both are equally good here
    motis = AsyncMock(return_value=near)
    with patch.object(bahn_api, "_dbnav_post", AsyncMock(return_value=None)), \
            patch.object(bahn_api, "_fetch_from_api", AsyncMock(return_value=far)), \
            patch.object(bahn_api, "_fetch_from_motis", motis):
        result = await bahn_api.get_trip_info(
            (49.79, 9.95), (49.80, 9.96), max_walk=max_walk,
            http_session=MagicMock(), dbnav_session=MagicMock(),
        )
    assert result["journeys"][0]["Source"] == ("efa" if max_walk is None else "motis")
    assert motis.await_args.args[1].get("maxPreTransitTime") == seconds


async def test_all_fallback_connections_too_far_is_not_an_outage():
    far = {"name": "x", "journeys": [_journey("far", Walk(duration=timedelta(minutes=9)))]}
    with patch.object(bahn_api, "_dbnav_post", AsyncMock(return_value=None)), \
            patch.object(bahn_api, "_fetch_from_api", AsyncMock(return_value=far)), \
            patch.object(bahn_api, "_fetch_from_motis", AsyncMock(return_value=None)):
        assert await bahn_api.get_trip_info(
            (49.79, 9.95), (49.80, 9.96), max_walk=4,
            http_session=MagicMock(), dbnav_session=MagicMock(),
        ) == {"journeys": {}}


# --- Configuration ----------------------------------------------------------

def _zones(hass):
    for name in ("home", "work"):
        hass.states.async_set(f"zone.{name}", "0", {"latitude": 49.79, "longitude": 9.95})


def _entry(hass, options):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_START: "zone.home",
            CONF_DESTINATION: "zone.work",
            CONF_CONNECTION_TYPE: CONNECTION_ALL,
        },
        options=options,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize("connection_type", [CONNECTION_ALL, CONNECTION_CUSTOM])
@pytest.mark.parametrize(("submitted", "expected"), [({}, None), ({CONF_MAX_WALK: 0}, None), ({CONF_MAX_WALK: 7.0}, 7)])
async def test_user_flow_stores_max_walk(hass, connection_type, submitted, expected):
    _zones(hass)
    trips = AsyncMock(return_value={"journeys": {0: {"Name": "RE 1"}}})
    with patch("custom_components.db_info.config_flow.get_trip_info", new=trips), \
            patch("custom_components.db_info.coordinator.get_trip_info", new=trips):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {
            CONF_START: "zone.home",
            CONF_DESTINATION: "zone.work",
            CONF_CONNECTION_TYPE: connection_type,
            **submitted,
        })
        if connection_type == CONNECTION_CUSTOM:
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_TRANSPORT_TYPES: ["BUS"]}
            )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_MAX_WALK] == expected


@pytest.mark.parametrize(
    ("current", "submitted", "expected"),
    [(None, {CONF_MAX_WALK: 7.0}, 7), (5, {CONF_MAX_WALK: 0}, None),
     (5, {}, None), (None, {}, None)],
)
async def test_options_flow_max_walk(hass, current, submitted, expected):
    entry = _entry(hass, {CONF_MAX_WALK: current})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    field = next(k for k in result["data_schema"].schema if k == CONF_MAX_WALK)
    assert field.description["suggested_value"] == (current or 0)

    # A cleared field is not submitted at all and means unlimited
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        CONF_CONNECTION_TYPE: CONNECTION_ALL, CONF_UPDATE_INTERVAL: 10, **submitted,
    })
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MAX_WALK] == expected
    assert not isinstance(result["data"][CONF_MAX_WALK], float)


@pytest.mark.parametrize(("options", "expected"), [({}, None), ({CONF_MAX_WALK: 5}, 5)])
async def test_coordinator_passes_max_walk(hass, options, expected):
    """Entries created before the option existed have no limit."""
    _zones(hass)
    coordinator = DBInfoUpdateCoordinator(hass, _entry(hass, options))
    trips = AsyncMock(return_value={"journeys": {}})
    with patch("custom_components.db_info.coordinator.get_trip_info", new=trips):
        await coordinator._async_update_data()
    assert trips.await_args.kwargs["max_walk"] == expected
