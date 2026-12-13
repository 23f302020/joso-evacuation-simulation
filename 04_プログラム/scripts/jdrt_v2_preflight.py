"""The five preflight technical checks, read from stored reports (JD-20261213-v2-verify1 item 3).

READY needs every check to hold and no pending evidence. The checks only read run manifests and
validation reports; a report counts only for a run made by the current implementation from the current
input, and only if its recorded manifest SHA is the run's manifest as stored now.
"""
import json
from pathlib import Path

from scripts.jdrt_realtime_choice_inputs import sha
from scripts.jdrt_v2_inputs import CONFIG, WORKSPACE

BRANCHES = ('full', 'open', 'recheck_full', 'recheck_open')
DEPOT_PROBE = Path(__file__).with_name('jdrt_v2_depot_probe.py')


def _json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _reports():
    for path in sorted((WORKSPACE / 'validation').glob('*.json')):
        report = _json(path)
        if isinstance(report, dict) and report.get('run_id'):
            yield path.stem, report


def passing_reports(reports):
    """(report_id, report) whose run has no failing report.

    A run validated more than once counts only if every report of the same purpose about it passed: one
    INVALID or FAIL report fails the run whatever order the reports were written in. Reports carry no
    trustworthy write time (file times change on copy), so 'newest wins' could not be checked.
    """
    reports = list(reports)
    failed = {(r.get('purpose'), r['run_id']) for _, r in reports
              if r.get('purpose') in ('fixture', 'smoke') and r.get('status') != 'PASS'}
    return [(i, r) for i, r in reports if (r.get('purpose'), r['run_id']) not in failed]


REGISTERED_NON_COMPARABLE = 'registered_non_comparable_network_limit'
FIGURE40_LEDGER = 'JD-20261213-v2-fig40-noncomparable'


def figure40_check(figure, spec):
    """Check 5 and the way it was met (JD-20261213-v2-fig40-noncomparable).

    Met by a comparison only if the current C0 report is COMPARISON_PREPARED. A NOT_COMPARABLE report
    meets it only with the registered disposition and its ledger ID in the configuration; the result
    names that way so it cannot be read as a comparison pass. No report, or no disposition, fails.
    """
    if not figure:
        return False, 'no_current_C0_figure40_report'
    if figure['status'] == 'COMPARISON_PREPARED':
        return True, 'comparison_prepared'
    if (figure['status'] == 'NOT_COMPARABLE' and spec.get('disposition') == REGISTERED_NON_COMPARABLE
            and spec.get('disposition_ledger') == FIGURE40_LEDGER):
        return True, REGISTERED_NON_COMPARABLE
    return False, 'not_comparable_without_registered_disposition'


def _current_run(binding, folder, report):
    """The run's manifest as stored now, if the report is about it and it is current."""
    path = folder / 'manifest.json'
    manifest = _json(path)
    if (manifest is None or manifest.get('status') != 'COMPLETED'
            or manifest.get('implementation_sha256') != binding.implementation
            or sha(path) != report.get('manifest_sha256', report.get('source_manifest_sha256'))):
        return None
    return manifest


def technical_readiness(binding):
    v2 = binding.parameters['v2']
    settings = v2['settings']
    input_sha = sha(binding.inputs / 'manifest.json')
    first_cell = {}
    for cell in binding.parameters['cells']:
        first_cell.setdefault(cell['setting'], cell['cell_id'])
    fixtures, smokes, replays, figure = {}, {}, {}, None
    for report_id, report in passing_reports(_reports()):
        purpose, run_id = report.get('purpose'), report['run_id']
        if purpose == 'fixture' and report.get('status') == 'PASS':
            manifest = _current_run(binding, WORKSPACE / 'technical' / run_id / 'execution', report)
            if manifest and report.get('checks', {}).get('current_implementation') is True:
                fixtures.setdefault((manifest['setting'], report.get('fixture_capacity_branch')), report_id)
        elif purpose == 'smoke' and report.get('status') == 'PASS':
            manifest = _current_run(binding, WORKSPACE / 'smoke' / run_id, report)
            if not manifest or manifest.get('input_manifest_sha256') != input_sha or manifest.get('purpose') != 'smoke':
                continue
            if manifest.get('full_cohort_technical_replay'):
                if report.get('checks', {}).get('v1_replay') is True:
                    replays.setdefault(manifest['setting'], report_id)
            elif manifest.get('cell_id') == first_cell.get(manifest['setting']):
                smokes.setdefault(manifest['setting'], report_id)
        elif 'sites' in report and 'source_manifest_sha256' in report:
            manifest = _current_run(binding, WORKSPACE / 'smoke' / run_id, report)
            if manifest and manifest.get('setting') == 'C0' and manifest.get('input_manifest_sha256') == input_sha:
                if figure is None or report.get('status') == 'COMPARISON_PREPARED':
                    figure = dict(report_id=report_id, status=report.get('status'))
    modern = [name for name, s in settings.items() if not s['legacy']]
    legacy = [name for name, s in settings.items() if s['legacy']]
    missing_fixtures = sorted(f'{s}/{b}' for s in modern for b in BRANCHES if (s, b) not in fixtures)
    missing_smokes = sorted(s for s in settings if s not in smokes)
    missing_replays = sorted(s for s in legacy if s not in replays)
    largest = max(s['fleet'] for s in settings.values())
    depot = None
    for path in sorted((WORKSPACE / 'technical').glob('*/manifest.json')):
        probe = _json(path)
        if (isinstance(probe, dict) and probe.get('purpose') == 'depot_only_technical_probe'
                and probe.get('status') == 'PASS' and probe.get('fleet') == largest
                and probe.get('peak_parked') == largest and probe.get('teleports') == 0
                and probe.get('collisions') == 0 and probe.get('input_manifest_sha256') == input_sha
                and probe.get('parameter_sha256') == sha(CONFIG)
                and probe.get('probe_source_sha256') == sha(DEPOT_PROBE)):
            depot = path.parent.name
    figure_met, figure_way = figure40_check(figure, v2['figure40_edges'])
    checks = {
        'current_fixtures': not missing_fixtures,
        'all_first_seed_smokes': not missing_smokes,
        'v1_B0_B1_archival_replay': bool(legacy) and not missing_replays,
        'C0_only_figure40_comparison': figure_met,
        'depot_probe_largest_fleet': depot is not None,
    }
    evidence = dict(fixtures={f'{s}/{b}': r for (s, b), r in sorted(fixtures.items())}, missing_fixtures=missing_fixtures,
                    smokes=dict(sorted(smokes.items())), missing_smokes=missing_smokes,
                    replays=dict(sorted(replays.items())), missing_replays=missing_replays,
                    figure40=figure, figure40_check_met_by=figure_way,
                    figure40_disposition_ledger=v2['figure40_edges'].get('disposition_ledger'),
                    depot_probe=depot, largest_fleet=largest)
    return checks, evidence
