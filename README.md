# news-site
An automated news website, built ticket by ticket by Product Factory (test project).

A small static news site. A Python standard-library build script reads stories
from `data/stories.json` and writes a front page to `public/index.html`, newest
first.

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

## Layout

- `build.py` — build script (load, validate, sort, render).
- `data/` — `stories.json`, the source data.
- `public/` — build output (`index.html`); generated, not committed.
- `tests/` — `unittest` tests for the build script.
