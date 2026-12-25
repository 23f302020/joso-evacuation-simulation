"""Prepare and exercise the v2 candidate; the `core` command runs the core path and its rehearsal.

A core run starts only through `core --series v2 start-next`, which checks the READY receipt, the formal
registration and the storage reserve first. `core --series rehearsal` practises the same path in its own
workspace under its own protocol; it is never a research record.
"""
import argparse
import json
from pathlib import Path
import shutil
import sys
import time

if __package__ in (None, ''):
    # Started as a script (the detached core executor): make the `scripts` package importable.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.jdrt_choice_toolchain import resolve_choice_toolchain, load_choice_traci
from scripts.jdrt_corrected_dynamic_inputs import read_json
from scripts.jdrt_realtime_choice_inputs import sha
from scripts.jdrt_v2_inputs import CONFIG, WORKSPACE, build_inputs, pending_evidence
from scripts.jdrt_v2_runtime import checked_directory, implementation_shas, load_binding


def run_id_argument(parser, name='run_id'):
    parser.add_argument('--' + name.replace('_', '-'), required=True)


def exit_sensitivity(input_id, report_id, research_root, survey_root, buffers_m):
    """Alternative exit-eligibility rules over the bound input; the input classification is unchanged."""
    from scripts.jdrt_realtime_choice_inputs import read_csv
    from scripts.jdrt_v2_inputs import HYDRAULIC
    from scripts.jdrt_v2_outside import sensitivity, write_rows

    binding = load_binding(input_id)
    safety = binding.parameters['v2']['outside_safety']
    kml = [survey_root / 'outside' / 'kml' / name for name in safety['kml_sources']]
    hydraulic = research_root / HYDRAULIC
    sources = {path.name: sha(path) for path in (*kml, hydraulic)}
    if sources != binding.input_manifest['exit_classification']['source_sha256']:
        raise ValueError('Flood sources differ from those bound to the input classification')
    rows, summary = sensitivity(read_csv(binding.inputs / 'boundary_positions.csv'), kml, hydraulic,
                                safety['kinu_side_threshold_m'], buffers_m)
    registered = {r['terminal_id'] for r in read_csv(binding.inputs / safety['classification_file'])
                  if r['eligible_destination'] == 'True'}
    baseline = {r['terminal_id'] for r in rows if r['eligible_baseline']}
    folder = checked_directory(WORKSPACE, 'exit_sensitivity', report_id)
    folder.mkdir(parents=True)
    write_rows(folder / 'exit_sensitivity.csv', rows)
    report = dict(status='PREPARED' if baseline == registered else 'INVALID', report_id=report_id,
                  input_id=input_id, research_adoption_permitted=False, classification_changed=False,
                  baseline_matches_input=baseline == registered,
                  input_manifest_sha256=sha(binding.inputs / 'manifest.json'), source_sha256=sources,
                  **summary)
    report['artifacts'] = {'exit_sensitivity.csv': sha(folder / 'exit_sensitivity.csv')}
    with (folder / 'summary.json').open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    return report


def core_parser(commands):
    core = commands.add_parser('core', help='core runs (series v2) and technical rehearsals')
    core.add_argument('--series', choices=('v2', 'rehearsal'), required=True)
    core.add_argument('--plan-id')
    actions = core.add_subparsers(dest='action', required=True)
    actions.add_parser('status')
    for name in ('start-next', 'check', 'validate', 'record'):
        sub = actions.add_parser(name)
        run_id_argument(sub)
        if name == 'record':
            sub.add_argument('--validated-report', help='saved report of `validate` to use instead of validating '
                             'again; it is bound to the run, validator, READY and output bytes first')
    again = actions.add_parser('revalidate', help='technical amendment 3: validate stored runs again in parallel')
    again.add_argument('--workers', type=int, required=True)
    again.add_argument('--record', action='store_true', help='record them in order if every run passes')
    execute = actions.add_parser('execute', help=argparse.SUPPRESS)
    run_id_argument(execute)
    execute.add_argument('--cell-id', required=True)
    for name in ('recover', 'reject', 'recover-launch'):
        sub = actions.add_parser(name)
        run_id_argument(sub)
        sub.add_argument('--reason', required=True)
    journal = actions.add_parser('recover-record')
    journal.add_argument('--transaction-id', required=True)
    journal.add_argument('--reason', required=True)
    actions.add_parser('recover-writer').add_argument('--reason', required=True)
    plan = actions.add_parser('plan', help='write a new rehearsal plan (series rehearsal only)')
    run_id_argument(plan, 'input_id')
    plan.add_argument('--cell-id', action='append', dest='cell_ids')
    plan.add_argument('--cell-count', type=int)
    plan.add_argument('--end-sec', type=int)


