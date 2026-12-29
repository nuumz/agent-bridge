#!/usr/bin/env python3
"""Run the test modules in parallel and say which failures are the code's.

    python3 tests/run.py                      every tests/test_*.py
    python3 tests/run.py plan_team test_judge only these modules
    python3 tests/run.py -j 4                 at most 4 modules at once

One process and one empty HOME per module. A module that fails is run once more on its own: failing again is FAIL,
passing is FLAKY: a race, in the test or in the code it covers — its first output is printed, read it before you call
it the test's. Exit 0 = all passed, 1 = a FAIL, 2 = no such module, 3 = only FLAKY — never a pass.
"""
from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

TESTS = Path(__file__).resolve().parent
TIMEOUT = 600       # seconds per module; the longest took 109 on a CI runner (2026-12-27)
# The tightest wall-clock limits: run one at a time, after the pool is empty. test_a2a has limits of 3-6 s too, but it
# is the longest module, so it stays in the pool
SERIAL = ("test_a2a_harness_and_egress", "test_board_protocol", "test_judge", "test_openbot_architecture",
          "test_steering")
LIVE: set[int] = set()      # process groups of the modules running now
LOCK, STOP = threading.Lock(), threading.Event()     # no module starts once STOP is set; the lock closes the gap


def stop() -> None:
    with LOCK:
        STOP.set()
        for pgid in LIVE:
            kill_group(pgid)


def kill_group(pgid: int) -> None:
    """End a module and what it started, except a process it put in a group of its own (as the bridge does a peer)."""
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:                     # nothing left in it, or a member this user may not signal
        pass


def run_module(name: str) -> tuple[bool, str, float]:
    """(passed, output, seconds) of one module in its own process group and HOME."""
    t0 = time.time()
    # a file, not a pipe: a process the module leaves behind would hold the pipe open after the module ended
    with (tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home,
          tempfile.TemporaryFile("w+", errors="replace") as log):
        env = {**os.environ, "HOME": home, "AGENT_BRIDGE_KEYCHAIN": "off"}
        argv = [sys.executable, "-m", "unittest", "discover", "-s", str(TESTS), "-p", f"{name}.py"]
        with LOCK:
            if STOP.is_set():
                return False, "stopped before it started", 0.0
            p = subprocess.Popen(argv, cwd=TESTS.parent, env=env, stdout=log, stderr=subprocess.STDOUT,
                                 start_new_session=True)
            LIVE.add(p.pid)
        try:
            ended = f"exit {p.wait(timeout=TIMEOUT)}"
        except subprocess.TimeoutExpired:
            ended = f"timed out after {TIMEOUT}s"
        finally:
            with LOCK:
                kill_group(p.pid)
                LIVE.discard(p.pid)
        p.wait()
        log.seek(0)
        out, ok = log.read(), ended == "exit 0"
        if not ok:
            out += f"\n{ended}"
        if ok and not re.search(r"^Ran [1-9]", out, re.M):      # before 3.12 unittest exits 0 on an empty module
            ok, out = False, out + "\nno test ran"
        if ok and (Path(home) / ".agent-bridge").exists():      # CI fails the suite for this too
            ok, out = False, out + "\nleft files under ~/.agent-bridge: patch the state path it writes"
    return ok, out, time.time() - t0


def failed_tests(out: str) -> str:
    names = re.findall(r"^(?:FAIL|ERROR): (\S+)", out, re.M)
    return ", ".join(dict.fromkeys(names)) or out.strip().splitlines()[-1]


def why(out: str) -> str:
    return out[max(0, out.find("=" * 70)):].rstrip()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("modules", nargs="*", help="module names, with or without test_ and .py")
    ap.add_argument("-j", "--jobs", type=int, default=max(2, (os.cpu_count() or 2) // 2))
    o = ap.parse_args(argv)
    known = sorted(p.stem for p in TESTS.glob("test_*.py"))
    asked = ["test_" + Path(m).stem.removeprefix("test_") for m in o.modules]
    if missing := [m for m in asked if m not in known]:
        print(f"no such module in {TESTS}: {', '.join(missing)}", file=sys.stderr)
        return 2
    names = list(dict.fromkeys(asked)) or known
    t0, first = time.time(), {}

    def report(name: str, result: tuple[bool, str, float]) -> None:
        first[name] = result
        print(f"{'ok   ' if result[0] else 'retry'} {name} {result[2]:.0f}s", flush=True)

    with ThreadPoolExecutor(max(1, o.jobs)) as pool:
        try:
            futures = {pool.submit(run_module, n): n for n in names if n not in SERIAL}
            for f in as_completed(futures):
                report(futures[f], f.result())
        except KeyboardInterrupt:
            stop()                      # before the pool waits: what is queued then returns at once
            raise
    for n in names:
        if n in SERIAL:
            report(n, run_module(n))

    failed, flaky = [], []
    for n in names:
        if first[n][0]:
            continue
        ok, out, _ = run_module(n)
        if ok:
            flaky.append(n)
            print(f"FLAKY {n}: passed on its own; failed first: {failed_tests(first[n][1])}\n{why(first[n][1])}")
        else:
            failed.append(n)
            print(f"FAIL  {n}: {failed_tests(out)}\n{why(out)}")
    print(f"{len(names)} modules in {time.time() - t0:.0f}s: {len(names) - len(failed) - len(flaky)} ok, "
          f"{len(failed)} FAIL, {len(flaky)} FLAKY")
    return 1 if failed else 3 if flaky else 0


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP):        # an agent's time limit or a closed terminal ends the modules too
        signal.signal(sig, signal.default_int_handler)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
