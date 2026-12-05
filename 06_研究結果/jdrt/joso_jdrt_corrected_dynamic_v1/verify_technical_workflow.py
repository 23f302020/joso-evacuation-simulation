"""Offline tests for the corrected-series technical workflow."""
from dataclasses import replace
import json
import shlex
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / '04_プログラム'))


def deny_external_execution(event, args):
    if event == 'subprocess.Popen':
        command = shlex.split(args[1]) if isinstance(args[1], str) else args[1]
        if list(command)[:3] != ['git', 'cat-file', 'blob']:
            raise AssertionError(f'Unexpected subprocess: {command[:3]}')
    if event in ('os.system', 'os.startfile', 'os.startfile/2'):
        raise AssertionError(event)


sys.addaudithook(deny_external_execution)
from scripts import jdrt_corrected_technical as tech
from scripts import jdrt_corrected_runtime as runtime

BASE = None
BINDING = None


def setUpModule():
    global BASE, BINDING
    BASE = runtime.load_binding()
    BINDING = tech.technical_binding(BASE)


def isolated(temp):
    workspace, records = Path(temp) / 'work', Path(temp) / 'records'
    workspace.mkdir()
    records.mkdir()
    cfg = dict(BINDING.parameters, workspace=tech.relative(workspace),
               record_files=[tech.relative(records / name) for name in tech.RECORD_NAMES])
    return replace(BINDING, workspace=workspace, records=records, parameters=cfg)


def valid_entry(binding, index=0, run_id='core_fixture'):
    cell = binding.parameters['cells'][index]
    return dict(run_id=run_id, **cell, registration_id=binding.parameters['registration_id'],
                purpose='core', protocol=binding.parameters['protocol'], validation_status='PASS',
                implementation_sha256=binding.implementation, input_manifest_sha256=binding.input_manifest_sha256,
                manifest_sha256='synthetic-manifest', recorded_at_jst=tech.stamp())


