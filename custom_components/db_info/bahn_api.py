from datetime import datetime, timedelta, timezone
import asyncio
import logging
import uuid

import aiohttp
import curl_cffi

from .Journey import Journey, parse_trip, split_walks, walk_from_seconds
from .Train import Train
from .Stop import Stop, ensure_aware
from .const import (
    API_TIME_ZONE,
    CONNECTION_REGIONAL,
    CONNECTION_LONG_DISTANCE,
    CONNECTION_CUSTOM,
    DEFAULT_MAX_CONNECTIONS,
)

_LOGGER = logging.getLogger(__name__)


class TripSourcesUnavailable(Exception):
    """None of the trip-planning sources could be queried.

    Distinct from "the sources answered, but know no connection", which
    get_trip_info reports as an empty result.
    """

EFA_APIS = [
    {"name": "efa.de", "url": "https://www.efa.de/hit-efa/XML_TRIP_REQUEST2", "bounds": None},
    {
        "name": "vrr.de",
        "url": "https://www.vrr.de/vrr-efa/XML_TRIP_REQUEST2",
        # vrr.de appears to hang until timeout (instead of returning a fast
        # error) for trips outside its home region, so it is only queried
        # when origin AND destination roughly fall within North
        # Rhine-Westphalia. Approximate bounding box, not the exact border.
        "bounds": {"lat_min": 50.3, "lat_max": 52.6, "lon_min": 5.7, "lon_max": 9.5},
    },
]


def _in_bounds(coordinates, bounds):
    """Check whether (lat, lon) coordinates fall within a bounding box.

    bounds=None means "no restriction" (always in bounds).
    """
    if bounds is None:
        return True
    lat, lon = coordinates[0], coordinates[1]
    return (
        bounds["lat_min"] <= lat <= bounds["lat_max"]
        and bounds["lon_min"] <= lon <= bounds["lon_max"]
    )

# Timeout for a single EFA endpoint. Requests run concurrently, so this is
# the worst-case additional wait time, not a sum across all endpoints.
_EFA_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)

DBNAV_NAME = "app.services-bahn.de"
DBNAV_API_URL = "https://app.services-bahn.de/mob/angebote/fahrplan"
DBNAV_REFRESH_URL = "https://app.services-bahn.de/mob/trip/recon"
_DBNAV_CONTENT_TYPE = "application/x.db.vendo.mob.verbindungssuche.v9+json"
_DBNAV_REQUEST_TIMEOUT = 10  # seconds

_DBNAV_IMPERSONATE = "chrome131"


def _dbnav_headers():
    return {
        "User-Agent": "DBNavigator/Android/25.18.2",
        "X-App-Version": "25.18.2",
        "X-Device-Os-Name": "Android",
        "X-Device-Os-Version": "32",
        "X-Device-Model": "Google Pixel 3a",
        # German first: the realtime notes end up in the sensor attributes
        # and are shown as they are by the (German) db-info-card.
        "Accept-Language": "de,en",
        "Connection": "Keep-Alive",
        "Accept-Encoding": "gzip",
        "X-INSTANA-ANDROID": str(uuid.uuid4()),
        "X-Correlation-ID": f"{uuid.uuid4()}_{uuid.uuid4()}",
        "Accept": _DBNAV_CONTENT_TYPE,
        "Content-Type": _DBNAV_CONTENT_TYPE,
    }


def _format_dbnav_location_lid(coordinates, label="Standort"):
    lat, lon = coordinates[0], coordinates[1]
    x = round(float(lon) * 1_000_000)
    y = round(float(lat) * 1_000_000)
    return f"A=2@O={label}@X={x}@Y={y}@"


_TYPE_TO_DBNAV_VERKEHRSMITTEL = {
    "SBAHN": "SBAHNEN",
    "UBAHN": "UBAHN",
    "TRAM": "STRASSENBAHN",
    "BUS": "BUSSE",
    "SCHIFF": "SCHIFFE",
    "AST/RUFBUS": "ANRUFPFLICHTIGEVERKEHRE",
    "ICE": "HOCHGESCHWINDIGKEITSZUEGE",
    "IC/EC": "INTERCITYUNDEUROCITYZUEGE",
    "NAHVERKEHR": "NAHVERKEHRSONSTIGEZUEGE",
}

_DBNAV_VERKEHRSMITTEL_LONG_DISTANCE = [
    "HOCHGESCHWINDIGKEITSZUEGE", "INTERCITYUNDEUROCITYZUEGE", "INTERREGIOUNDSCHNELLZUEGE",
]
_DBNAV_VERKEHRSMITTEL_REGIONAL = [
    "NAHVERKEHRSONSTIGEZUEGE", "SBAHNEN", "BUSSE", "SCHIFFE", "UBAHN",
    "STRASSENBAHN", "ANRUFPFLICHTIGEVERKEHRE",
]
_DBNAV_VERKEHRSMITTEL_ALL = _DBNAV_VERKEHRSMITTEL_LONG_DISTANCE + _DBNAV_VERKEHRSMITTEL_REGIONAL


