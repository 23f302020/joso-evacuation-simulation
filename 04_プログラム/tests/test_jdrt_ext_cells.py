import json
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile
import unittest

from scripts.jdrt_ext_cells import build_cells, verify_cells


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'jdrt_ext_cells.py'
SPEC = ROOT / 'config'
PARENT_FILE = SPEC / 'jdrt_realtime_choice_corrected_v1_cells.json'
ARMS = ('base', 'walk050', 'walk100', 'ready0600', 'ready18000', 'depth', 'depththr')


class ExtCellsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parent = json.loads(PARENT_FILE.read_text(encoding='utf-8-sig'))
        config = SPEC / 'jdrt_realtime_choice_corrected_v1.json'
        cls.seeds = json.loads(config.read_text(encoding='utf-8-sig'))['seeds']

    def test_registered_arms_match_parent_rows(self):
        parent_by_id = {row['cell_id']: row for row in self.parent}
        suffixes = [f'facility_first_{condition}_seed{seed}' for seed in self.seeds
                    for condition in ('r0', 'u50_r1', 'u50_r2p900')]
        for arm in ARMS:
            with self.subTest(arm=arm):
                cells = build_cells(arm, self.parent)
                self.assertEqual(len(cells), 15)
                self.assertEqual([row['seed'] for row in cells], [s for s in self.seeds for _ in range(3)])
                self.assertEqual([row['cell_id'] for row in cells],
                                 [f'ext_{arm}_{suffix}' for suffix in suffixes])
                for row, suffix in zip(cells, suffixes):
                    parent_id = f'corr_{suffix}'
                    self.assertEqual(dict(row, cell_id=parent_id), parent_by_id[parent_id])
                verify_cells(arm, cells, self.parent)
        self.assertEqual(self.parent, json.loads(PARENT_FILE.read_text(encoding='utf-8-sig')))

    def test_invalid_extension_rows_are_rejected(self):
        cells = build_cells('base', self.parent)
        corr_id = cells[0]['cell_id'].replace('ext_base_', 'corr_', 1)
        missing_seed = dict(cells[0])
        del missing_seed['seed']
        cases = {
            'missing cell': cells[:-1],
            'duplicate': [cells[1], *cells[1:]],
            'out of order': [cells[1], cells[0], *cells[2:]],
            'wrong arm': build_cells('walk050', self.parent),
            'missing seed block': cells[3:],
            'missing seed field': [missing_seed, *cells[1:]],
            'corr prefix': [dict(cells[0], cell_id=corr_id), *cells[1:]],
            'changed parent field': [dict(cells[0], demand_level='u50'), *cells[1:]],
            'changed seed type': [dict(cells[0], seed=float(cells[0]['seed'])), *cells[1:]],
        }
        for name, invalid in cases.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                verify_cells('base', invalid, self.parent)

    def test_incomplete_or_reordered_parent_is_rejected(self):
        for parent in (self.parent[:-1], [self.parent[1], self.parent[0], *self.parent[2:]]):
            with self.subTest(length=len(parent)), self.assertRaises(ValueError):
                build_cells('base', parent)

    def run_cli(self, output, arm='depththr'):
        return subprocess.run([sys.executable, '-B', '-X', 'utf8', str(SCRIPT), '--arm', arm,
                               '--parent-cells', str(PARENT_FILE), '--out', str(output)],
                              capture_output=True, text=True, encoding='utf-8')

    def temp_output(self):
        with NamedTemporaryFile(suffix='.json', delete=False) as temp:
            output = Path(temp.name)
        self.addCleanup(output.unlink, missing_ok=True)
        return output

    def test_cli_round_trip(self):
        output = self.temp_output()
        output.unlink()
        result = self.run_cli(output)
        self.assertEqual(result.returncode, 0, result.stderr)
        cells = json.loads(output.read_text(encoding='utf-8'))
        verify_cells('depththr', cells, self.parent)
        self.assertEqual(cells, build_cells('depththr', self.parent))

    def test_cli_does_not_overwrite_existing_file(self):
        output = self.temp_output()
        original = b'an existing file\r\n'
        output.write_bytes(original)
        result = self.run_cli(output, arm='base')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('Output already exists', result.stderr)
        self.assertEqual(output.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
