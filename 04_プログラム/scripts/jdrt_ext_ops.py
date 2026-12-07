"""Operations and execution gates for one registered extension arm."""

import argparse
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from importlib import import_module
from io import BytesIO
import json
from pathlib import Path
from threading import RLock
from types import SimpleNamespace

from scripts import jdrt_corrected_executor as executor
from scripts import jdrt_corrected_ops as ops
from scripts import jdrt_corrected_run_validate as validation
from scripts import jdrt_corrected_runtime as corrected
from scripts import jdrt_corrected_technical as technical
from scripts import jdrt_ext_depth_fixtures as depth_fixtures
from scripts import jdrt_ext_depth_validate as depth_validate
from scripts.jdrt_ext_params import ARM_OVERRIDES, DEPTH_GATE, EXTENSION_FAMILY
from scripts.jdrt_ext_runtime import EXT_IMPLEMENTATION, load_ext_binding


OPS_IMPLEMENTATION = '04_プログラム/scripts/jdrt_ext_ops.py'
_DEPTH_EXECUTOR = 'scripts.jdrt_ext_depth_executor'
_DEPTH_IMPLEMENTATION = tuple('04_プログラム/scripts/jdrt_ext_depth_' + name + '.py'
                              for name in ('control', 'executor', 'fixtures', 'validate'))
_PARENT_FIXTURE_PLAN = technical.fixture_plan
_RUN_LOCK = RLock()


class DepthExecutorUnavailable(RuntimeError):
    """The depth arm requires the T6 executor."""


def _require_child(arm, binding):
    corrected.check(isinstance(arm, str) and arm in ARM_OVERRIDES, f'Unsupported extension arm: {arm!r}')
    name = f'jdrt_ext_v1_{arm}'
    corrected.check(
        binding is not None
        and binding.parameter_path == corrected.ROOT / f'04_プログラム/config/{name}.json'
        and binding.parameters.get('extension_family') == EXTENSION_FAMILY
        and binding.parameters.get('arm') == arm
        and binding.parameters.get('series_id') == binding.parameters.get('registration_id') == f'joso_{name}',
        'A verified binding for the selected extension arm is required',
    )


def ext_technical_binding(base):
    arm = base.parameters.get('arm') if base is not None else None
    _require_child(arm, base)
    names = (*technical.EXTENSION, *EXT_IMPLEMENTATION, OPS_IMPLEMENTATION)
    if arm == 'depth':
        names += _DEPTH_IMPLEMENTATION
    implementation = dict(base.implementation)
    for name in names:
        digest = technical.sha(technical.project_path(name))
        corrected.check(name not in implementation or implementation[name] == digest,
                        f'Implementation changed after binding: {name}')
        implementation[name] = digest
    cfg = dict(base.parameters,
               execution=dict(base.parameters['execution'], implementation_files=list(implementation)),
               record_files=[technical.relative(base.records / name) for name in technical.RECORD_NAMES])
    return replace(base, parameters=cfg, implementation=implementation,
                   evidence_sources=base.evidence_sources | implementation.keys())


def ext_authorization(base, binding, purpose):
    arm = base.parameters.get('arm') if base is not None else None
    _require_child(arm, base)
    _require_child(arm, binding)
    corrected.check(binding == ext_technical_binding(base), 'Extension technical binding differs from its base')
    corrected.check(ops.formal_registration_current(binding), 'Extension formal registration does not match')
    return technical.authorization(base, binding, purpose)


def require_parent_idle(parent):
    lock = parent.workspace / 'driver_logs' / 'writer.lock'
    corrected.check(not lock.exists() and not lock.is_symlink(), 'Parent series has an active writer lock')
    technical.require_idle(parent)
    corrected.check(not any(technical.read(path)['status'] == 'RUNNING'
                            for path in parent.workspace.glob('smoke/batches/*/manifest.json')),
                    'Parent series already has an active or unresolved smoke batch')


