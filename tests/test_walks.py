"""Walks to the first and from the last stop (door-to-door times)."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.db_info import bahn_api
from custom_components.db_info.Journey import parse_trip

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.fixture(autouse=True)
def ha_time_zone():
    previous = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(BERLIN)
    yield
    dt_util.set_default_time_zone(previous)


def _walk(start, end, seconds, meters, real=False):
    section = {
        "typ": "FUSSWEG",
        "halte": [],
        "abschnittsDauer": seconds,
        "abgangsOrt": {"name": "Start"},
        "abgangsDatum": start,
        "ankunftsDatum": end,
    }
    if meters is not None:
        section["distanz"] = meters
    if real:
        section["ezAbgangsDatum"] = start
        section["ezAnkunftsDatum"] = end
    return section


def _vehicle(dep, arr, dep_real=None):
    first = {"ort": {"name": "Hauptstraße"}, "abgangsDatum": dep}
    if dep_real:
        first["ezAbgangsDatum"] = dep_real
    return {
        "typ": "FAHRZEUG",
        "langtext": "Bus 12",
        "richtung": "Hbf",
        "halte": [first, {"ort": {"name": "Hbf"}, "ankunftsDatum": arr}],
    }


def _dbnav(*sections):
    """DB Navigator v9 connection, shaped like a real response."""
    return {"verbindungsAbschnitte": list(sections)}


def test_dbnav_walks_become_attributes():
    journey = parse_trip(_dbnav(
        _walk("2026-12-13T14:53:00+01:00", "2026-12-13T15:03:00+01:00", 600, 669),
        _vehicle("2026-12-13T15:03:00+01:00", "2026-12-13T15:15:00+01:00"),
        _walk("2026-12-13T15:15:00+01:00", "2026-12-13T15:20:00+01:00", 300, 173, True),
    ))
    attrs = journey.to_json()

    # The connection itself is unchanged
    assert [t.name for t in journey.trains] == ["Bus 12"]
    assert attrs["Departure Time"] == "2026-12-13T15:03:00+0100"
    assert attrs["Duration"] == "12min"

    assert attrs["Walk Before"] == 10
    assert attrs["Walk Before Distance"] == 669
    assert attrs["Walk After"] == 5
    assert attrs["Walk After Distance"] == 173
    assert attrs["Leave At"] == "2026-12-13T14:53:00+0100"
    assert attrs["Arrive At Destination"] == "2026-12-13T15:20:00+0100"
    assert attrs["Duration Door To Door"] == "27min"


def test_leave_time_follows_real_time_departure():
    journey = parse_trip(_dbnav(
        _walk("2026-12-13T14:53:00+01:00", "2026-12-13T15:03:00+01:00", 600, 669),
        _vehicle(
            "2026-12-13T15:03:00+01:00",
            "2026-12-13T15:15:00+01:00",
            dep_real="2026-12-13T15:07:00+01:00",
        ),
    ))
    assert journey.to_json()["Leave At"] == "2026-12-13T14:57:00+0100"


def test_delay_is_not_counted_twice():
    """DB shifts the real-time times of the walks with the train. Seen in
    a test instance: a train 30 min late made the trip 30 min longer."""
    walk_before = _walk("2026-12-13T14:50:00+01:00", "2026-12-13T14:54:00+01:00", 240, 153)
    walk_before["ezAbgangsDatum"] = "2026-12-13T15:20:00+01:00"
    walk_before["ezAnkunftsDatum"] = "2026-12-13T15:24:00+01:00"
    train = _vehicle(
        "2026-12-13T14:54:00+01:00",
        "2026-12-13T15:59:00+01:00",
        dep_real="2026-12-13T15:24:00+01:00",
    )
    train["halte"][1]["ezAnkunftsDatum"] = "2026-12-13T16:29:00+01:00"
    walk_after = _walk("2026-12-13T15:59:00+01:00", "2026-12-13T16:02:00+01:00", 180, 68)
    walk_after["ezAbgangsDatum"] = "2026-12-13T16:29:00+01:00"
    walk_after["ezAnkunftsDatum"] = "2026-12-13T16:32:00+01:00"

    attrs = parse_trip(_dbnav(walk_before, train, walk_after)).to_json()
    assert attrs["Leave At"] == "2026-12-13T15:20:00+0100"
    assert attrs["Arrive At Destination"] == "2026-12-13T16:32:00+0100"
    assert attrs["Duration Door To Door"] == "1h 12min"


def test_planned_wait_at_the_stop_is_kept():
    """A walk of 5 min that ends 3 min before the bus: leave 8 min early."""
    journey = parse_trip(_dbnav(
        _walk("2026-12-13T14:55:00+01:00", "2026-12-13T15:00:00+01:00", 300, None),
        _vehicle("2026-12-13T15:03:00+01:00", "2026-12-13T15:15:00+01:00"),
    ))
    attrs = journey.to_json()
    assert attrs["Walk Before"] == 5
    assert attrs["Walk Before Distance"] is None
    assert attrs["Leave At"] == "2026-12-13T14:55:00+0100"


def test_without_walks_door_to_door_equals_the_connection():
    attrs = parse_trip(_dbnav(
        _vehicle("2026-12-13T15:03:00+01:00", "2026-12-13T15:15:00+01:00"),
    )).to_json()
    assert attrs["Walk Before"] == 0
    assert attrs["Walk After"] == 0
    assert attrs["Walk Before Distance"] == 0
    assert attrs["Leave At"] == attrs["Departure Time"]
    assert attrs["Arrive At Destination"] == attrs["Arrival Time"]
    assert attrs["Duration Door To Door"] == attrs["Duration"]


def test_walk_only_journey_is_left_alone():
    journey = parse_trip(_dbnav(
        _walk("2026-12-13T14:53:00+01:00", "2026-12-13T15:03:00+01:00", 600, 669),
    ))
    assert journey.walk_before is None
    assert journey.trains[0].name == "Fußweg"


def test_motis_walks_become_attributes():
    itinerary = {
        "legs": [
            {"mode": "WALK", "duration": 420, "distance": 512.4,
             "startTime": "2026-12-13T13:56:00Z", "endTime": "2026-12-13T14:03:00Z",
             "from": {"name": "START"}, "to": {"name": "Hauptstraße"}},
            {"mode": "BUS", "displayName": "12",
             "from": {"name": "Hauptstraße",
                      "scheduledDeparture": "2026-12-13T14:03:00Z"},
             "to": {"name": "Hbf", "scheduledArrival": "2026-12-13T14:15:00Z"}},
            {"mode": "WALK", "duration": 120,
             "startTime": "2026-12-13T14:15:00Z", "endTime": "2026-12-13T14:17:00Z",
             "from": {"name": "Hbf"}, "to": {"name": "END"}},
        ],
    }
    journey = bahn_api._parse_motis_itineraries([itinerary])[0][0]
    attrs = journey.to_json()
    assert [t.name for t in journey.trains] == ["12"]
    assert attrs["Walk Before"] == 7
    assert attrs["Walk Before Distance"] == 512
    assert attrs["Walk After"] == 2
    assert attrs["Walk After Distance"] is None
    assert attrs["Leave At"] == "2026-12-13T14:56:00+0100"
    assert attrs["Duration Door To Door"] == "21min"


def test_efa_walks_become_attributes():
    data = {"journeys": [{"legs": [
        {"transportation": {"product": {"class": 100, "name": "footpath"}},
         "duration": 240,
         "origin": {"name": "Start", "departureTimePlanned": "2026-12-13T14:59:00+01:00"},
         "destination": {"name": "Hauptstraße",
                         "arrivalTimePlanned": "2026-12-13T15:03:00+01:00"}},
        {"transportation": {"name": "Bus 12", "product": {"class": 5, "name": "Bus"},
                            "destination": {"name": "Hbf"}},
         "origin": {"name": "Hauptstraße",
                    "departureTimePlanned": "2026-12-13T15:03:00+01:00"},
         "destination": {"name": "Hbf", "arrivalTimePlanned": "2026-12-13T15:15:00+01:00"}},
    ]}]}
    journey = bahn_api._parse_efa_response(data)[0]
    attrs = journey.to_json()
    assert attrs["Walk Before"] == 4
    assert attrs["Walk After"] == 0
    assert attrs["Leave At"] == "2026-12-13T14:59:00+0100"
    assert attrs["Duration Door To Door"] == "16min"
