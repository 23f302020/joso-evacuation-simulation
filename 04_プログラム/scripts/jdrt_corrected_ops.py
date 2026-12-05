"""Operations for the corrected series. Offline binding does not grant execution."""
import argparse
import json

from scripts.jdrt_corrected_executor import prepare_run, run
from scripts.jdrt_corrected_run_validate import run_context, validate_run, verify_preflight_receipt
from scripts.jdrt_corrected_runtime import (
    ROOT, check, load_binding, output_directory, require_execution_authorization,
)
from scripts.jdrt_corrected_dynamic_inputs import read_json


def check_run(binding, run_id, purpose):
    folder = output_directory(binding, run_id, purpose)
    path = folder / 'manifest.json'
    if not path.is_file():
        raise FileNotFoundError(f'No corrected-series {purpose} run: {run_id}')
    manifest = read_json(path)
    if manifest.get('run_id') != run_id:
        raise ValueError('Run ID differs from manifest')
    run_context(binding, folder, manifest, purpose)
    return {'status': manifest['status'], 'run_id': run_id, 'purpose': purpose,
            'manifest_path': path.relative_to(ROOT).as_posix()}


def formal_registration_current(binding):
    record = binding.records / 'formal_registration.json'
    if not record.is_file():
        return False
    data = read_json(record)
    return (data.get('status') == 'REGISTERED_DYNAMIC_EXPERIMENT'
            and data.get('registration_id') == binding.parameters['registration_id']
            and data.get('implementation_sha256') == binding.implementation
            and data.get('config_sha256') == binding.parameter_sha256
            and data.get('input_manifest_sha256') == binding.input_manifest_sha256)


def status(binding):
    cells = binding.parameters['cells']
    categories = {
        'core': sorted((binding.workspace / 'runs').glob('*/manifest.json')),
        'smoke': sorted((binding.workspace / 'smoke').glob('*/manifest.json')),
        'fixture': sorted((binding.workspace / 'technical').glob('*/execution/manifest.json')),
    }
    for purpose, paths in categories.items():
        for path in paths:
            folder = path.parent
            run_id = folder.parent.name if purpose == 'fixture' else folder.name
            check_run(binding, run_id, purpose)
    receipt = binding.workspace / 'preflight_ready.json'
    checks = verify_preflight_receipt(read_json(receipt), binding) if receipt.is_file() else {}
    return {
        'status': 'CORRECTED_SERIES_BOUND',
        'series_id': binding.parameters['series_id'],
        'registered_cell_candidates': len(cells),
        'first_cell': cells[0]['cell_id'],
        'run_manifests': {kind: len(paths) for kind, paths in categories.items()},
        'formal_registration_record_present': formal_registration_current(binding),
        'technical_ready': bool(checks) and all(checks.values()),
        'simulation_authorized': binding.parameters['simulation_authorized'],
        'config_sha256': binding.parameter_sha256,
        'input_manifest_sha256': binding.input_manifest_sha256,
    }


def plan(binding, cell_id, run_id, purpose):
    cell, directory, options = prepare_run(binding, cell_id, run_id, purpose)
    envelope = {
        'registration_id': binding.parameters['registration_id'],
        'purpose': purpose,
        'parameter_path': binding.parameter_path.relative_to(ROOT).as_posix(),
        'input_directory': binding.inputs.relative_to(ROOT).as_posix(),
    }
    if purpose != 'fixture':
        run_context(binding, directory, envelope, purpose)
    return {
        'status': 'EXECUTION_PLAN', 'cell': cell, 'purpose': purpose,
        'run_directory': directory.relative_to(ROOT).as_posix(),
        'config_sha256': binding.parameter_sha256,
        'input_manifest_sha256': binding.input_manifest_sha256,
        'pedestrian_arguments': options, 'simulation_started': False,
    }


def start_next(binding, run_id):
    require_execution_authorization(binding)
    run_path = output_directory(binding, run_id, 'core')
    lock = binding.workspace / 'driver_logs' / 'writer.lock'
    lock.parent.mkdir(exist_ok=True)
    with lock.open('x', encoding='utf-8') as stream:
        stream.write(run_id + '\n')
    try:
        state = status(binding)
        check(state['formal_registration_record_present'] and state['technical_ready'],
              'Current formal registration and READY are required')
        cells = binding.parameters['cells']
        ledger = binding.records / 'cell_validation.jsonl'
        recorded = ([json.loads(line) for line in ledger.read_text(encoding='utf-8').splitlines()]
                    if ledger.is_file() else [])
        plan_ids = [cell['cell_id'] for cell in cells]
        check([row['cell_id'] for row in recorded] == plan_ids[:len(recorded)]
              and len({row['run_id'] for row in recorded}) == len(recorded)
              and all(row['registration_id'] == binding.parameters['registration_id']
                      and row['validation_status'] == 'PASS'
                      and row['implementation_sha256'] == binding.implementation
                      and row['input_manifest_sha256'] == binding.input_manifest_sha256 for row in recorded),
              'Invalid or out-of-order corrected-series cell ledger')
        recorded_runs = {row['run_id']: row['cell_id'] for row in recorded}
        run_files = list((binding.workspace / 'runs').glob('*/manifest.json'))
        observed = {}
        for path in run_files:
            manifest = read_json(path)
            check(manifest['status'] == 'COMPLETED', 'Unresolved corrected core run')
            observed[manifest['run_id']] = manifest['cell_id']
        check(observed == recorded_runs and not run_path.exists(),
              'Unrecorded corrected core run or reused run ID')
        check(len(recorded) < len(cells), 'All corrected-series cells are recorded')
        return run(cells[len(recorded)]['cell_id'], run_id, binding=binding)
    finally:
        lock.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status')
    for action in ('plan', 'check', 'start-next', 'validate'):
        sub = commands.add_parser(action)
        sub.add_argument('--run-id', required=True)
        if action == 'plan':
            sub.add_argument('--cell-id', required=True)
        if action != 'start-next':
            sub.add_argument('--purpose', choices=('core', 'smoke') if action == 'plan'
                             else ('core', 'smoke', 'fixture'), default='core')
    args = parser.parse_args()
    try:
        binding = load_binding()
        if args.command == 'status':
            result = status(binding)
        elif args.command == 'plan':
            result = plan(binding, args.cell_id, args.run_id, args.purpose)
        elif args.command == 'check':
            result = check_run(binding, args.run_id, args.purpose)
        elif args.command == 'validate':
            result = validate_run(binding, args.run_id, args.purpose)
        else:
            result = start_next(binding, args.run_id)
    except (KeyError, OSError, ValueError) as error:
        parser.exit(2, f'{error}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get('status') == 'INVALID' else 0


if __name__ == '__main__':
    raise SystemExit(main())

