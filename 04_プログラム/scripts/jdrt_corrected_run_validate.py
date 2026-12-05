"""Corrected-series run validation using the v7 independent observation audits."""
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from scripts.jdrt_corrected_runtime import ROOT, output_directory, project_path
from scripts.jdrt_realtime_choice_validate import (
    REQUIRED_FIXTURE_CASES, RUN_COMPONENTS, audit_actor_stream, audit_candidates,
    audit_fixture_timing, audit_movement_events, audit_native_logs, audit_person_tables,
    audit_road_snapshots, file_sha, native_braking_settings, runtime_fingerprint,
    squeeze_contract_present, verifier_dependencies,
)


def run_context(binding, folder, manifest, purpose):
    """Resolve a run's references in its own series before opening run inputs."""
    param = project_path(manifest['parameter_path'])
    inputs = project_path(manifest['input_directory'])
    if (manifest.get('registration_id') != binding.parameters['registration_id']
            or manifest.get('purpose') != purpose):
        raise ValueError('Run belongs to another series or purpose')
    if purpose == 'fixture':
        expected = folder.parent / 'fixture_inputs'
        if inputs != expected or param != expected / 'fixture_parameters.json':
            raise ValueError('Unbound corrected fixture paths')
        cfg = json.loads(param.read_text(encoding='utf-8'))
    else:
        if param != binding.parameter_path or inputs != binding.inputs:
            raise ValueError('Unbound corrected run paths')
        cfg = binding.parameters
    return param, inputs, cfg