class LifecycleContracts(unittest.TestCase):
    def test_fixture_xml_and_smoke_coverage(self):
        planned = tech.offline_plan(BINDING)
        self.assertEqual(tuple(p['case'] for p in planned['fixtures']), tech.fixtures.CASES)
        self.assertEqual([p['cell'] for p in planned['smokes']], tech.smoke_cells(BINDING))
        self.assertEqual(len(planned['smokes']) * len(BINDING.parameters['seeds']), len(BINDING.parameters['cells']))
        self.assertEqual(sum('connections.xml' in f['geometry'] for f in planned['fixtures']), 4)
        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / 'crossing'
            tech.fixtures.write_geometry(tech.fixtures.CROSSING_CASE, dest)
            nodes = {r.attrib['id'] for r in ET.parse(dest/'nodes.xml').getroot()}
            edges = list(ET.parse(dest/'edges.xml').getroot())
            self.assertTrue(all({r.attrib['from'], r.attrib['to']} <= nodes for r in edges))
            self.assertEqual(ET.parse(dest/'connections.xml').find('crossing').attrib['edges'], 'n_in n_out')

    def test_absent_authorization_blocks_all_native_calls(self):
        with patch.object(tech, 'resolve_choice_toolchain', side_effect=AssertionError('runtime reached')):
            with TemporaryDirectory() as temp:
                missing = replace(BINDING, records=Path(temp))
                for purpose in ('technical', 'core'):
                    with self.assertRaisesRegex(ValueError, 'execution is disabled'):
                        tech.authorization(BASE, missing, purpose)
            with self.assertRaisesRegex(ValueError, 'Simulation execution is disabled'):
                tech.fixtures.prepare(tech.fixtures.CASES[0], 'offline_blocked', BINDING)

    def test_ready_missing_or_foreign(self):
        with TemporaryDirectory(prefix='.offline-', dir=ROOT) as tmp:
            b = isolated(tmp)
            self.assertEqual(tech.prepare_ready(b, 'no_fixtures', 'no_smokes')['status'], 'NOT_READY')
            with self.assertRaises(ValueError):
                tech.prepare_ready(b, '../foreign', 'no_smokes')
            self.assertFalse((b.workspace/'preflight_ready.json').exists())
        old = dict(status='READY', protocol='realtime_choice_v1', registration_id='choice_nopedjam_v7_20261129')
        self.assertFalse(all(tech.validation.verify_preflight_receipt(old, BINDING).values()))

    def test_batch_dispatch_uses_registered_binding(self):
        with TemporaryDirectory(prefix='.offline-', dir=ROOT) as tmp:
            b = isolated(tmp)
            b = replace(b, parameters=dict(b.parameters, simulation_authorized=True))
            def fake_run(cell, run_id, purpose, *, binding, **kwargs):
                self.assertIs(binding, b)
                self.assertTrue((b.workspace / 'driver_logs/writer.lock').is_file())
                seen.append((cell, run_id, purpose))
                return {'status':'COMPLETED'}
            def proof(binding, run_id, purpose):
                return {'status':'PASS','core_adoption_permitted':False,'validation_report':run_id+'.json'}
            seen = []
            with patch.object(tech, 'run', side_effect=fake_run), patch.object(
                    tech.validation, 'validate_run', side_effect=proof):
                done = tech.execute_batch(b, 'smoke', 'mocksmoke')
            self.assertEqual([k[0] for k in seen], [c['cell_id'] for c in tech.smoke_cells(b)])
            self.assertEqual(done['status'], 'COMPLETED')
            self.assertEqual(len(done['validations']), len(seen))
            seen.clear()
            with patch.object(tech, 'run', side_effect=fake_run), patch.object(
                    tech.validation, 'validate_run', side_effect=proof), patch.object(
                    tech.fixtures, 'prepare', side_effect=lambda case, child, binding:
                    b.workspace / 'technical' / child / 'fixture_inputs'), patch.object(
                    tech.fixtures.reference, 'evaluate', side_effect=lambda case, *a: {'case':case,'status':'PASS'}):
                done = tech.execute_batch(b, 'fixture', 'mockfixture')
            self.assertEqual([k[0] for k in seen], ['fixture_' + c for c in tech.fixtures.CASES])
            self.assertEqual(done['status'], 'COMPLETED')

    def test_ready_requires_positive_independent_verdict(self):
        with TemporaryDirectory(prefix='.offline-', dir=ROOT) as tmp:
            b = isolated(tmp)
            b = replace(b, parameters=dict(b.parameters, simulation_authorized=True))
            fp, sp = tech.batch_manifests(b, 'fixtures', 'smokes')
            reports = b.workspace / 'validation_reports'
            reports.mkdir()
            native = {'toolchain_manifest_sha256':'synthetic-native'}
            all_cases = [{'case':case, 'child_run_id':f'f{i}'} for i,case in enumerate(tech.fixtures.CASES)]
            all_cells = tech.smoke_cells(b)
            manifests = {}
            for purpose, path, roles in (
                ('fixture', fp, [(row['child_run_id'], row['case']) for row in all_cases]),
                ('smoke', sp, [(f's{i}', row['cell_id']) for i,row in enumerate(all_cells)]),
            ):
                path.parent.mkdir(parents=True)
                report_paths = []
                for run_id, role in roles:
                    manifest = {'run_id':run_id, 'cell_id':role, 'end_sec':1800}
                    manifests[run_id] = manifest
                    proof = {'status':'PASS', 'purpose':purpose, 'core_adoption_permitted':False,
                             'historical_diagnostic':False, 'checks':{'all':True},
                             'components':{k:{'status':'PASS'} for k in tech.validation.RUN_COMPONENTS},
                             'implementation_sha256':b.implementation, 'runtime_sha256':native,
                             'run_id':run_id}
                    report = reports / (run_id + '.json')
                    tech.atomic_json(report, proof)
                    report_paths.append(tech.relative(report))
                    if purpose == 'smoke':
                        location = tech.output_directory(b, run_id, purpose)
                        location.mkdir(parents=True)
                        (location / 'person_results.csv').write_text('person_id\nsynthetic\n', encoding='utf-8')
                tech.atomic_json(path, dict(registration_id=b.parameters['registration_id'], status='COMPLETED', purpose=purpose,
                                           implementation_sha256=b.implementation, validations=report_paths, cases=all_cases,
                                           corrected_factory_sha256=tech.sha(Path(tech.fixtures.__file__))))
            tech.atomic_json(b.records / 'technical_workflow_unit.json',
                             dict(status='PASS', implementation_sha256=b.implementation))
            tech.atomic_json(b.records / 'runtime_binding_validation.json',
                             dict(status='PASS', input_manifest_sha256=b.input_manifest_sha256, checks={'all':True}))
            helper = tech.record_helper()
            with helper.single_writer(b.workspace), patch.object(tech, 'record_helper', return_value=helper), patch.object(
                    tech, 'bind_run', side_effect=lambda _,proof,*args: manifests[proof['run_id']]), patch.object(
                    tech.validation, 'runtime_fingerprint', return_value=native), patch.object(
                    tech.validation, 'verifier_dependencies', return_value={}), patch.object(
                    tech.counter, 'prove', return_value={'status':'PASS'}), patch.object(
                    tech.shutil, 'disk_usage', return_value=type('Disk', (), {'free':10**12})()), patch.object(
                    tech.validation, 'verify_preflight_receipt', side_effect=[{'native':False},{'native':True}]):
                self.assertEqual(tech.prepare_ready(b, 'fixtures', 'smokes')['status'], 'NOT_READY')
                self.assertFalse((b.workspace/'preflight_ready.json').exists())
                result = tech.prepare_ready(b, 'fixtures', 'smokes')
                self.assertEqual(result['status'], 'READY')
                self.assertEqual(tech.read(b.workspace/'preflight_ready.json'), result)
            self.assertFalse((BINDING.workspace/'preflight_ready.json').exists())


    def test_real_counterexample_mutations(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root/'child'/'execution'
            directory.mkdir(parents=True)
            stdout = directory/'sumo_errors.log'
            stdout.write_text('', encoding='utf-8')
            (directory/'events.jsonl').write_text('{}\n', encoding='utf-8')
            command = ['--pedestrian.striping.jamtime','-1','--pedestrian.striping.jamtime.crossing','-1']
            (directory/'manifest.json').write_text(json.dumps({'owned_native_process':{'popen_args':command}}),
                                                    encoding='utf-8')
            def inspect(folder, manifest, *components):
                argv = manifest['owned_native_process']['popen_args']
                warning = (folder/'sumo_errors.log').read_text(encoding='utf-8')
                checks = {'pedestrian_squeeze_disabled_args': argv == command,
                          'all_warnings_evidence_classified': 'is jammed' not in warning}
                return {'status':'PASS' if all(checks.values()) else 'INVALID','checks':checks}
            with patch.object(tech.counter.native, 'audit_native_logs', side_effect=inspect):
                results = tech.counter.crossing_checks(root, {'cases':[{
                    'case':tech.fixtures.CROSSING_CASE,'child_run_id':'child'}]},
                    [{'components':{'actor_stream':{},'movement_events':{}}}])
            self.assertEqual({r['case'] for r in results}, tech.counter.CASES)
            self.assertTrue(all(r['pass'] for r in results))
            self.assertEqual(stdout.read_bytes(), b'')


class SixFileRecordContracts(unittest.TestCase):
    def test_record_round_trip_and_repeat(self):
        with TemporaryDirectory(prefix='.offline-', dir=ROOT) as tmp:
            b = isolated(tmp)
            helper = tech.record_helper()
            entry = valid_entry(b)
            proof_path = b.records/'mock_proof.json'
            proof_path.write_text('{}', encoding='utf-8')
            proof = dict(status='PASS', purpose='core', core_adoption_permitted=True,
                         historical_diagnostic=False, checks={'core_preflight_provenance':True},
                         components={k:{'status':'PASS'} for k in tech.validation.RUN_COMPONENTS},
                         implementation_sha256=b.implementation, input_manifest_sha256=b.input_manifest_sha256,
                         manifest_sha256=entry['manifest_sha256'], validation_report=tech.relative(proof_path))
            with patch.object(tech, 'record_helper', return_value=helper), patch.object(
                    tech.validation, 'validate_run', return_value=proof), patch.object(
                    tech, 'bind_run', return_value=entry):
                self.assertEqual(tech.record_core(b, entry['run_id'])['status'], 'RECORDED')
                self.assertEqual(tech.record_core(b, entry['run_id'])['status'], 'ALREADY_RECORDED')
            rows = tech.ledger_rows(b)
            self.assertEqual(len(rows), 1)
            tech.accepted_prefix(b, rows)
            self.assertTrue(all((b.records / name).is_file() for name in tech.RECORD_NAMES))

    def test_rollback_and_single_writer(self):
        with TemporaryDirectory(prefix='.offline-', dir=ROOT) as tmp:
            b = isolated(tmp)
            helper = tech.record_helper()
            good = valid_entry(b)
            helper.record_six_files(ROOT, b.parameters, good, 'offline test')
            before = [(b.records/name).read_bytes() for name in tech.RECORD_NAMES]
            save = helper.save_json
            def fail_commit(path, contents):
                if contents.get('status') == 'COMMITTED':
                    raise OSError('injected commit failure')
                save(path, contents)
            with patch.object(helper, 'save_json', side_effect=fail_commit):
                with self.assertRaisesRegex(OSError, 'injected'):
                    helper.record_six_files(ROOT, b.parameters, valid_entry(b, 1, 'offline_rollback'), 'offline test')
            self.assertEqual([(b.records/name).read_bytes() for name in tech.RECORD_NAMES], before)
            self.assertIn('ROLLED_BACK', [tech.read(p)['status'] for p in b.workspace.glob('record_transactions/*/journal.json')])
            with helper.single_writer(b.workspace):
                with self.assertRaises(FileExistsError):
                    with helper.single_writer(b.workspace):
                        self.fail('second writer obtained lock')

    def test_wrong_order_and_technical_rejected(self):
        with TemporaryDirectory(prefix='.offline-', dir=ROOT) as tmp:
            b = isolated(tmp)
            helper = tech.record_helper()
            with self.assertRaisesRegex(ValueError, 'out-of-order'):
                tech.accepted_prefix(b, [valid_entry(b, 1)])
            with self.assertRaises(ValueError):
                helper.record_six_files(ROOT, b.parameters, dict(valid_entry(b), purpose='smoke'), 'offline')
            self.assertFalse((b.records / 'cell_validation.jsonl').exists())


def main():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    names = [test.id() for group in suite for test in group]
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or result.skipped:
        return 1
    path = Path(__file__).resolve()
    report = dict(status='PASS', tests_run=result.testsRun, test_ids=names, skipped=result.skipped,
                  scope='offline_geometry_and_synthetic_transactions', implementation_sha256=BINDING.implementation,
                  test_source_sha256={tech.relative(path): tech.sha(path)}, simulation_started=False, technical_ready=False)
    (path.parent/'technical_workflow_unit.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n',
                                                           encoding='utf-8', newline='\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

