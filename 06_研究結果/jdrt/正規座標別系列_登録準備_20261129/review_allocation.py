"""Read-only allocation checks for the Joso corrected-coordinate registration draft."""
import csv
import hashlib
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROGRAM = ROOT / '04_プログラム'
EXP = PROGRAM / 'output/sumo/regions/08211/experiments'
BUILD = EXP / 'jdrt_corrected_coordinates_static_build02'
ACTIVE = PROGRAM / 'config/jdrt_realtime_choice_v1.json'


def rows(path):
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    # Import the pure legacy allocator to compare every mesh against the frozen rule.
    sys.path.insert(0, str(PROGRAM / 'scripts'))
    from jdrt_corrected_static_inputs import load_rules
    from scenario_c_car_walk import allocate_bounded_proportional, build_elderly_population_map, round_half_up

    manifest = json.loads((BUILD / 'manifest.json').read_text(encoding='utf-8'))
    config = json.loads(ACTIVE.read_text(encoding='utf-8'))
    v7 = ROOT / config['workspace'] / config['input_directory']
    v7_before = {str(p.relative_to(ROOT)): sha(p) for p in v7.rglob('*') if p.is_file()}
    assert manifest['source_sha256'][ACTIVE.relative_to(ROOT).as_posix()] == sha(ACTIVE)
    source_rules = PROGRAM / 'data/scenario_c/ownership_sensitivity_20260826.csv'
    scenario = manifest['population_assumption']
    source, = [r for r in rows(source_rules) if r['scenario_id'] == scenario['scenario_id']]
    rate = float(source.pop('non_car_rate'))
    assert scenario == dict(source, non_car_rate=rate)
    assert source['source_status'] == 'formal_sensitivity_not_observed'

    attrs = rows(BUILD / 'population_types.csv')
    candidates = {r['KEY_CODE']: r for r in rows(BUILD / 'origin_candidates.csv')}
    assert len(attrs) == len(candidates) == len({r['KEY_CODE'] for r in attrs})
    raw, = (ROOT / n for n in manifest['source_sha256'] if n.endswith('/tblT001178Q08.txt'))
    age_map, _ = build_elderly_population_map(raw)
    assert all(int(r['elderly_pop']) == age_map[r['KEY_CODE']] for r in attrs)
    elderly = [int(r['elderly_pop']) for r in attrs]
    non_elderly = [int(r['non_elderly_pop']) for r in attrs]
    n_walk = round_half_up((sum(elderly) + sum(non_elderly)) * rate)
    n_walk_elderly = round_half_up(sum(elderly) * rate)
    assert [int(r['type4_no_car_elderly_pop']) for r in attrs] == allocate_bounded_proportional(
        elderly, n_walk_elderly, elderly)
    assert [int(r['type3_no_car_non_elderly_pop']) for r in attrs] == allocate_bounded_proportional(
        non_elderly, n_walk - n_walk_elderly, non_elderly)

    rules = load_rules()
    households, totals = rules['allocate_households'](attrs, rate)
    assert rows(BUILD / 'households.csv') == [{k: str(v) for k, v in r.items()} for r in households]
    included = rows(BUILD / 'people.csv')
    excluded = rows(BUILD / 'excluded_people.csv')
    city = included + excluded
    for people, flag, reason in (
        (included, '1', 'inside_hydraulic_domain'),
        (excluded, '0', 'origin_outside_hydraulic_domain'),
    ):
        for person in people:
            candidate = candidates[person['KEY_CODE']]
            assert person['origin_id'] == candidate['origin_id']
            assert candidate['in_hydraulic_domain'] == flag
            assert person['selection_reason'] == candidate['selection_reason'] == reason
    assert len(city) == len({p['source_person_id'] for p in city}) == totals['population']
    car_people = Counter(p['origin_id'] for p in city if p['base_mode'] == 'car')
    initial = {r['origin_id']: r['car_households'] for r in households}
    expected = initial.copy()
    deficits = sorted(origin for origin in car_people if initial[origin] == 0)
    eligible_floor = {origin: math.ceil(car_people[origin] / 3) for origin in initial}
    for origin in deficits:
        expected[origin] = 1
    for _ in deficits:
        donor = min(
            (other for other in expected if expected[other] > eligible_floor[other]),
            key=lambda other: (eligible_floor[other] - expected[other], -expected[other], other),
        )
        expected[donor] -= 1
    vehicles = rows(BUILD / 'city_vehicle_assignments.csv')
    by_origin = Counter(r['origin_id'] for r in vehicles)
    assert by_origin == {origin: count for origin, count in expected.items() if count}
    assert len(vehicles) == totals['car_households'] == len({r['vehicle_id'] for r in vehicles})
    audit = json.loads((BUILD / 'allocation_audit.json').read_text(encoding='utf-8'))
    assert len(audit['vehicle_adjustments']) == len({r['origin_id'] for r in audit['vehicle_adjustments']})
    assert {r['origin_id']: r['delta'] for r in audit['vehicle_adjustments']} == {
        origin: count - initial[origin] for origin, count in expected.items() if count != initial[origin]}

    old_ledger, = (ROOT / n for n in manifest['source_sha256'] if n.endswith('/car_occupancy_ledger.csv'))
    assert manifest['source_sha256'][old_ledger.relative_to(ROOT).as_posix()] == sha(old_ledger)
    cap = max(Counter(r['vehicle_id'] for r in rows(old_ledger)).values())
    assert cap == audit['observed_old_max_occupancy']
    people_by_origin = defaultdict(list)
    for person in city:
        if person['base_mode'] == 'car':
            people_by_origin[person['origin_id']].append(person)
    for origin, crew in people_by_origin.items():
        n = by_origin[origin]
        quotient, remainder = divmod(len(crew), n)
        expected_vehicle_ids = [
            f'scen_c_{origin}_{i + 1:04d}' for i in range(n)
            for _ in range(quotient + (i < remainder))]
        assert [p['vehicle_id'] for p in sorted(crew, key=lambda p: p['source_person_id'])] == expected_vehicle_ids
    occupancy = Counter(r['vehicle_id'] for r in city if r['vehicle_id'])
    assert set(occupancy) == {r['vehicle_id'] for r in vehicles}
    assert max(occupancy.values()) <= cap

    def scope_summary(people):
        used = Counter(p['vehicle_id'] for p in people if p['vehicle_id'])
        return dict(population=len(people), modes=dict(Counter(p['base_mode'] for p in people)),
                    types=dict(sorted(Counter(p['person_type'] for p in people).items())),
                    vehicles=len(used), occupancy_histogram=dict(sorted(Counter(used.values()).items())))

    assert v7_before == {str(p.relative_to(ROOT)): sha(p) for p in v7.rglob('*') if p.is_file()}
    assert manifest['source_sha256'][ACTIVE.relative_to(ROOT).as_posix()] == sha(ACTIVE)
    launcher = (PROGRAM / 'scripts/jdrt_realtime_choice.py').read_text(encoding='utf-8')
    direct_inputs = set(re.findall(r"directory / '([^']+)'", launcher))
    missing = sorted((direct_inputs & manifest['fixed_artifacts'].keys()) - manifest['artifacts'].keys())
    print(json.dumps(dict(
        status='ALLOCATION_REVIEW_PASS', manifest_sha256=sha(BUILD / 'manifest.json'),
        household_size=rules['HOUSEHOLD_SIZE'], household_totals=totals, rate=rate,
        rebalance_vehicle_count=len(deficits), rebalance_donor_origin_count=sum(
            count < initial[origin] for origin, count in expected.items()),
        old_max_occupancy=cap, city=scope_summary(city), in_domain=scope_summary(included),
        outside_domain=scope_summary(excluded), v7_config_sha256=sha(ACTIVE),
        local_v7_input_directory_present=v7.is_dir(), local_v7_input_file_count=len(v7_before),
        dynamic_direct_files_in_fixed_reference=missing,
    ), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

