"""Read-only precheck of the v2 validator on a COPY of a run folder (technical amendment 2, 2026-12-23).

# V2 amendment 2: no v1 counterpart. Ledger JD-20261223-v2-amendment2-go.

`check`: validates a copied run folder with the current v2 validator and writes the report to a separate
path. It never writes into the research workspace, the record files or the copy, and never records,
rejects or starts anything. `compare`: diffs a new report with the old validation report of the same run,
ignoring only the fields that must change with the implementation, the READY/registration identity and
the adoption result (IGNORED_*); every other check, count and list must be equal.

How the copy is validated: `validate_run` finds a core run only at `<workspace>/runs/<run_id>`
(`run_folder`). This helper replaces that lookup, inside its own process only, by the copy folder, and
otherwise goes through the same gateway method as `core validate` (`CoreController.run_validator`: READY
context, decisions, superseded references). No production code is changed for this.
"""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[4]
PROGRAM = ROOT / '04_プログラム'
RUN_ID = r'[A-Za-z0-9_-]{1,40}'
# Fields that differ by construction between the old report and a report of the new implementation.
IGNORED_TOP = ('status', 'core_adoption_permitted', 'core_adoption_blockers', 'validation_report')
IGNORED_CHECKS = ('current_implementation', 'ready_and_registration_current')
# V2 amendments 3 and 4: fields a new report adds; they must be empty where the old report had passed.
ADDED_EMPTY = {'spillback_blocked_terminal_pedestrians': [], 'spillback_blocked_terminal_pedestrian_count': 0,
               'succession_blocked_terminal_pedestrians': [], 'succession_blocked_terminal_pedestrian_count': 0}
AMENDMENT2_CHECKS = ('native_and_subscription_gates', 'walk_constructor_warning_multiset')


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def gateway():
    if str(PROGRAM) not in sys.path:
        sys.path.insert(0, str(PROGRAM))
    from scripts import jdrt_v2_core as core
    from scripts import jdrt_v2_validate as validate
    from scripts.jdrt_v2_inputs import WORKSPACE
    from scripts.jdrt_v2_runtime import REHEARSAL_ROOT
    return core, validate, WORKSPACE, REHEARSAL_ROOT


def inside(path, folder):
    path, folder = Path(path).resolve(), Path(folder).resolve()
    return path == folder or folder in path.parents


def checked_paths(copy, output, protected):
    """The copy and the output must lie outside every protected folder, and the output outside the copy."""
    copy, output = Path(copy).resolve(), Path(output).resolve()
    require(copy.is_dir() and (copy / 'manifest.json').is_file(), 'The copy needs manifest.json')
    require(re.fullmatch(RUN_ID, copy.name) is not None, 'The copy folder must be named by its run ID')
    for folder in protected:
        require(not inside(copy, folder), 'The copy lies in a protected folder: ' + str(folder))
        require(not inside(output, folder), 'The output lies in a protected folder: ' + str(folder))
    require(not inside(output, copy), 'The output must not be written into the copy')
    require(not output.exists(), 'The output already exists')
    return copy, output


@contextmanager
def copy_as_run_folder(validate, copy, run_id):
    """Inside this process only: the core run folder of `run_id` is the copy."""
    original = validate.run_folder

    def run_folder(purpose, asked, run_root=None):
        require(purpose == 'core' and asked == run_id and run_root is None, 'Unexpected run folder request')
        return copy

    validate.run_folder = run_folder
    try:
        yield
    finally:
        validate.run_folder = original


def check(copy, output, root=ROOT):
    core, validate, workspace, rehearsal = gateway()
    cfg = core.load_core_config(root)
    protected = [workspace, rehearsal, *((root / name).parent for name in cfg['record_files'])]
    copy, output = checked_paths(copy, output, protected)
    manifest = json.loads((copy / 'manifest.json').read_text(encoding='utf-8'))
    run_id = copy.name
    require(manifest.get('run_id') == run_id and manifest.get('purpose') == 'core', 'Not a core run copy')
    controller = core.CoreController(core.series_view(root, 'v2', core_config=cfg), cfg)
    with copy_as_run_folder(validate, copy, run_id):
        report = controller.run_validator(run_id, copy, manifest)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('x', encoding='utf-8', newline='') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
    return summary(report)


