import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import run_suite


class TemporarySuiteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tests = self.root / "tests"
        self.tests.mkdir()
        shutil.copy(run_suite.__file__, self.tests / "run_suite.py")

    def put(self, name, text):
        path = self.tests / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def invoke_suite(self):
        return subprocess.run(
            [sys.executable, str(self.tests / "run_suite.py")], cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=25,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )

    def test_discovers_new_file_nested_package_and_load_tests_multiplicity(self):
        self.put("test_new.py", """
import unittest
class New(unittest.TestCase):
    def test_added(self): pass
""")
        self.put("nested/__init__.py", "")
        self.put("nested/test_inside.py", """
import unittest
class Inside(unittest.TestCase):
    def test_nested(self): pass
""")
        self.put("special/__init__.py", """
import unittest
from .helper import Special
def load_tests(loader, tests, pattern):
    return unittest.BaseTestSuite([Special('test_duplicate'), Special('test_duplicate')])
""")
        self.put("special/helper.py", """
import unittest
class Special(unittest.TestCase):
    def test_duplicate(self): pass
""")
        # A package's load_tests prevents discovery from descending into it.
        self.put("special/test_hidden.py", "raise RuntimeError('must not be imported')")
        result = self.invoke_suite()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Ran 4 tests:", result.stdout)
        self.assertIn("test_added", result.stdout)
        self.assertIn("test_nested", result.stdout)
        self.assertIn("START special/__init__.py", result.stdout)
        self.assertEqual(sum("test_duplicate " in line for line in result.stdout.splitlines()), 2)
        self.assertNotIn("must not be imported", result.stdout)

    def test_failure_import_error_and_skip_do_not_hide_other_files(self):
        self.put("test_failure.py", """
import unittest
class Broken(unittest.TestCase):
    def test_failure(self): self.fail('intentional failure')
    @unittest.skip('skip reason')
    def test_skipped(self): pass
""")
        self.put("test_import.py", "raise RuntimeError('intentional import error')")
        self.put("test_other.py", """
import unittest
class Other(unittest.TestCase):
    def test_still_runs(self): pass
""")
        result = self.invoke_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for text in ("intentional failure", "intentional import error", "skip reason",
                     "test_still_runs", "Ran 4 tests:", "skipped=1", "FAILED"):
            self.assertIn(text, result.stdout)

    def test_scenario_output_and_failure_types(self):
        self.put("test_scenarios.py", """
import sys, unittest
class Scenarios(unittest.TestCase):
    def test_pass(self):
        print('passing stdout')
        print('passing stderr', file=sys.stderr)
    def test_fail(self):
        print('failure stdout')
        print('failure stderr', file=sys.stderr)
        self.fail('assertion detail')
    def test_error(self):
        print('error stdout')
        print('error stderr', file=sys.stderr)
        raise ValueError('exception detail')
    def test_subtest(self):
        with self.subTest(part=1):
            print('subtest stdout')
            print('subtest stderr', file=sys.stderr)
            self.fail('subtest detail')
    def test_skip(self):
        print('skip output')
        self.skipTest('skip reason')
    @unittest.expectedFailure
    def test_expected(self):
        print('expected output')
        self.fail('expected detail')
    @unittest.expectedFailure
    def test_unexpected(self):
        print('unexpected stdout')
        print('unexpected stderr', file=sys.stderr)
""")
        result = self.invoke_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for message in ('passing stdout', 'passing stderr', 'skip output', 'expected output'):
            self.assertNotIn(message, result.stdout)
        for message in ('failure stdout', 'failure stderr', 'assertion detail',
                        'error stdout', 'error stderr', 'exception detail',
                        'subtest stdout', 'subtest stderr', 'subtest detail',
                        'unexpected stdout', 'unexpected stderr', 'unexpected success',
                        'Traceback', 'skipped=1', 'expected failures=1', 'unexpected successes=1'):
            self.assertIn(message, result.stdout)

    def test_fixture_output_and_inherited_child_output(self):
        self.put("test_fixture.py", """
import sys, unittest
def setUpModule():
    print('module stdout')
    print('module stderr', file=sys.stderr)
    raise RuntimeError('module failure')
class Case(unittest.TestCase):
    def test_case(self): pass
""")
        self.put("test_child.py", """
import subprocess, sys, unittest
class Child(unittest.TestCase):
    def test_child(self):
        subprocess.run([sys.executable, '-c', "print('child diagnostic')"], check=True)
""")
        result = self.invoke_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for message in ('setUpModule', 'module stdout', 'module stderr', 'module failure',
                        'Unmanaged scenario output', 'child diagnostic'):
            self.assertIn(message, result.stdout)

    def test_class_fixture_failure_and_teardown_output(self):
        self.put("test_fixtures.py", """
import sys, unittest
class Broken(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        print('class stdout')
        print('class stderr', file=sys.stderr)
        raise RuntimeError('class failure')
    def test_case(self): pass
class Teardown(unittest.TestCase):
    def test_case(self): pass
    @classmethod
    def tearDownClass(cls):
        print('teardown stdout')
        print('teardown stderr', file=sys.stderr)
        raise RuntimeError('teardown failure')
""")
        result = self.invoke_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for message in ('setUpClass', 'class stdout', 'class stderr', 'class failure',
                        'tearDownClass', 'teardown stdout', 'teardown stderr', 'teardown failure'):
            self.assertIn(message, result.stdout)

    def test_late_failure_output_is_retained(self):
        self.put("test_late.py", """
import sys, unittest
class Late(unittest.TestCase):
    def tearDown(self):
        print('teardown stdout')
        print('teardown stderr', file=sys.stderr)
        self.addCleanup(lambda: print('cleanup stdout'))
    def test_failure(self):
        self.fail('failure detail')
    def test_subtest(self):
        with self.subTest(part=1): self.fail('subtest detail')
        print('after subtest stdout')
        print('after subtest stderr', file=sys.stderr)
""")
        result = self.invoke_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for message in ('failure detail', 'subtest detail', 'teardown stdout',
                        'teardown stderr', 'cleanup stdout', 'after subtest stdout',
                        'after subtest stderr'):
            self.assertIn(message, result.stdout)

    def test_coordinator_discovery_output_is_labelled(self):
        self.put("test_discovery.py", """
import os, subprocess, sys, unittest
print('import stdout')
os.write(2, b'discovery fd stderr\\n')
subprocess.run([sys.executable, '-c', "print('discovery child output')"], check=True)
print('import stderr', file=sys.stderr)
def load_tests(loader, tests, pattern):
    print('load stdout')
    print('load stderr', file=sys.stderr)
    return tests
class Case(unittest.TestCase):
    def test_pass(self): pass
""")
        result = self.invoke_suite()
        self.assertEqual(result.returncode, 0, result.stdout)
        prefix = result.stdout.split('START ', 1)[0]
        self.assertIn('Coordinator discovery output', prefix)
        for message in ('import stdout', 'import stderr', 'load stdout', 'load stderr',
                        'discovery fd stderr', 'discovery child output'):
            self.assertIn(message, prefix)

    def test_progress_is_visible_before_worker_finishes(self):
        self.put("test_progress.py", """
import pathlib, time, unittest
class Progress(unittest.TestCase):
    def test_a_fast(self): pass
    def test_b_blocked(self):
        marker = pathlib.Path(__file__).parent / 'release'
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline: time.sleep(0.01)
        if not marker.exists(): self.fail('release timed out')
""")
        process = subprocess.Popen(
            [sys.executable, '-u', str(self.tests / 'run_suite.py')], cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        lines = []
        def read():
            for line in process.stdout:
                lines.append(line)
                if 'test_a_fast' in line and 'ok' in line:
                    (self.tests / 'release').touch()
        reader = threading.Thread(target=read)
        reader.start()
        try:
            process.wait(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            reader.join(timeout=5)
            process.stdout.close()
        output = ''.join(lines)
        self.assertEqual(process.returncode, 0, output)
        self.assertLess(output.index('test_a_fast'), output.index('FINISH '))

    def test_empty_discovery_fails(self):
        result = self.invoke_suite()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no tests", result.stdout)
        self.assertIn("Ran 0 tests", result.stdout)

    def test_class_and_module_fixture_skips_account_for_all_ids(self):
        self.put("test_class_skip.py", """
import unittest
class Skipped(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        print('class skip output')
        raise unittest.SkipTest('class unavailable')
    def test_one(self): pass
    def test_two(self): pass
""")
        self.put("test_module_skip.py", """
import unittest
def setUpModule():
    import sys
    print('module skip output', file=sys.stderr)
    raise unittest.SkipTest('module unavailable')
class Skipped(unittest.TestCase):
    def test_one(self): pass
""")
        self.put("test_pass.py", """
import unittest
class Passing(unittest.TestCase):
    def test_pass(self): pass
""")
        result = self.invoke_suite()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("class unavailable", result.stdout)
        self.assertIn("module unavailable", result.stdout)
        self.assertIn("Ran 1 tests: failures=0, errors=0, skipped=2", result.stdout)
        self.assertNotIn("test IDs differ", result.stdout)
        self.assertNotIn("class skip output", result.stdout)
        self.assertNotIn("module skip output", result.stdout)

    def test_test_directory_precedes_repository_root_on_import(self):
        (self.root / "test_collision.py").write_text("raise RuntimeError('wrong module')\n")
        self.put("test_collision.py", """
import unittest
class Correct(unittest.TestCase):
    def test_discovered(self): pass
""")
        result = self.invoke_suite()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("test_collision.Correct.test_discovered", result.stdout)
        self.assertIn("Ran 1 tests:", result.stdout)

    def test_crash_and_missing_result_fail_and_continue(self):
        for code in (0, 7):
            with self.subTest(exit_code=code):
                self.put("test_crash.py", f"""
import os, unittest
class Crash(unittest.TestCase):
    def test_crash(self):
        import sys
        print('last crash stdout')
        print('last crash stderr', file=sys.stderr)
        os._exit({code})
""")
                self.put("test_other.py", """
import unittest
class Other(unittest.TestCase):
    def test_still_runs(self): pass
""")
                result = self.invoke_suite()
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("missing or invalid worker result", result.stdout)
                self.assertIn("Scenario output saved before worker ended", result.stdout)
                self.assertIn("last crash stdout", result.stdout)
                self.assertIn("last crash stderr", result.stdout)
                self.assertIn("test_still_runs", result.stdout)
                self.assertIn("Overall test IDs differ", result.stdout)
                if code:
                    self.assertIn("worker exit code 7", result.stdout)

    def test_duplicate_discovered_test_not_silently_omitted(self):
        # Discovery and execution deliberately disagree, as with a broken worker.
        self.put("test_changing.py", """
import os, unittest
class Changing(unittest.TestCase):
    def test_one(self): pass
    def test_two(self): pass
def load_tests(loader, tests, pattern):
    if '--worker' in os.sys.argv:
        return unittest.TestSuite([Changing('test_one'), Changing('test_one')])
    return tests
""")
        result = self.invoke_suite()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("test IDs differ", result.stdout)
        self.assertIn("test_two", result.stdout)

    @unittest.skipUnless(run_suite.worker_limit() >= 2, "two workers unavailable")
    def test_two_files_really_overlap(self):
        for name, other in (("alpha", "beta"), ("beta", "alpha")):
            self.put(f"test_{name}.py", f"""
import pathlib, time, unittest
class Concurrent(unittest.TestCase):
    def test_overlap(self):
        here = pathlib.Path({str(self.root)!r})
        (here / '{name}').touch()
        deadline = time.monotonic() + 10
        while not (here / '{other}').exists():
            if time.monotonic() >= deadline:
                self.fail('other file did not start')
            time.sleep(0.01)
""")
        result = self.invoke_suite()
        self.assertEqual(result.returncode, 0, result.stdout)
        lines = result.stdout.splitlines()
        starts = [i for i, line in enumerate(lines) if line.startswith("START ")]
        finishes = [i for i, line in enumerate(lines) if line.startswith("FINISH ")]
        self.assertEqual(len(starts), 2, result.stdout)
        self.assertLess(max(starts), min(finishes), result.stdout)


class WorkerLimitTests(unittest.TestCase):
    def test_affinity_and_quotas_bound_workers(self):
        with mock.patch.object(run_suite.sys, "platform", "linux"), \
             mock.patch.object(run_suite.Path, "read_text", return_value=""), \
             mock.patch.object(run_suite.os, "cpu_count", return_value=12), \
             mock.patch.object(run_suite.os, "sched_getaffinity", return_value={0, 1}, create=True), \
             mock.patch.object(run_suite, "cgroup_limit", return_value=2):
            self.assertEqual(run_suite.worker_limit(), 2)
            with mock.patch.object(run_suite.os, "sched_getaffinity", return_value={0}):
                self.assertEqual(run_suite.worker_limit(), 1)
            with mock.patch.object(run_suite, "cgroup_limit", return_value=1):
                self.assertEqual(run_suite.worker_limit(), 1)
            with mock.patch.object(run_suite.os, "sched_getaffinity", side_effect=OSError):
                self.assertEqual(run_suite.worker_limit(), 1)
            with mock.patch.object(run_suite, "cgroup_limit", side_effect=ValueError):
                self.assertEqual(run_suite.worker_limit(), 1)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux cgroup paths")
    def test_v2_quota_including_ancestors_and_missing_limits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            child = root / "child"
            child.mkdir()
            mount = f"29 23 0:26 / {root} rw - cgroup2 cgroup rw"
            (root / "cpu.max").write_text("200000 100000")
            (child / "cpu.max").write_text("max 100000")
            self.assertEqual(run_suite.cgroup_limit("0::/child", mount), 2)
            (child / "cpu.max").write_text("50000 100000")
            self.assertEqual(run_suite.cgroup_limit("0::/child", mount), 1)
            (child / "cpu.max").write_text("garbage")
            with self.assertRaises(ValueError):
                run_suite.cgroup_limit("0::/child", mount)
            (child / "cpu.max").unlink()
            with self.assertRaises(OSError):
                run_suite.cgroup_limit("0::/child", mount)
            self.assertEqual(run_suite.cgroup_limit("0::/child", ""), 1)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux cgroup paths")
    def test_v1_quota_and_unlimited(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mount = f"29 23 0:26 / {root} rw - cgroup cgroup rw,cpu,cpuacct"
            (root / "cpu.cfs_period_us").write_text("100000")
            (root / "cpu.cfs_quota_us").write_text("-1")
            self.assertIsNone(run_suite.cgroup_limit("2:cpu,cpuacct:/", mount))
            (root / "cpu.cfs_quota_us").write_text("200000")
            self.assertEqual(run_suite.cgroup_limit("2:cpu,cpuacct:/", mount), 2)
            (root / "cpu.cfs_period_us").write_text("0")
            with self.assertRaises(ValueError):
                run_suite.cgroup_limit("2:cpu,cpuacct:/", mount)

    def test_invalid_worker_results_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            result = Path(temp) / "result.json"
            result.write_text('{"ids": ["one"], "tests": 1}')
            with self.assertRaises(ValueError):
                run_suite.read_result(result)


class ServerCleanupTests(unittest.TestCase):
    def test_server_threads_and_sockets_close_on_pass_and_failure(self):
        import test_fact_check
        import test_page_fetch
        import test_writer

        for cls in (test_fact_check.FactCheckTests, test_page_fetch.PageFetchTests,
                    test_writer.WriterTests):
            for fail in (False, True):
                with self.subTest(cls=cls.__name__, fail=fail):
                    case = cls("runTest")
                    case.runTest = (lambda: self.fail("deliberate failure")) if fail else lambda: None
                    result = unittest.TestResult()
                    with contextlib.redirect_stderr(io.StringIO()):
                        case.run(result)
                    self.assertEqual(len(result.failures), int(fail))
                    self.assertFalse(result.errors, result.errors)
                    self.assertEqual(case.server.socket.fileno(), -1)
                    self.assertFalse(any(
                        getattr(getattr(thread, "_target", None), "__self__", None) is case.server
                        for thread in threading.enumerate()
                    ))

    def test_standalone_grouper_server_closes_on_pass_and_failure(self):
        import test_grouper

        for fail in (False, True):
            with self.subTest(fail=fail):
                servers = []
                real_server = test_grouper.ThreadingHTTPServer

                def make_server(*args, **kwargs):
                    server = real_server(*args, **kwargs)
                    servers.append(server)
                    return server

                case = test_grouper.GroupTests("test_cli_model_redirect_does_not_forward_credentials")
                if fail:
                    case.cli = mock.Mock(side_effect=AssertionError("deliberate failure"))
                result = unittest.TestResult()
                with mock.patch.object(test_grouper, "ThreadingHTTPServer", side_effect=make_server):
                    case.run(result)
                self.assertEqual(len(result.failures), int(fail))
                self.assertFalse(result.errors, result.errors)
                self.assertEqual(len(servers), 1)
                self.assertEqual(servers[0].socket.fileno(), -1)
                self.assertFalse(any(
                    getattr(getattr(thread, "_target", None), "__self__", None) is servers[0]
                    for thread in threading.enumerate()
                ))

    def test_grouper_finally_closes_server_after_failure(self):
        import test_grouper

        servers = []
        real_server = test_grouper.ThreadingHTTPServer

        def make_server(*args, **kwargs):
            server = real_server(*args, **kwargs)
            servers.append(server)
            return server

        case = test_grouper.GroupTests("test_total_deadline_aborts_slow_headers_and_body_and_rolls_back")
        original_group = case.group
        calls = 0

        def fail_after_setup(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return original_group(*args, **kwargs)
            raise AssertionError("deliberate failure")

        case.group = fail_after_setup
        result = unittest.TestResult()
        with mock.patch.object(test_grouper, "ThreadingHTTPServer", side_effect=make_server):
            case.run(result)
        self.assertEqual(len(result.failures), 2)
        self.assertFalse(result.errors, result.errors)
        self.assertEqual(len(servers), 2)
        for server in servers:
            self.assertEqual(server.socket.fileno(), -1)
            self.assertFalse(any(
                getattr(getattr(thread, "_target", None), "__self__", None) is server
                for thread in threading.enumerate()
            ))


if __name__ == "__main__":
    unittest.main()
