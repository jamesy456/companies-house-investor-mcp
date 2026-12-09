#!/usr/bin/env python3
"""Build gate. Prints exactly one line: PASS/FAIL, test counts, files touched.

Usage:
  gate.py --root DIR --base REF --allow GLOB [GLOB ...] [--protect-ref REF --protect FILE ...] [--min-passed N]

Checks:
  1. Full pytest suite in DIR (with DIR/src first on PYTHONPATH): no failures other than the
     known sandbox-only failures listed in KNOWN_ENV_FAILURES; passed >= --min-passed.
  2. Every file changed vs --base (committed, staged, unstaged or untracked) matches an --allow glob.
  3. Every --protect file is byte-identical to its content at --protect-ref (builder did not edit
     the tests written for it).
"""
import argparse
import fnmatch
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.path.join(os.path.dirname(HERE), ".venv", "bin", "python")
# These two fail only inside the build sandbox (local port binding and OCR subprocess are blocked).
KNOWN_ENV_FAILURES = {
    "tests/test_a11.py::test_a_server_dripping_headers_cannot_hold_the_fetch",
    "tests/test_scans.py::test_end_to_end_ocr_of_a_scanned_two_column_cs01",
}
ALWAYS_ALLOWED = ["BUILD-*.md", "scripts/gate.py"]


def git(root, *args):
    return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True).stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--base", required=True)
    ap.add_argument("--allow", nargs="*", default=[])
    ap.add_argument("--protect-ref")
    ap.add_argument("--protect", nargs="*", default=[])
    ap.add_argument("--min-passed", type=int, default=0)
    a = ap.parse_args()
    root = os.path.abspath(a.root)
    problems = []

    changed = set(git(root, "diff", "--name-only", a.base).split())
    changed |= set(git(root, "ls-files", "--others", "--exclude-standard").split())
    changed = sorted(f for f in changed if "__pycache__" not in f and not f.endswith(".pyc"))
    outside = [f for f in changed if not any(fnmatch.fnmatch(f, g) for g in a.allow + ALWAYS_ALLOWED)]
    if outside:
        problems.append("outside allow-list: " + ",".join(outside))

    if a.protect:
        if not a.protect_ref:
            problems.append("--protect needs --protect-ref")
        else:
            for f in a.protect:
                old = subprocess.run(["git", "-C", root, "show", f"{a.protect_ref}:{f}"], capture_output=True).stdout
                try:
                    with open(os.path.join(root, f), "rb") as fh:
                        now = fh.read()
                except OSError:
                    now = None
                if now != old:
                    problems.append(f"protected test edited: {f}")

    env = dict(os.environ, PYTHONPATH=os.path.join(root, "src"), PYTHONDONTWRITEBYTECODE="1")
    where = subprocess.run([PY, "-c", "import ch_investors;print(ch_investors.__file__)"], cwd=root, env=env,
                           capture_output=True, text=True).stdout.strip()
    if not where.startswith(os.path.join(root, "src")):
        problems.append(f"imports wrong tree: {where}")
    r = subprocess.run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rf"], cwd=root, env=env,
                       capture_output=True, text=True)
    out = r.stdout + r.stderr
    failed = set(re.findall(r"^(?:FAILED|ERROR) (\S+)", out, re.M))
    failed = {f.split(" ")[0] for f in failed}
    m = {k: int(v) for v, k in re.findall(r"(\d+) (passed|failed|skipped|errors?)", out.splitlines()[-1] if out else "")}
    passed = m.get("passed", 0)
    new_fail = sorted(failed - KNOWN_ENV_FAILURES)
    if new_fail:
        problems.append("failing: " + ",".join(new_fail[:8]) + (f" (+{len(new_fail) - 8})" if len(new_fail) > 8 else ""))
    if not out or ("passed" not in out.splitlines()[-1]):
        problems.append("pytest did not complete: " + (out.splitlines()[-1] if out else "no output"))
    if passed < a.min_passed:
        problems.append(f"passed {passed} < min {a.min_passed}")

    status = "FAIL" if problems else "PASS"
    line = (f"{status} | passed={passed} failed={len(failed)} (known-env={len(failed & KNOWN_ENV_FAILURES)}) "
            f"skipped={m.get('skipped', 0)} | files={','.join(changed) or '-'}")
    if problems:
        line += " | " + " ; ".join(problems)
    print(line)
    sys.exit(0 if status == "PASS" else 1)


if __name__ == "__main__":
    main()
