"""Offline EX-02 fixture geometry, depth profiles and technical batch adapter."""

import csv
import gzip
from hashlib import sha256
from io import BytesIO, StringIO
import json
import shutil
from types import SimpleNamespace
from pathlib import Path
import xml.etree.ElementTree as ET

from scripts import jdrt_corrected_fixtures as parent
from scripts import jdrt_corrected_technical as technical
from scripts.jdrt_ext_depth_control import WalkSpeedCapError
from scripts.jdrt_ext_depth_speed import _GRID_SEC, _HEADER, _STEP_SEC, limit_depth_m
from scripts.jdrt_realtime_choice import atomic_json, sha, write_csv


EXT_CASES = (
    'depth_edge_and_internal', 'depth_time_grid', 'depth_limit_error', 'depth_closed_error',
)
FAILURE_CASES = EXT_CASES[2:]
# READY fixture suite = the parent's 32 cases exactly (zero depth, f=1). EX-02 cases are a separate
# evidence batch (see execute_ext_batch) because the parent receipt verifier fixes the suite size.
CASES = parent.CASES
CROSSING_CASE = parent.CROSSING_CASE
_DEPTH_CSV = 'edge_depth_series.csv'
_TEMPLATES = dict(zip(EXT_CASES, ('walk_reroute', 'walk_budget', 'walk_budget', 'walk_budget')))


class _GeometryBuffers(dict):
    def mkdir(self, *, parents, exist_ok):
        pass

    def __truediv__(self, name):
        return self.setdefault(name, BytesIO())


def write_geometry_ext(case, directory):
    return parent.write_geometry(_TEMPLATES.get(case, case), directory)


def _depth_csv(case, edges_by_mode):
    stream = StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\n')
    writer.writerow(_HEADER)
    for mode, edges in sorted(edges_by_mode.items()):
        for edge in sorted(edges):
            if edge.startswith(':'):
                continue
            values = [0] * len(_GRID_SEC)
            if case in EXT_CASES and mode == 'pedestrian':
                depth = 0.4 if case == 'depth_edge_and_internal' and edge == 'e1' else 0.2
                values = [depth] * len(_GRID_SEC)
                if edge == 'long':
                    if case == 'depth_time_grid':
                        values[1:] = [0.4] * (len(_GRID_SEC) - 1)
                    elif case == 'depth_limit_error':
                        values = [limit_depth_m()] * len(_GRID_SEC)
            writer.writerow([edge, mode, *values])
    return stream.getvalue().encode('utf-8')


def _prepared_edges(directory):
    graphs = technical.read(directory / 'graphs.json')
    return {mode: graph['nodes'] for mode, graph in graphs.items()}


def _prepared_depth_csv(case, directory):
    return _depth_csv(case, _prepared_edges(directory))


def _dedicated_hazard_csv(case, edges_by_mode):
    stream = StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\n')
    writer.writerow(['edge_id', 'mode', 'closure_sec'])
    for mode, edges in sorted(edges_by_mode.items()):
        for edge in sorted(edges):
            closed = case == 'depth_closed_error' and (edge, mode) == ('long', 'pedestrian')
            writer.writerow([edge, mode, 0 if closed else ''])
    return stream.getvalue().encode('utf-8')


def _plain_edges(edges):
    return {
        'passenger': [edge.attrib['id'] for edge in edges if 'passenger' in edge.attrib['allow'].split()],
        'pedestrian': [edge.attrib['id'] for edge in edges if float(edge.attrib['sidewalkWidth']) > 0],
    }


def _offline_geometry(case):
    geometry = _GeometryBuffers()
    write_geometry_ext(case, geometry)
    edges = _plain_edges(ET.fromstring(geometry['edges.xml'].getvalue()))
    files = {name: stream.getvalue() for name, stream in geometry.items()}
    files[_DEPTH_CSV] = _depth_csv(case, edges)
    if case in EXT_CASES:
        files['hazard.csv'] = _dedicated_hazard_csv(case, edges)
    return files


def write_offline_fixture(case, directory):
    """Write the plain geometry and depth preview without a native toolchain."""
    geometry = _offline_geometry(case)
    directory.mkdir(parents=True, exist_ok=False)
    for name, data in geometry.items():
        (directory / name).write_bytes(data)


