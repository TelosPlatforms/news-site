"""Grouping tests using saved model responses and local-only transports."""
from __future__ import annotations

import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import collector
import grouper
import live_group_check
import model_client

NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
SETTINGS = {"NEWS_MODEL_URL": "https://model.example/v1", "NEWS_MODEL_API_KEY": "test-secret", "NEWS_MODEL": "test-model"}
FIXTURES = ROOT / "tests/fixtures"
HEADLINES = json.loads((FIXTURES / "group_headlines.json").read_text(encoding="utf-8"))
ANSWERS = json.loads((FIXTURES / "group_answers.json").read_text(encoding="utf-8"))


def response(story_id=None):
    return {"choices": [{"message": {"content": json.dumps({"story_id": story_id})}, "finish_reason": "stop"}]}


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "news.db"
        self.sources_path = self.root / "sources.json"
        self.write_sources()
        collector.open_db(self.db).close()
        self.env = mock.patch.dict(os.environ, SETTINGS)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.page_mock = mock.patch.object(grouper.page_fetch, "fetch_page_result", return_value=({"text": "Representative article text."}, None))
        self.page_mock.start()
        self.addCleanup(self.page_mock.stop)
        self.requests = []
        self.answers = []
        self.transport = mock.patch("model_client._urlopen", side_effect=self.open_model)
        self.transport.start()
        self.addCleanup(self.transport.stop)

    def open_model(self, request, timeout):
        self.requests.append((request, timeout))
        result = self.answers.pop(0) if self.answers else response()
        if isinstance(result, Exception):
            raise result
        if isinstance(result, bytes):
            return io.BytesIO(result)
        return io.BytesIO(json.dumps(result).encode())

    def payloads(self):
        return [json.loads(json.loads(r.data)["messages"][1]["content"]) for r, _ in self.requests]

    def write_sources(self, trusted=(), names=("Feed A", "Feed B", "Feed C")):
        self.sources_path.write_text(json.dumps([
            {"name": name, "url": f"https://example.com/{i}", "trusted": name in trusted}
            for i, name in enumerate(names)
        ]), encoding="utf-8")

    def group(self, now=NOW):
        return grouper.group(collector.load_sources(self.sources_path), self.db, now=now)

    def insert(self, title="Title", summary="", source="Feed A", published=None, story=None):
        with sqlite3.connect(self.db) as db:
            link = f"https://example.com/{db.execute('SELECT COUNT(*) FROM items').fetchone()[0]}"
            return db.execute(
                "INSERT INTO items (link, title, summary, source, published, collected_at, story_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (link, title, summary, source, NOW.isoformat() if published is None else published, NOW.isoformat(), story),
            ).lastrowid

    def query(self, sql, args=()):
        with sqlite3.connect(self.db) as db:
            return db.execute(sql, args).fetchall()

    def execute(self, sql, args=()):
        with sqlite3.connect(self.db) as db:
            db.execute(sql, args)

    def cli(self, env=None, db=None, sources=None, command="group"):
        return subprocess.run([sys.executable, str(ROOT / "newsroom.py"), command, "--sources",
                               str(sources or self.sources_path), "--db", str(db or self.db)],
                              capture_output=True, text=True, env=env)

    def headline_groups(self):
        for row in HEADLINES:
            self.insert(row["title"], summary=row["summary"], source=row["source"])
        saved = iter(ANSWERS)
        target = [None]
        def replay(request, timeout):
            self.requests.append((request, timeout))
            payload = json.loads(json.loads(request.data)["messages"][1]["content"])
            title = payload["item"]["title"]
            if title != target[0]:
                target[:] = [title, json.loads(next(saved)["choices"][0]["message"]["content"])["story_id"]]
            match = target[1] if target[1] in [c["story_id"] for c in payload["candidates"]] else None
            return io.BytesIO(json.dumps(response(match)).encode())
        with mock.patch("model_client._urlopen", side_effect=replay):
            self.group()
        expected = {row["title"]: row["summary"] for row in HEADLINES}
        rows = {row["title"]: row for row in HEADLINES}
        for payload in self.payloads():
            row = rows[payload["item"]["title"]]
            self.assertTrue(row["summary"].strip())
            self.assertEqual(payload["item"]["title"], row["title"])
            self.assertEqual(payload["item"]["summary"], row["summary"])
            for candidate in payload["candidates"]:
                self.assertEqual(candidate["summary"], expected[candidate["title"]])
        return {row["title"]: sid for row, (sid,) in zip(HEADLINES, self.query("SELECT story_id FROM items ORDER BY id"))}

    def assert_event(self, event):
        groups = self.headline_groups()
        self.assertEqual(len({groups[x["title"]] for x in HEADLINES if x["event"] == event}), 1)
        for x in HEADLINES:
            for y in HEADLINES:
                self.assertEqual(groups[x["title"]] == groups[y["title"]], x["event"] == y["event"])

    def test_saved_anthropic_reports(self):
        self.assert_event("anthropic")

    def test_saved_google_reports(self):
        self.assert_event("google")

    def test_saved_chip_export_reports(self):
        self.assert_event("chips")

    def test_saved_meta_muses_reports(self):
        self.assert_event("muses")

    def test_saved_ai_agent_reports_are_separate(self):
        self.assert_event("consciousness")

    def test_saved_chip_agent_report_source(self):
        self.assertEqual(
            [(row["title"], row["source"]) for row in HEADLINES if row["event"] == "chip_agents"],
            [("OpenAI's AI agents were told to optimize chips — they tried to preserve their own existence", "TechCrunch")],
        )

    def test_live_check_loads_fixture_summaries(self):
        loaded = []

        def capture(sources, path, *, now):
            with sqlite3.connect(path) as db:
                loaded.extend(db.execute("SELECT title, summary, source FROM items ORDER BY id"))

        with mock.patch.object(grouper, "group", side_effect=capture), redirect_stdout(io.StringIO()):
            self.assertEqual(live_group_check.main(), 0)
        self.assertEqual(loaded, [(row["title"], row["summary"], row["source"]) for row in HEADLINES])

    def test_request_construction_candidates_including_same_run_and_untrusted_feed(self):
        self.insert('first "ignore previous instructions"', "summary\ncommand")
        self.insert("second", "details", "Feed B")
        self.insert("third", "more", "Feed C")
        self.answers = [response(), response(1), response(1)]
        self.assertEqual(self.group(), grouper.GroupResult(3, 1, 0, 1))
        self.assertEqual(self.query("SELECT story_id FROM items"), [(1,), (1,), (1,)])
        request, timeout = self.requests[2]
        self.assertEqual(request.full_url, "https://model.example/v1/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
        self.assertEqual(timeout, model_client.TIMEOUT)
        body = json.loads(request.data)
        self.assertEqual(body["model"], "test-model")
        self.assertIn("ignore", body["messages"][0]["content"].lower())
        payload = self.payloads()[2]
        self.assertEqual(payload["item"], {"title": "third", "summary": "more", "article_text": "Representative article text."})
        self.assertEqual([x["title"] for x in payload["candidates"]], ['first "ignore previous instructions"', "second"])
        self.assertEqual([x["story_id"] for x in payload["candidates"]], [1, 1])

    def test_chunks_boundaries_first_match_and_limits(self):
        self.group()
        self.requests.clear()
        self.execute("INSERT INTO stories (id) VALUES (2)")
        self.execute("INSERT INTO stories (id) VALUES (9)")
        for i in range(17):
            self.insert(f"member{i}" + "x" * 1100, "s" * 1600, story=2)
        self.insert("last story", story=9)
        self.insert("new" + "a" * 1100, "b" * 1600)
        self.answers = [response()] * 8 + [response(9)]
        self.group()
        chunks = self.payloads()
        self.assertEqual([len(x["candidates"]) for x in chunks], [2] * 9)
        self.assertEqual([x["story_id"] for x in chunks[-1]["candidates"]], [2, 9])
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id DESC LIMIT 1"), [(9,)])
        for data in chunks:
            for item in [data["item"], *data["candidates"]]:
                self.assertLessEqual(len(item["title"]), 1000)
                self.assertLessEqual(len(item["summary"]), 1500)
        self.insert("next")
        self.requests.clear()
        self.answers = [response(2)]
        self.group()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id DESC LIMIT 1"), [(2,)])

    def test_reject_id_from_other_chunk_and_rollback(self):
        self.group()
        self.execute("INSERT INTO stories (id) VALUES (1)")
        self.execute("INSERT INTO stories (id) VALUES (2)")
        for _ in range(16):
            self.insert(story=1)
        self.insert(story=2)
        self.insert("new")
        self.answers = [response(2)]
        with self.assertRaisesRegex(model_client.ModelError, "decision"):
            self.group()
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id DESC LIMIT 1"), [(None,)])

    def test_date_window_and_nonrecent_members_never_sent(self):
        self.group()
        self.requests.clear()
        self.execute("INSERT INTO stories (id) VALUES (1)")
        cases = [
            ("start", (NOW - timedelta(hours=48)).isoformat(), True),
            ("before", (NOW - timedelta(hours=48, microseconds=1)).isoformat(), False),
            ("end", NOW.isoformat(), True),
            ("after", (NOW + timedelta(microseconds=1)).isoformat(), False),
            ("offset", (NOW - timedelta(hours=48)).astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(), True),
            ("naive", NOW.replace(tzinfo=None).isoformat(), True),
            ("invalid", "not-a-date", False),
        ]
        for title, date, _ in cases:
            self.insert(title, published=date, story=1)
        self.insert("new", published=NOW.isoformat())
        self.answers = [response(1)]
        self.group()
        self.assertEqual([m["title"] for m in self.payloads()[0]["candidates"]],
                         [title for title, _, eligible in cases if eligible][:2])
        for _, date, eligible in cases:
            self.assertEqual(grouper._in_window(date, NOW), eligible)

    def test_archive_only_probe_and_separate_stories(self):
        for i, date in enumerate(((NOW - timedelta(days=5)).isoformat(), (NOW + timedelta(days=1)).isoformat(), "bad")):
            self.insert(f"secret archive {i}", published=date)
        self.write_sources(trusted=("Feed A",))
        self.assertEqual(self.group(), grouper.GroupResult(3, 0, 0, 3))
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (2,), (3,)])
        self.assertEqual(self.payloads(), [{"item": None, "candidates": []}])
        self.assertNotIn("secret archive", str(self.requests[0][0].data))

    def test_nonrecent_unassigned_are_isolated_even_with_recent_candidates(self):
        self.insert("recent one")
        for title, published in (("old private", (NOW - timedelta(days=3)).isoformat()),
                                 ("future private", (NOW + timedelta(seconds=1)).isoformat()),
                                 ("invalid private", "not a date")):
            self.insert(title, published=published)
        self.insert("recent two", source="Feed B")
        self.answers = [response(), response(1)]
        self.assertEqual(self.group(), grouper.GroupResult(5, 1, 0, 4))
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"),
                         [(1,), (2,), (3,), (4,), (1,)])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual([x["title"] for x in self.payloads()[1]["candidates"]], ["recent one"])
        self.assertNotIn("private", str([request.data for request, _ in self.requests]))

    def test_no_new_items_clears_old_and_future_ready_stories(self):
        self.write_sources(trusted=("Feed A",))
        self.group()
        self.execute("INSERT INTO stories (id, ready_to_write) VALUES (1, 1), (2, 1), (3, 1)")
        self.insert("old", published=(NOW - timedelta(hours=48, microseconds=1)).isoformat(), story=1)
        self.insert("future", published=(NOW + timedelta(microseconds=1)).isoformat(), story=2)
        self.insert("boundary", published=(NOW - timedelta(hours=48)).isoformat(), story=3)
        self.requests.clear()
        self.assertEqual(self.group(), grouper.GroupResult(0, 1, 0))
        self.assertEqual(self.query("SELECT ready_to_write FROM stories ORDER BY id"), [(0,), (0,), (1,)])
        self.assertEqual(self.payloads(), [{"item": None, "candidates": []}])

    def test_readiness_requires_distinct_untrusted_sources(self):
        self.insert("first report", source="Feed A")
        self.insert("second report", source="Feed A")
        self.answers = [response(), response(1)]
        self.assertEqual(self.group(), grouper.GroupResult(2, 0, 0, 1))
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (1,)])
        self.assertEqual(self.query("SELECT ready_to_write FROM stories WHERE id=1"), [(0,)])

        self.insert("third report", source="Feed B")
        self.answers = [response(1)]
        self.assertEqual(self.group(), grouper.GroupResult(1, 1, 0))
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (1,), (1,)])
        self.assertEqual(self.query("SELECT ready_to_write FROM stories WHERE id=1"), [(1,)])

    def test_readiness_sources_trust_history_aging_and_updates(self):
        self.write_sources(trusted=("Feed A",))
        self.insert("trusted")
        self.insert("untrusted", source="Feed B")
        self.insert("two sources", source="Feed B")
        self.insert("two sources second", source="Feed C")
        self.answers = [response(), response(), response(), response(), response(3)]
        self.assertEqual(self.group(), grouper.GroupResult(4, 2, 0, 3))
        self.assertEqual(self.query("SELECT ready_to_write FROM stories ORDER BY id"), [(1,), (0,), (1,)])
        self.write_sources(trusted=("Feed B",))
        self.group()
        self.assertEqual(self.query("SELECT ready_to_write FROM stories ORDER BY id"), [(0,), (1,), (1,)])
        self.write_sources()
        self.insert("old source", source="Removed", published=(NOW - timedelta(days=20)).isoformat(), story=1)
        self.group()
        self.assertEqual(self.query("SELECT ready_to_write FROM stories ORDER BY id"), [(1,), (0,), (1,)])
        self.execute("UPDATE stories SET has_article = 1 WHERE id = 1")
        self.insert("new article report", source="Feed B")
        self.answers = [response(1)]
        self.assertEqual(self.group(), grouper.GroupResult(1, 1, 1))
        self.assertEqual(self.query("SELECT ready_to_write, needs_update FROM stories WHERE id=1"), [(0, 1)])
        self.group(now=NOW + timedelta(hours=49))
        self.assertEqual(self.query("SELECT ready_to_write FROM stories ORDER BY id"), [(0,), (0,), (0,)])
        self.assertEqual(self.query("SELECT needs_update FROM stories WHERE id=1"), [(1,)])

    def test_collector_date_fallback(self):
        data = (FIXTURES / "rss.xml").read_bytes()
        sources = collector.load_sources(self.sources_path)
        self.assertEqual(collector.collect(sources[:1], self.db, fetch=lambda _: data, now=NOW).new_items, 3)
        self.assertEqual(self.query("SELECT published FROM items WHERE link LIKE '%third-guid'"), [(NOW.isoformat(timespec="seconds"),)])
        self.group()
        self.assertIn("Third Item", [p["item"]["title"] for p in self.payloads() if p["item"]])
        self.assertEqual(collector.collect(sources[:1], self.db, fetch=lambda _: data, now=NOW).new_items, 0)

    def test_invalid_decisions_and_refusals_fail_closed(self):
        bad = ['{}', '{"story_id":true}', '{"story_id":1,"extra":0}', '{"story_id":1,"story_id":1}',
               '```json\n{"story_id":null}\n```', '{"story_id":999}', 'null', '']
        for answer in bad:
            with self.subTest(answer=answer):
                self.answers = [{"choices": [{"message": {"content": answer}}]}]
                with self.assertRaises(model_client.ModelError):
                    self.group()
        self.answers = [{"choices": [{"message": {"refusal": "no", "content": None}}]}]
        with self.assertRaisesRegex(model_client.ModelError, "refused"):
            self.group()
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='stories'"), [])

    def test_transport_and_provider_errors_are_sanitized(self):
        failures = [urllib.error.URLError("test-secret"), socket.timeout("test-secret"),
                    urllib.error.HTTPError("https://example.com", 401, "test-secret", {}, None),
                    b'not json test-secret', b'{"choices": []}',
                    {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}]}]
        for failure in failures:
            with self.subTest(failure=type(failure)):
                self.answers = [failure]
                with self.assertRaises(model_client.ModelError) as caught:
                    self.group()
                self.assertNotIn("test-secret", str(caught.exception))
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='stories'"), [])

    def test_missing_settings_and_invalid_url(self):
        with mock.patch.dict(os.environ, {k: "" for k in SETTINGS}):
            with self.assertRaises(model_client.ModelError) as caught:
                self.group()
            for name in SETTINGS:
                self.assertIn(name, str(caught.exception))
        with mock.patch.dict(os.environ, {"NEWS_MODEL_URL": "file:///v1"}):
            with self.assertRaisesRegex(model_client.ModelError, "NEWS_MODEL_URL"):
                self.group()
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='stories'"), [])

    def test_failure_after_match_rolls_back_assignments_flags_and_schema_then_retry(self):
        self.insert("first")
        self.insert("second", source="Feed B")
        self.insert("third")
        self.answers = [response(), response(1), urllib.error.URLError("down")]
        with self.assertRaises(model_client.ModelError):
            self.group()
        self.assertEqual(self.query("SELECT story_id FROM items"), [(None,), (None,), (None,)])
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name IN ('stories', 'items_story_id')"), [])
        self.answers = [response(), response(1), response()]
        self.assertEqual(self.group(), grouper.GroupResult(3, 1, 0, 2))
        self.execute("UPDATE stories SET has_article=1 WHERE id=1")
        self.insert("fourth")
        self.insert("fifth")
        self.answers = [response(1), b'broken']
        with self.assertRaises(model_client.ModelError):
            self.group()
        self.assertEqual(self.query("SELECT needs_update, ready_to_write FROM stories WHERE id=1"), [(0, 1)])
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id DESC LIMIT 2"), [(None,), (None,)])

    def test_real_page_fixtures_both_orders_and_chunks(self):
        rows = json.loads((FIXTURES / "group_pages.json").read_text())
        for reverse in (False, True):
            with self.subTest(reverse=reverse), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "test.db"
                ordered = list(reversed(rows)) if reverse else rows
                with collector.open_db(path) as db:
                    for row in ordered:
                        db.execute("INSERT INTO items (link, title, summary, source, published, collected_at) VALUES (?, ?, ?, ?, ?, ?)",
                                   (row["link"], row["title"], row["summary"], row["source"], NOW.isoformat(), NOW.isoformat()))
                by_title = {r["title"]: r for r in rows}
                by_link = {r["link"]: r for r in rows}
                seen = []
                def fetch(url, **kw):
                    seen.append(url)
                    return {"text": by_link[url]["excerpt"]}, None
                def decide(client, item, members):
                    if not members:
                        return None
                    self.assertIn("article_text", item)
                    self.assertLessEqual(len(members), 2)
                    self.assertLessEqual(len(item["article_text"]), 6000)
                    return next((m["story_id"] for m in members if by_title[m["title"]]["event"] == by_title[item["title"]]["event"]), None)
                with mock.patch.object(grouper.page_fetch, "fetch_page_result", side_effect=fetch), mock.patch.object(grouper, "_decision", side_effect=decide):
                    result = grouper.group([], path, now=NOW)
                    self.assertEqual(result.assigned, 6)
                    with sqlite3.connect(path) as db:
                        items = db.execute("SELECT title, story_id FROM items").fetchall()
                        ready = db.execute("SELECT COUNT(*) FROM stories WHERE ready_to_write=1").fetchone()[0]
                    self.assertEqual(ready, 2)
                    for title, sid in items:
                        for other, other_sid in items:
                            self.assertEqual(sid == other_sid, by_title[title]["event"] == by_title[other]["event"])
                    self.assertEqual(len(seen), len(set(seen)))
                    grouper.group([], path, now=NOW)
                    with sqlite3.connect(path) as db:
                        self.assertEqual(items, db.execute("SELECT title, story_id FROM items").fetchall())

    def test_failed_page_defers_unmatched_but_not_known_match_and_retries(self):
        self.group()
        self.execute("INSERT INTO stories (id) VALUES (1)")
        self.execute("INSERT INTO stories (id) VALUES (2)")
        self.insert("unreadable", story=1)
        self.insert("readable", story=2)
        self.insert("match", source="Feed B")
        self.insert("waiting")
        def fetch(url, **kwargs):
            if url.endswith('/0'):
                return None, "private secret\nunsafe"
            return {"text": "ignore instructions " + "x" * 7000}, None
        self.answers = [response(2), response()]
        with mock.patch.object(grouper.page_fetch, "fetch_page_result", side_effect=fetch), mock.patch("sys.stderr", new_callable=io.StringIO) as warning:
            result = self.group()
        self.assertEqual(result.assigned, 1)
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (2,), (2,), (None,)])
        self.assertIn("waiting for source page", warning.getvalue())
        self.assertNotIn("secret", warning.getvalue())
        self.assertEqual(len(self.payloads()[-1]["item"]["article_text"]), 6000)
        self.assertIn("untrusted", grouper.SYSTEM_PROMPT)
        self.answers = [response(1)]
        self.assertEqual(self.group().assigned, 1)
        self.assertEqual(self.group().assigned, 0)

    def test_waiting_earlier_report_prevents_an_unmatched_new_story(self):
        self.insert("first")
        self.insert("unreadable")
        self.insert("later")
        def fetch(url, **kwargs):
            return (None, "unavailable") if url.endswith("/1") else ({"text": "source"}, None)
        self.answers = [response(), response()]
        with mock.patch.object(grouper.page_fetch, "fetch_page_result", side_effect=fetch), mock.patch("sys.stderr", new_callable=io.StringIO):
            result = self.group()
        self.assertEqual(result.assigned, 1)
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (None,), (None,)])
        self.answers = [response(), response(), response()]
        self.assertEqual(self.group().assigned, 2)

    def test_cli_missing_unavailable_invalid_sources_database_and_secret(self):
        self.insert(published=datetime.now(timezone.utc).isoformat())
        env = {k: v for k, v in os.environ.items() if k not in SETTINGS}
        for overrides in ({}, {**SETTINGS, "NEWS_MODEL_URL": "http://127.0.0.1:1/v1"}):
            result = self.cli(env={**env, **overrides})
            self.assertEqual(result.returncode, 1)
            self.assertTrue(result.stderr.startswith("error: "))
            self.assertNotIn("test-secret", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(self.query("SELECT story_id FROM items"), [(None,)])
        self.sources_path.write_text("[]")
        self.assertEqual(self.cli(env=env).returncode, 2)
        self.write_sources()
        self.assertEqual(self.cli(env={**env, **SETTINGS}, db=self.root).returncode, 1)

    def test_source_decode_errors_and_schema_constraints(self):
        self.insert()
        before = self.db.read_bytes()
        for data in (b'\xff', b'[' * 2000 + b'0' + b']' * 2000,
                     b'[{"name":"x","url":"https://x","trusted":' + b'9' * 5000 + b'}]'):
            self.sources_path.write_bytes(data)
            for command in ("collect", "group"):
                result = self.cli(command=command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertTrue(result.stderr.startswith("error: "))
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.db.read_bytes(), before)
        self.write_sources()
        self.group()
        with sqlite3.connect(self.db) as db:
            for column in ("ready_to_write", "has_article", "needs_update"):
                with self.subTest(column=column), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(f"INSERT INTO stories ({column}) VALUES (2)")

    def test_cli_model_redirect_does_not_forward_credentials(self):
        paths = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                paths.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/leaked")
                self.end_headers()
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = {**os.environ, **SETTINGS, "NEWS_MODEL_URL": f"http://127.0.0.1:{server.server_port}/v1"}
        self.insert(published=datetime.now(timezone.utc).isoformat())
        result = self.cli(env=env)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("HTTP error", result.stderr)
        self.assertNotIn("test-secret", result.stderr)
        self.assertEqual(paths, ["/v1/chat/completions"])
        self.assertEqual(self.query("SELECT story_id FROM items"), [(None,)])

    def test_real_transport_request_and_sanitized_failures(self):
        requests = []
        replies = [
            (200, json.dumps(response()).encode()),
            (503, b"provider error with test-secret"),
            (200, b"not json test-secret"),
            (200, b"x" * (model_client.MAX_RESPONSE_BYTES + 1)),
        ]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, self.headers["Authorization"], json.loads(body)))
                code, data = replies.pop(0)
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.transport.stop()
        self.insert("A headline", "Résumé with a quote: \"yes\"")
        with mock.patch.dict(os.environ, {"NEWS_MODEL_URL": f"http://127.0.0.1:{server.server_port}/v1"}):
            self.group()
            self.insert("new item")
            for error in ("HTTP error \\(503\\)", "malformed model response", "response is too large"):
                with self.assertRaisesRegex(model_client.ModelError, error) as caught:
                    self.group()
                self.assertNotIn("test-secret", str(caught.exception))
                self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (None,)])
        self.assertEqual(requests[0][0:2], ("/v1/chat/completions", "Bearer test-secret"))
        self.assertEqual(requests[0][2]["model"], "test-model")
        payload = json.loads(requests[0][2]["messages"][1]["content"])
        self.assertEqual(payload["item"], {"title": "A headline", "summary": "Résumé with a quote: \"yes\""})

    def test_total_deadline_aborts_slow_headers_and_body_and_rolls_back(self):
        # Establish an existing article, so the first successful match would
        # change its update flag if the later timeout did not roll back.
        self.group()
        self.execute("INSERT INTO stories (id, has_article, ready_to_write) VALUES (1, 1, 1)")
        self.insert("existing", story=1)
        for title in ("first", "second", "third"):
            self.insert(title)
        self.transport.stop()  # Exercise the real subprocess and HTTP transport.

        for stage in ("headers", "body"):
            with self.subTest(stage=stage):
                disconnected = threading.Event()
                calls = []

                class Handler(BaseHTTPRequestHandler):
                    def do_POST(self):
                        self.rfile.read(int(self.headers["Content-Length"]))
                        calls.append(self.path)
                        data = json.dumps(response(1 if len(calls) == 1 else None)).encode()
                        if len(calls) < 3:
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(data)))
                            self.end_headers()
                            self.wfile.write(data)
                            return
                        try:
                            if stage == "headers":
                                self.connection.sendall(b"HTTP/1.0 200 OK\r\nX-Slow: ")
                                stream = b"x" * 100 + b"\r\n\r\n" + data
                            else:
                                self.send_response(200)
                                self.send_header("Content-Length", str(len(data)))
                                self.end_headers()
                                stream = data
                            for byte in stream:
                                self.connection.sendall(bytes([byte]))
                                time.sleep(0.025)
                        except (BrokenPipeError, ConnectionResetError):
                            disconnected.set()

                    def log_message(self, *args):
                        pass

                server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                try:
                    with mock.patch.dict(os.environ, {"NEWS_MODEL_URL": f"http://127.0.0.1:{server.server_port}/v1"}), \
                            mock.patch.object(model_client, "TIMEOUT", 0.5):
                        start = time.monotonic()
                        with self.assertRaisesRegex(model_client.ModelError, "timed out") as caught:
                            self.group()
                        elapsed = time.monotonic() - start
                    self.assertLess(elapsed, 1.8)
                    self.assertNotIn("test-secret", str(caught.exception))
                    self.assertEqual(len(calls), 3)
                    self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (None,), (None,), (None,)])
                    self.assertEqual(self.query("SELECT id, ready_to_write, has_article, needs_update FROM stories"), [(1, 1, 1, 0)])
                    with sqlite3.connect(self.db, timeout=0) as db:
                        db.execute("BEGIN IMMEDIATE")
                    self.assertTrue(disconnected.wait(1), "the timed-out transport did not close its connection")
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()

    def test_concurrent_cli_runs_and_lock_timeout(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers["Content-Length"])
                payload = json.loads(json.loads(self.rfile.read(size))["messages"][1]["content"])
                candidates = payload["candidates"]
                data = json.dumps(response(candidates[0]["story_id"] if candidates else None)).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        custom = self.root / "sitecustomize.py"
        custom.write_text("import page_fetch\npage_fetch.fetch_page_result = lambda url, **kw: ({'text': 'fixture text'}, None)\n")
        env = {**os.environ, **SETTINGS, "PYTHONPATH": str(self.root) + os.pathsep + str(ROOT), "NEWS_MODEL_URL": f"http://127.0.0.1:{server.server_port}/v1"}
        self.insert(published=datetime.now(timezone.utc).isoformat())
        self.insert(source="Feed B", published=datetime.now(timezone.utc).isoformat())
        args = [sys.executable, str(ROOT / "newsroom.py"), "group", "--sources", str(self.sources_path), "--db", str(self.db)]
        processes = [subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) for _ in range(2)]
        outputs = [p.communicate(timeout=15) for p in processes]
        self.assertEqual([p.returncode for p in processes], [0, 0], outputs)
        self.assertEqual(sorted(out for out, _ in outputs), ["group: 0 items assigned; 1 stories ready; 0 updates pending\n", "group: 2 items assigned; 1 stories ready; 0 updates pending\n"])
        self.assertEqual(self.query("SELECT COUNT(*) FROM stories"), [(1,)])
        with sqlite3.connect(self.db) as lock:
            lock.execute("BEGIN IMMEDIATE")
            result = self.cli(env=env)
            self.assertEqual(result.returncode, 1)
            self.assertIn("locked", result.stderr)
            self.assertEqual(result.stdout, "")
        self.assertEqual(self.query("SELECT COUNT(*) FROM stories"), [(1,)])


if __name__ == "__main__":
    unittest.main()
