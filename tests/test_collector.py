"""Tests for collector.py and the newsroom.py CLI."""

from __future__ import annotations

import gzip
import http.client
import io
import json
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import collector  # noqa: E402
import newsroom  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REAL_SOURCES = ROOT / "sources.json"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def source(name: str, url: str = "https://example.com/feed") -> dict:
    return {"name": name, "url": url, "trusted": False}


def fetch_map(mapping: dict[str, object]):
    """Return a fetch callable that maps URLs to bytes or exceptions."""

    def fetch(url: str) -> bytes:
        result = mapping[url]
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[return-value]

    return fetch


class ParseFeedTests(unittest.TestCase):
    def test_parses_rss(self) -> None:
        items = collector.parse_feed(fixture("rss.xml"), "Example RSS")
        self.assertEqual(len(items), 3)

        first = items[0]
        self.assertEqual(first["title"], "First Item")
        self.assertEqual(first["link"], "https://example.com/first")
        self.assertEqual(first["source"], "Example RSS")
        self.assertEqual(first["summary"], "<p>Hello &amp; welcome</p>")
        self.assertEqual(first["published"], "2021-12-20T15:04:05+00:00")

        second = items[1]
        self.assertEqual(second["title"], "Second Item")
        # -0500 is converted to UTC.
        self.assertEqual(second["published"], "2021-12-20T15:04:05+00:00")

        third = items[2]
        # Missing <link> falls back to the permalink <guid>.
        self.assertEqual(third["link"], "https://example.com/third-guid")
        self.assertIsNone(third["published"])

    def test_parses_rss1(self) -> None:
        items = collector.parse_feed(fixture("rss1.xml"), "Example RDF")
        self.assertEqual(len(items), 1)

        first = items[0]
        self.assertEqual(first["title"], "RDF Item")
        self.assertEqual(first["link"], "https://rdf.example.com/one")
        self.assertEqual(first["summary"], "RDF summary one")
        self.assertEqual(first["published"], "2021-12-20T15:04:05+00:00")

    def test_parses_atom(self) -> None:
        items = collector.parse_feed(fixture("atom.xml"), "Example Atom")
        self.assertEqual(len(items), 2)

        first = items[0]
        self.assertEqual(first["title"], "Atom One")
        # rel="alternate" is preferred over rel="replies".
        self.assertEqual(first["link"], "https://atom.example.com/one")
        self.assertEqual(first["summary"], "Atom summary one")
        self.assertEqual(first["published"], "2021-12-20T15:04:05+00:00")

        second = items[1]
        self.assertEqual(second["link"], "https://atom.example.com/two")
        # Falls back to <updated> and <content>, converting -05:00 to UTC.
        self.assertEqual(second["summary"], "<p>Atom content two</p>")
        self.assertEqual(second["published"], "2021-12-20T15:04:05+00:00")


class CleanLinkTests(unittest.TestCase):
    def test_strips_tracking_and_fragment(self) -> None:
        self.assertEqual(
            collector.clean_link(
                "https://Example.COM/Story?utm_source=rss&utm_medium=feed&id=1#part"
            ),
            "https://example.com/Story?id=1",
        )

    def test_strips_ref_and_fbclid(self) -> None:
        self.assertEqual(
            collector.clean_link("https://example.com/a?fbclid=abc&b=2&ref=home"),
            "https://example.com/a?b=2",
        )

    def test_keeps_non_tracking_order(self) -> None:
        self.assertEqual(
            collector.clean_link("https://example.com/a?b=1&a=2"),
            "https://example.com/a?b=1&a=2",
        )


