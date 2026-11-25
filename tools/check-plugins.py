#!/usr/bin/env python3
"""Validate every submitted community plugin, then run its isolated test suite."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def default_jobs() -> int:
    return min(16, os.cpu_count() or 4)


def load_packager():
    spec = importlib.util.spec_from_file_location('packager', ROOT / 'tools/package-plugin.py')
    packager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(packager)
    return packager


def _format_cmd_failure(label: str, cmd: list[str], proc: subprocess.CompletedProcess[str]) -> str:
    body = (proc.stdout or '').rstrip()
    lines = [f'Command failed ({proc.returncode}): {" ".join(cmd)}']
    if body:
        lines.append(body)
    return '\n'.join(lines)


def run_plugin_checks(plugin: Path, meta: dict, manifest: dict, packager) -> dict[str, object]:
    started = time.monotonic()
    label = manifest['id']
    outputs: list[str] = []
    with tempfile.TemporaryDirectory(prefix='neomega-check-') as staged:
        paths = [str(plugin)]
        if meta.get('libraries'):
            for rel, raw in packager.bundled_files(plugin, meta).items():
                dest = Path(staged) / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
            paths.append(staged)
        if os.environ.get('PYTHONPATH'):
            paths.append(os.environ['PYTHONPATH'])
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(paths), PYTHONDONTWRITEBYTECODE='1')

        commands: list[list[str]] = []
        if (plugin / 'tests').is_dir():
            commands.append([sys.executable, '-m', 'unittest', 'discover', '-s', str(plugin / 'tests')])
        if (plugin / 'tools/check-offline.py').is_file():
            commands.append([sys.executable, str(plugin / 'tools/check-offline.py')])

        for cmd in commands:
            proc = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if proc.returncode != 0:
                outputs.append(_format_cmd_failure(label, cmd, proc))
                return {
                    'kind': 'plugin',
                    'label': label,
                    'ok': False,
                    'output': '\n'.join(outputs),
                    'elapsed': time.monotonic() - started,
                }
            if proc.stdout:
                outputs.append(proc.stdout)

    return {
        'kind': 'plugin',
        'label': label,
        'ok': True,
        'output': '\n'.join(outputs),
        'elapsed': time.monotonic() - started,
    }


def run_library_checks(library: Path) -> dict[str, object]:
    started = time.monotonic()
    label = f'library {library.name}'
    paths = [str(ROOT / 'libraries')] + ([os.environ['PYTHONPATH']] if os.environ.get('PYTHONPATH') else [])
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(paths), PYTHONDONTWRITEBYTECODE='1')
    cmd = [sys.executable, '-m', 'unittest', 'discover', '-s', str(library / 'tests')]
    proc = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    ok = proc.returncode == 0
    output = proc.stdout or ''
    if not ok:
        output = _format_cmd_failure(label, cmd, proc)
    return {
        'kind': 'library',
        'label': label,
        'ok': ok,
        'output': output,
        'elapsed': time.monotonic() - started,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-j', '--jobs', type=int, default=default_jobs(), help='Parallel worker count (default: min(16, cpus))')
    parser.add_argument('--no-parallel', action='store_true', help='Run plugin and library checks serially')
    args = parser.parse_args(argv)

    packager = load_packager()
    seen: set[str] = set()
    tasks: list[tuple[str, tuple]] = []
    validation_failures: list[tuple[str, str]] = []

    for plugin in sorted((ROOT / 'plugins').iterdir()):
        if not plugin.is_dir():
            continue
        try:
            meta, manifest = packager.validate(plugin)
            if manifest['id'] in seen:
                raise ValueError('duplicate plugin ID: ' + manifest['id'])
            seen.add(manifest['id'])
            example = plugin / 'config.example.json'
            if example.is_file() and not isinstance(json.loads(example.read_text()), dict):
                raise ValueError('config.example.json must be a JSON object: ' + plugin.name)
        except Exception as exc:
            validation_failures.append((plugin.name, str(exc)))
            continue
        tasks.append(('plugin', (plugin, meta, manifest, packager)))

    for library in sorted((ROOT / 'libraries').iterdir()):
        if (library / 'tests').is_dir():
            tasks.append(('library', (library,)))

    if validation_failures:
        for name, err in validation_failures:
            print(f'=== VALIDATION FAILED: {name} ===\n{err}', file=sys.stderr)
        return 1

    workers = 1 if args.no_parallel else max(1, args.jobs)
    started = time.monotonic()
    results_by_idx: dict[int, dict[str, object]] = {}

    if workers == 1 or len(tasks) <= 1:
        for idx, (kind, payload) in enumerate(tasks):
            results_by_idx[idx] = run_plugin_checks(*payload) if kind == 'plugin' else run_library_checks(*payload)
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(tasks))) as pool:
            future_map = {}
            for idx, (kind, payload) in enumerate(tasks):
                fn = run_plugin_checks if kind == 'plugin' else run_library_checks
                future_map[pool.submit(fn, *payload)] = idx
            for fut in as_completed(future_map):
                idx = future_map[fut]
                results_by_idx[idx] = fut.result()

    total_elapsed = time.monotonic() - started
    ordered = [results_by_idx[i] for i in range(len(tasks))]
    failed = [r for r in ordered if not r['ok']]

    for res in ordered:
        status = 'Validated' if res['ok'] else 'FAILED'
        print(f"{status} {res['label']} ({res['elapsed']:.2f}s)")

    if failed:
        for res in failed:
            print(f"\n=== FAILED: {res['label']} ===", file=sys.stderr)
            print(res['output'], file=sys.stderr)
        print(f'\ncheck-plugins: {len(failed)}/{len(ordered)} checks failed in {total_elapsed:.2f}s', file=sys.stderr)
        return 1

    mode = 'serial' if workers == 1 else f'jobs={min(workers, len(tasks))}'
    print(f'check-plugins: {len(ordered)} checks passed in {total_elapsed:.2f}s ({mode})')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
