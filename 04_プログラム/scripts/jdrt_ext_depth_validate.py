"""Independent EX-02 speed-cap audit and corrected-validator adapter."""

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
import csv
from datetime import datetime
import gzip
from hashlib import sha256
from itertools import groupby
import json
import math
from threading import RLock
from uuid import uuid4

from scripts.jdrt_ext_depth_control import hold_internal_tick_cap, verify_walk_depth_speed
from scripts.jdrt_ext_depth_fixtures import fixture_depth_sha
from scripts.jdrt_ext_depth_speed import DepthSeries, _STEP_SEC, limit_depth_m, speed_cap
from scripts.jdrt_ext_params import DEPTH_GATE, EXTENSION_FAMILY


_PATCH_LOCK = RLock()
_PATCH_SCOPE = ContextVar('depth_walk_speed_contract', default=None)
_patch_users = 0
_original_contract = None
_IDENTITY = ('run_id', 'purpose', 'implementation_sha256', 'input_manifest_sha256')
_OUTPUTS = ('events.jsonl', 'actor_observations.csv.gz', 'common_realization.csv')


def relaxed_walk_speed_contract(event, maximum, type_attributes):
    """Apply the parent's native contract with a depth-adjusted instruction."""
    factor = event.get('person_speed_factor', math.nan)
    getter = event.get('person_max_mps', math.nan)
    type_maximum = event.get('person_type_max_mps', math.nan)
    desired = float(type_attributes.get('desiredMaxSpeed', type_attributes['maxSpeed']))
    return (type_attributes.get('vClass') == 'pedestrian'
            and float(type_attributes['maxSpeed']) == desired == maximum
            and event.get('enforced_stage_speed_mps') == type_maximum <= maximum
            and all(math.isfinite(x) and x > 0 for x in (factor, getter, type_maximum))
            and math.isclose(getter, min(type_maximum, desired * factor), rel_tol=1e-12, abs_tol=1e-12))


@contextmanager
def walk_speed_contract_patched():
    """Route native walk checks to the relaxed contract within this scope."""
    from scripts import jdrt_realtime_choice_validate as choice

    global _patch_users, _original_contract
    with _PATCH_LOCK:
        if _patch_users == 0:
            original = _original_contract = choice.walk_speed_contract

            def scoped_contract(event, maximum, type_attributes):
                scope = _PATCH_SCOPE.get()
                contract = relaxed_walk_speed_contract if scope and scope[0] else original
                return contract(event, maximum, type_attributes)

            choice.walk_speed_contract = scoped_contract
        _patch_users += 1
    scope = [True]
    token = _PATCH_SCOPE.set(scope)
    try:
        yield
    finally:
        scope[0] = False
        _PATCH_SCOPE.reset(token)
        with _PATCH_LOCK:
            _patch_users -= 1
            if _patch_users == 0:
                choice.walk_speed_contract = _original_contract
                _original_contract = None


def _require_depth(binding):
    cfg = binding.parameters if binding is not None else {}
    if (cfg.get('arm') != 'depth' or cfg.get('extension_family') != EXTENSION_FAMILY
            or cfg.get('series_id') != 'joso_jdrt_ext_v1_depth'
            or cfg.get('registration_id') != cfg['series_id']):
        raise ValueError('A depth extension binding is required')


def _parent_validator():
    try:
        from scripts import jdrt_corrected_run_validate as parent
        if not callable(parent.validate_run):
            raise TypeError('validate_run is not callable')
    except (ImportError, AttributeError, TypeError) as error:
        raise RuntimeError('The corrected parent validate_run is unavailable') from error
    return parent


def _matches(actual, expected):
    return math.isclose(actual, expected, rel_tol=0, abs_tol=1e-9)


