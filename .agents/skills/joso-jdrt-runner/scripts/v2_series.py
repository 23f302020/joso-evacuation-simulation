"""The v2 series as the skill copies see it (series 'v2' or one 'rehearsal' plan).

# V2: no v1 counterpart. The series definition has one source, `04_プログラム/scripts/jdrt_v2_core.py`;
# it is loaded by file path from this skill's project, and it reads only JSON under the given root.
"""
import importlib.util
from pathlib import Path
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[4]
CORE_MODULE = ROOT / '04_プログラム/scripts/jdrt_v2_core.py'
CORE_CONFIG = '04_プログラム/config/jdrt_corrected_dynamic_v2_core.json'
GATEWAY = '04_プログラム/scripts/jdrt_v2_cli.py'
READBACK_STATUS = 'RECORD2_PRIMARY_READBACK_PASS'
READBACK_SUFFIX = '_record2_readback.json'
EVIDENCE = 'core_sequence_evidence'
READ_ATTEMPTS = 3
READ_RETRY_SEC = 5
_core = None


def shared_bytes(path):
    """V2: Windows refuses a read that meets another process's atomic replace; wait, then stop as before."""
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            return path.read_bytes()
        except PermissionError:
            if attempt == READ_ATTEMPTS:
                raise
            time.sleep(READ_RETRY_SEC)


def gateway_module():
    global _core
    if _core is None:
        spec = importlib.util.spec_from_file_location('jdrt_v2_core_for_skill', CORE_MODULE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _core = module
    return _core


HOLDS = gateway_module().HOLDS


def view(root, series, plan_id=None):
    """Plain dict: protocol, registration_id, purpose, research, workspace, record_files, cells, run_id_digits."""
    core = gateway_module()
    return core.parent_view(core.series_view(root, series, plan_id))


def marker(cfg, run_id):
    return gateway_module().marker(SimpleNamespace(research=cfg['research']), run_id)


def gateway_arguments(series, plan_id, action, *arguments):
    return ['core', '--series', series, *(['--plan-id', plan_id] if plan_id else []), action, *arguments]


def bound_files(root, cfg, series):
    """Project files whose change must stop the unattended path (root-relative POSIX)."""
    root = Path(root).resolve()
    names = [CORE_CONFIG, '04_プログラム/config/jdrt_corrected_dynamic_v2.json',
             *sorted(p.relative_to(root).as_posix() for p in (root / '04_プログラム/scripts').glob('jdrt_v2_*.py')
                     if p.name != 'jdrt_v2_analysis.py')]
    folder = cfg['workspace']
    names.append(folder + ('/preflight_ready.json' if series == 'v2' else '/plan.json'))
    return names
