"""Read back one finished two-file v2 record; never validate or adopt.

Copy of choice_record_readback.py; changes are marked `# V2:`.
# V2: the explicit precommit-recovery and auxiliary-failure branches of v1 are not copied: they
# described one historical v1 incident. A v2 interruption stops the path for a human instead.
Reads terminal metadata, not the underlying physical CSV streams again.
"""
import argparse
from datetime import datetime
import json
from pathlib import Path
import re

from v2_finish_cell import ROOT, digest, local, read, require
from v2_series import CORE_CONFIG, EVIDENCE, HOLDS, READBACK_STATUS, gateway_module, marker, view


def binding_now(workspace, cfg):
    """(keys, values) every ledger row must carry: the current READY's identities, or the plan's SHA."""
    core = gateway_module()
    if cfg['research']:
        receipt_path = workspace / 'preflight_ready.json'
        receipt = read(receipt_path) if receipt_path.is_file() else None
        if not receipt or receipt.get('status') != 'READY':
            return core.ROW_BINDING_KEYS, None
        return core.ROW_BINDING_KEYS, {k: receipt.get(k) for k in core.ROW_BINDING_KEYS}
    plan = workspace / 'plan.json'
    return core.REHEARSAL_BINDING_KEYS, {'plan_sha256': digest(plan) if plan.is_file() else None}