def fixture_depth_sha(directory, manifest):
    """Bind added zero-depth data to the parent's unchanged graph and case."""
    artifacts = manifest['artifacts']
    case = manifest['fixture_case']
    if case in EXT_CASES:
        return artifacts[_DEPTH_CSV]
    if case not in parent.CASES or sha(directory / 'graphs.json') != artifacts['graphs.json']:
        raise ValueError('Unbound depth fixture geometry')
    return sha256(_prepared_depth_csv(case, directory)).hexdigest()


def fixture_depth_path(directory, manifest):
    path = directory / _DEPTH_CSV
    if sha(path) != fixture_depth_sha(directory, manifest):
        raise ValueError('Fixture depth CSV SHA mismatch')
    return path


def prepare_ext(case, run_id, binding):
    """Extend the parent inputs, preserving its files and their manifest."""
    if case not in EXT_CASES:
        directory = parent.prepare(case, run_id, binding)
        with (directory / _DEPTH_CSV).open('xb') as stream:
            stream.write(_prepared_depth_csv(case, directory))
        return directory

    directory = technical.output_directory(binding, run_id, 'fixture').parent / 'fixture_inputs'
    # Keep the parent's template bytes intact while deriving a named EX-02 fixture.
    template_id = 'depth_template_' + sha256(run_id.encode()).hexdigest()[:20]
    template = parent.prepare(_TEMPLATES[case], template_id, binding)
    shutil.copytree(template, directory)
    parameter = directory / 'fixture_parameters.json'
    cfg = technical.read(parameter)
    cfg['cells'][0]['cell_id'] = 'fixture_' + case
    if case != 'depth_edge_and_internal':
        cfg['simulation']['duration_sec'] = 600
    atomic_json(parameter, cfg)
    for name in ('people.csv', f'common_realization_seed{cfg["seeds"][0]}.csv'):
        path = directory / name
        with path.open(encoding='utf-8-sig', newline='') as stream:
            people = list(csv.DictReader(stream))
        for person in people:
            person['person_type'] = 'type4'
        write_csv(path, people)
    edges = _prepared_edges(directory)
    (directory / 'hazard.csv').write_bytes(_dedicated_hazard_csv(case, edges))
    (directory / _DEPTH_CSV).write_bytes(_depth_csv(case, edges))
    manifest_path = directory / 'manifest.json'
    manifest = technical.read(manifest_path)
    manifest.update(fixture_case=case, artifacts={p.name: sha(p) for p in sorted(directory.iterdir())
                                                  if p.is_file() and p != manifest_path})
    atomic_json(manifest_path, manifest)
    return directory


def ext_plan(binding, suite_id):
    """Preview the full suite with plain-XML geometry and deterministic CSV SHA."""
    expected = technical.validation.REQUIRED_FIXTURE_CASES
    if technical.validation.squeeze_contract_present(binding.parameters):
        expected += (CROSSING_CASE,)
    technical.check(tuple(parent.CASES) == expected, 'Corrected fixture coverage differs from the registered contract')
    plan = []
    for index, case in enumerate((*expected, *EXT_CASES), 1):
        child = f'{suite_id}_c{index:02d}'
        directory = technical.output_directory(binding, child, 'fixture').parent / 'fixture_inputs'
        geometry = _offline_geometry(case)
        plan.append(dict(case=case, child_run_id=child, input_directory=technical.relative(directory),
                         geometry={name: sha256(data).hexdigest() for name, data in sorted(geometry.items())}))
        if case in FAILURE_CASES:
            plan[-1]['expected_cap_error'] = ('depth_limit' if case == 'depth_limit_error' else 'closed_edge')
    return plan


def batch_plan(binding, suite_id):
    """READY fixture batch: exactly the parent's cases, run by the child executor at zero depth."""
    return [row for row in ext_plan(binding, suite_id) if row['case'] not in EXT_CASES]


def evidence_plan(binding, batch_id):
    """EX-02 depth evidence batch: two success fixtures and two expected R4 failures."""
    rows = [row for row in ext_plan(binding, 'x') if row['case'] in EXT_CASES]
    plan = []
    for index, row in enumerate(rows, 1):
        child = f'{batch_id}_x{index:02d}'
        directory = technical.output_directory(binding, child, 'fixture').parent / 'fixture_inputs'
        plan.append(dict(row, child_run_id=child, input_directory=technical.relative(directory)))
    return plan


_EXPECTED_ERRORS = {'depth_limit_error': 'reaches the depth limit', 'depth_closed_error': 'Unavailable pedestrian edge'}


