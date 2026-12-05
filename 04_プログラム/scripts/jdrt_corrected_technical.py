"""Corrected-series fixture, smoke, preflight and recording operations."""
import argparse
from collections import Counter
from dataclasses import replace
from datetime import datetime
import importlib.util
import json
import math
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from scripts import jdrt_corrected_counterexamples as counter
from scripts import jdrt_corrected_fixtures as fixtures
from scripts import jdrt_corrected_ops as ops
from scripts import jdrt_corrected_run_validate as validation
from scripts.jdrt_corrected_executor import prepare_run, run
from scripts.jdrt_corrected_runtime import (
    ROOT, check, load_binding, output_directory, project_path, require_execution_authorization,
)
from scripts.jdrt_realtime_choice import atomic_json, sha, stamp
from scripts.jdrt_choice_toolchain import resolve_choice_toolchain

RECORD_HELPER = '.agents/skills/joso-jdrt-runner/scripts/realtime_choice_cell.py'
RECORD_NAMES = ('experiment_record.md', 'cell_progress.md', 'validation_summary.md',
                'execution_history.md', 'results_index.md', 'cell_validation.jsonl')
EXTENSION = (
    '04_プログラム/scripts/jdrt_corrected_fixtures.py',
    '04_プログラム/scripts/jdrt_corrected_counterexamples.py',
    '04_プログラム/scripts/jdrt_corrected_technical.py',
    counter.G4, RECORD_HELPER,
)


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def relative(path):
    return path.relative_to(ROOT).as_posix()


