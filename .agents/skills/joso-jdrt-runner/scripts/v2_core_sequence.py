"""Sequential registered v2 core (or rehearsal) cells through the dedicated v2 gateway.

Copy of choice_core_sequence.py; changes are marked `# V2:`.
Never resumes an existing sequence, retries a scientific command, recovers,
deletes, kills, changes inputs, or declares the research goal complete.
"""
import argparse
from datetime import datetime
from hashlib import sha256
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from v2_series import (CORE_CONFIG, EVIDENCE, GATEWAY, HOLDS, READBACK_STATUS, READBACK_SUFFIX,
                       bound_files, gateway_arguments, shared_bytes, view)

ROOT = Path(__file__).resolve().parents[4]
BASE = '.agents/skills/joso-jdrt-runner/scripts/'
WATCH = '07_監視システム/watch.py'
OBSERVER_STATUS_ATTEMPTS = 3
OBSERVER_STATUS_RETRY_SEC = 5


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class ObserverGap(RuntimeError):
    """Monitor-only interruption; waited for only while the core computes, otherwise a stop."""


def read(path):
    return json.loads(shared_bytes(path).decode('utf-8-sig'))


def digest(path):
    return sha256(shared_bytes(path)).hexdigest()


def require_idle(status, count, cell):
    require(all(key in status and status[key] == [] for key in HOLDS),
            'Unresolved or missing status hold; preserve and stop')
    require(status.get('recorded_cells') == count and status.get('next_cell') == cell
            and status.get('core_ready') is True
            and status.get('core_start_available') is True,
            'Current count, ordered next cell and fresh READY/start permission required')


def require_observer(status):
    age = status.get('observation_age_sec')
    if not (status.get('monitor_identity_matches') is True
            and status.get('monitor_process', {}).get('state') == 'alive'
            and type(age) in (int, float) and math.isfinite(age) and 0 <= age <= 120):
        raise ObserverGap('Independent observer identity/liveness/freshness not proven')


def finish_order(invoke, run_id):
    # V2: no shared display files, so no sync step after the readback.
    invoke('finish', run_id)
    invoke('readback', run_id)


def require_readback(proof, cfg, count, ledger):
    # V2: the two-file record and its readback fields.
    require(proof.get('status') == READBACK_STATUS
            and proof.get('registration_id') == cfg['registration_id']
            and proof.get('recorded_cells') == count == len(ledger)
            and bool(ledger) and proof.get('formal_row') == ledger[-1]
            and proof.get('run_id') == ledger[-1]['run_id']
            and [row.get('cell_id') for row in ledger]
                == [cell['cell_id'] for cell in cfg['cells'][:count]]
            and len({row['run_id'] for row in ledger}) == count
            and all(row.get('protocol') == cfg['protocol']
                    and row.get('registration_id') == cfg['registration_id'] for row in ledger)
            and proof.get('record_single_marker') is True
            and proof.get('unique_current_registration_ledger') is True
            and proof.get('source_current') is True
            and proof.get('all_status_holds_clear_at_finish') is True
            and proof.get('original_and_record_validation_checks_differ') == [],
            'Previous complete two-file readback and actual ordered ledger required')


def require_target(target, run_id, manifest, source, cfg):
    # V2: the series purpose ('core' or 'rehearsal') and protocol, not a fixed v1 core.
    require(target.get('target_id') == run_id and target.get('pid') == manifest['pid']
            and target.get('protocol') == cfg['protocol']
            and target.get('purpose') == cfg['purpose'] and target.get('flags') == []
            and target.get('status') == manifest['status']
            and target.get('source') == source,
            'Independent target identity/anomaly hold')


def terminal_process_absent(identity, expected):
    require(identity.get('state') in ('alive', 'absent'), 'Core process identity is unknown')
    if identity['state'] == 'absent':
        return True
    require(expected is not None and identity == expected,
            'Core PID was reused or original creation identity was not observed')
    return False


def require_scope(count, cells, total):
    require(type(count) is int and type(cells) is int
            and cells == 1 and count > 0 and count < total,
            'Exactly one cell per invocation; parent must recheck the goal before the next cell')


