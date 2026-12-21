"""Command-line entry point for the news pipeline.

Standard library only. Run from anywhere with ``python3 newsroom.py <command>``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

import collector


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

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.command == "collect":
        try:
            sources = collector.load_sources(args.sources)
        except (
            collector.SourceError,
            json.JSONDecodeError,
            FileNotFoundError,
            OSError,
        ) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        result = collector.collect(sources, args.db)
        print(
            f"collect: {result.new_items} new items from {result.feeds_ok} feeds "
            f"({len(result.skipped)} skipped)"
        )
        return 0

    return 2  # pragma: no cover - argparse rejects unknown commands


if __name__ == "__main__":
    sys.exit(main())