def _require_isolated(arm, binding, parent):
    _require_child(arm, binding)
    corrected.check(binding.parameter_path.resolve() != parent.parameter_path.resolve(),
                    'Child configuration points to the parent configuration')
    for child in (binding.workspace, binding.records):
        actual = child.resolve()
        corrected.check(actual == child and all(
            not actual.is_relative_to(path.resolve()) and not path.resolve().is_relative_to(actual)
            for path in (parent.workspace, parent.inputs, parent.records)),
            'Child workspace or records overlap the parent binding')
    for key, path in (('workspace', binding.workspace), ('record_directory', binding.records)):
        corrected.check(technical.project_path(binding.parameters[key]) == path,
                        f'Child {key} differs from its binding')


def executor_for(arm):
    corrected.check(arm in ARM_OVERRIDES, f'Unsupported extension arm: {arm!r}')
    if arm != 'depth':
        return executor.run
    try:
        return import_module(_DEPTH_EXECUTOR).run
    except (ImportError, AttributeError) as error:
        raise DepthExecutorUnavailable('The depth arm requires jdrt_ext_depth_executor.run (T6)') from error


@contextmanager
def _use_executor(run):
    with _RUN_LOCK:
        previous = ops.run, technical.run
        ops.run = technical.run = run
        try:
            yield
        finally:
            ops.run, technical.run = previous


@contextmanager
def _use_batch(arm, *, depth_validator=None):
    with _RUN_LOCK:
        previous = technical.fixtures, technical.fixture_plan, technical.validation
        if arm == 'depth':
            technical.fixtures = depth_fixtures
            technical.fixture_plan = depth_fixtures.batch_plan
            # The parent validator still resolves its own validate_run normally.
            technical.validation = SimpleNamespace(**(vars(validation) | {
                'validate_run': depth_validator or depth_validate.validate_depth_run,
            }))
        elif technical.fixtures is depth_fixtures:
            technical.fixtures, technical.fixture_plan, technical.validation = (
                depth_fixtures.parent, _PARENT_FIXTURE_PLAN, validation)
        try:
            yield
        finally:
            technical.fixtures, technical.fixture_plan, technical.validation = previous


class _GeometryBuffers(dict):
    """Directory interface used by the fixture XML writer."""

    def mkdir(self, *, parents, exist_ok):
        pass

    def __truediv__(self, name):
        return self.setdefault(name, BytesIO())


def _offline_plan(binding):
    arm = binding.parameters['arm']
    with _use_batch(arm):
        if arm == 'depth':
            fixtures = depth_fixtures.ext_plan(binding, 'preview')
        else:
            fixtures = technical.fixture_plan(binding, 'preview')
            for item in fixtures:
                geometry = _GeometryBuffers()
                technical.fixtures.write_geometry(item['case'], geometry)
                item['geometry'] = {name: sha256(stream.getvalue()).hexdigest()
                                    for name, stream in sorted(geometry.items())}
    return {'status': 'OFFLINE_PLAN', 'fixtures': fixtures,
            'smokes': technical.smoke_plan(binding, 'preview'),
            'implementation_sha256': binding.implementation,
            'technical_ready': False, 'simulation_started': False}


def _depth_gate_passes(binding, report, audit, purpose):
    try:
        run_id = report['run_id']
        if (not isinstance(run_id, str) or report['status'] != 'PASS' or audit['status'] != 'PASS'
                or report['purpose'] != purpose
                or report['implementation_sha256'] != binding.implementation
                or any(audit[key] != report[key] for key in
                       ('run_id', 'purpose', 'implementation_sha256', 'input_manifest_sha256', 'manifest_sha256'))):
            return False
        folder = technical.output_directory(binding, run_id, purpose)
        path = folder / 'manifest.json'
        manifest = technical.read(path)
        if (manifest['run_id'] != run_id or manifest['status'] != 'COMPLETED'
                or manifest['purpose'] != purpose
                or manifest['implementation_sha256'] != binding.implementation
                or manifest['input_manifest_sha256'] != audit['input_manifest_sha256']
                or technical.sha(path) != report['manifest_sha256']):
            return False
        _, inputs, _ = validation.run_context(binding, folder, manifest, purpose)
        return (technical.sha(inputs / 'manifest.json') == audit['input_manifest_sha256']
                and (purpose == 'fixture' or audit['input_manifest_sha256'] == binding.input_manifest_sha256))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _validate_depth_record(binding, run_id):
    report = depth_validate.validate_depth_run(binding, run_id, 'core')
    corrected.check(isinstance(report, dict) and report.get('run_id') == run_id
                    and _depth_gate_passes(binding, report, report.get(DEPTH_GATE), 'core'),
                    'A current depth_speed_cap_audit PASS is required to record this core run')
    return report


