"""Front-page tests for the checked-digest contract."""
import sqlite3
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import build
import collector
import fact_check
import grouper
import writer


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dbpath = self.root / "news.db"
        collector.open_db(self.dbpath).close()
        with sqlite3.connect(self.dbpath) as db:
            db.execute("CREATE TABLE stories (id INTEGER PRIMARY KEY, ready_to_write INTEGER DEFAULT 0, "
                       "has_article INTEGER DEFAULT 1, needs_update INTEGER DEFAULT 0)")
        writer.open_database(self.dbpath).close()
        self.out = self.root / "site" / "index.html"

    def add(self, sid, title, published):
        path = self.root / f"{sid}.md"
        source = {"source": "Source", "link": f"https://example.com/{sid}"}
        content = writer.render(title, " ".join(["fact"] * 196), [source], "2026-01-01", None)
        content = content.replace(b"status: draft", b"status: published")
        path.write_bytes(content)
        with sqlite3.connect(self.dbpath) as db:
            db.execute("INSERT INTO stories(id) VALUES (?)", (sid,))
            db.execute("INSERT INTO article_mapping VALUES (?, ?, ?)", (sid, str(path), "2026-01-01"))
            db.execute("INSERT INTO article_checks VALUES (?, 'published', ?, 1)", (sid, writer.digest(content)))
            db.execute("INSERT INTO items(link,title,source,published,collected_at,story_id) VALUES (?,?,?,?,?,?)",
                       (source["link"], title, "Source", published, published, sid))
        return path

    def page(self):
        self.assertEqual(build.main(["--db", str(self.dbpath), "--out", str(self.out)]), 0)
        return self.out.read_text()

    def test_checked_order_escaping_and_responsive(self):
        self.add(1, "Old", "2026-01-01T00:00:00Z")
        self.add(2, "<script>Newest</script>", "2026-03-01T00:00:00Z")
        page = self.page()
        self.assertLess(page.index("&lt;script&gt;Newest"), page.index("Old"))
        self.assertNotIn("<script>", page)
        self.assertEqual(page.count("<article"), 2)
        self.assertIn('href="https://example.com/2"', page)
        self.assertIn('name="viewport"', page)
        self.assertNotIn("1 source", page)
        self.assertNotIn("2 sources", page)
        self.assertLess(page.index("<p>fact"), page.index("<h3>Sources</h3>"))

    def test_front_page_includes_every_checked_story_beyond_rss_limit(self):
        for sid in range(1, 32):
            self.add(sid, f"Article {sid:02d}", f"2026-01-{sid:02d}T00:00:00Z")
        page = self.page()
        self.assertEqual(page.count("<article"), 31)
        self.assertLess(page.index("Article 31"), page.index("Article 01"))
        self.assertIn('href="articles/1.html"', page)
        rss = ET.parse(self.out.parent / "feed.xml")
        self.assertEqual(len(rss.findall("./channel/item")), 30)

    def test_headline_navigation_precedes_full_stories(self):
        for sid in range(1, 5):
            self.add(sid, f"Story {sid}", f"2026-01-0{sid}T00:00:00Z")
        page = self.page()
        nav = page[page.index('<nav aria-label="Headlines">'):page.index("</nav>")]
        self.assertEqual([nav.index(f"Story {sid}") for sid in (4, 3, 2, 1)],
                         sorted(nav.index(f"Story {sid}") for sid in (4, 3, 2, 1)))
        for sid in range(1, 5):
            self.assertIn(f'href="#story-{sid}"', nav)
            self.assertIn(f'<article id="story-{sid}">', page)
        self.assertLess(page.index("Story 1"), page.index("<p>fact"))

    def test_changed_missing_pending_and_hand_published_are_excluded(self):
        path = self.add(1, "Checked", "2026-01-01T00:00:00Z")
        self.assertIn("Checked", self.page())
        original = path.read_bytes()
        path.write_bytes(original + b" unchecked")
        self.assertNotIn("Checked", self.page())
        path.write_bytes(original)
        with sqlite3.connect(self.dbpath) as db:
            db.execute("INSERT INTO pending_writes VALUES (1, ?, '2026-01-01', X'00', NULL, '[]')", (str(path),))
        self.assertNotIn("Checked", self.page())
        with sqlite3.connect(self.dbpath) as db:
            db.execute("DELETE FROM pending_writes")
            db.execute("DELETE FROM article_checks")
        self.assertNotIn("Checked", self.page())
        path.unlink()
        self.assertIn("No checked articles", self.page())

    def test_article_pages_and_feed_withdraw_held_or_edited_stories(self):
        path = self.add(1, "First", "2026-01-01T00:00:00Z")
        self.add(2, "Second", "2026-02-01T00:00:00Z")
        page = self.page()
        self.assertIn("articles/1.html", page)
        self.assertIn("articles/2.html", page)
        self.assertIn('href="https://example.com/1"', (self.out.parent / "articles/1.html").read_text())
        rss = ET.parse(self.out.parent / "feed.xml")
        self.assertEqual([x.findtext("title") for x in rss.findall("./channel/item")], ["Second", "First"])
        path.write_bytes(path.read_bytes() + b" edited")
        self.page()
        self.assertFalse((self.out.parent / "articles/1.html").exists())
        self.assertTrue((self.out.parent / "articles/2.html").exists())
        rss = ET.parse(self.out.parent / "feed.xml")
        self.assertEqual([x.findtext("title") for x in rss.findall("./channel/item")], ["Second"])

    def test_source_date_is_consistent_on_index_article_and_rss(self):
        self.add(1, "Earlier news", "2026-12-22T15:30:00Z")
        page = self.page()
        article = (self.out.parent / "articles/1.html").read_text()
        expected = 'Source published <time datetime="2026-12-22T15:30:00+00:00">2026-12-22 15:30 UTC</time>'
        self.assertIn(expected, page)
        self.assertIn(expected, article)
        self.assertNotIn('>2026-01-01</time>', article)  # draft creation date
        self.assertEqual(ET.parse(self.out.parent / "feed.xml").findtext("./channel/item/pubDate"),
                         "Tue, 22 Dec 2026 15:30:00 GMT")

    def test_missing_source_date_is_labeled_and_not_invented_for_rss(self):
        self.add(1, "Unknown date", "not a date")
        self.assertIn("Source publication date unavailable", self.page())
        self.assertIn("Source publication date unavailable", (self.out.parent / "articles/1.html").read_text())
        self.assertIsNone(ET.parse(self.out.parent / "feed.xml").find("./channel/item/pubDate"))

    def test_old_checker_passes_are_invalidated_on_policy_migration(self):
        self.add(1, "Old policy", "2026-01-01T00:00:00Z")
        with sqlite3.connect(self.dbpath) as db:
            db.execute("UPDATE checker_policy SET version=5")
        self.assertNotIn("Old policy", self.page())
        with sqlite3.connect(self.dbpath) as db:
            self.assertEqual(db.execute("SELECT verdict, digest, ever_published FROM article_checks").fetchone(),
                             ("checking", "", 1))
        self.assertNotIn("Old policy", self.page())

    def test_renderer_and_manifest_recovery_safety(self):
        self.assertIn("&lt;script&gt;", build.markdown('A <script>bad</script>.'))
        self.assertNotIn('href="javascript:', build.markdown('[bad](javascript:alert)'))
        self.assertEqual(build.teaser("Dr. Smith reported a result. More context."), "Dr. Smith reported a result.")
        path = self.add(1, "First", "2026-01-01T00:00:00Z")
        self.page()
        unrelated = self.out.parent / "articles" / "unrelated.html"
        unrelated.write_text("keep")
        path.write_bytes(path.read_bytes() + b" edited")
        self.page()
        self.assertEqual(unrelated.read_text(), "keep")
        self.assertFalse((self.out.parent / "articles/1.html").exists())
        (self.out.parent / build.MANIFEST).write_text('{"articles":["../escape"]}')
        with self.assertRaises(build.BuildError):
            build.build(self.dbpath, self.out)

    def test_unsafe_link_is_excluded_even_with_matching_published_digest(self):
        path = self.add(1, "Unsafe article", "2026-01-01T00:00:00Z")
        content = path.read_bytes().replace(b"fact fact", b"[malicious](javascript:alert) fact", 1)
        path.write_bytes(content)
        with sqlite3.connect(self.dbpath) as db:
            db.execute("UPDATE article_checks SET digest=? WHERE story_id=1", (writer.digest(content),))
        page = self.page()
        self.assertNotIn("Unsafe article", page)
        self.assertNotIn("javascript:", page)
        self.assertIn("No checked articles", page)

    def test_new_grouped_source_does_not_change_checked_article_date(self):
        self.add(1, "Older event", "2026-03-01T00:00:00Z")
        self.add(2, "Newer event", "2026-03-01T12:00:00Z")
        later = "https://example.com/later"
        with sqlite3.connect(self.dbpath) as db:
            db.execute("INSERT INTO items(link,title,source,published,collected_at,story_id) VALUES (?,?,?,?,?,?)",
                       (later, "Later report", "Another source", "2026-03-02T00:00:00Z",
                        "2026-03-02T00:00:00Z", None))
        with mock.patch.object(grouper, "ModelClient"), mock.patch.object(grouper, "_decision", return_value=1):
            grouper.group([], self.dbpath, now=datetime(2026, 3, 2, 1, tzinfo=timezone.utc))
        page = self.page()
        self.assertLess(page.index("Newer event"), page.index("Older event"))
        self.assertIn("2026-03-01 00:00 UTC", page)
        self.assertNotIn("2026-03-02 00:00 UTC", page)
        db = writer.open_database(self.dbpath)
        try:
            with mock.patch.object(writer, "fetch_page", return_value="source"), \
                 mock.patch.object(writer, "request_article", return_value=("Older event", "fact " * 195)):
                self.assertTrue(writer.prepare(db, 1, self.root, mock.Mock(_key="secret")))
            self.assertEqual(writer.finalize(db, 1), "updated")
        finally:
            db.close()
        self.assertNotIn("Older event", self.page())
        with mock.patch.object(fact_check, "fetch_page_result", return_value=("source", None)), \
             mock.patch.object(writer, "WriterModelClient"), \
             mock.patch.object(fact_check, "ask_model", return_value=[]):
            self.assertEqual(fact_check.check(self.dbpath, self.root), 0)
        page = self.page()
        self.assertLess(page.index("Older event"), page.index("Newer event"))
        self.assertIn("2026-03-02 00:00 UTC", page)


if __name__ == "__main__":
    unittest.main()
