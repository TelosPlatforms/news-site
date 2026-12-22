"""Collect news items from RSS and Atom feeds into a SQLite database.

Standard library only. Imported by ``newsroom.py`` and by the tests.
"""

from __future__ import annotations

import gzip
import http.client
import json
import logging
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent
DEFAULT_SOURCES = ROOT / "sources.json"
DEFAULT_DB = ROOT / "data" / "news.db"
DEFAULT_TIMEOUT = 20
MAX_BYTES = 10 * 1024 * 1024
USER_AGENT = "news-site-collector/1.0 (+https://github.com/TelosPlatforms/news-site)"

# Query parameters that only track visitors, not content. Lower-cased keys
# starting with "utm_" are removed as well.
TRACKING_PARAMS = {
    "ref",
    "ref_src",
    "ref_url",
    "fbclid",
    "gclid",
    "dclid",
    "gbraid",
    "wbraid",
    "msclkid",
    "yclid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "_hsenc",
    "_hsmi",
    "mkt_tok",
    "cmpid",
    "spm",
}

RDF_NS = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
RSS1_NS = "{http://purl.org/rss/1.0/}"
CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}"
DC_NS = "{http://purl.org/dc/elements/1.1/}"
ATOM_NS = "{http://www.w3.org/2005/Atom}"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  link TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL,
  published TEXT NOT NULL,
  collected_at TEXT NOT NULL,
  story_id INTEGER
);
"""


class SourceError(ValueError):
    """``sources.json`` is missing or has an invalid entry."""


class FeedError(ValueError):
    """A feed response could not be used as a news feed."""


@dataclass
class CollectResult:
    """Outcome of one :func:`collect` run."""

    new_items: int = 0
    feeds_ok: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)


def load_sources(path: str | Path) -> list[dict]:
    """Read and validate the list of feeds from ``path``.

    Raises :class:`SourceError` for invalid data and ``json.JSONDecodeError``
    for malformed JSON.
    """
    with open(path, "r", encoding="utf-8") as handle:
        raw = json.load(handle)

    if not isinstance(raw, list) or not raw:
        raise SourceError("sources file must be a non-empty list of objects")

    sources: list[dict] = []
    seen_names: set[str] = set()
    seen_urls: set[str] = set()
    for position, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise SourceError(f"source {position}: expected an object")

        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise SourceError(f'source {position}: missing field "name"')
        name = name.strip()

        url = entry.get("url")
        if not isinstance(url, str) or not url.strip():
            raise SourceError(f'source {position}: missing field "url"')
        url = url.strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            raise SourceError(
                f'source {position}: "url" must start with http:// or https://'
            )

        trusted = entry.get("trusted", False)
        if not isinstance(trusted, bool):
            raise SourceError(f'source {position}: "trusted" must be a boolean')

        if name in seen_names:
            raise SourceError(f'source {position}: duplicate name "{name}"')
        if url in seen_urls:
            raise SourceError(f'source {position}: duplicate url "{url}"')
        seen_names.add(name)
        seen_urls.add(url)

        sources.append({"name": name, "url": url, "trusted": trusted})

    return sources


def decode_body(data: bytes, content_encoding: str | None) -> bytes:
    """Return ``data`` uncompressed if it is gzipped.

    Some servers send gzipped bodies even when the request did not ask for
    them, so the gzip magic bytes are checked as well as the header.
    """
    if (content_encoding or "").lower() == "gzip" or data.startswith(b"\x1f\x8b"):
        return gzip.decompress(data)
    return data


def fetch_feed(url: str, timeout: int = DEFAULT_TIMEOUT) -> bytes:
    """Fetch ``url`` and return its (decompressed) body as bytes."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise FeedError("feed exceeds 10 MB limit")
        return decode_body(data, response.headers.get("Content-Encoding"))


def _lower_netloc(netloc: str) -> str:
    """Lower-case the host part of ``netloc``, keeping userinfo and port."""
    userinfo = ""
    hostport = netloc
    if "@" in hostport:
        prefix, hostport = hostport.rsplit("@", 1)
        userinfo = prefix + "@"
    if hostport.startswith("["):  # IPv6 literal
        end = hostport.find("]")
        if end != -1:
            return userinfo + hostport[: end + 1].lower() + hostport[end + 1 :]
    if ":" in hostport:
        host, _, port = hostport.partition(":")
        return f"{userinfo}{host.lower()}:{port}"
    return userinfo + hostport.lower()


def clean_link(url: str) -> str:
    """Normalise ``url`` for deduplication.

    Removes tracking query parameters and the fragment, and lower-cases the
    scheme and host. Non-tracking parameters keep their original order.
    """
    parts = urllib.parse.urlsplit(url.strip())
    kept = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not (key.lower().startswith("utm_") or key.lower() in TRACKING_PARAMS)
    ]
    return urllib.parse.urlunsplit(
        (
            parts.scheme.lower(),
            _lower_netloc(parts.netloc),
            parts.path,
            urllib.parse.urlencode(kept),
            "",
        )
    )


