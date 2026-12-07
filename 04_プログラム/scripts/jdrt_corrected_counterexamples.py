"""Reuse the frozen G4 crossing mutations without its v7 entry point."""
import ast
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

from scripts import jdrt_realtime_choice_validate as native
from scripts import jdrt_corrected_run_validate as validation
from scripts.jdrt_corrected_runtime import ROOT, check

G4 = '06_研究結果/jdrt/goal_20261017/G4_正式検証器_表会計候補試験.py'
CASES = {'v7_jam_argument_changed', 'v7_jam_argument_missing', 'v7_jammed_warning'}


def crossing_checks(technical, suite, baseline):
    source = ROOT / G4
    main, = (n for n in ast.parse(source.read_bytes()).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
    block, = (n for n in main.body if isinstance(n, ast.For)
              and CASES <= {x.value for x in ast.walk(n) if isinstance(x, ast.Constant)
                            and isinstance(x.value, str)})
    results = []
    namespace = dict(technical=technical, suite=suite, baseline=baseline, results=results,
                     original_read=Path.read_text, json=json, patch=patch, deepcopy=deepcopy, Path=Path,
                     validator=native)
    code = compile(ast.Module(body=[block], type_ignores=[]), str(source), 'exec')
    exec(code, namespace)
    check({r['case'] for r in results} == CASES and len(results) == len(CASES),
          'Frozen pedestrian counterexample coverage changed')
    return results


def prove(technical, suite, baseline, fingerprints):
    results = crossing_checks(technical, suite, baseline)
    unchanged = all(validation.file_sha(path) == digest for path, digest in fingerprints.items())
    return dict(status='PASS' if unchanged and all(r['pass'] for r in results) else 'FAIL',
                suite=suite['run_id'], historical_diagnostic=False, core_adoption_permitted=False,
                technical_ready=False, fixture_components=baseline, counterexamples=results,
                primary_outputs_unchanged=unchanged, primary_files_rechecked=len(fingerprints),
                validator_sha256=validation.file_sha(Path(validation.__file__)),
                test_sha256=validation.file_sha(ROOT / G4))

