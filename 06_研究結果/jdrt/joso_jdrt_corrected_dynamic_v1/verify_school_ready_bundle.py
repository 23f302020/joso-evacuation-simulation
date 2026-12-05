"""Verify or copy the corrected JDRT handoff into an existing project checkout."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
from tempfile import NamedTemporaryFile
from zipfile import ZipFile


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def project_target(root, name):
    rel = PurePosixPath(name)
    require(not rel.is_absolute() and rel.as_posix() == name and all(
        p not in ('.', '..', '') and ':' not in p and '\\' not in p for p in rel.parts), f'Invalid path: {name}')
    target = root / rel
    require(target.resolve() == target and target.is_relative_to(root), f'Unsafe destination: {name}')
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--project-root', type=Path, required=True)
    parser.add_argument('--bundle-sha256', required=True)
    parser.add_argument('--copy-missing', action='store_true')
    args = parser.parse_args()
    root = args.project_root.resolve()
    git_root = subprocess.check_output(['git', 'rev-parse', '--show-toplevel'], cwd=root).decode('utf-8').strip()
    require(Path(git_root).resolve() == root, 'Use the root directory of the target checkout')
    require(digest(args.bundle) == args.bundle_sha256.lower(), 'Handoff archive SHA mismatch')
    with ZipFile(args.bundle) as archive:
        metadata = json.loads(archive.read('handoff_manifest.json'))
        expected = metadata['files']
        require(metadata['schema'] == 'corrected_ready_handoff_v1'
                and metadata['registration_id'] == 'joso_jdrt_corrected_dynamic_v1'
                and len(expected) == metadata['file_count']
                and len(archive.namelist()) == len(expected) + 1
                and set(archive.namelist()) == {'handoff_manifest.json', *expected}
                and len({n.casefold() for n in expected}) == len(expected), 'Unexpected archive contents')
        historical = metadata['required_git_blob']
        original = subprocess.check_output(
            ['git', 'cat-file', 'blob', f"{historical['commit']}:{historical['git_path']}"], cwd=root)
        require(hashlib.sha256(original).hexdigest() == historical['sha256'],
                'Historical v7 reference blob unavailable or differs')
        require(historical['git_path'] not in expected, 'Active v7 config found in archive')
        require(not any('/jdrt_realtime_choice_nopedjam_v7/' in '/' + n for n in expected),
                'Active v7 workspace found in archive')
        missing, conflicts = [], []
        for name, sha in expected.items():
            target = project_target(root, name)
            with archive.open(name) as stream:
                require(hashlib.file_digest(stream, 'sha256').hexdigest() == sha, f'Archive member SHA mismatch: {name}')
            if not target.exists():
                missing.append((name, target, sha))
            elif not target.is_file() or digest(target) != sha:
                conflicts.append(name)
        size = sum(archive.getinfo(name).file_size for name, _, _ in missing)
        free = shutil.disk_usage(root).free
        print(json.dumps({'missing': len(missing), 'existing_conflicts': conflicts, 'copy_bytes': size,
                          'free_now_bytes': free, 'projected_free_after_copy_bytes': free - size,
                          'required_READY_free_bytes': metadata['required_workspace_free_bytes']},
                         ensure_ascii=False, indent=2))
        require(not conflicts, 'Existing files differ. Use an isolated checkout or reconcile the bytes separately.')
        if not args.copy_missing:
            return
        require(free - size >= metadata['required_workspace_free_bytes'],
                'Workspace free space would remain below the READY requirement after copying')
        for name, target, sha in missing:
            target = project_target(root, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=target.parent, prefix='.jdrt-handoff-', delete=False) as pending:
                path = Path(pending.name)
                with archive.open(name) as stream:
                    shutil.copyfileobj(stream, pending)
            try:
                require(digest(path) == sha, f'Copied file SHA mismatch: {name}')
                if target.exists():
                    require(target.is_file() and digest(target) == sha, f'Destination changed while copying: {name}')
                else:
                    target.hardlink_to(path)
            finally:
                path.unlink(missing_ok=True)
        require(all(digest(project_target(root, name)) == sha for name, sha in expected.items()),
                'Final checkout SHA verification failed')
        print('COPY_AND_READBACK_PASS')


if __name__ == '__main__':
    main()

