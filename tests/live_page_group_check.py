"""Inspect real pages with a configured model at the captured feed time."""
import json
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import collector
import grouper
from model_client import ModelError


def main():
    rows = json.loads((ROOT / 'tests/fixtures/group_pages.json').read_text(encoding='utf-8'))
    now = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'news.db'
        with collector.open_db(path) as db:
            for row in rows:
                db.execute('INSERT INTO items (link, title, summary, source, published, collected_at) VALUES (?, ?, ?, ?, ?, ?)',
                           (row['link'], row['title'], row['summary'], row['source'], row['published'], now.isoformat()))
        try:
            result = grouper.group([], path, now=now)
        except (ModelError, sqlite3.Error, OSError) as exc:
            print(f'error: {exc}', file=sys.stderr)
            return 1
        with sqlite3.connect(path) as db:
            for story, ready, source, title in db.execute('SELECT items.story_id, stories.ready_to_write, source, title FROM items LEFT JOIN stories ON stories.id=items.story_id ORDER BY items.id'):
                print(f'story {story} ready={ready}: {source}: {title}')
        print(f'{result.assigned} assigned; inspect EIM-1 and METR pairs and separate controls.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
