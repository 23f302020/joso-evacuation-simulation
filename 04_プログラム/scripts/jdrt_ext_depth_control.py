"""Pure decisions for EX-02 walking-speed control."""

from scripts.jdrt_ext_depth_speed import _STEP_SEC, limit_depth_m, speed_cap


WALK_DEPTH_SPEED_CONTRACT = {
    'model': str,
    'edge_depth_series': str,
    'person_types': list,
}


class WalkSpeedCapError(ValueError):
    """A walking-speed cap cannot be determined for this edge and time."""


def verify_walk_depth_speed(config_dict):
    """Validate and return the child population.walk_depth_speed settings."""
    population = config_dict.get('population')
    settings = population.get('walk_depth_speed') if isinstance(population, dict) else None
    if (not isinstance(settings, dict) or settings.keys() != WALK_DEPTH_SPEED_CONTRACT.keys()
            or any(type(settings[key]) is not kind for key, kind in WALK_DEPTH_SPEED_CONTRACT.items())):
        raise ValueError('Invalid population.walk_depth_speed contract')
    if settings['model'] != 'asai_2009_still_water':
        raise ValueError('Unsupported walking-depth speed model')
    if settings['edge_depth_series'] != 'edge_depth_series.csv':
        raise ValueError('Expected edge_depth_series.csv in the child input directory')
    person_types = settings['person_types']
    if person_types not in (['type4'], ['type3', 'type4'], ['type4', 'type3']):
        raise ValueError('Walking-depth speed requires type4 or both type3 and type4')
    return settings


def walking_cap(depth_series, edge, now, registered_mps, closed_edges):
    """Calculate (depth, cap) for departure, rerouting or a pre-step update."""
    if not edge or edge.startswith(':') or edge in closed_edges:
        raise WalkSpeedCapError(f'Unavailable pedestrian edge {edge!r} at {now} s')
    try:
        depth_m = depth_series.depth(edge, now)
    except KeyError as error:
        raise WalkSpeedCapError(f'Missing depth for pedestrian edge {edge!r} at {now} s') from error
    if depth_m >= limit_depth_m():
        raise WalkSpeedCapError(f'Pedestrian edge {edge!r} reaches the depth limit at {now} s: {depth_m} m')
    return depth_m, speed_cap(registered_mps, depth_m)


def tick_reference_edge(road, last_external, previous_edge, previous_sec, now):
    """Return the external edge if a new cap is due, or None if it can be held."""
    reference = last_external if road.startswith(':') else road
    if not reference or reference.startswith(':'):
        raise WalkSpeedCapError(f'Missing external reference for pedestrian road {road!r} at {now} s')
    if reference != previous_edge or now // _STEP_SEC != previous_sec // _STEP_SEC:
        return reference
    return None


def hold_internal_tick_cap(depth_series, road, reference, now, closed_edges):
    """Keep the current instruction while clearing a junction behind a closed edge."""
    return road.startswith(':') and (reference in closed_edges
                                     or depth_series.depth(reference, now) >= limit_depth_m())


def tick_walk_cap(depth_series, road, last_external, prior, now, registered_mps, closed_edges):
    """Return (edge, depth, cap) for a new pre-step instruction, if due."""
    if prior is None:
        raise WalkSpeedCapError(f'Missing prior walking-speed cap on {road!r} at {now} s')
    if prior['time_sec'] == now:
        return None
    reference = tick_reference_edge(road, last_external or prior['edge_id'],
                                    prior['edge_id'], prior['time_sec'], now)
    if reference is None or hold_internal_tick_cap(depth_series, road, reference, now, closed_edges):
        return None
    return (reference, *walking_cap(depth_series, reference, now, registered_mps, closed_edges))


def walk_speed_cap_event(now, person_id, edge, depth_m, registered_mps, cap_mps, trigger):
    return {'time_sec': now, 'event': 'walk_speed_cap', 'person_id': person_id,
            'edge_id': edge, 'depth_m': depth_m, 'registered_mps': registered_mps,
            'cap_mps': cap_mps, 'trigger': trigger}
