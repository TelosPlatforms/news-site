"""Assign collected items to persistent stories without network access."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from html.parser import HTMLParser
from pathlib import Path

import collector

MATCH_THRESHOLD = 0.55
MATCH_WINDOW = timedelta(hours=48)
STOP_WORDS = frozenset(
    "a an and are as at be by for from in is of on or that the this to was with".split()
)
WORD = re.compile(r"[^\W_]+(?:[.-][^\W_]+)*", re.UNICODE)
NUMERIC_CHARREF = re.compile(r"&#(?:[xX][0-9a-fA-F]+|[0-9]+);?")
BLOCK_TAGS = frozenset(
    "address article aside blockquote body br caption center dd details dialog div dl dt "
    "fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 header hgroup hr html "
    "legend li main menu nav ol p pre section summary table tbody td tfoot th thead tr ul".split()
)


def _safe_charref(match: re.Match[str]) -> str:
    """Bound numeric references before HTMLParser decodes text and attributes."""
    ref = match.group()
    semicolon = ";" if ref.endswith(";") else ""
    number = ref[2:-1] if semicolon else ref[2:]
    is_hex = number[0] in "xX"
    digits = (number[1:] if is_hex else number).lstrip("0") or "0"
    limit = "10ffff" if is_hex else "1114111"
    if len(digits) > len(limit) or (len(digits) == len(limit) and digits.lower() > limit):
        return "\ufffd"
    # Removing leading zeros also avoids Python's decimal integer conversion limit.
    return "&#" + ("x" if is_hex else "") + digits + semicolon


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("script", "style"):
            self.hidden += 1
        elif not self.hidden and tag in BLOCK_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1
        elif not self.hidden and tag in BLOCK_TAGS:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def _tokens(text: str) -> set[str]:
    parser = _TextParser()
    parser.feed(NUMERIC_CHARREF.sub(_safe_charref, text))
    parser.close()
    return set(WORD.findall("".join(parser.parts).casefold())) - STOP_WORDS


@dataclass
class _Vector:
    title: set[str]
    weights: dict[str, int]
    norm_squared: int


def _vector(title: str, summary: str) -> _Vector:
    title_tokens, summary_tokens = _tokens(title), _tokens(summary)
    weights = {
        word: 2 * (word in title_tokens) + (word in summary_tokens)
        for word in title_tokens | summary_tokens
    }
    return _Vector(title_tokens, weights, sum(w * w for w in weights.values()))


def _squared_similarity(left: _Vector, right: _Vector) -> tuple[int, int]:
    shared = left.weights.keys() & right.weights.keys()
    if len(shared) < 2 or not (left.title & right.title):
        return 0, 1
    dot = sum(left.weights[word] * right.weights[word] for word in shared)
    return dot * dot, left.norm_squared * right.norm_squared


def _similarity(left: _Vector, right: _Vector) -> float:
    numerator, denominator = _squared_similarity(left, right)
    return math.sqrt(numerator / denominator)


def _in_window(published: str, now: datetime) -> bool:
    try:
        date = datetime.fromisoformat(published)
    except ValueError:
        return False
    # Collector treats dates without an offset as UTC when parsing feeds.
    if date.tzinfo is None or date.utcoffset() is None:
        date = date.replace(tzinfo=timezone.utc)
    return now - MATCH_WINDOW <= date <= now


@dataclass
class GroupResult:
    assigned: int
    ready: int
    updates: int


def group(sources: list[dict], db_path: str | Path, *, now: datetime | None = None) -> GroupResult:
    """Group unassigned items using validated sources in one transaction."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    now = now.astimezone(timezone.utc)
    trusted = {source["name"] for source in sources if source["trusted"]}
    connection = collector.open_db(db_path, initialize=False)
    try:
        connection.execute("BEGIN IMMEDIATE")
        collector.init_db(connection)
        connection.execute(
            "CREATE TABLE IF NOT EXISTS stories ("
            "id INTEGER PRIMARY KEY, "
            "ready_to_write INTEGER NOT NULL DEFAULT 0 CHECK (ready_to_write IN (0, 1)), "
            "has_article INTEGER NOT NULL DEFAULT 0 CHECK (has_article IN (0, 1)), "
            "needs_update INTEGER NOT NULL DEFAULT 0 CHECK (needs_update IN (0, 1)))"
        )
        connection.execute("CREATE INDEX IF NOT EXISTS items_story_id ON items(story_id)")

        # Each eligible member is considered, not just a story's first item.
        candidates: list[tuple[int, _Vector]] = []
        for story_id, title, summary, published in connection.execute(
            "SELECT items.story_id, items.title, items.summary, items.published "
            "FROM items JOIN stories ON stories.id = items.story_id"
        ):
            if _in_window(published, now):
                candidates.append((story_id, _vector(title, summary)))

        unassigned = connection.execute(
            "SELECT id, title, summary, published FROM items "
            "WHERE story_id IS NULL ORDER BY id"
        ).fetchall()
        threshold = Fraction(str(MATCH_THRESHOLD))
        threshold_num, threshold_den = threshold.numerator, threshold.denominator
        for item_id, title, summary, published in unassigned:
            vector = _vector(title, summary)
            best_story = None
            best_num, best_den = 0, 1
            for story_id, member in candidates:
                numerator, denominator = _squared_similarity(vector, member)
                # Compare squared scores as exact integer ratios, so mathematically
                # equal scores tie even when their floating-point norms differ.
                if numerator and numerator * threshold_den**2 >= denominator * threshold_num**2 and (
                    best_story is None or numerator * best_den > best_num * denominator
                    or (numerator * best_den == best_num * denominator and story_id < best_story)
                ):
                    best_num, best_den, best_story = numerator, denominator, story_id
            if best_story is None:
                best_story = connection.execute("INSERT INTO stories DEFAULT VALUES").lastrowid
            else:
                connection.execute(
                    "UPDATE stories SET needs_update = 1 WHERE id = ? AND has_article = 1",
                    (best_story,),
                )
            connection.execute("UPDATE items SET story_id = ? WHERE id = ?", (best_story, item_id))
            if _in_window(published, now):
                candidates.append((best_story, vector))

        story_sources: dict[int, set[str]] = {}
        for story_id, source in connection.execute(
            "SELECT story_id, source FROM items WHERE story_id IS NOT NULL"
        ):
            story_sources.setdefault(story_id, set()).add(source)
        for story_id, has_article in connection.execute("SELECT id, has_article FROM stories"):
            names = story_sources.get(story_id, set())
            ready = not has_article and (len(names) >= 2 or bool(names & trusted))
            connection.execute(
                "UPDATE stories SET ready_to_write = ? WHERE id = ?", (int(ready), story_id)
            )
        ready, updates = connection.execute(
            "SELECT COALESCE(SUM(ready_to_write), 0), COALESCE(SUM(needs_update), 0) FROM stories"
        ).fetchone()
        connection.commit()
        return GroupResult(len(unassigned), ready, updates)
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
