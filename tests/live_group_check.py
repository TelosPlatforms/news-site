"""Manual real-model quality check: python3 tests/live_group_check.py."""
import json
import sqlite3
import sys
import tempfile
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import collector
import grouper
from model_client import ModelError


def main():
    headlines = json.loads((ROOT / "tests/fixtures/group_headlines.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "headlines.db"
        now = datetime.now(timezone.utc)
        with collector.open_db(path) as db:
            for index, row in enumerate(headlines):
                db.execute(
                    "INSERT INTO items (link, title, summary, source, published, collected_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (f"https://example.com/{index}", row["title"], row["summary"], row["source"],
                     now.isoformat(), now.isoformat()),
                )
        try:
            with mock.patch.object(grouper.page_fetch, "fetch_page_result", return_value=({"text": "Headline fixture: no linked article."}, None)):
                grouper.group([], path, now=now)
        except (ModelError, sqlite3.Error, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        with sqlite3.connect(path) as db:
            for story, source, title in db.execute(
                "SELECT story_id, source, title FROM items ORDER BY story_id, id"
            ):
                print(f"story {story}: {source}: {title}")
        print("Inspect: Anthropic, Google, chip exports, and Muses should each group; "
              "the two AI-agent stories should remain separate.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