def _unchecked_gate(binding, batches, gates):
    if not gates:
        return None
    gates = sorted(gates)
    first = gates[0]
    for batch in batches:
        try:
            data = technical.read(batch)
        except (OSError, ValueError):
            return first
        reports = data.get('validations') if isinstance(data, dict) else None
        if not isinstance(reports, list) or not reports:
            return first
        for name in reports:
            if not isinstance(name, str):
                return first
            try:
                path = technical.project_path(name)
                if not path.is_relative_to(binding.workspace / 'validation_reports'):
                    return first
                report = technical.read(path)
            except (OSError, ValueError):
                return first
            for gate in gates:
                audit = report.get(gate) if isinstance(report, dict) else None
                if not isinstance(audit, dict) or audit.get('status') != 'PASS':
                    return gate
                if gate == DEPTH_GATE and binding.parameters['arm'] == 'depth':
                    purpose = 'fixture' if batch.is_relative_to(binding.workspace / 'technical') else 'smoke'
                    if not _depth_gate_passes(binding, report, audit, purpose):
                        return gate
    return None


def _preflight(base, binding, parent, fixture_id, smoke_id, ext_id=None):
    depth = binding.parameters['arm'] == 'depth'
    if depth:
        # Check the EX-02 evidence first: a parent-format READY must never be written while the
        # child receipt cannot follow (the parent refuses to replace an existing READY).
        if ext_id is None:
            return {'status': 'NOT_READY', 'missing': 'ext_id', 'simulation_started': False}
        try:
            _ext_evidence(binding, ext_id)
        except (OSError, ValueError, KeyError, TypeError) as error:
            return {'status': 'NOT_READY', 'missing': 'ext_evidence', 'reason': str(error),
                    'simulation_started': False}
    ready = binding.workspace / 'preflight_ready.json'
    if depth and ready.is_file():
        result = {'status': 'READY', 'parent_format': 'existing'}
    else:
        result = _preflight_parent_format(base, binding, parent, fixture_id, smoke_id)
    if depth and result.get('status') == 'READY':
        authorized = ext_authorization(base, binding, 'technical')
        with technical.record_helper().single_writer(authorized.workspace):
            technical.require_idle(authorized)
            result = dict(result, ext_ready=write_ext_ready(authorized, ext_id))
    return result


def _preflight_parent_format(base, binding, parent, fixture_id, smoke_id):
    batches = technical.batch_manifests(binding, fixture_id, smoke_id)
    gates = binding.parameters.get('acceptance_gates', {}).keys()
    added = gates - parent.parameters.get('acceptance_gates', {}).keys()
    missing = DEPTH_GATE if binding.parameters['arm'] == 'depth' and DEPTH_GATE not in gates else None
    missing = missing or _unchecked_gate(binding, batches, added)
    if missing:
        return {'status': 'NOT_READY', 'missing_gate': missing, 'simulation_started': False}
    if not all(path.is_file() for path in batches):
        with _use_batch(binding.parameters['arm']):
            return technical.prepare_ready(binding, fixture_id, smoke_id)
    binding = ext_authorization(base, binding, 'technical')
    with technical.record_helper().single_writer(binding.workspace):
        technical.require_idle(binding)
        missing = _unchecked_gate(binding, batches, added)
        if missing:
            return {'status': 'NOT_READY', 'missing_gate': missing, 'simulation_started': False}
        with _use_batch(binding.parameters['arm']):
            return technical.prepare_ready(binding, fixture_id, smoke_id)


EXT_READY_NAME = 'preflight_ext_ready.json'


def _ext_manifest_path(binding, ext_id):
    technical.output_directory(binding, ext_id, 'fixture')
    return technical.project_path(f"{technical.relative(binding.workspace)}/technical/{ext_id}/manifest.json")