def verify_preflight_receipt(receipt, binding):
    """Recheck immutable prerequisite evidence at start and formal acceptance."""
    cfg = binding.parameters
    checks = {}
    required = set(cfg.get('acceptance_gates', {})) | {'unit_tests', 'six_file_record_transaction', 'storage_and_single_writer'}
    checks['required_nonempty_READY_checks'] = (bool(cfg.get('acceptance_gates'))
        and receipt.get('status') == 'READY' and receipt.get('protocol') == cfg['protocol']
        and receipt.get('registration_id') == cfg['registration_id']
        and required <= set(receipt.get('checks', {}))
        and all(value is True for value in receipt.get('checks', {}).values()))
    if not checks['required_nonempty_READY_checks']:
        return checks
    try:
        implementation = {name: file_sha(ROOT / name) for name in cfg['execution']['implementation_files']}
        inputs = ROOT / cfg['workspace'] / cfg['input_directory']
        checks['current_metadata'] = (receipt['parameter_sha256'] == file_sha(binding.parameter_path)
            and bool(receipt['runtime_sha256'].get('toolchain_manifest_sha256'))
            and receipt['input_manifest_sha256'] == file_sha(inputs / 'manifest.json')
            and receipt['implementation_sha256'] == implementation
            and receipt['runtime_sha256'] == runtime_fingerprint()
            and receipt['verifier_dependencies'] == verifier_dependencies())
        evidence, hashes = receipt['evidence'], receipt['evidence_sha256']
        checks['primary_evidence_nonempty_and_current'] = (bool(hashes)
            and all((ROOT / name).resolve().is_relative_to(binding.workspace)
                    or (ROOT / name).resolve().is_relative_to(binding.records)
                    or (ROOT / name).resolve().is_relative_to(ROOT)
                    and name in binding.evidence_sources for name in hashes)
            and all(file_sha(ROOT / name) == expected for name, expected in hashes.items()))
        labels = {'input', 'unit', 'storage', 'fixture_manifest', 'fixture_validations', 'smoke_validations', 'counterexamples'}
        checks['evidence_schema'] = set(evidence) == labels
        paths = [evidence[key] for key in ('input', 'unit', 'storage', 'fixture_manifest', 'counterexamples')]
        paths += evidence['fixture_validations'] + evidence['smoke_validations']
        checks['all_receipts_bound'] = (all(name in hashes for name in paths)
            and all((ROOT / name).resolve().is_relative_to(binding.workspace)
                    or (ROOT / name).resolve().is_relative_to(binding.records) for name in paths))
        def read(name):
            if name not in hashes:
                raise ValueError('Unbound prerequisite receipt')
            return json.loads((ROOT / name).read_text(encoding='utf-8'))
        input_proof, unit, storage = (read(evidence[key]) for key in ('input', 'unit', 'storage'))
        checks['independent_input_PASS'] = (input_proof['status'] == 'PASS' and bool(input_proof['checks'])
            and all(v is True for v in input_proof['checks'].values())
            and input_proof['input_manifest_sha256'] == receipt['input_manifest_sha256']
            and input_proof['registration_id'] == cfg['registration_id']
            and input_proof['validator_sha256'] == file_sha(Path(__file__)))
        checks['unit_and_record_transaction_PASS'] = (unit['status'] == 'PASS' and unit['tests_run'] > 0
            and unit['tests_run'] == len(unit['test_ids']) and not unit['skipped']
            and unit['implementation_sha256'] == implementation
            and bool(unit['test_source_sha256'])
            and all(file_sha(ROOT / name) == expected for name, expected in unit['test_source_sha256'].items())
            and any('.SixFileRecordContracts.' in name for name in unit['test_ids'])
            and any('.LifecycleContracts.' in name for name in unit['test_ids']))
        checks['storage_and_writer_proof_PASS'] = (storage['status'] == 'PASS'
            and storage['implementation_sha256'] == implementation
            and storage['parameter_sha256'] == receipt['parameter_sha256']
            and storage['one_run_reserve_bytes'] > 0 and storage['writer_checks_pass'] is True
            and storage['free_bytes'] >= storage['one_run_reserve_bytes'])
        fixture = read(evidence['fixture_manifest'])
        fixture_case_names = REQUIRED_FIXTURE_CASES
        if squeeze_contract_present(cfg):
            fixture_case_names += ('pedestrian_crossing_blocked_by_minor_left',)
        checks['complete_native_fixture_suite'] = (fixture['status'] == 'COMPLETED'
            and fixture['research_adoption_permitted'] is False
            and [r['case'] for r in fixture['cases']] == list(fixture_case_names)
            and all(r['status'] == 'PASS' for r in fixture['cases'])
            and fixture['factory_sha256'] == file_sha(ROOT / '04_プログラム/scripts/jdrt_choice_fixtures.py'))
        validations = [read(path) for path in evidence['fixture_validations']]
        expected = {r['child_run_id'] for r in fixture['cases']}
        def technical_proof(v, purpose):
            return (v['status'] == 'PASS' and v['purpose'] == purpose
                and v['core_adoption_permitted'] is False and not v['historical_diagnostic']
                and v['implementation_sha256'] == implementation and bool(v['checks'])
                and all(x is True for x in v['checks'].values())
                and set(v['components']) == RUN_COMPONENTS
                and v['runtime_sha256'] == receipt['runtime_sha256']
                and v['verifier_dependencies'] == receipt['verifier_dependencies']
                and all(c['status'] == 'PASS' for c in v['components'].values()))
        def bound_manifest(v, purpose):
            directory = (ROOT / cfg['workspace'] / 'technical' / v['run_id'] / 'execution' if purpose == 'fixture'
                         else ROOT / cfg['workspace'] / 'smoke' / v['run_id'])
            mp = directory / 'manifest.json'
            if hashes.get(mp.relative_to(ROOT).as_posix()) != v['manifest_sha256']:
                raise ValueError('Technical manifest not bound')
            m = json.loads(mp.read_text(encoding='utf-8'))
            required = {mp: v['manifest_sha256'], ROOT / m['parameter_path']: m['parameter_sha256'],
                        ROOT / m['input_directory'] / 'manifest.json': m['input_manifest_sha256']}
            required.update({directory / name: value for name, value in m['output_sha256'].items()})
            required.update({directory / 'implementation' / name: value for name, value in m['implementation_sha256'].items()})
            im = json.loads((ROOT / m['input_directory'] / 'manifest.json').read_text(encoding='utf-8'))
            required.update({ROOT / m['input_directory'] / name: value for name, value in im['artifacts'].items()})
            required.update({ROOT / name: value for name, value in im['source_sha256'].items()})
            if (m.get('registration_id') != cfg['registration_id'] or m['purpose'] != purpose
                    or m['status'] != 'COMPLETED' or m['implementation_sha256'] != implementation
                    or any(hashes.get(path.relative_to(ROOT).as_posix()) != value for path, value in required.items())):
                raise ValueError('Technical primary source chain not bound')
            return m
        fixture_cases = {r['child_run_id']: r['case'] for r in fixture['cases']}
        checks['fixture_primary_manifest_roles'] = all(bound_manifest(v, 'fixture')['fixture_case'] == fixture_cases[v['run_id']]
                                                      for v in validations)
        checks['current_fixture_independent_PASS'] = (len(validations) == len(expected)
            and {v['run_id'] for v in validations} == expected
            and all(technical_proof(v, 'fixture') for v in validations))
        if squeeze_contract_present(cfg):
            crossing = [v['components']['native_fixture_boundaries'] for v in validations
                        if fixture_cases.get(v['run_id']) == 'pedestrian_crossing_blocked_by_minor_left']
            checks['current_crossing_independent_PASS'] = (
                len(crossing) == 1 and crossing[0].get('applicable') is True
                and bool(crossing[0].get('checks'))
                and all(value is True for value in crossing[0]['checks'].values()))
        counter = read(evidence['counterexamples'])
        squeeze_counterexamples = {'v7_jam_argument_changed', 'v7_jam_argument_missing', 'v7_jammed_warning'}
        checks['current_counterexamples_PASS'] = (counter['status'] == 'PASS'
            and (not squeeze_contract_present(cfg)
                 or squeeze_counterexamples <= {row.get('case') for row in counter['counterexamples']})
            and counter['suite'] == fixture['run_id'] and counter['historical_diagnostic'] is False
            and counter['primary_outputs_unchanged'] is True and bool(counter['counterexamples'])
            and all(row['pass'] is True for row in counter['counterexamples'])
            and counter['validator_sha256'] == file_sha(Path(__file__))
            and counter['test_sha256'] == file_sha(ROOT / '06_研究結果/jdrt/goal_20261017/G4_正式検証器_表会計候補試験.py')
            and len(counter['fixture_components']) == len(expected)
            and {v['run_id'] for v in counter['fixture_components']} == expected
            and all(v['implementation_sha256'] == implementation and not v['historical_diagnostic']
                    and bool(v['checks']) and all(x is True for x in v['checks'].values())
                    and set(v['components']) == RUN_COMPONENTS
                    and all(c['status'] == 'PASS' for c in v['components'].values())
                    for v in counter['fixture_components']))
        smokes = [read(path) for path in evidence['smoke_validations']]
        expected_cells = {c['cell_id'] for c in cfg['cells'] if c['seed'] == cfg['seeds'][0]}
        smoke_cells = []
        for v in smokes:
            m = bound_manifest(v, 'smoke')
            smoke_cells.append(m['cell_id'])
        checks['all_registered_smoke_settings_PASS'] = (len(smoke_cells) == len(expected_cells)
            and set(smoke_cells) == expected_cells and all(technical_proof(v, 'smoke')
                and v['parameter_sha256'] == receipt['parameter_sha256']
                and v['input_manifest_sha256'] == receipt['input_manifest_sha256'] for v in smokes))
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        checks['evidence_readable_and_complete'] = False
    return {key: bool(value) for key, value in checks.items()}