def audit(root, run_id, series='v2', plan_id=None):
    root = Path(root).resolve()
    require(re.fullmatch(r'[A-Za-z0-9_-]{1,40}', run_id), 'Simple existing run ID required')
    cfg = view(root, series, plan_id)  # V2
    workspace = local(root, cfg['workspace'])
    operation = workspace / 'driver_logs' / (run_id + '.finish')
    state = read(operation / 'operation.json')
    require(state['run_id'] == run_id and state['status'] == 'RECORDED_VERIFIED'
            and state['record_attempted'] is True and not state['next_start_performed']
            and state['formal_record_result'] in ('RECORDED', 'ALREADY_RECORDED'), 'Finish not terminal/recorded')
    require(state['config_sha256'] == digest(root / CORE_CONFIG), 'Configuration changed since finish')
    if series == 'rehearsal':  # V2: the plan is part of the rehearsal identity
        require(state['plan_sha256'] == digest(workspace / 'plan.json'), 'Rehearsal plan changed since finish')
    records = [local(root, name) for name in cfg['record_files']]
    require(len(records) == len(set(records)) == 2, 'Two distinct record files required')  # V2
    hashes = {p.relative_to(root).as_posix(): digest(p) for p in records}
    owner_hashes = {local(root, name).relative_to(root).as_posix(): value
                    for name, value in state['record_files_sha256'].items()}
    require(len(state['record_files_sha256']) == 2 and hashes == owner_hashes,
            'Record bytes changed since finish; preserve and inspect')
    mark = marker(cfg, run_id)
    require(records[0].read_text(encoding='utf-8-sig').count(mark) == 1, 'One current record marker required')
    ledger = [json.loads(s) for s in records[-1].read_text(encoding='utf-8-sig').splitlines() if s.strip()]
    require(all(row['protocol'] == cfg['protocol'] and row['registration_id'] == cfg['registration_id']
                for row in ledger), 'Foreign ledger registration')
    require(len({row['run_id'] for row in ledger}) == len(ledger)
            and len({row['cell_id'] for row in ledger}) == len(ledger), 'Duplicate ledger identity')
    require([row['cell_id'] for row in ledger] == [cell['cell_id'] for cell in cfg['cells'][:len(ledger)]],
            'Ledger is not the registered prefix')
    matching = [row for row in ledger if row['run_id'] == run_id]
    require(len(matching) == 1, 'Exactly one matching ledger row required')
    row = matching[0]
    manifest_path = workspace / 'runs' / run_id / 'manifest.json'
    manifest = read(manifest_path)
    require(manifest['run_id'] == run_id and manifest['purpose'] == row['purpose'] == cfg['purpose']
            and manifest['protocol'] == cfg['protocol'] and manifest['registration_id'] == cfg['registration_id']
            and manifest['status'] == 'COMPLETED' and manifest['cell_id'] == row['cell_id'], 'Run identity differs')
    require(digest(manifest_path) == row['manifest_sha256'], 'Manifest bytes differ')
    # V2: the implementation set is every bound v2 source named in the manifest (not a fixed five).
    implementation = row['implementation_sha256']
    require(implementation == manifest['implementation_sha256'] and implementation
            and all(digest(local(root, p)) == h for p, h in implementation.items()), 'Current implementation differs')
    input_manifest = local(root, manifest['input_directory']) / 'manifest.json'
    require(digest(input_manifest) == manifest['input_manifest_sha256'] == row['input_manifest_sha256'],
            'Input manifest differs')
    # V2 (review H1): every row is bound to the current READY (research) or plan (rehearsal).
    keys, current = binding_now(workspace, cfg)
    require(current is not None and all(current.get(k) is not None for k in keys)
            and all(r.get(k) == current[k] for r in ledger for k in keys),
            'Ledger rows are not bound to the current READY/plan inputs, parameters and registration')
    original_path = local(root, read(operation / 'validate.stdout.log')['validation_report'])
    formal_path = local(root, row['validation_report'])
    require(digest(original_path) == state['validation_report_sha256']
            and digest(formal_path) == row['validation_report_sha256'], 'Validation report bytes differ')
    original, formal = read(original_path), read(formal_path)
    for report in (original, formal):
        require(report['run_id'] == run_id and report['purpose'] == cfg['purpose'] and report['status'] == 'PASS'
                and report['core_adoption_permitted'] is cfg['research'] and row['validation_status'] == 'PASS',
                'Independent/formal PASS of this series required')
        # V2: the report binds the run by its manifest SHA (the manifest binds input and sources).
        require(report['manifest_sha256'] == row['manifest_sha256'], 'Report run identity differs')
        require(report.get('checks') and all(v is True for v in report['checks'].values()), 'All checks PASS required')
    differ = sorted(k for k in set(original['checks']) | set(formal['checks'])
                    if original['checks'].get(k) != formal['checks'].get(k))
    require(differ == [], 'Independent and record validation checks differ')
    recorded = read(operation / 'record.stdout.log')
    require(recorded['run_id'] == run_id and recorded['status'] == state['formal_record_result'],
            'Dedicated record result differs')
    # V2: rolled-back or abandoned attempts of the same run may precede the one that committed.
    transactions = [p for p in (workspace / 'record_transactions').glob(run_id + '_*/journal.json')
                    if read(p).get('status') == 'COMMITTED']
    require(len(transactions) == 1, 'Exactly one committed record transaction required')
    journal = read(transactions[0])
    require(journal['run_id'] == run_id and journal['status'] == 'COMMITTED'
            and journal['sha256_after'] == hashes, 'Committed two-file journal differs')
    if 'transaction' in recorded:
        require(local(root, recorded['transaction']) == transactions[0].parent, 'Dedicated transaction differs')
    status = read(operation / 'status.stdout.log')
    require(status['recorded_cells'] == len(ledger) and not any(status[k] for k in HOLDS),
            'Finish status retains a hold')
    return {'at_jst': datetime.now().astimezone().isoformat(), 'status': READBACK_STATUS,
            'scope': 'terminal_metadata_only_not_new_physics_validation_or_live_start_permission',
            'series': series, 'plan_id': plan_id, 'research_series': cfg['research'],
            'run_id': run_id, 'registration_id': cfg['registration_id'], 'recorded_cells': len(ledger),
            'record_files_sha256': hashes, 'record_single_marker': True,
            'unique_current_registration_ledger': True, 'formal_row': row,
            'original_independent_report': original_path.relative_to(root).as_posix(),
            'original_independent_report_sha256': digest(original_path),
            'formal_report_sha256': digest(formal_path), 'original_and_record_validation_checks_differ': differ,
            'transaction': transactions[0].relative_to(root).as_posix(), 'transaction_sha256': digest(transactions[0]),
            'finish_operation': (operation / 'operation.json').relative_to(root).as_posix(),
            'finish_operation_sha256': digest(operation / 'operation.json'), 'source_current': True,
            'all_status_holds_clear_at_finish': True, 'next_cell': status['next_cell'], 'next_start_performed': False}


