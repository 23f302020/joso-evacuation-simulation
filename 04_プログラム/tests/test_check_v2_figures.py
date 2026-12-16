"""check_v2_figures: synthetic net and observations only; no SUMO, no research files."""
import csv
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from scripts import check_v2_figures as cf

NET = """<net>
  <edge id="e1"><lane id="e1_0" shape="0,0 100,0"/></edge>
  <edge id="e2"><lane id="e2_0" shape="100,0 200,0"/></edge>
  <edge id=":J1_0" function="internal"><lane id=":J1_0_0" shape="95,0 105,0"/></edge>
  <junction id="J1" x="100.0" y="0.0"/>
</net>"""
FIELDS = ['time_sec', 'phase', 'actor_id', 'kind', 'x', 'y', 'speed_mps', 'observation_kind']
NONE = -1073741824.0


def write_run(root, rows, end_sec=2.0, step=0.5):
    run = root / 'myrun'
    run.mkdir()
    (root / 'net.net.xml').write_text(NET, encoding='utf-8')
    (run / 'manifest.json').write_text(json.dumps(
        {'run_id': 'synthetic', 'end_sec': end_sec, 'step_sec': step}), encoding='utf-8')
    with gzip.open(run / 'actor_observations.csv.gz', 'wt', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        w.writerow(FIELDS)
        for t, actor, kind, x, y, speed, obs in rows:
            w.writerow([t, 'p', actor, kind, x, y, speed, obs])
    return run


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def row(**kw):
    base = dict(actor_id='a', kind='car', observation_kind='onroad', x=100.0, y=0.0, speed=1.0)
    base.update(kw)
    return base


class SelectionTests(unittest.TestCase):
    def test_junction_selection_marks_stopped_and_categories(self):
        rows = [row(actor_id='scen_c_mesh_1_1', speed=0.0),
                row(actor_id='background_3_1', kind='background', x=110.0),
                row(actor_id='choice_drt_0', kind='drt'),
                row(actor_id='choice_drt_1', kind='drt', observation_kind='parked', speed=0.0),
                row(actor_id='w1', kind='walk', speed=0.0, x=90.0),
                row(actor_id='far', x=900.0),
                row(actor_id='nopos', x=NONE, y=NONE)]
        got = {a['actor_id']: a for a in cf.select_for_junction(rows, (100.0, 0.0), 50.0)}
        self.assertEqual(set(got), {'scen_c_mesh_1_1', 'background_3_1', 'choice_drt_0',
                                    'choice_drt_1', 'w1'})
        self.assertEqual(got['scen_c_mesh_1_1']['category'], 'private')
        self.assertEqual(got['background_3_1']['category'], 'background')
        self.assertEqual(got['choice_drt_0']['category'], 'drt')
        self.assertEqual(got['choice_drt_1']['category'], 'drt_parked')
        self.assertEqual(got['w1']['category'], 'walk')
        self.assertTrue(got['scen_c_mesh_1_1']['stopped'])
        self.assertTrue(got['w1']['stopped'])
        self.assertFalse(got['background_3_1']['stopped'])
        self.assertFalse(got['choice_drt_1']['stopped'])  # parked is not "stopped on the road"

    def test_stopped_vehicles_only(self):
        rows = [row(actor_id='c0', speed=0.0), row(actor_id='c1', speed=2.0),
                row(actor_id='w', kind='walk', speed=0.0),
                row(actor_id='d', kind='drt', observation_kind='parked', speed=0.0),
                row(actor_id='nopos', speed=0.0, x=NONE, y=NONE)]
        self.assertEqual([a['actor_id'] for a in cf.select_stopped_vehicles(rows)], ['c0'])

    def test_times(self):
        self.assertEqual(cf.default_times(100.0, 0.5), [20.0, 40.0, 60.0, 80.0, 100.0])
        self.assertEqual(cf.snap_times([0.1, 1.26, 999], 10.0, 0.5), [0.5, 1.5, 10.0])


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def rows(self):
        out = []
        for t in (0.5, 1.0, 1.5, 2.0):
            out += [(t, 'c0', 'car', 100.0, 5.0, 0.0, 'onroad'),
                    (t, 'c1', 'car', 120.0, 0.0, 3.0, 'onroad'),
                    (t, 'w0', 'walk', 98.0, 2.0, 0.0, 'onroad'),
                    (t, 'd0', 'drt', NONE, NONE, NONE, 'departure_pending')]
        return out

    def test_files_per_requested_time_and_inputs_unchanged(self):
        run = write_run(self.root, self.rows())
        net = self.root / 'net.net.xml'
        before = (sha(run / 'actor_observations.csv.gz'), sha(run / 'manifest.json'), sha(net))
        out = self.root / 'figs'
        names = cf.run(run, out, junction=':J1', radius=60.0, times=[1.0, 2.0], net=net)
        self.assertEqual(names, ['junction_J1_t0000001.0s.png', 'stopped_vehicles_t0000001.0s.png',
                                 'junction_J1_t0000002.0s.png', 'stopped_vehicles_t0000002.0s.png'])
        for n in names:
            self.assertGreater((out / n).stat().st_size, 0)
        self.assertEqual(sorted(p.name for p in out.iterdir()), sorted(names))
        after = (sha(run / 'actor_observations.csv.gz'), sha(run / 'manifest.json'), sha(net))
        self.assertEqual(before, after)

    def test_default_times_and_no_junction(self):
        run = write_run(self.root, self.rows())
        names = cf.run(run, self.root / 'figs', net=self.root / 'net.net.xml')
        self.assertEqual(len(names), 4)  # default times snap to 0.5, 1.0, 1.5, 2.0 on a 2 s run
        self.assertTrue(all(n.startswith('stopped_vehicles_') for n in names))

    def test_refuses_protected_output_dirs(self):
        run = write_run(self.root, self.rows())
        for part in ('runs', 'smoke', 'technical', 'inputs'):
            with self.assertRaises(ValueError):
                cf.run(run, self.root / part / 'x', net=self.root / 'net.net.xml')
            self.assertFalse((self.root / part).exists())
        with self.assertRaises(ValueError):
            cf.run(run, run / 'figs', net=self.root / 'net.net.xml')

    def test_cli_exit_codes(self):
        run = write_run(self.root, self.rows())
        net = str(self.root / 'net.net.xml')
        self.assertEqual(cf.main(['--run-dir', str(run), '--out', str(self.root / 'o'),
                                  '--net', net, '--times', '1']), 0)
        self.assertEqual(cf.main(['--run-dir', str(run), '--out', str(self.root / 'o2'),
                                  '--net', net, '--junction', 'nope']), 2)


if __name__ == '__main__':
    unittest.main()
