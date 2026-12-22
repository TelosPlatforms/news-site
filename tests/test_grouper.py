"""Grouping, state handoff and CLI tests; all feed data stays local."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import collector  # noqa: E402
import grouper  # noqa: E402

NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
LAUNCH = "Aster launches Nova AI model"
SUMMARY = "Aster introduces Nova AI model for developers"


class GroupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "news.db"
        self.sources_path = self.root / "sources.json"
        self.write_sources()
        collector.open_db(self.db).close()

    def write_sources(self, trusted=(), names=("Feed A", "Feed B", "Feed C")) -> None:
        self.sources_path.write_text(json.dumps([
            {"name": name, "url": f"https://example.com/{index}", "trusted": name in trusted}
            for index, name in enumerate(names)
        ]), encoding="utf-8")

    def group(self, now=NOW):
        return grouper.group(collector.load_sources(self.sources_path), self.db, now=now)

    def insert(self, title=LAUNCH, summary=SUMMARY, source="Feed A", published=None, story=None):
        with sqlite3.connect(self.db) as db:
            link = f"https://example.com/item/{db.execute('SELECT COUNT(*) FROM items').fetchone()[0]}"
            return db.execute(
                "INSERT INTO items (link, title, summary, source, published, collected_at, story_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (link, title, summary, source, published or NOW.isoformat(), NOW.isoformat(), story),
            ).lastrowid

    def query(self, sql, params=()):
        with sqlite3.connect(self.db) as db:
            return db.execute(sql, params).fetchall()

    def execute(self, sql, params=()):
        with sqlite3.connect(self.db) as db:
            db.execute(sql, params)

    def test_launches_group_and_ocean_is_separate(self):
        self.insert()
        self.insert("Aster unveils Nova AI model", source="Feed B")
        self.insert("Ocean currents shift near Antarctica", "Researchers study sea ice", "Feed C")
        self.assertEqual(self.group(), grouper.GroupResult(3, 1, 0))
        ids = [row[0] for row in self.query("SELECT story_id FROM items ORDER BY id")]
        self.assertEqual(ids[0], ids[1])
        self.assertNotEqual(ids[0], ids[2])
        self.assertEqual(self.query("SELECT ready_to_write FROM stories ORDER BY id"), [(1,), (0,)])
        self.assertEqual(self.group(), grouper.GroupResult(0, 1, 0))

    def test_trust_source_counts_and_recalculation_without_new_items(self):
        self.write_sources(trusted=("Feed A",))
        self.insert("Alpha launch event", "", "Feed A")
        self.insert("Beta asteroid discovery", "", "Feed B")
        self.insert("Beta asteroid discovery", "", "Feed B")
        self.insert("Gamma volcano erupts", "", "Removed")
        self.insert("Delta comet arrives", "", "feed a")
        self.assertEqual(self.group(), grouper.GroupResult(5, 1, 0))
        self.write_sources(trusted=("Feed B",))
        self.assertEqual(self.group(), grouper.GroupResult(0, 1, 0))
        self.assertEqual(self.query("SELECT ready_to_write FROM stories ORDER BY id"),
                         [(0,), (1,), (0,), (0,)])
        self.write_sources(names=("Feed A", "Feed C"))
        self.assertEqual(self.group(), grouper.GroupResult(0, 0, 0))
        # Removed and unknown sources still count, including old story members.
        old = (NOW - timedelta(days=20)).isoformat()
        self.insert("Gamma volcano erupts", "", "Feed B", published=old, story=3)
        self.assertEqual(self.group(), grouper.GroupResult(0, 1, 0))
        self.execute("UPDATE stories SET has_article = 1 WHERE id = 3")
        self.assertEqual(self.group(), grouper.GroupResult(0, 0, 0))

    def test_published_story_marks_update_only_for_new_items(self):
        self.write_sources(trusted=("Feed A",))
        self.insert()
        self.group()
        self.execute("UPDATE stories SET has_article = 1, ready_to_write = 0")
        self.insert("Aster unveils Nova AI model", source="Feed B")
        self.assertEqual(self.group(), grouper.GroupResult(1, 0, 1))
        self.assertEqual(self.query("SELECT story_id FROM items"), [(1,), (1,)])
        self.assertEqual(self.group(), grouper.GroupResult(0, 0, 1))
        self.execute("UPDATE stories SET needs_update = 0")
        self.assertEqual(self.group(), grouper.GroupResult(0, 0, 0))
        self.assertEqual(self.query("SELECT COUNT(*) FROM stories"), [(1,)])

    def test_publication_window_and_offsets(self):
        self.group()
        examples = [
            (NOW - timedelta(hours=48), True),
            (NOW - timedelta(hours=48, microseconds=1), False),
            (NOW, True),
            (NOW + timedelta(microseconds=1), False),
            ((NOW - timedelta(hours=48)).astimezone(timezone(timedelta(hours=5, minutes=30))), True),
            ((NOW + timedelta(hours=1)).astimezone(timezone(timedelta(hours=-7))), False),
        ]
        for index, (published, eligible) in enumerate(examples):
            with self.subTest(published=published):
                # Unique topic keeps different examples from matching one another.
                title = f"unique{index} spacecraft{index} launch{index}"
                self.execute("INSERT INTO stories DEFAULT VALUES")
                story = self.query("SELECT MAX(id) FROM stories")[0][0]
                self.insert(title, "", published=published.isoformat(), story=story)
                item = self.insert(title, "")
                self.group()
                result = self.query("SELECT story_id FROM items WHERE id = ?", (item,))[0][0]
                self.assertEqual(result == story, eligible)

    def test_old_and_future_batch_members_not_candidates(self):
        for index, published in enumerate((NOW - timedelta(hours=49), NOW + timedelta(seconds=1))):
            title = f"unique{index} satellite{index} launch{index}"
            self.insert(title, "", published=published.isoformat())
            self.insert(title, "")
        self.assertEqual(self.group().assigned, 4)
        ids = [row[0] for row in self.query("SELECT story_id FROM items ORDER BY id")]
        self.assertNotEqual(ids[0], ids[1])
        self.assertNotEqual(ids[2], ids[3])

    def test_old_new_item_can_match_recent_member_and_counts_for_readiness(self):
        self.insert()
        self.group()
        self.insert(source="Feed B", published=(NOW - timedelta(days=7)).isoformat())
        self.assertEqual(self.group(), grouper.GroupResult(1, 1, 0))
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (1,)])

    def test_same_batch_candidates_and_indirect_member_matching(self):
        # C matches B but not A: stories are matched against every member.
        self.insert("Alpha Beta", "")
        self.insert("Alpha Beta Gamma", "", "Feed B")
        self.insert("Beta Gamma", "", "Feed C")
        self.group()
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (1,), (1,)])

    def test_html_entities_identifiers_stopwords_and_empty_text(self):
        words = grouper._tokens('<b>CAFÉ</b> &amp; Nova-2.5 <style>wrong</style>'
                                '<script>hidden words</script> THE this')
        self.assertEqual(words, {"café", "nova-2.5"})
        self.insert('<b>CAFÉ</b> Nova-2.5', 'Aster &amp; Nova-2.5 <script>noise</script>')
        self.insert('café nova-2.5', 'Aster & Nova-2.5', 'Feed B')
        self.insert('', '<style>nothing</style> the and')
        self.insert('', 'the and')
        self.group()
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (1,), (2,), (3,)])

    def test_inline_markup_preserves_identifiers_and_blocks_separate_words(self):
        self.assertEqual(
            grouper._tokens('Open<b>A<i>I</i></b> Nova-<span>2.5</span>'
                            '<script>hidden</script><div>block</div><p>words<br>here</p>'),
            {"openai", "nova-2.5", "block", "words", "here"},
        )
        self.insert('Open<b>AI</b> Nova-2.5', '')
        self.insert('OpenAI Nova-2.5', '', 'Feed B')
        self.assertEqual(self.group(), grouper.GroupResult(2, 1, 0))
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (1,)])

    def test_collected_oversized_character_references_do_not_block_grouping(self):
        huge = '9' * 4400
        padded = '0' * 4400 + '65'
        feed = (
            '<rss><channel>'
            '<item><title>OpenAI Nova launch</title><link>https://example.com/1</link>'
            '<description><![CDATA[OpenAI Nova announcement]]></description></item>'
            '<item><title>OpenAI Nova launch</title><link>https://example.com/2</link>'
            f'<description><![CDATA[OpenAI Nova announcement &#{huge}; '
            f'<span title="&#{huge};">&#{padded};</span>]]></description></item>'
            '<item><title>Ocean cleanup effort</title><link>https://example.com/3</link>'
            '<description>Ocean cleanup effort</description></item>'
            '</channel></rss>'
        ).encode('utf-8')
        sources = collector.load_sources(self.sources_path)
        now = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.assertEqual(collector.collect(sources[:1], self.db, fetch=lambda url: feed, now=now).new_items, 3)
        self.assertIn(f'&#{huge};', self.query("SELECT summary FROM items WHERE id = 2")[0][0])
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "group: 3 items assigned; 0 stories ready; 0 updates pending\n")
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (1,), (2,)])
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "group: 0 items assigned; 0 stories ready; 0 updates pending\n")
        self.assertEqual(grouper._tokens(f'Nova&#{padded};I &#{huge} end'), {"novaai", "end"})

    def test_numeric_character_references_in_text_and_attributes(self):
        huge = '9' * 4400
        padded = '0' * 4400
        cases = [
            ('Open&#65;I', {'openai'}),
            (f'Open&#{padded}65;I', {'openai'}),
            (f'Open&#x{padded}41;I', {'openai'}),
            (f'Alpha&#{huge};Beta', {'alpha', 'beta'}),
            (f'Alpha&#{huge} Beta', {'alpha', 'beta'}),
            (f'Alpha&#x{"f" * 4400};Beta', {'alpha', 'beta'}),
            ('Alpha&#1114112;Beta &#x110000;Gamma', {'alpha', 'beta', 'gamma'}),
            (f'Open<span title="&#{huge};">AI</span>', {'openai'}),
        ]
        for text, expected in cases:
            with self.subTest(text=text[:60]):
                self.assertEqual(grouper._tokens(text), expected)

    def test_similarity_requires_two_tokens_and_shared_title(self):
        self.assertEqual(grouper._similarity(grouper._vector("Alpha", ""),
                                             grouper._vector("Alpha", "")), 0)
        # Shared summary boilerplate must not substitute for a shared title word.
        left = grouper._vector("Mars mission", "Read more latest news coverage")
        right = grouper._vector("Ocean cleanup", "Read more latest news coverage")
        self.assertEqual(grouper._similarity(left, right), 0)
        self.insert("Mars mission", "Read more latest news coverage")
        self.insert("Ocean cleanup", "Read more latest news coverage", "Feed B")
        self.group()
        self.assertEqual(self.query("SELECT COUNT(*) FROM stories"), [(2,)])

    def test_similarity_threshold_and_title_weight(self):
        left = grouper._vector("alpha beta", "alpha gamma")
        self.assertEqual(left.weights, {"alpha": 3, "beta": 2, "gamma": 1})
        right = grouper._vector("alpha delta", "gamma")
        self.assertGreater(grouper._similarity(left, right), 0)
        with mock.patch.object(grouper, "MATCH_THRESHOLD", 1.0):
            self.insert("alpha beta", "alpha gamma")
            self.insert("alpha delta", "gamma")
            self.insert("alpha beta", "alpha gamma", "Feed B")
            self.group()
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (2,), (1,)])

    def test_score_exactly_at_threshold_matches(self):
        # Squared cosine is 121/400, so cosine is exactly 0.55.
        self.insert("epsilon", "delta epsilon")
        self.insert("alpha beta gamma delta epsilon", "alpha beta gamma epsilon", "Feed B")
        self.group()
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (1,)])

    def test_highest_score_and_lowest_id_tiebreak(self):
        self.group()
        self.execute("INSERT INTO stories (id) VALUES (10)")
        self.execute("INSERT INTO stories (id) VALUES (2)")
        self.insert("Aster unveils Nova AI model", SUMMARY, story=2)
        self.insert(LAUNCH, SUMMARY, story=10)
        item = self.insert(LAUNCH, SUMMARY, "Feed B")
        self.group()
        self.assertEqual(self.query("SELECT story_id FROM items WHERE id = ?", (item,)), [(10,)])
        # The lower id wins a tie even though the higher id was encountered first.
        self.execute("UPDATE items SET story_id = 2 WHERE id = 1")
        self.execute("UPDATE items SET title = ? WHERE id = 1", (LAUNCH,))
        self.execute("UPDATE items SET id = 20 WHERE id = 1")
        tie = self.insert(LAUNCH, SUMMARY, "Feed C")
        self.group()
        self.assertEqual(self.query("SELECT story_id FROM items WHERE id = ?", (tie,)), [(2,)])

    def test_mathematically_equal_scores_tie_across_different_weights(self):
        self.group()
        self.execute("INSERT INTO stories (id) VALUES (10)")
        self.execute("INSERT INTO stories (id) VALUES (2)")
        self.insert("Alpha Beta", "Alpha Beta", story=10)
        self.insert("Alpha Beta", "", story=2)
        item = self.insert("Alpha Beta", "", "Feed B")
        self.group()
        self.assertEqual(self.query("SELECT story_id FROM items WHERE id = ?", (item,)), [(2,)])

    def test_trimmed_source_names_and_missing_trust(self):
        self.sources_path.write_text(json.dumps([
            {"name": "  Feed A  ", "url": "https://example.com/a", "trusted": True},
            {"name": "Feed B", "url": "https://example.com/b"},
        ]), encoding="utf-8")
        self.insert("Alpha Beta", "", "Feed A")
        self.insert("Gamma Delta", "", "Feed B")
        self.assertEqual(self.group(), grouper.GroupResult(2, 1, 0))
        self.assertEqual(self.query("SELECT ready_to_write FROM stories ORDER BY id"), [(1,), (0,)])

    def test_missing_date_fallback_and_collect_after_group(self):
        data = (ROOT / "tests/fixtures/rss.xml").read_bytes()
        sources = collector.load_sources(self.sources_path)
        result = collector.collect(sources[:1], self.db, fetch=lambda url: data, now=NOW)
        self.assertEqual(result.new_items, 3)
        self.assertEqual(self.query("SELECT published FROM items WHERE link LIKE '%third-guid'"),
                         [(NOW.isoformat(timespec="seconds"),)])
        self.group()
        self.insert("Third Item", "", "Feed B")
        self.group()
        self.assertEqual(self.query("SELECT COUNT(DISTINCT story_id) FROM items "
                                    "WHERE title = 'Third Item'"), [(1,)])
        self.assertEqual(collector.collect(sources[:1], self.db, fetch=lambda url: data, now=NOW).new_items, 0)
        new_feed = b"<rss><channel><item><title>Fresh feed item</title><link>https://example.com/new</link></item></channel></rss>"
        self.assertEqual(collector.collect(sources[:1], self.db, fetch=lambda url: new_feed, now=NOW).new_items, 1)
        self.assertEqual(self.group().assigned, 1)

    def test_fresh_database_schema_and_boolean_constraints(self):
        fresh = self.root / "fresh" / "news.db"
        self.assertEqual(grouper.group(collector.load_sources(self.sources_path), fresh, now=NOW),
                         grouper.GroupResult(0, 0, 0))
        with sqlite3.connect(fresh) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name = 'items_story_id'").fetchone(),
                             ("items_story_id",))
            for column in ("ready_to_write", "has_article", "needs_update"):
                with self.subTest(column=column), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(f"INSERT INTO stories ({column}) VALUES (2)")

    def test_rollback_restores_schema_and_assignments(self):
        self.insert()
        self.insert("different ocean discovery", "")
        original = grouper._vector
        calls = 0

        def fail_after_first(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("injected failure")
            return original(*args)

        with mock.patch.object(grouper, "_vector", side_effect=fail_after_first):
            with self.assertRaisesRegex(RuntimeError, "injected failure"):
                self.group()
        self.assertEqual(self.query("SELECT story_id FROM items"), [(None,), (None,)])
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name IN ('stories', 'items_story_id')"), [])

    def test_rollback_restores_existing_update_flags(self):
        self.insert()
        self.group()
        self.execute("UPDATE stories SET has_article = 1, ready_to_write = 0")
        self.insert(source="Feed B")
        self.execute("CREATE TRIGGER fail_ready BEFORE UPDATE OF ready_to_write ON stories "
                     "BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.group()
        self.assertEqual(self.query("SELECT needs_update, ready_to_write FROM stories"), [(0, 0)])
        self.assertEqual(self.query("SELECT story_id FROM items ORDER BY id"), [(1,), (None,)])

    def cli(self, sources=None, db=None, command="group", env=None):
        return subprocess.run(
            [sys.executable, str(ROOT / "newsroom.py"), command, "--sources",
             str(sources or self.sources_path), "--db", str(db or self.db)],
            text=True, capture_output=True, check=False, env=env,
        )

    def test_real_cli_success_and_counts(self):
        now = datetime.now(timezone.utc).isoformat()
        self.insert(published=now)
        self.insert("Aster unveils Nova AI model", source="Feed B", published=now)
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "group: 2 items assigned; 1 stories ready; 0 updates pending\n")
        self.assertEqual(self.cli().stdout, "group: 0 items assigned; 1 stories ready; 0 updates pending\n")
        self.execute("UPDATE stories SET has_article = 1, needs_update = 1")
        self.assertEqual(self.cli().stdout, "group: 0 items assigned; 0 stories ready; 1 updates pending\n")

    def test_concurrent_cli_runs_do_not_duplicate_assignments(self):
        now = datetime.now(timezone.utc).isoformat()
        self.insert(published=now)
        self.insert("Aster unveils Nova AI model", source="Feed B", published=now)
        args = [sys.executable, str(ROOT / "newsroom.py"), "group", "--sources",
                str(self.sources_path), "--db", str(self.db)]
        processes = [subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(2)]
        results = [process.communicate(timeout=10) for process in processes]
        self.assertEqual([process.returncode for process in processes], [0, 0], results)
        self.assertEqual(sorted(out for out, _ in results), [
            "group: 0 items assigned; 1 stories ready; 0 updates pending\n",
            "group: 2 items assigned; 1 stories ready; 0 updates pending\n",
        ])
        self.assertEqual(self.query("SELECT COUNT(*) FROM stories"), [(1,)])

    def test_cli_invalid_sources_never_changes_database(self):
        self.insert()
        before = self.db.read_bytes()
        for contents in ('{bad json', '[]', '[{"name":"x","url":"https://x","trusted":"yes"}]'):
            self.sources_path.write_text(contents, encoding="utf-8")
            result = self.cli()
            self.assertEqual(result.returncode, 2)
            self.assertTrue(result.stderr.startswith("error: "))
            self.assertEqual(self.db.read_bytes(), before)
        result = self.cli(sources=self.root / "missing", db=self.root / "new" / "db")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.root / "new").exists())
        self.sources_path.write_bytes(b'\xff')
        self.assertEqual(self.cli().returncode, 2)
        self.assertEqual(self.db.read_bytes(), before)

    def test_cli_source_decoding_failures_leave_databases_untouched(self):
        self.insert()
        self.group()
        self.insert(source="Feed B")
        before = self.db.read_bytes()
        cases = {
            "oversized integer": (
                '[{"name":"x","url":"https://x","trusted":' + '9' * 5000 + '}]',
                "limit",
            ),
            "excessive nesting": ('[' * 2000 + '0' + ']' * 2000, "recursion"),
        }
        env = {**os.environ, "PYTHONINTMAXSTRDIGITS": "4300"}
        for label, (contents, message) in cases.items():
            self.sources_path.write_text(contents, encoding="utf-8")
            for command in ("group", "collect"):
                for db in (self.db, self.root / "new" / "news.db"):
                    with self.subTest(case=label, command=command, db=db):
                        result = self.cli(db=db, command=command, env=env)
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertEqual(result.stdout, "")
                        self.assertTrue(result.stderr.startswith("error: "), result.stderr)
                        self.assertIn(message, result.stderr.lower())
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertEqual(self.db.read_bytes(), before)
                        self.assertFalse((self.root / "new").exists())

    def test_cli_database_error(self):
        result = self.cli(db=self.root)  # A directory is not a SQLite database.
        self.assertEqual(result.returncode, 1)
        self.assertTrue(result.stderr.startswith("error: "))
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
