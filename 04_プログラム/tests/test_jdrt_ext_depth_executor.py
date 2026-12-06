import ast
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import tokenize
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import networkx as nx

from tests.test_jdrt_ext_depth_control import PROJECT, STAGING, depth_settings, write_depths

from scripts import jdrt_ext_depth_executor as executor
from scripts.jdrt_ext_depth_control import WalkSpeedCapError
from scripts.jdrt_ext_depth_series import _temporary_directory
from scripts.jdrt_ext_depth_speed import limit_depth_m, speed_factor
from scripts.jdrt_ext_params import EXTENSION_FAMILY


@dataclass(frozen=True)
class Hook:
    parent_line: int
    summary: str
    digest: str = ''
    replacement: tuple[str, str] | None = None


REGISTERED = "parameters['population']['walk_mps'][p['person_type']]"
SET_REGISTERED = f't.person.setSpeed(pid, {REGISTERED})'
SET_CAP = 'issue_walk_cap(pid, cap, cap_record)'
PLAN_CAP = (f'enforced_stage_speed_mps={REGISTERED}', 'enforced_stage_speed_mps=cap')

# Additions pin the full statement source. Replacements permit one explicit edit
# to the original statement, with the rest of that statement checked by AST.
ALLOWED_HOOKS = {
    'control-import': Hook(33, '純粋関数と例外を読み込む',
        digest='3f6f90f0f3d1ff30b093aa352e8445f2b6ed54779eb044e3a35923fc2b014460'),
    'series-import': Hook(33, '水深 CSV の読み手を読み込む',
        digest='a65db9fe03d76b93705a4a07ba37d86095d5e0854baaf81de7db0ff2699edcb2'),
    'family-import': Hook(33, '子系列の識別子を読み込む',
        digest='f159e8e8281c6c80dae7aa54de3cd04b9c8b22144838c0e8d6a34f9ddf00c53f'),
    'child-binding': Hook(43, '親へのフォールバックを子 binding の必須検査に替える', replacement=(
        'binding = load_binding() if binding is None else binding',
        """if (binding is None or binding.parameters.get('extension_family') != EXTENSION_FAMILY
            or binding.parameters.get('arm') != 'depth'
            or binding.parameters.get('series_id') != 'joso_jdrt_ext_v1_depth'
            or binding.parameters.get('registration_id') != 'joso_jdrt_ext_v1_depth'):
        raise ValueError('A depth extension binding is required')""")),
    'depth-settings': Hook(44, '子の歩行速度設定を検査する',
        digest='061cdf7303c6e8734cae1ddb1417afe18cfa14468d2c9e908e280b9d577967f9'),
    'depth-input': Hook(73, 'fixture の水深は検証済みの入力先から、それ以外は binding から一度だけ読む',
        digest='37442fbede6191a12d7c52808c6c90b2f54fd8e49a7d769a46875435c7f304e0'),
    'cap-state': Hook(325, '直近に指示した上限を歩行者ごとに保持する',
        digest='ef428f246701287bac46a1c87707094f71b5b98e4e0ea536bb1506840c114727'),
    'compute-cap': Hook(361, '適用対象の上限とイベントを計算する',
        digest='42d574e69d149675d3eed899b0ee17fd4609231c45c2b5bf6a5a01659aaa8c93'),
    'issue-cap': Hook(361, '上限を指示し、監査用イベントと状態を残す',
        digest='57e83a6b31dce8ea4cd1dec4464d96d1dda3915d59d385d1f815d56e84121fc6'),
    'initial-cap': Hook(380, '出発エッジの上限を算出する',
        digest='c7d7654ac1ac16f8cdd70b5889f3c170db9418ce7b82e00326aef9040e2646a7'),
    'initial-stage': Hook(381, '初期歩行ステージに上限を渡す',
        replacement=(f'speed={REGISTERED}', 'speed=cap')),
    'initial-command': Hook(383, '初回出発の上限を指示する', replacement=(SET_REGISTERED, SET_CAP)),
    'initial-plan': Hook(386, '初回の walk_plan に上限を記録する', replacement=PLAN_CAP),
    'reroute-cap': Hook(584, 'ステージ交換後に現在エッジの上限を算出する',
        digest='87bccfaf0c19ed192f4fd10a5583fc18f8dbef22e1a56b893ee98e4618a3439d'),
    'reroute-command': Hook(584, '再経路化直後の上限を指示する', replacement=(SET_REGISTERED, SET_CAP)),
    'reroute-plan': Hook(590, '再経路化の walk_plan に上限を記録する', replacement=PLAN_CAP),
    'tick-cap': Hook(891, '閉鎖・再経路化・予算停止後に R2 を適用する',
        digest='30db55caf391be7113fb9b2cbca3026dcaa923eb66d48ddf88a67d9710e59849'),
    'observed-cap': Hook(963, 'ステップに有効だった上限で観測速度を検査する',
        digest='f9071d3964c2a87abf8a66c5dbac5daa35e6ab849e32dfb82717a606e40924f7'),
}


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def check_hook_diff(parent_source, child_source, allowed):
    """Restore only whitelisted statements and compare the complete AST."""
    require(allowed, 'Empty hook allowlist')
    parent = ast.parse(parent_source, type_comments=True)
    child = ast.parse(child_source, type_comments=True)
    markers = {}
    ids = set()
    for token in tokenize.generate_tokens(io.StringIO(child_source).readline):
        if token.type != tokenize.COMMENT or not token.string.startswith('# EXT-HOOK:'):
            continue
        match = re.fullmatch(r'# EXT-HOOK:([a-z][a-z0-9-]*)', token.string)
        line, col = token.start
        require(match and not token.line[:col].strip(), f'Malformed hook at child line {line}')
        hook = match[1]
        require(hook in allowed and hook not in ids, f'Unexpected or duplicate hook: {hook}')
        markers[line + 1, col] = hook
        ids.add(hook)
    require(ids == allowed.keys(), 'Hook IDs differ from the allowlist')
    require(tuple(markers.values()) == tuple(allowed), 'Hook order differs from the allowlist')
    seen = set()

    def restore(original, modified):
        if type(original) is not type(modified) or not isinstance(original, ast.AST):
            return modified
        for field, old_value in ast.iter_fields(original):
            new_value = getattr(modified, field)
            if not isinstance(old_value, list) or not isinstance(new_value, list):
                setattr(modified, field, restore(old_value, new_value))
                continue
            restored = []
            for node in new_value:
                hook = markers.get((node.lineno, node.col_offset)) if isinstance(node, ast.stmt) else None
                prior = old_value[len(restored)] if len(restored) < len(old_value) else None
                if hook is None:
                    restored.append(restore(prior, node))
                    continue
                permit = allowed[hook]
                require(isinstance(prior, ast.stmt) and prior.lineno == permit.parent_line,
                        f'Wrong parent anchor for {hook}')
                seen.add(hook)
                if permit.replacement is None:
                    source = ast.get_source_segment(child_source, node)
                    require(hashlib.sha256(source.encode('utf-8')).hexdigest() == permit.digest,
                            f'Unexpected added statement for {hook}')
                    continue
                before, after = permit.replacement
                source = ast.get_source_segment(parent_source, prior)
                require(source.count(before) == 1, f'Unexpected parent statement for {hook}')
                expected = ast.parse(source.replace(before, after), type_comments=True)
                require(len(expected.body) == 1 and ast.dump(node) == ast.dump(expected.body[0]),
                        f'Unexpected replacement for {hook}')
                restored.append(prior)
            setattr(modified, field, restored)
        return modified

    require(ast.dump(restore(parent, child)) == ast.dump(parent), 'Unmarked AST difference')
    require(seen == ids, 'Hook without a standalone statement in the expected AST position')


