"""Command-line entry point for the news pipeline.

Standard library only. Run from anywhere with ``python3 newsroom.py <command>``.
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys

import collector
import grouper
import writer
from model_client import ModelError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the news pipeline.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    collect_parser = subparsers.add_parser(
        "collect", help="fetch feeds and store new items"
    )
    collect_parser.add_argument(
        "--sources", default=str(collector.DEFAULT_SOURCES), help="path to sources.json"
    )
    collect_parser.add_argument(
        "--db", default=str(collector.DEFAULT_DB), help="path to news.db"
    )

    group_parser = subparsers.add_parser("group", help="group collected items into stories")
    group_parser.add_argument(
        "--sources", default=str(collector.DEFAULT_SOURCES), help="path to sources.json"
    )
    group_parser.add_argument(
        "--db", default=str(collector.DEFAULT_DB), help="path to news.db"
    )

    write_parser = subparsers.add_parser("write", help="write ready stories with a model")
    write_parser.add_argument("--db", default=str(collector.DEFAULT_DB), help="path to news.db")
    write_parser.add_argument(
        "--articles-dir", default=str(writer.DEFAULT_ARTICLES), help="article output directory"
    )

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.command == "write":
        return writer.write(args.db, args.articles_dir)

    try:
        sources = collector.load_sources(args.sources)
    # SourceError, JSONDecodeError and UnicodeError are all ValueErrors. JSON
    # decoding can also raise ValueError for oversized integers or RecursionError
    # for excessive nesting, before source validation or database access.
    except (ValueError, RecursionError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.command == "collect":
        result = collector.collect(sources, args.db)
        print(
            f"collect: {result.new_items} new items from {result.feeds_ok} feeds "
            f"({len(result.skipped)} skipped)"
        )
        return 0

    if args.command == "group":
        try:
            result = grouper.group(sources, args.db)
        except (sqlite3.Error, OSError, ModelError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(
            f"group: {result.assigned} items assigned; {result.ready} stories ready; "
            f"{result.updates} updates pending"
        )
        return 0

    return 2  # pragma: no cover - argparse rejects unknown commands


if __name__ == "__main__":
    sys.exit(main())
