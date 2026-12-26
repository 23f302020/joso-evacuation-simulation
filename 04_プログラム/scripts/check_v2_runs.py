"""Read-only technical checks 1 and 2 for recorded v2 runs (series joso_jdrt_corrected_dynamic_v2).

Policy: 05_タスク管理/jdrt/v2_シミュレーションのチェック方針_20261216.md, sections 1, 2 and 6.

- Check 1 (per-person consistency, flags only, never INVALID): time order of each person, request vs person
  final status/mode, vehicle maximum onboard vs capacity.
- Check 2 (gridlock watch, counts only): blocked terminal pedestrians from the validation report, vehicles
  stopped at the end, and junctions with two or more vehicles stopped (speed 0) on their internal edges at
  the final observed time.

This tool is outside the production implementation (its name does not start with ``jdrt_v2_``) and never
writes to any input. It never prints outcome values; stdout carries only how many runs were checked and
flagged. Output is deterministic: sorted keys and rows, no timestamps.
"""
import argparse
import csv
import gzip
import io
import json
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORE_CONFIG = Path('04_プログラム/config/jdrt_corrected_dynamic_v2_core.json')
DEFAULT_OUT = Path('06_研究結果/jdrt/joso_jdrt_corrected_dynamic_v2/checks')
FORBIDDEN_WORKSPACE_DIRS = ('runs', 'smoke', 'technical', 'inputs')
EXAMPLE_LIMIT = 20

# Order of a person's service times (check 1). Only non-empty fields are compared.
SERVICE_CHAIN = ('received_sec', 'accepted_sec', 'boarding_started_sec', 'boarded_sec',
                 'alighting_started_sec', 'alighted_sec')
TRIP_CHAIN = ('depart_sec', 'arrival_sec')
FLAGS = ('time_order', 'status_mismatch', 'over_capacity', 'gridlock_attention', 'incomplete_inputs')


def junction_of_internal_edge(edge):
    """Same rule as scripts.jdrt_v2_actor_audit.junction_of_internal_edge (reimplemented to stay read-only
    and import-free): ':<junction>_<index>' -> '<junction>'; split at the last '_' only."""
    if not edge.startswith(':'):
        return None
    junction, separator, suffix = edge[1:].rpartition('_')
    return junction if separator and junction and suffix else None


# --- reading (read-only) ---------------------------------------------------------------------------------
def read_rows(path):
    with open(path, 'r', encoding='utf-8', newline='') as stream:
        return list(csv.DictReader(stream))


def read_json(path):
    with open(path, 'r', encoding='utf-8') as stream:
        return json.load(stream)


def read_jsonl(path):
    with open(path, 'r', encoding='utf-8') as stream:
        return [json.loads(line) for line in stream if line.strip()]


def number(text):
    if text is None or str(text).strip() == '':
        return None
    return float(text)


# --- check 1 ---------------------------------------------------------------------------------------------
def person_time_problems(person, end_sec):
    """Names of the first broken pair in each chain; unparsable values count as problems."""
    problems = []
    try:
        chains = [[(f, number(person.get(f))) for f in SERVICE_CHAIN],
                  [(f, number(person.get(f))) for f in TRIP_CHAIN]
                  + ([('end_sec', float(end_sec))] if end_sec is not None else [])]
    except ValueError:
        return ['unparsable_time']
    for chain in chains:
        present = [(f, v) for f, v in chain if v is not None]
        for (name_a, a), (name_b, b) in zip(present, present[1:]):
            if a > b:
                problems.append(f'{name_a}>{name_b}')
                break
    return problems