def _build_dbnav_verkehrsmittel(connection_type, custom_types=None):
    if connection_type == CONNECTION_CUSTOM and custom_types:
        result = []
        for t in custom_types:
            value = _TYPE_TO_DBNAV_VERKEHRSMITTEL.get(t)
            if value and value not in result:
                result.append(value)
        if result:
            return result
        # No usable mapping -> fall back to "all"

    if connection_type == CONNECTION_LONG_DISTANCE:
        return _DBNAV_VERKEHRSMITTEL_LONG_DISTANCE
    if connection_type == CONNECTION_REGIONAL:
        return _DBNAV_VERKEHRSMITTEL_REGIONAL
    return _DBNAV_VERKEHRSMITTEL_ALL


# Some EFA instances (e.g. bahnland-bayern.de) reject requests that carry
# aiohttp's default "Python/3.x aiohttp/3.x" User-Agent as bot traffic and
# answer with HTTP 403. A browser-like User-Agent avoids that.
_REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

# EFA MOT (Means of Transport) class mapping
# class  1 = S-Bahn
# class  2 = U-Bahn
# class  3 = Tram
# class  4 = Tram
# class  5 = Stadtbus
# class  6 = Regionalbus
# class  7 = Expressbus
# class  8 = Sonstige
# class  9 = Schiff
# class 10 = AST/Rufbus
# class 11 = Sonstige
# class 13 = Nahverkehr
# class 14 = IC/EC
# class 15 = IC/EC
# class 16 = ICE
# class 17 = Sonstige
# class 20 = AST/Rufbus

# inclMOT_N parameters use the index N, not the class value.
_MOT_LONG_DISTANCE = {
    "inclMOT_14": "true",  # IC/EC,
    "inclMOT_15": "true",  # IC/EC,
    "inclMOT_16": "true"   # ICE
}

_MOT_REGIONAL = {
    "inclMOT_1": "true",  # S-Bahn
    "inclMOT_2": "true",  # U-Bahn
    "inclMOT_3": "true",  # Tram
    "inclMOT_4": "true",  # Tram
    "inclMOT_5": "true",  # Stadtbus
    "inclMOT_6": "true",  # Regionalbus
    "inclMOT_7": "true",  # Expressbus
    "inclMOT_8": "true",  # Sonstige
    "inclMOT_9": "true",  # Schiff
    "inclMOT_10": "true",  # AST/Rufbus
    "inclMOT_11": "true",  # Sonstige
    "inclMOT_13": "true",  # Nahverkehr
    "inclMOT_17": "true",  # Sonstige
    "inclMOT_20": "true"  # AST/Rufbus
}

# Internal transport type → inclMOT_N keys. Each key must be its own query
# parameter: a combined key like "inclMOT_3&inclMOT_4" gets URL-encoded to
# "inclMOT_3%26inclMOT_4" and is silently ignored by EFA.
_TYPE_TO_MOT = {
    "SBAHN": ["inclMOT_1"],
    "UBAHN": ["inclMOT_2"],
    "TRAM": ["inclMOT_3", "inclMOT_4"],
    "BUS": ["inclMOT_5", "inclMOT_6", "inclMOT_7"],
    "SCHIFF": ["inclMOT_9"],
    "AST/RUFBUS": ["inclMOT_10", "inclMOT_20"],
    "ICE": ["inclMOT_16"],
    "IC/EC": ["inclMOT_14", "inclMOT_15"],
    "SONSTIGE": ["inclMOT_8", "inclMOT_11", "inclMOT_17"],
    "NAHVERKEHR": ["inclMOT_13"],
}


def _build_mot_params(connection_type, custom_types=None):
    """Return dict of inclMOT_N params for the given connection type."""
    if connection_type == CONNECTION_CUSTOM and custom_types:
        mot = {
            key: "true"
            for t in custom_types
            for key in _TYPE_TO_MOT.get(t, [])
        }
        if mot:
            return {"includedMeans": "checkbox", **mot}
        # No usable mapping -> fall back to "all"
    if connection_type == CONNECTION_LONG_DISTANCE:
        return {"includedMeans": "checkbox", **_MOT_LONG_DISTANCE}
    if connection_type == CONNECTION_REGIONAL:
        return {"includedMeans": "checkbox", **_MOT_REGIONAL}
    # Default: all
    return {
        "includedMeans": "checkbox",
        **{f"inclMOT_{i}": "true" for i in range(0, 21)},
    }


def _parse_efa_time(iso_str):
    if not iso_str:
        return None

    try:
        if iso_str.endswith("Z"):
            return datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc
            )

        return ensure_aware(datetime.fromisoformat(iso_str))

    except Exception:
        return None