def audit_run_tables(binding, run_id, purpose='core', require_current=True):
    """Partial integration entrypoint. Never authorizes core adoption or READY.

    Historical mode is restricted to technical runs. It verifies their original
    archives but explicitly does not claim they match the current implementation.
    """
    canonical = binding.parameters
    if purpose not in ('core', 'smoke', 'fixture') or Path(run_id).name != run_id or run_id in ('', '.', '..'):
        raise ValueError('Invalid purpose/run ID')
    if purpose == 'core' and not require_current:
        raise ValueError('Historical diagnostics cannot validate research core')
    workspace = binding.workspace
    folder = output_directory(binding, run_id, purpose)
    if not (folder / 'manifest.json').is_file():
        raise FileNotFoundError(f'No corrected-series {purpose} run: {run_id}')
    checks, components, fingerprints = {}, {}, {}
    report = {'run_id': run_id, 'purpose': purpose, 'scope': 'partial_run_tables_not_formal_acceptance',
              'at_jst': datetime.now(timezone(timedelta(hours=9))).isoformat(),
              'core_adoption_permitted': False, 'technical_ready': False,
              'historical_diagnostic': not require_current, 'validator_sha256': file_sha(Path(__file__)),
              'verifier_dependencies': verifier_dependencies(),
              'pending': ['formal_adoption_and_preflight_transaction', 'current_complete_suite_and_all14_smokes']}
    try:
        manifest_path = folder / 'manifest.json'
        fingerprints[manifest_path] = file_sha(manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        report.update(manifest_sha256=fingerprints[manifest_path], parameter_sha256=manifest['parameter_sha256'],
                      input_manifest_sha256=manifest['input_manifest_sha256'],
                      implementation_sha256=manifest['implementation_sha256'], runtime_sha256=manifest.get('runtime_sha256'))
        checks['native_command_and_direct_observation_contract'] = native_braking_settings(manifest) is not None
        parameter, inputs, cfg = run_context(binding, folder, manifest, purpose)
        source = json.loads((inputs / 'manifest.json').read_text(encoding='utf-8'))
        fingerprints[parameter] = manifest['parameter_sha256']
        fingerprints[inputs / 'manifest.json'] = manifest['input_manifest_sha256']
        checks['terminal_completed_identity'] = (manifest['status'] == 'COMPLETED'
            and manifest['run_id'] == run_id and manifest['purpose'] == purpose
            and 'error' not in manifest and 'connection_close_error' not in manifest)
        checks['protocol_config_input_identity'] = (
            cfg['protocol'] == source['protocol'] == manifest['protocol']
            and cfg['registration_id'] == source['registration_id'] == manifest['registration_id'] == canonical['registration_id']
            and cfg['native_diagnostic_observation_contract'] == source['native_diagnostic_observation_contract']
                == manifest['native_diagnostic_observation_contract'] == canonical['native_diagnostic_observation_contract']
            and cfg['workspace'] == canonical['workspace']
            and manifest['execution_contract'] == cfg['execution'] == canonical['execution'])
        if purpose == 'fixture':
            checks['isolated_technical_fixture'] = (inputs == workspace / 'technical' / run_id / 'fixture_inputs'
                and parameter == inputs / 'fixture_parameters.json'
                and manifest['protocol'] == 'realtime_choice_fixture_v1'
                and source['research_adoption_permitted'] is manifest['research_adoption_permitted'] is False)
        else:
            checks['registered_config_and_input'] = (parameter == binding.parameter_path
                and inputs == workspace / canonical['input_directory']
                and manifest['protocol'] == canonical['protocol'])
        cells = [c for c in cfg['cells'] if c['cell_id'] == manifest['cell_id']]
        checks['registered_cell'] = len(cells) == 1 and all(manifest[k] == value for k, value in cells[0].items())
        checks['registered_clocks'] = (manifest['step_sec'] == cfg['simulation']['step_sec']
            and manifest['snapshot_sec'] == cfg['simulation']['snapshot_sec']
            and manifest['end_sec'] > 0 and manifest['end_sec'] % manifest['step_sec'] == 0
            and (purpose == 'smoke' or manifest['end_sec'] == cfg['simulation']['duration_sec']))
        required = {'actor_observations.csv.gz', 'candidates.csv.gz', 'common_realization.csv',
                    'dispatch_cycles.csv.gz', 'edge_observations.csv.gz', 'events.jsonl',
                    'facility_results.csv', 'person_results.csv', 'progress.json', 'request_results.csv',
                    'snapshot_actor_observations.csv.gz', 'sumo.log', 'sumo_errors.log',
                    'transitions.csv.gz', 'tripinfo.xml', 'types.rou.xml', 'vehicle_results.csv'}
        if purpose == 'core':
            required.add('preflight_ready.json')
            receipt_path = folder / 'preflight_ready.json'
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            report['core_preflight'] = verify_preflight_receipt(receipt, binding)
            checks['core_preflight_provenance'] = (bool(report['core_preflight'])
                and all(report['core_preflight'].values())
                and file_sha(receipt_path) == manifest['preflight_ready_sha256']
                and receipt['runtime_sha256'] == manifest['runtime_sha256']
                and datetime.fromisoformat(receipt['created_at_jst']) <= datetime.fromisoformat(manifest['started_at_jst']))
        checks['complete_output_file_set'] = (set(manifest['output_sha256']) == required
            and {p.name for p in folder.iterdir() if p.is_file()} == required | {'manifest.json'})
        for name, expected in manifest['output_sha256'].items():
            if Path(name).name != name:
                raise ValueError('Output name escapes run directory')
            fingerprints[folder / name] = expected
        checks['common_implementation_set'] = (set(manifest['implementation_sha256'])
            == set(manifest['implementation_archive_sha256']) == set(canonical['execution']['implementation_files']))
        for name, expected in manifest['implementation_sha256'].items():
            fingerprints[folder / 'implementation' / name] = expected
            if require_current:
                fingerprints[ROOT / name] = expected
        checks['implementation_archives_match_manifest'] = manifest['implementation_archive_sha256'] == manifest['implementation_sha256']
        for name, expected in source['source_sha256'].items():
            original = ROOT / name
            # The suite archives its exact factory before generating any case.
            # Historical diagnostics may read that byte-identical source only;
            # current/READY and all research sources still require current bytes.
            if (not require_current and purpose == 'fixture'
                    and name == '04_プログラム/scripts/jdrt_choice_fixtures.py'
                    and file_sha(original) != expected):
                parent = re.fullmatch(r'(.+)_c[0-9]{2}', run_id)
                archived = workspace / 'technical' / parent[1] / 'factory.py' if parent else None
                if archived is not None and archived.is_file() and file_sha(archived) == expected:
                    fingerprints[archived] = expected
                    report.setdefault('historical_source_archives', {})[name] = archived.relative_to(ROOT).as_posix()
                    continue
            fingerprints[original] = expected
        for name, expected in source['artifacts'].items():
            if not (inputs / name).resolve().is_relative_to(inputs.resolve()):
                raise ValueError('Input artifact escapes registered directory')
            fingerprints[inputs / name] = expected
        checks['all_bound_bytes_before'] = all(file_sha(p) == expected for p, expected in fingerprints.items())
        if require_current:
            checks['current_runtime_bytes'] = runtime_fingerprint() == manifest['runtime_sha256']
        if not all(checks.values()):
            report['status'] = 'INVALID'
        else:
            events = [json.loads(line) for line in (folder / 'events.jsonl').read_text(encoding='utf-8').splitlines()]
            components['person_tables'] = audit_person_tables(folder, manifest, cfg, events)
            components['candidate_tables'] = audit_candidates(folder, manifest, cfg, events)
            components['road_snapshots'] = audit_road_snapshots(folder, manifest, cfg)
            components['actor_stream'] = audit_actor_stream(folder, manifest, cfg, events)
            components['movement_events'] = audit_movement_events(folder, manifest, cfg, events)
            components['native_logs'] = audit_native_logs(folder, manifest, events, components['actor_stream'], components['movement_events'])
            components['native_fixture_boundaries'] = audit_fixture_timing(folder, manifest, cfg, events)
            checks['all_bound_bytes_after'] = all(file_sha(p) == expected for p, expected in fingerprints.items())
            report['status'] = ('INCOMPLETE' if all(checks.values())
                                and all(c['status'] == 'PASS' for c in components.values()) else 'INVALID')
    except (OSError, ValueError, KeyError, TypeError, IndexError, ET.ParseError) as error:
        report.update(status='INVALID', error_type=type(error).__name__, error=str(error))
    report.update(checks=checks, components=components, bound_files=len(fingerprints))
    target = workspace / 'validation_reports'
    target.mkdir(exist_ok=True)
    # Each invocation is preserved; reports never enter or rewrite an old run.
    name = 'tables_' + run_id + '_' + datetime.now().strftime('%Y%m%dT%H%M%S%f') + '.json'
    with (target / name).open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
    return report


def validate_run(binding, run_id, purpose='core'):
    """Current run integrity; core additionally needs archived READY provenance.

    This entrypoint deliberately cannot turn an INCOMPLETE research report or
    historical/empty proof into an accepted core cell without READY provenance.
    """
    report = audit_run_tables(binding, run_id, purpose, require_current=True)
    complete = (report['status'] == 'INCOMPLETE' and not report.get('historical_diagnostic', True)
                and bool(report.get('checks')) and all(value is True for value in report['checks'].values())
                and set(report.get('components', {})) == RUN_COMPONENTS
                and all(c['status'] == 'PASS' for c in report['components'].values()))
    if report['status'] != 'INVALID' and not complete:
        report = {**report, 'status': 'INVALID', 'error': 'Empty, historical or incomplete integrity proof'}
    elif complete and purpose in ('fixture', 'smoke'):
        report = {**report, 'status': 'PASS', 'scope': 'current_technical_run_integrity_only',
                  'pending': ['formal_core_adoption_and_preflight_transaction', 'final_current_suite_and_all14_smokes']}
    elif complete and purpose == 'core' and report['checks'].get('core_preflight_provenance') is True:
        report = {**report, 'status': 'PASS', 'scope': 'registered_core_cell_independent_validation', 'pending': []}
    report['core_adoption_permitted'] = purpose == 'core' and report['status'] == 'PASS'
    report['technical_ready'] = False
    target = binding.workspace / 'validation_reports'
    target.mkdir(parents=True, exist_ok=True)
    path = target / ('validate_' + run_id + '_' + datetime.now().strftime('%Y%m%dT%H%M%S%f') + '.json')
    report['validation_report'] = path.relative_to(ROOT).as_posix()
    with path.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
    return report


