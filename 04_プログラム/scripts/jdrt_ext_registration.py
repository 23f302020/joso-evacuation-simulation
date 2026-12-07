"""Registration CANDIDATE for one extension arm.

This only gathers what a registration would bind (SHA sets, capacity parameters, open user
judgments). It never issues formal_registration.json or execution_authorization.json, never
touches the parent records and never starts a run.
"""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil

from scripts import jdrt_corrected_runtime as corrected
from scripts.jdrt_ext_params import ARM_OVERRIDES, EXT_IMPLEMENTATION
from scripts.jdrt_ext_runtime import load_ext_binding, parent_sha_set


CANDIDATE_NAME = "registration_candidate.json"
FORBIDDEN_NAMES = ("formal_registration.json", "execution_authorization.json")

# Judgments reserved to the user (design S5 section 8). The recommendation is only a proposal.
OPEN_JUDGMENTS = (
    ("arm_composition", "Run 90 cells (5 arms) or 105 cells (6 arms incl. depththr)?", "90 cells; depththr after the first result"),
    ("levels", "Approve the arm levels in ARM_LEVELS (walk 0.5/1.0 m/s, ready 600/18000 s).", "approve as tabled"),
    ("ex02_applicability", "Apply the depth factor f(h) to Type3 as well as Type4?", "apply to both; record as limitation"),
    ("output_order", "Output location and run order after parent v1 completes.", "after parent v1; one arm at a time"),
    ("restricted_files", "Add the child record files to the CLAUDE.md restricted list.", "add"),
    ("parent_evidence_commit", "Commit the parent evidence before the child registration.", "commit first"),
    ("static_ledger", "Create a new static ledger per child (never append to the parent ledger).", "new ledger"),
    ("execution_authorization", "Issue a per-child execution_authorization.", "only after the user decides"),
)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _free_bytes(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free


def build_candidate(arm, *, root=None, parent_binding=None, parent_loader=None, expected_parent=None):
    """Return (candidate dict, base binding) for one arm. Raises if any binding check fails."""
    from scripts.jdrt_ext_ops import ext_technical_binding

    corrected.check(arm in ARM_OVERRIDES, f"Unsupported extension arm: {arm!r}")
    base = load_ext_binding(arm, root=root, parent_binding=parent_binding, parent_loader=parent_loader)
    technical = ext_technical_binding(base)
    parent = parent_sha_set(root)
    if expected_parent is not None:
        corrected.check(parent == expected_parent, "Parent SHA set differs from the expected record")
    cells = base.parameters["cells"]
    seeds = base.parameters["seeds"]
    body = {
        "status": "CANDIDATE",
        "registration_state": "NOT_REGISTERED",
        "arm": arm,
        "registration_id": base.parameters["registration_id"],
        "formal_registration_issued": False,
        "execution_authorized": False,
        "simulation_started": False,
        "config_sha256": base.parameter_sha256,
        "input_manifest_sha256": base.input_manifest_sha256,
        "ext_implementation": {name: technical.implementation[name] for name in EXT_IMPLEMENTATION},
        "implementation_sha256": dict(sorted(technical.implementation.items())),
        "parent_sha256": dict(sorted(parent.items())),
        "parent_compared_to_expected": expected_parent is not None,
        "capacity": {
            "cells": len(cells),
            "seeds": len(seeds),
            "people": base.input_manifest.get("people"),
            "duration_sec": base.parameters["simulation"]["duration_sec"],
            "per_cell_bytes_measured": None,
            "note": "per-cell size is measured by the school-PC smoke run; not estimated here",
        },
        "open_judgments": [dict(id=i, question=q, recommendation=r, status="OPEN") for i, q, r in OPEN_JUDGMENTS],
    }
    # The observed free space changes between calls, so it is kept out of the candidate hash.
    observed = {"free_bytes_at_workspace": _free_bytes(base.workspace)}
    return dict(body, candidate_sha256=sha256(_canonical(body)).hexdigest(), observed_unhashed=observed), base


def write_candidate(arm, *, explicit=False, **kwargs):
    """Write registration_candidate.json into the child's record directory only; never overwrite."""
    corrected.check(explicit is True, "Writing a candidate requires an explicit request")
    candidate, base = build_candidate(arm, **kwargs)
    records = base.records
    target = records / CANDIDATE_NAME
    corrected.check(target.name not in FORBIDDEN_NAMES and target.parent == records, "Refusing this target")
    corrected.check(records == records.resolve(), "Record directory must not be a link")
    corrected.check(not target.exists() and not target.is_symlink(),
                    "A candidate already exists; preserve it before an authorized replacement")
    records.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(CANDIDATE_NAME + ".tmp")
    corrected.check(not temporary.exists(), "A stale temporary candidate exists")
    temporary.write_bytes(_canonical(candidate) + b"\n")
    temporary.replace(target)
    return candidate


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", required=True, choices=ARM_OVERRIDES)
    parser.add_argument("--write", action="store_true", help="write registration_candidate.json (candidate only)")
    args = parser.parse_args(argv)
    try:
        if args.write:
            result = write_candidate(args.arm, explicit=True)
        else:
            result = build_candidate(args.arm)[0]
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
