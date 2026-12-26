"""Core (production) run gateway of the corrected-coordinate v2 series, and its technical rehearsal.

The v2 copy of the v1 gateway `realtime_choice_cell.py` (v2_core実行経路_設計_20261214 §2). Differences:
- Records go to two files only (Markdown record and ledger), marked `<!-- v2_core_record:ID -->`.
  No shared display file is written from this path.
- Runs come in two series. 'v2' is the research series: READY, the formal registration and the storage
  reserve are checked before each start. 'rehearsal' is technical practice of the same path in its own
  workspace with its own protocol; it can never be recorded as research and research status never counts it.
- Cells come from the READY input (cells.json order) or, for a rehearsal, from its plan.

Only the standard library is imported at module level; the v2 runtime is loaded when a run needs it.
"""
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

CORE_CONFIG = '04_プログラム/config/jdrt_corrected_dynamic_v2_core.json'
CLI = Path(__file__).with_name('jdrt_v2_cli.py')
HOLDS = ('running', 'unrecorded', 'partial_records', 'record_identity_mismatch', 'unresolved_failures',
         'unresolved_launches', 'pending_record_journals', 'foreign_running_manifests', 'active_native_processes',
         'superseded_mismatch')
RUN_ID = r'[a-zA-Z0-9_-]{1,40}'
READY_IDENTITIES = ('series_id', 'input_id', 'parameter_sha256', 'input_manifest_sha256', 'implementation_sha256',
                    'core_config_sha256', 'formal_registration_sha256', 'test_source_sha256')
# Review H1: every research ledger row carries the READY identities it was recorded under; a row whose
# identities differ from the current READY no longer counts (status) and blocks later records.
ROW_BINDING_KEYS = ('formal_registration_sha256', 'input_manifest_sha256', 'parameter_sha256')
REHEARSAL_BINDING_KEYS = ('plan_sha256',)
# Review L5: the research series never writes the v1 record files or the files of the older v2 series.
V1_CONFIG = '04_プログラム/config/jdrt_realtime_choice_v1.json'
OLDER_SERIES_PREFIX = 'JDRT-v2_'
# Technical amendment 3 (2026-12-25, JD-20261225-v2-c052-spillback-stop): the only files whose change may leave
# a stored run valid. The executor and everything it imports are not in this list; core and cli only start it.
VALIDATOR_SIDE = ('04_プログラム/scripts/jdrt_v2_actor_audit.py', '04_プログラム/scripts/jdrt_v2_cli.py',
                  '04_プログラム/scripts/jdrt_v2_core.py', '04_プログラム/scripts/jdrt_v2_validate.py')
MAXIMUM_WORKERS = 16
FOREIGN_PATTERNS = ('runs/*/manifest.json', 'smoke/*/manifest.json', 'technical/*/manifest.json',
                    'technical/*/execution/manifest.json', '*/runs/*/manifest.json')


def stamp():
    return datetime.now(timezone(timedelta(hours=9))).isoformat()


