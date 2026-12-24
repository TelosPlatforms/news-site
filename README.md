# news-site
An automated news website, built ticket by ticket by Product Factory (test project).

A small static news site. A Python standard-library collector reads AI news
feeds into SQLite, a grouper organizes the collected items into stories, a
writer creates Markdown articles, and a build script reads `data/stories.json`
and writes a front page to `public/index.html`, newest first.

The pipeline so far:

1. `python3 newsroom.py collect` — fetch AI news feeds and store new items in
   `data/news.db`.
2. `python3 newsroom.py group` — assign collected items to SQLite stories and
   record which stories are ready or need an update.
3. `python3 newsroom.py write` — create or update articles from grouped stories.
4. `python3 build.py` — render the front page from `data/stories.json`.

Grouped SQLite stories and Markdown articles are separate from the JSON data
used by `build.py`; connecting them to the page comes later.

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

Grouping uses the same model settings as the article writer. Configure all
three before every invocation:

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
The writer sets `has_article` and clears `ready_to_write` on creation, and
clears `needs_update` only after applying an update. Grouping never clears
`needs_update`. None of these database records are read by `build.py`.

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

## Write

Configure `NEWS_MODEL_URL`, `NEWS_MODEL_API_KEY` and `NEWS_MODEL` as above,
then run:

```sh
python3 newsroom.py write
python3 newsroom.py write --db data/news.db --articles-dir articles
```

Unlike `group`, `write` accepts any HTTP(S) API base URL (for example
`https://host/v1` or `https://host/custom`) or the full
`https://host/v1/chat/completions` endpoint. It appends `/chat/completions`
only to a base URL. Internationalized hostnames are sent in IDNA ASCII form.
URLs cannot include credentials, a query or a fragment.
Both commands use the shared client, which rejects redirects and bounds model
requests and responses. Missing settings exit 2 before accessing the database
or output directory. Run `group` first; an absent or ungrouped database is an
error. Empty queues do not contact the model. The command reports created,
updated and failed counts, continues after individual failures, and exits 1 if
any failed. It does not read `sources.json`.

Each ready story produces `articles/<UTC-date>-<safe-slug>-<story-id>.md`;
the ID distinguishes identical titles. The default directory and database are
relative to this repository, regardless of the current directory. YAML front
matter contains a title, the original UTC date, `updated: null` or a UTC ISO
timestamp, and distinct source names and links. The Markdown body ends with a
source list and must be nonempty and at most 500 words, including that
list but excluding front matter. Thin sources should produce short briefs, not
padding. The simple count replaces ordinary `[text](url)` links
with their labels, then counts whitespace-separated tokens. It does not parse
Markdown: even list markers and heading markers count as tokens, so the result
may differ from the number of visible words. The model is asked
for plain paragraphs and ordinary links, without headings, lists, code blocks,
tables, images, HTML or reference links; other formatting is not rejected.

Before each model call the writer fetches each linked page and extracts its HTML
paragraphs and list items in page order (up to 12,000 characters per page,
reading at most 1 MiB of each response and decompressing at most 1 MiB for
gzip-encoded pages). It skips scripts, navigation, headers, footers and asides,
and sections identifiable by common navigation, sidebar and related-content
roles or names. This is a heuristic: unmarked navigation and unrelated content
can remain, and relevant text inside excluded sections can be lost.
Each page has an eight-second total deadline, including DNS and redirects. It
follows up to five redirects, including 308, only to public HTTP(S) addresses;
DNS answers are checked and connections use those checked addresses. Private,
local and other non-public addresses are not fetched. If a page cannot be read,
is empty, times out, or ends before its advertised content length (when that
length fits within the read limit), a warning identifies the story, item and
page (without its query or fragment), and the writer continues with that item's
feed title and summary. Pages exceeding the limits are intentionally truncated.
No page fetch occurs for an empty queue or when recovering an existing intent.