def check1(folder, manifest, notes):
    end_sec = manifest.get('end_sec')
    if end_sec is None:
        notes.append('manifest.end_sec missing: arrival<=end_sec not checked')
    result = {'persons_checked': 0, 'time_order_violations': 0, 'time_order_examples': [],
              'time_order_pairs': {}, 'requests_checked': 0, 'status_mismatches': 0, 'mode_mismatches': 0,
              'requests_without_person': 0, 'mismatch_examples': [], 'vehicles_checked': 0,
              'over_capacity_vehicles': 0, 'over_capacity_examples': []}
    people = {}
    if (folder / 'person_results.csv').is_file():
        pairs, bad = Counter(), []
        for person in read_rows(folder / 'person_results.csv'):
            people[person['person_id']] = person
            problems = person_time_problems(person, end_sec)
            if problems:
                bad.append(person['person_id'])
                pairs.update(problems)
        result.update(persons_checked=len(people), time_order_violations=len(bad),
                      time_order_examples=sorted(bad)[:EXAMPLE_LIMIT], time_order_pairs=dict(sorted(pairs.items())))
    else:
        notes.append('person_results.csv missing')
    if (folder / 'request_results.csv').is_file() and people:
        requests = read_rows(folder / 'request_results.csv')
        status = mode = orphan = 0
        examples = set()
        for request in requests:
            person = people.get(request['person_id'])
            if person is None:
                orphan += 1
                examples.add(request['person_id'])
                continue
            if request.get('person_final_status') != person.get('status'):
                status += 1
                examples.add(request['person_id'])
            if request.get('person_final_mode') != person.get('mode'):
                mode += 1
                examples.add(request['person_id'])
        result.update(requests_checked=len(requests), status_mismatches=status, mode_mismatches=mode,
                      requests_without_person=orphan, mismatch_examples=sorted(examples)[:EXAMPLE_LIMIT])
    elif not (folder / 'request_results.csv').is_file():
        notes.append('request_results.csv missing')
    if (folder / 'vehicle_results.csv').is_file():
        vehicles = read_rows(folder / 'vehicle_results.csv')
        over = []
        for vehicle in vehicles:
            try:
                onboard, capacity = number(vehicle.get('maximum_onboard')), number(vehicle.get('passenger_capacity'))
            except ValueError:
                over.append(vehicle['vehicle_id'])
                continue
            if onboard is not None and capacity is not None and onboard > capacity:
                over.append(vehicle['vehicle_id'])
        result.update(vehicles_checked=len(vehicles), over_capacity_vehicles=len(over),
                      over_capacity_examples=sorted(over)[:EXAMPLE_LIMIT])
    else:
        notes.append('vehicle_results.csv missing')
    return result


# --- check 2 ---------------------------------------------------------------------------------------------
def find_key(node, key):
    """First value of key in a nested report (depth-first, dict order)."""
    if isinstance(node, dict):
        if key in node:
            return node[key]
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = find_key(child, key)
        if found is not None:
            return found
    return None


def final_internal_stops(path):
    """Stream the actor rows; vehicles (kind != walk) on an internal edge with speed exactly 0 at the final
    observed time, as counted by junction. Matches TerminalPedestrianGate: only 'onroad' rows count."""
    final_time, frame = None, []
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
        for row in csv.DictReader(stream):
            now = float(row['time_sec'])
            if final_time is None or now > final_time:
                final_time, frame = now, []
            if now != final_time or row['kind'] == 'walk' or row.get('observation_kind') != 'onroad':
                continue
            if not row['road_id'].startswith(':') or float(row['speed_mps']) != 0:
                continue
            frame.append((junction_of_internal_edge(row['road_id']), row['kind'], row['actor_id']))
    by_junction = defaultdict(Counter)
    for junction, kind, _ in frame:
        by_junction[junction or '?'][kind] += 1
    return final_time, len(frame), by_junction


def check2(folder, manifest, report, notes):
    result = {'blocked_terminal_pedestrians': None, 'stranded_vehicles_by_kind': {},
              'background_final_pending': None, 'background_final_stranded': None,
              'final_observed_time_sec': None, 'internal_stopped_vehicles_at_end': None,
              'gridlock_junctions': []}
    if report is None:
        notes.append('validation report not found: blocked_terminal_pedestrians is null')
    else:
        count = find_key(report, 'gridlock_blocked_terminal_pedestrian_count')
        result['blocked_terminal_pedestrians'] = count
        if count is None:
            notes.append('validation report has no gridlock_blocked_terminal_pedestrian_count')
    if (folder / 'vehicle_results.csv').is_file():
        stranded = Counter(v['kind'] for v in read_rows(folder / 'vehicle_results.csv') if v['status'] == 'stranded')
        result['stranded_vehicles_by_kind'] = dict(sorted(stranded.items()))
    background = (manifest.get('summary') or {}).get('background')
    if isinstance(background, dict) and isinstance(background.get('final_states'), dict):
        states = background['final_states']
        result['background_final_pending'] = states.get('pending', 0)
        result['background_final_stranded'] = states.get('stranded', 0)
    else:
        notes.append('manifest.summary.background.final_states absent')
    actors = folder / 'actor_observations.csv.gz'
    if actors.is_file():
        final_time, total, by_junction = final_internal_stops(actors)
        result.update(final_observed_time_sec=final_time, internal_stopped_vehicles_at_end=total)
        result['gridlock_junctions'] = [
            {'junction_id': j, 'vehicles': sum(kinds.values()), 'by_kind': dict(sorted(kinds.items()))}
            for j, kinds in sorted(by_junction.items()) if sum(kinds.values()) >= 2]
        if manifest.get('end_sec') is not None and final_time != float(manifest['end_sec']):
            notes.append('final observed time differs from manifest.end_sec')
    else:
        notes.append('actor_observations.csv.gz missing')
    return result