def _ext_evidence(binding, ext_id):
    """Re-verify the EX-02 evidence batch; return {path: sha} of everything it rests on."""
    path = _ext_manifest_path(binding, ext_id)
    batch = technical.read(path)
    cases = depth_fixtures.EXT_CASES
    corrected.check(batch.get('kind') == 'ext_depth_evidence' and batch['status'] == 'COMPLETED'
                    and batch['purpose'] == 'fixture' and batch['run_id'] == ext_id
                    and batch['registration_id'] == binding.parameters['registration_id']
                    and batch['implementation_sha256'] == binding.implementation
                    and batch['depth_factory_sha256'] == technical.sha(Path(depth_fixtures.__file__))
                    and [row['case'] for row in batch['cases']] == list(cases)
                    and all(row['status'] == 'PASS' for row in batch['cases'])
                    and len(batch['validations']) == len(cases) - len(depth_fixtures.FAILURE_CASES),
                    'EX-02 evidence batch is incomplete or not bound to this version')
    files = {path: technical.sha(path)}
    names = batch['validations']
    successes = [row for row in batch['cases'] if row['case'] not in depth_fixtures.FAILURE_CASES]
    corrected.check(len(set(names)) == len(names) and len(names) == len(successes)
                    and [row.get('child_run_id') for row in batch['cases']]
                    == [f'{ext_id}_x{index:02d}' for index in range(1, len(cases) + 1)],
                    'EX-02 evidence batch is incomplete or not bound to this version')
    for name, row in zip(names, successes):
        report_path = technical.project_path(name)
        inputs = technical.output_directory(binding, row['child_run_id'], 'fixture').parent / 'fixture_inputs'
        corrected.check(technical.read(inputs / 'manifest.json').get('fixture_case') == row['case']
                        and technical.read(report_path).get('run_id') == row['child_run_id'],
                        'EX-02 validation report is not bound to its case')
        corrected.check(report_path.is_relative_to(binding.workspace / 'validation_reports'),
                        'Foreign EX-02 validation report path')
        report = technical.read(report_path)
        corrected.check(_depth_gate_passes(binding, report, report.get(DEPTH_GATE), 'fixture'),
                        'EX-02 evidence lacks a current depth_speed_cap_audit PASS')
        files[report_path] = technical.sha(report_path)
    return files


def write_ext_ready(binding, ext_id):
    """Child receipt: binds the parent-format READY to the EX-02 evidence batch. Never overwrites."""
    ready = binding.workspace / 'preflight_ready.json'
    corrected.check(ready.is_file(), 'Parent-format READY is required before the EX-02 receipt')
    target = binding.workspace / EXT_READY_NAME
    corrected.check(not target.exists(), 'EX-02 READY already exists; preserve before an authorized replacement')
    files = _ext_evidence(binding, ext_id)
    receipt = dict(status='READY', registration_id=binding.parameters['registration_id'], ext_batch_id=ext_id,
                   implementation_sha256=binding.implementation, ready_sha256=technical.sha(ready),
                   evidence_sha256={technical.relative(p): d for p, d in files.items()})
    technical.atomic_json(target, receipt)
    return receipt


def require_ext_ready(binding):
    """Re-verify the child receipt (depth arm only; other arms need none)."""
    if binding.parameters['arm'] != 'depth':
        return None
    target = binding.workspace / EXT_READY_NAME
    corrected.check(target.is_file(), 'Current EX-02 READY receipt is required')
    receipt = technical.read(target)
    ready = binding.workspace / 'preflight_ready.json'
    corrected.check(receipt.get('status') == 'READY' and ready.is_file()
                    and receipt['registration_id'] == binding.parameters['registration_id']
                    and receipt['implementation_sha256'] == binding.implementation
                    and receipt['ready_sha256'] == technical.sha(ready), 'EX-02 READY receipt is stale')
    files = _ext_evidence(binding, receipt['ext_batch_id'])
    corrected.check({technical.relative(p): d for p, d in files.items()} == receipt['evidence_sha256'],
                    'EX-02 evidence changed after the receipt')
    return receipt


