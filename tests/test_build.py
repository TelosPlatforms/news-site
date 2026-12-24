"""Offline integration tests for published articles and their site."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock
from urllib.parse import unquote, urljoin, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import build
import writer


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.articles = self.root / "input"
        self.articles.mkdir()
        self.out = self.root / "site" / "index.html"
        self.args = ["--articles-dir", str(self.articles), "--out", str(self.out),
                     "--site-url", "https://example.com/project"]

    def put(self, slug, status="published", title=None, date="2025-01-01",
            published_at=None, updated=None, body="Dr. Smith announced a result. More detail.",
            sources=None):
        sources = sources or [{"source": "Example", "link": "https://example.org/a?x=1&y=2"}]
        text = writer.render(title or slug, body, sources, date, updated, published_at).decode()
        if status is not None:
            text = text.replace("---\n", "---\nstatus: " + status + "\n", 1)
        path = self.articles / (slug + ".md")
        path.write_text(text, encoding="utf-8")
        return path

    def run_build(self, expected=0):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
            result = build.main(self.args)
        self.assertEqual(result, expected, errors.getvalue())
        return errors.getvalue()

    def page(self, slug):
        return (self.out.parent / "articles" / (slug + ".html")).read_text()

    def rss(self):
        return ET.parse(self.out.parent / "feed.xml").getroot()

    def test_empty_and_publication_cleanup(self):
        self.run_build()
        self.assertIn("No articles yet", self.out.read_text())
        pub = self.put("public")
        self.put("held", "held")
        self.put("draft", "draft")
        self.put("missing", None)
        self.run_build()
        self.assertIn("public", self.out.read_text())
        for name in ("held", "draft", "missing"):
            self.assertFalse((self.out.parent / "articles" / (name + ".html")).exists())
        unrelated = self.out.parent / "articles" / "unrelated.html"
        unrelated.write_text("keep")
        pub.write_text(pub.read_text().replace("status: published", "status: held"))
        self.run_build()
        self.assertFalse((self.out.parent / "articles/public.html").exists())
        self.assertTrue(unrelated.exists())
        pub.write_text(pub.read_text().replace("status: held", "status: published"))
        self.run_build()
        pub.write_text(pub.read_text().replace("status: published\n", ""))
        self.run_build()
        self.assertFalse((self.out.parent / "articles/public.html").exists())
        pub.write_text(pub.read_text().replace("---\n", "---\nstatus: published\n", 1))
        self.run_build()
        pub.unlink()
        self.run_build()
        self.assertFalse((self.out.parent / "articles/public.html").exists())
        self.assertEqual(unrelated.read_text(), "keep")

    def test_markdown_escaping_sources_and_teaser(self):
        self.put("story", title='Unicode: "雪" <script>', updated="2025-01-02T10:00:00Z",
                 body=('Dr. Smith [reported](https://example.org/a.b?x=1&y=2) **good** news. '
                       'A second sentence.\n\n# Heading\n\n'
                       'A <script>alert("x")</script> & raw <img onerror="x">.\n\n'
                       '- One\n- *Two*\n\n1. First\n2. Second\n\n> A quote.\n\n'
                       '[bad](JaVaScRiPt:alert) [encoded](java%73cript:foo) '
                       '[attr](https://example.com/"onmouseover=oops) unclosed **text'),
                 sources=[{"source": "Odd [Name] <&>", "link": "https://example.org/a?x=1&y=2"},
                          {"source": "Other", "link": "https://example.org/b"}])
        self.run_build()
        page = self.page("story")
        for text in ("&lt;script&gt;", "&lt;img onerror=", "<strong>good</strong>",
                     "<em>Two</em>", "<ul>", "<ol>", "<blockquote>", "<h1>Heading</h1>",
                     "Updated", "Odd [Name] &lt;&amp;&gt;", "x=1&amp;y=2"):
            self.assertIn(text, page)
        self.assertNotIn('<script>', page)
        self.assertNotIn('href="JaVaScRiPt:', page)
        self.assertNotIn('href="java%73cript:', page)
        self.assertNotIn("&amp;amp;", page)
        self.assertEqual(page.count("<h2>Sources</h2>"), 1)
        home = self.out.read_text()
        self.assertIn("Dr. Smith reported good news.", home)
        self.assertNotIn("A second sentence.", home)
        self.assertIn("2 sources", home)
        self.assertIn("articles/story.html", home)

    def test_stale_writer_sources_replaced_from_metadata(self):
        p = self.put("story")
        text = p.read_text().replace(
            "\n---\n\n", '\n  - name: "Another"\n    link: "https://example.org/other"\n---\n\n', 1)
        p.write_text(text)
        self.run_build()
        page = self.page("story")
        self.assertEqual(page.count("<h2>Sources</h2>"), 1)
        self.assertIn('<a href="https://example.org/a?x=1&amp;y=2">Example</a>', page)
        self.assertIn('<a href="https://example.org/other">Another</a>', page)
        self.assertIn("2 sources", self.out.read_text())

    def test_sources_section_with_prose_is_preserved(self):
        self.put("story", body="News happened.\n\n## Sources\n\nSome additional context.")
        self.run_build()
        self.assertIn("Some additional context.", self.page("story"))
        self.assertEqual(self.page("story").count("<h2>Sources</h2>"), 2)

    def test_body_link_query_separators_and_entities(self):
        url = "https://example.org/report?metric=views&region=US"
        self.put("story", body=f"See [raw]({url}) and [entity]({url.replace('&', '&amp;')}).")
        self.run_build()
        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.hrefs = []

            def handle_starttag(self, tag, attrs):
                if tag == "a":
                    self.hrefs.append(dict(attrs)["href"])

        links = Links()
        links.feed(self.page("story"))
        self.assertEqual(links.hrefs[:2], [url, url])
        self.assertEqual(self.page("story").count("metric=views&amp;region=US"), 2)

    def test_balanced_links_identifiers_and_teaser(self):
        url = "https://en.wikipedia.org/wiki/Artificial_intelligence_(AI)"
        self.put("links", body=(
            f"BERT_BASE_UNCASED appeared in [the report]({url}). More detail.\n\n"
            r"See [nested](https://example.org/a(b(c)d)e?x=1&amp;y=2), "
            r"[escaped](https://example.org/a\(b\)), _normal_ and __strong__. "
            r"Use do_lower_case=False and _underscored_word_ here. "
            r"[unsafe](JaVaScRiPt:alert(1)), [encoded](java%73cript:alert(1)) "
            r"and [unclosed](https://example.org/(a)."))
        self.run_build()
        page = self.page("links")
        self.assertIn(f'<a href="{url}">the report</a>', page)
        self.assertIn('<a href="https://example.org/a(b(c)d)e?x=1&amp;y=2">nested</a>', page)
        self.assertIn('<a href="https://example.org/a(b)">escaped</a>', page)
        self.assertIn("BERT_BASE_UNCASED", page)
        self.assertIn("do_lower_case=False", page)
        self.assertIn("<em>normal</em>", page)
        self.assertIn("<strong>strong</strong>", page)
        self.assertIn("<em>underscored_word</em>", page)
        self.assertNotIn('href="JaVaScRiPt:', page)
        self.assertNotIn('href="java%73cript:', page)
        self.assertIn("[unclosed](https://example.org/(a).", page)
        expected = "BERT_BASE_UNCASED appeared in the report."
        self.assertIn(expected, self.out.read_text())
        self.assertEqual(self.rss().findtext("./channel/item/description"), expected)

    def test_balanced_parentheses_in_writer_sources(self):
        self.put("source", sources=[{"source": "Example",
                                     "link": "https://example.org/a(b(c)d)?x=1&y=2"}])
        self.run_build()
        page = self.page("source")
        self.assertEqual(page.count("<h2>Sources</h2>"), 1)
        self.assertIn('href="https://example.org/a(b(c)d)?x=1&amp;y=2"', page)

    def test_company_and_title_abbreviations_in_teasers(self):
        cases = [
            ("inc", "OpenAI Inc. released a model today. Details follow.",
             "OpenAI Inc. released a model today."),
            ("apple", "Apple Inc. is an American technology company. More follows.",
             "Apple Inc. is an American technology company."),
            ("title", "Sen. Jane Smith and Gov. Lee announced a deal. Details follow.",
             "Sen. Jane Smith and Gov. Lee announced a deal."),
            ("corporate", "Acme Ltd. CEO Jane announced a deal. Details follow.",
             "Acme Ltd. CEO Jane announced a deal."),
            ("boundary", "The deal involved Acme Inc. Investors approved it.",
             "The deal involved Acme Inc."),
        ]
        for slug, body, _ in cases:
            self.put(slug, body=body)
        self.run_build()
        home = self.out.read_text()
        descriptions = {item.findtext("title"): item.findtext("description")
                        for item in self.rss().findall("./channel/item")}
        for slug, _, expected in cases:
            with self.subTest(slug=slug):
                self.assertIn(expected, home)
                self.assertEqual(descriptions[slug], expected)

    def test_custom_index_navigation(self):
        self.put("story")
        for name in ("latest.html", 'latest #&" 雪.html'):
            with self.subTest(name=name):
                self.out = self.out.parent / name
                self.args[3] = str(self.out)
                self.run_build()
                home = self.out.read_text()
                page = self.page("story")
                class Links(HTMLParser):
                    def __init__(self):
                        super().__init__()
                        self.links = []

                    def handle_starttag(self, tag, attrs):
                        if tag == "a":
                            self.links.append(dict(attrs).get("href"))

                home_links, page_links = Links(), Links()
                home_links.feed(home)
                page_links.feed(page)
                self.assertEqual(home_links.links, ["articles/story.html"])
                self.assertEqual(unquote(urlsplit(page_links.links[-1]).path), "../" + name)
                self.assertEqual(urljoin("https://example.org/project/articles/story.html",
                                         page_links.links[-1]),
                                 "https://example.org/project/" + page_links.links[-1][3:])
                self.assertLess(page.index("<h1>story</h1>"), page.index("<nav>"))
                self.assertLess(page.index("</article>"), page.index("<nav>"))
                self.assertNotIn("<nav>", home)

    def test_writer_source_escaping_and_legacy_dates(self):
        self.put("escaped", date="2025-01-01T03:00:00+03:00",
                 body="See [the report](https://example.org/a.b?x=1&y=2). Then more.",
                 sources=[{"source": r"Odd [Name] <&>!", "link": "https://example.org/a%20b?q=(x)&v=2"}])
        self.put("later", date="2025-01-01",
                 published_at="2024-12-31T19:01:00-05:00")
        self.run_build()
        page = self.page("escaped")
        self.assertEqual(page.count("<h2>Sources</h2>"), 1)
        self.assertIn("Odd [Name] &lt;&amp;&gt;!", page)
        self.assertIn('href="https://example.org/a%20b?q=(x)&amp;v=2"', page)
        self.assertIn("See the report.", self.out.read_text())
        self.assertLess(self.out.read_text().index("later"), self.out.read_text().index("escaped"))

    def test_order_limit_dates_feed_and_stable_update(self):
        for i in range(35):
            self.put(f"s{i:02}", date="2025-01-01",
                     published_at=f"2025-01-01T00:{i:02}:00Z",
                     title=f"Title {i:02}", body=f"Number {i} happened. Details.")
        self.put("tied-a", published_at="2025-01-01T02:00:00+01:00")
        self.put("tied-b", published_at="2025-01-01T01:00:00Z")
        self.put("old", date="2024-12-31")
        self.run_build()
        home = self.out.read_text()
        self.assertEqual(home.count("<article>"), 30)
        self.assertLess(home.index("tied-a"), home.index("tied-b"))
        self.assertLess(home.index("Title 34"), home.index("Title 33"))
        self.assertNotIn("Title 00", home)
        self.assertTrue((self.out.parent / "articles/s00.html").exists())
        rss = self.rss()
        self.assertEqual((rss.tag, rss.attrib["version"]), ("rss", "2.0"))
        channel = rss.find("channel")
        self.assertEqual(channel.findtext("link"), "https://example.com/project/")
        self.assertTrue(channel.findtext("description"))
        items = channel.findall("item")
        self.assertEqual(len(items), 30)
        self.assertEqual([x.findtext("title") for x in items[:4]],
                         ["tied-a", "tied-b", "Title 34", "Title 33"])
        for item in items:
            link = item.findtext("link")
            self.assertTrue(link.startswith("https://example.com/project/articles/"))
            self.assertEqual(item.findtext("guid"), link)
            self.assertEqual(item.find("guid").get("isPermaLink"), "true")
            self.assertIsNotNone(parsedate_to_datetime(item.findtext("pubDate")).tzinfo)
            self.assertTrue(item.findtext("description"))
        original = [item.findtext("link") for item in items]
        self.put("s34", date="2025-01-01", published_at="2025-01-01T00:34:00Z",
                 updated="2025-01-02T00:00:00Z")
        self.run_build()
        self.assertEqual(original, [item.findtext("link") for item in self.rss().findall("./channel/item")])
        self.assertIn("Updated", self.page("s34"))

    def test_malformed_front_matter_and_source_fails_without_changes(self):
        p = self.put("story")
        self.run_build()
        before = self.out.read_bytes()
        good = p.read_text()
        for bad in (good.replace("status: published", "status: published\nstatus: held"),
                    good.replace("status: published", "status: [published]"),
                    good.replace("title:", "title2:"),
                    good.replace("https://example.org/a?x=1&y=2", "javascript:alert"),
                    good.replace("date: \"2025-01-01\"", "date: \"bad\""),
                    good.replace("updated: null", 'updated: "bad"'),
                    good.replace('title: "story"', 'title: "story\\u0001"'),
                    good.replace("status: published", 'status: "published" # unclear')):
            p.write_text(bad)
            self.assertIn(str(p), self.run_build(1))
            self.assertEqual(self.out.read_bytes(), before)
        p.unlink()
        self.put("bad.name")
        self.assertIn("unsafe filename", self.run_build(1))

    def test_unknown_fields_unpublished_not_validated_and_duplicate_status(self):
        (self.articles / "held.md").write_text("---\nstatus: held\nheld_reasons:\n  - no review\n---\n")
        (self.articles / "private.md").write_text("---\ntitle: ignored\n---\n")
        self.run_build()
        (self.articles / "held.md").write_text("---\nstatus: held\nstatus: published\n---\n")
        self.assertIn("duplicate", self.run_build(1))

    def test_staged_failure_and_interrupted_deployment_recovery(self):
        p = self.put("first")
        self.run_build()
        before = self.out.read_bytes()
        self.put("second")
        original_write = Path.write_text
        def fail_write(path, *args, **kwargs):
            if path.name == "feed":
                raise OSError("stage failure")
            return original_write(path, *args, **kwargs)
        with mock.patch.object(Path, "write_text", fail_write):
            self.run_build(1)
        self.assertEqual(self.out.read_bytes(), before)
        self.assertFalse((self.out.parent / "articles/second.html").exists())
        real_replace = build.os.replace
        def fail_replace(src, dst):
            if str(dst).endswith("index.html"):
                raise OSError("interrupted deployment")
            return real_replace(src, dst)
        with mock.patch.object(build.os, "replace", fail_replace):
            self.run_build(1)
        p.unlink()
        self.run_build()
        self.assertFalse((self.out.parent / "articles/first.html").exists())
        self.assertTrue((self.out.parent / "articles/second.html").exists())

    def test_crashed_staging_is_outside_site_and_withdrawal_recovers(self):
        p = self.put("private", body="A distinctive confidential story.")
        script = (
            "import os, sys, build\n"
            "build.os.replace = lambda *args: os._exit(91)\n"
            "build.main(sys.argv[1:])\n"
        )
        result = subprocess.run([sys.executable, "-c", script, *self.args],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 91, result.stderr)
        stages = list(self.root.glob(".news-build-*"))
        self.assertEqual(len(stages), 1)
        self.assertIn("distinctive confidential story", (stages[0] / "private.html").read_text())
        self.assertEqual(stages[0].stat().st_mode & 0o777, 0o700)
        self.assertFalse(list(self.out.parent.rglob(".news-build-*")))
        p.write_text(p.read_text().replace("status: published", "status: held"))
        self.run_build()
        self.assertIn("No articles yet", self.out.read_text())
        self.assertFalse((self.out.parent / "articles/private.html").exists())
        for path in self.out.parent.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"distinctive confidential story", path.read_bytes())

    def test_input_listing_error_preserves_site(self):
        self.put("story")
        self.run_build()
        before = {p.relative_to(self.out.parent): p.read_bytes()
                  for p in self.out.parent.rglob("*") if p.is_file()}
        original = Path.iterdir
        def fail_listing(path):
            if path == self.articles:
                raise PermissionError("listing denied")
            return original(path)
        with mock.patch.object(Path, "iterdir", fail_listing):
            error = self.run_build(1)
        self.assertIn(str(self.articles), error)
        self.assertIn("listing denied", error)
        after = {p.relative_to(self.out.parent): p.read_bytes()
                 for p in self.out.parent.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_manifest_and_unmanaged_paths_are_protected(self):
        self.put("story")
        self.out.parent.joinpath("articles").mkdir(parents=True)
        existing = self.out.parent / "articles/story.html"
        existing.write_text("unrelated")
        self.assertIn("unmanaged", self.run_build(1))
        self.assertEqual(existing.read_text(), "unrelated")
        existing.unlink()
        (self.out.parent / build.MANIFEST).write_text('{"articles":["../escape"]}')
        self.assertIn("invalid manifest", self.run_build(1))

    def test_urls_and_cli(self):
        for url in ("javascript:foo", "https://", "https://x/%0a", "https://x/ bad",
                    "https://user@x/", "https://x:bad", "https://x/?q=1"):
            args = self.args[:-1] + [url]
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(build.main(args), 1, url)
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                build.main(["--data", "stories.json"])
        missing = self.root / "missing"
        self.args[1] = str(missing)
        self.assertIn("does not exist", self.run_build(1))


if __name__ == "__main__":
    unittest.main()
