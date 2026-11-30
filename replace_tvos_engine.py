#!/usr/bin/env python3
"""Convert a locally built flutter-plezy tarball to fluttertv/flutter-tvos layout.
Dry-run by default. --apply replaces the cache with a clean, staged tree.
The first replacement preserves a permanent original backup.
Python 3.12+ (or a Python with tarfile.data_filter), Xcode and zip with -y required.
Do not run concurrently with flutter-tvos commands or builds.
"""
import argparse
import datetime
import hashlib
import json
import os
import plistlib
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

VARIANTS = {
    'tvos_release_arm64': ('tvos_release',),
    'tvos_debug_sim_arm64': ('tvos_debug_sim_unopt_arm64', 'tvos_debug_sim_unopt'),
    'host_release': ('host_release',),
    'tvos_debug_arm64': ('tvos_debug_unopt', 'tvos_debug'),
    'tvos_profile_arm64': ('tvos_profile',),
    'host_debug_unopt': ('host_debug_unopt',),
}
CORE = {'tvos_release_arm64', 'host_release'}
SNAP = 'gen/flutter/lib/snapshot'
# Official Flutter 3.47.1 framework revision (prefix).
FLUTTER_REV = '6655482ec0'


def require(path):
    if not path.is_file():
        raise RuntimeError(f'Missing required file: {path}')
    if path.stat().st_size == 0:
        raise RuntimeError(f'Empty required file (0 bytes): {path}')


def sha256(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda: f.read(1024 * 1024), b''):
            h.update(b)
    return h.hexdigest()


def copy_file(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst, follow_symlinks=True)


def locate_root(explicit=None):
    if explicit is not None:
        root = explicit.expanduser().resolve()
    else:
        command = shutil.which('flutter-tvos')
        if not command:
            raise RuntimeError('flutter-tvos not found on PATH. Add its bin directory to PATH, or specify the checkout path.')
        executable = Path(command).resolve(strict=True)
        print(f'flutter-tvos on PATH: {command}')
        print(f'Resolved executable: {executable}')
        root = next((p for p in executable.parents
                     if (p / 'bin/internal/engine.version').is_file()
                     and (p / 'lib/tvos_artifacts.dart').is_file()
                     and (p / 'lib/tvos_cache.dart').is_file()), None)
        if root is None:
            raise RuntimeError('Cannot identify checkout from flutter-tvos executable (possibly a wrapper). Specify the checkout path explicitly.')
    print(f'flutter-tvos root: {root}')
    return root


def check_version(root, allow):
    pin = root / 'bin/internal/flutter.version'
    require(pin)
    v = pin.read_text().strip()
    print(f'Flutter CLI SDK pin: {v}')
    if v == '3.47.1' or v.startswith(FLUTTER_REV):
        pass
    elif not allow:
        raise RuntimeError('CLI Flutter pin does not match Flutter 3.47.1. '
                           'Use a matching CLI checkout. --allow-version-mismatch is for layout experiments only.')
    else:
        print('WARNING: version mismatch allowed; ABI compatibility is NOT established.')
    sdk = root / 'flutter'
    if (sdk / '.git').exists():
        rev = subprocess.check_output(['git', '-C', str(sdk), 'rev-parse', 'HEAD'], text=True).strip()
        print(f'Installed Flutter SDK HEAD: {rev}')
        if not rev.startswith(FLUTTER_REV):
            if not allow:
                raise RuntimeError('Installed Flutter SDK HEAD is not Flutter 3.47.1.')
            print('WARNING: installed Flutter SDK revision mismatch.')


def extract(archive, dest):
    if not hasattr(tarfile, 'data_filter'):
        raise RuntimeError('Use Python 3.12+ (tarfile.data_filter required).')
    with tarfile.open(archive, 'r:gz') as tf:
        for m in tf.getmembers():
            parts = Path(m.name).parts
            if not parts or parts[0] != 'out' or '..' in parts or m.name.startswith('/'):
                raise RuntimeError(f'Unexpected archive member: {m.name}')
        tf.extractall(dest, filter='data')


def find_sources(roots, candidates):
    for base in roots:
        for name in candidates:
            d = base / name
            if d.is_dir():
                yield d


