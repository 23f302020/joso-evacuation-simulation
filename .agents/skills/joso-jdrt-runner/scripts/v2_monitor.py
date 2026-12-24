"""Read-only gateway check plus detailed local monitoring of one v2 run; never start/recover/record.

Copy of choice_monitor.py; changes are marked `# V2:`.
"""
import argparse
import csv
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from v2_series import GATEWAY, gateway_arguments, shared_bytes, view

ROOT = Path(__file__).resolve().parents[4]
ZERO_COUNTS = ('teleports', 'collisions', 'closed_entry_rows', 'ambiguous_transitions',
               'missing_vehicle_subscriptions', 'missing_person_subscriptions')
CHECK_ATTEMPTS = 3  # V2: sparse on purpose; dense reads can make the run's own atomic replace fail
CHECK_RETRY_SEC = 5


def file_sha(path):
    h = sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def ready_integrity(folder, workspace, manifest):
    """V2: the archived READY and registration match the manifest, and the archived READY is still the
    current one (review L6: a READY re-issued during the run is an anomaly)."""
    def sha_or_none(path):
        return file_sha(path) if path.is_file() else None
    archived = sha_or_none(folder / 'preflight_ready.json')
    registration = sha_or_none(folder / 'formal_registration.json')
    return {'archived_READY': archived is not None and archived == manifest.get('preflight_ready_sha256'),
            'archived_registration': registration is not None
                                     and registration == manifest.get('formal_registration_sha256'),
            'archived_READY_is_current': archived is not None
                                        and archived == sha_or_none(workspace / 'preflight_ready.json')}


def anomaly_flags(check, integrity, population, native_errors, exit_code):
    """The same anomaly rules as v1, as a pure function (V2: extracted so it can be tested)."""
    flags = []
    if exit_code:
        flags.append('gateway_check_command_failure')
    if not all(integrity.values()):
        flags.append('input_or_implementation_or_READY_SHA_mismatch')
    if check['status'] == 'RUNNING' and not check['pid_alive']:
        flags.append('orphan_RUNNING')
    if check['status'] in ('FAILED', 'INVALID') or check.get('error'):
        flags.append('terminal_failure_or_reported_error')
    point = check.get('progress')
    if point:
        if population is None or sum(point['people_states'].values()) != population:
            flags.append('whole_population_accounting_mismatch')
        for key in ZERO_COUNTS:
            if point['counts'][key]:
                flags.append('nonzero_' + key)
    if native_errors:
        flags.append('native_SUMO_Error_lines')
    return flags


def gateway_check(command, destination, cwd=ROOT, sleep=time.sleep):
    """V2: run the read-only check; repeat it only when its read met the run's file replace (PermissionError).

    Every attempt keeps its own logs. Returns (exit code, stdout path, refused reads)."""
    for attempt in range(1, CHECK_ATTEMPTS + 1):
        label = '.check' if attempt == 1 else f'.check.retry{attempt - 1}'
        out, err = (destination.with_suffix(f'{label}.{name}.log') for name in ('stdout', 'stderr'))
        with out.open('xb') as so, err.open('xb') as se:
            code = subprocess.run(command, cwd=cwd, stdout=so, stderr=se).returncode
        last = (err.read_text(encoding='utf-8', errors='replace').strip().splitlines() or [''])[-1]
        if code == 0 or out.stat().st_size or not last.startswith('PermissionError:'):
            return code, out, attempt - 1
        if attempt < CHECK_ATTEMPTS:
            sleep(CHECK_RETRY_SEC)
    return code, out, attempt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--series', choices=('v2', 'rehearsal'), required=True)  # V2
    parser.add_argument('--plan-id')  # V2
    args = parser.parse_args()
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', args.run_id):
        raise ValueError('Simple registered run ID required')
    cfg = view(ROOT, args.series, args.plan_id)
    workspace = ROOT / cfg['workspace']
    folder = workspace / 'runs' / args.run_id
    m = json.loads(shared_bytes(folder / 'manifest.json').decode('utf-8'))
    if m['protocol'] != cfg['protocol'] or m['purpose'] != cfg['purpose'] or m['run_id'] != args.run_id:
        raise ValueError('Not a run of this series')
    now = datetime.now(timezone(timedelta(hours=9)))
    label = now.strftime('%Y%m%dT%H%M%S%f')
    out = workspace / 'driver_logs' / 'monitor'  # V2: inside the series workspace
    out.mkdir(parents=True, exist_ok=True)
    destination = out / ('監視_' + args.run_id + '_' + label + '.json')
    command = [sys.executable, '-X', 'utf8', str(ROOT / GATEWAY),
               *gateway_arguments(args.series, args.plan_id, 'check', '--run-id', args.run_id)]
    exit_code, check_log, refused_reads = gateway_check(command, destination)
    check = json.loads(check_log.read_text(encoding='utf-8-sig'))
    inputs = ROOT / m['input_directory']
    # V2: the run's own realized population (written before the simulation starts).
    realized = folder / 'common_realization.csv'
    population = None
    if realized.is_file():
        with realized.open(encoding='utf-8', newline='') as stream:
            population = sum(1 for _ in csv.DictReader(stream))
    integrity = {'input_manifest': file_sha(inputs / 'manifest.json') == m['input_manifest_sha256'],
                 **{name: file_sha(ROOT / name) == value for name, value in m['implementation_sha256'].items()}}
    if cfg['research']:  # V2: a core run carries the READY receipt and registration it started under
        integrity.update(ready_integrity(folder, workspace, m))
    native = folder / 'sumo_errors.log'
    native_errors = sum(line.lstrip().startswith('Error:') for line in native.read_text(encoding='utf-8', errors='replace').splitlines()) if native.exists() else 0
    flags = anomaly_flags(check, integrity, population, native_errors, exit_code)
    point = check.get('progress')
    value = {'at_jst': now.isoformat(), 'action': 'detailed_same_run_monitor', 'series': args.series,
             'plan_id': args.plan_id, 'run_id': args.run_id,
             'cell_id': m['cell_id'], 'pid': m['pid'], 'gateway_check': check,
             'gateway_check_refused_reads': refused_reads,
             'population_rows': population, 'integrity': integrity, 'anomaly_flags': flags,
             'manifest_sha256_at_observation': sha256(shared_bytes(folder / 'manifest.json')).hexdigest(),
             'current_run_bytes': sum(p.stat().st_size for p in folder.rglob('*') if p.is_file()),
             'free_bytes': shutil.disk_usage(ROOT).free, 'native_error_lines': native_errors,
             'native_log_bytes': native.stat().st_size if native.exists() else None,
             'driver_stderr_bytes': (workspace / 'driver_logs' / (args.run_id + '.stderr.log')).stat().st_size,
             'monitor_source_sha256': file_sha(Path(__file__)), 'formal_validation_or_adoption': False,
             'limitations': 'Observed progress snapshot and error prefixes only; formal validate required after completion'}
    with destination.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    with (workspace / 'driver_logs/monitoring.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(value, ensure_ascii=False) + '\n')
    print(json.dumps({'status': check['status'], 'run_id': args.run_id, 'pid_alive': check['pid_alive'],
                      'sim_sec': point['time_sec'] if point else None, 'anomaly_flags': flags,
                      'report': destination.relative_to(ROOT).as_posix()}, ensure_ascii=False))
    return 1 if flags else 0


if __name__ == '__main__':
    raise SystemExit(main())
