"""Offline integration check for the corrected-series binding and blocked execution."""
from dataclasses import replace
import inspect
import json
from pathlib import Path
import sys
import shlex
from tempfile import TemporaryDirectory
from unittest.mock import patch

def offline_only(event, args):
    if event == 'subprocess.Popen':
        argv = shlex.split(args[1]) if isinstance(args[1], str) else args[1]
        if list(argv)[:3] != ['git', 'cat-file', 'blob']:
            raise AssertionError('Only git cat-file is allowed during offline checks')
    elif event in ('os.system', 'os.startfile', 'os.startfile/2'):
        raise AssertionError(f'External execution attempted during offline checks: {event}')
sys.addaudithook(offline_only)
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / '04_プログラム'))

from scripts import jdrt_corrected_executor as executor
from scripts import jdrt_corrected_ops as ops
from scripts import jdrt_corrected_run_validate as validator
from scripts import jdrt_corrected_runtime as runtime

def require_rejected(action, exception, message):
    try:
        action()
    except exception as exc:
        assert message in str(exc), str(exc)
    else:
        raise AssertionError(f'Expected rejection: {message}')

b = runtime.load_binding()
cfg = b.parameters
v7_path = runtime.project_path(cfg['execution']['reference_config']['git_path'])
v7 = ops.read_json(v7_path)
v7_input = runtime.ROOT / v7['workspace'] / v7['input_directory']
def v7_snapshot():
    return runtime.sha(v7_path), {p.relative_to(v7_input).as_posix(): runtime.sha(p)
                                 for p in v7_input.rglob('*') if p.is_file()}
before = v7_snapshot()
checks = {}
current = ops.status(b)
assert current['simulation_authorized'] is False and current['technical_ready'] is False
assert not current['formal_registration_record_present'] and not any(current['run_manifests'].values())
checks['dedicated_status_and_empty_workspaces'] = True
v7_ids = {cell['cell_id'] for cell in v7['cells']}
baseline = {}
def envelope(purpose='core'):
    return dict(registration_id=cfg['registration_id'], purpose=purpose,
                parameter_path=b.parameter_path.relative_to(runtime.ROOT).as_posix(),
                input_directory=b.inputs.relative_to(runtime.ROOT).as_posix())
for cell in cfg['cells']:
    cell_id = cell['cell_id']
    assert cell_id not in v7_ids
    for purpose in ('core', 'smoke'):
        probe = ops.plan(b, cell_id, 'offline_' + purpose, purpose)
        assert probe['cell'] == cell and probe['input_manifest_sha256'] == b.input_manifest_sha256
        assert probe['config_sha256'] == b.parameter_sha256
        assert probe['pedestrian_arguments'] == [
            '--pedestrian.striping.jamtime', '-1', '--pedestrian.striping.jamtime.crossing', '-1']
        expected = b.workspace / ('runs' if purpose == 'core' else 'smoke') / ('offline_' + purpose)
        assert runtime.ROOT / probe['run_directory'] == expected and not expected.exists()
        assert validator.run_context(b, expected, envelope(purpose), purpose) == (b.parameter_path, b.inputs, cfg)
    if cell['scenario']=='R0':
        baseline[(cell['destination_policy'], cell['seed'])] = cell_id
assert all((cell['destination_policy'], cell['seed']) in baseline for cell in cfg['cells'])
checks['all_cells_bound_through_executor_and_validator'] = True
first = cfg['cells'][0]['cell_id']
run_path = b.workspace / 'runs' / 'offline_check'
require_rejected(lambda: runtime.load_binding(v7_path), ValueError, 'Only the corrected')
require_rejected(lambda: ops.plan(b, next(iter(v7_ids)), 'offline', 'core'), ValueError, 'Unknown corrected')
require_rejected(lambda: ops.plan(b, first, '../offline', 'core'), ValueError, 'Invalid corrected run ID')
require_rejected(lambda: validator.run_context(b, run_path, dict(envelope(),
    parameter_path=v7_path.relative_to(runtime.ROOT).as_posix()), 'core'), ValueError, 'Unbound corrected run paths')
require_rejected(lambda: validator.run_context(b, run_path, dict(envelope(),
    input_directory=v7_input.relative_to(runtime.ROOT).as_posix()), 'core'), ValueError, 'Unbound corrected run paths')
