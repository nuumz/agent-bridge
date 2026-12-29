"""tests/run.py: a failure is told apart from a race, and nothing that did not run counts as passed."""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run  # noqa: E402

CASE = "import os, pathlib, unittest\nclass T(unittest.TestCase):\n    def test_it(self):\n        "


class Run(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve() / "tests"
        self.dir.mkdir()
        patch = mock.patch.object(run, "TESTS", self.dir)
        patch.start()
        self.addCleanup(patch.stop)

    def go(self, *argv: str, **modules: str) -> tuple[int, str]:
        for name, body in modules.items():
            (self.dir / f"test_{name}.py").write_text(body)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            return run.main(list(argv)), out.getvalue()

    def test_a_module_that_fails_twice_is_a_fail_and_shows_why(self):
        rc, out = self.go(good=CASE + "pass\n", bad=CASE + "self.assertEqual(1, 2)\n")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL  test_bad: test_it", out)
        self.assertIn("AssertionError: 1 != 2", out)
        self.assertIn("2 modules in", out)

    def test_a_module_that_passes_on_its_own_is_flaky_and_never_a_pass(self):
        seen = self.dir.parent / "seen"
        once = CASE + f"p = pathlib.Path({str(seen)!r}); first = not p.exists(); p.touch(); self.assertFalse(first)\n"
        rc, out = self.go(race=once)
        self.assertEqual(rc, 3)
        self.assertIn("FLAKY test_race: passed on its own; failed first: test_it", out)
        self.assertIn("AssertionError: True is not false", out)       # the only evidence of a race in the code

    def test_every_module_gets_an_empty_home_and_no_keychain(self):
        body = CASE + ("self.assertEqual((os.listdir(pathlib.Path.home()), os.environ['AGENT_BRIDGE_KEYCHAIN']), "
                       "([], 'off'))\n")
        self.assertEqual(self.go(home=body)[0], 0)

    def test_state_left_in_home_fails_as_it_does_in_ci(self):
        rc, out = self.go(leak=CASE + "(pathlib.Path.home() / '.agent-bridge').mkdir()\n")
        self.assertEqual(rc, 1)
        self.assertIn("left files under ~/.agent-bridge", out)

    def test_a_module_with_no_test_and_an_unknown_name_do_not_pass(self):
        self.assertEqual(self.go(empty="")[0], 1)
        self.assertEqual(self.go("nope")[0], 2)

    def test_a_hung_module_is_killed_and_fails(self):
        with mock.patch.object(run, "TIMEOUT", 1):
            rc, out = self.go(hang="import time\ntime.sleep(60)\n")
        self.assertEqual(rc, 1)
        self.assertIn("timed out after 1s", out)

    def test_a_module_that_dies_silently_does_not_hide_the_next_failure(self):
        rc, out = self.go(a_dead="import os\nos._exit(7)\n", bad=CASE + "self.fail('shown')\n")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL  test_a_dead: exit 7", out)
        self.assertIn("AssertionError: shown", out)
        self.assertIn("2 FAIL", out)

    def test_a_process_a_module_leaves_behind_neither_blocks_nor_outlives_it(self):
        pid = self.dir.parent / "pid"
        body = CASE + (f"import subprocess; p = subprocess.Popen(['sleep', '60']); "
                       f"pathlib.Path({str(pid)!r}).write_text(str(p.pid)); p.returncode = 0\n")
        with mock.patch.object(run, "TIMEOUT", 20):
            t0 = time.time()
            self.assertEqual(self.go(child=body)[0], 0)
        self.assertLess(time.time() - t0, 15, "waited for the child")
        self.assertTrue(self.gone(int(pid.read_text())))

    def test_no_module_starts_once_the_run_is_stopped(self):
        marker = self.dir.parent / "ran"
        (self.dir / "test_late.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
        self.addCleanup(run.STOP.clear)
        run.stop()
        self.assertFalse(run.run_module("test_late")[0])
        self.assertFalse(marker.exists())

    def test_ending_the_runner_ends_its_modules(self):
        pid = self.dir.parent / "pid"
        (self.dir / "test_long.py").write_text(
            f"import os, pathlib, time\npathlib.Path({str(pid)!r}).write_text(str(os.getpid()))\ntime.sleep(60)\n")
        shutil.copy(run.__file__, self.dir / "run.py")
        p = subprocess.Popen([sys.executable, str(self.dir / "run.py")], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.addCleanup(p.kill)
        deadline = time.time() + 20
        while not (pid.exists() and pid.read_text()) and time.time() < deadline:
            time.sleep(0.05)
        p.terminate()
        self.assertEqual(p.wait(timeout=20), 130)
        self.assertTrue(self.gone(int(pid.read_text())))

    def gone(self, pid: int) -> bool:
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def test_only_the_named_modules_run(self):
        rc, out = self.go("test_good.py", good=CASE + "pass\n", bad=CASE + "self.fail()\n")
        self.assertEqual(rc, 0)
        self.assertNotIn("test_bad", out)

    def test_the_serial_list_names_real_modules(self):
        self.assertEqual([n for n in run.SERIAL if not (Path(run.__file__).parent / f"{n}.py").is_file()], [])


if __name__ == "__main__":
    unittest.main()