def _parse_efa_response(data):
    """Parse EFA XML_TRIP_REQUEST2 rapidJSON response into Journey objects."""
    journeys = []

    for raw_journey in data.get("journeys", []):
        trains = []
        walks = []

        for leg in raw_journey.get("legs", []):
            transportation = leg.get("transportation", {})
            product = transportation.get("product", {})
            origin = leg.get("origin", {})
            destination = leg.get("destination", {})

            is_walk = (
                    product.get("class") == 100
                    or product.get("name") == "footpath"
                    or not transportation.get("name")
            )

            if is_walk:
                dep_time = _parse_efa_time(
                    origin.get("departureTimeEstimated")
                    or origin.get("departureTimePlanned")
                )
                arr_time = _parse_efa_time(
                    destination.get("arrivalTimeEstimated")
                    or destination.get("arrivalTimePlanned")
                )
                walk_dep = Stop(
                    origin.get("name", ""), None, None, dep_time, None, None, []
                )
                walk_arr = Stop(
                    destination.get("name", ""), arr_time, None, None, None, None, []
                )
                trains.append(Train("Fußweg", None, [walk_dep, walk_arr], []))
                # Scheduled times, like the vehicles they are compared with
                walks.append(walk_from_seconds(
                    _parse_efa_time(origin.get("departureTimePlanned")) or dep_time,
                    _parse_efa_time(destination.get("arrivalTimePlanned")) or arr_time,
                    leg.get("duration"),
                    leg.get("distance"),
                ))
                continue

            # Build train name
            disassembled = transportation.get("disassembledName") or ""
            t_name = transportation.get("name", "").strip()
            prod_name = product.get("name", "")

            if disassembled and disassembled != t_name:
                train_name = (
                    f"{prod_name} {disassembled}".strip() if prod_name else t_name
                )
            else:
                train_name = t_name

            direction = transportation.get("destination", {}).get("name")

            # Build stops from stopSequence
            stops = []
            stop_sequence = leg.get("stopSequence", [])

            # Always include origin as first stop if stopSequence is empty
            if not stop_sequence:
                stop_sequence = [origin, destination]

            for i, raw_stop in enumerate(stop_sequence):
                stop_name = raw_stop.get("name", "")
                props = raw_stop.get("properties", {})

                # Arrival times
                arr_planned = _parse_efa_time(raw_stop.get("arrivalTimePlanned"))
                arr_estimated = _parse_efa_time(raw_stop.get("arrivalTimeEstimated"))

                # Departure times
                dep_planned = _parse_efa_time(raw_stop.get("departureTimePlanned"))
                dep_estimated = _parse_efa_time(raw_stop.get("departureTimeEstimated"))

                # "platformName" is the actual platform
                platform = (
                    props.get("platformName")
                    or props.get("plannedPlatformName")
                    or props.get("platform")
                    or None
                )

                arr_real = arr_estimated
                dep_real = dep_estimated

                stops.append(
                    Stop(
                        stop_name,
                        arr_planned,
                        arr_real,
                        dep_planned,
                        dep_real,
                        platform,
                        [],
                    )
                )

            if stops:
                trains.append(Train(train_name, direction, stops, []))
                walks.append(None)

        # Keep the leading/trailing walk apart from the trains
        trains, walk_before, walk_after = split_walks(trains, walks)

        if trains:
            journeys.append(Journey(
                trains, walk_before=walk_before, walk_after=walk_after
            ))

    return journeys


MOTIS_API_URL = "https://api.transitous.org/api/v6/plan"
MOTIS_NAME = "transitous.org"
MOTIS_REFRESH_URL = "https://api.transitous.org/api/v6/refresh-itinerary"

MOTIS_USER_AGENT = (
    "db_info Home Assistant integration "
    "(https://github.com/EiS94/db_info; contact: db-info.divinity480@simplelogin.com)"
)

_TYPE_TO_MOTIS_MODE = {
    "SBAHN": "SUBURBAN",
    "UBAHN": "SUBWAY",
    "TRAM": "TRAM",
    "BUS": "BUS",
    "SCHIFF": "FERRY",
    "AST/RUFBUS": "ODM",
    "ICE": "HIGHSPEED_RAIL",
    "IC/EC": "LONG_DISTANCE",
    "NAHVERKEHR": "REGIONAL_RAIL",
}

_MOTIS_MODES_REGIONAL = [
    "REGIONAL_RAIL", "SUBURBAN", "SUBWAY", "TRAM", "BUS", "FERRY", "ODM",
]
_MOTIS_MODES_LONG_DISTANCE = ["HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL"]
_MOTIS_MODES_ALL = _MOTIS_MODES_LONG_DISTANCE + _MOTIS_MODES_REGIONAL


def _build_motis_modes(connection_type, custom_types=None):
    """Return list of MOTIS `transitModes` for the given connection type."""
    if connection_type == CONNECTION_CUSTOM and custom_types:
        result = []
        for t in custom_types:
            value = _TYPE_TO_MOTIS_MODE.get(t)
            if value and value not in result:
                result.append(value)
        if result:
            return result
        # No usable mapping (e.g. only "SONSTIGE" selected) -> fall back to "all"

    if connection_type == CONNECTION_LONG_DISTANCE:
        return _MOTIS_MODES_LONG_DISTANCE
    if connection_type == CONNECTION_REGIONAL:
        return _MOTIS_MODES_REGIONAL
    return _MOTIS_MODES_ALL