def _audit_frames(folder, manifest, depths, closures, people, report):
    checks, errors = report['checks'], report['errors']

    def check(name, condition, *details):
        if not condition:
            checks[name] = False
            if name not in errors:
                errors[name] = list(details)

    step, end = manifest['step_sec'], manifest['end_sec']
    if not (math.isfinite(step) and math.isfinite(end) and 0 < step <= end and end % step == 0):
        raise ValueError('Invalid run step grid')

    def grid_index(now):
        if not math.isfinite(now) or not 0 <= now <= end or now % step:
            raise ValueError(f'Time outside run step grid: {now}')
        return round(now / step)

    events = defaultdict(list)
    with (folder / 'events.jsonl').open(encoding='utf-8') as stream:
        previous = 0
        for line in stream:
            event = json.loads(line)
            frame = grid_index(event['time_sec'])
            if frame < previous:
                raise ValueError('Events are out of time order')
            previous = frame
            if (event['event'] in ('walk_speed_cap', 'walk_plan', 'walk_departure', 'person_terminal')
                    or event['event'] == 'actor_removed' and event['mode'] == 'pedestrian'):
                events[frame].append(event)

    active, instructions, external = set(), {}, {}
    with gzip.open(folder / 'actor_observations.csv.gz', 'rt', encoding='utf-8', newline='') as stream:
        rows = csv.DictReader(stream)
        required = {'time_sec', 'actor_id', 'kind', 'road_id', 'phase', 'observation_kind', 'speed_mps'}
        if not required <= set(rows.fieldnames or ()):
            raise ValueError('Missing actor observation columns')
        frames = groupby((row for row in rows if row['kind'] == 'walk'),
                         key=lambda row: grid_index(float(row['time_sec'])))
        observed_frame, observations = next(frames, (None, ()))
        for frame in range(grid_index(end) + 1):
            now = frame * step
            current = events.get(frame, ())
            arriving = {e['person_id'] for e in current if e['event'] == 'person_terminal'}
            observed = {}
            if observed_frame == frame:
                for row in observations:
                    pid, road = row['actor_id'], row['road_id']
                    check('observation_frames', pid in active and pid not in observed and bool(road)
                          and row['phase'] == 'after_step_before_control' and row['observation_kind'] == 'onroad', pid, now)
                    observed[pid] = road
                    if road and not road.startswith(':'):
                        external[pid] = road
                    registered, applies = people[pid]
                    previous = instructions.get(pid)
                    cap = previous['cap_mps'] if applies and previous is not None else registered
                    speed = float(row['speed_mps'])
                    check('observed_speed', (not applies or previous is not None)
                          and 0 <= speed <= min(cap, registered) + 1e-6, pid, now, speed, cap)
                observed_frame, observations = next(frames, (None, ()))
            missing = active - observed.keys() - arriving
            if missing:
                check('observation_frames', False, now, sorted(missing)[:10])

            issued, expected, plan_people = {}, {}, set()
            for event in current:
                kind = event['event']
                pid = event['actor_id'] if kind == 'actor_removed' else event['person_id']
                if kind in ('actor_removed', 'person_terminal'):
                    active.discard(pid)
                    continue
                registered, applies = people[pid]
                if kind == 'walk_departure':
                    check('plan_cap', pid in plan_people and pid not in active, pid, now, 'departure')
                    active.add(pid)
                elif kind == 'walk_plan':
                    edge, stage = event['route'][0], event['stage']
                    check('plan_cap', pid not in plan_people and stage in ('initial', 'reroute'), pid, now, stage)
                    plan_people.add(pid)
                    if stage == 'initial':
                        external[pid] = edge
                    elif stage == 'reroute':
                        check('plan_cap', pid in active and pid in observed and edge == external[pid],
                              pid, now, 'reroute reference')
                    if applies:
                        expected[pid] = (stage, edge)
                        cap = issued.get(pid)
                        check('plan_cap', cap is not None and _matches(event['enforced_stage_speed_mps'], cap['cap_mps']), pid, now, stage)
                    else:
                        check('plan_cap', event['enforced_stage_speed_mps'] == registered, pid, now, stage)
                else:
                    edge, cap = event['edge_id'], event['cap_mps']
                    check('updates', applies and pid not in issued, pid, now, 'unexpected/duplicate cap')
                    issued[pid] = event
                    check('registered_bound', _matches(event['registered_mps'], registered)
                          and 0 < cap <= registered, pid, now, cap, registered)
                    depth = depths.depth(edge, now)
                    check('open_edge', edge in closures and not edge.startswith(':')
                          and now < closures[edge] and depth < limit_depth_m(), pid, now, edge)
                    check('depth_formula', _matches(event['depth_m'], depth)
                          and _matches(cap, speed_cap(registered, depth)), pid, now, edge)

            if now < end:
                for pid in active - plan_people:
                    if not people[pid][1]:
                        continue
                    edge, previous = external.get(pid), instructions.get(pid)
                    if (previous is None or edge != previous['edge_id']
                            or now // _STEP_SEC != previous['time_sec'] // _STEP_SEC):
                        closed = (edge,) if now >= closures.get(edge, math.inf) else ()
                        if previous is not None and hold_internal_tick_cap(
                                depths, observed.get(pid, ''), edge, now, closed):
                            continue
                        expected[pid] = ('tick', edge)
            for pid in expected.keys() | issued.keys():
                event = issued.get(pid)
                check('updates', event is not None and expected.get(pid) == (event['trigger'], event['edge_id']),
                      pid, now, expected.get(pid))
            instructions.update(issued)
        check('observation_frames', observed_frame is None, observed_frame, 'unordered observation frames')


def audit_depth_speed_cap(binding, run_id, purpose):
    """Replay the speed instructions against the bound run and child inputs."""
    _require_depth(binding)
    parent = _parent_validator()
    from scripts.jdrt_realtime_choice import closure_timing

    folder = parent.output_directory(binding, run_id, purpose)
    checks = dict.fromkeys(('run_identity', 'bound_evidence', 'registered_bound', 'depth_formula',
                           'updates', 'observed_speed', 'open_edge', 'plan_cap', 'observation_frames'), True)
    report = dict(status='INVALID', checks=checks, errors={}, run_id=run_id, purpose=purpose,
                  implementation_sha256=None, input_manifest_sha256=None)
    try:
        manifest_path = folder / 'manifest.json'
        manifest_bytes = manifest_path.read_bytes()
        manifest = json.loads(manifest_bytes)
        report.update(manifest_sha256=sha256(manifest_bytes).hexdigest(),
                      implementation_sha256=manifest['implementation_sha256'],
                      input_manifest_sha256=manifest['input_manifest_sha256'])
        if (manifest['run_id'] != run_id or manifest['status'] != 'COMPLETED'
                or not binding.implementation or manifest['implementation_sha256'] != binding.implementation):
            raise ValueError('Run ID, completion status or implementation differs from the requested binding')
        parameter, inputs, cfg = parent.run_context(binding, folder, manifest, purpose)
        if purpose != 'fixture' and manifest['parameter_sha256'] != binding.parameter_sha256:
            raise ValueError('Run parameter SHA differs from the requested binding')

        def read_bound_manifest(directory, digest):
            data = (directory / 'manifest.json').read_bytes()
            if sha256(data).hexdigest() != digest:
                raise ValueError(f'Input manifest SHA differs: {directory}')
            return json.loads(data)

        source = read_bound_manifest(inputs, manifest['input_manifest_sha256'])
        base = read_bound_manifest(binding.inputs, binding.input_manifest_sha256)
    except (OSError, ValueError, KeyError, TypeError) as error:
        checks['run_identity'] = False
        report['errors']['run_identity'] = str(error)
        return report

    try:
        settings = verify_walk_depth_speed(binding.parameters)
        depth_name = settings['edge_depth_series']
        depth_path, hazard_path = inputs / depth_name, inputs / 'hazard.csv'
        depth_sha = fixture_depth_sha(inputs, source) if purpose == 'fixture' else base['artifacts'][depth_name]
        evidence = {manifest_path: report['manifest_sha256'], parameter: manifest['parameter_sha256'],
                    inputs / 'manifest.json': report['input_manifest_sha256'],
                    binding.inputs / 'manifest.json': binding.input_manifest_sha256,
                    depth_path: depth_sha, hazard_path: source['artifacts']['hazard.csv'],
                    **{folder / name: manifest['output_sha256'][name] for name in _OUTPUTS}}
        if any(parent.file_sha(path) != digest for path, digest in evidence.items()):
            raise ValueError('Depth audit evidence SHA differs before replay')
        depths = DepthSeries(depth_path)
        with hazard_path.open(encoding='utf-8-sig', newline='') as stream:
            closures = {}
            for row in csv.DictReader(stream):
                if row['mode'] != 'pedestrian':
                    continue
                edge, at = row['edge_id'], row['closure_sec']
                if edge in closures:
                    raise ValueError(f'Duplicate pedestrian closure row: {edge}')
                closures[edge] = closure_timing(int(at), manifest['step_sec'])['control_call_sec'] if at else math.inf
        with (folder / 'common_realization.csv').open(encoding='utf-8-sig', newline='') as stream:
            people = {row['person_id']: (cfg['population']['walk_mps'][row['person_type']],
                                       row['person_type'] in settings['person_types']) for row in csv.DictReader(stream)}
        _audit_frames(folder, manifest, depths, closures, people, report)
        if any(parent.file_sha(path) != digest for path, digest in evidence.items()):
            raise ValueError('Depth audit evidence SHA differs after replay')
    except (OSError, ValueError, KeyError, TypeError, IndexError, ArithmeticError, csv.Error, EOFError) as error:
        checks['bound_evidence'] = False
        report['errors']['bound_evidence'] = str(error)
    report['status'] = 'PASS' if all(checks.values()) else 'INVALID'
    return report


def validate_depth_run(binding, run_id, purpose):
    """Save the parent result plus independent depth evidence in a new report."""
    _require_depth(binding)
    parent = _parent_validator()
    with walk_speed_contract_patched():
        parent_report = parent.validate_run(binding, run_id, purpose)
    audit = audit_depth_speed_cap(binding, run_id, purpose)
    for key in (*_IDENTITY, 'manifest_sha256'):
        if key not in parent_report or key not in audit or parent_report[key] != audit[key]:
            audit['checks']['parent_report_identity'] = False
            audit['errors'].setdefault('parent_report_identity', []).append(key)
    if 'parent_report_identity' in audit['errors']:
        audit['status'] = 'INVALID'
    else:
        audit['checks']['parent_report_identity'] = True
    report = {**parent_report, DEPTH_GATE: audit}
    if audit['status'] == 'INVALID':
        report.update(status='INVALID', core_adoption_permitted=False, technical_ready=False)
    target = binding.workspace / 'validation_reports'
    target.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%dT%H%M%S%f')
    path = target / f'depth_validate_{run_id}_{stamp}_{uuid4().hex}.json'
    report['validation_report'] = path.relative_to(parent.ROOT).as_posix()
    payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    with path.open('x', encoding='utf-8') as stream:
        stream.write(payload + '\n')
    return report
