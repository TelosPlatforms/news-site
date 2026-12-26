"""Run unittest discovery in parallel, one discovered file/package per worker."""

import concurrent.futures
import contextlib
from collections import Counter
import json
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import traceback
import unittest


TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TEST_DIR))
PRIORITY = {"test_writer": 0, "test_fact_check": 1, "test_grouper": 2}


def quota_count(quota, period):
    """Whole workers that fit a quota; even a fractional CPU needs one."""
    quota, period = int(quota), int(period)
    if period <= 0 or quota == 0 or quota < -1:
        raise ValueError("invalid CPU quota")
    return None if quota == -1 else max(1, quota // period)


def cgroup_limit(cgroup_text, mount_text):
    """Read all applicable Linux cgroup CPU limits, including ancestors."""
    groups = {}
    for line in cgroup_text.splitlines():
        _, controllers, path = line.split(":", 2)
        for controller in controllers.split(","):
            groups[controller] = path
    controller = "" if "" in groups else "cpu"
    if controller not in groups:
        return 1
    for line in mount_text.splitlines():
        before, after = line.split(" - ", 1)
        fields, tail = before.split(), after.split()
        if (controller == "" and tail[0] == "cgroup2") or (
            controller == "cpu" and tail[0] == "cgroup"
            and "cpu" in tail[2].split(",")
        ):
            # mountinfo escapes whitespace and backslash in paths.
            def unescape(value):
                import re
                return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)

            mount_root, mount = Path(unescape(fields[3])), Path(unescape(fields[4]))
            group = Path(groups[controller])
            try:
                relative = group.relative_to(mount_root)
            except ValueError:
                continue
            current = mount / relative
            limits = []
            while True:
                if controller == "":
                    quota, period = (current / "cpu.max").read_text().split()
                    limit = None if quota == "max" and int(period) > 0 else quota_count(quota, period)
                else:
                    quota = (current / "cpu.cfs_quota_us").read_text().strip()
                    period = (current / "cpu.cfs_period_us").read_text().strip()
                    limit = quota_count(quota, period)
                if limit is not None:
                    limits.append(limit)
                if current == mount:
                    break
                current = current.parent
            return min(limits) if limits else None
    return 1


def worker_limit():
    limits = [2, os.cpu_count() or 1]
    if hasattr(os, "sched_getaffinity"):
        try:
            limits.append(len(os.sched_getaffinity(0)) or 1)
        except OSError:
            limits.append(1)
    if sys.platform.startswith("linux"):
        try:
            quota = cgroup_limit(Path("/proc/self/cgroup").read_text(),
                                 Path("/proc/self/mountinfo").read_text())
            if quota is not None:
                limits.append(quota)
        except (OSError, ValueError, IndexError):
            limits.append(1)
    return max(1, min(limits))


def iter_tests(suite):
    for test in suite:
        if isinstance(test, unittest.BaseTestSuite):
            yield from iter_tests(test)
        else:
            yield test


def test_ids(suite):
    return (test.id() for test in iter_tests(suite))


class DiscoveryLoader(unittest.TestLoader):
    def __init__(self):
        super().__init__()
        self.sources = {}

    def _find_test_path(self, full_path, pattern):
        suite, recurse = super()._find_test_path(full_path, pattern)
        if suite is not None:
            path = Path(full_path)
            if path.is_dir():
                path /= "__init__.py"
            try:
                path = path.relative_to(TEST_DIR)
            except ValueError:
                pass
            self.sources[id(suite)] = str(path)
        return suite, recurse


def discover():
    loader = DiscoveryLoader()
    suite = loader.discover(str(TEST_DIR), pattern="test*.py", top_level_dir=str(TEST_DIR))
    return [(part, loader.sources[id(part)]) for part in suite], loader.errors


class JournalBuffer(io.StringIO):
    """Keep unittest's per-scope buffer, and flush a crash journal on every write."""

    def __init__(self, journal, stream):
        super().__init__()
        self.journal = journal
        self.stream = stream

    def write(self, text):
        if text:
            self.journal.write(f"[{self.stream}] {text}")
            self.journal.flush()
        return super().write(text)


class RecordingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ids = []

    def _setupStdout(self):
        self.failed_scope = []
        super()._setupStdout()

    def _exc_info_to_string(self, err, test):
        # Attach the complete scope at restore time, after teardown and cleanup.
        buffering = self.buffer
        self.buffer = False
        try:
            return super()._exc_info_to_string(err, test)
        finally:
            self.buffer = buffering

    def addFailure(self, test, err):
        self.failed_scope.append(str(test))
        super().addFailure(test, err)

    def addError(self, test, err):
        self.failed_scope.append(str(test))
        super().addError(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.failed_scope.append(str(subtest))
        super().addSubTest(test, subtest, err)

    def addUnexpectedSuccess(self, test):
        self.failed_scope.append(str(test))
        super().addUnexpectedSuccess(test)

    def _restoreStdout(self):
        if self.buffer and self.failed_scope:
            for name, buffer in (("stdout", self._stdout_buffer), ("stderr", self._stderr_buffer)):
                if buffer and buffer.getvalue():
                    self.stream.writeln(f"Captured {name} for {', '.join(self.failed_scope)}:\n{buffer.getvalue()}")
            self.stream.flush()
        self._mirrorOutput = False
        super()._restoreStdout()

    def startTest(self, test):
        self.ids.append(test.id())
        super().startTest(test)


def run_worker(index, result_path):
    # Preserve a private report stream while file descriptors 1 and 2 capture
    # native writes and child processes that inherit them.
    report = os.fdopen(os.dup(2), "w", buffering=1, encoding="utf-8", errors="replace")
    raw_path = result_path + ".unmanaged"
    raw = open(raw_path, "w", encoding="utf-8", buffering=1)
    os.dup2(raw.fileno(), 1)
    os.dup2(raw.fileno(), 2)
    journal = open(result_path + ".journal", "w", encoding="utf-8", buffering=1)
    suites, _ = discover()
    suite = suites[index][0]
    tests = [(test.id(), test.__class__.__module__, unittest.util.strclass(test.__class__))
             for test in iter_tests(suite)]
    class WorkerResult(RecordingResult):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._stdout_buffer = JournalBuffer(journal, "stdout")
            self._stderr_buffer = JournalBuffer(journal, "stderr")

    result = unittest.TextTestRunner(stream=report, verbosity=2, buffer=True,
                                     resultclass=WorkerResult).run(suite)
    # unittest reports one skip for a skipped class/module fixture, without
    # starting its individual tests. Account for those IDs without counting
    # them as tests actually run.
    scopes = {test.id() for test, _ in result.skipped
              if isinstance(test, unittest.suite._ErrorHolder)}
    missing = Counter(test_id for test_id, _, _ in tests) - Counter(result.ids)
    fixture_skipped_ids = []
    for test_id, module, cls in tests:
        if missing[test_id] and (f"setUpClass ({cls})" in scopes
                                 or f"setUpModule ({module})" in scopes):
            fixture_skipped_ids.append(test_id)
            missing[test_id] -= 1
    data = {
        "ids": result.ids,
        "fixture_skipped_ids": fixture_skipped_ids,
        "tests": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "expected_failures": len(result.expectedFailures),
        "unexpected_successes": len(result.unexpectedSuccesses),
        "successful": result.wasSuccessful(),
    }
    Path(result_path).write_text(json.dumps(data))
    return 0 if result.wasSuccessful() else 1


def read_result(path):
    data = json.loads(Path(path).read_text())
    counts = ("tests", "failures", "errors", "skipped", "expected_failures", "unexpected_successes")
    if (not isinstance(data, dict) or not isinstance(data.get("ids"), list)
            or not all(isinstance(item, str) for item in data["ids"])
            or not isinstance(data.get("fixture_skipped_ids"), list)
            or not all(isinstance(item, str) for item in data["fixture_skipped_ids"])
            or any(type(data.get(key)) is not int or data[key] < 0 for key in counts)
            or type(data.get("successful")) is not bool
            or data["tests"] != len(data["ids"])):
        raise ValueError("invalid worker result")
    return data


@contextlib.contextmanager
def capture_discovery(output):
    """Capture Python and inherited descriptor output during coordinator discovery."""
    sys.stdout.flush()
    sys.stderr.flush()
    saved = [os.dup(1), os.dup(2)]
    try:
        os.dup2(output.fileno(), 1)
        os.dup2(output.fileno(), 2)
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            yield
    finally:
        output.flush()
        for fd, original in zip((1, 2), saved):
            os.dup2(original, fd)
            os.close(original)


def main():
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as discovery_output:
        try:
            with capture_discovery(discovery_output):
                suites, discovery_errors = discover()
                jobs = [(index, name, list(test_ids(suite))) for index, (suite, name) in enumerate(suites)]
        except Exception:
            traceback.print_exc()
            print("Discovery failed.", flush=True)
            return 1
        finally:
            discovery_output.seek(0)
            captured = discovery_output.read()
            if captured:
                print("Coordinator discovery output (scenario diagnostics):\n" + captured, flush=True)
    failed = bool(discovery_errors)
    if discovery_errors:
        print("Discovery errors:\n" + "\n".join(discovery_errors), flush=True)
    jobs = [(index, name, ids) for index, name, ids in jobs if ids]
    if not jobs:
        print("Discovery found no tests.\nRan 0 tests.\nFAILED", flush=True)
        return 1

    jobs.sort(key=lambda job: (PRIORITY.get(Path(job[1]).stem, 3), job[0]))
    lock = threading.Lock()
    totals = Counter()
    expected, observed = Counter(), Counter()
    with tempfile.TemporaryDirectory(prefix="news-suite-") as temp:
        def run_job(job):
            index, name, ids = job
            path = Path(temp) / f"{index}.json"
            with lock:
                print(f"START {name} (discovery unit {index})", flush=True)
            try:
                process = subprocess.Popen(
                    [sys.executable, str(Path(__file__).resolve()), "--worker", str(index), str(path)],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                )
                with process.stdout:
                    for line in process.stdout:
                        with lock:
                            print(f"[{name}] {line}", end="", flush=True)
                process.wait()
                output = ""
                try:
                    result = read_result(path)
                    problem = ""
                except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                    result = None
                    problem = f"missing or invalid worker result: {exc}"
                raw_path = Path(str(path) + ".unmanaged")
                journal_path = Path(str(path) + ".journal")
                if raw_path.exists():
                    raw_output = raw_path.read_text(errors="replace")
                    if raw_output:
                        output += "\nUnmanaged scenario output (including inherited child output):\n" + raw_output + "\n"
                if result is None and journal_path.exists():
                    journal_output = journal_path.read_text(errors="replace")
                    if journal_output:
                        output += "\nScenario output saved before worker ended:\n" + journal_output + "\n"
                if process.returncode != 0:
                    problem += f" worker exit code {process.returncode}"
                if result is not None:
                    accounted = Counter(result["ids"] + result["fixture_skipped_ids"])
                    if Counter(ids) != accounted:
                        problem += (f" test IDs differ; missing={dict(Counter(ids) - accounted)}"
                                    f" extra={dict(accounted - Counter(ids))}")
                if result is not None and not result["successful"]:
                    problem += " tests failed"
            except Exception:
                result, output = None, traceback.format_exc()
                problem = "worker could not be started"
            with lock:
                print(f"FINISH {name} (discovery unit {index})" + (f": {problem.strip()}" if problem else ": OK"))
                if output:
                    print(output, end="" if output.endswith("\n") else "\n")
                sys.stdout.flush()
            return ids, result, bool(problem)

        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_limit()) as executor:
            for ids, result, problem in executor.map(run_job, jobs):
                expected.update(ids)
                failed |= problem
                if result is not None:
                    observed.update(result["ids"] + result["fixture_skipped_ids"])
                    for key in ("tests", "failures", "errors", "skipped",
                                "expected_failures", "unexpected_successes"):
                        totals[key] += result[key]
    if expected != observed:
        print(f"Overall test IDs differ; missing={dict(expected - observed)} extra={dict(observed - expected)}")
        failed = True
    print(f"Ran {totals['tests']} tests: failures={totals['failures']}, errors={totals['errors']}, "
          f"skipped={totals['skipped']}, expected failures={totals['expected_failures']}, "
          f"unexpected successes={totals['unexpected_successes']}.")
    print("FAILED" if failed else "OK", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        sys.exit(run_worker(int(sys.argv[2]), sys.argv[3]))
    if len(sys.argv) != 1:
        sys.exit("Usage: python3 tests/run_suite.py")
    sys.exit(main())