def _parse_motis_time(iso_str):
    """Parse a MOTIS RFC3339 date-time string into an aware datetime."""
    if not iso_str:
        return None
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _parse_motis_itineraries(itineraries):
    """Parse MOTIS itinerary dicts into (Journey, itinerary_id, start_time).

    Used for both the `/plan` response's `itineraries` list and the single
    `Itinerary` objects returned by `/refresh-itinerary`, so both code paths
    share the exact same leg/stop parsing.
    """
    parsed = []

    for itinerary in itineraries:
        trains = []
        walks = []

        for leg in itinerary.get("legs", []):
            mode = leg.get("mode", "WALK")
            origin = leg.get("from", {}) or {}
            destination = leg.get("to", {}) or {}

            if mode == "WALK":
                dep_time = _parse_motis_time(
                    origin.get("departure") or leg.get("startTime")
                )
                arr_time = _parse_motis_time(
                    destination.get("arrival") or leg.get("endTime")
                )
                walk_dep = Stop(
                    origin.get("name", ""), None, None, dep_time, None, None, []
                )
                walk_arr = Stop(
                    destination.get("name", ""), arr_time, None, None, None, None, []
                )
                trains.append(Train("Fußweg", None, [walk_dep, walk_arr], []))
                # Scheduled times, like the vehicles they are compared with
                walks.append(walk_from_seconds(
                    _parse_motis_time(
                        origin.get("scheduledDeparture") or leg.get("scheduledStartTime")
                    ) or dep_time,
                    _parse_motis_time(
                        destination.get("scheduledArrival") or leg.get("scheduledEndTime")
                    ) or arr_time,
                    leg.get("duration"),
                    leg.get("distance"),
                ))
                continue

            train_name = (
                leg.get("displayName")
                or " ".join(
                    part
                    for part in [leg.get("routeShortName"), leg.get("tripShortName")]
                    if part
                )
                or leg.get("routeLongName")
                or mode.replace("_", " ").title()
            )
            direction = leg.get("headsign")

            notes = []
            if leg.get("cancelled"):
                notes.append("Verbindung fällt aus")
            for alert in leg.get("alerts") or []:
                text = alert.get("headerText") or alert.get("descriptionText")
                if text:
                    notes.append(text)

            stop_sequence = (
                [origin] + list(leg.get("intermediateStops") or []) + [destination]
            )

            # MOTIS always fills "arrival"/"departure" with a value (falling
            # back to the scheduled time when no live data exists) -
            # `realTime` is the only field that says whether that value is
            # an actual live update. Without gating on it here, every
            # journey would look like it has confirmed realtime data (e.g.
            # in the "db-info-card"), even for trips many hours out.
            is_realtime = bool(leg.get("realTime"))

            stops = []
            for raw_stop in stop_sequence:
                arr_planned = _parse_motis_time(raw_stop.get("scheduledArrival"))
                arr_real = (
                    _parse_motis_time(raw_stop.get("arrival")) if is_realtime else None
                )
                dep_planned = _parse_motis_time(raw_stop.get("scheduledDeparture"))
                dep_real = (
                    _parse_motis_time(raw_stop.get("departure")) if is_realtime else None
                )
                platform = raw_stop.get("track") or raw_stop.get("scheduledTrack")

                stops.append(
                    Stop(
                        raw_stop.get("name", ""),
                        arr_planned,
                        arr_real,
                        dep_planned,
                        dep_real,
                        platform,
                        [],
                        bool(raw_stop.get("cancelled")),
                    )
                )

            if stops:
                trains.append(Train(train_name, direction, stops, notes))
                walks.append(None)

        # Keep the leading/trailing walk apart, like the other parsers
        trains, walk_before, walk_after = split_walks(trains, walks)

        if trains:
            itinerary_id = itinerary.get("id")
            journey = Journey(
                trains,
                refresh_token=itinerary_id,
                walk_before=walk_before,
                walk_after=walk_after,
            )
            start_time = _parse_motis_time(itinerary.get("startTime"))
            parsed.append((journey, itinerary_id, start_time))

    return parsed


def _parse_motis_safely(itineraries):
    """Parse itineraries one by one, skipping those that fail.

    An unexpectedly shaped itinerary must neither discard the others nor
    raise out of the fallback gather(), which would fail the whole update
    even though an EFA source answered fine.
    """
    parsed = []
    for itinerary in itineraries:
        try:
            parsed.extend(_parse_motis_itineraries([itinerary]))
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Skipping unparsable MOTIS itinerary: %s: %s",
                type(err).__name__, err,
            )
    return parsed