# --- one run ---------------------------------------------------------------------------------------------
def shown(path, root):
    """Root-relative POSIX path when inside root (keeps the output machine-independent)."""
    path = Path(path).resolve()
    try:
        return path.relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def check_run(folder, report_path, run_id=None, root=ROOT):
    folder = Path(folder)
    notes = []
    manifest = read_json(folder / 'manifest.json') if (folder / 'manifest.json').is_file() else {}
    if not manifest:
        notes.append('manifest.json missing')
    report = None
    if report_path is not None and Path(report_path).is_file():
        report = read_json(report_path)
    c1 = check1(folder, manifest, notes)
    c2 = check2(folder, manifest, report, notes)
    flags = {
        'time_order': c1['time_order_violations'] > 0,
        'status_mismatch': (c1['status_mismatches'] + c1['mode_mismatches'] + c1['requests_without_person']) > 0,
        'over_capacity': c1['over_capacity_vehicles'] > 0,
        'gridlock_attention': (c2['blocked_terminal_pedestrians'] or 0) >= 1 or bool(c2['gridlock_junctions']),
        'incomplete_inputs': any(n.endswith('missing') for n in notes),
    }
    return {'run_id': run_id or manifest.get('run_id') or folder.name, 'cell_id': manifest.get('cell_id'),
            'run_dir': shown(folder, root), 'validation_report': None if report is None else shown(report_path, root),
            'check1': c1, 'check2': c2, 'flags': flags, 'notes': sorted(set(notes))}


# --- locating runs ---------------------------------------------------------------------------------------
class Series:
    def __init__(self, root):
        self.root = Path(root).resolve()
        cfg = read_json(self.root / CORE_CONFIG)
        self.workspace = (self.root / cfg['workspace']).resolve()
        self.ledger = self.root / cfg['record_files'][1]
        self.record_files = {(self.root / p).resolve() for p in cfg['record_files']}
        # Technical amendment 3: the earlier records of revalidated runs are read-only too.
        for entry in [*cfg.get('superseded_records', []), cfg.get('revalidation') or {}]:
            for pair in [entry.get('record_files', []), *entry.get('older_record_files', [])]:
                self.record_files |= {(self.root / p).resolve() for p in pair}

    def ledger_rows(self):
        return read_jsonl(self.ledger) if self.ledger.is_file() else []

    def report_for(self, run_id, rows):
        row = next((r for r in rows if r.get('run_id') == run_id), None)
        if row and row.get('validation_report'):
            return (self.root / row['validation_report']).resolve()
        folder = self.workspace / 'validation'
        if not folder.is_dir():
            return None
        pattern = re.compile(r'.+_' + re.escape(run_id) + r'_\d{8}T\d+\.json')
        found = sorted(p for p in folder.iterdir() if pattern.fullmatch(p.name))
        return found[-1] if found else None

    def refuse_output(self, out):
        out = Path(out).resolve()
        for name in FORBIDDEN_WORKSPACE_DIRS:
            guarded = self.workspace / name
            if out == guarded or guarded in out.parents:
                raise ValueError(f'Refusing to write inside the workspace {name}/ folder')
        targets = {out / 'check_v2_runs.json', out / 'check_v2_runs.csv'}
        if out in self.record_files or targets & self.record_files:
            raise ValueError('Refusing to write over a record file')
        return out


# --- output ----------------------------------------------------------------------------------------------
CSV_FIELDS = ('run_id', 'cell_id', *[f'flag_{f}' for f in FLAGS], 'persons_checked', 'time_order_violations',
              'requests_checked', 'status_mismatches', 'mode_mismatches', 'requests_without_person',
              'over_capacity_vehicles', 'blocked_terminal_pedestrians', 'stranded_car', 'stranded_drt',
              'stranded_background', 'background_final_pending', 'background_final_stranded',
              'internal_stopped_vehicles_at_end', 'gridlock_junction_count', 'gridlock_junctions')