def ensure_xcframework(dst, name):
    """Wrap the already-built tvOS framework using Xcode (no engine rebuild)."""
    xc = dst / 'Flutter.xcframework'
    if not xc.exists():
        xcodebuild = shutil.which('xcodebuild')
        if not xcodebuild:
            raise RuntimeError('xcodebuild not found; install/select full Xcode to generate Flutter.xcframework.')
        print(f'CREATE {name}/Flutter.xcframework', flush=True)
        result = subprocess.run([xcodebuild, '-create-xcframework',
                                 '-framework', str(dst / 'Flutter.framework'),
                                 '-output', str(xc)],
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if result.returncode:
            raise RuntimeError(f'xcodebuild -create-xcframework failed for {name}:\n{result.stdout}')
    require(xc / 'Info.plist')
    try:
        with (xc / 'Info.plist').open('rb') as f:
            info = plistlib.load(f)
        libraries = info['AvailableLibraries']
    except (ValueError, KeyError, plistlib.InvalidFileException) as exc:
        raise RuntimeError(f'Invalid XCFramework metadata: {xc}: {exc}') from exc
    variant = 'simulator' if name == 'tvos_debug_sim_arm64' else None
    match = next((lib for lib in libraries
                  if lib.get('SupportedPlatform') == 'tvos'
                  and lib.get('SupportedPlatformVariant') == variant
                  and 'arm64' in lib.get('SupportedArchitectures', [])), None)
    if match is None:
        raise RuntimeError(f'XCFramework has no tvOS arm64 {variant or "device"} slice: {xc}')
    binary = xc / match['LibraryIdentifier'] / match['LibraryPath'] / 'Flutter'
    require(binary)
    if sha256(binary) != sha256(dst / 'Flutter.framework/Flutter'):
        raise RuntimeError(f'XCFramework binary differs from the standalone Flutter.framework: {xc}')
    print(f'OK XCFramework {name}: {match["LibraryIdentifier"]}', flush=True)


def make_variant(src, dst, name):
    # Preserve Framework links, headers, original snapshots and SDK files.
    shutil.copytree(src, dst, symlinks=True)
    if name.startswith('host_'):
        require(dst / 'flutter_patched_sdk/platform_strong.dill')
        if name == 'host_release':
            for p in ('dart-sdk/bin/dart', 'dart-sdk/bin/dartaotruntime',
                      'dart-sdk/bin/snapshots/frontend_server_aot.dart.snapshot'):
                require(dst / p)
        return
    require(dst / 'Flutter.framework/Flutter')
    require(dst / 'Flutter.framework/Info.plist')
    if name in ('tvos_release_arm64', 'tvos_profile_arm64'):
        candidates = ('clang_arm64/gen_snapshot', 'artifacts_arm64/gen_snapshot_arm64',
                      'universal/gen_snapshot_arm64', 'artifacts_x64/gen_snapshot_arm64',
                      'gen_snapshot_arm64')
        found = next((dst / p for p in candidates if (dst / p).is_file()), None)
        if found is None:
            raise RuntimeError(f'No tvOS-target gen_snapshot in {src} (never use host gen_snapshot).')
        target = dst / 'clang_arm64/gen_snapshot'
        if found != target:
            copy_file(found, target)
        require(target)
        target.chmod(target.stat().st_mode | 0o111)
    if 'debug' in name:
        for original, alias in (('vm_isolate_snapshot.bin', 'vm_snapshot_data'),
                                ('isolate_snapshot.bin', 'isolate_snapshot_data')):
            original_path = dst / SNAP / original
            require(original_path)
            copy_file(original_path, dst / alias)
    # fluttertv 1.8.0 requires an XCFramework for SPM even without SPM plugins.
    ensure_xcframework(dst, name)


def install(root, stage, zips, pin, manifest):
    archive_dir = root.parent / 'artifacts'
    cache_dir = root / 'engine_artifacts'
    pin_file = root / 'bin/internal/engine.version'
    backup = root / 'engine-backup-original'
    if any(p.is_symlink() for p in (cache_dir, archive_dir, pin_file, backup)):
        raise RuntimeError('Refusing to replace symlinked cache, archive directory, version pin or backup.')
    if cache_dir.exists() and not cache_dir.is_dir():
        raise RuntimeError(f'Engine cache is not a directory: {cache_dir}')
    if archive_dir.exists() and not archive_dir.is_dir():
        raise RuntimeError(f'Local archive path is not a directory: {archive_dir}')
    # A persistent backup is committed before any replacement on the first run.
    # Subsequent runs use a temporary rollback tree, never overwrite the original.
    first = not backup.exists()
    if not first and not (backup / 'backup.json').is_file():
        raise RuntimeError(f'Existing backup is not recognized: {backup}. Inspect it manually.')
    archive_dir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.ss-engine-rollback-', dir=root) as temp:
        rollback = Path(temp)
        saved = rollback / 'old'
        saved.mkdir()
        (saved / 'local-zips').mkdir()
        entries = [(cache_dir, Path('engine_artifacts')),
                   (pin_file, Path('engine.version'))]
        entries += [(archive_dir / (name + '.zip'), Path('local-zips') / (name + '.zip'))
                    for name in VARIANTS]
        present = []
        for original, rel in entries:
            if original.exists() or original.is_symlink():
                present.append(str(rel))
        if first:
            # Copy and publish a complete backup before removing any old file.
            candidate = rollback / 'original-backup'
            candidate.mkdir()
            (candidate / 'local-zips').mkdir()
            for original, rel in entries:
                if not (original.exists() or original.is_symlink()):
                    continue
                dest = candidate / rel
                if original.is_dir() and not original.is_symlink():
                    shutil.copytree(original, dest, symlinks=True)
                else:
                    shutil.copy2(original, dest, follow_symlinks=False)
            (candidate / 'backup.json').write_text(json.dumps({
                'created': datetime.datetime.now().isoformat(),
                'root': str(root), 'present': present,
                'original_engine_pin': pin_file.read_text().strip(),
            }, indent=2) + '\n')
            candidate.rename(backup)
            print(f'Original backup created: {backup}', flush=True)
        else:
            print(f'Original backup preserved: {backup}', flush=True)
        moved = []
        created = []
        try:
            # Clear the old tree by moving it out as a whole, then install the
            # complete staged tree. No overlay; no stale or proprietary files.
            for original, rel in entries:
                if original.exists() or original.is_symlink():
                    dest = saved / rel
                    original.rename(dest)
                    moved.append((original, dest))
            stage.rename(cache_dir)
            created.append(cache_dir)
            for z in zips.iterdir():
                target = archive_dir / z.name
                z.rename(target)
                created.append(target)
            created.append(pin_file)
            pin_file.write_text(pin + '\n')
        except BaseException:
            for path in reversed(created):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            for original, dest in reversed(moved):
                dest.rename(original)
            raise
    print(f'Installed clean cache: {cache_dir}')
    print(f'Local precache archives: {archive_dir}')
    print(f'Engine pin: {pin}')
    print('Old cache stamp is intentionally not forged. Run flutter-tvos precache --force if needed.')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('tarball', type=Path)
    p.add_argument('flutter_tvos_root', nargs='?', type=Path, help='optional checkout override (default: locate flutter-tvos on PATH)')
    p.add_argument('--build-root', type=Path, help='optional same-build flutter-plezy/out/3.47.1 for missing variants')
    p.add_argument('--apply', action='store_true', help='actually replace cache + local archives + pin (backs up old files)')
    p.add_argument('--release-only', action='store_true', help='install only device Release and host_release; ignore Debug/Profile')
    p.add_argument('--require-all', action='store_true', help='fail unless all six variants validate')
    p.add_argument('--allow-version-mismatch', action='store_true', help='layout experiment only; does not make ABI compatible')
    args = p.parse_args()
    if args.release_only and args.require_all:
        p.error('--release-only and --require-all cannot be combined')
    root = locate_root(args.flutter_tvos_root)
    archive = args.tarball.expanduser().resolve()
    require(archive)
    require(root / 'lib/tvos_artifacts.dart')
    require(root / 'lib/tvos_cache.dart')
    require(root / 'bin/internal/engine.version')
    # This installer relies on the local ZIP override and canonical directories.
    cache_source = (root / 'lib/tvos_cache.dart').read_text()
    artifact_source = (root / 'lib/tvos_artifacts.dart').read_text()
    if not all(n + '.zip' in cache_source and n in artifact_source for n in VARIANTS):
        raise RuntimeError('Unrecognized CLI artifact layout. Inspect your checkout before installing.')
    if not all(s in cache_source for s in ('_localArtifactArchiveDirectory', 'artifacts', 'localZips')):
        raise RuntimeError('CLI local archive override not recognized.')
    check_version(root, args.allow_version_mismatch)
    digest = sha256(archive)
    print(f'Archive SHA-256: {digest}')
    # Hash names a local build; no official engine tag is reused.
    pin = f'engine-screenspot-3.47.1-xcf1-{digest[:16]}'
    if args.build_root:
        build_root = args.build_root.expanduser().resolve()
        if not build_root.is_dir():
            raise RuntimeError(f'Invalid --build-root: {build_root}')
    with tempfile.TemporaryDirectory(prefix='.ss-engine-stage-', dir=root) as tmp:
        tmp = Path(tmp)
        extract(archive, tmp / 'extract')
        roots = [tmp / 'extract/out']
        if args.build_root:
            roots.append(build_root)
        stage = tmp / 'engine_artifacts'
        stage.mkdir()
        included, missing, failures = [], [], {}
        for name, candidates in VARIANTS.items():
            if args.release_only and name not in CORE:
                missing.append(name)
                print(f'SKIP {name} (--release-only)')
                continue
            dest = stage / name
            errors = []
            for src in find_sources(roots, candidates):
                try:
                    make_variant(src, dest, name)
                except (RuntimeError, OSError) as exc:
                    errors.append(str(exc))
                    print(f'INVALID {src.name} -> {name}: {exc}')
                    if dest.exists():
                        shutil.rmtree(dest)
                    continue
                included.append(name)
                print(f'OK {src.name} -> {name}')
                break
            if name not in included:
                missing.append(name)
                if errors:
                    failures[name] = errors
                    print(f'SKIP {name}: incomplete or invalid artifacts')
                else:
                    print(f'MISSING {name}')
        required = set(VARIANTS) if args.require_all else CORE
        if required.difference(included):
            raise RuntimeError(f'Missing/invalid required variants: {sorted(required.difference(included))}; cache unchanged.')
        if 'tvos_debug_sim_arm64' in missing or 'host_debug_unopt' in missing:
            print('WARNING: Simulator Debug is not ready (requires valid simulator artifacts and non-product Host SDK).')
        if 'tvos_profile_arm64' in missing or 'host_debug_unopt' in missing:
            print('WARNING: Profile is not ready.')
        if 'tvos_debug_arm64' in missing or 'host_debug_unopt' in missing:
            print('WARNING: Device Debug is not ready.')
        if missing:
            print('WARNING: absent modes are NOT populated from old/proprietary engine or Release aliases.')
        print('Device Release: required artifact layout validated; actual build and runtime not yet verified.')
        manifest = {'archive': str(archive), 'sha256': digest, 'engine_pin': pin,
                    'included': included, 'missing': missing, 'validation_failures': failures,
                    'build_root': str(args.build_root) if args.build_root else None,
                    'version_mismatch_allowed': args.allow_version_mismatch}
        if not args.apply:
            print(f'Original backup: {root / "engine-backup-original"}')
            print('Dry-run complete; cache, local archives, and engine.version unchanged. Add --apply to install.')
            return
        # zip -y preserves symlinks; top level is the canonical variant name.
        zips = tmp / 'zips'
        zips.mkdir()
        for name in included:
            z = zips / (name + '.zip')
            subprocess.run(['zip', '-q', '-r', '-y', str(z), name], cwd=stage, check=True)
            subprocess.run(['unzip', '-tq', str(z)], stdout=subprocess.DEVNULL, check=True)
        install(root, stage, zips, pin, manifest)

if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, tarfile.TarError, subprocess.CalledProcessError) as e:
        print(f'ERROR: {e}', file=sys.stderr)
        sys.exit(1)