async def _motis_get(session, url, params):
    """Low-level GET helper shared by /plan and /refresh-itinerary calls."""
    try:
        async with session.get(
            url,
            params=params,
            headers={"User-Agent": MOTIS_USER_AGENT, "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as response:
            if response.status != 200:
                _LOGGER.warning(
                    "MOTIS API request to %s returned status %d", url, response.status
                )
                return None
            return await response.json()
    except asyncio.TimeoutError:
        _LOGGER.warning("MOTIS API request to %s timed out", url)
        return None
    except aiohttp.ClientError as err:
        _LOGGER.warning("MOTIS API request to %s not reachable: %s", url, err)
        return None
    except Exception:
        _LOGGER.exception("Unexpected error handling MOTIS API response from %s", url)
        return None


def _update_motis_state(motis_state, cache_key, parsed):
    ids = [p[1] for p in parsed if p[1]]
    start_times = [p[2] for p in parsed if p[2] is not None]
    motis_state["cache_key"] = cache_key
    motis_state["itinerary_ids"] = ids
    motis_state["next_departure"] = min(start_times) if start_times else None


async def _fetch_from_motis(session, params, cache_key, motis_state):
    name = MOTIS_NAME
    now = datetime.now().astimezone()

    cached_ids = motis_state.get("itinerary_ids")
    next_departure = motis_state.get("next_departure")

    can_refresh = (
        cached_ids
        and motis_state.get("cache_key") == cache_key
        and next_departure is not None
        and next_departure > now
    )

    if can_refresh:
        refresh_params = {"transitModes": params.get("transitModes")}
        tasks = [
            _motis_get(
                session, MOTIS_REFRESH_URL, {**refresh_params, "itineraryId": iid}
            )
            for iid in cached_ids
        ]
        responses = await asyncio.gather(*tasks)
        itineraries = [r for r in responses if r]

        if itineraries:
            parsed = _parse_motis_safely(itineraries)
            if parsed:
                _update_motis_state(motis_state, cache_key, parsed)
                _LOGGER.debug(
                    "MOTIS API '%s': refreshed %d/%d cached itineraries",
                    name, len(itineraries), len(cached_ids),
                )
                return {"name": name, "journeys": [p[0] for p in parsed]}

        _LOGGER.debug(
            "MOTIS API '%s': refresh-itinerary yielded nothing usable, "
            "falling back to /plan", name,
        )

    # Full /plan request: first run, stale cache, or the query changed.
    data = await _motis_get(session, MOTIS_API_URL, params)
    if data is None:
        return None

    parsed = _parse_motis_safely(data.get("itineraries") or [])
    if not parsed:
        _LOGGER.debug("MOTIS API '%s' returned no journeys", name)
        motis_state.pop("itinerary_ids", None)
        return {"name": name, "journeys": []}

    _update_motis_state(motis_state, cache_key, parsed)
    return {"name": name, "journeys": [p[0] for p in parsed]}


async def _fetch_from_api(session, api, params):
    """Query a single EFA API and parse its response into Journey objects.
    Returns a dict {"name", "url", "journeys"} if the API answered (with an
    empty journey list if it knows no connection), or None if it was
    unreachable or returned invalid data.
    """
    name = api["name"]
    url = api["url"]

    try:
        async with session.get(
                url,
                params=params,
                headers=_REQUEST_HEADERS,
                timeout=_EFA_REQUEST_TIMEOUT,
        ) as response:
            response.raise_for_status()
            json_data = await response.json(content_type=None)
    except asyncio.TimeoutError:
        _LOGGER.warning(
            "EFA API '%s' (%s) not reachable: timed out after %ss",
            name, url, _EFA_REQUEST_TIMEOUT.total,
        )
        return None
    except aiohttp.ClientError as err:
        _LOGGER.warning(
            "EFA API '%s' (%s) not reachable: %s: %s",
            name, url, type(err).__name__, err or "no further details",
        )
        return None
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning(
            "EFA API '%s' (%s) returned invalid data: %s: %s",
            name, url, type(err).__name__, err or "no further details",
        )
        return None

    try:
        journeys = _parse_efa_response(json_data)
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("Error parsing response from '%s': %s", name, err)
        return None

    if not journeys:
        _LOGGER.debug("EFA API '%s' returned no journeys", name)

    return {"name": name, "url": url, "journeys": journeys}


def _score_result(result):
    """Score a result set from one API for comparison against the others.

    Lower is better. Scoring is based on the *first* (soonest/next)
    journey in the list only - that is the one that actually becomes
    "Verbindung 1" in the sensors, so it's the one that matters for this
    comparison. Looking at "any journey anywhere in the list" or the
    shortest duration across the whole list (as done previously) could
    pick an API because some journey much later in the list happened to
    have real-time data or an unusually short duration, while the actual
    next connection shown to the user had neither.
    """
    first_journey = result["journeys"][0]
    has_realtime = (
        first_journey.get_departure_time_real() is not None
        or first_journey.get_arrival_time_real() is not None
    )
    # Unknown duration (a source left out a time) sorts last.
    duration = first_journey.get_duration()
    return (0 if has_realtime else 1, duration if duration is not None else timedelta.max)


async def _dbnav_post(session, url, body):
    """POST to the DB Navigator API; returns the JSON, or None on failure."""
    name = DBNAV_NAME
    try:
        response = await session.post(
            url,
            headers=_dbnav_headers(),
            json=body,
            timeout=_DBNAV_REQUEST_TIMEOUT,
            impersonate=_DBNAV_IMPERSONATE,
        )
        if response.status_code != 200:
            # DB's own error responses (like the "452 OPS_BLOCKED" seen
            # in testing - not a standard HTTP status) carry a body
            # that explains what was wrong. Log it instead of
            # discarding it via raise_for_status().
            _LOGGER.warning(
                "DB API '%s' (%s) returned status %s: %s",
                name, url, response.status_code, response.text[:1000],
            )
            return None
        return response.json()
    except curl_cffi.CurlError as err:
        _LOGGER.warning(
            "DB API '%s' (%s) not reachable: %s: %s",
            name, url, type(err).__name__, err or "no further details",
        )
        return None
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning(
            "DB API '%s' (%s) returned invalid data: %s: %s",
            name, url, type(err).__name__, err or "no further details",
        )
        return None


async def refresh_journey(source, token, *, http_session, dbnav_session):
    """Fetch one known connection again, also after it has departed.

    source and token are the "Source" and "Refresh Token" of a journey
    returned by get_trip_info. Returns the journey in the same format, or
    None if the source can't refresh single connections (EFA) or failed to.
    """
    if not token:
        return None

    if source == DBNAV_NAME:
        data = await _dbnav_post(dbnav_session, DBNAV_REFRESH_URL, {"reconCtx": token})
        try:
            journey = parse_trip(data.get("verbindung", data)) if data else None
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Unparsable refreshed journey from '%s': %s: %s",
                source, type(err).__name__, err,
            )
            return None
    elif source == MOTIS_NAME:
        data = await _motis_get(
            http_session, MOTIS_REFRESH_URL, {"itineraryId": token}
        )
        parsed = _parse_motis_safely([data]) if data else []
        journey = parsed[0][0] if parsed else None
    else:
        return None

    if journey is None or not journey.trains:
        return None
    return {**journey.to_json(), "Source": source, "Refresh Token": token}


def _filter_walk(journeys, max_walk):
    """Drop journeys whose walk to the first stop exceeds max_walk minutes.

    None means no limit. Journeys with an unknown walking time are kept.
    """
    if max_walk is None:
        return journeys
    return [
        journey for journey in journeys
        if journey.walk_before is None
        or (journey.walk_before.minutes() or 0) <= max_walk
    ]


def _filter_transfers(journeys, max_transfers):
    """Drop journeys with more than max_transfers transfers (None = no limit)."""
    if max_transfers is None:
        return journeys
    return [
        journey for journey in journeys
        if journey.get_number_of_train_changes() <= max_transfers
    ]


def _parse_dbnav_journeys(json_data):
    # The mobile API may wrap each connection in a "verbindung" object
    # (db-vendo-client does `jj.verbindung || jj`), so unwrap it if present.
    # Parsing is done per journey so that one unexpectedly-shaped entry
    # doesn't discard the others.
    journeys = []
    for raw_journey in json_data.get("verbindungen", []):
        try:
            journeys.append(parse_trip(raw_journey.get("verbindung", raw_journey)))
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Skipping unparsable journey from '%s': %s: %s",
                DBNAV_NAME, type(err).__name__, err,
            )
    return journeys


