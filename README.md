# news-site
An automated news website, built ticket by ticket by Product Factory (test project).

A small static news site. A Python standard-library collector reads AI news
feeds into a SQLite database, and a build script reads stories from
`data/stories.json` and writes a front page to `public/index.html`, newest
first.

The pipeline so far:

1. `python3 newsroom.py collect` — fetch AI news feeds and store new items in
   `data/news.db`.
2. `python3 build.py` — render the front page from `data/stories.json`.

Connecting collected items to the rendered page comes in a later ticket.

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
| `trusted` | Optional boolean; `true` for primary lab blogs, `false` otherwise. |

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
unique or `collect` exits 2 with `error: …` before fetching anything.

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

The collector tests use saved feed files under `tests/fixtures/` and never
touch the network. The database is built in a temporary directory.

## Layout

- `newsroom.py` — pipeline CLI; currently the `collect` command.
- `collector.py` — feed collection: load sources, fetch, parse RSS/Atom,
  clean links and write to SQLite.
- `sources.json` — the list of AI news feeds to collect.
- `build.py` — build script (load, validate, sort, render).
- `data/` — `stories.json` (source data) and `news.db` (SQLite, generated).
- `public/` — build output (`index.html`); generated, not committed.
- `tests/` — `unittest` tests for the collector and the build script, with
  saved feed fixtures in `tests/fixtures/`.
