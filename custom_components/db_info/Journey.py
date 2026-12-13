from datetime import timedelta

from .Stop import format_time, parse_time
from .Train import parse_train
from .TrainProblem import (
    TrainProblem,
    collect_notes,
    has_cancelled_flag,
    is_trip_cancelled_note,
    most_severe,
)

import json
import logging

_LOGGER = logging.getLogger(__name__)


class Walk:
    """The walk from the start location to the first stop, or from the
    last stop to the destination location.

    start and end are the scheduled times of the walk (not real-time
    ones: they are compared with the scheduled times of the vehicles), duration
    the walking time and distance its length in metres; each may be None
    if the source leaves it out.
    """

    def __init__(self, start=None, end=None, duration=None, distance=None):
        self.start = start
        self.end = end
        if duration is None and start is not None and end is not None:
            duration = end - start
        self.duration = duration
        self.distance = distance

    def minutes(self):
        if self.duration is None:
            return None
        return round(self.duration.total_seconds() / 60)

    def meters(self):
        if self.distance is None:
            return None
        return round(self.distance)


def walk_from_seconds(start, end, seconds, distance):
    """Build a Walk from the raw values of a source (seconds, metres)."""
    duration = None
    if isinstance(seconds, (int, float)) and seconds >= 0:
        duration = timedelta(seconds=seconds)
    if not isinstance(distance, (int, float)) or distance < 0:
        distance = None
    return Walk(start, end, duration, distance)


class Journey:
    def __init__(
        self,
        trains,
        cancelled=False,
        refresh_token=None,
        walk_before=None,
        walk_after=None,
    ):
        self.trains = trains
        self.cancelled = cancelled
        # Walks to the first and from the last stop. The sources return
        # them as legs of their own, which are kept out of self.trains.
        self.walk_before = walk_before
        self.walk_after = walk_after
        # Identifies this connection at its source, to fetch just this one
        # again (see bahn_api.refresh_journey). None if the source has none.
        self.refresh_token = refresh_token
        self.problems = {}
        self.detect_problems()
        name = ""
        for train in self.trains:
            name += train.name + " -> "
        self.name = name[0:-4]

    def detect_problems(self):
        if self.cancelled:
            # First entry, so to_json() reports it as "the" problem.
            self.problems["Verbindung"] = TrainProblem.CANCELED
        for train in self.trains:
            self.problems.update(train.problems)
        for i in range(len(self.trains) - 1):
            train1 = self.trains[i]
            if train1.name == "Fußweg":
                continue
            train2 = self.trains[i + 1]
            if train2.name == "Fußweg":
                if len(self.trains) > i + 2:
                    train2 = self.trains[i + 2]
                else:
                    continue
            if not train1.stops or not train2.stops:
                continue
            # Real-time value where there is one, the schedule otherwise.
            arrival = (
                train1.stops[-1].arrival_time_real or train1.stops[-1].arrival_time
            )
            departure = (
                train2.stops[0].departure_time_real or train2.stops[0].departure_time
            )
            if arrival is None or departure is None:
                # Some sources leave out times; nothing to judge then.
                continue
            change_time = departure - arrival
            # total_seconds(), not .seconds: a missed connection gives a
            # negative timedelta, whose .seconds is close to 86400.
            if change_time.total_seconds() / 60 < 2:
                self.problems[
                    f"{train1.get_destination()} -> {train2.get_departure()}"
                ] = TrainProblem.CHANGE_NOT_ACCESSIBLE

    def get_departure(self):
        return self.trains[0].stops[0].name

    def get_destination(self):
        return self.trains[-1].stops[-1].name

    def get_number_of_train_changes(self):
        counter = 0
        for train in self.trains:
            if train.name != "Fußweg":
                counter += 1
        return counter - 1

    def get_departure_time(self):
        return self.trains[0].stops[0].departure_time

    def get_departure_time_real(self):
        return self.trains[0].stops[0].departure_time_real

    def get_arrival_time(self):
        return self.trains[-1].stops[-1].arrival_time

    def get_arrival_time_real(self):
        return self.trains[-1].stops[-1].arrival_time_real

    def get_duration(self):
        # detect if there are complete real_time information
        # if so, use them - if not, use the scheduled information
        if self.get_arrival_time_real() is not None:
            arrival_time = self.get_arrival_time_real()
        else:
            arrival_time = self.get_arrival_time()
        if self.get_departure_time_real() is not None:
            departure_time = self.get_departure_time_real()
        else:
            departure_time = self.get_departure_time()
        if arrival_time is None or departure_time is None:
            return None
        return arrival_time - departure_time

    def get_leave_time(self):
        """When to leave the start location: the departure at the first
        stop minus the walk to it (and any wait the source planned there).
        Follows the real-time departure. Without a walk, the departure."""
        departure = self.get_departure_time_real() or self.get_departure_time()
        if departure is None or self.walk_before is None:
            return departure
        lead = _walk_offset(
            self.walk_before, self.walk_before.start, self.get_departure_time()
        )
        return departure - lead if lead is not None else None

    def get_destination_arrival_time(self):
        """When the destination location is reached: the arrival at the
        last stop plus the walk from it. Without a walk, the arrival."""
        arrival = self.get_arrival_time_real() or self.get_arrival_time()
        if arrival is None or self.walk_after is None:
            return arrival
        lag = _walk_offset(
            self.walk_after, self.get_arrival_time(), self.walk_after.end
        )
        return arrival + lag if lag is not None else None

    def get_door_to_door_duration(self):
        leave = self.get_leave_time()
        arrive = self.get_destination_arrival_time()
        if leave is None or arrive is None:
            return None
        return arrive - leave

    def __str__(self):
        return f"{self.get_departure()} -> {self.get_destination()}, Dauer: {self.get_duration()}, Train-Changes: {self.get_number_of_train_changes()}"

    def to_json(self):
        problem = most_severe(self.problems.values())
        problems = str(problem) if problem else None
        trains = []
        for train in self.trains:
            trains.append(train.to_json())
        attributes = {
            "Name": self.name,
            "Departure": self.get_departure(),
            "Arrival": self.get_destination(),
            "Transfers": self.get_number_of_train_changes(),
            "Duration": parse_duration(self.get_duration()),
            "Departure Time": format_time(self.get_departure_time()),
            "Departure Time Real": format_time(self.get_departure_time_real()),
            "Arrival Time": format_time(self.get_arrival_time()),
            "Arrival Time Real": format_time(self.get_arrival_time_real()),
            "Problems": problems,
            "Walk Before": _walk_minutes(self.walk_before),
            "Walk Before Distance": _walk_meters(self.walk_before),
            "Walk After": _walk_minutes(self.walk_after),
            "Walk After Distance": _walk_meters(self.walk_after),
            "Leave At": format_time(self.get_leave_time()),
            "Arrive At Destination": format_time(self.get_destination_arrival_time()),
            "Duration Door To Door": parse_duration(self.get_door_to_door_duration()),
            "Details": json.dumps(trains, ensure_ascii=False),
            # Internal, the sensors do not expose it (about 2 KB for DB)
            "Refresh Token": self.refresh_token,
        }
        return attributes