async def _load_more_dbnav_journeys(
        session, url, body, json_data, journeys, max_transfers, max_walk, is_arrival
):
    """Fetch one more page if the walk filter leaves too few journeys.

    The API has no parameter for the walk, so the filter is applied to its
    answer of about 5 journeys. Only one more page is fetched, to limit the
    number of requests per update.
    """
    def matching(candidates):
        return _filter_transfers(_filter_walk(candidates, max_walk), max_transfers)

    if (
        len(_filter_walk(journeys, max_walk)) == len(journeys)
        or len(matching(journeys)) >= DEFAULT_MAX_CONNECTIONS
    ):
        return journeys

    # Later journeys would miss the requested arrival time
    context = json_data.get("frueherContext" if is_arrival else "spaeterContext")
    if not context:
        return journeys

    wunsch = {**body["reiseHin"]["wunsch"], "context": context}
    more_data = await _dbnav_post(session, url, {**body, "reiseHin": {"wunsch": wunsch}})
    if more_data is None:
        return journeys

    known = {j.refresh_token for j in journeys if j.refresh_token}
    more = [
        j for j in _parse_dbnav_journeys(more_data) if j.refresh_token not in known
    ]
    _LOGGER.debug("Walk filter: fetched %d more journeys", len(more))

    # Keep the journeys closest to the requested time. If none match, the
    # unfiltered ones are returned: the source did answer, so the fallback
    # sources must not be queried.
    if is_arrival:
        return matching(more + journeys)[-DEFAULT_MAX_CONNECTIONS:] or journeys
    return matching(journeys + more)[:DEFAULT_MAX_CONNECTIONS] or journeys


