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
| `trusted` | Optional boolean; defaults to `false`. A `true` source can make a story ready on its own. |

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

The command needs no network access. It creates missing SQLite tables and
assigns each previously unassigned item, in item ID order, to one existing or
new story. It prints `group: N items assigned; M stories ready; U updates
pending` for the current database state. Invalid or unreadable sources exit 2;
database errors exit 1, with an `error: …` message on stderr. Schema creation,
assignments and state changes are committed together, and concurrent group runs
are serialized. Re-running without new items does not create stories or mark
updates again.

For matching, each new item is compared to members of existing stories whose
publication instants fall in the inclusive 48 hours up to the run's UTC time,
including members assigned earlier in the same run. Timestamps are compared as
instants, including their offsets; the collector uses collection time when a
feed has no usable date. Older and future-dated items are still assigned, but
cannot serve as matching candidates on that run. Matching compares each
member's title and summary after removing HTML tags and script/style content,
preserving text across inline tags and separating HTML blocks. Entities are
decoded, with out-of-range numeric references replaced safely, before
case-folding, tokenizing Unicode words and removing common stop words. Internal
hyphens and periods are kept in identifiers. Unique title tokens have weight 2
and summary tokens weight 1, added when present in both.
The cosine similarity must be at least 0.55, with at least two shared tokens
overall and at least one shared title token. The highest member score wins;
ties go to the lowest story ID. Existing assignments are never merged or
reclustered. This heuristic can split paraphrases or bad dates and merge similar
wording about different events; matching is currently done in memory and may
need revisiting as the feed set grows.

Readiness is recomputed for every story on every run using **all** its assigned
items, not only recent ones. A story without an article is ready if it has at
least two distinct source names or any source currently marked `trusted: true`.
Changes to trust or the sources list therefore take effect on the next run,
even if no items were added. A story with an article is never ready for a new
article; adding an item to it sets its persistent update-needed flag instead.

The SQLite `stories` table records `ready_to_write`, `has_article` and
`needs_update` as 0/1 flags; `items.story_id` identifies the assigned story.
Until an article writer exists, these flags are the handoff: a future writer
must atomically set `has_article` and clear `ready_to_write` when creating an
article, and clear `needs_update` only after applying an update. Grouping never
clears `needs_update`. None of these database records are read by `build.py`.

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
databases and source files; they never touch the network. The grouper tests
also exercise the real CLI, matching, readiness, update state and rollback.

## Layout

- `newsroom.py` — pipeline CLI with `collect` and `group` commands.
- `collector.py` — feed collection: load sources, fetch, parse RSS/Atom,
  clean links and write to SQLite.
- `grouper.py` — group SQLite items into stories and maintain their state.
- `sources.json` — the list of AI news feeds to collect.
- `build.py` — build script (load, validate, sort, render).
- `data/` — `stories.json` (source data) and `news.db` (SQLite, generated).
- `public/` — build output (`index.html`); generated, not committed.
- `tests/` — `unittest` tests for the collector, grouper and build script, with
  saved feed fixtures in `tests/fixtures/`.