def _walk_offset(walk, earlier, later):
    """Time between leaving home and the departure at the first stop (or
    between the arrival at the last stop and the destination): the gap the
    source planned, at least the walking time itself."""
    gap = later - earlier if earlier is not None and later is not None else None
    if gap is None:
        return walk.duration
    if walk.duration is None:
        return gap
    return max(gap, walk.duration)


def _walk_minutes(walk):
    # No walk: the start (or destination) is the stop itself.
    return 0 if walk is None else walk.minutes()


def _walk_meters(walk):
    return 0 if walk is None else walk.meters()


def split_walks(trains, walks):
    """Remove the walks at the start and end of a journey.

    trains are the parsed legs, walks the Walk for each of them (None for
    a vehicle). Returns (trains, walk_before, walk_after). A journey that is
    nothing but a walk is left as it is.
    """
    walk_before = walk_after = None
    if len(trains) > 1:
        trains, walks = list(trains), list(walks)
        if trains[0].name == "Fußweg":
            trains.pop(0)
            walk_before = walks.pop(0) or Walk()
        if len(trains) > 1 and trains[-1].name == "Fußweg":
            trains.pop(-1)
            walk_after = walks.pop(-1) or Walk()
    return trains, walk_before, walk_after


def _parse_dbnav_walk(json_data):
    def time(*keys):
        for key in keys:
            if json_data.get(key):
                return parse_time(json_data[key])
        return None

    # Scheduled times: they are compared with the scheduled times of the
    # vehicles, the real-time shift is applied afterwards.
    return walk_from_seconds(
        time("abgangsDatum", "abfahrtsZeitpunkt", "ezAbgangsDatum"),
        time("ankunftsDatum", "ankunftsZeitpunkt", "ezAnkunftsDatum"),
        json_data.get("abschnittsDauer"),
        json_data.get("distanz"),
    )


def parse_duration(time):
    if time is None:
        return ""
    hours, remainder = divmod(int(time.total_seconds()), 3600)
    minutes = remainder // 60
    if hours > 0:
        return f"{hours}h {minutes}min"
    else:
        return f"{minutes}min"


def parse_trip(json_data):
    MAX_LEN = 200
    json_short = str(json_data)
    if len(json_short) > MAX_LEN:
        json_short = json_short[:MAX_LEN] + "…"

    _LOGGER.debug("Parsing journey from JSON data: %s", json_short)

    trains = []
    walks = []
    for section in json_data.get("verbindungsAbschnitte", []):
        train = parse_train(section)
        trains.append(train)
        walks.append(_parse_dbnav_walk(section) if train.name == "Fußweg" else None)
    trains, walk_before, walk_after = split_walks(trains, walks)
    cancelled = has_cancelled_flag(json_data) or any(
        is_trip_cancelled_note(note) for note in collect_notes(json_data)
    )
    return Journey(
        trains, cancelled, json_data.get("kontext"), walk_before, walk_after
    )
