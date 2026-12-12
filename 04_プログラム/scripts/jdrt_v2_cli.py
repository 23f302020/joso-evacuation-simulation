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
    preflight = commands.add_parser('preflight')
    run_id_argument(preflight, 'input_id')
    run_id_argument(preflight, 'report_id')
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
        elif args.command == 'preflight':
            cfg = read_json(CONFIG)
            pending = pending_evidence(cfg)
            path = checked_directory(WORKSPACE, 'preflight', args.report_id).with_suffix('.json')
            path.parent.mkdir(parents=True, exist_ok=True)
            binding = load_binding(args.input_id)
            report = dict(status='PENDING_EVIDENCE' if pending else 'INCOMPLETE',
                          research_adoption_permitted=False, simulation_authorized=False,
                          series_id=cfg['series_id'], parameter_sha256=sha(CONFIG),
                          input_manifest_sha256=sha(binding.inputs / 'manifest.json'),
                          implementation_sha256=implementation_shas(), pending_evidence=pending,
                          required_technical_checks=['current_fixtures', 'all_first_seed_smokes',
                             'v1_B0_B1_archival_replay', 'C0_only_figure40_comparison',
                             'depot_probe_largest_fleet'])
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
                    binding, folder, cell = prepare_fixture(binding, args.run_id, args.setting, tool)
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
