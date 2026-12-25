"""Tests for the opt-in checker's preparation and probe orchestration."""
import contextlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fact_check
import live_fact_check
from model_client import ModelError


class LiveFactCheckTests(unittest.TestCase):
    def test_prepare_creates_isolated_mapped_unapproved_drafts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "new"
            with contextlib.redirect_stdout(io.StringIO()):
                live_fact_check.prepare(root)
            for name in ("general", "named", "unsupported"):
                directory = root / name
                draft = directory / "draft.md"
                article = fact_check.parse(draft.read_bytes())
                self.assertEqual(article["status"], "draft")
                self.assertFalse((directory / "review.json").exists())
                with sqlite3.connect(directory / "news.db") as db:
                    self.assertEqual(db.execute("SELECT path FROM article_mapping").fetchone(), (str(draft),))
                    self.assertEqual(db.execute("SELECT published FROM items").fetchone(),
                                     ("" if name == "unsupported" else "2026-12-23",))
                reasons = fact_check.deterministic(article)
                if name == "unsupported":
                    self.assertEqual(reasons, [])
                    self.assertIn("production applications", article["body"])
                else:
                    self.assertEqual(reasons, [])
                    self.assertTrue(article["body"].startswith(
                        "On December 23, 2026, Google Research reported"))
                    self.assertIn("19 of 20", article["body"].split("\n\n", 1)[0])
                    self.assertIn("10 of 20", article["body"].split("\n\n", 1)[0])
                    self.assertIn("For close isomers that remain", article["body"])
                    self.assertEqual("proton and carbon-13 data" in article["body"], name == "named")
            with self.assertRaises(FileExistsError):
                live_fact_check.prepare(root)

    def test_probe_reports_mismatch_and_unavailable_without_approval(self):
        source = {"text": "Actual extracted source text."}
        answers = [[], [], [], ModelError("unavailable")]
        with mock.patch.object(live_fact_check, "fetch_page_result", return_value=(source, None)) as fetch, \
             mock.patch.object(live_fact_check, "ModelClient"), \
             mock.patch.object(live_fact_check.fact_check, "ask_model", side_effect=answers) as ask, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(live_fact_check.probe(), 1)
        fetch.assert_called_once_with(live_fact_check.NMR, strict=True, snapshot=True)
        self.assertEqual(ask.call_count, 4)
        for call, (_, _, system, passage) in zip(ask.call_args_list, live_fact_check.CASES):
            self.assertEqual(call.args[1], {
                "title": live_fact_check.TITLE,
                "body": live_fact_check.PROBE_LEAD + "\n\n" + passage,
            })
            self.assertEqual(call.args[2], [{"url": live_fact_check.NMR, "text": source["text"]}])
            self.assertEqual(call.args[3], system)
        self.assertIn("December 23, 2026", live_fact_check.PROBE_LEAD)
        self.assertIn("single-agent baseline", live_fact_check.PROBE_LEAD)
        self.assertIn("chemical formula and laboratory NMR data", live_fact_check.PROBE_LEAD)
        self.assertNotIn("one-dimensional", live_fact_check.PROBE_LEAD)
        self.assertIn("expected=fail actual=pass", output.getvalue())
        self.assertIn("actual=unavailable", output.getvalue())
        self.assertIn("no editorial review", output.getvalue())


if __name__ == "__main__":
    unittest.main()