def record_helper():
    spec = importlib.util.spec_from_file_location('corrected_record_transaction', project_path(RECORD_HELPER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def technical_binding(base):
    check(ops.formal_registration_current(base), 'Corrected-series formal registration does not match')
    implementation = {**base.implementation, **{name: sha(project_path(name)) for name in EXTENSION}}
    cfg = dict(base.parameters, execution=dict(base.parameters['execution'], implementation_files=list(implementation)),
               record_files=[relative(base.records / name) for name in RECORD_NAMES])
    return replace(base, parameters=cfg, implementation=implementation,
                   evidence_sources=base.evidence_sources | implementation.keys())


def authorization(base, binding, purpose):
    check(purpose in ('technical', 'core'), 'Unknown execution authorization scope')
    path = binding.records / 'execution_authorization.json'
    check(path.is_file(), 'Corrected-series execution is disabled')
    receipt = read(path)
    check(receipt.get('registration_id') == binding.parameters['registration_id']
          and receipt.get('status') == 'AUTHORIZED'
          and receipt.get('formal_registration_sha256') == sha(base.records / 'formal_registration.json')
          and receipt.get('implementation_sha256') == binding.implementation
          and receipt.get('input_manifest_sha256') == binding.input_manifest_sha256
          and receipt.get('parameter_sha256') == binding.parameter_sha256
          and receipt.get('technical_enabled') is True
          and (purpose != 'core' or receipt.get('core_enabled') is True), 'Invalid corrected-series execution authorization')
    resolve_choice_toolchain(require_manifest=True)
    return replace(binding, parameters=dict(binding.parameters, simulation_authorized=True))


def smoke_cells(binding):
    cells = binding.parameters['cells']
    seed = binding.parameters['seeds'][0]
    first = [c for c in cells if c['seed'] == seed]
    keys = lambda rows: {(c['destination_policy'], c['demand_level'], c['scenario']) for c in rows}
    check(len(first) == len(keys(first)) and all(
        len(group) == len(first) and keys(group) == keys(first)
        for group in ([c for c in cells if c['seed'] == s] for s in binding.parameters['seeds'])),
        'Seed blocks do not have the same smoke condition coverage')
    return first


def fixture_plan(binding, suite_id):
    expected = validation.REQUIRED_FIXTURE_CASES
    if validation.squeeze_contract_present(binding.parameters):
        expected += (fixtures.CROSSING_CASE,)
    check(tuple(fixtures.CASES) == expected, 'Corrected fixture coverage differs from the registered contract')
    plan = []
    for i, case in enumerate(expected, 1):
        child = f'{suite_id}_c{i:02d}'
        directory = output_directory(binding, child, 'fixture')
        plan.append({'case': case, 'child_run_id': child, 'input_directory': relative(directory.parent / 'fixture_inputs')})
    return plan


def smoke_plan(binding, batch_id):
    return [dict(cell=c, run_id=f'{batch_id}_s{i:02d}',
                 output=relative(prepare_run(binding, c['cell_id'], f'{batch_id}_s{i:02d}', 'smoke')[1]))
            for i, c in enumerate(smoke_cells(binding), 1)]


def require_idle(binding):
    check(not any(read(path)['status'] == 'PREPARED'
                  for path in (binding.workspace / 'record_transactions').glob('*/journal.json')),
          'Unresolved recording transaction')
    check(not any(read(path)['status'] == 'RUNNING' for pattern in (
        'runs/*/manifest.json', 'smoke/*/manifest.json', 'technical/*/manifest.json',
        'technical/*/execution/manifest.json') for path in binding.workspace.glob(pattern)),
        'Corrected series already has an active or unresolved run')


def execute_batch(binding, kind, batch_id):
    require_execution_authorization(binding)
    check(kind in ('fixture', 'smoke'), 'Unknown technical batch purpose')
    root = binding.workspace / ('technical' if kind == 'fixture' else 'smoke')
    plan = fixture_plan(binding, batch_id) if kind == 'fixture' else smoke_plan(binding, batch_id)
    parent = root / (batch_id if kind == 'fixture' else 'batches' + '/' + batch_id)
    with record_helper().single_writer(binding.workspace):
        require_idle(binding)
        check(all(not (binding.workspace / 'technical' / item['child_run_id']).exists() if kind == 'fixture'
                  else not project_path(item['output']).exists() for item in plan), 'Reused technical run ID')
        parent.mkdir(parents=True)
        summary = dict(protocol=binding.parameters['protocol'], registration_id=binding.parameters['registration_id'],
                       status='RUNNING', run_id=batch_id, purpose=kind, started_at_jst=stamp(),
                       research_adoption_permitted=False, implementation_sha256=binding.implementation,
                       cases=[], validations=[])
        if kind == 'fixture':
            # Frozen geometry/evaluator reference and exact corrected adapter are both bound.
            summary['factory_sha256'] = sha(Path(fixtures.reference.__file__))
            summary['corrected_factory_sha256'] = sha(Path(fixtures.__file__))
        atomic_json(parent / 'manifest.json', summary)
        try:
            for item in plan:
                if kind == 'fixture':
                    child, case = item['child_run_id'], item['case']
                    inputs = fixtures.prepare(case, child, binding)
                    result = run('fixture_' + case, child, 'fixture', fixture_directory=inputs, binding=binding)
                    reviewed = fixtures.reference.evaluate(case, inputs.parent / 'execution', result)
                    check(reviewed['status'] == 'PASS', f'Fixture failed: {case}')
                    summary['cases'].append(dict(reviewed, child_run_id=child))
                else:
                    child = item['run_id']
                    run(item['cell']['cell_id'], child, 'smoke', binding=binding)
                proof = validation.validate_run(binding, child, kind)
                check(proof['status'] == 'PASS' and proof['core_adoption_permitted'] is False,
                      f'Independent {kind} validation failed: {child}')
                summary['validations'].append(proof['validation_report'])
                atomic_json(parent / 'manifest.json', summary)
            summary.update(status='COMPLETED', finished_at_jst=stamp())
        except BaseException as error:
            summary.update(status='FAILED', finished_at_jst=stamp(), error=str(error))
            raise
        finally:
            atomic_json(parent / 'manifest.json', summary)
    return summary


def bind_run(binding, proof, purpose, files):
    directory = output_directory(binding, proof['run_id'], purpose)
    manifest_path = directory / 'manifest.json'
    check(sha(manifest_path) == proof['manifest_sha256'], 'Run manifest changed after validation')
    manifest = read(manifest_path)
    parameter, inputs, _ = validation.run_context(binding, directory, manifest, purpose)
    expected = {manifest_path: proof['manifest_sha256'], parameter: manifest['parameter_sha256'],
                inputs / 'manifest.json': manifest['input_manifest_sha256']}
    for name, digest in manifest['output_sha256'].items():
        check(Path(name).name == name, 'Run artifact path escapes its directory')
        expected[directory / name] = digest
    expected.update({directory / 'implementation' / name: digest for name, digest in binding.implementation.items()})
    inputs_manifest = read(inputs / 'manifest.json')
    expected.update({inputs / name: digest for name, digest in inputs_manifest['artifacts'].items()})
    expected.update({project_path(name): digest for name, digest in inputs_manifest['source_sha256'].items()})
    for path, digest in expected.items():
        check(sha(project_path(relative(path))) == digest and files.get(path, digest) == digest,
              f'Run evidence differs: {path}')
    files.update(expected)
    return manifest


def proof_pass(proof, purpose):
    return (proof['status'] == 'PASS' and proof['purpose'] == purpose
            and proof['core_adoption_permitted'] is (purpose == 'core')
            and not proof['historical_diagnostic'] and bool(proof['checks'])
            and all(value is True for value in proof['checks'].values())
            and set(proof['components']) == validation.RUN_COMPONENTS
            and all(c['status'] == 'PASS' for c in proof['components'].values()))


def batch_manifests(binding, fixture_id, smoke_id):
    output_directory(binding, fixture_id, 'fixture')
    output_directory(binding, smoke_id, 'smoke')
    return (project_path(f"{relative(binding.workspace)}/technical/{fixture_id}/manifest.json"),
            project_path(f"{relative(binding.workspace)}/smoke/batches/{smoke_id}/manifest.json"))


def prepare_ready(binding, fixture_id, smoke_id):
    fixture_path, smoke_path = batch_manifests(binding, fixture_id, smoke_id)
    unit_path = binding.records / 'technical_workflow_unit.json'
    input_path = binding.records / 'runtime_binding_validation.json'
    queue = (fixture_path, smoke_path, unit_path, input_path)
    missing = [relative(p) for p in queue if not p.is_file()]
    if missing:
        return {'status': 'NOT_READY', 'missing': missing, 'simulation_started': False}
    require_execution_authorization(binding)
    fixture, smoke, unit, input_proof = map(read, queue)
    for kind, batch in (('fixture', fixture), ('smoke', smoke)):
        check(batch['registration_id'] == binding.parameters['registration_id']
              and batch['status'] == 'COMPLETED' and batch['purpose'] == kind
              and batch['implementation_sha256'] == binding.implementation,
              f'{kind} batch is not independently bound to this version')
    check(fixture['corrected_factory_sha256'] == sha(Path(fixtures.__file__))
          and [row['case'] for row in fixture['cases']] == list(fixtures.CASES),
          'Incomplete corrected fixture suite')
    check(input_proof['status'] == unit['status'] == 'PASS'
          and input_proof['input_manifest_sha256'] == binding.input_manifest_sha256
          and unit['implementation_sha256'] == binding.implementation
          and all(input_proof['checks'].values()), 'Offline proof is stale or failed')

    files = {p: sha(p) for p in queue}
    all_proofs, manifests = {}, {}
    for kind, batch in (('fixture', fixture), ('smoke', smoke)):
        paths = [project_path(name) for name in batch['validations']]
        check(all(p.is_relative_to(binding.workspace / 'validation_reports') for p in paths),
              'Foreign run validator report path')
        reports = [read(p) for p in paths]
        files.update({p: sha(p) for p in paths})
        check(all(proof_pass(p, kind) and p['implementation_sha256'] == binding.implementation for p in reports),
              f'Invalid independent {kind} result')
        all_proofs[kind] = reports
        manifests[kind] = [bind_run(binding, p, kind, files) for p in reports]
    check([m['run_id'] for m in manifests['fixture']] == [r['child_run_id'] for r in fixture['cases']]
          and [m['cell_id'] for m in manifests['smoke']] == [c['cell_id'] for c in smoke_cells(binding)],
          'Fixture or smoke condition coverage differs')
    current = validation.runtime_fingerprint()
    check(current.get('toolchain_manifest_sha256')
          and all(p['runtime_sha256'] == current for group in all_proofs.values() for p in group),
          'Native runtime differs from the validated suite')

    types = Counter()
    reserve = 0
    for m in manifests['smoke']:
        directory = output_directory(binding, m['run_id'], 'smoke')
        with (directory / 'person_results.csv').open(encoding='utf-8') as f:
            cohort = sum(1 for _ in f) - 1
        check(cohort > 0 and m['end_sec'] > 0, 'Missing smoke storage measurements')
        size = sum(p.stat().st_size for p in directory.rglob('*') if p.is_file())
        scale = binding.input_manifest['people'] / cohort * binding.parameters['simulation']['duration_sec'] / m['end_sec']
        reserve = max(reserve, math.ceil(size * scale * 4))
        types[m['cell_id']] += 1
    reserve += 5 * 1024 ** 3
    check(all(n == 1 for n in types.values()) and reserve > 5 * 1024 ** 3, 'Missing storage sample')
    free = shutil.disk_usage(binding.workspace).free
    check(free >= reserve, 'Insufficient rolling one-run storage reserve')
    counter_report = counter.prove(binding.workspace / 'technical', fixture, all_proofs['fixture'], files)
    check(counter_report['status'] == 'PASS', 'Native pedestrian counterexamples did not pass')
    helper = record_helper()
    try:
        with helper.single_writer(binding.workspace):
            raise ValueError('Preflight must hold the writer lock')
    except FileExistsError:
        pass
    attempt = binding.workspace / 'preflight' / datetime.now().strftime('%Y%m%dT%H%M%S%f')
    attempt.mkdir(parents=True)
    storage_path, counter_path = attempt / 'storage.json', attempt / 'counterexamples.json'
    atomic_json(storage_path, dict(status='PASS', writer_checks_pass=True, one_run_reserve_bytes=reserve,
                                  free_bytes=free, implementation_sha256=binding.implementation,
                                  parameter_sha256=binding.parameter_sha256))
    atomic_json(counter_path, counter_report)
    files.update({p: sha(p) for p in (storage_path, counter_path)})
    evidence = {'input': relative(input_path), 'unit': relative(unit_path), 'storage': relative(storage_path),
                'fixture_manifest': relative(fixture_path), 'fixture_validations': fixture['validations'],
                'smoke_validations': smoke['validations'], 'counterexamples': relative(counter_path)}
    gate_names = set(binding.parameters['acceptance_gates']) | {'unit_tests', 'six_file_record_transaction',
                                                               'storage_and_single_writer'}
    receipt = dict(status='READY', protocol=binding.parameters['protocol'], registration_id=binding.parameters['registration_id'],
                   created_at_jst=stamp(), parameter_sha256=binding.parameter_sha256,
                   input_manifest_sha256=binding.input_manifest_sha256, implementation_sha256=binding.implementation,
                   runtime_sha256=current, verifier_dependencies=validation.verifier_dependencies(),
                   checks=dict.fromkeys(sorted(gate_names), True), evidence=evidence,
                   evidence_sha256={relative(p): digest for p,digest in files.items()})
    checks = validation.verify_preflight_receipt(receipt, binding)
    receipt['independent_receipt_checks'] = checks
    if not checks or not all(checks.values()):
        receipt['status'] = 'NOT_READY'
    atomic_json(attempt / 'receipt.json', receipt)
    if receipt['status'] == 'READY':
        target = binding.workspace / 'preflight_ready.json'
        check(not target.exists(), 'READY already exists; preserve before an authorized replacement')
        atomic_json(target, receipt)
    return receipt


def ledger_rows(binding):
    path = binding.records / RECORD_NAMES[-1]
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.is_file() else []


def accepted_prefix(binding, rows):
    ids = [c['cell_id'] for c in binding.parameters['cells']]
    check([r['cell_id'] for r in rows] == ids[:len(rows)] and len({r['run_id'] for r in rows}) == len(rows)
          and all(r['registration_id'] == binding.parameters['registration_id']
                  and r['protocol'] == binding.parameters['protocol'] and r['purpose'] == 'core'
                  and r['validation_status'] == 'PASS' and r['implementation_sha256'] == binding.implementation
                  and r['input_manifest_sha256'] == binding.input_manifest_sha256 for r in rows), 'Foreign or out-of-order core record')
    return ids


def record_core(binding, run_id):
    helper = record_helper()
    with helper.single_writer(binding.workspace):
        require_idle(binding)
        proof = validation.validate_run(binding, run_id)
        check(proof_pass(proof, 'core') and proof['checks'].get('core_preflight_provenance') is True,
              'Only independently validated core cells may be recorded')
        files = {}
        m = bind_run(binding, proof, 'core', files)
        rows = ledger_rows(binding)
        ordered = accepted_prefix(binding, rows)
        prior = next((row for row in rows if row['run_id'] == run_id), None)
        check(proof['implementation_sha256'] == binding.implementation
              and proof['input_manifest_sha256'] == binding.input_manifest_sha256
              and (prior['cell_id'] if prior else ordered[len(rows)] if len(rows) < len(ordered) else None) == m['cell_id'],
              'Core record does not match the next registered cell or its recorded identity')
        proof_path = project_path(proof['validation_report'])
        entry = {k: m[k] for k in ('registration_id','protocol','purpose','run_id','cell_id','scenario','seed',
                                   'implementation_sha256','input_manifest_sha256')}
        entry.update(validation_status='PASS', manifest_sha256=proof['manifest_sha256'],
                     validation_report=proof['validation_report'], validation_report_sha256=sha(proof_path), recorded_at_jst=stamp())
        return helper.record_six_files(ROOT, binding.parameters, entry,
                                      f"{run_id} {m['cell_id']} 独立検証PASS", already_locked=True)


def start_core(binding, run_id):
    require_execution_authorization(binding)
    folder = output_directory(binding, run_id, 'core')
    with record_helper().single_writer(binding.workspace):
        require_idle(binding)
        ready = read(binding.workspace / 'preflight_ready.json')
        checks = validation.verify_preflight_receipt(ready, binding)
        check(checks and all(checks.values()), 'Current corrected-series READY is required')
        storage = read(project_path(ready['evidence']['storage']))
        check(shutil.disk_usage(binding.workspace).free >= storage['one_run_reserve_bytes'], 'Insufficient rolling storage reserve')
        rows = ledger_rows(binding)
        ordered = accepted_prefix(binding, rows)
        observed = {}
        for path in (binding.workspace/'runs').glob('*/manifest.json'):
            m = read(path)
            validation.run_context(binding, path.parent, m, 'core')
            check(m['status'] == 'COMPLETED' and m['run_id'] == path.parent.name, 'Unresolved core run')
            observed[m['run_id']] = (m['cell_id'], sha(path))
        check(observed == {r['run_id']:(r['cell_id'],r['manifest_sha256']) for r in rows},
              'Completed unrecorded core run or changed accepted run')
        check(not folder.exists() and len(rows) < len(ordered), 'Run ID used or series complete')
        return run(ordered[len(rows)], run_id, binding=binding)


def offline_plan(binding):
    with TemporaryDirectory(prefix='corrected-geometry-') as temp:
        plan = fixture_plan(binding, 'preview')
        for item in plan:
            directory = Path(temp) / item['child_run_id']
            fixtures.write_geometry(item['case'], directory)
            item['geometry'] = {p.name: sha(p) for p in sorted(directory.iterdir())}
    return {'status': 'OFFLINE_PLAN', 'fixtures': plan, 'smokes': smoke_plan(binding, 'preview'),
            'implementation_sha256': binding.implementation, 'technical_ready': False, 'simulation_started': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='command', required=True)
    subs.add_parser('plan')
    subs.add_parser('status')
    for command in ('fixture', 'smoke', 'start-next', 'record'):
        subs.add_parser(command).add_argument('--run-id', required=True)
    ready = subs.add_parser('preflight')
    ready.add_argument('--fixture-id', required=True)
    ready.add_argument('--smoke-id', required=True)
    args = parser.parse_args()
    try:
        base = load_binding()
        binding = technical_binding(base)
        if args.command == 'plan':
            result = offline_plan(binding)
        elif args.command == 'status':
            result = ops.status(binding)
            result['formal_registration_record_present'] = ops.formal_registration_current(base)
            result['technical_extension_files'] = sorted(set(binding.implementation) - set(base.implementation))
            result['accepted_core_cells'] = len(ledger_rows(binding))
        elif args.command == 'record':
            result = record_core(binding, args.run_id)
        elif args.command == 'preflight':
            # No native runtime lookup is needed to diagnose missing current evidence.
            required = batch_manifests(binding, args.fixture_id, args.smoke_id)
            if not all(p.is_file() for p in required):
                result = prepare_ready(binding, args.fixture_id, args.smoke_id)
            else:
                binding = authorization(base, binding, 'technical')
                with record_helper().single_writer(binding.workspace):
                    require_idle(binding)
                    result = prepare_ready(binding, args.fixture_id, args.smoke_id)
        else:
            binding = authorization(base, binding, 'core' if args.command == 'start-next' else 'technical')
            result = start_core(binding, args.run_id) if args.command == 'start-next' else execute_batch(
                binding, args.command, args.run_id)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        parser.exit(2, str(exc) + '\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result.get('status') in ('INVALID', 'NOT_READY', 'FAILED'))


if __name__ == '__main__':
    raise SystemExit(main())