def summary(report):
    checks = report.get('checks', {})
    native = report.get('native_log', {})
    actor = report.get('actor_stream', {})
    return {'run_id': report.get('run_id'), 'status': report.get('status'),
            'amendment2_gates_ok': all(checks.get(k) is True for k in AMENDMENT2_CHECKS),
            **{k: checks.get(k) for k in AMENDMENT2_CHECKS},
            'failed_checks': sorted(k for k, v in checks.items() if v is not True),
            'failed_checks_besides_identity': sorted(k for k, v in checks.items()
                                                     if v is not True and k not in IGNORED_CHECKS),
            'spillback_blocked_pedestrians': actor.get('spillback_blocked_terminal_pedestrian_count'),
            'gridlock_blocked_pedestrians': actor.get('gridlock_blocked_terminal_pedestrian_count'),
            'succession_blocked_pedestrians': actor.get('succession_blocked_terminal_pedestrian_count'),
            'succession': actor.get('succession_blocked_terminal_pedestrians'),
            'unexplained_pedestrians': actor.get('examples', {}).get('no_terminal_internal_pedestrian_stop', []),
            'closure_stops': [{k: c.get(k) for k in ('raw', 'closed_edge', 'overshoot_m', 'after_stop')}
                              for c in native.get('classified', [])
                              if c.get('classification') == 'emergency_stop_caused_by_closure'],  # V2 amendment 5
            'native_classified': len(native.get('classified', [])),
            'native_unclassified': native.get('unclassified', [])}


def differences(old, new, path=''):
    """Paths whose values differ (dict keys and list items compared recursively)."""
    if isinstance(old, dict) and isinstance(new, dict):
        found = []
        for key in sorted(set(old) | set(new)):
            where = f'{path}.{key}' if path else str(key)
            if key not in old:
                found.append(('added', where))
            elif key not in new:
                found.append(('removed', where))
            else:
                found += differences(old[key], new[key], where)
        return found
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        return [d for i, (a, b) in enumerate(zip(old, new)) for d in differences(a, b, f'{path}[{i}]')]
    return [] if old == new else [('changed', path)]


def compare(old, new):
    """Equal except IGNORED_*; a check the old report lacks (added by amendment 2) must be True."""
    old, new = dict(old), dict(new)
    for key in IGNORED_TOP:
        old.pop(key, None)
        new.pop(key, None)
    old_checks, new_checks = dict(old.pop('checks', {})), dict(new.pop('checks', {}))
    for key in IGNORED_CHECKS:
        old_checks.pop(key, None)
        new_checks.pop(key, None)
    old.pop('revalidation', None)
    new.pop('revalidation', None)
    not_empty = []
    if isinstance(new.get('actor_stream'), dict):
        new['actor_stream'] = dict(new['actor_stream'])
        for key, empty in ADDED_EMPTY.items():
            if key not in old.get('actor_stream', {}) and new['actor_stream'].pop(key, empty) != empty:
                not_empty.append(f'not empty: actor_stream.{key}')
    added = sorted(set(new_checks) - set(old_checks))
    problems = [f'removed check: {k}' for k in sorted(set(old_checks) - set(new_checks))]
    problems += [f'added check not true: {k}' for k in added if new_checks[k] is not True]
    problems += [f'check {k}: {old_checks[k]} -> {new_checks[k]}' for k in sorted(set(old_checks) & set(new_checks))
                 if old_checks[k] != new_checks[k]]
    problems += [f'{kind}: {where}' for kind, where in differences(old, new)] + not_empty
    return {'equal': not problems, 'problems': problems, 'added_checks': added,
            'ignored': {'top': list(IGNORED_TOP), 'checks': list(IGNORED_CHECKS)}}


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    one = commands.add_parser('check', help='validate a run-folder copy; write the report elsewhere')
    one.add_argument('--copy', type=Path, required=True, help='copied run folder, named by its run ID')
    one.add_argument('--output', type=Path, required=True, help='new report path (must not exist)')
    two = commands.add_parser('compare', help='diff an old and a new validation report of the same run')
    two.add_argument('--old', type=Path, required=True)
    two.add_argument('--new', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'check':
        result = check(args.copy, args.output)
        ok = result['amendment2_gates_ok'] and not result['failed_checks_besides_identity']
    else:
        old, new = read(args.old), read(args.new)
        require(old.get('run_id') == new.get('run_id'), 'The two reports name different runs')
        result = compare(old, new)
        ok = result['equal']
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