The model receives source titles, summaries, links and available page text as
untrusted JSON, with instructions to ignore feed and page commands, write from
the sources in its own words, quote at most one short sentence per source and
link all sources. The model is asked to include important facts, caveats, and
previous values or test baselines when supplied, distinguishing what each
number measures, and to explain relevant limitations of the earlier practice
that a change addresses. It is asked not to invent exact figures for qualitative
comparisons or claim that a linked source lacks information merely because the
supplied text omits it. Extraction and its length limit can still omit relevant
context, including information in charts. This is not a guarantee: a human must
review facts, attribution, originality and quotations;
the presence of links does not prove the claims are correct. Review the rendered
article too: unexpected formatting can affect the word count, and an unclosed
code fence or HTML comment can hide the source list. Model-supplied HTML and
links are not checked for safety.
Model calls can incur costs, including duplicate calls from concurrent writers.

The writer stores absolute paths and creation dates in `article_mapping` and
durable intents in `pending_writes` in the same SQLite database. The legacy
`write_reservations` table is retained for recovery of older pending writes.
Updates always use the mapped path, even if `--articles-dir` changes. If the
mapped file is missing, restore it before retrying; relocating the database or
article directory requires preserving or repairing the mapping. Pending writes normally
recover on the next run without another model call. Publication uses an
exclusive file reservation, not an atomic replacement: readers may see a
missing, empty or incomplete article during a write. Before an update, the
displaced file is moved into a private `.news-write-*.tmp.backup` directory
beside the article and checked; these backups are retained even after success.
Protect and periodically archive or remove them when they are no longer needed.

The SQLite lock is held continuously from reservation through finalization, so
grouping and other writers cannot mistake an active reservation for a crashed
one. It serializes writers and grouping, but cannot lock external
editors: do not edit, replace, or relocate articles or backup directories while
`write` is running. An unexpected file at the target is not overwritten. If a
file changes just as it is displaced, it is preserved in the backup directory
and the intent is retained. An ambiguous interruption (for example, during a
partial non-atomic write), a changed reservation, or another conflict requires
manual recovery. Stop writers, inspect the target, the `displaced` backup and
the journal, preserve any valuable files separately, and restore the original
or remove an unowned reservation as appropriate before retrying. A partial reservation is not resumed
automatically: filesystem identifiers can be reused after a crash. Once its
target has been moved aside and any displaced backup verified, delete any
legacy row for that story from `write_reservations` (not its pending intent)
and retry. Do not delete a pending intent or backup without reconciling the
mapping and story state. An external editor modifying the reserved file in
place cannot be excluded by portable APIs.
The writer syncs files and directory entries; Windows and filesystems without
directory fsync cannot provide the same power-loss durability for directory
entries. Sync failures retain the intent. Items grouped after an intent was
prepared remain marked for an update.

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

The collector, grouper and writer tests use local feed fixtures and temporary
databases and source files; they do not use external services. The grouper
tests also exercise the real CLI (including a local test server), model
request and response handling, readiness, update state and rollback with saved
responses; the writer exercises the CLI, a local fake model and recovery; no
model key is needed.

## Layout

- `newsroom.py` — pipeline CLI with `collect`, `group` and `write` commands.
- `collector.py` — feed collection: load sources, fetch, parse RSS/Atom,
  clean links and write to SQLite.
- `grouper.py` — group SQLite items into stories and maintain their state.
- `model_client.py` — reusable client for the shared model settings.
- `page_fetch.py` — bounded public-page fetch and paragraph and list-item extraction for the writer.
- `writer.py` — journaled article creation and updates.
- `articles/` — generated Markdown articles, not yet used by the front page.
- `sources.json` — the list of AI news feeds to collect.
- `build.py` — build script (load, validate, sort, render).
- `data/` — `stories.json` (source data) and `news.db` (SQLite, generated).
- `public/` — build output (`index.html`); generated, not committed.
- `tests/` — `unittest` tests for the collector, grouper, writer and build script, with
  saved feed fixtures in `tests/fixtures/`.