class CollectTests(unittest.TestCase):
    def setUp(self) -> None:
        # Any attempt to reach the network fails the test loudly.
        patcher = mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("network access in tests"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_deduplicates_by_cleaned_link(self) -> None:
        rss = source("RSS", "https://example.com/rss")
        atom = source("Atom", "https://example.com/atom")
        feeds = [rss, atom]
        fetch = fetch_map(
            {
                rss["url"]: fixture("rss.xml"),
                atom["url"]: fixture("atom.xml"),
            }
        )
        tracking = source("Tracking", "https://example.com/tracking")
        tracking_fetch = fetch_map({tracking["url"]: fixture("rss_tracking.xml")})

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "news.db"
            first = collector.collect(feeds, db, fetch=fetch)
            self.assertEqual(first.new_items, 5)
            self.assertEqual(first.feeds_ok, 2)

            second = collector.collect(feeds, db, fetch=fetch)
            self.assertEqual(second.new_items, 0)
            self.assertEqual(second.feeds_ok, 2)

            connection = sqlite3.connect(db)
            try:
                count = connection.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(count, 5)

            # Only the extra non-tracking item is new.
            third = collector.collect([tracking], db, fetch=tracking_fetch)
            self.assertEqual(third.new_items, 1)
            self.assertEqual(third.feeds_ok, 1)

    def test_skips_broken_feeds_and_keeps_going(self) -> None:
        broken = source("Broken", "https://example.com/broken")
        timeout = source("Timeout", "https://example.com/timeout")
        http_error = source("HTTP", "https://example.com/http")
        not_feed = source("NotFeed", "https://example.com/not-feed")
        rss = source("RSS", "https://example.com/rss")

        fetch = fetch_map(
            {
                broken["url"]: fixture("broken.xml"),
                timeout["url"]: TimeoutError("timed out"),
                http_error["url"]: urllib.error.HTTPError(
                    http_error["url"], 503, "Service Unavailable", {}, io.BytesIO()
                ),
                not_feed["url"]: fixture("not_a_feed.xml"),
                rss["url"]: fixture("rss.xml"),
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "news.db"
            with self.assertLogs("collector", level="WARNING") as logs:
                result = collector.collect(
                    [broken, timeout, http_error, not_feed, rss], db, fetch=fetch
                )

            self.assertEqual(result.new_items, 3)
            self.assertEqual(result.feeds_ok, 1)
            self.assertEqual(len(result.skipped), 4)
            self.assertEqual([name for name, _ in result.skipped],
                             ["Broken", "Timeout", "HTTP", "NotFeed"])

            warnings = [record.getMessage() for record in logs.records]
            for name in ("Broken", "Timeout", "HTTP", "NotFeed"):
                self.assertTrue(
                    any(msg.startswith(f"skipped {name}:") for msg in warnings),
                    f"missing warning for {name}: {warnings}",
                )

    def test_incomplete_read_is_skipped(self) -> None:
        truncated = source("Truncated", "https://example.com/truncated")
        rss = source("RSS", "https://example.com/rss")
        fetch = fetch_map(
            {
                truncated["url"]: http.client.IncompleteRead(b"partial"),
                rss["url"]: fixture("rss.xml"),
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "news.db"
            with self.assertLogs("collector", level="WARNING") as logs:
                result = collector.collect([truncated, rss], db, fetch=fetch)

            self.assertEqual(result.new_items, 3)
            self.assertEqual(result.feeds_ok, 1)
            self.assertEqual([name for name, _ in result.skipped], ["Truncated"])
            self.assertTrue(
                any(
                    record.getMessage().startswith("skipped Truncated:")
                    for record in logs.records
                )
            )

    def test_saves_rss1_item(self) -> None:
        rdf = source("RDF", "https://example.com/rdf")
        fetch = fetch_map({rdf["url"]: fixture("rss1.xml")})

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "news.db"
            result = collector.collect([rdf], db, fetch=fetch)

            self.assertEqual(result.new_items, 1)
            self.assertEqual(result.feeds_ok, 1)

            connection = sqlite3.connect(db)
            try:
                row = connection.execute(
                    "SELECT title, link, source, published, summary FROM items"
                ).fetchone()
            finally:
                connection.close()

        self.assertEqual(
            row,
            (
                "RDF Item",
                "https://rdf.example.com/one",
                "RDF",
                "2021-12-20T15:04:05+00:00",
                "RDF summary one",
            ),
        )

    def test_missing_date_uses_collection_time(self) -> None:
        rss = source("RSS", "https://example.com/rss")
        fetch = fetch_map({rss["url"]: fixture("rss.xml")})
        now = datetime(2026, 12, 21, 19, 34, 16, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "news.db"
            collector.collect([rss], db, fetch=fetch, now=now)

            connection = sqlite3.connect(db)
            try:
                row = connection.execute(
                    "SELECT published FROM items WHERE link = ?",
                    ("https://example.com/third-guid",),
                ).fetchone()
            finally:
                connection.close()

        self.assertEqual(row[0], "2026-12-21T19:34:16+00:00")


class DecodeBodyTests(unittest.TestCase):
    def test_decodes_gzip_by_header(self) -> None:
        payload = b"<rss></rss>"
        self.assertEqual(
            collector.decode_body(gzip.compress(payload), "gzip"), payload
        )

    def test_decodes_gzip_by_magic_bytes(self) -> None:
        payload = b"<rss></rss>"
        self.assertEqual(collector.decode_body(gzip.compress(payload), None), payload)

    def test_plain_passes_through(self) -> None:
        payload = b"<rss></rss>"
        self.assertEqual(collector.decode_body(payload, None), payload)


class LoadSourcesTests(unittest.TestCase):
    def test_real_sources_file_is_valid(self) -> None:
        sources = collector.load_sources(REAL_SOURCES)
        self.assertGreaterEqual(len(sources), 8)
        self.assertLessEqual(len(sources), 12)
        self.assertEqual(len({s["name"] for s in sources}), len(sources))
        self.assertEqual(len({s["url"] for s in sources}), len(sources))
        for entry in sources:
            self.assertTrue(entry["url"].startswith(("http://", "https://")))
            self.assertIsInstance(entry["trusted"], bool)

    def _write(self, directory: Path, data: object) -> Path:
        path = directory / "sources.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_error_cases(self) -> None:
        cases = {
            "missing url": [{"name": "A"}],
            "non-http url": [{"name": "A", "url": "ftp://example.com/feed"}],
            "duplicate name": [
                {"name": "A", "url": "https://example.com/1"},
                {"name": "A", "url": "https://example.com/2"},
            ],
            "duplicate url": [
                {"name": "A", "url": "https://example.com/1"},
                {"name": "B", "url": "https://example.com/1"},
            ],
            "non-bool trusted": [
                {"name": "A", "url": "https://example.com/1", "trusted": "yes"}
            ],
            "empty list": [],
        }
        for label, data in cases.items():
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    path = self._write(Path(tmp), data)
                    with self.assertRaises(collector.SourceError):
                        collector.load_sources(path)


class CliTests(unittest.TestCase):
    def test_collect_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sources_path = tmp_path / "sources.json"
            sources_path.write_text(
                json.dumps([{"name": "RSS", "url": "https://example.com/rss"}]),
                encoding="utf-8",
            )
            db = tmp_path / "news.db"

            with mock.patch.object(collector, "fetch_feed", return_value=fixture("rss.xml")):
                with mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                    exit_code = newsroom.main(
                        ["collect", "--sources", str(sources_path), "--db", str(db)]
                    )

            self.assertEqual(exit_code, 0)
            self.assertEqual(
                stdout.getvalue().strip(),
                "collect: 3 new items from 1 feeds (0 skipped)",
            )

    def test_invalid_sources_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sources_path = Path(tmp) / "sources.json"
            sources_path.write_text("{not json", encoding="utf-8")
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                exit_code = newsroom.main(
                    ["collect", "--sources", str(sources_path), "--db", str(Path(tmp) / "n.db")]
                )
            self.assertEqual(exit_code, 2)


if __name__ == "__main__":
    unittest.main()