def file_sha(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w', encoding='utf-8', newline='') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    for attempt in range(6):
        try:
            temporary.replace(path)
            break
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(.2)


def fsync_directory(path):
    """Persist a directory entry where the platform allows it (Windows cannot open a directory: skipped)."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        os.fsync(descriptor)
        return True
    except OSError:
        return False
    finally:
        os.close(descriptor)


def write_durably(path, data):
    """Write the whole file and fsync it (used for new files and backups only)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    fsync_directory(path.parent)


def append_bytes(path, data):
    """Append to an existing record file and fsync; earlier bytes are never rewritten (review M2)."""
    with path.open('ab') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def restore_exact(path, contents):
    """Return a record file to its exact original bytes (None: the file did not exist)."""
    if contents is None:
        if path.exists():
            path.unlink()
            fsync_directory(path.parent)
        return
    if path.exists() and path.read_bytes().startswith(contents):
        with path.open('r+b') as stream:
            stream.truncate(len(contents))
            stream.flush()
            os.fsync(stream.fileno())
    else:
        write_durably(path, contents)


def refuse_foreign_record_paths(root, paths):
    """Refuse v1 record files and the files of the older JDRT-v2_* series as v2 record targets."""
    root = Path(root).resolve()
    v1_files = set()
    if (root / V1_CONFIG).is_file():
        v1_files = {(root / name).resolve() for name in read_json(root / V1_CONFIG).get('record_files', [])}
    for path in paths:
        if Path(path).name.startswith(OLDER_SERIES_PREFIX):
            raise ValueError('Record path belongs to the older JDRT-v2_* series: ' + str(path))
        if Path(path).resolve() in v1_files:
            raise ValueError('Record path is a v1 record file: ' + str(path))


def journal_problem(directory):
    """Why a record transaction folder blocks writes, or None when it is settled."""
    path = directory / 'journal.json'
    if not path.exists():
        return ('no journal.json: the gateway stopped before its journal was written, so it changed no record '
                'file. Check, then settle it with: core recover-record --transaction-id ' + directory.name
                + ' --reason "..." (it compares the record files with any .before backups first)')
    journal = read_json(path)
    if journal.get('status') == 'PREPARED':
        return 'PREPARED journal: the write may be partial; restore with core recover-record'
    if journal.get('status') == 'ROLLED_BACK' and journal.get('rollback_verified') is not True:
        return 'rollback after a failed write was not confirmed; restore with core recover-record'
    return None


@contextmanager
def single_writer(workspace):
    directory = workspace / 'driver_logs'
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / 'writer.lock'
    if (directory / 'recovery.lock').exists():
        raise RuntimeError('Administrative writer recovery is in progress')
    with lock.open('x', encoding='utf-8') as stream:
        json.dump({'pid': os.getpid(), 'at_jst': stamp()}, stream)
    try:
        yield
    finally:
        lock.unlink()


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        raise ValueError('A positive process ID is required')
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    handle = api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE, no termination right
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: PID no longer exists
            return False
        raise ctypes.WinError(error)
    try:
        status = api.WaitForSingleObject(handle, 0)
        if status == 0x102:  # WAIT_TIMEOUT: still running
            return True
        if status == 0:  # WAIT_OBJECT_0: exited
            return False
        raise ctypes.WinError(ctypes.get_last_error())
    finally:
        api.CloseHandle(handle)


def reserved_executor_identity(launcher_pid, executor_pid, parent_pid, windows):
    """Windows venv redirectors keep a launcher alive above the actual Python."""
    return (all(isinstance(value, int) and value > 0 for value in (launcher_pid, executor_pid, parent_pid))
            and (executor_pid == launcher_pid or (windows and parent_pid == launcher_pid)))


@dataclass(frozen=True)
class Series:
    name: str
    root: Path
    protocol: str
    registration_id: str
    purpose: str
    research: bool
    workspace: Path
    record_files: tuple
    cells: tuple
    end_sec: object
    input_id: object
    plan_id: object = None
    run_id_digits: int = 3
    # Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go): read-only (record, ledger) pairs.
    superseded_records: tuple = ()
    # Technical amendment 3: earlier records of the same runs, whose stored output is validated again.
    revalidation: object = None


def marker(series, run_id):
    return f"<!-- {'v2_core_record' if series.research else 'v2_rehearsal_record'}:{run_id} -->"


def run_id_for(prefix, number, digits):
    text = str(number).zfill(digits)
    if number < 1 or len(text) > digits:
        raise ValueError('Run number does not fit the registered run-ID width')
    return prefix + text


def load_core_config(root):
    return read_json(Path(root) / CORE_CONFIG)


def _plan_folder(root, cfg, plan_id):
    if re.fullmatch(RUN_ID, plan_id or '') is None:
        raise ValueError('Use a simple rehearsal plan ID of at most 40 characters')
    return Path(root).resolve() / cfg['rehearsal']['workspace'] / plan_id


def series_view(root, name, plan_id=None, core_config=None):
    """The registered series (research 'v2') or one rehearsal plan, from stored JSON only.

    Research cells are those of the input named by the current READY receipt; without READY there is
    no registered cell to run. A rehearsal takes its cells, end and input from its plan.
    """
    root = Path(root).resolve()
    cfg = core_config if core_config is not None else load_core_config(root)
    digits = cfg['run_id_digits']
    if name == 'v2':
        if plan_id is not None:
            raise ValueError('The research series takes no rehearsal plan')
        workspace = root / cfg['workspace']
        receipt_path = workspace / 'preflight_ready.json'
        receipt = read_json(receipt_path) if receipt_path.is_file() else None
        input_id = receipt.get('input_id') if isinstance(receipt, dict) and receipt.get('status') == 'READY' else None
        cells = ()
        if input_id is not None:
            if re.fullmatch(RUN_ID, input_id) is None:
                raise ValueError('READY names an invalid input ID')
            cells = tuple(read_json(workspace / 'inputs' / input_id / 'cells.json'))
        record_files = tuple(root / name for name in cfg['record_files'])
        refuse_foreign_record_paths(root, record_files)
        superseded = superseded_record_sets(root, cfg, record_files)
        return Series('v2', root, cfg['protocol'], cfg['registration_id'], 'core', True, workspace,
                      record_files, cells, None, input_id, run_id_digits=digits, superseded_records=superseded,
                      revalidation=revalidation_spec(root, cfg, record_files, superseded))
    if name == 'rehearsal':
        folder = _plan_folder(root, cfg, plan_id)
        if not (folder / 'plan.json').is_file():
            raise ValueError('Rehearsal plan not found: ' + str(plan_id))
        plan = read_json(folder / 'plan.json')
        rehearsal = cfg['rehearsal']
        if (plan.get('plan_id') != plan_id or plan.get('protocol') != rehearsal['protocol']
                or plan.get('registration_id') != rehearsal['registration_id']
                or plan.get('research_record_permitted') is not False):
            raise ValueError('Rehearsal plan identity mismatch')
        return Series('rehearsal', root, rehearsal['protocol'], rehearsal['registration_id'], 'rehearsal', False,
                      folder, (folder / 'records/rehearsal_record.md', folder / 'records/rehearsal_ledger.jsonl'),
                      tuple(plan['cells']), plan['end_sec'], plan['input_id'], plan_id, digits)
    raise ValueError('Unknown series: ' + str(name))


def superseded_record_sets(root, cfg, record_files):
    """Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go).

    Earlier (record, ledger) pairs whose runs used an earlier implementation. They are evidence only: never
    written, never counted as accepted cells; their completed runs stop being 'unrecorded' holds.
    """
    current = {Path(p).resolve() for p in record_files}
    sets = []
    for entry in cfg.get('superseded_records', []):
        if (not isinstance(entry, dict) or len(entry.get('record_files', [])) != 2
                or not str(entry.get('reason', '')).strip() or not str(entry.get('decided', '')).strip()):
            raise ValueError('A superseded record set needs two files, a reason and a decision')
        files = tuple(root / name for name in entry['record_files'])
        refuse_foreign_record_paths(root, files)
        if any(p.resolve() in current for p in files):
            raise ValueError('A superseded record file is a current record file: ' + str(files))
        sets.append(files)
    return tuple(sets)


def revalidation_spec(root, cfg, record_files, superseded):
    """Technical amendment 3: the registered validator-only change, or None.

    Technical amendment 4: stored runs may come from several earlier versions. Each entry of `versions` is one:
    `differing_files` names every source that may differ from the current one, with the SHA the runs of that
    version carry; `ready_sha256` and `formal_registration_sha256` are the ones they were started under.
    `older_record_files` are the records before `record_files`: read-only, never used here.
    """
    entry = cfg.get('revalidation')
    if entry is None:
        return None
    files = tuple(root / name for name in entry['record_files'])
    refuse_foreign_record_paths(root, files)
    other = {Path(p).resolve() for p in (*record_files, *(p for pair in superseded for p in pair))}
    if (len(files) != 2 or any(p.resolve() in other for p in files)
            or not str(entry.get('reason', '')).strip() or not str(entry.get('decided', '')).strip()):
        raise ValueError('Revalidation needs its own two earlier record files, a reason and a decision')
    older = [tuple(root / name for name in pair) for pair in entry.get('older_record_files', [])]
    for pair in older:
        refuse_foreign_record_paths(root, pair)
        if any(p.resolve() in other | {f.resolve() for f in files} for p in pair):
            raise ValueError('An older record file is used elsewhere: ' + str(pair))
    versions = []
    for version in entry['versions']:
        differing = version['differing_files']
        if not differing or not set(differing) <= set(VALIDATOR_SIDE):
            raise ValueError('Only validator-side files may differ: ' + ', '.join(sorted(differing)))
        digests = [*differing.values(), version['ready_sha256'], version['formal_registration_sha256']]
        if any(re.fullmatch('[0-9a-f]{64}', str(value)) is None for value in digests):
            raise ValueError('Revalidation needs complete SHA-256 values')
        versions.append(dict(differing_files=dict(differing), ready_sha256=version['ready_sha256'],
                             formal_registration_sha256=version['formal_registration_sha256']))
    if not versions or any(a['differing_files'] == b['differing_files']
                           for i, a in enumerate(versions) for b in versions[:i]):
        raise ValueError('Revalidation needs distinct earlier versions')
    count, others = entry['earlier_recorded_runs'], entry['runs_without_earlier_record']
    if type(count) is not int or count < 1 or not isinstance(others, list) or len(set(others)) != len(others):
        raise ValueError('Revalidation needs the number of earlier rows and the runs that have none')
    return dict(earlier_recorded_runs=count, runs_without_earlier_record=tuple(others),
                record_files=files, versions=tuple(versions))


def validator_only_change(run_implementation, current, revalidation):
    """The registered earlier version of the run, or None: its sources differ from the current ones in exactly
    the files of that version, each with its registered SHA. Any other added, missing or changed source
    refuses."""
    if (revalidation is None or not isinstance(run_implementation, dict)
            or run_implementation.keys() != current.keys()):
        return None
    differing = {name: digest for name, digest in run_implementation.items() if digest != current[name]}
    return next((v for v in revalidation['versions'] if v['differing_files'] == differing), None)


# Fields later validators add to the actor audit, with their empty value (technical amendments 3 and 4).
NEW_ACTOR_FIELDS = {'spillback_blocked_terminal_pedestrians': [], 'spillback_blocked_terminal_pedestrian_count': 0,
                    'succession_blocked_terminal_pedestrians': [], 'succession_blocked_terminal_pedestrian_count': 0}


def report_differences(old, new):
    """Where a new report of the same stored output differs from its earlier report (technical amendment 3).

    Only these may differ: `revalidation`, which names the validator, and fields the earlier validator did not
    have (spillback, succession), which must be empty because the earlier report already passed. Every other
    value must be equal.
    """
    old, new = ({key: value for key, value in report.items() if key not in ('revalidation', 'validation_report')}
                for report in (old, new))
    problems = []
    actor = new.get('actor_stream')
    if isinstance(actor, dict):
        actor, earlier = dict(actor), old.get('actor_stream') or {}
        for key, empty in NEW_ACTOR_FIELDS.items():
            if key not in earlier and actor.pop(key, empty) != empty:
                problems.append('not_empty:actor_stream.' + key)
        new['actor_stream'] = actor

    def walk(a, b, path):
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b)):
                where = f'{path}.{key}' if path else str(key)
                if key not in a or key not in b:
                    problems.append(('added:' if key not in a else 'removed:') + where)
                else:
                    walk(a[key], b[key], where)
        elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
            for i, (x, y) in enumerate(zip(a, b)):
                walk(x, y, f'{path}[{i}]')
        elif a != b or type(a) is not type(b):
            problems.append('changed:' + path)
    # One JSON round trip, so that tuples and numbers compare as they are stored.
    walk(old, json.loads(json.dumps(new, ensure_ascii=False)), '')
    return problems


def _validate_in_worker(root, run_id):
    """One stored run in its own process: writes the usual validation report, no log and no record."""
    cfg = load_core_config(root)
    return CoreController(series_view(root, 'v2', core_config=cfg), cfg).validate(run_id)['validation_report']


def parent_view(series):
    """What the parent loop and the skill copies need, as root-relative POSIX paths."""
    return dict(name=series.name, plan_id=series.plan_id, protocol=series.protocol,
                registration_id=series.registration_id, purpose=series.purpose, research=series.research,
                workspace=series.workspace.relative_to(series.root).as_posix(),
                record_files=[p.relative_to(series.root).as_posix() for p in series.record_files],
                cells=list(series.cells), run_id_digits=series.run_id_digits)