def _check_write_paths(binding):
    # Parent helpers also use direct joins for locks, journals, and reports.
    for name in ('driver_logs', 'record_transactions', 'validation_reports', 'preflight',
                 'preflight_ready.json', 'preflight_ready.json.tmp', EXT_READY_NAME, 'technical', 'smoke', 'smoke/batches', 'runs'):
        technical.project_path(technical.relative(binding.workspace / name))
    for name in binding.parameters['record_files']:
        technical.project_path(name)


def _dispatch(args, parent_binding):
    corrected.check(parent_binding is not None, 'A parent binding is required for the extension gates')
    corrected.check(args.command != 'ext-fixture' or args.arm == 'depth', 'ext-fixture exists only for the depth arm')
    base = load_ext_binding(args.arm, parent_binding=parent_binding)
    _require_isolated(args.arm, base, parent_binding)
    command = args.command
    if command in ('fixture', 'ext-fixture', 'smoke', 'start-next', 'record', 'preflight'):
        require_parent_idle(parent_binding)
    binding = ext_technical_binding(base)
    if command == 'status':
        result = ops.status(binding)
        result['technical_extension_files'] = sorted(binding.implementation.keys() - base.implementation.keys())
        result['accepted_core_cells'] = len(technical.ledger_rows(binding))
        if args.arm == 'depth':
            # The parent-format READY alone does not allow start-next for the depth arm.
            try:
                require_ext_ready(binding)
                result['ext_ready'] = True
            except (OSError, ValueError, KeyError, TypeError):
                result['ext_ready'] = False
                if 'technical_ready' in result:
                    result['technical_ready'] = False
        return result
    if command == 'plan':
        return _offline_plan(binding)
    if command == 'plan-run':
        return ops.plan(binding, args.cell_id, args.run_id, args.purpose)
    if command == 'check':
        return ops.check_run(binding, args.run_id, args.purpose)

    _check_write_paths(binding)
    if command == 'validate':
        validate_run = depth_validate.validate_depth_run if args.arm == 'depth' else validation.validate_run
        return validate_run(binding, args.run_id, args.purpose)
    if command == 'preflight':
        return _preflight(base, binding, parent_binding, args.fixture_id, args.smoke_id,
                          getattr(args, 'ext_id', None))
    authorized = ext_authorization(base, binding, 'core' if command in ('start-next', 'record') else 'technical')
    if command == 'record':
        require_ext_ready(authorized)
        with _use_batch(args.arm, depth_validator=_validate_depth_record):
            return technical.record_core(authorized, args.run_id)

    run = executor_for(args.arm)

    def run_bound(*run_args, binding=None, **kwargs):
        if binding is not authorized:
            raise ValueError('Executor requires the authorized binding for this extension arm')
        return run(*run_args, binding=binding, **kwargs)

    with _use_executor(run_bound):
        require_parent_idle(parent_binding)
        if command == 'start-next':
            require_ext_ready(authorized)
            return technical.start_core(authorized, args.run_id)
        with _use_batch(args.arm):
            if command == 'ext-fixture':
                return depth_fixtures.execute_ext_batch(authorized, args.run_id)
            return technical.execute_batch(authorized, command, args.run_id)


def main(argv=None, *, parent_binding=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arm', required=True, choices=ARM_OVERRIDES)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status')
    commands.add_parser('plan')
    for action in ('plan-run', 'check', 'validate', 'fixture', 'ext-fixture', 'smoke', 'start-next', 'record'):
        sub = commands.add_parser(action)
        sub.add_argument('--run-id', required=True)
        if action == 'plan-run':
            sub.add_argument('--cell-id', required=True)
        if action in ('plan-run', 'check', 'validate'):
            purposes = ('core', 'smoke') if action == 'plan-run' else ('core', 'smoke', 'fixture')
            sub.add_argument('--purpose', choices=purposes, default='core')
    ready = commands.add_parser('preflight')
    ready.add_argument('--fixture-id', required=True)
    ready.add_argument('--smoke-id', required=True)
    ready.add_argument('--ext-id')
    args = parser.parse_args(argv)
    try:
        parent = corrected.load_binding() if parent_binding is None else parent_binding
        result = _dispatch(args, parent)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(2, f'{error}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result.get('status') in ('INVALID', 'NOT_READY', 'FAILED'))


if __name__ == '__main__':
    raise SystemExit(main())
