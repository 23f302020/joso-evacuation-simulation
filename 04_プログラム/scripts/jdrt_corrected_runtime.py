"""Bind the corrected-series config, cells, input and paths for all entry points."""
from dataclasses import dataclass
from pathlib import Path
import re

from scripts.jdrt_corrected_dynamic_inputs import (
    CONFIG, ROOT, SERIES, check, connected_sources, project_path, read_json, verify_shas,
)
from scripts.jdrt_realtime_choice_inputs import sha

IMPLEMENTATION = (
    '04_プログラム/scripts/jdrt_corrected_runtime.py',
    '04_プログラム/scripts/jdrt_corrected_executor.py',
    '04_プログラム/scripts/jdrt_corrected_run_validate.py',
    '04_プログラム/scripts/jdrt_corrected_ops.py',
    '04_プログラム/scripts/jdrt_corrected_dynamic_inputs.py',
    '04_プログラム/scripts/jdrt_realtime_choice.py',
    '04_プログラム/scripts/jdrt_realtime_choice_validate.py',
    '04_プログラム/scripts/jdrt_realtime_choice_inputs.py',
    '04_プログラム/scripts/jdrt_choice_policy.py',
    '04_プログラム/scripts/jdrt_choice_toolchain.py',
    '04_プログラム/scripts/jdrt_choice_fixtures.py',
    '04_プログラム/scripts/jdrt/full_run.py',
)


@dataclass(frozen=True)
class SeriesBinding:
    parameter_path: Path
    workspace: Path
    inputs: Path
    records: Path
    parameters: dict
    input_manifest: dict
    implementation: dict
    evidence_sources: frozenset
    parameter_sha256: str
    input_manifest_sha256: str


def load_binding(parameter_path=None):
    expected = project_path(CONFIG)
    check(parameter_path is None or Path(parameter_path).absolute() == expected,
          'Only the corrected-series configuration is accepted')
    cfg, cells, parent, _, _, depot, depot_sources, sources = connected_sources()
    workspace = project_path(cfg['workspace'])
    inputs = project_path(f"{cfg['workspace']}/{cfg['input_directory']}")
    records = project_path(cfg['record_directory'])
    manifest_path = inputs / 'manifest.json'
    manifest = read_json(manifest_path)
    check(manifest['series_id'] == manifest['registration_id'] == SERIES
          and manifest['protocol'] == cfg['protocol'] and manifest['input_contract'] == cfg['input_contract']
          and manifest['status'] == 'PREPARED_OFFLINE'
          and manifest['technical_ready'] is False and manifest['research_adoption_permitted'] is False,
          'Wrong corrected-series input identity')
    check(manifest['source_sha256'] == sources
          and manifest['static_registration'] == cfg['static_registration']
          and manifest['counts'] == parent['counts']
          and manifest['depot_edge'] == depot and manifest['depot_source_paths'] == depot_sources
          and manifest['historical_config'] == cfg['execution']['reference_config']
          and all(manifest[key] == cfg[key] for key in (
              'native_diagnostic_observation_contract', 'traffic_observation_contract',
              'position_contract', 'walking_distance_contract')),
          'Unbound corrected-series input metadata')
    check(set(manifest['artifacts']) | {'manifest.json'} == {path.name for path in inputs.iterdir()},
          'Corrected input artifact set differs')
    verify_shas(inputs, manifest['artifacts'])
    verify_shas(inputs, parent['fixed_artifacts'])
    check(manifest['registered_cells'] == len(cells) and read_json(inputs / 'cells.json') == cells,
          'Corrected input cells differ from dedicated registry')
    implementation = {name: sha(project_path(name)) for name in IMPLEMENTATION}
    parameters = dict(cfg, cells=cells, execution=dict(cfg['execution'],
                                                        implementation_files=list(implementation)))
    return SeriesBinding(expected, workspace, inputs, records, parameters, manifest, implementation,
                         frozenset(sources.keys() | implementation.keys()),
                         sources[CONFIG], sha(manifest_path))


def select_cell(binding, cell_id):
    cell = next((item for item in binding.parameters['cells'] if item['cell_id'] == cell_id), None)
    check(cell is not None, 'Unknown corrected-series cell')
    return cell


def output_directory(binding, run_id, purpose):
    check(re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', run_id) is not None, 'Invalid corrected run ID')
    check(purpose in ('core', 'smoke', 'fixture'), 'Invalid corrected run purpose')
    category = {'core': 'runs', 'smoke': 'smoke', 'fixture': 'technical'}[purpose]
    path = binding.workspace / category / run_id
    if purpose == 'fixture':
        path /= 'execution'
    return project_path(path.relative_to(ROOT).as_posix())


def require_execution_authorization(binding):
    check(binding.parameters['simulation_authorized'] is True,
          'Simulation execution is disabled for this corrected-series preparation')

