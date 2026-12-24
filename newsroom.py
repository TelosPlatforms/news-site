"""Command-line entry point for the news pipeline.

Standard library only. Run from anywhere with ``python3 newsroom.py <command>``.
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys

import collector
import fact_check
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
    for command in ("check", "held"):
        command_parser = subparsers.add_parser(command, help=f"{command} mapped articles")
        command_parser.add_argument("--db", default=str(collector.DEFAULT_DB), help="path to news.db")
        command_parser.add_argument("--articles-dir", default=str(writer.DEFAULT_ARTICLES),
                                    help="article directory (existing mappings take precedence)")
        if command == "check":
            command_parser.add_argument("--reviewed-source", action="append", default=[], metavar="FILE",
                                        help="human-reviewed source snapshot (repeatable)")
    snapshot_parser = subparsers.add_parser("source-snapshot", help="capture a source for visual review")
    snapshot_parser.add_argument("url", help="source URL")
    snapshot_parser.add_argument("--article", required=True, help="draft to review against this source")
    snapshot_parser.add_argument("--out", required=True, help="new JSON review file")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.command == "write":
        return writer.write(args.db, args.articles_dir)
    if args.command == "check":
        return fact_check.check(args.db, args.articles_dir, args.reviewed_source)
    if args.command == "held":
        return fact_check.held(args.db, args.articles_dir)
    if args.command == "source-snapshot":
        return fact_check.source_snapshot(args.url, args.out, args.article)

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
