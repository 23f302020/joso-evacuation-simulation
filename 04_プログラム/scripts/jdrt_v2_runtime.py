"""Bound technical entry point for the corrected-coordinate v2 candidate."""
from dataclasses import dataclass
from pathlib import Path
import re

from scripts.jdrt_corrected_dynamic_inputs import CONFIG as V1_CONFIG, ROOT, read_json, verify_shas
from scripts.jdrt_corrected_runtime import IMPLEMENTATION as V1_IMPLEMENTATION
from scripts.jdrt_realtime_choice_inputs import sha
from scripts.jdrt_v2_inputs import CONFIG, SERIES, WORKSPACE, pending_evidence, planned_cells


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
    if path.resolve() != path or not path.is_relative_to(WORKSPACE):
        raise ValueError('v2 artifact path escapes its workspace')
    return path
