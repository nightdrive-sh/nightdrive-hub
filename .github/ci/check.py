#!/usr/bin/env python3
"""CI's checks, run the same way by hand: .github/ci/check.py [--secrets] [--python python3.9 ...].

- The unit tests: each tests/*_test.py on its own as `PY -I -m unittest discover -s tests -p FILE`, with a throwaway
  HOME and XDG_RUNTIME_DIR and nothing of the desktop's or a Claude session's environment, so a test that passes only
  on a developer's machine fails here as it would in CI. Every --python given runs them all (CI: the newest Python
  and 3.9, the oldest the README promises).
- install-server.sh and install/: bash -n and shellcheck, with no baseline: it is clean and stays so.
- --secrets: gitleaks over every commit of the history (CI checks out all of it).

Exits 1 when any check fails; each failure's output is printed.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TIMEOUT = 300  # seconds per test file; the slowest (limits_test.py) takes well under a minute
SCRIPTS = ["install-server.sh", "install/podcasts.sh"]
# Kept from the caller's environment; everything else (the desktop's, a Claude session's, PYTHON*) is left out.
KEEP_ENV = ("PATH", "TZ", "LANG", "LC_ALL", "TMPDIR")


def run(cmd, **kw):
    """(ok, output) of cmd run in the repo."""
    try:
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, stdin=subprocess.DEVNULL, **kw)
    except FileNotFoundError:
        return False, f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return False, f"timed out after {kw.get('timeout')} s"
    return r.returncode == 0, r.stdout + r.stderr


def tests(python):
    """Number of test files that failed under python."""
    files = sorted(f for f in os.listdir(os.path.join(ROOT, "tests")) if f.endswith("_test.py"))
    failed = 0
    for f in files:
        with tempfile.TemporaryDirectory(prefix="hub-ci-") as home:
            env = {k: v for k, v in os.environ.items() if k in KEEP_ENV}
            env.update(HOME=home, XDG_RUNTIME_DIR=home)
            env.setdefault("TZ", "UTC")
            env.setdefault("LANG", "C.UTF-8")
            # discover puts tests/ on sys.path (-I doesn't add the script's folder), so `import helpers` works
            ok, out = run([python, "-I", "-m", "unittest", "discover", "-s", "tests", "-p", f],
                          env=env, timeout=TIMEOUT)
        ran = [line for line in out.splitlines() if line.startswith("Ran ")] or ["?"]
        print(f"test ({python}): {f}: {'ok' if ok else 'FAILED'} ({ran[-1]})")
        if not ok:
            print(out)
            failed += 1
    return failed


def scripts():
    """Number of scripts that fail bash -n or shellcheck."""
    failed = 0
    for s in SCRIPTS:
        for cmd in (["bash", "-n", s], ["shellcheck", "-x", s]):
            ok, out = run(cmd)
            print(f"{cmd[0]}: {s}: {'ok' if ok else 'FAILED'}")
            if not ok:
                print(out)
                failed += 1
    return failed


def secrets():
    """1 when gitleaks finds a secret anywhere in the history (or can't run), 0 otherwise."""
    ok, out = run(["gitleaks", "git", "--no-banner", "--redact", "--exit-code", "1", "."])
    print(f"gitleaks: {'ok' if ok else 'FAILED'}")
    if not ok:
        print(out)
    return 0 if ok else 1


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--secrets", action="store_true", help="scan the whole history with gitleaks too")
    p.add_argument("--python", action="append", help="a Python to run the tests with (repeatable; default python3)")
    a = p.parse_args()
    failed = 0
    for py in a.python or ["python3"]:
        if not shutil.which(py):
            print(f"test: {py}: not found")
            failed += 1
            continue
        failed += tests(py)
    failed += scripts()
    if a.secrets:
        failed += secrets()
    print("all checks passed" if not failed else f"{failed} check(s) failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
