"""Pure rules for the corrected-coordinate v2 candidate."""
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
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



def pool_hazard_clear(arrival_sec, route_edges, closure_sec):
    """A pooled stop is allowed only if the people on board are expected to arrive before the earliest
    hazard closure on the planned route (pickup leg + delivery leg). Returns (allowed, earliest or None)."""
    times = [closure_sec[edge] for edge in route_edges if edge in closure_sec]
    earliest = min(times) if times else None
    return earliest is None or arrival_sec < earliest, earliest

# Primary-outcome classes over the fixed all-Type4 denominator (2026-12-12 user decision).
OUTCOME_ADMITTED, OUTCOME_EXITED = 'admitted', 'boundary_exit'
OUTCOME_BEFORE_START, OUTCOME_LEFT_BEHIND = 'evacuated_before_start', 'left_behind'


def primary_outcome(status):
    """Every person keeps one class; only the first two plus pre-start are not left behind."""
    if status in (OUTCOME_ADMITTED, OUTCOME_EXITED, OUTCOME_BEFORE_START):
        return status
    return OUTCOME_LEFT_BEHIND


def scale_counts(counts, factor):
    """Scale integer counts so the total is round-half-up(total*factor) by largest remainder.

    Ties on the remainder are broken by input order so the result is deterministic.
    """
    if factor < 0 or any(type(c) is not int or c < 0 for c in counts):
        raise ValueError('Counts must be non-negative integers and the factor non-negative')
    exact = [Fraction(c) * Fraction(str(factor)) for c in counts]
    target = math.floor(sum(exact, Fraction(0)) + Fraction(1, 2))
    floors = [math.floor(x) for x in exact]
    order = sorted(range(len(counts)), key=lambda i: (-(exact[i] - floors[i]), i))
    for i in order[:target - sum(floors)]:
        floors[i] += 1
    return floors


def scale_background(rows, factor):
    """New rows whose counts are scaled per clock hour; route order breaks remainder ties."""
    groups = {}
    for index, row in enumerate(rows):
        groups.setdefault(row['hour_start_sec'], []).append(index)
    scaled = [None] * len(rows)
    for indices in groups.values():
        for index, count in zip(indices, scale_counts([rows[i]['count'] for i in indices], factor)):
            scaled[index] = dict(rows[index], count=count, registered_count=rows[index]['count'])
    return scaled


def execution_window(purpose, legacy, full_cohort, smoke_end, duration):
    """End second of a run.

    Technical runs: full horizons are limited to fixtures and B0/B1 replays. A core run always covers the
    whole registered horizon and takes no short end. A rehearsal (technical practice of the core path,
    never recordable as research) may stop early or run the whole horizon, but is never a replay.
    """
    if purpose == 'core':
        if full_cohort or smoke_end is not None:
            raise ValueError('A core run covers the registered horizon only')
        return duration
    if purpose == 'rehearsal':
        if full_cohort:
            raise ValueError('A rehearsal cannot claim a full-cohort replay')
        if type(smoke_end) is not int or not 0 < smoke_end <= duration:
            raise ValueError('Rehearsal end must fall inside the study horizon')
        return smoke_end
    if purpose == 'fixture':
        if full_cohort:
            raise ValueError('Fixtures cannot claim a full-cohort replay')
        return duration
    if purpose != 'smoke':
        raise ValueError('Only technical executions are available for the v2 candidate')
    if full_cohort:
        if not legacy:
            raise ValueError('Full-cohort archival replay is restricted to B0 and B1')
        return duration
    if type(smoke_end) is not int or not 0 < smoke_end < duration:
        raise ValueError('Short smoke end must fall inside the study horizon')
    return smoke_end


OUTFLOW_RULES = ('directional_exit', 'directional_fallback_nearest', 'no_eligible_exit')


def outflow_exit(directional, fallback):
    """K3 exit choice over (length, terminal_id, path) candidates that already have an open route.

    The nearest exit in the drawn direction wins (ties by terminal ID). When no exit in that
    direction is open, the nearest eligible exit in any direction is used instead of no_route
    (user decision 2026-12-12). `fallback` is a callable so routes are only searched if needed.
    """
    for candidates, rule in ((directional, OUTFLOW_RULES[0]), (None, OUTFLOW_RULES[1])):
        candidates = fallback() if candidates is None else candidates
        if candidates:
            _, target, path = min(candidates, key=lambda c: (c[0], c[1]))
            return target, path, rule
    return '', [], OUTFLOW_RULES[2]


def fleet_classes(composition, fleet):
    """Vehicle index -> class; classes follow the registered order (wagons first)."""
    if fleet == 0:
        return []
    mix = composition[str(fleet)]
    if sum(mix.values()) != fleet or any(type(n) is not int or n < 0 for n in mix.values()):
        raise ValueError('Fleet composition does not close on the fleet size')
    return [name for name, number in mix.items() for _ in range(number)]


def passenger_seats_bound(classes, capacity_includes_driver):
    """Conservative passenger seats: while the driver question is open, assume the driver is included."""
    return {name: spec['seating_capacity'] - (0 if capacity_includes_driver is False else 1)
            for name, spec in classes.items()}


def combine_type4(base_rows, type4_rows):
    """Keep Type1/Type3 of the base allocation; take Type4 (and so Type2) from the Type4-rate run."""
    by_origin = {row['origin_id']: row for row in type4_rows}
    if (set(by_origin) != {row['origin_id'] for row in base_rows}
            or not len(by_origin) == len(type4_rows) == len(base_rows)):
        raise ValueError('Type4 allocation must cover exactly the base origins')
    combined = []
    for row in base_rows:
        other = by_origin[row['origin_id']]
        if (other['elderly_pop'], other['total_pop']) != (row['elderly_pop'], row['total_pop']):
            raise ValueError('Type4 allocation uses a different population base')
        type4 = other['type4_no_car_elderly_pop']
        combined.append(dict(row, type2_car_elderly_pop=row['elderly_pop'] - type4,
                             type4_no_car_elderly_pop=type4))
    return combined