def parse_date(text: str | None) -> str | None:
    """Return ``text`` as a UTC ISO 8601 timestamp, or ``None``."""
    if not text or not text.strip():
        return None
    text = text.strip()
    parsed: datetime | None = None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    return (element.text or "").strip()


def _first_text(item: ET.Element, *tags: str) -> str:
    for tag in tags:
        element = item.find(tag)
        if element is not None:
            return _text(element)
    return ""


def _rss_link(item: ET.Element) -> str:
    # RSS 2.0 puts <link> in no namespace; RSS 1.0/RDF puts it in the
    # ``http://purl.org/rss/1.0/`` namespace.
    link = _first_text(item, "link", RSS1_NS + "link")
    if link:
        return link
    guid = item.find("guid")
    if guid is not None:
        permalink = guid.get("isPermaLink")
        text = _text(guid)
        if permalink != "false" and (
            text.startswith("http://") or text.startswith("https://")
        ):
            return text
    return ""


def _parse_rss_item(item: ET.Element, source: str) -> dict:
    return {
        "title": _first_text(item, "title", RSS1_NS + "title"),
        "link": _rss_link(item),
        "source": source,
        "published": parse_date(
            _first_text(item, "pubDate", DC_NS + "date") or None
        ),
        "summary": _first_text(
            item, "description", RSS1_NS + "description", CONTENT_NS + "encoded"
        ),
    }


def _atom_link(entry: ET.Element) -> str:
    fallback = ""
    for link in entry.findall(ATOM_NS + "link"):
        href = link.get("href")
        if not href:
            continue
        rel = link.get("rel")
        if rel is None or rel == "alternate":
            return href
        if not fallback:
            fallback = href
    if fallback:
        return fallback
    entry_id = _text(entry.find(ATOM_NS + "id"))
    if entry_id.startswith("http://") or entry_id.startswith("https://"):
        return entry_id
    return ""


def _parse_atom_entry(entry: ET.Element, source: str) -> dict:
    return {
        "title": _text(entry.find(ATOM_NS + "title")),
        "link": _atom_link(entry),
        "source": source,
        "published": parse_date(
            _first_text(entry, ATOM_NS + "published", ATOM_NS + "updated") or None
        ),
        "summary": _first_text(entry, ATOM_NS + "summary", ATOM_NS + "content"),
    }


def parse_feed(data: bytes, source: str) -> list[dict]:
    """Parse RSS (2.0 or 1.0/RDF) or Atom bytes into item dicts."""
    root = ET.fromstring(data)

    if root.tag == "rss":
        items = root.findall("./channel/item")
        parsed = [_parse_rss_item(item, source) for item in items]
    elif root.tag == RDF_NS + "RDF":
        items = root.findall(RSS1_NS + "item")
        parsed = [_parse_rss_item(item, source) for item in items]
    elif root.tag == ATOM_NS + "feed":
        entries = root.findall(ATOM_NS + "entry")
        parsed = [_parse_atom_entry(entry, source) for entry in entries]
    else:
        raise FeedError(f"unsupported feed root: {root.tag}")

    results: list[dict] = []
    for item in parsed:
        link = clean_link(item["link"])
        if not (link.startswith("http://") or link.startswith("https://")):
            logger.debug("skipping item without http(s) link: %r", item.get("title"))
            continue
        item["link"] = link
        results.append(item)
    return results


def init_db(connection: sqlite3.Connection) -> None:
    """Create the items table, leaving transaction control to the caller."""
    connection.execute(_SCHEMA)


def open_db(path: str | Path, *, initialize: bool = True) -> sqlite3.Connection:
    """Open the database, optionally deferring schema creation to the caller."""
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA foreign_keys = ON")
    if initialize:
        init_db(connection)
        connection.commit()
    return connection


def collect(
    sources: list[dict],
    db_path: str | Path,
    fetch: Callable[[str], bytes] | None = None,
    now: datetime | None = None,
) -> CollectResult:
    """Fetch every source and store items that were not seen before."""
    if fetch is None:
        fetch = fetch_feed
    collected_at = (now or datetime.now(timezone.utc)).astimezone(
        timezone.utc
    ).isoformat(timespec="seconds")
    result = CollectResult()
    connection = open_db(db_path)
    try:
        for source in sources:
            name = source["name"]
            try:
                data = fetch(source["url"])
                items = parse_feed(data, name)
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                ET.ParseError,
                FeedError,
                EOFError,
                gzip.BadGzipFile,
                ValueError,
            ) as exc:
                logger.warning("skipped %s: %s", name, exc)
                result.skipped.append((name, str(exc)))
                continue

            for item in items:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO items "
                    "(link, title, summary, source, published, collected_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        item["link"],
                        item["title"],
                        item["summary"],
                        item["source"],
                        item["published"] or collected_at,
                        collected_at,
                    ),
                )
                result.new_items += cursor.rowcount
            connection.commit()
            result.feeds_ok += 1
    finally:
        connection.close()
    return result
