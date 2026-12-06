"""Build and verify one extension arm's cells from the registered parent list."""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


ARMS = ('base', 'walk050', 'walk100', 'ready0600', 'ready18000', 'depth', 'depththr')
POLICIES = ('fixed_reference', 'facility_first')
PARENT_CONDITIONS = ((None, 'R0'), *((demand, scenario) for demand in ('u05', 'u50')
                                   for scenario in ('R1', 'R2P900', 'R2P0')))
EXT_CONDITIONS = ((None, 'R0'), ('u50', 'R1'), ('u50', 'R2P900'))
CELL_FIELDS = {'cell_id', 'destination_policy', 'demand_level', 'scenario', 'seed'}


def build_cells(arm, parent_cells):
    """Copy the selected parent rows in seed order and replace their IDs."""
    if arm not in ARMS:
        raise ValueError(f'Unknown extension arm: {arm!r}')
    if not isinstance(parent_cells, (list, tuple)) or len(parent_cells) != 70:
        raise ValueError('Expected 70 registered parent cells')
    if any(not isinstance(row, dict) or not CELL_FIELDS <= row.keys()
           or type(row['seed']) is not int for row in parent_cells):
        raise ValueError('Invalid registered parent cell fields')

    seeds = list(dict.fromkeys(row['seed'] for row in parent_cells))
    if len(seeds) != 5:
        raise ValueError('Expected five parent seed blocks')
    ordered = [(seed, policy, demand, scenario) for seed in seeds for policy in POLICIES
               for demand, scenario in PARENT_CONDITIONS]
    cells = []
    for row, (seed, policy, demand, scenario) in zip(parent_cells, ordered):
        if (row['seed'], row['destination_policy'], row['demand_level'], row['scenario']) != (
                seed, policy, demand, scenario):
            raise ValueError('Parent cells are incomplete, duplicated or out of order')
        suffix = '_'.join(label for label in (policy, demand, scenario.lower(), f'seed{seed}') if label)
        if row['cell_id'] != f'corr_{suffix}':
            raise ValueError(f"Invalid parent cell ID: {row['cell_id']!r}")
        if policy == 'facility_first' and (demand, scenario) in EXT_CONDITIONS:
            cell = deepcopy(row)
            cell['cell_id'] = f'ext_{arm}_{suffix}'
            cells.append(cell)
    return cells


def verify_cells(arm, cells, parent_cells):
    """Raise ValueError unless every child row matches its ordered parent row."""
    expected = build_cells(arm, parent_cells)
    if len(cells) != len(expected):
        raise ValueError(f'Expected {len(expected)} extension cells, got {len(cells)}')
    if any(not isinstance(row, dict) or not isinstance(row.get('cell_id'), str) for row in cells):
        raise ValueError('Every extension cell must have a string cell ID')
    ids = [row['cell_id'] for row in cells]
    if any(cell_id.startswith('corr') for cell_id in ids):
        raise ValueError('Extension cell ID retains the corr prefix')
    if len(set(ids)) != len(ids):
        raise ValueError('Duplicate extension cell ID')
    for row, reference in zip(cells, expected):
        if row['cell_id'] != reference['cell_id']:
            raise ValueError(f"Expected {reference['cell_id']}, got {row['cell_id']}")
        if json.dumps(row, sort_keys=True) != json.dumps(reference, sort_keys=True):
            raise ValueError(f"Extension fields differ from parent for {row['cell_id']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arm', required=True, choices=ARMS)
    parser.add_argument('--parent-cells', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()

    try:
        parent_cells = json.loads(args.parent_cells.read_text(encoding='utf-8-sig'))
        cells = build_cells(args.arm, parent_cells)
        temp = NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n', delete=False,
                                  prefix='.jdrt-ext-', dir=args.out.parent)
        stage = Path(temp.name)
        try:
            with temp:
                json.dump(cells, temp, ensure_ascii=False, indent=2)
                temp.write('\n')
            verify_cells(args.arm, json.loads(stage.read_text(encoding='utf-8')), parent_cells)
            if os.name == 'nt':
                stage.rename(args.out)
            else:
                # POSIX rename can replace an existing file. Linking fails if the target exists.
                os.link(stage, args.out)
        finally:
            stage.unlink(missing_ok=True)
    except FileExistsError:
        parser.error(f'Output already exists: {args.out}')
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