def audit_revalidation(root, summary):
    """V2 amendment 3: the readback of the last row written by `core revalidate --record`.

    There is no finish operation and no second validation: the one new report is bound by its SHA and was
    compared with the earlier report of the run, so `original_and_record_validation_checks_differ` compares
    the checks named in the summary (none may be a problem). The other proofs are those of `audit`.
    """
    root = Path(root).resolve()
    cfg = view(root, 'v2')
    workspace = local(root, cfg['workspace'])
    summary = Path(summary).resolve()
    require(summary.is_relative_to(workspace / 'validation'), 'Summary must be in the validation folder')
    done = read(summary)
    require(done['status'] == 'RECORDED' and done['holds'] == {} and done['runs']
            and all(r['problems'] == [] and r['record'] in ('RECORDED', 'ALREADY_RECORDED') for r in done['runs']),
            'Revalidation is not completely recorded')
    records = [local(root, name) for name in cfg['record_files']]
    require(len(records) == len(set(records)) == 2, 'Two distinct record files required')
    hashes = {p.relative_to(root).as_posix(): digest(p) for p in records}
    require(hashes == done['record_files_sha256'], 'Record bytes changed since revalidation; preserve and inspect')
    require(all(digest(local(root, name)) == value for name, value in done['earlier_records_sha256'].items()),
            'Earlier record files changed since revalidation')
    ledger = [json.loads(s) for s in records[-1].read_text(encoding='utf-8-sig').splitlines() if s.strip()]
    require([(r['run_id'], r['cell_id'], r['validation_report'], r['validation_report_sha256']) for r in ledger]
            == [(r['run_id'], r['cell_id'], r['validation_report'], r['validation_report_sha256'])
                for r in done['runs']], 'Ledger and revalidation summary differ')
    require([row['cell_id'] for row in ledger] == [cell['cell_id'] for cell in cfg['cells'][:len(ledger)]]
            and len({row['run_id'] for row in ledger}) == len(ledger)
            and all(row['protocol'] == cfg['protocol'] and row['registration_id'] == cfg['registration_id']
                    for row in ledger), 'Ledger is not the registered prefix')
    keys, current = binding_now(workspace, cfg)
    require(current is not None and all(current.get(k) is not None for k in keys)
            and all(r.get(k) == current[k] for r in ledger for k in keys),
            'Ledger rows are not bound to the current READY inputs, parameters and registration')
    text = records[0].read_text(encoding='utf-8-sig')
    for row in ledger:
        run_id = row['run_id']
        manifest_path = workspace / 'runs' / run_id / 'manifest.json'
        report_path = local(root, row['validation_report'])
        require(text.count(marker(cfg, run_id)) == 1 and digest(manifest_path) == row['manifest_sha256']
                and digest(report_path) == row['validation_report_sha256'], 'Record evidence differs: ' + run_id)
        report = read(report_path)
        require(report['run_id'] == run_id and report['status'] == 'PASS'
                and report['core_adoption_permitted'] is True and report['checks']
                and all(v is True for v in report['checks'].values())
                and report['revalidation']['validator_implementation_sha256']
                == row['validator_implementation_sha256'], 'Current PASS required: ' + run_id)
        # The run keeps its own sources; the validator that accepted it must be the current one.
        require(read(manifest_path)['implementation_sha256'] == row['implementation_sha256']
                and all(digest(local(root, p)) == h for p, h in row['validator_implementation_sha256'].items()),
                'Validator sources differ: ' + run_id)
    last = ledger[-1]
    return {'at_jst': datetime.now().astimezone().isoformat(), 'status': READBACK_STATUS,
            'scope': 'terminal_metadata_only_not_new_physics_validation_or_live_start_permission',
            'basis': 'technical_amendment_3_revalidation_of_stored_output', 'series': 'v2', 'plan_id': None,
            'research_series': True, 'run_id': last['run_id'], 'registration_id': cfg['registration_id'],
            'recorded_cells': len(ledger), 'record_files_sha256': hashes, 'record_single_marker': True,
            'unique_current_registration_ledger': True, 'formal_row': last,
            'original_and_record_validation_checks_differ': [], 'source_current': True,
            'all_status_holds_clear_at_finish': True, 'next_cell': done['next_cell'],
            'revalidation_summary': summary.relative_to(root).as_posix(),
            'revalidation_summary_sha256': digest(summary), 'next_start_performed': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root', type=Path, default=ROOT)
    one = parser.add_mutually_exclusive_group(required=True)
    one.add_argument('--run-id')
    one.add_argument('--revalidation', type=Path, help='V2 amendment 3: summary written by core revalidate --record')
    parser.add_argument('--series', choices=('v2', 'rehearsal'), required=True)  # V2
    parser.add_argument('--plan-id')  # V2
    parser.add_argument('--output', type=Path, required=True, help='Fresh metadata report; existing paths refused')
    args = parser.parse_args()
    root = args.project_root.resolve()
    output = args.output.resolve()
    # V2: evidence stays inside the series workspace, never in the shared v1 goal folder.
    evidence = local(root, view(root, args.series, args.plan_id)['workspace']) / EVIDENCE
    require(output.is_relative_to(evidence), 'Write metadata only inside the series evidence folder')
    require(args.revalidation is None or args.series == 'v2', 'Revalidation belongs to the research series')
    result = (audit(root, args.run_id, args.series, args.plan_id) if args.revalidation is None
              else audit_revalidation(root, args.revalidation))
    with output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    print(json.dumps({k: result[k] for k in ('status', 'run_id', 'recorded_cells', 'next_cell')}, ensure_ascii=False))