PARENT_EXECUTOR_SHA256 = 'a9ab5550f7880c0833b0fedfef778aff70c765de534644f9fe1a440a34c557fd'


class HookDiffTest(unittest.TestCase):
    def test_executor_copy_diff(self):
        parent = PROJECT / 'scripts/jdrt_corrected_executor.py'
        # The diff test is only meaningful against the registered parent executor.
        self.assertEqual(hashlib.sha256(parent.read_bytes()).hexdigest(), PARENT_EXECUTOR_SHA256)
        child = Path(executor.__file__)
        check_hook_diff(parent.read_text(encoding='utf-8'), child.read_text(encoding='utf-8'), ALLOWED_HOOKS)

    def test_same_edit_in_parent_and_child_is_caught_by_the_parent_pin(self):
        parent = PROJECT / 'scripts/jdrt_corrected_executor.py'
        edited = parent.read_text(encoding='utf-8').replace('1e-6', '1e-3', 1)
        self.assertNotEqual(hashlib.sha256(edited.encode('utf-8')).hexdigest(), PARENT_EXECUTOR_SHA256)

    def test_allowlist_rejects_unapproved_edits(self):
        parent = 'x = 1\ny = 2\n'
        addition = 'z = 3'
        allowed = {'sample': Hook(2, 'Add z', digest=hashlib.sha256(addition.encode()).hexdigest())}
        child = f'x = 1\n# EXT-HOOK:sample\n{addition}\ny = 2\n'
        check_hook_diff(parent, child, allowed)
        for modified, rules in [
            (child, {}),
            (child.replace('x = 1', 'x = 9'), allowed),
            (child.replace('z = 3', 'z = 9'), allowed),
            (child.replace('sample', 'unapproved'), allowed),
            (f'# EXT-HOOK:sample\n{addition}\n' + parent, allowed),
            (child + '# EXT-HOOK:sample\nz = 3\n', allowed),
            (parent, allowed),
        ]:
            with self.subTest(child=modified, allowed=rules), self.assertRaises(AssertionError):
                check_hook_diff(parent, modified, rules)

    def test_replacement_checks_other_arguments_and_the_marker_target(self):
        parent = 'f(speed=1, stop=2)\ng(6)\n'
        allowed = {'sample': Hook(1, 'Use cap', replacement=('speed=1', 'speed=cap'))}
        child = '# EXT-HOOK:sample\nf(speed=cap, stop=2)\ng(6)\n'
        check_hook_diff(parent, child, allowed)
        for modified in [
            child.replace('stop=2', 'stop=99'),
            child.replace('g(6)', 'g(7)'),
            'f(speed=cap, stop=2)\n# EXT-HOOK:sample\ng(6)\n',
        ]:
            with self.subTest(child=modified), self.assertRaises(AssertionError):
                check_hook_diff(parent, modified, allowed)


