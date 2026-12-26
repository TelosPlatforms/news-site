"""Full update CLI and bounded scheduling tests using saved feeds and a fake model."""
import json
import fcntl
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import newsroom
import writer
import fact_check
import grouper
import collector
import build


class Service(BaseHTTPRequestHandler):
    def do_GET(self):
        fixture = "rss.xml" if self.path == "/rss" else "atom.xml"
        text = (ROOT / "tests" / "fixtures" / fixture).read_text()
        now = datetime.now(timezone.utc).replace(microsecond=0)
        if fixture == "rss.xml":
            import re
            text = re.sub(r"<pubDate>.*?</pubDate>", f"<pubDate>{format_datetime(now)}</pubDate>", text)
            extra = "".join(f"<item><title>Extra {i}</title><link>https://example.com/extra-{i}</link>"
                            f"<pubDate>{format_datetime(now)}</pubDate></item>"
                            for i in range(self.server.extra))
            text = text.replace("</channel>", extra + "</channel>")
        else:
            import re
            text = re.sub(r"2021-12-20T(?:15:04:05Z|10:04:05-05:00)", now.isoformat(), text)
        data = text.encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.payloads.append(request)
        system = request["messages"][0]["content"]
        if system == grouper.SYSTEM_PROMPT:
            kind = "group"
            payload = json.loads(request["messages"][1]["content"])
            match = next((c["story_id"] for c in payload["candidates"]
                          if payload["item"] and payload["item"]["title"] == "Atom One"
                          and c["title"] == "First Item"), None)
            answer = {"story_id": match}
        elif system == writer.SYSTEM:
            kind = "write"
            if self.server.fail_writes:
                self.server.fail_writes -= 1
                self.server.requests.append(kind)
                self.send_response(503)
                self.end_headers()
                return
            answer = {"title": "A short report", "body": self.server.write_body}
        else:
            kind = "check"
            if self.server.fail_checks:
                self.server.fail_checks -= 1
                self.server.requests.append(kind)
                self.send_response(503)
                self.end_headers()
                return
            if self.server.reject_correction and "Corrected source" in request["messages"][1]["content"]:
                answer = {"status": "fail", "unsupported_claims": ["The published claim was corrected."]}
            else:
                answer = {"status": "pass", "unsupported_claims": []}
        self.server.requests.append(kind)
        data = json.dumps({"choices": [{"message": {"content": json.dumps(answer)}}]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class UpdateCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for path in ROOT.glob("*.py"):
            shutil.copy(path, self.root / path.name)
        shutil.copy(ROOT / "styles.css", self.root / "styles.css")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        self.server.requests = []
        self.server.payloads = []
        self.server.fail_writes = 0
        self.server.fail_checks = 0
        self.server.reject_correction = False
        self.server.write_body = "The team announced a new result."
        self.server.extra = 0
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        url = f"http://127.0.0.1:{self.server.server_port}"
        (self.root / "sources.json").write_text(json.dumps([
            {"name": "RSS", "url": url + "/rss", "trusted": True},
            {"name": "Atom", "url": url + "/atom", "trusted": True}]))
        # Only the public-page fetch boundary is substituted, never the IP guard.
        self.custom = self.root / "custom"
        self.custom.mkdir()
        (self.custom / "sitecustomize.py").write_text(
            "import os, sqlite3, hashlib, writer, fact_check, page_fetch\n"
            "page_fetch.fetch_page_result = lambda url, **kw: ({'text': 'Fixture source text.'}, None)\n"
            "writer.fetch_page = lambda url: 'The team announced a new result.'\n"
             "def source(url, **kw):\n"
             "    text = open(os.environ['TEST_SOURCE']).read() if os.path.exists(os.environ['TEST_SOURCE']) else 'The team announced a new result.'\n"
             "    if text == 'UNAVAILABLE': return (None, 'temporary error')\n"
             "    digest = hashlib.sha256(text.encode()).hexdigest()\n"
             "    if kw.get('snapshot'): return ({'digest': digest, 'text': text, 'visual': bool(os.getenv('TEST_VISUAL_HOLD')), 'visuals': []}, None)\n"
             "    if kw.get('reviewed_digest') and kw['reviewed_digest'] != digest: return (None, 'source changed since visual review')\n"
             "    if os.getenv('TEST_VISUAL_HOLD') and not kw.get('reviewed_digest'): return (None, 'page contains visual or embedded material that requires manual review')\n"
             "    return (text, None)\n"
             "fact_check.fetch_page_result = source\n"
             "if os.getenv('TEST_VISUAL_HOLD'):\n"
             "    visual = 'page contains visual or embedded material that requires manual review'\n"
             "    fact_check.inspect_decorative_source = lambda client, url, article: (None, visual)\n"
            "def inject_query_failure(module, name, table):\n"
            "    original = getattr(module, name)\n"
            "    def stage(*args, **kwargs):\n"
            "        old_open = writer.open_database\n"
            "        def denied(path):\n"
            "            db = old_open(path)\n"
            "            db.set_authorizer(lambda action, a, b, c, d: sqlite3.SQLITE_DENY "
            "if action == sqlite3.SQLITE_READ and a == table else sqlite3.SQLITE_OK)\n"
            "            return db\n"
            "        writer.open_database = denied\n"
            "        try: return original(*args, **kwargs)\n"
            "        finally: writer.open_database = old_open\n"
            "    setattr(module, name, stage)\n"
            "if os.getenv('TEST_DENY_WRITER_QUERY'): inject_query_failure(writer, 'write_result', 'pending_writes')\n"
            "if os.getenv('TEST_DENY_CHECKER_QUERY'): inject_query_failure(fact_check, 'check_result', 'article_mapping')\n"
            "if os.getenv('TEST_SNAPSHOT_FAILURE'):\n"
            "    original_enumerate = fact_check.enumerate_held\n"
            "    snapshot_number = 0\n"
            "    def enumerate_with_failure(db, **kwargs):\n"
            "        global snapshot_number\n"
            "        if kwargs.get('cleanup'): return original_enumerate(db, **kwargs)\n"
            "        snapshot_number += 1\n"
            "        selected = os.environ['TEST_SNAPSHOT_WHEN']\n"
            "        if selected != 'both' and int(selected) != snapshot_number: return original_enumerate(db, **kwargs)\n"
            "        if os.environ['TEST_SNAPSHOT_FAILURE'] == 'query':\n"
            "            db.set_authorizer(lambda action, a, b, c, d: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and a == 'pending_writes' else sqlite3.SQLITE_OK)\n"
            "            try: return original_enumerate(db, **kwargs)\n"
            "            finally: db.set_authorizer(None)\n"
            "        original_read = writer.read_target\n"
            "        def read(path):\n"
            "            if str(path) == os.environ['TEST_UNREADABLE_PATH']: raise OSError('injected read error')\n"
            "            return original_read(path)\n"
            "        writer.read_target = read\n"
            "        try: return original_enumerate(db, **kwargs)\n"
            "        finally: writer.read_target = original_read\n"
            "    fact_check.enumerate_held = enumerate_with_failure\n"
            "    def record_stage(module, name):\n"
            "        original = getattr(module, name)\n"
            "        def stage(*args, **kwargs):\n"
            "            with open(os.environ['TEST_STAGE_LOG'], 'a') as log: log.write(name + '\\n')\n"
            "            return original(*args, **kwargs)\n"
            "        setattr(module, name, stage)\n"
            "    record_stage(fact_check, 'check_result')\n"
            "    import build\n"
            "    record_stage(build, 'build')\n"
            "if os.getenv('TEST_INTERRUPT_CHECK_INSTALL'):\n"
            "    original_install = fact_check.install\n"
            "    def interrupt_install(*args, **kwargs):\n"
            "        original_preserve = writer.preserve_original\n"
            "        def interrupt(*args, **kwargs):\n"
            "            original_preserve(*args, **kwargs)\n"
            "            raise OSError('injected checker interruption')\n"
            "        writer.preserve_original = interrupt\n"
            "        try: return original_install(*args, **kwargs)\n"
            "        finally: writer.preserve_original = original_preserve\n"
            "    fact_check.install = interrupt_install\n"
            "if os.getenv('TEST_FAIL_FINALIZE'):\n"
            "    original_finalize = writer.finalize\n"
            "    def finalize(db, sid):\n"
            "        if sid == int(os.environ['TEST_FAIL_FINALIZE']): raise writer.WriteError('injected failure')\n"
            "        return original_finalize(db, sid)\n"
            "    writer.finalize = finalize\n"
        )
        self.env = {**os.environ, "PYTHONPATH": str(self.custom) + os.pathsep + str(self.root),
                     "NEWS_MODEL_URL": url + "/v1", "NEWS_MODEL": "fake",
                     "NEWS_MODEL_API_KEY": "test-key", "PYTHONDONTWRITEBYTECODE": "1",
                     "TEST_SOURCE": str(self.root / "source.txt")}
        self.env.pop("NEWS_MAX_ARTICLES_PER_RUN", None)

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, str(self.root / "newsroom.py"), *args],
                              env=env or self.env, capture_output=True, text=True, timeout=60)

    def test_hosted_missing_secrets_collect_then_resume(self):
        for name in ("NEWS_MODEL_URL", "NEWS_MODEL_API_KEY", "NEWS_MODEL"):
            with self.subTest(name=name):
                # Each subtest starts with a fresh database and site.
                shutil.rmtree(self.root / "data", ignore_errors=True)
                shutil.rmtree(self.root / "public", ignore_errors=True)
                env = {**self.env, "NEWSROOM_HOSTED": "1", name: "   ",
                       "NEWS_SITE_URL": "https://example.org/project/",
                       "NEWSROOM_BUILD_SUCCESS": str(self.root / "built")}
                first = self.cli("update", env=env)
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assertIn("5 new items; not run new stories; 0 articles written; 0 newly held; 0 outstanding holds; not run published", first.stdout)
                self.assertTrue((self.root / "built").exists())
                self.assertTrue((self.root / "public/index.html").exists())
                with sqlite3.connect(self.root / "data/news.db") as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM items WHERE story_id IS NULL").fetchone()[0], 5)
                second = self.cli("update", env=env)
                self.assertIn("0 new items", second.stdout)
                resumed = self.cli("update", env={**self.env, "NEWSROOM_HOSTED": "1", "NEWS_SITE_URL": "https://example.org/project/"})
                self.assertEqual(resumed.returncode, 0, resumed.stderr)
                self.assertIn("4 articles written", resumed.stdout)
                self.assertIn("https://example.org/project/articles/", (self.root / "public/feed.xml").read_text())
                shutil.rmtree(self.root / "articles", ignore_errors=True)

    def test_hosted_rejects_incompatible_paths_before_collection(self):
        first = self.cli("update")
        self.assertEqual(first.returncode, 0, first.stderr)
        with sqlite3.connect(self.root / "data/news.db") as db:
            db.execute("UPDATE article_mapping SET path='/other/checkout/article.md' WHERE story_id=1")
        result = self.cli("update", env={**self.env, "NEWSROOM_HOSTED": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("incompatible hosted article_mapping path", result.stderr)
        self.assertIn("not run new items", result.stdout)

    def test_hosted_missing_secret_still_validates_limit(self):
        env = {**self.env, "NEWSROOM_HOSTED": "1", "NEWS_MODEL": "", "NEWS_MAX_ARTICLES_PER_RUN": "0"}
        result = self.cli("update", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("NEWS_MAX_ARTICLES_PER_RUN", result.stderr)
        self.assertFalse((self.root / "data/news.db").exists())

    def test_end_to_end_and_settled_update(self):
        first = self.cli("update")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout.strip(), "update: 5 new items; 4 new stories; 4 articles written; 0 newly held; 0 outstanding holds; 4 published")
        self.assertEqual(self.server.requests.count("write"), 4)
        order = {"group": 0, "write": 1, "check": 2}
        self.assertEqual(self.server.requests, sorted(self.server.requests, key=order.get))
        self.assertTrue((self.root / "public/feed.xml").read_text().count("<item>") == 4)
        with sqlite3.connect(self.root / "data/news.db") as db:
            path, verdict, digest = db.execute(
                "SELECT m.path, c.verdict, c.digest FROM article_mapping m "
                "JOIN article_checks c ON c.story_id=m.story_id WHERE m.story_id=1").fetchone()
        article = Path(path)
        self.assertEqual(verdict, "published")
        self.assertEqual(digest, writer.digest(article.read_bytes()))
        page = (self.root / "public/articles" / (article.stem + ".html")).read_text()
        self.assertIn("The team announced a new result.", page)
        self.assertIn('href="https://example.com/first"', page)
        self.assertIn('href="https://atom.example.com/one"', page)
        paths = list((self.root / "articles").glob("*.md")) + list((self.root / "public").rglob("*"))
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths if p.is_file()}
        self.server.requests.clear()
        second = self.cli("update")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(second.stdout.strip(), "update: 0 new items; 0 new stories; 0 articles written; 0 newly held; 0 outstanding holds; 0 published")
        self.assertEqual(self.server.requests, ["group"])
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before})

    def test_corrected_source_withdraws_published_articles(self):
        self.assertEqual(self.cli("update").returncode, 0)
        (self.root / "source.txt").write_text("Corrected source: the original result was wrong.")
        self.server.reject_correction = True
        self.server.requests.clear()
        result = self.cli("update")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 new items; 0 new stories; 0 articles written; 4 newly held; 4 outstanding holds; 0 published", result.stdout)
        self.assertIn("check", self.server.requests)
        self.assertNotIn("<item>", (self.root / "public/feed.xml").read_text())
        self.assertEqual(list((self.root / "public/articles").glob("*.html")), [])

    def test_passing_source_revision_refreshes_without_republication(self):
        self.assertEqual(self.cli("update").returncode, 0)
        paths = list((self.root / "articles").glob("*.md")) + [
            p for p in (self.root / "public").rglob("*") if p.is_file()]
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}
        (self.root / "source.txt").write_text("The team announced a new result. Additional context.")
        self.server.requests.clear()
        result = self.cli("update")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 articles written; 0 newly held; 0 outstanding holds; 0 published", result.stdout)
        self.assertEqual(self.server.requests.count("check"), 12)
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths})
        self.server.requests.clear()
        self.assertEqual(self.cli("update").returncode, 0)
        self.assertEqual(self.server.requests, ["group"])

    def test_editor_review_survives_update_but_changed_evidence_is_withdrawn(self):
        url = f"http://127.0.0.1:{self.server.server_port}"
        (self.root / "sources.json").write_text(json.dumps([
            {"name": "RSS", "url": url + "/rss", "trusted": True}]))
        env = {**self.env, "TEST_VISUAL_HOLD": "1"}
        first = self.cli("update", env=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("3 newly held; 3 outstanding holds; 0 published", first.stdout)
        with sqlite3.connect(self.root / "data/news.db") as db:
            path = Path(db.execute("SELECT path FROM article_mapping WHERE story_id=1").fetchone()[0])
        source = fact_check.parse(path.read_bytes())["sources"][0][1]
        review = self.root / "review.json"
        capture = self.cli("source-snapshot", source, "--article", str(path), "--out", str(review), env=env)
        self.assertEqual(capture.returncode, 0, capture.stderr)
        record = json.loads(review.read_text())
        record.update(reviewed=True, notes="The chart confirms the result.")
        review.write_text(json.dumps(record))

        def approve():
            result = self.cli("check", "--reviewed-source", str(review), env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("1 published", result.stdout)
            self.assertTrue(any("The chart confirms the result." in
                                str(payload["messages"][1]["content"]) for payload in self.server.payloads))
            result = self.cli("update", env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("0 newly held; 2 outstanding holds; 0 published", result.stdout)
            self.assertTrue((self.root / "public/articles" / (path.stem + ".html")).exists())
            with sqlite3.connect(self.root / "data/news.db") as db:
                digest, fingerprints = db.execute(
                    "SELECT article_digest, fingerprints FROM article_source_fingerprints WHERE story_id=1").fetchone()
            self.assertEqual(digest, writer.digest(path.read_bytes()))
            self.assertEqual(json.loads(fingerprints)[0][0], source)

        approve()
        (self.root / "source.txt").write_text("Changed source evidence.")
        result = self.cli("update", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 newly held; 3 outstanding holds; 0 published", result.stdout)
        self.assertFalse((self.root / "public/articles" / (path.stem + ".html")).exists())
        (self.root / "source.txt").unlink()
        approve()
        (self.root / "source.txt").write_text("UNAVAILABLE")
        result = self.cli("update", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("1 newly held; 3 outstanding holds; 0 published", result.stdout)
        self.assertIn("error: check", result.stderr)
        self.assertFalse((self.root / "public/articles" / (path.stem + ".html")).exists())

    def test_unavailable_published_source_withdraws_then_recovers(self):
        self.assertEqual(self.cli("update").returncode, 0)
        (self.root / "source.txt").write_text("UNAVAILABLE")
        result = self.cli("update")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("4 newly held; 4 outstanding holds; 0 published", result.stdout)
        self.assertIn("error: check", result.stderr)
        self.assertNotIn("<item>", (self.root / "public/feed.xml").read_text())
        (self.root / "source.txt").write_text("The team announced a new result.")
        result = self.cli("update")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 newly held; 0 outstanding holds; 4 published", result.stdout)

    def test_hosted_success_marker_after_checker_error_and_not_failed_build(self):
        marker = self.root / "built"
        env = {**self.env, "NEWSROOM_HOSTED": "1", "NEWSROOM_BUILD_SUCCESS": str(marker)}
        self.assertEqual(self.cli("update", env=env).returncode, 0)
        self.assertTrue(marker.exists())
        no_secret = self.cli("update", env={**env, "NEWS_MODEL": ""})
        self.assertEqual(no_secret.returncode, 0, no_secret.stderr)
        self.assertEqual((self.root / "public/feed.xml").read_text().count("<item>"), 4)
        (self.root / "source.txt").write_text("UNAVAILABLE")
        result = self.cli("update", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(marker.exists())
        self.assertNotIn("<item>", (self.root / "public/feed.xml").read_text())
        self.assertFalse(list((self.root / "public/articles").glob("*.html")))
        skipped = self.cli("update", env={**env, "NEWS_MODEL": ""})
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.assertIn("0 newly held; 4 outstanding holds; not run published", skipped.stdout)
        self.assertNotIn("<item>", (self.root / "public/feed.xml").read_text())
        (self.root / "public/index.html").unlink()
        (self.root / "public/index.html").mkdir()
        result = self.cli("update", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())

    def test_hosted_recovery_state_blocks_deployment(self):
        self.assertEqual(self.cli("update").returncode, 0)
        command = [sys.executable, str(self.root / "hosted_state.py")]
        def run():
            return subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        result = run()
        self.assertEqual(result.returncode, 0, result.stderr)
        backup = self.root / "articles/.news-write-recovery.tmp.backup"
        backup.mkdir()
        (backup / "displaced").write_text("recovery evidence")
        self.assertNotEqual(run().returncode, 0)
        self.assertEqual((backup / "displaced").read_text(), "recovery evidence")

    def hosted_fixture(self):
        # Serialize access to the same absolute path used by Actions, including
        # when the parallel suite or another suite process runs at once.
        lock = open("/tmp/newsroom-integration-test.lock", "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
        self.addCleanup(lock.close)
        checkout = Path("/tmp/newsroom")
        if checkout.exists():
            self.skipTest("/tmp/newsroom already exists; refusing to overwrite it")
        self.addCleanup(shutil.rmtree, checkout, True)
        remote = self.root / "remote.git"
        def git(*args, cwd=None, check=True):
            return subprocess.run(["git", *map(str, args)], cwd=cwd, text=True,
                                  capture_output=True, check=check)
        git("init", "--bare", "--initial-branch=main", remote)
        git("init", "--initial-branch=main", cwd=self.root)
        git("config", "user.name", "Test", cwd=self.root)
        git("config", "user.email", "test@example.org", cwd=self.root)
        git("add", "*.py", "styles.css", "sources.json", cwd=self.root)
        git("commit", "-m", "initial", cwd=self.root)
        git("remote", "add", "origin", remote, cwd=self.root)
        git("push", "-u", "origin", "main", cwd=self.root)
        workflow = (ROOT / ".github/workflows/newsroom.yml").read_text()
        def block(start, end):
            section = workflow.split(start, 1)[1].split(end, 1)[0].split("        run: |\n", 1)[1]
            return "\n".join(line[10:] for line in section.splitlines()
                             if line.startswith("          ")) + "\n"
        save = block("      - name: Save state\n", "      - uses: actions/upload-pages-artifact")
        self.assertIn("if: steps.save.outputs.deploy == 'true'", workflow)
        self.assertIn("if: needs.update.outputs.deploy == 'true'", workflow)
        self.assertIn("if: needs.update.outputs.update_status != '0'", workflow)
        verify = workflow.split("        run: test ", 1)[1].split("\n", 1)[0]
        marker = self.root / "built"
        output = self.root / "output"
        env = {**self.env, "PYTHONPATH": str(self.custom) + os.pathsep + str(checkout),
               "NEWSROOM_HOSTED": "1", "NEWS_SITE_URL": "https://example.org/project/",
               "NEWSROOM_BUILD_SUCCESS": str(marker), "GITHUB_OUTPUT": str(output)}
        def fresh():
            shutil.rmtree(checkout, ignore_errors=True)
            git("clone", remote, checkout)
            marker.unlink(missing_ok=True)
            output.write_text("")
        def update(extra_env=None):
            return subprocess.run([sys.executable, "newsroom.py", "update"], cwd=checkout,
                                  env={**env, **(extra_env or {})}, capture_output=True, text=True, timeout=60)
        def save_state():
            output.write_text("")
            return subprocess.run(["bash", "-eo", "pipefail", "-c", save], cwd=checkout,
                                  env=env, capture_output=True, text=True, timeout=30)
        def deployable():
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            if values.get("deploy") != "true":
                return False
            # This executes the deploy job's actual verification, in a fresh checkout.
            deployment = self.root / "deployment"
            shutil.rmtree(deployment, ignore_errors=True)
            git("clone", remote, deployment)
            return subprocess.run(["bash", "-e", "-c", "test " + verify], cwd=deployment,
                                  env={**env, "BUILT_SHA": values["sha"]},
                                  capture_output=True).returncode == 0
        return checkout, remote, git, fresh, update, save_state, deployable, marker, output

    def test_hosted_interrupted_checker_install_saves_evidence_without_deploying(self):
        checkout, remote, git, fresh, update, save, deployable, marker, output = self.hosted_fixture()
        fresh()
        self.assertEqual(update().returncode, 0)
        self.assertEqual(save().returncode, 0)
        fresh()
        old_backups = set((checkout / "articles").glob("*.tmp.backup/displaced"))
        (self.root / "source.txt").write_text("UNAVAILABLE")
        interrupted = update({"TEST_INTERRUPT_CHECK_INSTALL": "1"})
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertIn("error: check", interrupted.stderr)
        self.assertTrue(marker.exists())
        with sqlite3.connect(checkout / "data/news.db") as db:
            self.assertGreater(db.execute("SELECT count(*) FROM article_checks WHERE verdict='checking'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM pending_writes").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM write_reservations").fetchone()[0], 0)
        backups = {p.relative_to(checkout): p.read_bytes() for p in
                   set((checkout / "articles").glob("*.tmp.backup/displaced")) - old_backups}
        self.assertTrue(backups)
        self.assertNotEqual(save().returncode, 0)
        self.assertFalse(deployable())
        fresh()
        for path, content in backups.items():
            self.assertEqual((checkout / path).read_bytes(), content)
        with sqlite3.connect(checkout / "data/news.db") as db:
            self.assertGreater(db.execute("SELECT count(*) FROM article_checks WHERE verdict='checking'").fetchone()[0], 0)

    def test_hosted_fresh_checkouts_preserve_state_and_deploy_hold(self):
        checkout, remote, git, fresh, update, save, deployable, marker, output = self.hosted_fixture()
        fresh()
        first = update()
        self.assertEqual(first.returncode, 0, first.stderr)
        with sqlite3.connect(checkout / "data/news.db") as db:
            mappings = db.execute("SELECT story_id, path FROM article_mapping ORDER BY story_id").fetchall()
            checks = db.execute("SELECT story_id, verdict, digest FROM article_checks ORDER BY story_id").fetchall()
            fingerprints = db.execute("SELECT * FROM article_source_fingerprints ORDER BY story_id").fetchall()
            cursor = db.execute("SELECT cursor FROM writer_scheduler").fetchone()
        self.assertTrue(mappings and checks and fingerprints)
        for _, path in mappings:
            self.assertTrue(path.startswith("/tmp/newsroom/articles/"))
        backup = checkout / "articles/.saved.tmp.backup"
        backup.mkdir()
        (backup / "owner").write_text("owner")
        (backup / "displaced").write_text("original recovery bytes")
        saved = save()
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertTrue(deployable())
        fresh()
        self.assertEqual((backup / "displaced").read_text(), "original recovery bytes")
        with sqlite3.connect(checkout / "data/news.db") as db:
            self.assertEqual(db.execute("SELECT story_id, path FROM article_mapping ORDER BY story_id").fetchall(), mappings)
            self.assertEqual(db.execute("SELECT story_id, verdict, digest FROM article_checks ORDER BY story_id").fetchall(), checks)
            self.assertEqual(db.execute("SELECT * FROM article_source_fingerprints ORDER BY story_id").fetchall(), fingerprints)
            self.assertEqual(db.execute("SELECT cursor FROM writer_scheduler").fetchone(), cursor)
        second = update()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("0 articles written", second.stdout)
        self.assertEqual(len(list((checkout / "articles").glob("*.md"))), len(mappings))
        self.assertIn("https://example.org/project/articles/", (checkout / "public/feed.xml").read_text())
        self.assertEqual(save().returncode, 0)
        self.assertTrue(deployable())
        (self.root / "source.txt").write_text("UNAVAILABLE")
        held = update()
        self.assertNotEqual(held.returncode, 0)
        self.assertTrue(marker.exists())
        self.assertIn("error: check", held.stderr)
        for _, path in mappings:
            name = Path(path).stem + ".html"
            self.assertFalse((checkout / "public/articles" / name).exists())
            self.assertNotIn(name, (checkout / "public/index.html").read_text())
            self.assertNotIn(name, (checkout / "public/feed.xml").read_text())
        saved = save()
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertTrue(deployable())
        fresh()
        with sqlite3.connect(checkout / "data/news.db") as db:
            self.assertTrue(all(row[0] == "held" for row in db.execute("SELECT verdict FROM article_checks")))

    def test_hosted_save_and_deploy_failure_gates(self):
        checkout, remote, git, fresh, update, save, deployable, marker, output = self.hosted_fixture()
        fresh()
        self.assertEqual(update().returncode, 0)
        # A real build error removes the marker even after a previous success.
        (checkout / "public/index.html").unlink()
        (checkout / "public/index.html").mkdir()
        failed = update()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("error: build", failed.stderr)
        self.assertFalse(marker.exists())
        self.assertNotEqual(save().returncode, 0)
        self.assertFalse(deployable())
        fresh()
        self.assertEqual(update().returncode, 0)
        # An interruption before the marker has the same publication gate.
        marker.unlink()
        self.assertNotEqual(save().returncode, 0)
        self.assertFalse(deployable())
        fresh()
        self.assertEqual(update().returncode, 0)
        # The server can reject a non-forced push, even after a successful build.
        hook = remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        (checkout / "articles/rejected.md").write_text("change")
        self.assertNotEqual(save().returncode, 0)
        self.assertFalse(deployable())
        hook.unlink()
        fresh()
        self.assertEqual(update().returncode, 0)
        self.assertEqual(save().returncode, 0)
        self.assertTrue(deployable())
        # An advancing main is caught by the no-change save gate and again
        # by the deployment job if it advances after save.
        other = self.root / "other"
        git("clone", remote, other)
        git("config", "user.name", "Other", cwd=other)
        git("config", "user.email", "other@example.org", cwd=other)
        (other / "advance").write_text("advance")
        git("add", "advance", cwd=other)
        git("commit", "-m", "advance", cwd=other)
        git("push", "origin", "HEAD:main", cwd=other)
        self.assertFalse(deployable())
        self.assertNotEqual(save().returncode, 0)
        self.assertFalse(deployable())
        # Unresolved recovery evidence is committed but blocks publication.
        fresh()
        self.assertEqual(update().returncode, 0)
        backup = checkout / "articles/.interrupted.tmp.backup"
        backup.mkdir()
        (backup / "displaced").write_text("recovery evidence")
        self.assertNotEqual(save().returncode, 0)
        self.assertFalse(deployable())
        fresh()
        self.assertEqual((backup / "displaced").read_text(), "recovery evidence")

    def test_cap_and_rotation(self):
        env = {**self.env, "NEWS_MAX_ARTICLES_PER_RUN": "2"}
        first = self.cli("update", env=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("2 articles written", first.stdout)
        second = self.cli("update", env=env)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("2 articles written", second.stdout)
        self.assertEqual(self.server.requests.count("write"), 4)
        self.assertEqual(len(list((self.root / "articles").glob("*.md"))), 4)

    def test_visual_review_holds_are_successful_updates(self):
        env = {**self.env, "TEST_VISUAL_HOLD": "1"}
        first = self.cli("update", env=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("4 articles written; 4 newly held; 4 outstanding holds; 0 published", first.stdout)
        self.assertNotIn("error: check", first.stderr)
        self.assertNotIn("<item>", (self.root / "public/feed.xml").read_text())
        second = self.cli("update", env=env)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("0 articles written; 0 newly held; 4 outstanding holds; 0 published", second.stdout)
        held = self.cli("held", env=env)
        self.assertIn("manual review", held.stdout)
        self.assertEqual(held.stdout.count("manual review"), 5)

    def test_holds_remain_visible_through_rewrite_retry_and_deletion(self):
        env = {**self.env, "TEST_VISUAL_HOLD": "1", "NEWS_MAX_ARTICLES_PER_RUN": "1"}
        first = self.cli("update", env=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("1 newly held; 1 outstanding holds", first.stdout)
        # Remove the other queued stories while retaining collected feed items.
        with sqlite3.connect(self.root / "data/news.db") as db:
            db.execute("UPDATE items SET story_id=(SELECT story_id FROM article_mapping LIMIT 1)")
            db.execute("DELETE FROM stories WHERE has_article=0")
            path = Path(db.execute("SELECT path FROM article_mapping").fetchone()[0])
        second = self.cli("update", env=env)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("0 newly held; 1 outstanding holds", second.stdout)
        self.assertIn(str(path), self.cli("held", env=env).stdout)
        with sqlite3.connect(self.root / "data/news.db") as db:
            db.execute("UPDATE stories SET needs_update=1 WHERE has_article=1")
        rewritten = self.cli("update", env=env)
        self.assertEqual(rewritten.returncode, 0, rewritten.stderr)
        self.assertIn("0 newly held; 1 outstanding holds", rewritten.stdout)
        path.unlink()
        deleted = self.cli("update", env=env)
        self.assertIn("0 newly held; 0 outstanding holds", deleted.stdout)
        with sqlite3.connect(self.root / "data/news.db") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM article_mapping").fetchone()[0], 1)
        self.assertNotIn(str(path), self.cli("held", env=env).stdout)

    def test_loop_reports_three_unchanged_visual_holds(self):
        url = f"http://127.0.0.1:{self.server.server_port}"
        (self.root / "sources.json").write_text(json.dumps([
            {"name": "RSS", "url": url + "/rss", "trusted": True}]))
        env = {**self.env, "TEST_VISUAL_HOLD": "1"}
        first = self.cli("update", env=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("3 newly held; 3 outstanding holds", first.stdout)
        loop = subprocess.Popen([sys.executable, str(self.root / "newsroom.py"), "run", "--every", "1s"],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(4):
                self.assertIn("0 newly held; 3 outstanding holds", loop.stdout.readline())
        finally:
            loop.send_signal(signal.SIGTERM)
            loop.communicate(timeout=30)
        held = self.cli("held", env=env)
        self.assertEqual(sum(line.startswith(str(self.root)) for line in held.stdout.splitlines()), 3)

    def test_retryable_hold_is_not_new_again(self):
        self.assertEqual(self.cli("update").returncode, 0)
        (self.root / "source.txt").write_text("UNAVAILABLE")
        first = self.cli("update")
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("4 newly held; 4 outstanding holds", first.stdout)
        second = self.cli("update")
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("0 newly held; 4 outstanding holds", second.stdout)
        held = self.cli("held")
        self.assertEqual(sum(line.startswith(str(self.root)) for line in held.stdout.splitlines()), 4)

    def test_malformed_file_makes_snapshot_unavailable_without_cleanup(self):
        env = {**self.env, "TEST_VISUAL_HOLD": "1"}
        self.assertEqual(self.cli("update", env=env).returncode, 0)
        with sqlite3.connect(self.root / "data/news.db") as db:
            path = Path(db.execute("SELECT path FROM article_mapping LIMIT 1").fetchone()[0])
        path.write_text("invalid article")
        result = self.cli("update", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not available newly held; not available outstanding holds", result.stdout)
        self.assertIn("error: initial held snapshot", result.stderr)
        self.assertIn("error: final held snapshot", result.stderr)
        with sqlite3.connect(self.root / "data/news.db") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM article_mapping").fetchone()[0], 4)
        self.assertTrue((self.root / "public/index.html").exists())

    def test_edited_and_legacy_held_files_match_held_command(self):
        env = {**self.env, "TEST_VISUAL_HOLD": "1"}
        self.assertEqual(self.cli("update", env=env).returncode, 0)
        with sqlite3.connect(self.root / "data/news.db") as db:
            rows = db.execute("SELECT story_id, path FROM article_mapping ORDER BY story_id").fetchall()
            db.execute("UPDATE article_checks SET verdict='published' WHERE story_id=?", (rows[0][0],))
            db.execute("DELETE FROM article_checks WHERE story_id=?", (rows[1][0],))
        path = Path(rows[0][1])
        path.write_text(path.read_text().replace("The team announced", "The team recently announced"))
        ids = fact_check.held_ids(self.root / "data/news.db")
        listed = self.cli("held", env=env)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        paths = {line for line in listed.stdout.splitlines() if line.startswith(str(self.root))}
        self.assertEqual(ids, {sid for sid, _ in rows})
        self.assertEqual(paths, {path for _, path in rows})
        result = self.cli("update", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"0 newly held; {len(paths)} outstanding holds", result.stdout)
        after = self.cli("held", env=env)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(paths, {line for line in after.stdout.splitlines() if line.startswith(str(self.root))})

    def test_missing_pending_write_is_not_a_complete_held_total(self):
        env = {**self.env, "TEST_VISUAL_HOLD": "1"}
        self.assertEqual(self.cli("update", env=env).returncode, 0)
        with sqlite3.connect(self.root / "data/news.db") as db:
            rows = db.execute("SELECT story_id, path, creation_date FROM article_mapping ORDER BY story_id").fetchall()
            sid, path, date = rows[1]
            db.execute("INSERT INTO pending_writes VALUES (?, ?, ?, ?, ?, ?)",
                       (sid, path, date, Path(path).read_bytes(), None, "[]"))
        Path(path).unlink()
        with self.assertRaises(writer.WriteError):
            fact_check.held_ids(self.root / "data/news.db")
        result = self.cli("update", env={**env, "TEST_DENY_WRITER_QUERY": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not available newly held; not available outstanding holds", result.stdout)
        self.assertIn("error: initial held snapshot", result.stderr)
        self.assertIn("error: final held snapshot", result.stderr)
        listed = self.cli("held", env=env)
        self.assertNotEqual(listed.returncode, 0)
        self.assertIn("mapped article missing", listed.stderr)
        self.assertEqual({line for line in listed.stdout.splitlines() if line.startswith(str(self.root))},
                         {row[1] for row in rows if row[0] != sid})
        with sqlite3.connect(self.root / "data/news.db") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM article_mapping").fetchone()[0], len(rows))
            self.assertEqual(db.execute("SELECT story_id FROM pending_writes").fetchall(), [(sid,)])

    def test_real_snapshot_query_and_read_failures_do_not_report_partial_totals(self):
        env = {**self.env, "TEST_VISUAL_HOLD": "1"}
        self.assertEqual(self.cli("update", env=env).returncode, 0)
        with sqlite3.connect(self.root / "data/news.db") as db:
            rows = db.execute("SELECT story_id, path FROM article_mapping ORDER BY story_id").fetchall()
        # A deleted never-published mapping must survive snapshots and update.
        Path(rows[-1][1]).unlink()
        for failure in ("query", "read"):
            for when in ("1", "2", "both"):
                with self.subTest(failure=failure, when=when):
                    log = self.root / "stages.log"
                    log.unlink(missing_ok=True)
                    injected = {**env, "TEST_SNAPSHOT_FAILURE": failure, "TEST_SNAPSHOT_WHEN": when,
                                "TEST_UNREADABLE_PATH": rows[1][1], "TEST_STAGE_LOG": str(log)}
                    result = self.cli("update", env=injected)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    expected = ("not available newly held; 3 outstanding holds" if when == "1"
                                else "not available newly held; not available outstanding holds")
                    self.assertIn(expected, result.stdout)
                    if when in ("1", "both"):
                        self.assertIn("error: initial held snapshot", result.stderr)
                    if when in ("2", "both"):
                        self.assertIn("error: final held snapshot", result.stderr)
                    self.assertEqual(log.read_text().splitlines(), ["check_result", "build"])
                    self.assertTrue((self.root / "public/index.html").exists())
                    with sqlite3.connect(self.root / "data/news.db") as db:
                        self.assertEqual(db.execute("SELECT story_id FROM article_mapping ORDER BY story_id").fetchall(),
                                         [(sid,) for sid, _ in rows])

    def test_cap_applies_to_queued_rewrites(self):
        first = self.cli("update")
        self.assertEqual(first.returncode, 0, first.stderr)
        with sqlite3.connect(self.root / "data/news.db") as db:
            paths = {sid: Path(path) for sid, path in db.execute("SELECT story_id, path FROM article_mapping")}
            db.execute("UPDATE stories SET needs_update=1")
        before = {sid: path.read_bytes() for sid, path in paths.items()}
        self.server.requests.clear()
        self.server.write_body = "The team announced a revised result."
        env = {**self.env, "NEWS_MAX_ARTICLES_PER_RUN": "2"}
        result = self.cli("update", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 articles written; 0 newly held; 0 outstanding holds; 2 published", result.stdout)
        self.assertEqual(self.server.requests.count("write"), 2)
        changed = {sid for sid, path in paths.items() if path.read_bytes() != before[sid]}
        self.assertEqual(changed, {1, 2})
        for sid in changed:
            self.assertIn(b"The team announced a revised result.", paths[sid].read_bytes())
        with sqlite3.connect(self.root / "data/news.db") as db:
            self.assertEqual(db.execute("SELECT id FROM stories WHERE needs_update=1 ORDER BY id").fetchall(),
                             [(3,), (4,)])
        self.server.requests.clear()
        result = self.cli("update", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 articles written; 0 newly held; 0 outstanding holds; 2 published", result.stdout)
        self.assertEqual(self.server.requests.count("write"), 2)
        self.assertTrue(all(path.read_bytes() != before[sid] for sid, path in paths.items()))

    def test_default_cap_five(self):
        self.server.extra = 4
        first = self.cli("update")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("5 articles written", first.stdout)
        second = self.cli("update")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("3 articles written", second.stdout)
        self.assertEqual(self.server.requests.count("write"), 8)

    def test_invalid_limit_and_interval(self):
        result = self.cli("update", env={**self.env, "NEWS_MAX_ARTICLES_PER_RUN": "0"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("positive integer", result.stderr)
        self.assertFalse((self.root / "data/news.db").exists())
        result = self.cli("run", "--every", "0m")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("positive integer", result.stderr)

    def test_invalid_model_url_fails_before_collection(self):
        for url in ("http://invalid host/v1", "http://localhost:0/v1"):
            for command in (("update",), ("run", "--every", "10m")):
                with self.subTest(url=url, command=command):
                    result = self.cli(*command, env={**self.env, "NEWS_MODEL_URL": url})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("error: settings: invalid NEWS_MODEL_URL", result.stderr)
                    self.assertFalse((self.root / "data/news.db").exists())
                    self.assertEqual(self.server.requests, [])

    def test_initial_query_failures_report_unavailable_counts(self):
        first = self.cli("update")
        self.assertEqual(first.returncode, 0, first.stderr)
        with sqlite3.connect(self.root / "data/news.db") as db:
            path = Path(db.execute("SELECT path FROM article_mapping WHERE story_id=1").fetchone()[0])
            db.execute("UPDATE stories SET needs_update=1 WHERE id=1")
        page = self.root / "public/articles" / (path.stem + ".html")
        result = self.cli("update", env={**self.env, "TEST_DENY_WRITER_QUERY": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not run articles written; 0 newly held; 0 outstanding holds; 0 published", result.stdout)
        self.assertIn("error: write", result.stderr)
        self.assertTrue(page.exists())
        result = self.cli("update", env={**self.env, "TEST_DENY_CHECKER_QUERY": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("1 articles written; 0 newly held; 0 outstanding holds; not run published", result.stdout)
        self.assertIn("error: check", result.stderr)
        self.assertFalse(page.exists())
        self.assertNotIn(page.name, (self.root / "public/feed.xml").read_text())
        self.assertEqual(fact_check.parse(path.read_bytes())["status"], "draft")

    def test_partial_writer_failure_withdraws_pending_and_checks_other_rewrite(self):
        first = self.cli("update")
        self.assertEqual(first.returncode, 0, first.stderr)
        with sqlite3.connect(self.root / "data/news.db") as db:
            paths = {sid: Path(path) for sid, path in db.execute("SELECT story_id, path FROM article_mapping")}
            db.execute("UPDATE stories SET needs_update=1 WHERE id IN (1,2)")
        self.server.requests.clear()
        result = self.cli("update", env={**self.env, "TEST_FAIL_FINALIZE": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("1 articles written; 0 newly held; 0 outstanding holds; 1 published", result.stdout)
        self.assertIn("error: write", result.stderr)
        self.assertIn("error: check", result.stderr)
        self.assertEqual(self.server.requests.count("write"), 2)
        with sqlite3.connect(self.root / "data/news.db") as db:
            self.assertEqual(db.execute("SELECT story_id FROM pending_writes").fetchall(), [(1,)])
            self.assertEqual(db.execute("SELECT verdict FROM article_checks WHERE story_id=2").fetchone(),
                             ("published",))
        missing = paths[1].stem + ".html"
        self.assertFalse((self.root / "public/articles" / missing).exists())
        self.assertNotIn(missing, (self.root / "public/index.html").read_text())
        self.assertNotIn(missing, (self.root / "public/feed.xml").read_text())
        self.assertTrue((self.root / "public/articles" / (paths[2].stem + ".html")).exists())

    def test_partial_checker_failure_withdraws_hold_and_publishes_other_rewrite(self):
        first = self.cli("update")
        self.assertEqual(first.returncode, 0, first.stderr)
        with sqlite3.connect(self.root / "data/news.db") as db:
            paths = {sid: Path(path) for sid, path in db.execute("SELECT story_id, path FROM article_mapping")}
            db.execute("UPDATE stories SET needs_update=1 WHERE id IN (1,2)")
        self.server.fail_checks = 1
        result = self.cli("update")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("2 articles written; 1 newly held; 1 outstanding holds; 1 published", result.stdout)
        self.assertIn("error: check", result.stderr)
        held = fact_check.parse(paths[1].read_bytes())
        self.assertEqual(held["status"], "held")
        self.assertTrue(any("Fact check unavailable" in reason for reason in held["reasons"]))
        missing = paths[1].stem + ".html"
        self.assertFalse((self.root / "public/articles" / missing).exists())
        self.assertNotIn(missing, (self.root / "public/index.html").read_text())
        self.assertNotIn(missing, (self.root / "public/feed.xml").read_text())
        self.assertTrue((self.root / "public/articles" / (paths[2].stem + ".html")).exists())

    def test_skipped_feed_warning_redacts_model_key(self):
        url = f"http://127.0.0.1:{self.server.server_port}"
        (self.root / "sources.json").write_text(json.dumps([
            {"name": "test-key", "url": "http://127.0.0.1:1/missing", "trusted": True},
            {"name": "RSS", "url": url + "/rss", "trusted": True}]))
        result = self.cli("update")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped [redacted]", result.stderr)
        self.assertNotIn("test-key", result.stderr)
        self.assertIn("3 new items", result.stdout)

    def test_failed_attempt_uses_slot_and_cursor_moves_on(self):
        self.server.fail_writes = 1
        env = {**self.env, "NEWS_MAX_ARTICLES_PER_RUN": "2"}
        first = self.cli("update", env=env)
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("1 articles written", first.stdout)
        self.assertIn("error: write", first.stderr)
        self.assertEqual(self.server.requests.count("write"), 2)
        second = self.cli("update", env=env)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("2 articles written", second.stdout)
        with sqlite3.connect(self.root / "data/news.db") as db:
            self.assertEqual(db.execute("SELECT cursor FROM writer_scheduler").fetchone(), (4,))
            self.assertEqual(db.execute("SELECT ready_to_write FROM stories WHERE id=1").fetchone(), (1,))

    def test_pending_recovery_consumes_one_slot(self):
        env = {**self.env, "NEWS_MAX_ARTICLES_PER_RUN": "1"}
        self.assertEqual(self.cli("update", env=env).returncode, 0)
        db = writer.open_database(self.root / "data/news.db")
        try:
            with mock.patch.object(writer, "fetch_page", return_value="source"), \
                 mock.patch.object(writer, "request_article",
                                   return_value=("Recovered", "The team announced a new result.")):
                self.assertTrue(writer.prepare(db, 2, self.root / "articles", mock.Mock(_key="secret")))
        finally:
            db.close()
        self.server.requests.clear()
        result = self.cli("update", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 articles written", result.stdout)
        self.assertNotIn("write", self.server.requests)
        with sqlite3.connect(self.root / "data/news.db") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending_writes").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM article_mapping").fetchone(), (2,))

    def test_lock_and_termination(self):
        loop = subprocess.Popen([sys.executable, str(self.root / "newsroom.py"), "run", "--every", "10m"],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            line = loop.stdout.readline()
            self.assertTrue(line.startswith("update:"), line)
            blocked = self.cli("update")
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("lock already exists", blocked.stderr)
        finally:
            loop.send_signal(signal.SIGTERM)
            loop.communicate(timeout=30)
        self.assertFalse((self.root / "data/newsroom.lock").exists())
        self.assertEqual(self.cli("update").returncode, 0)

    def test_loop_repeats_with_real_delay(self):
        loop = subprocess.Popen([sys.executable, str(self.root / "newsroom.py"), "run", "--every", "1s"],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(loop.stdout.readline().startswith("update:"))
            self.assertIn("0 articles written", loop.stdout.readline())
        finally:
            loop.send_signal(signal.SIGTERM)
            loop.communicate(timeout=30)
        self.assertEqual(loop.returncode, 0)


class UpdateUnit(unittest.TestCase):
    def test_step_failures_stop_early_or_continue_late(self):
        env = {"NEWS_MODEL_URL": "http://localhost/v1", "NEWS_MODEL_API_KEY": "secret-long", "NEWS_MODEL": "fake"}
        for broken in ("collect", "group", "write", "check", "build"):
            calls = []
            def stage(name, result):
                def invoke(*args, **kwargs):
                    calls.append(name)
                    if name == broken:
                        raise RuntimeError("secret-long")
                    return result
                return invoke
            with self.subTest(broken=broken), mock.patch.dict(os.environ, env), \
                 mock.patch.object(collector, "load_sources", return_value=[]), \
                 mock.patch.object(collector, "collect", stage("collect", collector.CollectResult())), \
                 mock.patch.object(grouper, "group", stage("group", grouper.GroupResult(0, 0, 0))), \
                 mock.patch.object(writer, "write_result", stage("write", writer.WriteResult())), \
                 mock.patch.object(fact_check, "check_result", stage("check", fact_check.CheckResult())), \
                 mock.patch.object(fact_check, "held_ids", return_value=set()), \
                 mock.patch.object(build, "build", stage("build", 0)), \
                 redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(newsroom.update(), 1)
                expected = ["collect", "group", "write", "check", "build"]
                if broken in ("collect", "group"):
                    expected = expected[:expected.index(broken) + 1]
                self.assertEqual(calls, expected)
                self.assertIn("error: " + broken, err.getvalue())
                self.assertNotIn("secret-long", err.getvalue())
                if broken == "build":
                    self.assertIn("do not deploy", err.getvalue())
                self.assertEqual(len(out.getvalue().splitlines()), 1)

    def test_snapshot_failures_keep_other_stages_running(self):
        env = {"NEWS_MODEL_URL": "http://localhost/v1", "NEWS_MODEL_API_KEY": "key", "NEWS_MODEL": "fake"}
        for snapshots, expected in [([OSError(), {1, 2}], "not available newly held; 2 outstanding holds"),
                                    ([{1}, OSError()], "not available newly held; not available outstanding holds")]:
            with self.subTest(expected=expected), mock.patch.dict(os.environ, env), \
                 mock.patch.object(collector, "load_sources", return_value=[]), \
                 mock.patch.object(collector, "collect", return_value=collector.CollectResult()), \
                 mock.patch.object(grouper, "group", return_value=grouper.GroupResult(0, 0, 0)), \
                 mock.patch.object(writer, "write_result", return_value=writer.WriteResult()), \
                 mock.patch.object(fact_check, "check_result", return_value=fact_check.CheckResult()), \
                 mock.patch.object(fact_check, "held_ids", side_effect=snapshots), \
                 mock.patch.object(build, "build") as built, \
                 redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(newsroom.update(), 1)
                self.assertIn(expected, out.getvalue())
                self.assertIn("held snapshot", err.getvalue())
                built.assert_called_once()

    def test_loop_waits_after_update_and_retries(self):
        events = []
        def update():
            events.append("update")
            return 1
        def sleep(seconds):
            events.append(seconds)
            if len(events) == 4:
                raise KeyboardInterrupt
        with mock.patch.object(newsroom, "update", update), self.assertRaises(KeyboardInterrupt):
            newsroom.run(2, sleep=sleep)
        self.assertEqual(events, ["update", 2, "update", 2])

    def test_unowned_and_stale_lock_are_not_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lock"
            path.write_text("stale")
            with self.assertRaises(RuntimeError), newsroom.newsroom_lock(path):
                pass
            self.assertEqual(path.read_text(), "stale")
            path.unlink()
            with newsroom.newsroom_lock(path):
                path.unlink()
                path.write_text("someone else")
            self.assertEqual(path.read_text(), "someone else")

    def test_failed_lock_initialization_removes_owned_file(self):
        real_fdopen = os.fdopen
        class BrokenHandle:
            def __init__(self, fd, *args, **kwargs):
                self.handle = real_fdopen(fd, *args, **kwargs)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.handle.close()
            def write(self, value):
                raise OSError("disk full")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lock"
            with mock.patch.object(newsroom.os, "fdopen", BrokenHandle):
                with self.assertRaises(OSError), newsroom.newsroom_lock(path):
                    pass
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
