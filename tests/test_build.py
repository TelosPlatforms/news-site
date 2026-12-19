"""Tests for build.py."""

from __future__ import annotations

import html
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import build  # noqa: E402

REAL_DATA = ROOT / "data" / "stories.json"


def write_fixture(directory: Path, stories: list[dict]) -> Path:
    path = directory / "stories.json"
    path.write_text(json.dumps(stories), encoding="utf-8")
    return path


def make_story(**overrides) -> dict:
    story = {
        "title": "Title",
        "source": "Source",
        "link": "https://example.com/a",
        "published": "2025-01-15T08:30:00Z",
        "summary": "Summary",
    }
    story.update(overrides)
    return story


class BuildTests(unittest.TestCase):
    def test_lists_every_story(self) -> None:
        stories = json.loads(REAL_DATA.read_text(encoding="utf-8"))
        self.assertTrue(stories)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "index.html"
            exit_code = build.main(["--data", str(REAL_DATA), "--out", str(out)])
            self.assertEqual(exit_code, 0)
            page = out.read_text(encoding="utf-8")

        for story in stories:
            self.assertIn(html.escape(story["title"], quote=True), page)
            self.assertIn(html.escape(story["link"], quote=True), page)
            self.assertIn(html.escape(story["source"], quote=True), page)
            self.assertIn(html.escape(story["summary"], quote=True), page)
        self.assertEqual(page.count("<article"), len(stories))

    def test_newest_first(self) -> None:
        stories = [
            make_story(title="Oldest", published="2025-01-01T00:00:00+00:00"),
            make_story(title="Newest", published="2025-03-01T12:00:00-05:00"),
            make_story(title="Middle", published="2025-02-01T00:00:00+00:00"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            data = write_fixture(Path(tmp), stories)
            out = Path(tmp) / "index.html"
            self.assertEqual(build.main(["--data", str(data), "--out", str(out)]), 0)
            page = out.read_text(encoding="utf-8")

        self.assertLess(page.index("Newest"), page.index("Middle"))
        self.assertLess(page.index("Middle"), page.index("Oldest"))

    def test_escapes_html(self) -> None:
        stories = [make_story(title="<script>alert(1)</script> & co")]
        with tempfile.TemporaryDirectory() as tmp:
            data = write_fixture(Path(tmp), stories)
            out = Path(tmp) / "index.html"
            self.assertEqual(build.main(["--data", str(data), "--out", str(out)]), 0)
            page = out.read_text(encoding="utf-8")

        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; co", page)
        self.assertNotIn("<script>alert(1)", page)

    def test_missing_field_fails(self) -> None:
        story = make_story()
        del story["link"]
        with tempfile.TemporaryDirectory() as tmp:
            data = write_fixture(Path(tmp), [story])
            out = Path(tmp) / "index.html"
            self.assertEqual(build.main(["--data", str(data), "--out", str(out)]), 1)
            self.assertFalse(out.exists())

    def test_bad_published_fails(self) -> None:
        for bad in ("not-a-date", "2025-01-15T08:30:00"):
            with self.subTest(published=bad):
                with tempfile.TemporaryDirectory() as tmp:
                    data = write_fixture(Path(tmp), [make_story(published=bad)])
                    out = Path(tmp) / "index.html"
                    self.assertEqual(
                        build.main(["--data", str(data), "--out", str(out)]), 1
                    )
                    self.assertFalse(out.exists())

    def test_non_http_link_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = write_fixture(Path(tmp), [make_story(link="javascript:alert(1)")])
            out = Path(tmp) / "index.html"
            self.assertEqual(build.main(["--data", str(data), "--out", str(out)]), 1)
            self.assertFalse(out.exists())

    def test_creates_output_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = write_fixture(Path(tmp), [make_story()])
            out = Path(tmp) / "nested" / "deeper" / "index.html"
            self.assertEqual(build.main(["--data", str(data), "--out", str(out)]), 0)
            self.assertTrue(out.exists())


if __name__ == "__main__":
    unittest.main()
