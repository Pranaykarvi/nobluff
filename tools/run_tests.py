#!/usr/bin/env python3
"""Run every test file, or those named. Prints one line for each file, then only what failed.
A file that hangs is stopped and shows where it was."""
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LIMIT = 600  # seconds for one file


def run(path):
    """(problem or "", output, seconds)"""
    start, problem = time.monotonic(), ""
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen([sys.executable, "-X", "faulthandler", str(path), "-v"], stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            if p.wait(LIMIT):
                problem = f"exit code {p.returncode}"
        except subprocess.TimeoutExpired:
            problem = f"stopped after {LIMIT}s"
            p.send_signal(signal.SIGABRT)  # faulthandler prints the stack
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                pass
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()
        out.seek(0)
        return problem, out.read().decode("utf-8", "replace"), time.monotonic() - start


def failures(output):
    """The report of each failed test, or the end of the output when there is none."""
    parts = [x for x in re.split(r"(?m)^={70}\n", output) if re.match(r"(FAIL|ERROR): ", x)]
    parts = [re.split(r"(?m)^-{70}\nRan \d+ test", x)[0].strip() for x in parts]
    return parts or [output[-4000:].strip()]


def main():
    here = Path(__file__).resolve().parent.parent / "tests"
    bad = []
    for path in [Path(x) for x in sys.argv[1:]] or sorted(here.glob("test_*.py")):
        problem, output, took = run(path)
        print(f"{'FAILED' if problem else 'ok    '} {took:4.0f}s  {path.name}" + (f"  ({problem})" if problem else ""), flush=True)
        if problem:
            bad += [(path.name, x) for x in failures(output)]
    for name, text in bad:
        print(f"\n{'=' * 70}\n{name}\n{text}")
        if os.environ.get("GITHUB_ACTIONS"):  # shows on the summary page of the run
            print(f"::error title={name}::" + text[-3000:].replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A"))
    print(f"\n{len(bad)} failed" if bad else "\nall passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
