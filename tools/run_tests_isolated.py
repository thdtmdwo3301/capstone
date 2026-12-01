"""Run each test module in a fresh process so destroyed Tk interpreters cannot
be finalized by background workers belonging to a later test module.
All discovered test files run; a native crash or missing summary is a failure.
"""
import argparse
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', type=Path)
    args = parser.parse_args()
    total = failures = 0
    logs = []
    for path in sorted((ROOT/'tests').glob('test_*.py')):
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', '-m', 'unittest', 'discover',
             '-s', 'tests', '-p', path.name, '-v'],
            cwd=ROOT, capture_output=True, text=True, encoding='utf-8',
            errors='replace', timeout=180,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        output = result.stdout + result.stderr
        match = re.search(r'Ran (\d+) tests? in ', output)
        count = int(match.group(1)) if match else 0
        passed = result.returncode == 0 and count > 0
        total += count
        failures += not passed
        print(f'{"PASS" if passed else "FAIL"} {path.name}: {count} tests', flush=True)
        logs.append(f'\n### {path.name}\n{output}')
        if not passed:
            print(output[-5000:], flush=True)
    summary = f'{total} tests; {failures} failed modules'
    print(summary, flush=True)
    if args.log:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        args.log.write_text(summary + '\n' + ''.join(logs), encoding='utf-8')
    return int(failures > 0)


if __name__ == '__main__':
    raise SystemExit(main())
