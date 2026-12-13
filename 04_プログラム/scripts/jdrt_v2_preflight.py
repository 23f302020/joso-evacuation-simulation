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


# --- Additions for the core run path (v2_core実行経路_設計_20261214 §2) ---------------------------------

FORMAL_SCHEMA = 'jdrt_v2_formal_registration_v1'
UNIT_TEST_PROGRAM = (
    'import json,sys,unittest\n'
    'def flatten(s):\n'
    ' for t in s:\n'
    '  if isinstance(t,unittest.TestSuite): yield from flatten(t)\n'
    '  else: yield t.id()\n'
    's=unittest.defaultTestLoader.loadTestsFromNames(sys.argv[2:])\n'
    'ids=list(flatten(s))\n'
    'r=unittest.TextTestRunner(verbosity=2).run(s)\n'
    'v={"status":"PASS" if r.wasSuccessful() and not r.skipped else "FAIL",'
    '"tests_run":r.testsRun,"test_ids":ids,"skipped":[(t.id(),x) for t,x in r.skipped],'
    '"failures":[(t.id(),x) for t,x in r.failures+r.errors]}\n'
    'open(sys.argv[1],"x",encoding="utf-8").write(json.dumps(v,ensure_ascii=False,indent=2))\n'
    'sys.exit(0 if v["status"]=="PASS" else 1)\n')


def test_source_sha256(root, modules):
    """SHA of each unit-test source named by module (tests.x -> 04_プログラム/tests/x.py)."""
    result = {}
    for module in modules:
        relative = '04_プログラム/' + module.replace('.', '/') + '.py'
        path = Path(root) / relative
        if not path.is_file():
            raise ValueError('Unit-test source is missing: ' + relative)
        result[relative] = sha(path)
    return result


def _default_runner(root):
    def run(modules):
        import subprocess
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'unit.json'
            done = subprocess.run([sys.executable, '-X', 'utf8', '-c', UNIT_TEST_PROGRAM, str(target), *modules],
                                  cwd=Path(root) / '04_プログラム', capture_output=True, text=True,
                                  encoding='utf-8', errors='replace')
            result = _json(target) or {'status': 'FAIL', 'tests_run': 0, 'stderr_tail': done.stderr[-4000:]}
        return done.returncode, result
    return run


def run_unit_tests(root, modules, runner=None):
    """Run the named unit tests; PASS only with exit 0, a PASS result and at least one test."""
    sources = test_source_sha256(root, modules)
    code, result = (runner or _default_runner(root))(list(modules))
    passed = code == 0 and result.get('status') == 'PASS' and result.get('tests_run', 0) > 0
    return dict(result, status='PASS' if passed else 'FAIL', process_exit_code=code, modules=list(modules),
                test_source_sha256=sources)


def storage_reserve(folders, duration, input_sha, *, headroom, margin, free_bytes, remaining_runs):
    """One-run storage reserve from measured full-horizon runs of the current input only.

    Each source is a completed run whose end equals the study horizon; its folder size (all files) is
    measured, the largest is multiplied by the headroom factor and the fixed margin is added. Without a
    measured source the check fails: no size is assumed.
    """
    from math import ceil
    sources = []
    for folder in folders:
        for path in sorted(Path(folder).glob('*/manifest.json')):
            manifest = _json(path)
            if (not isinstance(manifest, dict) or manifest.get('status') != 'COMPLETED'
                    or manifest.get('end_sec') != duration or manifest.get('input_manifest_sha256') != input_sha):
                continue
            size = sum(p.stat().st_size for p in path.parent.rglob('*') if p.is_file())
            sources.append(dict(run_id=manifest.get('run_id', path.parent.name), bytes=size,
                                manifest=path.as_posix(), manifest_sha256=sha(path)))
    largest = max((s['bytes'] for s in sources), default=0)
    reserve = ceil(largest * headroom) + margin
    return dict(status='PASS' if sources and free_bytes >= reserve else 'FAIL', sources=sources,
                largest_measured_bytes=largest, headroom_factor=headroom, margin_bytes=margin,
                one_run_reserve_bytes=reserve, free_bytes=free_bytes, remaining_runs=remaining_runs,
                remaining_projection_bytes=reserve * remaining_runs,
                all_remaining_projected_fit=free_bytes >= reserve * remaining_runs,
                policy='rolling_one_run_reserve_rechecked_before_each_start_preserve_all_outputs')


def formal_registration_check(root, relative, series_id):
    """The formal registration record and the SHA of every document it names, as stored now."""
    root = Path(root).resolve()
    path = root / relative
    record = _json(path) if path.is_file() else None
    problems = []
    if not isinstance(record, dict):
        return dict(ok=False, sha256=None, problems=['formal_registration_missing_or_unreadable'])
    if record.get('schema') != FORMAL_SCHEMA:
        problems.append('schema')
    if record.get('series_id') != series_id:
        problems.append('series_id')
    if record.get('status') != 'FORMAL':
        problems.append('status_not_FORMAL')
    documents = record.get('documents')
    if not isinstance(documents, dict) or not documents:
        problems.append('no_documents')
        documents = {}
    for name, digest in documents.items():
        target = (root / name).resolve()
        if Path(name).is_absolute() or '..' in Path(name).parts or not target.is_relative_to(root):
            problems.append('document_path:' + name)
        elif not target.is_file() or sha(target) != digest:
            problems.append('document_sha:' + name)
    return dict(ok=not problems, sha256=sha(path), problems=problems, documents=documents)


def decisions_check(core_config, v2_config, legacy_cells=(), root=None):
    """User decisions the core path needs; open ones stay pending and block READY (never chosen here)."""
    decisions = core_config['user_decisions']
    pending, problems = [], []
    legacy = decisions['legacy_core_v1_comparison']
    if legacy['value'] is None:
        pending.append('legacy_core_v1_comparison')
    elif legacy['value'] not in legacy['allowed']:
        problems.append('legacy_core_v1_comparison:unknown_value')
    elif legacy['value'] == 'compare_invalid_on_mismatch':
        if not legacy.get('reference_workspace'):
            problems.append('legacy_core_v1_comparison:no_reference_workspace')
        else:
            from scripts.jdrt_v2_validate import find_v1_reference
            for keys in legacy_cells:
                try:
                    find_v1_reference(Path(root) / legacy['reference_workspace'], keys)
                except ValueError as error:
                    problems.append(f"legacy_core_v1_comparison:{keys.get('cell_id', '?')}:{error}")
    boundary = decisions['boundary_exit_counts_as_success']
    if boundary['value'] is None:
        pending.append('boundary_exit_counts_as_success')
    else:
        configured = v2_config
        for part in boundary['must_equal_config_path'].split('.'):
            configured = configured[part]
        if boundary['value'] != configured:
            problems.append('boundary_exit_counts_as_success:differs_from_configuration')
    return dict(ok=not pending and not problems, pending=pending, problems=problems)


LEDGER_BINDING_KEYS = ('parameter_sha256', 'input_manifest_sha256', 'formal_registration_sha256')


def ledger_binding_check(rows, current):
    """Review H1: READY may be (re)issued only when every recorded row has the current inputs, parameters
    and registration; otherwise one ledger would mix cells run under different settings."""
    mismatched = [row.get('run_id') for row in rows
                  if any(row.get(key) != current.get(key) for key in LEDGER_BINDING_KEYS)]
    return dict(ok=not mismatched, recorded_rows=len(rows), mismatched_rows=mismatched,
                current={key: current.get(key) for key in LEDGER_BINDING_KEYS})