def core_command(args):
    """One core-path action; every call is appended to the series' operations log."""
    from scripts import jdrt_v2_core as core
    from scripts.jdrt_v2_inputs import ROOT
    cfg = core.load_core_config(ROOT)
    if args.series == 'v2' and args.plan_id is not None:
        raise ValueError('The research series takes no rehearsal plan')
    if args.action == 'plan':
        if args.series != 'rehearsal':
            raise ValueError('Plans exist for rehearsals only')
        binding = load_binding(args.input_id)
        plan = core.create_plan(ROOT, cfg, args.plan_id, args.input_id, binding.parameters['cells'],
                                cell_ids=args.cell_ids, cell_count=args.cell_count, end_sec=args.end_sec,
                                duration=binding.parameters['simulation']['duration_sec'])
        return dict(status='PLANNED', plan_id=plan['plan_id'], cells=[c['cell_id'] for c in plan['cells']],
                    end_sec=plan['end_sec'], input_id=plan['input_id'])
    controller = core.CoreController(core.series_view(ROOT, args.series, args.plan_id, cfg), cfg)
    start, result = time.monotonic(), None
    try:
        action = args.action
        if action == 'status':
            result = controller.status(inspect_processes=True, with_ready=True)
        elif action == 'start-next':
            result = controller.launch(args.run_id)
        elif action == 'execute':
            manifest = controller.execute(args.run_id, args.cell_id)
            result = {key: manifest.get(key) for key in ('status', 'run_id', 'purpose', 'cell_id')}
        elif action == 'check':
            result = controller.check(args.run_id)
        elif action == 'validate':
            result = controller.validate(args.run_id)
        elif action == 'record':
            result = controller.record(args.run_id, args.validated_report)
        elif action == 'revalidate':
            result = controller.revalidate(args.workers, args.record)
        elif action in ('recover', 'reject'):
            result = controller.recover_run(args.run_id, args.reason, reject=action == 'reject')
        elif action == 'recover-launch':
            result = controller.recover_launch(args.run_id, args.reason)
        elif action == 'recover-record':
            result = controller.recover_record(args.transaction_id, args.reason)
        else:
            result = controller.recover_writer(args.reason)
    except BaseException as error:
        result = {'run_id': getattr(args, 'run_id', None), 'error_type': type(error).__name__, 'error': str(error)}
        raise
    finally:
        core.log(controller.workspace, args.action, {'duration_sec': time.monotonic() - start, 'result': result})
    return result


