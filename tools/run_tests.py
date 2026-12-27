#!/usr/bin/env python3
"""Run every test file, or those named, and show the time each took. A file that hangs is stopped and shows where it was."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

LIMIT = 300  # seconds for one file


def run(path):
    start = time.monotonic()
    p = subprocess.Popen([sys.executable, "-X", "faulthandler", str(path), "-v"], stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        code = p.wait(LIMIT)
    except subprocess.TimeoutExpired:
        print(f"== {path.name} took over {LIMIT}s; this is where it was:", flush=True)
        p.send_signal(signal.SIGABRT)  # faulthandler prints the stack
        code = "too slow"
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            pass
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    p.wait()
    return code, time.monotonic() - start


def main():
    here = Path(__file__).resolve().parent.parent / "tests"
    results = []
    for path in [Path(x) for x in sys.argv[1:]] or sorted(here.glob("test_*.py")):
        print(f"\n== {path.name}", flush=True)
        results.append((path.name, *run(path)))
    print("\nSummary")
    for name, code, took in results:
        print(f"  {'ok    ' if code == 0 else 'FAILED'}  {took:5.0f}s  {name}" + (f"  ({code})" if code else ""))
    return 1 if any(code for _, code, _ in results) else 0


if __name__ == "__main__":
    sys.exit(main())
