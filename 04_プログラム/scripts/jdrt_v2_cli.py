"""Prepare and exercise the v2 candidate without exposing a core start command."""
import argparse
import json
from pathlib import Path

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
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
        if args.command == 'build-inputs':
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
            ready = not pending and all(checks.values())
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
                          technical_evidence=evidence)
            with path.open('x', encoding='utf-8') as stream:
                json.dump(report, stream, ensure_ascii=False, indent=2)
                stream.write('\n')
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
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report['status'] in ('INVALID', 'FAILED', 'INCOMPLETE', 'PENDING_EVIDENCE'))


if __name__ == '__main__':
    raise SystemExit(main())
