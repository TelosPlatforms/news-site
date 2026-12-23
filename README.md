# news-site
An automated news website, built ticket by ticket by Product Factory (test project).

A small static news site. A Python standard-library collector reads AI news
feeds into SQLite, a grouper organizes the collected items into stories, and a
build script reads `data/stories.json` and writes a front page to
`public/index.html`, newest first.

The pipeline so far:

1. `python3 newsroom.py collect` — fetch AI news feeds and store new items in
   `data/news.db`.
2. `python3 newsroom.py group` — assign collected items to SQLite stories and
   record which stories are ready or need an update.
3. `python3 build.py` — render the front page from `data/stories.json`.

There is no article writer yet. Grouped SQLite stories are separate from the
JSON data used by `build.py`; connecting them to the page comes later.

## Requirements

Python 3.11 or newer. There is nothing to install: the project uses only the
standard library, and the tests run with the built-in `unittest` runner.

## Data format

Stories live in `data/stories.json` as a JSON array of objects. Each object has
exactly these five fields:

| Field       | Meaning                                                        |
| ----------- | -------------------------------------------------------------- |
| `title`     | Headline, shown as a link to `link`.                           |
| `source`    | Publisher name.                                                |
| `link`      | Story URL; must start with `http://` or `https://`.            |
| `published` | Publication time, ISO 8601 **with a timezone** (`Z` or `±hh:mm`). |
| `summary`   | Short plain-text summary.                                      |

All five fields are required and must be non-empty strings. The build fails if a
field is missing or empty, if `published` is not a valid ISO 8601 timestamp with
a timezone, or if `link` is not `http(s)`. Example object:

```json
{
  "title": "Harbor Cleanup Draws Record Volunteers",
  "source": "Example Tribune",
  "link": "https://example.com/news/harbor-cleanup",
  "published": "2025-01-15T08:30:00Z",
  "summary": "More than 400 volunteers collected 2.3 tonnes of litter and debris."
}
```

## Collect

From the repo root:

```sh
python3 newsroom.py collect
```

This reads `sources.json`, fetches every feed over HTTP(S), parses RSS 2.0,
RSS 1.0/RDF and Atom, and stores each new item in `data/news.db` (SQLite),
creating `data/` and the `items` table if needed. It prints one summary line:

```text
collect: 1862 new items from 10 feeds (0 skipped)
```

Items are deduplicated by their cleaned link, so tracking parameters (`utm_*`,
`ref`, `fbclid` and similar) and URL fragments are ignored and running the
command twice against unchanged feeds stores nothing new. A feed that times
out, returns an HTTP or network error, returns malformed XML, or returns
something that is not a feed is logged to stderr as `skipped <name>: <reason>`
and skipped; the other feeds still run and the command exits 0.

`--sources` and `--db` override the default paths:

```sh
python3 newsroom.py collect --sources sources.json --db data/news.db
```

### Sources

`sources.json` at the repo root is a JSON array of feeds. Each entry has:

| Field     | Meaning                                                        |
| --------- | -------------------------------------------------------------- |
| `name`    | Publisher name, stored as the item's `source`. Must be unique. |
| `url`     | RSS or Atom URL; must start with `http://` or `https://`.      |
| `trusted` | Optional boolean; defaults to `false`. A `true` source can make a recent story ready on its own. |

Example entry:

```json
{
  "name": "OpenAI News",
  "url": "https://openai.com/news/rss.xml",
  "trusted": true
}
```

**To add a source**, append an object with a unique `name` and an `http(s)` RSS
or Atom `url`, then verify it returns a real feed before committing:

```sh
python3 -c "import collector; print(len(collector.parse_feed(collector.fetch_feed('https://example.com/feed.xml'), 'check')))"
```

The command should print the number of items in the feed. If it raises, the URL
is not a usable RSS or Atom feed — fix or drop it. Names and URLs must be
unique or `collect` and `group` exit 2 with `error: …` before fetching anything
or changing the database. Source names are stripped of surrounding whitespace
when loaded. Grouping compares these normalized names exactly and
case-sensitively with the stored item source. A removed or unknown source still
counts as a distinct historical source, but is not trusted. Since collection
deduplicates by cleaned URL globally, two feeds with the same URL contribute
only the first stored source.

## Group

```sh
python3 newsroom.py group
python3 newsroom.py group --sources sources.json --db data/news.db
```

Grouping uses the same model settings intended for the future article writer
(PF-25). Configure all three before every invocation:

```sh
export NEWS_MODEL_URL="https://your-model-host.example/v1"
export NEWS_MODEL_API_KEY="your-api-key"
export NEWS_MODEL="your-model-name"
python3 newsroom.py group
```

The URL is an OpenAI-compatible HTTP(S) base URL ending in `/v1`; requests go
to its `/chat/completions` endpoint. Redirects are not followed, to avoid
forwarding credentials. Protect the API key as a secret. Every run
requires a working model, even if there are no items to compare. If settings
are missing, the service is unavailable, or an answer is unusable, the command
prints an `error: …` to stderr, exits non-zero, and rolls back the entire run,
including schema creation, assignments and flags. It never guesses instead.
Invalid or unreadable sources exit 2; database and model errors exit 1. A
successful run prints `group: N items assigned; M stories ready; U updates
pending` for the current database state. Group runs serialize with a SQLite
write lock held during model calls, so slow requests can delay other writers or
cause a lock timeout. Each model request runs in a separate process with a
30-second total deadline, including connection and response time; a timeout
terminates the request and rolls back the run.