def csv_row(result):
    c1, c2, stranded = result['check1'], result['check2'], result['check2']['stranded_vehicles_by_kind']
    blank = lambda v: '' if v is None else v
    return {'run_id': result['run_id'], 'cell_id': blank(result['cell_id']),
            **{f'flag_{f}': int(result['flags'][f]) for f in FLAGS},
            **{k: c1[k] for k in ('persons_checked', 'time_order_violations', 'requests_checked',
                                  'status_mismatches', 'mode_mismatches', 'requests_without_person',
                                  'over_capacity_vehicles')},
            'blocked_terminal_pedestrians': blank(c2['blocked_terminal_pedestrians']),
            'stranded_car': stranded.get('car', 0), 'stranded_drt': stranded.get('drt', 0),
            'stranded_background': stranded.get('background', 0),
            'background_final_pending': blank(c2['background_final_pending']),
            'background_final_stranded': blank(c2['background_final_stranded']),
            'internal_stopped_vehicles_at_end': blank(c2['internal_stopped_vehicles_at_end']),
            'gridlock_junction_count': len(c2['gridlock_junctions']),
            'gridlock_junctions': ';'.join(f"{j['junction_id']}:{j['vehicles']}" for j in c2['gridlock_junctions'])}


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(handle, 'wb') as stream:
            stream.write(data)
        os.replace(temp, path)
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise


def build_outputs(results):
    results = sorted(results, key=lambda r: (r['run_id'], r['run_dir']))
    recurrence = Counter(j['junction_id'] for r in results for j in r['check2']['gridlock_junctions'])
    document = {'schema': 'check_v2_runs_v1', 'policy': '05_タスク管理/jdrt/v2_シミュレーションのチェック方針_20261216.md',
                'runs_checked': len(results),
                'flag_counts': {f: sum(r['flags'][f] for r in results) for f in FLAGS},
                'gridlock_junction_recurrence': dict(sorted(recurrence.items())), 'runs': results}
    text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n'
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, lineterminator='\n')
    writer.writeheader()
    for r in results:
        writer.writerow(csv_row(r))
    return document, text.encode('utf-8'), buffer.getvalue().encode('utf-8')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read-only checks 1 and 2 for v2 runs (flags only).')
    parser.add_argument('--run-id', action='append', default=[], help='core run under <workspace>/runs/ (repeatable)')
    parser.add_argument('--run-dir', action='append', default=[], help='any run folder, e.g. smoke/<id> (repeatable)')
    parser.add_argument('--validation-report', help='validation report for a single --run-dir')
    parser.add_argument('--out', help='output folder (default: %s)' % DEFAULT_OUT.as_posix())
    parser.add_argument('--root', default=str(ROOT), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    series = Series(args.root)
    out = series.refuse_output(Path(args.out) if args.out else series.root / DEFAULT_OUT)
    rows = series.ledger_rows()
    targets = []  # (folder, report, run_id)
    run_ids = args.run_id or ([] if args.run_dir else [r['run_id'] for r in rows])
    for run_id in run_ids:
        if Path(run_id).name != run_id:
            raise ValueError('Invalid run ID')
        folder = series.workspace / 'runs' / run_id
        if not folder.is_dir():
            raise FileNotFoundError(f'Run folder not found: runs/{run_id}')
        targets.append((folder, series.report_for(run_id, rows), run_id))
    if args.validation_report and len(args.run_dir) != 1:
        raise ValueError('--validation-report needs exactly one --run-dir')
    for run_dir in args.run_dir:
        folder = Path(run_dir).resolve()
        if not folder.is_dir():
            raise FileNotFoundError('Run folder not found')
        manifest = read_json(folder / 'manifest.json') if (folder / 'manifest.json').is_file() else {}
        run_id = manifest.get('run_id') or folder.name
        report = Path(args.validation_report).resolve() if args.validation_report else series.report_for(run_id, rows)
        targets.append((folder, report, run_id))
    for folder, _, _ in targets:
        if out == folder or folder in out.parents:
            raise ValueError('Refusing to write inside a run folder')
    results = [check_run(folder, report, run_id, series.root) for folder, report, run_id in targets]
    document, json_bytes, csv_bytes = build_outputs(results)
    atomic_write(out / 'check_v2_runs.json', json_bytes)
    atomic_write(out / 'check_v2_runs.csv', csv_bytes)
    counts = ' '.join(f'{f}={n}' for f, n in document['flag_counts'].items())
    print(f'check_v2_runs: {document["runs_checked"]} run(s) checked; flagged: {counts}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
