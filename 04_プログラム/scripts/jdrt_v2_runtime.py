"""Bound technical entry point for the corrected-coordinate v2 candidate."""
from dataclasses import dataclass
from pathlib import Path
import re

from scripts.jdrt_corrected_dynamic_inputs import CONFIG as V1_CONFIG, ROOT, read_json, verify_shas
from scripts.jdrt_corrected_runtime import IMPLEMENTATION as V1_IMPLEMENTATION
from scripts.jdrt_realtime_choice_inputs import sha
from scripts.jdrt_v2_inputs import CONFIG, SERIES, WORKSPACE, pending_evidence, planned_cells

# Technical practice of the core path; a sibling of the research workspace, never inside it.
REHEARSAL_ROOT = WORKSPACE.with_name(SERIES + '_rehearsal')


@dataclass(frozen=True)
class Binding:
    inputs: Path
    input_manifest: dict
    parameters: dict
    implementation: dict
    parameter_path: Path = CONFIG


def implementation_shas():
    sources = ROOT / '04_プログラム/scripts'
    filenames = {path.relative_to(ROOT).as_posix() for path in sources.glob('jdrt_v2_*.py')
                 if path.name != 'jdrt_v2_analysis.py'}
    filenames.update(V1_IMPLEMENTATION)
    return {name: sha(ROOT / name) for name in sorted(filenames)}


def load_binding(input_id):
    inputs = checked_directory(WORKSPACE, 'inputs', input_id)
    cfg, parent = read_json(CONFIG), read_json(ROOT / V1_CONFIG)
    manifest = read_json(inputs / 'manifest.json')
    if (cfg['series_id'] != SERIES or cfg['simulation_authorized'] is not False
            or manifest['series_id'] != SERIES or manifest['research_adoption_permitted'] is not False
            or manifest['parameter_sha256'] != sha(CONFIG)
            or manifest['legacy_parameter_sha256'] != sha(ROOT / V1_CONFIG)
            or manifest['pending_evidence'] != pending_evidence(cfg)
            or set(manifest['artifacts']) | set(manifest.get('artifact_dirs', {})) | {'manifest.json'}
            != {p.name for p in inputs.iterdir()}
            or planned_cells(cfg, parent) != read_json(inputs / 'cells.json')):
        raise ValueError('Invalid or stale v2 input binding')
    verify_shas(inputs, manifest['artifacts'])
    for folder, files in manifest.get('artifact_dirs', {}).items():
        found = {p.relative_to(inputs / folder).as_posix() for p in (inputs / folder).rglob('*') if p.is_file()}
        if found != set(files) or any(sha(inputs / folder / name) != digest for name, digest in files.items()):
            raise ValueError('Input folder differs from its receipt: ' + folder)
    implementation = implementation_shas()
    parameters = dict(parent, series_id=SERIES, protocol=SERIES, registration_id=SERIES,
                      workspace=WORKSPACE.relative_to(ROOT).as_posix(), simulation_authorized=False,
                      v2=cfg, cells=read_json(inputs / 'cells.json'),
                      execution=dict(parent['execution'], implementation_files=list(implementation)))
    return Binding(inputs, manifest, parameters, implementation)


def checked_directory(root, category, name):
    if re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', name) is None:
        raise ValueError('Invalid v2 artifact ID')
    path = root / category / name
    if path.resolve() != path or not (path.is_relative_to(WORKSPACE) or path.is_relative_to(REHEARSAL_ROOT)):
        raise ValueError('v2 artifact path escapes its workspace')
    return path


def run_folder(purpose, run_id, run_root=None):
    """The one folder a run of this purpose may use.

    Core runs live in the research workspace under runs/. A rehearsal lives only inside its own plan
    folder under the separate rehearsal workspace, so it can never be read as a research run.
    """
    if purpose == 'rehearsal':
        if (run_root is None or run_root.resolve() != run_root or run_root.parent != REHEARSAL_ROOT
                or re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', run_root.name) is None):
            raise ValueError('A rehearsal run needs its own plan folder in the rehearsal workspace')
        return checked_directory(run_root, 'runs', run_id)
    if run_root is not None:
        raise ValueError('Only rehearsal runs take a plan folder')
    if purpose == 'core':
        return checked_directory(WORKSPACE, 'runs', run_id)
    if purpose == 'smoke':
        return checked_directory(WORKSPACE, 'smoke', run_id)
    if purpose == 'fixture':
        return checked_directory(WORKSPACE, 'technical', run_id) / 'execution'
    raise ValueError('Unknown v2 run purpose')
