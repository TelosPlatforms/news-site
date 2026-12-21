"""Build a static news front page from a JSON list of stories.

Standard library only. Run from the repo root with ``python3 build.py``.
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA = ROOT / "data" / "stories.json"
DEFAULT_OUT = ROOT / "public" / "index.html"

REQUIRED_FIELDS = ("title", "source", "link", "published", "summary")


class StoryError(ValueError):
    """A story is missing or has an invalid field."""


def _require_string(story: Any, field: str, position: int) -> str:
    if not isinstance(story, dict):
        raise StoryError(f"story {position}: expected an object")
    value = story.get(field)
    if not isinstance(value, str) or not value.strip():
        raise StoryError(f'story {position}: missing field "{field}"')
    return value


def _parse_published(value: str, position: int) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise StoryError(
            f'story {position}: invalid "published" value (expected ISO 8601 with a timezone)'
        ) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StoryError(
            f'story {position}: "published" must include a timezone'
        )
    return parsed


def load_stories(path: str | Path) -> list[dict]:
    """Read and validate stories from ``path``.

    Raises :class:`StoryError` for invalid data and ``json.JSONDecodeError``
    for malformed JSON.
    """
    with open(path, "r", encoding="utf-8") as handle:
        raw = json.load(handle)

    if not isinstance(raw, list):
        raise StoryError("top-level value must be a list of stories")

    stories: list[dict] = []
    # 1-based position for human-readable error messages.
    for position, item in enumerate(raw, start=1):
        title = _require_string(item, "title", position)
        source = _require_string(item, "source", position)
        link = _require_string(item, "link", position)
        published = _require_string(item, "published", position)
        summary = _require_string(item, "summary", position)

        if not (link.startswith("http://") or link.startswith("https://")):
            raise StoryError(
                f'story {position}: "link" must start with http:// or https://'
            )

        stories.append(
            {
                "title": title,
                "source": source,
                "link": link,
                "published": published,
                "summary": summary,
                "_datetime": _parse_published(published, position),
            }
        )
    return stories


def sort_stories(stories: list[dict]) -> list[dict]:
    """Return ``stories`` sorted by published datetime, newest first."""
    return sorted(stories, key=lambda story: story["_datetime"], reverse=True)


def _display_time(parsed: datetime) -> str:
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def render_page(stories: list[dict]) -> str:
    """Return the complete HTML page for already-sorted ``stories``."""
    articles = []
    for story in stories:
        title = html.escape(story["title"], quote=True)
        source = html.escape(story["source"], quote=True)
        link = html.escape(story["link"], quote=True)
        summary = html.escape(story["summary"], quote=True)
        published = story["_datetime"]
        iso = html.escape(published.isoformat(), quote=True)
        display = html.escape(_display_time(published), quote=True)
        articles.append(
            f"""      <article class="story">
        <h2><a href="{link}">{title}</a></h2>
        <p class="meta"><span class="source">{source}</span> \u00b7 <time datetime="{iso}">{display}</time></p>
        <p class="summary">{summary}</p>
      </article>"""
        )

    if articles:
        body = "\n".join(articles)
    else:
        body = '      <p class="empty">No stories yet.</p>'

    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>News</title>
    <style>
      body {{ font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 42rem; padding: 0 1rem; line-height: 1.5; }}
      article.story {{ border-bottom: 1px solid #ddd; padding: 1rem 0; }}
      .meta {{ color: #555; font-size: 0.9rem; }}
      .summary {{ margin: 0.5rem 0 0; }}
    </style>
  </head>
  <body>
    <main>
      <h1>News</h1>
{body}
    </main>
  </body>
</html>
"""


def build(data_path: str | Path, out_path: str | Path) -> int:
    """Load, sort and render stories, then write the output file."""
    stories = sort_stories(load_stories(data_path))
    page = render_page(stories)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    return len(stories)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the news front page.")
    parser.add_argument("--data", default=str(DEFAULT_DATA), help="path to stories.json")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="path to write index.html")
    args = parser.parse_args(argv)

    try:
        count = build(args.data, args.out)
    except (StoryError, json.JSONDecodeError, FileNotFoundError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"wrote {count} stories to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