def execute_ext_batch(binding, batch_id):
    """Run the EX-02 evidence cases (school PC) and write technical/<batch_id>/manifest.json."""
    technical.require_execution_authorization(binding)
    plan = evidence_plan(binding, batch_id)
    root = binding.workspace / 'technical' / batch_id
    with technical.record_helper().single_writer(binding.workspace):
        technical.require_idle(binding)
        technical.check(all(not (binding.workspace / 'technical' / item['child_run_id']).exists() for item in plan)
                        and not root.exists(), 'Reused technical run ID')
        root.mkdir(parents=True)
        summary = dict(protocol=binding.parameters['protocol'], registration_id=binding.parameters['registration_id'],
                       status='RUNNING', run_id=batch_id, purpose='fixture', kind='ext_depth_evidence',
                       started_at_jst=technical.stamp(), research_adoption_permitted=False,
                       implementation_sha256=binding.implementation,
                       depth_factory_sha256=sha(Path(__file__)), cases=[], validations=[])
        atomic_json(root / 'manifest.json', summary)
        try:
            for item in plan:
                case, child = item['case'], item['child_run_id']
                inputs = prepare_ext(case, child, binding)
                if case in FAILURE_CASES:
                    try:
                        technical.run('fixture_' + case, child, 'fixture', fixture_directory=inputs, binding=binding)
                    except WalkSpeedCapError as error:
                        technical.check(_EXPECTED_ERRORS[case] in str(error), f'Unexpected R4 failure: {case}')
                        summary['cases'].append(dict(case=case, status='PASS', child_run_id=child,
                                                     expected_error=_EXPECTED_ERRORS[case]))
                        atomic_json(root / 'manifest.json', summary)
                        continue
                    raise ValueError(f'Expected R4 failure did not occur: {case}')
                result = technical.run('fixture_' + case, child, 'fixture', fixture_directory=inputs, binding=binding)
                reviewed = evaluate(case, inputs.parent / 'execution', result)
                technical.check(reviewed['status'] == 'PASS', f'Fixture failed: {case}')
                proof = technical.validation.validate_run(binding, child, 'fixture')
                technical.check(proof['status'] == 'PASS' and proof['core_adoption_permitted'] is False,
                                f'Independent fixture validation failed: {child}')
                summary['cases'].append(dict(reviewed, child_run_id=child))
                summary['validations'].append(proof['validation_report'])
                atomic_json(root / 'manifest.json', summary)
            summary.update(status='COMPLETED', finished_at_jst=technical.stamp())
        except BaseException as error:
            summary.update(status='FAILED', finished_at_jst=technical.stamp(), error=str(error))
            raise
        finally:
            atomic_json(root / 'manifest.json', summary)
    return summary


def evaluate(case, directory, result):
    if case not in EXT_CASES:
        return parent.reference.evaluate(case, directory, result)
    with (directory / 'events.jsonl').open(encoding='utf-8') as stream:
        caps = [event for event in map(json.loads, stream) if event['event'] == 'walk_speed_cap']
    checks = {'initial_reduction': any(e['trigger'] == 'initial' and e['depth_m'] >= 0.2
                                       and 0 < e['cap_mps'] < e['registered_mps'] for e in caps)}
    # Each dedicated success fixture has one walker.
    ticks = [(a, b) for a, b in zip(caps, caps[1:]) if b['trigger'] == 'tick'
             and a['cap_mps'] != b['cap_mps']]
    if case == 'depth_time_grid':
        checks['grid_update'] = any(a['edge_id'] == b['edge_id'] == 'long'
                                    and a['time_sec'] < _STEP_SEC == b['time_sec'] for a, b in ticks)
    elif case == 'depth_edge_and_internal':
        checks['edge_update'] = any(a['edge_id'] == 'e0' and b['edge_id'] == 'e1' for a, b in ticks)
        with gzip.open(directory / 'actor_observations.csv.gz', 'rt', encoding='utf-8', newline='') as stream:
            internal = [row for row in csv.DictReader(stream)
                        if row['kind'] == 'walk' and row['road_id'].startswith(':')]
        checks['internal_external_reference'] = bool(internal) and all(not e['edge_id'].startswith(':') for e in caps)
    else:
        raise ValueError('R4 fixtures are evaluated as separate expected failures')
    return dict(case=case, status='PASS' if all(checks.values()) else 'FAIL', checks=checks)


# The technical driver uses this nested interface for the evaluator and frozen factory SHA.
reference = SimpleNamespace(evaluate=evaluate, __file__=parent.reference.__file__)
prepare = prepare_ext
write_geometry = write_geometry_ext