def core_preflight(cfg, binding, pending):
    """READY conditions added for the core path: unit tests, storage, formal registration, user decisions."""
    from scripts import jdrt_v2_core as core
    from scripts import jdrt_v2_preflight as pre
    from scripts.jdrt_v2_inputs import ROOT
    from scripts.jdrt_v2_runtime import REHEARSAL_ROOT
    core_cfg = core.load_core_config(ROOT)
    simulation = binding.parameters['simulation']
    unit = pre.run_unit_tests(ROOT, core_cfg['unit_test_modules'])
    ledger = ROOT / core_cfg['record_files'][1]
    rows = [json.loads(line) for line in ledger.read_text(encoding='utf-8').splitlines() if line.strip()] \
        if ledger.exists() else []
    recorded = len(rows)
    storage = pre.storage_reserve(
        [WORKSPACE / 'runs', WORKSPACE / 'smoke', *sorted(REHEARSAL_ROOT.glob('*/runs'))],
        simulation['duration_sec'], sha(binding.inputs / 'manifest.json'),
        headroom=core_cfg['storage']['headroom_factor'], margin=core_cfg['storage']['margin_bytes'],
        free_bytes=shutil.disk_usage(WORKSPACE).free,
        remaining_runs=len(binding.parameters['cells']) - recorded)
    formal = pre.formal_registration_check(ROOT, core_cfg['formal_registration'], cfg['series_id'])
    legacy_cells = [dict(c, end_sec=simulation['duration_sec'], step_sec=simulation['step_sec'])
                    for c in binding.parameters['cells'] if cfg['settings'][c['setting']]['legacy']]
    decided = pre.decisions_check(core_cfg, cfg, legacy_cells, ROOT)
    # Review H1: rows already recorded must share this READY's inputs, parameters and registration.
    bound = pre.ledger_binding_check(rows, dict(parameter_sha256=sha(CONFIG),
                                                input_manifest_sha256=sha(binding.inputs / 'manifest.json'),
                                                formal_registration_sha256=formal['sha256']))
    checks = {'unit_tests': unit['status'] == 'PASS', 'storage_reserve': storage['status'] == 'PASS',
              'formal_registration': formal['ok'], 'user_decisions': decided['ok'],
              'ledger_binding': bound['ok']}
    identities = dict(core_config_sha256=sha(ROOT / core.CORE_CONFIG), formal_registration_sha256=formal['sha256'],
                      test_source_sha256=unit['test_source_sha256'])
    evidence = dict(unit_tests={k: unit.get(k) for k in ('status', 'tests_run', 'process_exit_code', 'failures',
                                                         'skipped', 'modules')},
                    storage=storage, formal_registration=formal, user_decisions=decided, ledger_binding=bound)
    return checks, identities, evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    core_parser(commands)
    build = commands.add_parser('build-inputs')
    build.add_argument('--research-root', type=Path, required=True)
    build.add_argument('--survey-root', type=Path, required=True)
    run_id_argument(build, 'input_id')
    smoke = commands.add_parser('smoke')
    run_id_argument(smoke, 'input_id')
    run_id_argument(smoke)
    smoke.add_argument('--setting', required=True)
    smoke.add_argument('--end-sec', type=int, default=1800)
    smoke.add_argument('--archival-replay', action='store_true')
    fixture = commands.add_parser('fixture')
    run_id_argument(fixture, 'input_id')
    run_id_argument(fixture)
    fixture.add_argument('--setting', required=True)
    fixture.add_argument('--capacity-branch', choices=('full', 'open', 'recheck_full', 'recheck_open'), default='full')
    validate = commands.add_parser('validate')
    run_id_argument(validate, 'input_id')
    run_id_argument(validate)
    run_id_argument(validate, 'report_id')
    validate.add_argument('--purpose', choices=('smoke', 'fixture'), required=True)
    validate.add_argument('--reference', type=Path)
    figure = commands.add_parser('compare-figure40')
    run_id_argument(figure, 'input_id')
    run_id_argument(figure)
    run_id_argument(figure, 'report_id')
    exits = commands.add_parser('exit-sensitivity')
    run_id_argument(exits, 'input_id')
    run_id_argument(exits, 'report_id')
    exits.add_argument('--research-root', type=Path, required=True)
    exits.add_argument('--survey-root', type=Path, required=True)
    exits.add_argument('--buffers-m', type=float, nargs='+', required=True)
    preflight = commands.add_parser('preflight')
    run_id_argument(preflight, 'input_id')
    run_id_argument(preflight, 'report_id')
    # READY is written only on request, after the independent verification (JD-20261213-v2-verify1 item 3).
    preflight.add_argument('--issue-ready', action='store_true')
    args = parser.parse_args()
    try:
        if args.command == 'core':
            report = core_command(args)
        elif args.command == 'build-inputs':
            tool = resolve_choice_toolchain(require_manifest=True)
            load_choice_traci(tool)
            folder = checked_directory(WORKSPACE, 'inputs', args.input_id)
            report = build_inputs(args.research_root.resolve(), args.survey_root.resolve(), folder,
                                  tool['manifest_path'])
            report = dict(status=report['status'], input_id=args.input_id,
                          manifest_sha256=sha(folder / 'manifest.json'),
                          pending_evidence=report['pending_evidence'])
        elif args.command == 'exit-sensitivity':
            report = exit_sensitivity(args.input_id, args.report_id, args.research_root.resolve(),
                                      args.survey_root.resolve(), args.buffers_m)
        elif args.command == 'preflight':
            cfg = read_json(CONFIG)
            pending = pending_evidence(cfg)
            path = checked_directory(WORKSPACE, 'preflight', args.report_id).with_suffix('.json')
            path.parent.mkdir(parents=True, exist_ok=True)
            binding = load_binding(args.input_id)
            from scripts.jdrt_v2_preflight import technical_readiness
            checks, evidence = technical_readiness(binding)
            core_checks, core_identities, core_evidence = core_preflight(cfg, binding, pending)
            ready = not pending and all(checks.values()) and all(core_checks.values())
            report = dict(status=('PENDING_EVIDENCE' if pending else 'READY' if ready and args.issue_ready
                                  else 'INCOMPLETE'),
                          ready_checks_all_pass=ready, ready_issued=bool(ready and args.issue_ready),
                          research_adoption_permitted=False, simulation_authorized=False,
                          series_id=cfg['series_id'], parameter_sha256=sha(CONFIG),
                          input_manifest_sha256=sha(binding.inputs / 'manifest.json'),
                          implementation_sha256=implementation_shas(), pending_evidence=pending,
                          required_technical_checks=sorted(checks), technical_checks=checks,
                          # Check 5 may be met by a registered non-comparable disposition, not a comparison pass.
                          figure40_check_met_by=evidence['figure40_check_met_by'],
                          technical_evidence=evidence,
                          # Core-path conditions (v2_core実行経路_設計_20261214 §2).
                          input_id=args.input_id, core_checks=core_checks, **core_identities,
                          storage=core_evidence['storage'], core_evidence=core_evidence)
            with path.open('x', encoding='utf-8') as stream:
                json.dump(report, stream, ensure_ascii=False, indent=2)
                stream.write('\n')
            if report['ready_issued']:
                # The receipt every core start checks again; a previous one is kept beside the report.
                target = WORKSPACE / 'preflight_ready.json'
                if target.exists():
                    path.with_suffix('.previous_ready.json').write_bytes(target.read_bytes())
                target.write_bytes(path.read_bytes())
        else:
            binding = load_binding(args.input_id)
            if args.command in ('validate', 'compare-figure40'):
                from scripts.jdrt_v2_validate import compare_figure40, validate_run
                report = (validate_run(binding, args.run_id, args.purpose, args.reference)
                          if args.command == 'validate' else compare_figure40(binding, args.run_id))
                path = checked_directory(WORKSPACE, 'validation', args.report_id).with_suffix('.json')
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('x', encoding='utf-8') as stream:
                    json.dump(report, stream, ensure_ascii=False, indent=2)
                    stream.write('\n')
            else:
                from scripts.jdrt_v2_executor import run
                if args.command == 'fixture':
                    from scripts.jdrt_v2_fixture import prepare_fixture
                    tool = resolve_choice_toolchain(require_manifest=True)
                    load_choice_traci(tool)
                    binding, folder, cell = prepare_fixture(binding, args.run_id, args.setting, tool,
                                                                 args.capacity_branch)
                    report = run(cell['cell_id'], args.run_id, binding=binding, purpose='fixture',
                                 fixture_directory=folder)
                else:
                    cell = next(c for c in binding.parameters['cells'] if c['setting'] == args.setting)
                    setting = binding.parameters['v2']['settings'][args.setting]
                    if args.archival_replay and not setting['legacy']:
                        raise ValueError('Full-cohort archival replay is restricted to B0 and B1')
                    if not 0 < args.end_sec < binding.parameters['simulation']['duration_sec']:
                        raise ValueError('Short smoke end must fall inside the study horizon')
                    report = run(cell['cell_id'], args.run_id, binding=binding, smoke_end=args.end_sec,
                                 full_cohort=args.archival_replay)
                report = {key: report[key] for key in ('status', 'run_id', 'purpose', 'summary')}
    except (OSError, ValueError, KeyError, RuntimeError, StopIteration) as error:
        parser.exit(2, f'{type(error).__name__}: {error}\n')
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return int(isinstance(report, dict) and report.get('status') in (
        'INVALID', 'FAILED', 'INCOMPLETE', 'PENDING_EVIDENCE', 'STOPPED_NOTHING_RECORDED', 'RECORDED_WITH_HOLDS'))


if __name__ == '__main__':
    raise SystemExit(main())
