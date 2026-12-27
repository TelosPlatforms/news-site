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
    def test_secondary_opening_preserves_markup_and_all_body_text(self):
        cases = [
            ('Dr. J. Smith said [the trial worked. More details](https://example.org/test) today. Next.',
             'Dr. J. Smith said the trial worked.'),
            ('**The team & partners** said “It worked.” Another sentence.\n\n> A quoted block.',
             'The team & partners said “It worked.”'),
            ('[One sentence.](https://example.org/a)', 'One sentence.'),
            ('The company spoke on Dec. 24, 2026. It gave details.',
             'The company spoke on Dec. 24, 2026.'),
            ('Apple launched the product in the U.S. It will be available next week.',
             'Apple launched the product in the U.S.'),
            ('The company launched in the U.K. The product arrives next week.',
             'The company launched in the U.K.'),
            ('The U.S. Congress approved the measure. It takes effect next year.',
             'The U.S. Congress approved the measure.'),
            ('The U.K. government announced a change. It starts next year.',
             'The U.K. government announced a change.'),
            ('The company launched in [the U.S.](https://example.org/us) It will expand later.',
             'The company launched in the U.S.'),
            ('Only 23,068 moved to the U.S. In the early 1930s, more people emigrated.',
             'Only 23,068 moved to the U.S.'),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                rendered = build.markdown(body)
                opening, rest = build.split_opening(rendered)
                original = ET.fromstring('<div>' + rendered + '</div>')
                parts = ET.fromstring('<div>' + opening + rest + '</div>')
                first = ET.fromstring('<div>' + opening + '</div>')
                self.assertEqual(''.join(first.itertext()), expected)
                self.assertEqual(build.teaser(body), expected)
                self.assertEqual(''.join(parts.itertext()), ''.join(original.itertext()))
                self.assertEqual(set(x.get('href') for x in parts.iter('a')),
                                 set(x.get('href') for x in original.iter('a')))
        rendered = build.markdown('> A quote first. Still quoted.\n\nA following paragraph.')
        opening, rest = build.split_opening(rendered)
        self.assertEqual(opening + rest, rendered)
        self.assertTrue(opening.startswith('<blockquote>'))

    def test_secondary_disclosures_and_shortcut(self):
        self.add(1, 'First', '2026-01-03T00:00:00Z')
        self.assertNotIn('Skip to secondary stories', self.page())
        self.add(2, 'Second', '2026-01-02T00:00:00Z')
        self.add(3, 'Third', '2026-01-01T00:00:00Z')
        page = self.page()
        self.assertEqual(page.count('Skip to secondary stories'), 1)
        self.assertIn('href="#story-2"', page)
        self.assertEqual(page.count('<details>'), 2)
        lead = page.split('<article id="story-1"', 1)[1].split('</article>', 1)[0]
        self.assertNotIn('<details>', lead)
        for sid in (2, 3):
            story = page.split(f'<article id="story-{sid}"', 1)[1].split('</article>', 1)[0]
            self.assertLess(story.index('<p>fact'), story.index('<details>'))
            self.assertLess(story.index('<summary>Read the full story</summary>'), story.index('<h3>Sources</h3>'))
            self.assertEqual(story.count(f'href="https://example.com/{sid}"'), 1)
            self.assertNotIn('<details open', story)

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

    def test_homepage_groups_lead_and_secondary_without_changing_article_pages(self):
        empty = self.page()
        self.assertIn('<main class="home">', empty)
        self.assertNotIn('class="front-stories"', empty)
        self.add(3, "Undated", "invalid")
        one = self.page()
        self.assertIn('<div class="front-stories"><div class="lead"><article id="story-3"', one)
        self.assertNotIn('class="secondary"', one)
        self.add(2, "Same time second", "2026-01-01T00:00:00Z")
        self.add(1, "Same time first", "2026-01-01T00:00:00Z")
        page = self.page()
        self.assertIn('<div class="front-stories"><div class="lead"><article id="story-1"', page)
        self.assertIn('<div class="secondary"><article id="story-2"', page)
        self.assertLess(page.index("Same time first"), page.index("Same time second"))
        self.assertLess(page.index("Same time second"), page.index("Undated"))
        self.assertEqual(page.count('<h3>Sources</h3>'), 3)
        article = (self.out.parent / "articles/1.html").read_text()
        self.assertIn('<body><main>', article)
        self.assertNotIn('<main class="home">', article)
        self.assertIn("width: min(100% - 3rem, 60ch)", build.STYLESHEET.read_text())

    def test_newly_checked_brief_renders_without_invalidating_existing_publication(self):
        self.add(1, "Existing publication", "2026-01-01T00:00:00Z")
        path = self.add(2, "Brief", "2026-02-01T00:00:00Z")
        source = [{"source": "Source", "link": "https://example.com/2"}]
        path.write_bytes(writer.render("Brief", "The company released a tool in beta.", source,
                                       "2026-01-01", None))
        with mock.patch.object(fact_check, "fetch_page_result", return_value=("source", None)), \
             mock.patch.object(fact_check, "source_fingerprints", side_effect=lambda article: [
                 (url, "a" * 64, "source") for _, url in article["sources"]]), \
             mock.patch.object(fact_check, "ModelClient"), \
             mock.patch.object(fact_check, "ask_model", return_value=[]):
            self.assertEqual(fact_check.check(self.dbpath, self.root), 0)
        page = self.page()
        article = (self.out.parent / "articles/2.html").read_text()
        for output in (page, article):
            self.assertIn("The company released a tool in beta.", output)
            self.assertIn('href="https://example.com/2"', output)
        self.assertLess(page.index("Brief"), page.index("Existing publication"))
        rss = ET.parse(self.out.parent / "feed.xml")
        self.assertEqual([x.findtext("title") for x in rss.findall("./channel/item")],
                         ["Brief", "Existing publication"])
        self.assertEqual(rss.findtext("./channel/item/description"), "The company released a tool in beta.")
        with sqlite3.connect(self.dbpath) as db:
            self.assertEqual(db.execute("SELECT verdict FROM article_checks WHERE story_id=1").fetchone(),
                             ("published",))

        checked = path.read_bytes()
        path.write_bytes(checked + b" edited")
        self.assertNotIn("Brief", self.page())
        path.write_bytes(checked)
        with sqlite3.connect(self.dbpath) as db:
            db.execute("INSERT INTO pending_writes VALUES (2, ?, '2026-01-01', X'00', NULL, '[]')", (str(path),))
        self.assertNotIn("Brief", self.page())
        with sqlite3.connect(self.dbpath) as db:
            db.execute("DELETE FROM pending_writes")
            db.execute("UPDATE article_checks SET digest='mismatch' WHERE story_id=2")
        self.assertNotIn("Brief", self.page())
        with sqlite3.connect(self.dbpath) as db:
            db.execute("UPDATE article_checks SET verdict='held', digest=? WHERE story_id=2",
                       (writer.digest(checked),))
        self.assertNotIn("Brief", self.page())

    def test_front_page_includes_every_checked_story_beyond_rss_limit(self):
        for sid in range(1, 32):
            self.add(sid, f"Article {sid:02d}", f"2026-01-{sid:02d}T00:00:00Z")
        page = self.page()
        self.assertEqual(page.count("<article"), 31)
        self.assertLess(page.index("Article 31"), page.index("Article 01"))
        self.assertIn('href="articles/1.html"', page)
        rss = ET.parse(self.out.parent / "feed.xml")
        self.assertEqual([item.findtext("title") for item in rss.findall("./channel/item")],
                         [f"Article {sid:02d}" for sid in range(31, 1, -1)])

    def test_single_headlines_precede_complete_stories(self):
        for sid in range(1, 5):
            self.add(sid, f"Story {sid}", f"2026-01-0{sid}T00:00:00Z")
        page = self.page()
        self.assertNotIn('aria-label="Headlines"', page)
        self.assertNotIn("<ol>", page)
        self.assertEqual([page.index(f"Story {sid}") for sid in (4, 3, 2, 1)],
                         sorted(page.index(f"Story {sid}") for sid in (4, 3, 2, 1)))
        for sid in range(1, 5):
            self.assertEqual(page.count(f"Story {sid}"), 1)
            self.assertIn(f'<article id="story-{sid}" class="story">', page)
            story = page[page.index(f'<article id="story-{sid}"'):].split("</article>")[0]
            self.assertIn(f'href="articles/{sid}.html"', story)
            self.assertLess(story.index("<p>fact"), story.index("<h3>Sources</h3>"))
            self.assertIn(f'<a href="https://example.com/{sid}">Source</a>', story)

    def test_shared_styles_empty_state_and_custom_index_link(self):
        self.out = self.root / "site" / "daily news.html"
        empty = self.page()
        stylesheet = build.STYLESHEET.read_text(encoding="utf-8")
        self.assertIn(f"<style>\n{stylesheet}\n</style>", empty)
        self.assertIn('<p class="empty">No checked articles yet.</p>', empty)
        self.add(1, "A headline", "2026-01-01T00:00:00Z")
        page = self.page()
        article = (self.out.parent / "articles/1.html").read_text()
        for output in (page, article):
            self.assertIn(f"<style>\n{stylesheet}\n</style>", output)
            self.assertIn('class="sources"', output)
            self.assertIn('class="meta"', output)
        self.assertIn('href="../daily%20news.html">News</a>', article)
        self.assertIn("a:focus-visible", stylesheet)
        self.assertIn("overflow-wrap: anywhere", stylesheet)

    def test_long_and_escaped_titles_and_source_links(self):
        title = '<A & B> ' + 'long' * 100
        path = self.add(1, title, "2026-01-01T00:00:00Z")
        link = "https://example.com/" + "x" * 400 + "?a=1&b=2"
        data = path.read_bytes().replace(b"https://example.com/1", link.encode())
        path.write_bytes(data)
        with sqlite3.connect(self.dbpath) as db:
            db.execute("UPDATE article_checks SET digest=?", (writer.digest(data),))
            db.execute("UPDATE items SET link=?", (link,))
        page = self.page()
        article = (self.out.parent / "articles/1.html").read_text()
        for output in (page, article):
            self.assertIn("&lt;A &amp; B&gt;", output)
            self.assertIn('href="' + link.replace("&", "&amp;") + '"', output)

    def test_missing_or_unreadable_stylesheet_does_not_change_output(self):
        self.add(1, "First", "2026-01-01T00:00:00Z")
        self.page()
        files = [self.out, self.out.parent / "feed.xml", self.out.parent / build.MANIFEST,
                 self.out.parent / "articles/1.html"]
        before = {path: path.read_bytes() for path in files}
        for failure in (FileNotFoundError("missing"), PermissionError("unreadable")):
            with self.subTest(failure=failure), \
                 mock.patch.object(Path, "read_text", side_effect=failure), \
                 mock.patch("sys.stderr") as stderr:
                self.assertEqual(build.main(["--db", str(self.dbpath), "--out", str(self.out)]), 1)
                self.assertIn("cannot read stylesheet", stderr.write.call_args_list[0].args[0])
            self.assertEqual(before, {path: path.read_bytes() for path in files})

    def test_updated_label_is_preserved_on_article(self):
        path = self.add(1, "Updated", "2026-01-01T00:00:00Z")
        data = path.read_bytes().replace(b"updated: null", b'updated: "2026-01-02T12:00:00Z"')
        path.write_bytes(data)
        with sqlite3.connect(self.dbpath) as db:
            db.execute("UPDATE article_checks SET digest=?", (writer.digest(data),))
        self.page()
        article = (self.out.parent / "articles/1.html").read_text()
        self.assertIn('Draft updated <time datetime="2026-01-02T12:00:00Z">', article)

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
            db.execute("UPDATE checker_policy SET version=8")
        self.assertNotIn("Old policy", self.page())
        with sqlite3.connect(self.dbpath) as db:
            self.assertEqual(db.execute("SELECT verdict, digest, ever_published FROM article_checks").fetchone(),
                             ("checking", "", 1))
        self.assertNotIn("Old policy", self.page())

    def test_renderer_and_manifest_recovery_safety(self):
        self.assertIn("&lt;script&gt;", build.markdown('A <script>bad</script>.'))
        self.assertNotIn('href="javascript:', build.markdown('[bad](javascript:alert)'))
        self.assertEqual(build.teaser("Dr. Smith reported a result. More context."), "Dr. Smith reported a result.")
        self.assertEqual(build.teaser("The company announced it on Dec. 24, 2026. More context."),
                         "The company announced it on Dec. 24, 2026.")
        self.assertEqual(build.teaser("The company announced it last Dec. More context."),
                         "The company announced it last Dec.")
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
        with mock.patch.object(grouper, "ModelClient"), mock.patch.object(grouper, "_decision", return_value=1), \
             mock.patch.object(grouper.page_fetch, "fetch_page_result", return_value=({"text": "source"}, None)):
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
             mock.patch.object(fact_check, "source_fingerprints", side_effect=lambda article: [
                 (url, "a" * 64, "source") for _, url in article["sources"]]), \
             mock.patch.object(fact_check, "ModelClient"), \
             mock.patch.object(fact_check, "ask_model", return_value=[]):
            self.assertEqual(fact_check.check(self.dbpath, self.root), 0)
        page = self.page()
        self.assertLess(page.index("Older event"), page.index("Newer event"))
        self.assertIn("2026-03-02 00:00 UTC", page)


if __name__ == "__main__":
    unittest.main()