async def _fetch_from_dbnav_api(
        session,
        start_coordinates,
        destination_coordinates,
        time,
        connection_type="all",
        transport_types=None,
        max_transfers=None,
        is_arrival=False,
        max_walk=None,
):
    name = DBNAV_NAME
    url = DBNAV_API_URL

    body = {
        "autonomeReservierung": False,
        "einstiegsTypList": ["STANDARD"],
        "fahrverguenstigungen": {
            "deutschlandTicketVorhanden": False,
            "nurDeutschlandTicketVerbindungen": False,
        },
        "klasse": "KLASSE_2",
        "reisendenProfil": {
            "reisende": [
                {
                    "ermaessigungen": ["KEINE_ERMAESSIGUNG KLASSENLOS"],
                    "reisendenTyp": "ERWACHSENER",
                }
            ],
        },
        "reservierungsKontingenteVorhanden": False,
        "reiseHin": {
            "wunsch": {
                "abgangsLocationId": _format_dbnav_location_lid(start_coordinates, "Start"),
                "zielLocationId": _format_dbnav_location_lid(destination_coordinates, "Ziel"),
                "verkehrsmittel": _build_dbnav_verkehrsmittel(connection_type, transport_types),
                "alternativeHalteBerechnung": True,
                "zeitWunsch": {
                    "reiseDatum": time.isoformat(timespec="seconds"),
                    "zeitPunktArt": "ANKUNFT" if is_arrival else "ABFAHRT",
                },
            },
        },
    }
    if max_transfers is not None:
        body["reiseHin"]["wunsch"]["maxUmstiege"] = max_transfers

    json_data = await _dbnav_post(session, url, body)
    if json_data is None:
        return None

    journeys = _parse_dbnav_journeys(json_data)
    journeys = await _load_more_dbnav_journeys(
        session, url, body, json_data, journeys, max_transfers, max_walk, is_arrival
    )

    if not journeys:
        _LOGGER.debug("DB API '%s' returned no usable journeys", name)

    return {"name": name, "url": url, "journeys": journeys}


def _finalize_result(result, max_transfers, max_walk, time):
    """Turn one source's raw result into the sensor JSON, applying the
    max_transfers and max_walk filters and logging the outcome. Shared by the primary
    (DB Navigator) fast path and the multi-source fallback path so both
    produce identical output shapes."""
    journeys = _filter_transfers(
        _filter_walk(result["journeys"], max_walk), max_transfers
    )

    json_output = {"journeys": {}}
    for i, journey in enumerate(journeys):
        journey_json = journey.to_json()
        journey_json["Source"] = result["name"]
        json_output["journeys"][i] = journey_json

    _LOGGER.debug(
        "Successfully fetched %d journeys (source: %s), timestamp: %f",
        len(journeys),
        result["name"],
        time.timestamp(),
    )

    return json_output