class ExecutorTest(unittest.TestCase):
    def test_fixture_depth_is_checked_and_read_once_from_its_own_directory(self):
        root = self.enterContext(_temporary_directory(tempfile.gettempdir()))
        folder = root / 'child/technical/run/fixture_inputs'
        folder.mkdir(parents=True)
        series = 'joso_jdrt_ext_v1_depth'
        cfg = dict(arm='depth', extension_family=EXTENSION_FAMILY, series_id=series,
                   registration_id=series, workspace='child', execution={},
                   native_diagnostic_observation_contract={},
                   population={'walk_depth_speed': depth_settings()})
        parameter = folder / 'fixture_parameters.json'
        parameter.write_text(json.dumps(dict(cfg, protocol='realtime_choice_fixture_v1')), encoding='utf-8')
        graphs = folder / 'graphs.json'
        graphs.write_text('{"pedestrian":{"nodes":{"long":{}}}}', encoding='utf-8')
        fixtures = executor.jdrt_ext_depth_fixtures
        manifest = dict(fixture_case='walk_budget', research_adoption_permitted=False, source_sha256={},
                        artifacts={graphs.name: executor.sha(graphs)})
        (folder / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        path = folder / 'edge_depth_series.csv'
        path.write_bytes(fixtures._prepared_depth_csv('walk_budget', folder))
        binding = SimpleNamespace(parameters=cfg, inputs=root / 'registered', input_manifest={},
                                  parameter_path=root / 'child.json')
        with patch.object(executor, 'ROOT', root), patch.object(executor, 'prepare_run', return_value=(None, None, None)), \
             patch.object(executor, 'require_execution_authorization'), \
             patch.object(executor.jdrt_ext_depth_speed, 'DepthSeries', side_effect=RuntimeError('stop before native run')) as depth:
            with self.assertRaisesRegex(ValueError, 'must be isolated'):
                executor.run('fixture_walk_budget', 'run', 'fixture', fixture_directory=binding.inputs, binding=binding)
            depth.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, 'stop before native run'):
                executor.run('fixture_walk_budget', 'run', 'fixture', fixture_directory=folder, binding=binding)
            depth.assert_called_once_with(path)
            path.write_bytes(path.read_bytes() + b'\n')
            with self.assertRaisesRegex(ValueError, 'CSV SHA'):
                executor.run('fixture_walk_budget', 'run', 'fixture', fixture_directory=folder, binding=binding)
            depth.assert_called_once()

    def test_rejects_missing_or_wrong_binding_before_preparing_run(self):
        invalid = (None, SimpleNamespace(parameters={}),
                   SimpleNamespace(parameters={'extension_family': EXTENSION_FAMILY, 'arm': 'base'}))
        with patch.object(executor, 'load_binding') as load, patch.object(executor, 'prepare_run') as prepare:
            for binding in invalid:
                with self.subTest(binding=binding), self.assertRaisesRegex(ValueError, 'depth extension binding'):
                    executor.run('cell', 'run', binding=binding)
            series = 'joso_jdrt_ext_v1_depth'
            bad_settings = SimpleNamespace(parameters={'extension_family': EXTENSION_FAMILY, 'arm': 'depth',
                                                       'series_id': series, 'registration_id': series})
            with self.assertRaisesRegex(ValueError, 'population.walk_depth_speed'):
                executor.run('cell', 'run', binding=bad_settings)
            load.assert_not_called()
            prepare.assert_not_called()

    def run_smoke(self, *, overspeed=False):
        # A normal mkdir inherits the staging ACL on Windows. tempfile's
        # private directory ACL can deny subsequent writes in a sandbox.
        reservation = self.enterContext(tempfile.NamedTemporaryFile(dir=STAGING))
        root = Path(reservation.name + '.d')
        root.mkdir()
        self.addCleanup(shutil.rmtree, root)
        inputs = root / 'inputs'
        inputs.mkdir()
        run_dir = root / 'run'
        config_file = PROJECT / 'spec/jdrt_realtime_choice_corrected_v1.json'
        if not config_file.is_file():
            config_file = PROJECT / 'config/jdrt_realtime_choice_corrected_v1.json'
        config = json.loads(config_file.read_text(encoding='utf-8'))
        series = 'joso_jdrt_ext_v1_depth'
        config.update(extension_family=EXTENSION_FAMILY, arm='depth', workspace='workspace',
                      series_id=series, registration_id=series)
        config['execution']['implementation_files'] = []
        config['hazard']['pedestrian_depth_m'] = limit_depth_m()
        config['population']['walk_depth_speed'] = depth_settings()
        config_path = root / 'config.json'
        config_path.write_text(json.dumps(config), encoding='utf-8')
        binding = SimpleNamespace(parameters=config, inputs=inputs, input_manifest={}, parameter_path=config_path)
        cell = {'cell_id': 'cell', 'scenario': 'R0', 'seed': 1, 'destination_policy': 'facility_first'}
        (inputs / 'manifest.json').write_text('{}', encoding='utf-8')
        (inputs / 'bounded.net.xml').write_text('<net/>', encoding='utf-8')
        write_depths(inputs / 'edge_depth_series.csv', a=(0.2, 0.2), b=(0.3, 0.4),
                     cut=(0, limit_depth_m()), alt=(0.55, 0.55), end=(0, 0))
        binding.input_manifest = {'artifacts': {'edge_depth_series.csv': executor.sha(inputs / 'edge_depth_series.csv')}}
        rows = {
            'origins.csv': [{'origin_id': 'o', 'edge_id': 'a'}],
            'destinations_facility_first.csv': [{'origin_id': 'o', 'terminal_id': 'd',
                                                'car_route': '["a"]', 'walk_route': '["a"]', 'walk_length_m': '1000'}],
            'terminals.csv': [{'terminal_id': 'd', 'edge_id': 'end', 'kind': 'facility', 'capacity': 4}],
            'place_positions.csv': [{'kind': kind, 'place_id': name, 'pedestrian_pos_m': pos}
                                    for kind, name, pos in [('origin', 'o', 0), ('terminal', 'd', 9)]],
            'hazard.csv': [{'edge_id': 'cut', 'mode': 'pedestrian', 'closure_sec': 300}],
            'common_realization_seed1.csv': [{'person_id': 'p', 'person_type': 'type4', 'origin_id': 'o',
                                              'base_mode': 'walk', 'vehicle_id': '', 'ready_sec': 0,
                                              'intent_u05': False, 'intent_u50': False}],
        }
        for name, records in rows.items():
            executor.write_csv(inputs / name, records)

        commands = []
        state = SimpleNamespace(now=0, road='', stage=None, speed=0.)
        tc = SimpleNamespace(**{f'VAR_{name}': name for name in (
            'ROAD_ID', 'LANE_ID', 'SPEED', 'DECEL', 'EMERGENCY_DECEL', 'DISTANCE',
            'ROUTE_INDEX', 'POSITION', 'LANEPOSITION', 'STOPSTATE',
        )}, INVALID_DOUBLE_VALUE=-999, STAGE_WALKING=2)

        def add(pid, edge, *, pos, typeID):
            state.road = edge
            commands.append(('add', state.now, pid, edge, pos, typeID))

        def append(pid, path, *, arrivalPos, speed):
            state.stage = SimpleNamespace(type=tc.STAGE_WALKING, edges=list(path),
                                          departPos=0., arrivalPos=arrivalPos, length=1000.)
            commands.append(('append', state.now, pid, speed))

        def set_speed(pid, speed):
            state.speed = speed
            commands.append(('speed', state.now, pid, speed))

        def replace_stage(pid, index, stage):
            state.stage = deepcopy(stage)
            commands.append(('replace', state.now, pid, tuple(stage.edges)))

        def step():
            state.now += .5
            if state.now == 1:
                state.road = ':junction'
            elif state.now == 1.5:
                state.road = 'b'
            elif state.now == 300.5:
                state.road = 'alt'

        def observed():
            speed = .58 if overspeed else state.speed
            return {'p': {tc.VAR_ROAD_ID: state.road, tc.VAR_SPEED: speed,
                          tc.VAR_POSITION: (1., 2.), tc.VAR_LANEPOSITION: 1.}}

        person = SimpleNamespace(add=add, appendWalkingStage=append, setSpeed=set_speed, replaceStage=replace_stage,
                                 getRemainingStages=lambda pid: 1, getStage=lambda pid, index: deepcopy(state.stage),
                                 getIDList=lambda: ['p'] if state.road else [], getRoadID=lambda pid: state.road,
                                 getPosition=lambda pid: (1., 2.), getLanePosition=lambda pid: 1.,
                                 getMaxSpeed=lambda pid: state.speed, getSpeed=lambda pid: state.speed,
                                 getTypeID=lambda pid: 'walk_type4', getSpeedFactor=lambda pid: 1.,
                                 getAllSubscriptionResults=observed, subscribe=Mock())
        simulation = SimpleNamespace(getTime=lambda: state.now, getArrivedPersonIDList=list,
                                     getArrivedIDList=list, getStartingTeleportIDList=list,
                                     getCollidingVehiclesIDList=list, getPendingVehicles=list)
        connection = SimpleNamespace(person=person, simulation=simulation, simulationStep=step,
                                     vehicle=SimpleNamespace(getIDList=list, getAllSubscriptionResults=dict),
                                     vehicletype=SimpleNamespace(getMaxSpeed=lambda typ: state.speed),
                                     _process=SimpleNamespace(pid=123, args=['fake']), getVersion=lambda: (0, 'fake'),
                                     close=lambda: (run_dir / 'tripinfo.xml').write_text('<tripinfos/>', encoding='utf-8'))
        traci = SimpleNamespace(constants=tc, start=Mock(), getConnection=lambda run_id: connection)
        sumolib = SimpleNamespace(net=SimpleNamespace(readNet=lambda *args, **kwargs: SimpleNamespace(getEdges=list)))
        original_path = ['a', 'b', 'cut', 'end']
        replacement_path = ['b', 'alt', 'end']
        graph = nx.DiGraph()
        graph.add_nodes_from(original_path + ['alt'])
        topology = nx.DiGraph()
        topology.add_nodes_from([('cut', 0), ('cut', 1)])

        def walking_route(active_topology, start, target, start_pos, end_pos):
            if start == 'b':
                self.assertNotIn(('cut', 0), active_topology)
                self.assertNotIn('cut', graph)
                return replacement_path, 1000.
            return original_path, 1000.

        self.enterContext(patch.dict(sys.modules, {'sumolib': sumolib}))
        self.enterContext(patch.multiple(
            executor, ROOT=root, prepare_run=Mock(return_value=(cell, run_dir, executor.pedestrian_squeeze_options(
                config['native_diagnostic_observation_contract']))), require_execution_authorization=Mock(),
            resolve_choice_toolchain=Mock(return_value={'sumo': 'fake'}), load_choice_traci=Mock(return_value=traci),
            choice_runtime_fingerprint=Mock(return_value={}), load_graphs=Mock(return_value={
                'passenger': nx.DiGraph(), 'pedestrian': graph}), pedestrian_endpoint_topology=Mock(return_value=topology),
            positioned_walk_route=walking_route,
        ))
        manifest = executor.run('cell', 'run', 'smoke', 301, binding=binding)
        events = [json.loads(line) for line in (run_dir / 'events.jsonl').read_text(encoding='utf-8').splitlines()]
        return manifest, events, commands

    def test_smoke_loop_orders_initial_ticking_closure_reroute_and_pre_step_caps(self):
        manifest, events, commands = self.run_smoke()
        self.assertEqual(manifest['status'], 'COMPLETED')
        expected = [(0, 'a', .2, 'initial'), (1.5, 'b', .3, 'tick'), (299.5, 'b', .3, 'reroute'),
                    (300, 'b', .4, 'tick'), (300.5, 'alt', .55, 'tick')]
        caps = [event for event in events if event['event'] == 'walk_speed_cap']
        self.assertEqual([(e['time_sec'], e['edge_id'], e['depth_m'], e['trigger']) for e in caps], expected)
        for event in caps:
            self.assertEqual(event['registered_mps'], .58)
            self.assertAlmostEqual(event['cap_mps'], .58 * speed_factor(event['depth_m']))
        self.assertEqual(commands, [
            ('add', 0, 'p', 'a', 0, 'walk_type4'), ('append', 0, 'p', caps[0]['cap_mps']),
            ('speed', 0, 'p', caps[0]['cap_mps']), ('speed', 1.5, 'p', caps[1]['cap_mps']),
            ('replace', 299.5, 'p', ('b', 'cut', 'end')), ('replace', 299.5, 'p', ('b', 'alt', 'end')),
            ('speed', 299.5, 'p', caps[2]['cap_mps']), ('speed', 300, 'p', caps[3]['cap_mps']),
            ('speed', 300.5, 'p', caps[4]['cap_mps']),
        ])
        closure = next(event for event in events if event['event'] == 'closure_applied')
        self.assertEqual(closure['time_sec'], 299.5)
        self.assertLess(events.index(closure), events.index(caps[2]))
        plans = [e for e in events if e['event'] == 'walk_plan']
        self.assertEqual([e['enforced_stage_speed_mps'] for e in plans], [caps[0]['cap_mps'], caps[2]['cap_mps']])

    def test_observation_below_registered_limit_but_above_command_is_rejected(self):
        with self.assertRaisesRegex(WalkSpeedCapError, 'exceeds instructed cap'):
            self.run_smoke(overspeed=True)
