"""Pure rules for the corrected-coordinate v2 candidate."""
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
import math


def departure(draw, curve, eventual_fraction, horizon):
    """Invert conditional departure times, preserving non-evacuation and censoring."""
    times, probabilities = zip(*curve)
    if (not 0 <= draw < 1 or not 0 <= eventual_fraction <= 1
            or not times[0] <= 0 <= horizon <= times[-1]
            or any(a >= b for a, b in zip(times, times[1:]))
            or any(not 0 <= p <= 1 for p in probabilities)
            or any(a > b for a, b in zip(probabilities, probabilities[1:]))):
        raise ValueError('Invalid departure curve, draw or horizon')
    if draw >= eventual_fraction:
        return 'non_evacuee', None
    scaled = [p * eventual_fraction for p in probabilities]
    index = bisect_left(scaled, draw)
    if index == len(times):
        return 'after_horizon', None
    if index == 0 or draw == scaled[index]:
        at = times[index]
    else:
        at = times[index - 1] + (times[index] - times[index - 1]) * (
            (draw - scaled[index - 1]) / (scaled[index] - scaled[index - 1]))
    if at < 0:
        return 'evacuated_before_start', None
    if at > horizon:
        return 'after_horizon', None
    return 'ready', math.ceil(at)


def merge_closures(flood, authority):
    merged = dict(flood)
    for key, time in authority.items():
        merged[key] = min(merged.get(key, math.inf), max(0, time))
    return merged


def timed_departures(hour_count, hour_seconds, lower, upper):
    """Clip evenly spaced midpoint departures on the original clock."""
    if type(hour_count) is not int or hour_count < 0 or not 0 <= lower <= upper <= hour_seconds:
        raise ValueError('Invalid hourly traffic or clock window')
    times = [hour_seconds * (2 * i + 1) / (2 * hour_count) for i in range(hour_count)]
    return [time for time in times if lower <= time < upper]


class FacilityCapacity:
    def __init__(self, caps, initial):
        if set(caps) != set(initial) or any(type(initial[s]) is not int
                or not 0 <= initial[s] <= cap for s, cap in caps.items()):
            raise ValueError('Initial occupancy must cover every facility within capacity')
        self.caps = dict(caps)
        self.occupied = Counter(initial)
        self.reserved = Counter()
        self.claims = {}
        self.active_people = set()
        self.admitted_people = set()

    def reserve(self, actor, facility, people):
        people = frozenset(people)
        if (not people or actor in self.claims or people & self.active_people
                or people & self.admitted_people):
            raise ValueError('Invalid or duplicate facility reservation')
        if self.occupied[facility] + self.reserved[facility] + len(people) > self.caps[facility]:
            return False
        self.claims[actor] = facility, people
        self.reserved[facility] += len(people)
        self.active_people.update(people)
        return True

    def release(self, actor):
        claim = self.claims.pop(actor, None)
        if claim:
            facility, people = claim
            self.reserved[facility] -= len(people)
            self.active_people.difference_update(people)

    def admit(self, actor, facility, people):
        people = frozenset(people)
        if self.claims.get(actor) != (facility, people):
            raise ValueError('Arrival does not match reserved facility and passengers')
        self.release(actor)
        self.occupied[facility] += len(people)
        self.admitted_people.update(people)


def priority_order(rows, type4_first):
    return sorted(rows, key=lambda row: (-int(type4_first) * row['vulnerability'],
                  -row['score'], row['person_id'], row['vehicle_id']))


@dataclass(frozen=True)
class Pickup:
    person_id: str
    terminal_id: str
    start: float
    deadline: float


def add_pickup(pickups, candidate, capacity, completion_sec, horizon):
    if (len(pickups) >= capacity or not completion_sec <= horizon
            or not candidate.start < candidate.deadline or any(
                p.terminal_id != candidate.terminal_id or p.person_id == candidate.person_id
                or not p.start <= candidate.start for p in pickups)):
        return None
    return [*pickups, candidate]