async def get_trip_info(
        start_coordinates,
        destination_coordinates,
        connection_type="all",
        custom_datetime=None,
        transport_types=None,
        max_transfers=None,
        is_arrival=False,
        motis_state=None,
        max_walk=None,
        *,
        http_session,
        dbnav_session,
):
    """Fetch the next journeys, DB Navigator first, then EFA + MOTIS.

    http_session is an aiohttp ClientSession (HA's shared one) used for the
    EFA/transitous.org fallback, dbnav_session a curl_cffi AsyncSession for
    DB Navigator. Both are owned by the caller and reused across polls, so
    that not every update costs a DNS lookup and a TLS handshake.
    """
    if max_transfers is not None:
        # Normalize to int: config entries created/edited before the
        # max-transfers dropdown existed may still have a leftover float
        # value (e.g. 5.0) stored from the old free-form NumberSelector,
        # which would otherwise get sent to the APIs as "5.0"/"2.0" and
        # potentially rejected or misinterpreted.
        max_transfers = int(max_transfers)

    # Resolve the request time - always in API_TIME_ZONE, never via a bare
    # astimezone(), which would use the TZ of the HA process (often UTC in
    # containers) and shift the offset-less EFA requests by 1-2h.
    time = datetime.now(API_TIME_ZONE)
    if custom_datetime:
        try:
            if isinstance(custom_datetime, str):
                custom_datetime = datetime.fromisoformat(custom_datetime)
            if isinstance(custom_datetime, datetime):
                time = ensure_aware(custom_datetime).astimezone(API_TIME_ZONE)
                _LOGGER.debug("Using custom %s time: %s",
                              "arrival" if is_arrival else "departure", time)
            else:
                _LOGGER.warning(
                    "Unexpected custom_datetime type: %s. Using current time.",
                    type(custom_datetime),
                )
        except (ValueError, AttributeError) as err:
            _LOGGER.warning(
                "Could not parse custom datetime '%s': %s. Using current time.",
                custom_datetime,
                err,
            )
    custom_time_key = time.isoformat() if custom_datetime else None

    dbnav_result = await _fetch_from_dbnav_api(
        dbnav_session,
        start_coordinates,
        destination_coordinates,
        time,
        connection_type,
        transport_types,
        max_transfers,
        is_arrival,
        max_walk,
    )
    if dbnav_result and dbnav_result["journeys"]:
        _LOGGER.debug(
            "Using primary source '%s' (DB Navigator), skipping EFA/transitous.org",
            dbnav_result["name"],
        )
        return _finalize_result(dbnav_result, max_transfers, max_walk, time)

    _LOGGER.debug(
        "Primary source 'app.services-bahn.de' returned nothing usable, "
        "falling back to EFA + transitous.org"
    )

    # --- Fallback: EFA + transitous.org, in parallel -----------------------
    applicable_efa_apis = [
        api for api in EFA_APIS
        if _in_bounds(start_coordinates, api["bounds"])
        and _in_bounds(destination_coordinates, api["bounds"])
    ]
    skipped_apis = [api["name"] for api in EFA_APIS if api not in applicable_efa_apis]
    if skipped_apis:
        _LOGGER.debug(
            "Skipping %s: trip is outside their coverage area",
            ", ".join(skipped_apis),
        )

    total_sources = len(applicable_efa_apis) + 1  # + transitous.org (MOTIS)
    _LOGGER.debug(
        "Fetching trip info from %d fallback APIs in parallel (%d EFA + transitous.org)",
        total_sources, len(applicable_efa_apis),
    )

    lat_s, lon_s = start_coordinates[0], start_coordinates[1]
    lat_d, lon_d = destination_coordinates[0], destination_coordinates[1]

    # EFA coordinate format: "lon:lat:WGS84[dd.ddddd]"
    coord_origin = f"{lon_s}:{lat_s}:WGS84[dd.ddddd]"
    coord_dest = f"{lon_d}:{lat_d}:WGS84[dd.ddddd]"

    mot_params = _build_mot_params(connection_type, transport_types)

    params = {
        "outputFormat": "rapidJSON",
        "language": "de",
        "type_origin": "coord",
        "name_origin": coord_origin,
        "type_destination": "coord",
        "name_destination": coord_dest,
        "itdDateDayMonthYear": time.strftime("%d.%m.%Y"),
        "itdTime": time.strftime("%H:%M"),
        "itdTripDateTimeDepArr": "arr" if is_arrival else "dep",
        "coordOutputFormat": "WGS84[dd.ddddd]",
        "useRealtime": "1",
        "calcOneDirection": "1",
        "calcNumberOfTrips": "5",
        "allInterchangesAsLegs": "1",
        "ptOptionsActive": "1",
        "itOptionsActive": "1",
        "lineRestriction": "400",
        "serverInfo": "0",
        **mot_params,
    }
    if max_transfers is not None:
        # EFA: 0 = Direktverbindungen only, 1, 2, ... = max. Anzahl Umstiege.
        # Requires ptOptionsActive=1 (already set above).
        params["maxChanges"] = str(max_transfers)

    motis_params = {
        "fromPlace": f"{lat_s},{lon_s}",
        "toPlace": f"{lat_d},{lon_d}",
        # Whole seconds only: transitous.org misreads a time with fractional
        # seconds and then answers with connections from days ago.
        "time": time.isoformat(timespec="seconds"),
        "arriveBy": "true" if is_arrival else "false",
        "numItineraries": "5",
        "transitModes": ",".join(_build_motis_modes(connection_type, transport_types)),
    }
    if max_transfers is not None:
        # MOTIS: 0 = Direktverbindungen only, 1, 2, ... = max. Anzahl Umstiege.
        motis_params["maxTransfers"] = str(max_transfers)
    if max_walk is not None:
        # Seconds. 15 min is the default, the server may not allow more.
        motis_params["maxPreTransitTime"] = str(min(max_walk * 60, 900))

    # Identifies "the same query" across polls so that a cached MOTIS
    # itinerary set can be reused/refreshed instead of re-planning; the
    # current time is deliberately excluded (see _fetch_from_motis).
    motis_cache_key = (
        round(lat_s, 5), round(lon_s, 5),
        round(lat_d, 5), round(lon_d, 5),
        connection_type,
        tuple(sorted(transport_types)) if transport_types else None,
        max_transfers,
        max_walk,
        is_arrival,
        custom_time_key,
    )
    if motis_state is None:
        motis_state = {}

    tasks = [_fetch_from_api(http_session, api, params) for api in applicable_efa_apis]
    tasks.append(
        _fetch_from_motis(http_session, motis_params, motis_cache_key, motis_state)
    )
    results = await asyncio.gather(*tasks)

    valid_results = [result for result in results if result and result["journeys"]]

    if not valid_results:
        if dbnav_result is None and all(result is None for result in results):
            # Not a single source answered: an outage, not "no connection".
            # Raising lets the coordinator mark the entities unavailable
            # and log the outage once, instead of on every poll.
            raise TripSourcesUnavailable(
                f"Neither DB Navigator nor any of the {total_sources} fallback "
                "APIs (EFA + transitous.org) could be queried"
            )
        _LOGGER.debug("The reachable sources know no connection for this query")
        return {"journeys": {}}

    # Filter before choosing, so that a source is not chosen for a connection
    # that is dropped afterwards.
    valid_results = [
        {**result, "journeys": journeys}
        for result in valid_results
        if (journeys := _filter_walk(result["journeys"], max_walk))
    ]
    if not valid_results:
        _LOGGER.debug("All connections exceed the maximum walk to the first stop")
        return {"journeys": {}}

    best = min(valid_results, key=_score_result)
    best_score = _score_result(best)
    has_realtime = best_score[0] == 0
    next_connection_duration = best_score[1]

    _LOGGER.debug(
        "Using fallback result from '%s' (%d/%d fallback sources usable, "
        "next connection: realtime=%s, duration=%s)",
        best["name"],
        len(valid_results),
        total_sources,
        has_realtime,
        next_connection_duration,
    )

    return _finalize_result(best, max_transfers, max_walk, time)