class Sequence:
    def __init__(self, root, sequence_id, prefix, count, cells, prior_readback, series='v2', plan_id=None):
        self.root = Path(root).resolve()
        require(re.fullmatch(r'[A-Za-z0-9_-]{1,40}', sequence_id)
                and re.fullmatch(r'[A-Za-z0-9_-]{1,36}', prefix), 'Simple new IDs required')
        require(series in ('v2', 'rehearsal'), 'Series v2 or rehearsal only')  # V2
        self.series, self.plan_id = series, plan_id
        self.cfg = view(self.root, series, plan_id)
        require(self.cfg['cells'] and self.cfg.get('registration_id'), 'Registered v2 cells required')
        self.workspace = self.local(self.cfg['workspace'])
        require_scope(count, cells, len(self.cfg['cells']))
        require(os.environ.get('JDRT_CHOICE_TOOLCHAIN_MANIFEST'), 'Explicit selected toolchain required')
        limit = read(self.local('07_監視システム/config.json')).get('stale_sec')
        require(type(limit) in (int, float) and math.isfinite(limit) and limit > 0,
                'Monitor stale_sec required for the core observer gap limit')
        self.observer_gap_limit_sec = limit
        self.prior_readback = self.local(prior_readback)
        self.count, self.cells, self.prefix = count, cells, prefix
        # V2: the core config, the v2 config, every bound v2 source, the READY receipt or the plan,
        # the v2 skill copies and the monitor.
        names = [*bound_files(self.root, self.cfg, series),
                 BASE + 'v2_series.py', BASE + 'v2_core_sequence.py', BASE + 'v2_finish_cell.py',
                 BASE + 'v2_record_readback.py', BASE + 'v2_monitor.py', WATCH]
        self.pins = {name: digest(self.local(name)) for name in names}
        self.operation = self.workspace / 'driver_logs/core_sequences' / sequence_id
        self.operation.mkdir(parents=True, exist_ok=False)
        # V2: evidence stays inside the series workspace.
        self.evidence = self.workspace / EVIDENCE / sequence_id
        self.evidence.mkdir(parents=True, exist_ok=False)
        self.serial = 0
        self.state = {'status': 'RUNNING', 'pid': os.getpid(), 'series': series, 'plan_id': plan_id,
                      'registration_id': self.cfg['registration_id'],
                      'sequence_id': sequence_id, 'expected_initial_recorded': count,
                      'maximum_new_cells': cells, 'pins': self.pins,
                      'run_prefix': prefix, 'initial_readback': self.prior_readback.as_posix(),
                      'initial_readback_sha256': digest(self.prior_readback),
                      'observer_gap_limit_sec': limit,
                      'completed': [], 'active': None, 'goal_complete': False}
        self.save()

    def local(self, name):
        path = (self.root / name).resolve()
        require(path.is_relative_to(self.root), 'Path escapes project')
        return path

    def gateway_arguments(self, action, *arguments):
        return gateway_arguments(self.series, self.plan_id, action, *arguments)

    def series_arguments(self):
        return ['--series', self.series, *(['--plan-id', self.plan_id] if self.plan_id else [])]

    def run_id(self):
        return self.prefix + str(self.count + 1).zfill(self.cfg['run_id_digits'])  # V2: 3 digits

    def save(self):
        self.state['at_jst'] = datetime.now().astimezone().isoformat()
        temporary = self.operation / 'state.tmp'
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        for attempt in range(5):
            try:
                temporary.replace(self.operation / 'state.json')
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(.2)

    def event(self, action, **values):
        row = {'at_jst': datetime.now().astimezone().isoformat(),
               'action': action, 'sequence_id': self.state['sequence_id'], **values}
        # V2: both logs inside the series workspace.
        for path in (self.workspace / 'driver_logs/sequence_operations.jsonl',
                     self.workspace / 'driver_logs/monitoring.jsonl'):
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + '\n')

    def command(self, script, arguments, parse=True, allow_failure=False):
        require(all(digest(self.local(p)) == value for p, value in self.pins.items()),
                'Pinned source/config changed; no subsequent command permitted')
        self.serial += 1
        label = str(self.serial).zfill(4)
        command = [sys.executable, '-B', '-X', 'utf8', str(self.local(script)), *arguments]
        out, err = self.operation / (label + '.stdout.log'), self.operation / (label + '.stderr.log')
        self.state['command'] = {'argv': command, 'stdout': out.as_posix(), 'stderr': err.as_posix()}
        self.save()
        with out.open('xb') as stdout, err.open('xb') as stderr:
            child = subprocess.Popen(command, cwd=self.root, stdin=subprocess.DEVNULL,
                                     stdout=stdout, stderr=stderr,
                                     env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'},
                                     creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            self.state['command']['launcher_pid'] = child.pid
            self.save()
            code = child.wait()  # never retried, killed or replaced
        self.state['command']['exit_code'] = code
        self.save()
        require(all(digest(self.local(p)) == value for p, value in self.pins.items()),
                'Pinned source/config changed during command')
        if code != 0 and allow_failure:
            return None
        require(code == 0, 'Command failed; inspect its original logs, never replay automatically')
        return read(out) if parse else None

    def cli(self, action, *args):
        # V2: the dedicated v2 gateway (`jdrt_v2_cli.py core --series ...`).
        return self.command(GATEWAY, self.gateway_arguments(action, *args))

    def ledger(self):
        path = self.local(self.cfg['record_files'][-1])
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding='utf-8-sig').splitlines() if line.strip()]

    def watch_module(self, name):
        spec = importlib.util.spec_from_file_location(name, self.local(WATCH))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def observer(self, run_id=None):
        for attempt in range(1, OBSERVER_STATUS_ATTEMPTS + 1):
            status = self.command(WATCH, ['status'], allow_failure=True)
            if status is not None:
                break
            self.event('v2_sequence_observer_status_retry', attempt=attempt, attempts=OBSERVER_STATUS_ATTEMPTS)
            if attempt < OBSERVER_STATUS_ATTEMPTS:
                time.sleep(OBSERVER_STATUS_RETRY_SEC)
        else:
            raise RuntimeError('Independent observer status command failed repeatedly; preserve and stop')
        require_observer(status)
        state = read(Path(status['runtime']) / 'state.json')
        require(state.get('monitor_source_sha256') == self.pins[WATCH],
                'Observer state source differs from the pinned watch.py')
        if state.get('monitor_identity') != status['monitor_process']:
            raise ObserverGap('Observer state process differs from the live daemon proof')
        previous, current = self.state.get('observer_identity'), status['monitor_process']
        if previous != current:
            if previous is not None:
                self.event('v2_sequence_observer_identity_changed', previous=previous, current=current)
            self.state['observer_identity'] = current
            self.save()
        if run_id is None:
            return True
        path = self.workspace / 'runs' / run_id / 'manifest.json'
        target = state['targets'].get(str(path))
        # V2: hash and judge the same bytes; the run may replace its manifest between two reads.
        data = shared_bytes(path)
        current_sha = sha256(data).hexdigest()
        if target is not None and target.get('read_failures') and target.get('state_sha256') != current_sha:
            raise ObserverGap('Independent observer cannot currently read the target')
        if target is None or target.get('state_sha256') != current_sha:
            return False
        manifest = json.loads(data.decode('utf-8-sig'))
        require_target(target, run_id, manifest, str(path), self.cfg)
        if manifest['status'] == 'RUNNING':
            process = target.get('process', {})
            binding = target.get('command_verified_binding', {})
            require(process.get('state') == 'alive' and process.get('pid') == manifest['pid']
                    and type(process.get('created')) is int
                    and binding == {'kind': 'direct', 'command_target_id': run_id},
                    'Same live core creation and exact daemon command binding required')
            old = self.state['active'].get('process_identity')
            require(old is None or old == process, 'Observed core creation changed')
            self.state['active']['process_identity'] = process
            self.save()
        observed = datetime.fromisoformat(target['observed_at_utc'])
        age = (datetime.now().astimezone() - observed).total_seconds()
        require(0 <= age, 'Independent target observation is from the future')
        if age > 120:
            raise ObserverGap('Independent target observation is stale')
        return True

    def process_identity(self, pid):
        return self.watch_module('v2_sequence_watch').process_identity(pid)

    def command_matches(self, pid, run_id):
        return self.watch_module('v2_sequence_start_watch').command_matches(pid, run_id)

    def wait_started(self, run_id):
        manifest_path = self.workspace / 'runs' / run_id / 'manifest.json'
        native_log = manifest_path.with_name('sumo_errors.log')
        launcher = self.state['active']['launch']['pid']
        identities = {}
        verified = set()
        while not (manifest_path.is_file() and native_log.is_file()):
            launch = read(self.workspace / 'driver_logs' / (run_id + '.state.json'))
            require(launch.get('status') == 'LAUNCHED' and launch.get('run_id') == run_id
                    and launch.get('cell_id') == self.state['active']['cell']['cell_id']
                    and launch.get('purpose') == self.cfg['purpose'], 'Reserved startup state changed')
            pid = launch.get('executor_pid', launch.get('pid'))
            if 'executor_pid' in launch:
                require(launch.get('launcher_pid') == launcher
                        and (pid == launcher or launch.get('executor_parent_pid') == launcher),
                        'Executor is not the reserved launcher/child')
            else:
                require(pid == launcher, 'Reserved launcher PID changed')
            identity = self.process_identity(pid)
            if identity.get('state') == 'absent' and manifest_path.is_file() and native_log.is_file():
                break
            require(identity.get('state') == 'alive', 'Reserved startup process absent/unknown; preserve')
            old = identities.get(pid)
            require(old is None or old == identity, 'Reserved startup PID was reused')
            if old is None:
                identities[pid] = identity
                self.state['active']['startup_processes'] = list(identities.values())
                self.save()
            if pid not in verified:
                try:
                    matched = self.command_matches(pid, run_id)
                except subprocess.TimeoutExpired:
                    self.event('v2_sequence_startup_observation_timeout', run_id=run_id, pid=pid)
                    time.sleep(1)
                    continue
                require(matched, 'Reserved startup command identity unproven')
                verified.add(pid)
                self.state['active']['startup_command_verified_pids'] = sorted(verified)
                self.save()
            time.sleep(1)
        manifest = read(manifest_path)
        require(manifest.get('run_id') == run_id and manifest.get('purpose') == self.cfg['purpose']
                and manifest.get('cell_id') == self.state['active']['cell']['cell_id']
                and manifest.get('protocol') == self.cfg['protocol']
                and manifest.get('registration_id') == self.cfg['registration_id'],
                'Initial manifest is not the reserved registered run of this series')
        if manifest['pid'] in identities:
            self.state['active']['process_identity'] = identities[manifest['pid']]
        self.save()

    def finish_action(self, action, run_id):
        self.state['phase'] = action
        self.save()
        common = ['--project-root', str(self.root), '--run-id', run_id, *self.series_arguments()]
        if action == 'finish':
            result = self.command(BASE + 'v2_finish_cell.py', common)
            require(result.get('status') == 'RECORDED_VERIFIED' and result.get('run_id') == run_id,
                    'Original finish is not successfully terminal for the same run')
        elif action == 'readback':
            output = self.evidence / (run_id + READBACK_SUFFIX)
            self.command(BASE + 'v2_record_readback.py', [*common, '--output', str(output)])
            proof = read(output)
            require(proof.get('run_id') == run_id, 'Readback belongs to another run')
            require_readback(proof, self.cfg, self.count + 1, self.ledger())
            self.prior_readback = output
        else:
            raise RuntimeError('Unknown finish action')

    def observer_gap(self, run_id, started, spent, error):
        now = time.monotonic()
        if started is None:
            started = now
            gap = self.state.get('observer_gap')
            if not gap or gap.get('run_id') != run_id:
                gap = self.state['observer_gap'] = {
                    'run_id': run_id, 'limit_sec': self.observer_gap_limit_sec, 'episodes': 0,
                    'cumulative_sec': 0, 'max_elapsed_sec': 0}
            gap.update(episodes=gap['episodes'] + 1, ended_at_jst=None, reason=str(error),
                       started_at_jst=datetime.now().astimezone().isoformat())
            self.event('v2_sequence_observer_gap_started', run_id=run_id, reason=str(error),
                       limit_sec=self.observer_gap_limit_sec, cumulative_before_sec=spent)
        elapsed = now - started
        total = spent + elapsed
        gap = self.state['observer_gap']
        gap.update(max_elapsed_sec=max(gap['max_elapsed_sec'], elapsed), cumulative_sec=total,
                   last_reason=str(error))
        self.save()
        if total > self.observer_gap_limit_sec:
            self.event('v2_sequence_observer_gap_exceeded', run_id=run_id, elapsed_sec=elapsed,
                       cumulative_sec=total, limit_sec=self.observer_gap_limit_sec, reason=str(error))
            raise RuntimeError('Independent observer gap exceeded the monitor stale limit; preserve and stop')
        return started

    def wait_core(self, run_id):
        gap = None
        spent = 0.0
        while True:
            result = self.command(BASE + 'v2_monitor.py', ['--run-id', run_id, *self.series_arguments()])
            require(result.get('anomaly_flags') == []
                    and result.get('status') in ('RUNNING', 'COMPLETED')
                    and (result['status'] != 'RUNNING' or result.get('pid_alive') is True),
                    'Core monitor anomaly; preserve and stop subsequent starts')
            try:
                discovery = time.monotonic()
                while not self.observer(run_id):
                    require(time.monotonic() - discovery < 60, 'Independent target discovery remains unproven')
                    time.sleep(5)
            except ObserverGap as error:
                gap = self.observer_gap(run_id, gap, spent, error)
                remaining = self.observer_gap_limit_sec - spent - (time.monotonic() - gap)
                time.sleep(min(60, max(0, remaining)))
                continue
            if gap is not None:
                elapsed = time.monotonic() - gap
                spent += elapsed
                self.state['observer_gap'].update(
                    ended_at_jst=datetime.now().astimezone().isoformat(), cumulative_sec=spent,
                    max_elapsed_sec=max(self.state['observer_gap']['max_elapsed_sec'], elapsed))
                self.save()
                self.event('v2_sequence_observer_gap_ended', run_id=run_id, elapsed_sec=elapsed,
                           cumulative_sec=spent)
                gap = None
            discovery = time.monotonic()
            if result['status'] == 'COMPLETED':
                manifest = read(self.workspace / 'runs' / run_id / 'manifest.json')
                while True:
                    identity = self.process_identity(manifest['pid'])
                    if terminal_process_absent(identity, self.state['active'].get('process_identity')):
                        self.event('v2_sequence_core_process_terminal', run_id=run_id, identity=identity)
                        break
                    require(time.monotonic() - discovery < 60,
                            'Same core remains alive after completed manifest; preserve and inspect')
                    time.sleep(1)
                return
            time.sleep(60)

    def run(self):
        try:
            for _ in range(self.cells):
                require_readback(read(self.prior_readback), self.cfg, self.count, self.ledger())
                cell = self.cfg['cells'][self.count]
                status = self.cli('status')
                require(status.get('registered_cells') == len(self.cfg['cells']), 'Registered cell count changed')
                require_idle(status, self.count, cell)
                self.observer()
                run_id = self.run_id()
                self.state.update(active={'run_id': run_id, 'cell': cell}, phase='start')
                self.save()
                self.event('v2_sequence_fact_forcing_gate', run_id=run_id, cell=cell,
                           gate={'1': 'Dedicated v2 gateway and unchanged v2 skill copies only',
                                 '2': 'start-next/check/validate/record/readback/status; one run at a time',
                                 '3': 'Registered primary artifacts, two-file record, new operation logs',
                                 '4': 'series=' + self.series + (' plan=' + self.plan_id if self.plan_id else '')})
                started = self.cli('start-next', '--run-id', run_id)
                require(started.get('status') == 'STARTED' and started.get('run_id') == run_id
                        and started.get('cell_id') == cell['cell_id'],
                        'New start did not return its exact identity')
                self.state['active']['launch'] = started
                self.state['phase'] = 'startup'
                self.save()
                self.wait_started(run_id)
                self.state['phase'] = 'core'
                self.save()
                self.wait_core(run_id)
                finish_order(self.finish_action, run_id)
                self.count += 1
                after = self.cli('status')
                require(after['recorded_cells'] == self.count
                        and all(after[key] == [] for key in HOLDS), 'Postrecord status hold')
                self.state['completed'].append({'run_id': run_id, 'cell': cell,
                                                'readback': self.prior_readback.as_posix()})
                self.state['active'] = None
                self.save()
                self.event('v2_sequence_cell_recorded', run_id=run_id, recorded_cells=self.count)
            self.state.update(status='COMPLETED_REGISTERED_SCOPE_PENDING_ANALYSIS', goal_complete=False)
            self.save()
            return self.state
        except BaseException as error:
            self.state.update(status='FAILED_PRESERVED', error_type=type(error).__name__, error=str(error),
                              child_may_still_be_running=True, goal_complete=False)
            # V2 (review L7): a failing state/log write while stopping never replaces the original error.
            for write_stop in (self.save, lambda: self.event('v2_sequence_stopped_preserved',
                                                             error_type=type(error).__name__, error=str(error))):
                try:
                    write_stop()
                except Exception as logging_error:
                    self.state.setdefault('stop_logging_errors', []).append(
                        f'{type(logging_error).__name__}: {logging_error}')
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root', type=Path, default=ROOT)
    parser.add_argument('--sequence-id', required=True)
    parser.add_argument('--prefix', required=True)
    parser.add_argument('--expected-recorded', required=True, type=int)
    parser.add_argument('--max-cells', required=True, type=int)
    parser.add_argument('--prior-readback', required=True)
    parser.add_argument('--series', choices=('v2', 'rehearsal'), required=True)  # V2
    parser.add_argument('--plan-id')  # V2
    args = parser.parse_args()
    value = Sequence(args.project_root, args.sequence_id, args.prefix, args.expected_recorded,
                     args.max_cells, args.prior_readback, args.series, args.plan_id).run()
    print(json.dumps({'status': value['status'], 'completed': len(value['completed']),
                      'goal_complete': False}, ensure_ascii=False))