def create_plan(root, cfg, plan_id, input_id, available_cells, cell_ids=None, cell_count=None, end_sec=None,
                duration=None):
    """Write a new rehearsal plan (never overwritten): cells, end and input of a technical practice run."""
    folder = _plan_folder(root, cfg, plan_id)
    rehearsal = cfg['rehearsal']
    if re.fullmatch(RUN_ID, input_id or '') is None:
        raise ValueError('Invalid input ID')
    end = rehearsal['default_end_sec'] if end_sec is None else end_sec
    if type(end) is not int or not 0 < end <= duration:
        raise ValueError('Rehearsal end must fall inside the study horizon')
    available = list(available_cells)
    if cell_ids is not None:
        known = {c['cell_id']: c for c in available}
        if not cell_ids or any(c not in known for c in cell_ids) or len(set(cell_ids)) != len(cell_ids):
            raise ValueError('Rehearsal cells must be distinct registered cells')
        cells = [known[c] for c in cell_ids]
    else:
        count = rehearsal['default_cell_count'] if cell_count is None else cell_count
        if type(count) is not int or not 0 < count <= len(available):
            raise ValueError('Rehearsal cell count must be between 1 and the registered cells')
        cells = available[:count]
    plan = dict(schema='jdrt_v2_rehearsal_plan_v1', plan_id=plan_id, input_id=input_id,
                protocol=rehearsal['protocol'], registration_id=rehearsal['registration_id'], cells=cells,
                end_sec=end, research_record_permitted=False, created_at_jst=stamp(),
                note='Technical rehearsal of the v2 core path; never a research record.')
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'plan.json').open('x', encoding='utf-8', newline='') as stream:
        json.dump(plan, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    # The parent loop reads the ledger before the first cell; an absent ledger stops it as unreadable.
    (folder / 'records').mkdir(exist_ok=True)
    (folder / 'records' / 'rehearsal_ledger.jsonl').open('xb').close()
    return plan


def verify_ready_receipt(receipt, current):
    """Each identity bound at READY must equal the current one, and READY must have been issued."""
    if not isinstance(receipt, dict):
        return {'receipt_present': False}
    checks = {'receipt_present': True, 'status_READY': receipt.get('status') == 'READY',
              'ready_issued': receipt.get('ready_issued') is True,
              'ready_checks_all_pass': receipt.get('ready_checks_all_pass') is True}
    for key in READY_IDENTITIES:
        checks[key] = key in current and receipt.get(key) == current[key]
    return checks


def current_identities(root, cfg, input_id):
    """The identities a READY receipt binds, computed now (loads the v2 runtime)."""
    from scripts.jdrt_realtime_choice_inputs import sha
    from scripts.jdrt_v2_inputs import CONFIG
    from scripts.jdrt_v2_preflight import test_source_sha256
    from scripts.jdrt_v2_runtime import implementation_shas, load_binding
    binding = load_binding(input_id)
    formal = Path(root) / cfg['formal_registration']
    return dict(series_id=cfg['series_id'], input_id=input_id, parameter_sha256=sha(CONFIG),
                input_manifest_sha256=sha(binding.inputs / 'manifest.json'),
                implementation_sha256=implementation_shas(), core_config_sha256=sha(Path(root) / CORE_CONFIG),
                formal_registration_sha256=sha(formal) if formal.is_file() else None,
                test_source_sha256=test_source_sha256(root, cfg['unit_test_modules']))


def verify_written(paths, planned, ledger, run_id, mark):
    saved = [json.loads(line) for line in ledger.read_text(encoding='utf-8').splitlines() if line.strip()]
    if (sum(r['run_id'] == run_id for r in saved) != 1
            or any(mark not in p.read_bytes().decode('utf-8') for p in paths if p != ledger)
            or any(p.read_bytes() != planned[p] for p in paths)):
        raise RuntimeError('Record verification failed')


def _ledger_rows(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()] \
        if path.exists() else []


def record_two_files(series, entry, text, already_locked=False):
    """Append one accepted entry to the Markdown record and the ledger; keep a recovery journal.

    A caught failure restores the exact original bytes. A crash leaves a PREPARED journal that blocks
    later starts until the dedicated recovery restores the files.
    """
    root = series.root
    paths = list(series.record_files)
    md, ledger = paths
    if (len(set(paths)) != 2 or md.suffix != '.md' or ledger.suffix != '.jsonl'
            or any(not p.resolve().is_relative_to(root) for p in paths)):
        raise ValueError('One Markdown record and one ledger inside the project are required')
    if not series.research and any(not p.resolve().is_relative_to(series.workspace) for p in paths):
        raise ValueError('Rehearsal records must stay inside the rehearsal workspace')
    refuse_foreign_record_paths(root, paths)
    if (entry.get('purpose') != series.purpose or entry.get('validation_status') != 'PASS'
            or entry.get('protocol') != series.protocol or entry.get('registration_id') != series.registration_id
            or entry.get('core_adoption_permitted') is not series.research):
        raise ValueError('Only validated entries of this series may be recorded')
    run_id = entry['run_id']
    if not re.fullmatch(RUN_ID, run_id):
        raise ValueError('Invalid record run ID')
    mark = marker(series, run_id)
    with (nullcontext() if already_locked else single_writer(series.workspace)):
        journals = series.workspace / 'record_transactions'
        journals.mkdir(parents=True, exist_ok=True)
        for directory in sorted(p for p in journals.iterdir() if p.is_dir()):
            problem = journal_problem(directory)
            if problem:
                raise RuntimeError(f'Unresolved record transaction blocks writes: {directory.name}: {problem}')
        rows = _ledger_rows(ledger)
        if (len({r['run_id'] for r in rows}) != len(rows) or len({r['cell_id'] for r in rows}) != len(rows)
                or any(r.get('protocol') != series.protocol for r in rows)):
            raise RuntimeError('Duplicate or foreign ledger entry')
        prior = next((r for r in rows if r['run_id'] == run_id), None)
        if prior is not None and any(prior.get(k) != entry.get(k) for k in (
                'protocol', 'registration_id', 'cell_id', 'implementation_sha256', 'input_manifest_sha256',
                'manifest_sha256')):
            raise RuntimeError('Existing recorded identity differs from validation')
        if any(r['cell_id'] == entry['cell_id'] and r['run_id'] != run_id for r in rows):
            raise RuntimeError('Registered cell already has another accepted run')
        original = {p: p.read_bytes() if p.exists() else None for p in paths}
        old = (original[md] or b'').decode('utf-8')
        if prior is not None and mark in old:
            return {'status': 'ALREADY_RECORDED', 'run_id': run_id}
        planned = {md: original[md] if mark in old else (old + '\n\n' + mark + '\n' + text.strip() + '\n').encode('utf-8'),
                   ledger: (original[ledger] or b'') + (
                       (json.dumps(entry, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
                       if prior is None else b'')}
        transaction = journals / (run_id + '_' + datetime.now().strftime('%Y%m%dT%H%M%S%f'))
        transaction.mkdir(exist_ok=False)
        fsync_directory(journals)
        journal = {'status': 'PREPARED', 'run_id': run_id, 'pid': os.getpid(), 'files': [],
                   'write_mode': 'append'}

        def digest(value):
            return hashlib.sha256(value).hexdigest()
        for i, path in enumerate(paths):
            contents = original[path]
            if contents is not None:
                write_durably(transaction / f'{i}.before', contents)
            write_durably(transaction / f'{i}.planned', planned[path])
            journal['files'].append({'path': path.relative_to(root).as_posix(), 'existed': contents is not None,
                                     'backup': f'{i}.before' if contents is not None else None,
                                     'sha256_before': digest(contents) if contents is not None else None,
                                     'planned': f'{i}.planned', 'sha256_planned': digest(planned[path])})
        journal_path = transaction / 'journal.json'
        save_json(journal_path, journal)
        fsync_directory(transaction)
        try:
            for path in paths:
                if planned[path] == original[path]:
                    continue
                if original[path] is None:
                    write_durably(path, planned[path])
                elif planned[path].startswith(original[path]):
                    append_bytes(path, planned[path][len(original[path]):])
                else:
                    raise RuntimeError('Planned record bytes do not extend the original; nothing appended')
            verify_written(paths, planned, ledger, run_id, mark)
            journal.update(status='COMMITTED',
                           sha256_after={p.relative_to(root).as_posix(): digest(p.read_bytes()) for p in paths})
            save_json(journal_path, journal)
        except BaseException as error:
            restore_errors = []
            for path, contents in original.items():
                try:
                    restore_exact(path, contents)
                except OSError as failure:
                    restore_errors.append(f'{path.name}: {type(failure).__name__}: {failure}')
            try:
                verified = not restore_errors and all(
                    (p.read_bytes() == data if data is not None else not p.exists()) for p, data in original.items())
            except OSError as failure:
                restore_errors.append(f'verification: {type(failure).__name__}: {failure}')
                verified = False
            # An unverified rollback stays a hold (journal_problem) until core recover-record restores it.
            journal.update(status='ROLLED_BACK', error_type=type(error).__name__, error=str(error),
                           rollback_verified=verified, restore_errors=restore_errors)
            save_json(journal_path, journal)
            raise
    return {'status': 'RECORDED', 'run_id': run_id, 'transaction': transaction.relative_to(root).as_posix()}


class CoreController:
    """One series' lifecycle. Hooks (implementation, process_inventory, ready_state, spawn, run_executor,
    run_validator) are methods so that tests can replace them without processes or SUMO."""

    def __init__(self, series, core_config):
        self.series, self.config = series, core_config
        self.root, self.workspace = series.root, series.workspace
        self.logs = self.workspace / 'driver_logs'

    # --- hooks ---------------------------------------------------------------------------------------
    def implementation(self):
        from scripts.jdrt_v2_runtime import implementation_shas
        return implementation_shas()

    def process_inventory(self):
        if os.name != 'nt':
            return []
        command = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -in @('sumo.exe','sumo-gui.exe') -or "
                   "($_.Name -like 'python*' -and $_.CommandLine -like '*jdrt_v2_cli.py*core*execute*') } | "
                   "Select-Object ProcessId,Name | ConvertTo-Json -Compress")
        result = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', command],
                                capture_output=True, text=True, check=True)
        data = json.loads(result.stdout) if result.stdout.strip() else []
        return data if isinstance(data, list) else [data]

    def ready_state(self):
        """(READY holds now, receipt). A rehearsal needs no research READY."""
        if not self.series.research:
            return True, None
        path = self.workspace / 'preflight_ready.json'
        if not path.is_file():
            return False, None
        receipt = read_json(path)
        try:
            from scripts.jdrt_v2_preflight import formal_registration_check
            current = current_identities(self.root, self.config, receipt.get('input_id'))
            formal = formal_registration_check(self.root, self.config['formal_registration'],
                                               self.config['series_id'])
        except (OSError, ValueError, KeyError, TypeError):
            return False, receipt
        checks = verify_ready_receipt(receipt, current)
        return bool(all(checks.values()) and formal['ok'] and receipt.get('input_id') == self.series.input_id), receipt

    def spawn(self, command, stdout, stderr):
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
        child = subprocess.Popen(command, cwd=self.root, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                 creationflags=flags, start_new_session=os.name != 'nt')
        return child.pid

    def binding(self):
        from scripts.jdrt_v2_runtime import load_binding
        binding = load_binding(self.series.input_id)
        if self.series.research:
            return binding
        # A rehearsal runs the same inputs under its own protocol, so its files can never pass as research.
        return replace(binding, parameters=dict(binding.parameters, protocol=self.series.protocol,
                                                registration_id=self.series.registration_id))

    def record_binding(self):
        """The identities each ledger row must share with the current READY (or rehearsal plan)."""
        if not self.series.research:
            plan = self.workspace / 'plan.json'
            return {'plan_sha256': file_sha(plan) if plan.is_file() else None}
        path = self.workspace / 'preflight_ready.json'
        if not path.is_file():
            return None
        receipt = read_json(path)
        if receipt.get('status') != 'READY' or any(receipt.get(k) is None for k in ROW_BINDING_KEYS):
            return None
        return {**{k: receipt[k] for k in ROW_BINDING_KEYS}, 'ready_sha256': file_sha(path)}

    def binding_keys(self):
        return ROW_BINDING_KEYS if self.series.research else REHEARSAL_BINDING_KEYS

    def run_executor(self, cell, run_id):
        from scripts.jdrt_v2_executor import run
        if self.series.research:
            attachments = {'preflight_ready.json': self.workspace / 'preflight_ready.json',
                           'formal_registration.json': self.root / self.config['formal_registration']}
            return run(cell['cell_id'], run_id, binding=self.binding(), purpose='core', smoke_end=None,
                       attachments=attachments)
        return run(cell['cell_id'], run_id, binding=self.binding(), purpose='rehearsal',
                   smoke_end=self.series.end_sec, run_root=self.workspace)

    def run_validator(self, run_id, folder, manifest):
        from scripts.jdrt_v2_validate import validate_run
        binding = self.binding()
        if not self.series.research:
            return validate_run(binding, run_id, 'rehearsal', run_root=self.workspace)
        from scripts.jdrt_v2_preflight import decisions_check, formal_registration_check
        ready, _ = self.ready_state()
        formal = formal_registration_check(self.root, self.config['formal_registration'], self.config['series_id'])
        decided = decisions_check(self.config, binding.parameters['v2'])
        receipt = self.workspace / 'preflight_ready.json'
        decisions = self.config['user_decisions']
        context = dict(ready_verified=bool(ready and formal['ok']),
                       ready_sha256=file_sha(receipt) if receipt.is_file() else None,
                       formal_registration_sha256=formal['sha256'], decisions=decisions,
                       pending_decisions=decided['pending'] + ['invalid:' + p for p in decided['problems']],
                       reference_workspace=decisions['legacy_core_v1_comparison'].get('reference_workspace'))
        if self.is_revalidated(manifest, binding.implementation):
            context['revalidated_run'] = dict(validator_only_change(
                manifest['implementation_sha256'], binding.implementation, self.series.revalidation))
        reference = self.superseded_reference(run_id, manifest)
        if reference is not None:
            context['superseded_reference'] = reference
        return validate_run(binding, run_id, 'core', core_context=context)

    def superseded_reference(self, run_id, manifest):
        """Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go): the superseded run of the same
        cell, which the rerun must reproduce byte for byte (only the validator changed). None if the cell has
        none; any superseded problem refuses validation instead of skipping the comparison."""
        found, problems = self.superseded({row['run_id'] for row in _ledger_rows(self.series.record_files[1])})
        if problems:
            raise RuntimeError('Superseded records do not verify: ' + json.dumps(problems, ensure_ascii=False))
        matches = sorted((rid, path) for rid, (path, m, _) in found.items()
                         if rid != run_id and m.get('cell_id') == manifest.get('cell_id'))
        if not matches:
            return None
        references = [{'run_id': rid, 'folder': path.parent.relative_to(self.root).as_posix(),
                       'manifest_sha256': file_sha(path)} for rid, path in matches]
        # V2 amendment 2 (2026-12-23, JD-20261223-v2-amendment2-go): with two superseded record sets a cell can
        # have one superseded run in each. The rerun must reproduce every one of them (all compared, none
        # skipped). One match keeps the single-reference form, so reports of one-set reruns are unchanged.
        return references[0] if len(references) == 1 else references

    # --- technical amendment 3: stored output validated again ------------------------------------------
    def is_revalidated(self, manifest, current):
        return (manifest.get('implementation_sha256') != current
                and validator_only_change(manifest.get('implementation_sha256'), current,
                                          self.series.revalidation) is not None)

    def prior_rows(self):
        """run_id -> row of the earlier records; refuses anything but validated rows in registered order."""
        if self.series.revalidation is None:
            return {}
        path = self.series.revalidation['record_files'][1]
        if not path.is_file():
            raise RuntimeError('Earlier ledger is missing: ' + path.relative_to(self.root).as_posix())
        rows = _ledger_rows(path)
        # Without this, a missing or cut earlier ledger would silently skip the comparison with it.
        if len(rows) != self.series.revalidation['earlier_recorded_runs']:
            raise RuntimeError(f"Earlier ledger has {len(rows)} rows, registered: "
                               f"{self.series.revalidation['earlier_recorded_runs']}")
        if ([r.get('cell_id') for r in rows] != [c['cell_id'] for c in self.series.cells[:len(rows)]]
                or len({r.get('run_id') for r in rows}) != len(rows)
                or any(r.get('protocol') != self.series.protocol or r.get('purpose') != self.series.purpose
                       or r.get('registration_id') != self.series.registration_id
                       or r.get('validation_status') != 'PASS' for r in rows)):
            raise RuntimeError('Earlier ledger is not the validated registered prefix')
        return {r['run_id']: r for r in rows}

    def prior_differences(self, run_id, manifest_sha256, report):
        """Differences from the earlier report of a run in the earlier ledger; None only for a run registered
        as having no row there."""
        row = self.prior_rows().get(run_id)
        if row is None:
            return None if run_id in self.series.revalidation['runs_without_earlier_record'] else ['no_earlier_record']
        proof = self.root / row['validation_report']
        if row['manifest_sha256'] != manifest_sha256:
            return ['manifest_sha256']
        if not proof.is_file() or file_sha(proof) != row['validation_report_sha256']:
            return ['earlier_validation_report_sha256']
        return report_differences(read_json(proof), report)

    def saved_report(self, run_id, manifest_path, manifest, name):
        """A stored validation report that still describes these files, validator, READY and registration.

        It may replace the second validation inside `record`; every output is hashed again here.
        """
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.workspace / 'validation') or not path.is_file():
            raise RuntimeError('A saved report must be a file of this series validation folder')
        report, current, binding = read_json(path), self.implementation(), self.record_binding()
        if (report.get('run_id') != run_id or report.get('purpose') != self.series.purpose
                or report.get('manifest_sha256') != file_sha(manifest_path) or binding is None
                or not self.series.research):
            raise RuntimeError('Saved report names another run, manifest or series')
        if self.is_revalidated(manifest, current):
            made = report.get('revalidation') or {}
            same = (made.get('validator_implementation_sha256') == current
                    and made.get('current_ready_sha256') == binding['ready_sha256']
                    and made.get('current_formal_registration_sha256') == binding['formal_registration_sha256'])
        else:
            same = (manifest['implementation_sha256'] == current and 'revalidation' not in report
                    and report.get('checks', {}).get('current_implementation') is True
                    and manifest.get('preflight_ready_sha256') == binding['ready_sha256']
                    and manifest.get('formal_registration_sha256') == binding['formal_registration_sha256'])
        if not same:
            raise RuntimeError('Saved report was made under another validator, READY or registration')
        changed = [n for n, digest in manifest['output_sha256'].items()
                   if not (manifest_path.parent / n).is_file() or file_sha(manifest_path.parent / n) != digest]
        if changed:
            raise RuntimeError('Run output changed since validation: ' + ', '.join(sorted(changed)))
        return dict(report, validation_report=path.relative_to(self.root).as_posix())

    def revalidation_targets(self):
        """(run_id, manifest path, manifest) of every stored run to validate again, in registered order."""
        if self.series.revalidation is None:
            raise RuntimeError('No revalidation is registered')
        current, prior = self.implementation(), self.prior_rows()
        runs = {m['run_id']: (path, m) for path, m in self.core_records()
                if m['status'] == 'COMPLETED' and self.is_revalidated(m, current)}
        missing = sorted(set(prior) - set(runs))
        if missing:
            raise RuntimeError('Earlier recorded runs are missing or have other sources: ' + ', '.join(missing))
        others = set(runs) - set(prior)
        if others != set(self.series.revalidation['runs_without_earlier_record']):
            raise RuntimeError('Stored runs without an earlier record differ from the registered ones: '
                               + ', '.join(sorted(others)))
        order = {c['cell_id']: i for i, c in enumerate(self.series.cells)}
        chosen = sorted(runs, key=lambda rid: order[runs[rid][1]['cell_id']])
        if [order[runs[rid][1]['cell_id']] for rid in chosen] != list(range(len(chosen))):
            raise RuntimeError('Stored runs are not one run per cell of the registered prefix')
        return [(rid, *runs[rid]) for rid in chosen]

    def validate_parallel(self, run_ids, workers):
        """run_id -> report path, or the exception; each run in a fresh process, so memory is returned."""
        outcomes = {}
        with ProcessPoolExecutor(max_workers=workers, max_tasks_per_child=1,
                                 mp_context=multiprocessing.get_context('spawn')) as pool:
            futures = {pool.submit(_validate_in_worker, self.root, run_id): run_id for run_id in run_ids}
            for done in as_completed(futures):
                run_id = futures[done]
                error = done.exception()
                outcomes[run_id] = error if error is not None else done.result()
                print(f'{stamp()} {len(outcomes)}/{len(futures)} {run_id} '
                      + ('validated' if error is None else f'{type(error).__name__}: {error}'),
                      file=sys.stderr, flush=True)
        return outcomes

    def reusable_report(self, run_id, path, manifest):
        """The newest saved PASS of an interrupted revalidation that `record` would accept, else None. A refused
        validation is always made again: its cause (a locked file, for example) may be gone."""
        found = sorted((self.workspace / 'validation').glob(f'{self.series.purpose}_{run_id}_2*.json'), reverse=True)
        for proof in found:
            try:
                if read_json(proof).get('status') == 'PASS':
                    return self.saved_report(run_id, path, manifest, proof)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
                continue
        return None

    def revalidate(self, workers, record=False):
        """Validate the stored output of every earlier run again, in parallel; then record them one by one.

        Nothing is recorded unless every run passes and every earlier recorded run gives the same report.
        """
        if type(workers) is not int or not 1 <= workers <= MAXIMUM_WORKERS:
            raise ValueError(f'Workers must be between 1 and {MAXIMUM_WORKERS}')
        if not self.ready_state()[0]:
            raise RuntimeError('Current READY evidence (receipt, registration, sources) required')
        self.assert_idle(allow_unrecorded=True)
        targets = self.revalidation_targets()
        earlier = self.series.revalidation['record_files']
        before = {p: file_sha(p) for p in earlier}
        # A run recorded before an interruption keeps the report its ledger row names (status() checked it).
        done = {row['run_id']: row['validation_report'] for row in self.ledger()}
        reports = {rid: (dict(read_json(self.root / done[rid]), validation_report=done[rid]) if rid in done
                         else self.reusable_report(rid, path, m)) for rid, path, m in targets}
        # The largest first: the last long one then never runs alone.
        size = {rid: (path.parent / 'actor_observations.csv.gz').stat().st_size for rid, path, _ in targets}
        open_runs = sorted((rid for rid in reports if reports[rid] is None), key=lambda rid: (-size[rid], rid))
        outcomes = self.validate_parallel(open_runs, workers) if open_runs else {}
        rows = []
        for rid, path, m in targets:
            row = {'run_id': rid, 'cell_id': m['cell_id'], 'reused_report': reports[rid] is not None}
            rows.append(row)
            outcome = outcomes.get(rid)
            if isinstance(outcome, BaseException):
                row['problems'] = [f'{type(outcome).__name__}: {outcome}']
                continue
            try:
                report = reports[rid] or self.saved_report(rid, path, m, outcome)
            except (RuntimeError, ValueError, KeyError) as error:
                row['problems'] = [f'{type(error).__name__}: {error}']
                continue
            differences = self.prior_differences(rid, report['manifest_sha256'], report)
            problems = [] if report.get('status') == 'PASS' else ['status:' + str(report.get('status'))]
            problems += ['check:' + k for k, v in sorted(report.get('checks', {}).items()) if v is not True]
            if report.get('core_adoption_permitted') is not True:
                problems.append('core_adoption_not_permitted')
            row.update(validation_report=report['validation_report'],
                       validation_report_sha256=file_sha(self.root / report['validation_report']),
                       earlier_record=differences is not None, problems=problems + (differences or []))
        accepted = all(not row['problems'] for row in rows)
        result = {'status': 'ALL_PASS_NOT_RECORDED' if accepted else 'STOPPED_NOTHING_RECORDED', 'workers': workers,
                  'at_jst': stamp(), 'runs': rows, 'validated_now': len(open_runs),
                  'earlier_records_sha256': {p.relative_to(self.root).as_posix(): d for p, d in before.items()}}
        summary = self.workspace / 'validation' / (
            'revalidation_' + datetime.now().strftime('%Y%m%dT%H%M%S%f') + '.json')
        result['summary'] = summary.relative_to(self.root).as_posix()
        save_json(summary, result)
        if accepted and record:
            for row in rows:
                row['record'] = self.record(row['run_id'], row['validation_report'])['status']
                save_json(summary, dict(result, status='RECORDING'))
            if any(file_sha(p) != digest for p, digest in before.items()):
                raise RuntimeError('Earlier record files changed during revalidation')
            state = self.status()
            holds = {k: state[k] for k in HOLDS if state[k]}
            result.update(status='RECORDED' if not holds and state['recorded_cells'] == len(rows)
                          else 'RECORDED_WITH_HOLDS', holds=holds, recorded_cells=state['recorded_cells'],
                          next_cell=state['next_cell'],
                          record_files_sha256={p.relative_to(self.root).as_posix(): file_sha(p)
                                               for p in self.series.record_files})
            save_json(summary, result)
        return result

    # --- state ---------------------------------------------------------------------------------------
    def core_records(self):
        return [(path, read_json(path)) for path in sorted(self.workspace.glob('runs/*/manifest.json'))]

    def technical_records(self):
        if not self.series.research:
            return []
        return [(path, read_json(path)) for pattern in ('smoke/*/manifest.json', 'technical/*/execution/manifest.json')
                for path in sorted(self.workspace.glob(pattern))]

    def superseded(self, current_run_ids):
        """Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go).

        (run_id -> (manifest path, manifest, superseded row), problems). A row counts only when its manifest
        under runs/ still has the recorded SHA, is COMPLETED, and was made under an implementation other
        than the current one, and the run is absent from the current ledger. Any other row, a duplicate or
        a missing superseded ledger is a problem (hold 'superseded_mismatch'), never silently passed.
        """
        found, problems = {}, []
        if not self.series.superseded_records:
            return found, problems
        current = self.implementation()
        for _, ledger_path in self.series.superseded_records:
            if not ledger_path.is_file():
                problems.append('missing:' + ledger_path.relative_to(self.root).as_posix())
                continue
            for row in _ledger_rows(ledger_path):
                run_id = row.get('run_id') if isinstance(row, dict) else None
                ok = (isinstance(run_id, str) and re.fullmatch(RUN_ID, run_id) is not None
                      and run_id not in found and run_id not in current_run_ids)
                path = self.workspace / 'runs' / run_id / 'manifest.json' if ok else None
                ok = ok and path.is_file() and file_sha(path) == row.get('manifest_sha256')
                manifest = read_json(path) if ok else {}
                ok = (ok and manifest.get('run_id') == run_id and manifest.get('status') == 'COMPLETED'
                      and manifest.get('purpose') == self.series.purpose
                      and manifest.get('cell_id') == row.get('cell_id')
                      and manifest.get('implementation_sha256') == row.get('implementation_sha256')
                      and row.get('implementation_sha256') != current)
                if ok:
                    found[run_id] = (path, manifest, row)
                else:
                    problems.append(str(run_id))
        return found, problems

    def superseded_run_ids(self):
        """Every run ID named by a superseded ledger, whether or not its row passes the checks."""
        return {row.get('run_id') for _, path in self.series.superseded_records
                for row in _ledger_rows(path) if isinstance(row, dict)}

    def ledger(self):
        rows = _ledger_rows(self.series.record_files[1])
        cells = {c['cell_id'] for c in self.series.cells}
        if (len({r['run_id'] for r in rows}) != len(rows) or len({r['cell_id'] for r in rows}) != len(rows)
                or any(r.get('protocol') != self.series.protocol or r.get('purpose') != self.series.purpose
                       or r.get('registration_id') != self.series.registration_id
                       or r.get('validation_status') != 'PASS' or r.get('cell_id') not in cells
                       or r.get('core_adoption_permitted') is not self.series.research for r in rows)):
            raise RuntimeError('Duplicate, unvalidated or foreign ledger entry')
        return rows

    def find(self, run_id, include_technical=False):
        """A core (or rehearsal) run; recovery may also name a smoke or fixture run of the research workspace."""
        if not re.fullmatch(RUN_ID, run_id):
            raise ValueError('Invalid run ID')
        paths = [self.workspace / 'runs' / run_id / 'manifest.json']
        if include_technical and self.series.research:
            paths += [self.workspace / 'smoke' / run_id / 'manifest.json',
                      self.workspace / 'technical' / run_id / 'execution' / 'manifest.json']
        found = [p for p in paths if p.is_file()]
        if len(found) != 1:
            raise ValueError('Run ID is not a run of this series, or is ambiguous: ' + run_id)
        manifest = read_json(found[0])
        expected = self.series.purpose if found[0] == paths[0] else manifest.get('purpose')
        if manifest.get('run_id') != run_id or manifest.get('purpose') != expected:
            raise ValueError('Run manifest belongs to another run or purpose')
        return found[0], manifest

    def journal_problems(self):
        problems = {}
        for directory in sorted((self.workspace / 'record_transactions').glob('*')):
            if directory.is_dir():
                problem = journal_problem(directory)
                if problem:
                    problems[directory.name] = problem
        return problems

    def pending_journals(self):
        return sorted(self.journal_problems())

    def foreign_running(self):
        experiments = self.workspace.parent if self.series.research else self.workspace.parent.parent
        found = []
        for sibling in sorted(experiments.iterdir()) if experiments.is_dir() else []:
            if not sibling.is_dir() or sibling == self.workspace:
                continue
            for pattern in FOREIGN_PATTERNS:
                for path in sibling.glob(pattern):
                    if path.is_relative_to(self.workspace):
                        continue
                    if read_json(path).get('status') == 'RUNNING':
                        found.append(path.relative_to(self.root).as_posix())
        return sorted(set(found))

    def status(self, inspect_processes=False, with_ready=False):
        records, ledger = self.core_records(), self.ledger()
        pending_journals = self.pending_journals()
        pending_runs = set()
        for name in pending_journals:
            path = self.workspace / 'record_transactions' / name / 'journal.json'
            pending_runs.add(read_json(path).get('run_id') if path.exists() else name.rsplit('_', 1)[0])
        by_id = {m['run_id']: (path, m) for path, m in records}
        if len(by_id) != len(records):
            raise RuntimeError('Ambiguous run IDs')
        # Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go): evidence runs, not holds.
        superseded, superseded_problems = self.superseded({row['run_id'] for row in ledger})
        recorded, partial, bad_identity = set(), [], []
        current = self.implementation()
        binding = self.record_binding()
        md = self.series.record_files[0]
        text = md.read_bytes().decode('utf-8') if md.exists() else ''
        for row in ledger:
            if row['run_id'] in pending_runs:
                partial.append(row['run_id'])
                continue
            matched = by_id.get(row['run_id'])
            proof = self.root / row.get('validation_report', '')
            valid = (matched is not None and matched[1]['cell_id'] == row['cell_id']
                     and matched[1]['status'] == 'COMPLETED' and file_sha(matched[0]) == row['manifest_sha256']
                     and (row['implementation_sha256'] == current
                          # Technical amendment 3: a stored run validated again by the current validator.
                          or (row.get('validator_implementation_sha256') == current
                              and self.is_revalidated(matched[1], current)
                              and row['implementation_sha256'] == matched[1]['implementation_sha256']))
                     and proof.is_file()
                     and binding is not None and all(row.get(k) == binding[k] for k in self.binding_keys())
                     and file_sha(proof) == row['validation_report_sha256'])
            if valid:
                validation = read_json(proof)
                valid = (validation.get('status') == 'PASS'
                         and validation.get('core_adoption_permitted') is self.series.research)
            if not valid:
                bad_identity.append(row['run_id'])
            elif marker(self.series, row['run_id']) in text:
                recorded.add(row['run_id'])
            else:
                partial.append(row['run_id'])
        running = [m['run_id'] for _, m in records + self.technical_records()
                   if m.get('status') == 'RUNNING' and m['run_id'] not in superseded]
        diagnosed = {p.name[:-len('.diagnosis.json')] for p in self.logs.glob('*.diagnosis.json')}
        launch_holds = sorted(read_json(p)['run_id'] for p in self.logs.glob('*.state.json')
                              if read_json(p)['run_id'] not in by_id and read_json(p)['run_id'] not in diagnosed)
        unresolved = [m['run_id'] for _, m in records if m['status'] in ('FAILED', 'INVALID')
                      and m['run_id'] not in diagnosed and m['run_id'] not in superseded]
        unrecorded = [m['run_id'] for _, m in records if m['status'] == 'COMPLETED' and m['run_id'] not in recorded
                      and m['run_id'] not in superseded]
        accepted = {row['cell_id'] for row in ledger if row['run_id'] in recorded}
        state = {'series': self.series.name, 'plan_id': self.series.plan_id, 'protocol': self.series.protocol,
                 'registration_id': self.series.registration_id, 'research_series': self.series.research,
                 'registered_cells': len(self.series.cells), 'recorded_cells': len(accepted),
                 'running': running, 'unrecorded': unrecorded, 'partial_records': partial,
                 'record_identity_mismatch': bad_identity, 'unresolved_failures': unresolved,
                 'unresolved_launches': launch_holds, 'pending_record_journals': pending_journals,
                 'foreign_running_manifests': self.foreign_running(),
                 'active_native_processes': self.process_inventory() if inspect_processes else [],
                 'next_cell': next((c for c in self.series.cells if c['cell_id'] not in accepted), None),
                 'failed': [m['run_id'] for _, m in records if m['status'] == 'FAILED'],
                 'record_journal_problems': self.journal_problems(),
                 'superseded_mismatch': superseded_problems, 'superseded_runs': sorted(superseded),
                 'core_ready': False, 'core_start_available': False}
        if with_ready:
            ready, _ = self.ready_state()
            state['core_ready'] = bool(ready)
            state['core_start_available'] = (state['core_ready'] and state['next_cell'] is not None
                                             and not any(state[k] for k in HOLDS)
                                             and not (self.logs / 'writer.lock').exists())
        return state

    def assert_idle(self, allow_unrecorded=False, allow_journals=False):
        state = self.status(inspect_processes=True)
        keys = ['running', 'record_identity_mismatch', 'unresolved_failures', 'unresolved_launches',
                'active_native_processes', 'foreign_running_manifests', 'superseded_mismatch']
        if not allow_unrecorded:
            keys += ['unrecorded', 'partial_records']
        if not allow_journals:
            keys += ['pending_record_journals']
        blocked = {key: state[key] for key in keys if state[key]}
        if blocked:
            raise RuntimeError('Current work blocks mutation: ' + json.dumps(blocked, ensure_ascii=False))
        return state

    # --- start ---------------------------------------------------------------------------------------
    def launch(self, run_id):
        """Reserve one new ID before creating its detached executor."""
        if not re.fullmatch(RUN_ID, run_id):
            raise ValueError('Use a new simple run ID of at most 40 characters')
        with single_writer(self.workspace):
            state = self.assert_idle()
            if state['next_cell'] is None:
                return {'status': 'ALL_RECORDED'}
            ready, receipt = self.ready_state()
            if not ready:
                raise RuntimeError('Current READY evidence (receipt, registration, sources) required')
            reserve = (receipt['storage']['one_run_reserve_bytes'] if self.series.research
                       else self.config['storage']['margin_bytes'])
            if shutil.disk_usage(self.workspace).free < reserve:
                raise RuntimeError('Insufficient free storage for the next complete run')
            path = self.logs / (run_id + '.state.json')
            if path.exists() or (self.workspace / 'runs' / run_id).exists():
                raise RuntimeError('Run ID has already been used')
            cell = state['next_cell']
            series = ['--series', self.series.name] + (['--plan-id', self.series.plan_id]
                                                        if self.series.plan_id else [])
            command = [sys.executable, '-X', 'utf8', str(CLI), 'core', *series, 'execute',
                       '--run-id', run_id, '--cell-id', cell['cell_id']]
            ready_path = self.workspace / 'preflight_ready.json'
            launch = {'run_id': run_id, 'cell_id': cell['cell_id'], 'purpose': self.series.purpose,
                      'series': self.series.name, 'plan_id': self.series.plan_id, 'status': 'PREPARED',
                      'at_jst': stamp(), 'pid': None, 'parent_pid': os.getpid(), 'command': command,
                      'implementation_sha256': self.implementation(),
                      'ready_sha256': file_sha(ready_path) if self.series.research else None}
            save_json(path, launch)
            try:
                with (self.logs / (run_id + '.stdout.log')).open('xb') as stdout, \
                        (self.logs / (run_id + '.stderr.log')).open('xb') as stderr:
                    pid = self.spawn(command, stdout, stderr)
                launch.update(status='LAUNCHED', pid=pid)
                save_json(path, launch)
            except BaseException as error:
                # PREPARED remains a hold until explicit recovery, even when the start failed.
                launch.update(error_type=type(error).__name__, error=str(error))
                save_json(path, launch)
                raise
            return {'status': 'STARTED', 'run_id': run_id, 'cell_id': cell['cell_id'], 'pid': pid,
                    'series': self.series.name, 'state_path': path.relative_to(self.root).as_posix()}

    def execute(self, run_id, cell_id):
        path = self.logs / (run_id + '.state.json')
        launch = None
        for _ in range(100):  # the parent writes the child PID right after the start; wait at most 10 s
            try:
                launch = read_json(path)
            except (PermissionError, FileNotFoundError, ValueError):
                # Review L3: the launcher may be replacing the file atomically at this moment.
                launch = None
                time.sleep(.1)
                continue
            if launch.get('status') == 'LAUNCHED':
                break
            time.sleep(.1)
        if launch is None:
            raise RuntimeError('Reserved launch state stayed unreadable for 10 s; nothing was run')
        launcher_pid = launch.get('pid')
        expected_ready = file_sha(self.workspace / 'preflight_ready.json') if self.series.research else None
        cell = next((c for c in self.series.cells if c['cell_id'] == cell_id), None)
        if (launch['status'] != 'LAUNCHED' or cell is None
                or not reserved_executor_identity(launcher_pid, os.getpid(), os.getppid(), os.name == 'nt')
                or not pid_alive(launcher_pid) or launch['run_id'] != run_id
                or launch['cell_id'] != cell_id or launch['purpose'] != self.series.purpose
                or launch.get('series') != self.series.name or launch.get('plan_id') != self.series.plan_id
                or launch['implementation_sha256'] != self.implementation()
                or launch['ready_sha256'] != expected_ready):
            raise RuntimeError('Executor is not the reserved child with current source/evidence')
        launch.update(launcher_pid=launcher_pid, executor_pid=os.getpid(), executor_parent_pid=os.getppid(),
                      pid=os.getpid(), executor_started_at_jst=stamp())
        save_json(path, launch)
        return self.run_executor(cell, run_id)

    # --- after the run -------------------------------------------------------------------------------
    def check(self, run_id):
        path, m = self.find(run_id)
        progress = path.parent / 'progress.json'
        return {'run_id': run_id, 'status': m['status'],
                'pid_alive': pid_alive(m['pid']) if m['status'] == 'RUNNING' else False,
                'progress': read_json(progress) if progress.exists() else None, 'error': m.get('error')}

    def validate(self, run_id):
        path, manifest = self.find(run_id)
        report = self.run_validator(run_id, path.parent, manifest)
        target = self.workspace / 'validation' / (
            f"{self.series.purpose}_{run_id}_{datetime.now().strftime('%Y%m%dT%H%M%S%f')}.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('x', encoding='utf-8', newline='') as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
        return dict(report, validation_report=target.relative_to(self.root).as_posix())

    def record(self, run_id, validated_report=None):
        """Validate and record the next run. A saved report replaces this validation only after `saved_report`
        has bound it to the run, the validator, READY and the output bytes as they are now."""
        with single_writer(self.workspace):
            state = self.assert_idle(allow_unrecorded=True)
            path, m = self.find(run_id)
            text = self.series.record_files[0]
            if (any(r['run_id'] == run_id for r in self.ledger()) and text.exists()
                    and marker(self.series, run_id) in text.read_bytes().decode('utf-8')):
                return {'status': 'ALREADY_RECORDED', 'run_id': run_id}
            if state['next_cell'] is None or m.get('cell_id') != state['next_cell']['cell_id']:
                raise RuntimeError('Record order: only the next registered cell may be recorded')
            v = (self.validate(run_id) if validated_report is None
                 else self.saved_report(run_id, path, m, validated_report))
            if self.series.research:
                if v.get('status') != 'PASS' or v.get('core_adoption_permitted') is not True:
                    raise RuntimeError('Core validation PASS with adoption permission required')
            else:
                if v.get('core_adoption_permitted') is not False:
                    raise RuntimeError('A rehearsal run can never carry adoption permission')
                if v.get('status') != 'PASS':
                    raise RuntimeError('Rehearsal validation PASS required')
            current = self.implementation()
            revalidated = self.is_revalidated(m, current)
            if ((m['implementation_sha256'] != current and not revalidated)
                    or file_sha(path) != v['manifest_sha256']):
                raise RuntimeError('Source identity changed before record')
            earlier = self.prior_differences(run_id, v['manifest_sha256'], v) if revalidated else None
            if earlier:
                raise RuntimeError('Revalidation differs from the earlier report: ' + '; '.join(earlier[:10]))
            binding = self.record_binding()
            if self.series.research and (binding is None
                                         or m['input_manifest_sha256'] != binding['input_manifest_sha256']):
                raise RuntimeError('Run input or the current READY binding differs; not recorded')
            proof = self.root / v['validation_report']
            # Copied from the validation report or manifest, never computed here.
            primary = v['type4_outcomes'] if 'type4_outcomes' in v else m.get('summary', {}).get('type4_outcomes')
            entry = {'protocol': self.series.protocol, 'registration_id': self.series.registration_id,
                     'purpose': self.series.purpose, 'run_id': run_id, 'cell_id': m['cell_id'],
                     **{k: m.get(k) for k in ('setting', 'scenario', 'seed', 'destination_policy', 'demand_level')},
                     'validation_status': 'PASS', 'validation_report': v['validation_report'],
                     'validation_report_sha256': file_sha(proof), 'manifest_sha256': v['manifest_sha256'],
                     'input_manifest_sha256': m['input_manifest_sha256'],
                     'implementation_sha256': m['implementation_sha256'], 'recorded_at_jst': stamp(),
                     'core_adoption_permitted': v['core_adoption_permitted'],
                     'research_record': self.series.research, 'primary': primary, **binding}
            if self.series.plan_id:
                entry['plan_id'] = self.series.plan_id
            again = ''
            if revalidated:
                # The run keeps its own implementation SHA; the validator that accepted it is named separately.
                entry.update(validator_implementation_sha256=current,
                             run_ready_sha256=m['preflight_ready_sha256'],
                             run_formal_registration_sha256=m['formal_registration_sha256'],
                             earlier_record=(self.series.revalidation['record_files'][1].relative_to(
                                 self.root).as_posix() if earlier is not None else None))
                again = ('技術追補3・4：保存した出力を今の検証器で検証し直した（シミュレーションは再実行していない）。'
                         + ('以前の検証報告と同じ結果。' if earlier is not None else '以前の記録は無い。') + '\n')
            kind = ('検証PASS・研究採用可' if self.series.research
                    else '技術の通し試験（rehearsal）。研究には記録しない')
            note = (f"### {run_id}（{entry['recorded_at_jst']} 記録）\n\n"
                    f"protocol={entry['protocol']}、registration={entry['registration_id']}、"
                    f"cell={entry['cell_id']}、seed={entry['seed']}。{kind}。\n{again}"
                    f"主指標（検証報告の写し）：`{json.dumps(primary, ensure_ascii=False)}`。"
                    f"全セル完了前に方向を解釈しない。\n"
                    f"検証：`{v['validation_report']}`。次の1件は専用CLI statusを参照。")
            return record_two_files(self.series, entry, note, already_locked=True)

    # --- recovery (every command needs a reason) -----------------------------------------------------
    def recover_record(self, transaction_id, reason):
        if not reason.strip() or Path(transaction_id).name != transaction_id:
            raise ValueError('A local transaction ID and reason are required')
        with single_writer(self.workspace):
            # A crash can leave the ledger itself as partial JSON: do not parse it before restoring.
            if self.process_inventory() or any(m['status'] == 'RUNNING' and pid_alive(m['pid'])
                                               for _, m in self.core_records()):
                raise RuntimeError('A live executor blocks record recovery')
            directory = self.workspace / 'record_transactions' / transaction_id
            journal_path = directory / 'journal.json'
            if not directory.is_dir():
                raise ValueError('No such record transaction: ' + transaction_id)
            if not journal_path.exists():
                return self.abandon_before_journal(directory, reason)
            journal = read_json(journal_path)
            unverified = journal['status'] == 'ROLLED_BACK' and journal.get('rollback_verified') is not True
            # A ROLLED_BACK journal was finished by its writer (the writer lock is ours now); a PREPARED one
            # may still belong to a live writer.
            if not ((journal['status'] == 'PREPARED' and not pid_alive(journal['pid'])) or unverified):
                raise RuntimeError('Only an orphaned PREPARED or unconfirmed ROLLED_BACK transaction can be restored')
            if [r['path'] for r in journal['files']] != [p.relative_to(self.root).as_posix()
                                                         for p in self.series.record_files]:
                raise RuntimeError('Journal targets differ from the record files of this series')
            restore = {}
            for row in journal['files']:
                path = self.root / row['path']
                planned = directory / row['planned']
                if planned.parent != directory or file_sha(planned) != row['sha256_planned']:
                    raise RuntimeError('Planned record bytes are missing or changed')
                before = None
                if row['existed']:
                    backup = directory / row['backup']
                    if backup.parent != directory or file_sha(backup) != row['sha256_before']:
                        raise RuntimeError('Record backup bytes changed')
                    before = backup.read_bytes()
                current = path.read_bytes() if path.exists() else None
                if current is not None and current != before and not planned.read_bytes().startswith(current):
                    raise RuntimeError('Record target contains an unrelated change; preserve for reconciliation')
                restore[path] = before
            observed = directory / ('recovery_' + datetime.now().strftime('%Y%m%dT%H%M%S%f'))
            observed.mkdir(exist_ok=False)
            for i, (path, before) in enumerate(restore.items()):
                if path.exists():
                    write_durably(observed / f'{i}.observed', path.read_bytes())
                restore_exact(path, before)
            journal.update(status='RECOVERED_ROLLBACK', recovered_at_jst=stamp(), reason=reason,
                           previous_status=journal['status'],
                           rollback_verified=all(p.read_bytes() == b if b is not None else not p.exists()
                                                 for p, b in restore.items()))
            save_json(journal_path, journal)
            return {'status': 'RECOVERED_ROLLBACK', 'transaction': transaction_id, 'run_id': journal['run_id']}

    def abandon_before_journal(self, directory, reason):
        """Review L2: a transaction folder without journal.json never touched a record file (the journal is
        written before any target). Settle it only when every .before backup still equals its record file."""
        paths = list(self.series.record_files)
        differing = []
        for i, path in enumerate(paths):
            backup = directory / f'{i}.before'
            if backup.is_file() and (not path.exists() or path.read_bytes() != backup.read_bytes()):
                differing.append(path.relative_to(self.root).as_posix())
        if differing:
            raise RuntimeError('Transaction ' + directory.name + ' has no journal.json and a record file differs '
                               'from its .before backup (' + ', '.join(differing) + '); preserve both and reconcile '
                               'by hand before settling it')
        record = {'status': 'ABANDONED_BEFORE_JOURNAL', 'run_id': directory.name.rsplit('_', 1)[0],
                  'pid': os.getpid(), 'reason': reason, 'settled_at_jst': stamp(),
                  'present_files': sorted(p.name for p in directory.iterdir()),
                  'note': 'No journal was written, so no record file was changed by this transaction.'}
        save_json(directory / 'journal.json', record)
        return {'status': 'ABANDONED_BEFORE_JOURNAL', 'transaction': directory.name, 'run_id': record['run_id']}

    def recover_writer(self, reason):
        if not reason.strip():
            raise ValueError('A recovery reason is required')
        self.logs.mkdir(parents=True, exist_ok=True)
        administrative = self.logs / 'recovery.lock'
        with administrative.open('x', encoding='utf-8') as stream:
            json.dump({'pid': os.getpid(), 'at_jst': stamp()}, stream)
        try:
            path = self.logs / 'writer.lock'
            raw = path.read_bytes()
            if pid_alive(json.loads(raw)['pid']):
                raise RuntimeError('Writer owner is still alive')
            if self.process_inventory():
                raise RuntimeError('Native/executor process is still active')
            archive = self.logs / ('writer_' + datetime.now().strftime('%Y%m%dT%H%M%S%f') + '.preserved.json')
            archive.write_bytes(raw)
            if path.read_bytes() != raw:
                raise RuntimeError('Writer changed during recovery')
            path.unlink()
            save_json(archive.with_suffix('.diagnosis.json'),
                      {'reason': reason, 'recovered_at_jst': stamp(), 'original': archive.name})
            return {'status': 'ORPHAN_WRITER_PRESERVED', 'archive': archive.relative_to(self.root).as_posix()}
        finally:
            administrative.unlink()

    def recover_launch(self, run_id, reason):
        if not reason.strip() or not re.fullmatch(RUN_ID, run_id):
            raise ValueError('A simple run ID and reason are required')
        with single_writer(self.workspace):
            path = self.logs / (run_id + '.state.json')
            raw = path.read_bytes()
            state = json.loads(raw)
            if ((state.get('pid') is not None and pid_alive(state['pid'])) or pid_alive(state['parent_pid'])
                    or self.process_inventory() or (self.workspace / 'runs' / run_id / 'manifest.json').exists()):
                raise RuntimeError('Launch is live or already has a manifest; use run recovery where appropriate')
            archive = self.logs / (run_id + '.' + datetime.now().strftime('%Y%m%dT%H%M%S%f') + '.original_state.json')
            archive.write_bytes(raw)
            diagnosis = {'run_id': run_id, 'status': 'FAILED_LAUNCH_PRESERVED', 'reason': reason, 'at_jst': stamp(),
                         'original_state': archive.relative_to(self.root).as_posix(), 'sha256': file_sha(archive)}
            save_json(self.logs / (run_id + '.diagnosis.json'), diagnosis)
            return diagnosis

    def recover_run(self, run_id, reason, reject=False):
        if not reason.strip():
            raise ValueError('A recovery reason is required')
        with single_writer(self.workspace):
            # As in v1, an orphaned smoke or fixture run of the research workspace is recovered here too.
            path, m = self.find(run_id, include_technical=not reject)
            # Superseded records (2026-12-16, JD-20261216-v2-option-a-rerun-go).
            if run_id in self.superseded_run_ids():
                raise RuntimeError('superseded runs are preserved as evidence')
            if any(r['run_id'] == run_id for r in self.ledger()):
                raise RuntimeError('An accepted run cannot be recovered or rejected')
            if pid_alive(m['pid']) or self.process_inventory():
                raise RuntimeError('Run/native process is still alive')
            if (not reject and m['status'] != 'RUNNING') or (reject and m['status'] == 'RUNNING'):
                raise RuntimeError('Recover requires orphan RUNNING; reject requires a stopped run')
            original = self.logs / (run_id + '.' + datetime.now().strftime('%Y%m%dT%H%M%S%f') + '.original_manifest.json')
            original.parent.mkdir(parents=True, exist_ok=True)
            original.write_bytes(path.read_bytes())
            m.update(status='INVALID' if reject else 'FAILED', finished_at_jst=stamp(),
                     error_type='RejectedAfterValidation' if reject else 'RecoveredOrphan', error=reason)
            save_json(path, m)
            save_json(self.logs / (run_id + '.diagnosis.json'), {
                'run_id': run_id, 'at_jst': stamp(), 'reason': reason,
                'original_manifest': original.relative_to(self.root).as_posix(), 'original_sha256': file_sha(original),
                'preserved_manifest_sha256': file_sha(path), 'disposition': 'preserved; new run ID required'})
            return {'status': m['status'] + '_PRESERVED', 'run_id': run_id}


def log(workspace, command, result):
    directory = workspace / 'driver_logs'
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'operations.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'at_jst': stamp(), 'command': command, 'result': result},
                                ensure_ascii=False, default=str) + '\n')