assert not all(validator.verify_preflight_receipt(dict(status='READY', protocol=v7['protocol'],
    registration_id=v7['registration_id']), b).values())
checks['v7_registry_paths_ids_ready_rejected'] = True
require_rejected(lambda: ops.check_run(b, 'offline_check', 'core'), FileNotFoundError, 'No corrected-series')
require_rejected(lambda: validator.validate_run(b, 'offline_check'), FileNotFoundError, 'No corrected-series')
assert not (b.workspace/'validation_reports').exists()
checks['missing_run_fails_without_report_or_directory'] = True

with patch.object(executor, 'load_binding', return_value=b), patch.object(
        executor, 'resolve_choice_toolchain', side_effect=AssertionError('Native runtime reached')):
    for purpose, cell in [('core', first), ('smoke', first), ('fixture', 'synthetic_cell')]:
        require_rejected(lambda: executor.run(cell, 'offline_blocked', purpose), ValueError,
                         'Simulation execution is disabled')
checks['all_executor_purposes_stop_before_runtime'] = True
require_rejected(lambda: ops.start_next(b, 'offline_cli_guard'), ValueError,
                 'Simulation execution is disabled')
with TemporaryDirectory(prefix='.corrected-cli-test-', dir=b.workspace) as temp:
    t = replace(b, workspace=Path(temp), records=Path(temp),
                parameters=dict(cfg, simulation_authorized=True))
    def stub_run(cell_id, run_id, *, binding):
        assert binding is t and cell_id == first and run_id == 'offline_mock'
        assert (t.workspace / 'driver_logs' / 'writer.lock').read_text().strip() == run_id
        return {'status': 'MOCKED'}
    with patch.object(ops, 'status', return_value={
            'formal_registration_record_present': True, 'technical_ready': True}), patch.object(
            ops, 'run', side_effect=stub_run):
        assert ops.start_next(t, 'offline_mock')['status'] == 'MOCKED'
    assert not (t.workspace / 'driver_logs' / 'writer.lock').exists()
checks['ops_start_guard_and_mocked_dispatch_of_next_cell'] = True
with TemporaryDirectory(prefix='.corrected-validator-test-', dir=b.workspace) as temp:
    t = replace(b, workspace=Path(temp))
    sample = runtime.output_directory(t, 'foreign', 'core')
    sample.mkdir(parents=True)
    record = dict(envelope(), registration_id=v7['registration_id'], run_id='foreign',
                  status='COMPLETED', parameter_sha256=b.parameter_sha256,
                  input_manifest_sha256=b.input_manifest_sha256,
                  implementation_sha256=b.implementation)
    (sample/'manifest.json').write_text(json.dumps(record), encoding='utf-8')
    result = validator.validate_run(t, 'foreign')
    assert result['status'] == 'INVALID' and not result['core_adoption_permitted']
    assert 'another series' in result['error']
checks['validator_rejects_foreign_manifest_in_synthetic_workspace'] = True
assert v7_snapshot() == before and before[0] == cfg['execution']['reference_config']['sha256']
assert not any((b.workspace/name).exists() for name in ('runs','smoke','technical','preflight_ready.json','validation_reports'))
checks['v7_readback_and_no_run_or_ready_created'] = True
proof=b.records/'runtime_binding_validation.json'
report=dict(status='PASS', scope='offline_runtime_and_registration_binding', registration_id=cfg['registration_id'],
            checks=checks, cells=len(cfg['cells']), plans_checked=len(cfg['cells'])*2,
            config_sha256=b.parameter_sha256, input_manifest_sha256=b.input_manifest_sha256,
            implementation_sha256=b.implementation, verifier_dependencies=validator.verifier_dependencies(),
            validator_sha256=runtime.sha(Path(inspect.getfile(validator))),
            v7_config_sha256=before[0], local_v7_input_directory_present=v7_input.is_dir(),
            technical_ready=False, simulation_started=False)
proof.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8',newline='\n')
print(json.dumps({k:v for k,v in report.items() if k not in ('implementation_sha256','verifier_dependencies')},
                 ensure_ascii=False,indent=2))
