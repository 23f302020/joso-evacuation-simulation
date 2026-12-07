"""Derive an unregistered configuration from the registered JSON."""

import argparse
import hashlib
import json
import os
import re
import tempfile
from copy import deepcopy
from itertools import combinations
from pathlib import Path, PureWindowsPath

# One list for both sides: T3 writes these SHA-256 values into the child input manifest and T4
# re-derives them. A file added here is covered by generation and verification at the same time.
EXT_IMPLEMENTATION = (
    "04_プログラム/scripts/jdrt_ext_runtime.py",
    "04_プログラム/scripts/jdrt_ext_params.py",
    "04_プログラム/scripts/jdrt_ext_cells.py",
    "04_プログラム/scripts/jdrt_ext_inputs.py",
    "04_プログラム/scripts/jdrt_ext_hazard.py",
    "04_プログラム/scripts/jdrt_ext_depth_series.py",
    "04_プログラム/scripts/jdrt_ext_depth_speed.py",
    "04_プログラム/scripts/jdrt_ext_ready_dataset.py",
)

if __package__:
    from scripts.jdrt_ext_depth_speed import limit_depth_m
else:
    from jdrt_ext_depth_speed import limit_depth_m


ALLOWED_OVERRIDES = {"population.walk_mps.type4"}
# 登録時にユーザーが確定
ARM_LEVELS = {
    "base": {},
    "walk050": {"population.walk_mps.type4": 0.5},
    "walk100": {"population.walk_mps.type4": 1.0},
    "ready0600": {"population.ready_interval_sec": [0, 600]},
    "ready18000": {"population.ready_interval_sec": [0, 18000]},
    "depth": {"hazard.pedestrian_depth_m": limit_depth_m()},
}
DEPTH_GATE = "depth_speed_cap_audit"
ARM_OVERRIDES = {
    "base": set(),
    "walk050": ALLOWED_OVERRIDES.copy(),
    "walk100": ALLOWED_OVERRIDES.copy(),
    "ready0600": {"population.ready_interval_sec", "static_registration"},
    "ready18000": {"population.ready_interval_sec", "static_registration"},
    "depth": {"hazard.pedestrian_depth_m", "population.walk_depth_speed", "acceptance_gates"},
}
EXTENSION_FAMILY = "joso_jdrt_corrected_ext_v1"
EXTENSION_KEYS = {"extension_family", "arm"}
DISTINCT_IDENTITY_KEYS = (
    "series_id", "registration_id", "record_directory", "workspace",
    "input_directory", "cell_file",
)
IDENTITY_IDS = {"series_id", "registration_id"}
IDENTITY_PATHS = (
    *((key,) for key in DISTINCT_IDENTITY_KEYS if key not in IDENTITY_IDS),
    ("pap",), ("registry_document",),
    ("static_registration", "ledger"), ("static_registration", "manifest", "path"),
)
IDENTITY_KEYS = {
    *DISTINCT_IDENTITY_KEYS, "status", "static_registration", "pap", "registry_document",
}
REGISTRATION_FLAGS = {"technical_ready": False, "simulation_authorized": False}
MISSING = object()
JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[^ \t\r\n{}\[\],:"]+|[{}\[\],:]')


def _validate_override(key, old, value):
    if type(value) not in (int, float) or not 0 < value <= 3.0:
        raise ValueError(f"{key} must be a finite number in (0, 3.0]")
    if value == old:
        raise ValueError(f"{key} must differ from the parent")


def _validate_identity_value(path, old, value):
    key = _format_path(path)
    if old is not MISSING and type(value) is not type(old):
        raise ValueError(f"{key} must keep the parent's value type")
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    if len(path) == 1 and path[0] in IDENTITY_IDS:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError(f"{key} must contain only ASCII letters, digits, '_' or '-'")
    else:
        parts = value.split("/")
        if "\\" in value or PureWindowsPath(value).anchor or ".." in parts:
            raise ValueError(f"{key} must use a relative path without '..' or backslashes")
        if path in IDENTITY_PATHS and any(part in ("", ".") or "\0" in part for part in parts):
            raise ValueError(f"{key} must use a relative path without empty, '.' or NUL components")


def _normalize_identity_path(value):
    return "/".join(value.split("/")).casefold()


def _check_separate_paths(key, first, second):
    first, second = map(_normalize_identity_path, (first, second))
    if first == second or first.startswith(second + "/") or second.startswith(first + "/"):
        raise ValueError(f"{key} paths must be separate and cannot be nested")


def _arm_overrides(arm):
    if not isinstance(arm, str) or arm not in ARM_OVERRIDES:
        raise ValueError(f"Invalid arm: {arm!r}")
    return ARM_OVERRIDES[arm]


def _verify_extension(parent, child, arm):
    if child.get("extension_family") != EXTENSION_FAMILY:
        raise ValueError(f"extension_family must be {EXTENSION_FAMILY}")
    if child.get("arm") != arm:
        raise ValueError(f"arm must be {arm}")
    expected_id = f"joso_jdrt_ext_v1_{arm}"
    if any(child.get(key) != expected_id for key in IDENTITY_IDS):
        raise ValueError(f"series_id and registration_id must both be {expected_id}")
    for key in ("workspace", "record_directory", "input_directory"):
        old, new = parent.get(key, MISSING), child.get(key, MISSING)
        _validate_identity_value((key,), MISSING, old)
        _validate_identity_value((key,), old, new)
        if key == "input_directory":
            if _normalize_identity_path(new) == _normalize_identity_path(old):
                raise ValueError(f"{key} must differ from the parent")
        else:
            _check_separate_paths(key, old, new)
    _check_separate_paths("Child workspace and record_directory",
                          child["workspace"], child["record_directory"])
    _check_separate_paths("Child workspace and parent record_directory",
                          child["workspace"], parent["record_directory"])
    _check_separate_paths("Child record_directory and parent workspace",
                          child["record_directory"], parent["workspace"])
    for key in ("pap", "registry_document"):
        _require_distinct_document(key, parent[key], child.get(key, MISSING))


def _require_distinct_document(key, old, new):
    _validate_identity_value(tuple(key.split(".")), old, new)
    if _normalize_identity_path(old) == _normalize_identity_path(new):
        raise ValueError(f"{key} must differ from the parent")


def verify_sibling_isolation(children):
    """Validate workspace and record paths across an iterable of arm configurations."""
    children = list(children)
    for child in children:
        _arm_overrides(child.get("arm"))
        for key in ("workspace", "record_directory"):
            _validate_identity_value((key,), MISSING, child.get(key, MISSING))
    for first, second in combinations(children, 2):
        if first["arm"] != second["arm"]:
            for key in ("workspace", "record_directory"):
                _check_separate_paths(key, first[key], second[key])


def _validate_arm_override(path, old, new):
    key = _format_path(path)
    if key in ALLOWED_OVERRIDES:
        _validate_override(key, old, new)
    elif key == "population.ready_interval_sec":
        if (not isinstance(new, list) or len(new) != 2
                or any(type(bound) is not int for bound in new) or not 0 <= new[0] <= new[1]):
            raise ValueError(f"{key} must be [lower, upper] with ordered nonnegative integers")
    elif key == "hazard.pedestrian_depth_m":
        if type(new) not in (int, float) or not 0 <= new < float("inf"):
            raise ValueError(f"{key} must be a finite nonnegative number")
    elif key == "population.walk_depth_speed":
        if not isinstance(new, dict):
            raise ValueError(f"{key} must be a dict")
    elif key == "static_registration":
        if (not isinstance(new, dict) or new.keys() != {"ledger", "dataset_id", "manifest"}
                or not isinstance(new["manifest"], dict)
                or new["manifest"].keys() != {"path", "sha256"}):
            raise ValueError(f"{key} must contain ledger, dataset_id and manifest (path, sha256)")
        for parts, value in (
            (("ledger",), new["ledger"]), (("dataset_id",), new["dataset_id"]),
            (("manifest", "path"), new["manifest"]["path"]),
        ):
            _validate_identity_value((*path, *parts), MISSING, value)
        sha256 = new["manifest"]["sha256"]
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            raise ValueError(f"{key}.manifest.sha256 must be a SHA-256 hex digest")
        _require_distinct_document(f"{key}.ledger", old["ledger"], new["ledger"])
        _require_distinct_document(f"{key}.manifest.path", old["manifest"]["path"], new["manifest"]["path"])
    elif key == "acceptance_gates":
        if (not isinstance(old, dict) or not isinstance(new, dict)
                or any(previous is not MISSING or parts != (DEPTH_GATE,)
                       for parts, previous, _ in _differences(old, new))):
            raise ValueError(f"{key} may only add the {DEPTH_GATE} gate")


def derive_config(parent, overrides, identity, *, arm=None):
    """Copy the parent and apply only permitted changes."""
    child = deepcopy(parent)
    allowed = ALLOWED_OVERRIDES if arm is None else _arm_overrides(arm)
    for key, value in overrides.items():
        if key not in allowed:
            raise ValueError(f"Override key is not allowed: {key}")
        *sections, leaf = key.split(".")
        target = child
        for section in sections:
            if not isinstance(target, dict) or section not in target:
                raise ValueError(f"Override path is absent from parent: {key}")
            target = target[section]
        if not isinstance(target, dict) or (leaf not in target and key != "population.walk_depth_speed"):
            raise ValueError(f"Override path is absent from parent: {key}")
        if key in ALLOWED_OVERRIDES:
            _validate_override(key, target[leaf], value)
            target[leaf] = float(value)
        elif key == "acceptance_gates":
            if not isinstance(target[leaf], dict) or not isinstance(value, dict):
                raise ValueError(f"{key} must be a dict of new gates")
            if target[leaf].keys() & value.keys():
                raise ValueError(f"{key} may only add new gate names")
            target[leaf].update(deepcopy(value))
        else:
            target[leaf] = deepcopy(value)
    identity_keys = IDENTITY_KEYS
    if arm is not None:
        child.update(extension_family=EXTENSION_FAMILY, arm=arm)
        identity_keys = (IDENTITY_KEYS - {"static_registration"}) | EXTENSION_KEYS
        if "static_registration" in allowed and "static_registration" not in overrides:
            identity_keys.add("static_registration")
    for key, value in identity.items():
        if key not in identity_keys:
            raise ValueError(f"Identity key is not allowed: {key}")
        if arm is None or key not in allowed | EXTENSION_KEYS:
            for path, old, new in _differences(parent.get(key, MISSING), value, (key,)):
                _validate_identity_value(path, old, new)
        child[key] = deepcopy(value)
    child.update(REGISTRATION_FLAGS)
    if arm is not None:
        verify_derived(parent, child, arm=arm)
    return child


def _differences(parent, child, path=(), *, atomic_paths=()):
    if path in atomic_paths:
        if next(_differences(parent, child), None) is not None:
            yield path, parent, child
    elif isinstance(parent, dict) and isinstance(child, dict):
        for key in dict.fromkeys([*parent, *child]):
            yield from _differences(
                parent.get(key, MISSING), child.get(key, MISSING), (*path, key),
                atomic_paths=atomic_paths,
            )
    elif isinstance(parent, list) and isinstance(child, list):
        for index in range(max(len(parent), len(child))):
            old = parent[index] if index < len(parent) else MISSING
            new = child[index] if index < len(child) else MISSING
            yield from _differences(old, new, (*path, index), atomic_paths=atomic_paths)
    elif type(parent) is not type(child) or parent != child:
        yield path, parent, child


def _format_path(path):
    return "".join(
        f"[{part}]" if isinstance(part, int) else ("." if index else "") + part
        for index, part in enumerate(path)
    )


def changed_paths(parent, child):
    """Return changed paths in parent traversal order, with additions last at each level."""
    return [_format_path(path) for path, _, _ in _differences(parent, child)]


def verify_derived(parent, child, allowed_overrides=ALLOWED_OVERRIDES, *,
                   require_distinct_identity=False, arm=None):
    """Validate registration flags, permitted differences and required identities."""
    for key in REGISTRATION_FLAGS:
        if child.get(key) is not False:
            raise ValueError(f"{key} must be false")
    identity_keys = IDENTITY_KEYS
    if arm is not None:
        allowed_overrides = _arm_overrides(arm)
        _verify_extension(parent, child, arm)
        identity_keys = IDENTITY_KEYS - {"static_registration"}
    if require_distinct_identity:
        parent_paths = {}
        for path in IDENTITY_PATHS:
            value = parent
            for part in path:
                value = value.get(part, MISSING) if isinstance(value, dict) else MISSING
            if isinstance(value, str):
                parent_paths.setdefault(_normalize_identity_path(value), _format_path(path))
        for key in DISTINCT_IDENTITY_KEYS:
            old = parent.get(key, MISSING)
            value = child.get(key, MISSING)
            _validate_identity_value((key,), old, value)
            if key in IDENTITY_IDS:
                if value == old:
                    raise ValueError(f"{key} must differ from the parent")
            else:
                parent_key = parent_paths.get(_normalize_identity_path(value))
                if parent_key is not None:
                    raise ValueError(f"{key} must differ from the parent's {parent_key}")

    overrides = {tuple(key.split(".")) for key in allowed_overrides}
    unexpected = []
    atomic_paths = overrides if arm is not None else ()
    for path, old, new in _differences(parent, child, atomic_paths=atomic_paths):
        if path and path[0] in identity_keys:
            _validate_identity_value(path, old, new)
        elif path in overrides:
            if arm is None:
                _validate_override(_format_path(path), old, new)
            else:
                _validate_arm_override(path, old, new)
        elif arm is not None and len(path) == 1 and path[0] in EXTENSION_KEYS:
            continue
        elif not (len(path) == 1 and path[0] in REGISTRATION_FLAGS):
            unexpected.append(_format_path(path))
    if unexpected:
        raise ValueError("Unexpected changes: " + ", ".join(unexpected))
    if arm is not None:
        for key, expected in ARM_LEVELS[arm].items():
            old, new = parent, child
            for part in key.split("."):
                old = old.get(part, MISSING) if isinstance(old, dict) else MISSING
                new = new.get(part, MISSING) if isinstance(new, dict) else MISSING
            if new == old or new != expected:
                raise ValueError(f"{key} must be overridden to {expected!r} for {arm}")
        if "static_registration" in allowed_overrides and child.get("static_registration") == parent["static_registration"]:
            raise ValueError("static_registration must differ from the parent")


def _value_spans(source):
    """Index the original character spans of values in already parsed JSON."""
    tokens = iter(JSON_TOKEN.finditer(source))
    spans = {}

    def read_value(token, path):
        start = token.start()
        opening = token.group()
        if opening == "{":
            token = next(tokens)
            while token.group() != "}":
                key = json.loads(token.group())
                next(tokens)  # Colon.
                read_value(next(tokens), (*path, key))
                token = next(tokens)
                if token.group() == ",":
                    token = next(tokens)
        elif opening == "[":
            token = next(tokens)
            index = 0
            while token.group() != "]":
                read_value(token, (*path, index))
                index += 1
                token = next(tokens)
                if token.group() == ",":
                    token = next(tokens)
        spans[path] = (start, token.end())

    read_value(next(tokens), ())
    return spans


def _existing_key_order(old, new):
    if isinstance(old, dict) and isinstance(new, dict):
        return {
            key: _existing_key_order(old.get(key), new[key])
            for key in dict.fromkeys([*old, *new]) if key in new
        }
    if isinstance(old, list) and isinstance(new, list):
        return [
            _existing_key_order(old[index], value) if index < len(old) else value
            for index, value in enumerate(new)
        ]
    return new


def _render_child(source, parent, child):
    spans = _value_spans(source)
    paths = set()
    extension_additions = {}
    for path, old, new in _differences(parent, child):
        if len(path) == 1 and path[0] in EXTENSION_KEYS and old is MISSING:
            extension_additions[path[0]] = new
            continue
        # A member added or removed changes the syntax of its containing value.
        paths.add(path[:-1] if old is MISSING or new is MISSING else path)
    if () in paths:
        raise ValueError("Parent JSON must contain all targeted top-level keys")

    indent_match = re.search(r'\n([ \t]+)"', source)
    indent = indent_match[1] if indent_match else None
    newline_match = re.search(r'\r\n|\n|\r', source)
    newline = newline_match[0] if newline_match else "\n"
    ensure_ascii = source.isascii() and bool(re.search(r'\\u[0-9a-fA-F]{4}', source))
    pieces = []
    end = 0
    for path in sorted(paths, key=lambda path: spans[path][0]):
        start, stop = spans[path]
        if start < end:
            continue  # An enclosing value is already being replaced.
        old, new = parent, child
        for part in path:
            old, new = old[part], new[part]
        replacement = json.dumps(
            _existing_key_order(old, new), ensure_ascii=ensure_ascii,
            indent=indent, allow_nan=False,
        )
        replacement = replacement.replace("\n", newline + (indent or "") * len(path))
        pieces.extend((source[end:start], replacement))
        end = stop
    if extension_additions:
        insertion = max(stop for path, (_, stop) in spans.items() if len(path) == 1)
        pieces.append(source[end:insertion])
        separator = "," + (newline + indent if indent else " ")
        for key, value in extension_additions.items():
            pieces.append(separator + json.dumps(key) + ": " + json.dumps(value))
        end = insertion
    pieces.append(source[end:])
    return "".join(pieces)


def write_derived(parent_path, overrides, identity, out_path, *,
                  parent_sha256=None, require_distinct_identity=False, arm=None):
    """Create the output exclusively and return the verified paths and SHA-256."""
    raw = Path(parent_path).read_bytes()
    if parent_sha256 is not None and hashlib.sha256(raw).hexdigest() != parent_sha256.lower():
        raise ValueError("Parent SHA-256 mismatch")
    encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    source = raw.decode(encoding)
    parent = json.loads(source)
    child = derive_config(parent, overrides, identity, arm=arm)
    verify_derived(parent, child, require_distinct_identity=require_distinct_identity, arm=arm)
    data = _render_child(source, parent, child).encode(encoding)

    out_path = Path(out_path)
    output = tempfile.NamedTemporaryFile(dir=out_path.parent, delete=False)
    temporary_path = Path(output.name)
    try:
        with output:
            output.write(data)
        written = temporary_path.read_bytes()
        saved = json.loads(written)
        verify_derived(parent, saved, require_distinct_identity=require_distinct_identity, arm=arm)
        if changed_paths(child, saved):
            raise ValueError("Rendered JSON does not match the derived configuration")

        # Reserve the name exclusively before replacing it with the verified file.
        with out_path.open("xb"):
            pass
        try:
            os.replace(temporary_path, out_path)
        except OSError:
            out_path.unlink()
            raise
    finally:
        temporary_path.unlink(missing_ok=True)
    return changed_paths(parent, saved), hashlib.sha256(written).hexdigest()


def _assignments(items, *, as_text=False, json_type="number"):
    values = {}
    for item in items:
        key, separator, raw = item.partition("=")
        if not key or not separator:
            raise ValueError(f"Expected KEY=VALUE: {item}")
        if as_text:
            values[key] = raw
        else:
            try:
                values[key] = json.loads(raw)
            except json.JSONDecodeError:
                raise ValueError(f"Expected a JSON {json_type}: {item}") from None
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent", required=True)
    parser.add_argument("--parent-sha256", required=True)
    parser.add_argument("--arm", choices=ARM_OVERRIDES)
    parser.add_argument("--override", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--identity", action="append", default=[], metavar="KEY=VALUE",
                        help="Required keys: " + ", ".join(DISTINCT_IDENTITY_KEYS))
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    try:
        identity = _assignments(args.identity, as_text=True)
        missing = [key for key in DISTINCT_IDENTITY_KEYS if key not in identity]
        if missing:
            raise ValueError("Missing identity keys: " + ", ".join(missing))
        paths, sha256 = write_derived(
            args.parent, _assignments(args.override, json_type="number" if args.arm is None else "value"),
            identity, args.out, parent_sha256=args.parent_sha256,
            require_distinct_identity=True, arm=args.arm,
        )
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print("changed_paths=" + json.dumps(paths, ensure_ascii=False))
    print("sha256=" + sha256)
    print("parent_sha256=" + args.parent_sha256.lower())


if __name__ == "__main__":
    main()
