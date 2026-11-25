#!/usr/bin/env python3
"""Zero-dependency parallel unittest runner for repository tests."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
RAN_RE = re.compile(r'^Ran (\d+) tests? in ', re.MULTILINE)
SKIPPED_RE = re.compile(r'skipped=(\d+)')


def default_jobs() -> int:
    return min(16, os.cpu_count() or 4)


def discover_targets(targets: list[str], pattern: str) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for raw in targets:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = (Path.cwd() / candidate).resolve()
        else:
            candidate = candidate.resolve()
        if not candidate.exists():
            raise FileNotFoundError(f'test target not found: {raw}')
        if candidate.is_file():
            if candidate not in seen:
                seen.add(candidate)
                found.append(candidate)
            continue
        matches = sorted(
            p.resolve()
            for p in candidate.rglob(pattern)
            if p.is_file() and '__pycache__' not in p.parts and '.git' not in p.parts
        )
        for item in matches:
            if item not in seen:
                seen.add(item)
                found.append(item)
    return found


def display_name(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def run_one(path: Path, env: dict[str, str], capture: bool) -> dict[str, object]:
    started = time.monotonic()
    file_env = dict(env)
    parent_dir = str(path.parent)
    existing_pp = [p for p in file_env.get('PYTHONPATH', '').split(os.pathsep) if p]
    if parent_dir not in existing_pp:
        file_env['PYTHONPATH'] = os.pathsep.join([parent_dir, *existing_pp])
    cmd = [sys.executable, '-m', 'unittest', str(path)]
    if capture:
        proc = subprocess.run(cmd, cwd=str(ROOT), env=file_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        output = proc.stdout or ''
    else:
        proc = subprocess.run(cmd, cwd=str(ROOT), env=file_env)
        output = ''
    elapsed = time.monotonic() - started
    ran = sum(int(m.group(1)) for m in RAN_RE.finditer(output))
    skipped = sum(int(m.group(1)) for m in SKIPPED_RE.finditer(output))
    return {
        'path': path,
        'name': display_name(path),
        'returncode': proc.returncode,
        'output': output,
        'ran': ran,
        'skipped': skipped,
        'elapsed': elapsed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('targets', nargs='*', help='Test files or directories to run')
    parser.add_argument('-s', '--start-dir', default='tests', help='Directory to discover tests from (default: tests)')
    parser.add_argument('-p', '--pattern', default='test_*.py', help='Filename pattern for directory discovery')
    parser.add_argument('-j', '--jobs', type=int, default=default_jobs(), help='Parallel worker count (default: min(16, cpus))')
    parser.add_argument('--no-parallel', action='store_true', help='Run test files serially')
    args = parser.parse_args(argv)

    raw_targets = args.targets if args.targets else [args.start_dir]
    try:
        test_files = discover_targets(raw_targets, args.pattern)
    except FileNotFoundError as exc:
        print(f'run-tests: {exc}', file=sys.stderr)
        return 2

    if not test_files:
        print('run-tests: no test files matched', file=sys.stderr)
        return 1

    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    workers = 1 if args.no_parallel else max(1, args.jobs)

    if len(test_files) == 1:
        res = run_one(test_files[0], env, capture=False)
        return int(res['returncode'])

    started = time.monotonic()
    results_by_idx: dict[int, dict[str, object]] = {}
    if workers == 1:
        for idx, path in enumerate(test_files):
            results_by_idx[idx] = run_one(path, env, capture=True)
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(test_files))) as pool:
            future_map = {pool.submit(run_one, path, env, True): idx for idx, path in enumerate(test_files)}
            for fut in as_completed(future_map):
                idx = future_map[fut]
                results_by_idx[idx] = fut.result()

    total_elapsed = time.monotonic() - started
    ordered = [results_by_idx[i] for i in range(len(test_files))]
    failed = [r for r in ordered if r['returncode'] != 0]
    total_tests = sum(int(r['ran']) for r in ordered)
    total_skipped = sum(int(r['skipped']) for r in ordered)

    for res in failed:
        sys.stdout.write(f"\n=== FAIL: {res['name']} (exit {res['returncode']}, {res['elapsed']:.2f}s) ===\n")
        output = str(res['output'])
        sys.stdout.write(output)
        if output and not output.endswith('\n'):
            sys.stdout.write('\n')

    skip_note = f', skipped={total_skipped}' if total_skipped else ''
    mode = 'serial' if workers == 1 else f'jobs={min(workers, len(test_files))}'
    print(
        f'Ran {total_tests} tests across {len(ordered)} files in {total_elapsed:.2f}s '
        f'({mode}{skip_note}, failed_files={len(failed)})'
    )
    if failed:
        for res in failed:
            print(f"  FAIL {res['name']}")
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