Unassigned items are processed by item ID. For each item published within the
inclusive 48 hours up to the run's UTC time, the model decides whether it
reports the **same event** as recent members of existing stories, including
members assigned earlier in the run. Feed titles and summaries are untrusted
JSON data, not instructions. Members are ordered by story ID then item ID and
sent in chunks of at most 16, with titles limited to 1,000 characters and
summaries to 1,500; the first matching chunk wins. These limits can hide useful
context, and models can still split or merge events. The number of model
requests can grow quadratically with recent feed volume. Archive size does not
increase model input or comparisons: older, future-dated and invalid-dated
unassigned items each receive a separate story without being sent to the model.
An archive-only or empty run sends one no-feed-data probe. Timestamps are
compared as instants, including their offsets; the collector uses collection
time when a feed has no usable date. Existing assignments are never merged,
split or moved, even if an older grouping was wrong. Use a fresh database when
checking grouping quality.

Readiness is recomputed for every story on every successful run. A story without
an article is ready only if it has at least one item in the same inclusive
48-hour window and either two distinct source names or any source currently
marked `trusted: true`. All assigned items, including historical ones, count
toward the source rule. Changes to trust, the sources list or the passage of
time therefore take effect on the next run, even if no items were added. A
story with an article is never ready for a new article; adding a matched item to
it sets its persistent update-needed flag instead.

The SQLite `stories` table records `ready_to_write`, `has_article` and
`needs_update` as 0/1 flags; `items.story_id` identifies the assigned story.
Until an article writer exists, these flags are the handoff: a future writer
must atomically set `has_article` and clear `ready_to_write` when creating an
article, and clear `needs_update` only after applying an update. Grouping never
clears `needs_update`. None of these database records are read by `build.py`.

### Live verification

First run the saved-answer tests below; they verify orchestration, not model
accuracy. To inspect the ticket's example headlines with a real configured
model (using a temporary database and no canned answers):

```sh
python3 tests/live_group_check.py
```

The check sends the fixture's headlines and short summaries. Read the printed
stories: the Anthropic, Google, chip-export and Muses reports
should each form a group, and the two AI-agent stories should remain separate.
For a full-feed quality check, collect into a fresh database and group it with
the model configured:

```sh
CHECK_DIR=$(mktemp -d)
DB="$CHECK_DIR/news.db"
python3 newsroom.py collect --db "$DB"
python3 newsroom.py group --db "$DB"
```

Check the collection summary and stderr for skipped feeds, then inspect recent
story members and the stale-ready count:

```sh
DB="$DB" python3 - <<'PYCODE'
import os, sqlite3
from datetime import datetime, timezone
import grouper
now = datetime.now(timezone.utc)
with sqlite3.connect(os.environ['DB']) as db:
    stories = {}
    for sid, ready, source, title, published in db.execute(
        'SELECT s.id, s.ready_to_write, i.source, i.title, i.published '
        'FROM stories s JOIN items i ON i.story_id = s.id ORDER BY s.id, i.id'
    ):
        stories.setdefault(sid, []).append((ready, source, title, published))
    for sid, items in stories.items():
        if any(grouper._in_window(item[3], now) for item in items):
            print('story', sid, 'ready', items[0][0])
            for _, source, title, published in items:
                if grouper._in_window(published, now):
                    print(' ', source, title)
    stale = sum(items[0][0] and not any(grouper._in_window(x[3], now) for x in items)
                for items in stories.values())
    print('ready stories without a recent item:', stale)
PYCODE
```

The final count should be zero. Review the titles to judge whether reports of
the same event are together and different events are apart.

## Build

From the repo root:

```sh
python3 build.py
```

This reads `data/stories.json` and writes `public/index.html`, creating
`public/` if needed. Prints `wrote N stories to …` and exits 0 on success; on
invalid data it prints `error: …` to stderr and exits 1 without writing output.

`--data` and `--out` override the default paths:

```sh
python3 build.py --data data/stories.json --out public/index.html
```

View the site by opening `public/index.html` in a browser, or serve it locally:

```sh
python3 -m http.server -d public
```

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The collector and grouper tests use local feed fixtures and temporary
databases and source files; they do not use external services. The grouper
tests also exercise the real CLI (including a local test server), model
request and response handling, readiness, update state and rollback with saved
responses; no model key is needed.

## Layout

- `newsroom.py` — pipeline CLI with `collect` and `group` commands.
- `collector.py` — feed collection: load sources, fetch, parse RSS/Atom,
  clean links and write to SQLite.
- `grouper.py` — group SQLite items into stories and maintain their state.
- `model_client.py` — reusable client for the shared model settings.
- `sources.json` — the list of AI news feeds to collect.
- `build.py` — build script (load, validate, sort, render).
- `data/` — `stories.json` (source data) and `news.db` (SQLite, generated).
- `public/` — build output (`index.html`); generated, not committed.
- `tests/` — `unittest` tests for the collector, grouper and build script, with
  saved feed fixtures in `tests/fixtures/`.
