"""Command-line entry point for the news pipeline.

Standard library only. Run from anywhere with ``python3 newsroom.py <command>``.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import secrets
import signal
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import build
import collector
import fact_check
import grouper
import writer
from model_client import ModelClient, ModelError

LOCK = collector.ROOT / "data" / "newsroom.lock"


def article_limit():
    value = os.environ.get("NEWS_MAX_ARTICLES_PER_RUN", "5")
    if not re.fullmatch(r"[0-9]+", value) or int(value) < 1:
        raise ValueError("NEWS_MAX_ARTICLES_PER_RUN must be a positive integer")
    return int(value)


def validate_settings():
    limit = article_limit()
    ModelClient()
    return limit


def interval(value):
    match = re.fullmatch(r"([0-9]+)([smh])", value)
    if not match or int(match[1]) < 1:
        raise argparse.ArgumentTypeError("interval must be a positive integer followed by s, m or h")
    return int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]


@contextmanager
def newsroom_lock(path=LOCK):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()} {secrets.token_hex(16)}\n"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise RuntimeError(f"newsroom lock already exists: {path}; check for a running process before removing a stale lock") from None
    identity = os.fstat(fd)
    initialized = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
            handle.flush()
            initialized = True
        yield
    finally:
        try:
            current = path.lstat()
            if ((current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino)
                    and (not initialized or path.read_text() == token)):
                path.unlink()
        except (OSError, UnicodeError):
            pass


def validate_hosted_paths(db_path, articles_dir):
    """Reject state from another checkout before any stage can change it."""
    path = Path(db_path)
    if not path.exists():
        return
    root = Path(articles_dir).resolve()
    with sqlite3.connect(path) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("article_mapping", "pending_writes"):
            if table in tables:
                for (value,) in db.execute(f"SELECT path FROM {table}"):
                    target = Path(value)
                    if not target.is_absolute() or not target.resolve().is_relative_to(root):
                        raise ValueError(f"incompatible hosted {table} path: {value}; migrate state first")


def initialize_empty_group_schema(db_path):
    # Do not open the writer here: that can invalidate checks on a policy upgrade.
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS stories (id INTEGER PRIMARY KEY, "
                   "ready_to_write INTEGER NOT NULL DEFAULT 0 CHECK (ready_to_write IN (0, 1)), "
                   "has_article INTEGER NOT NULL DEFAULT 0 CHECK (has_article IN (0, 1)), "
                   "needs_update INTEGER NOT NULL DEFAULT 0 CHECK (needs_update IN (0, 1)))")
        db.execute("CREATE INDEX IF NOT EXISTS items_story_id ON items(story_id)")


def update(*, sources_path=collector.DEFAULT_SOURCES, db_path=collector.DEFAULT_DB,
           articles_dir=writer.DEFAULT_ARTICLES, out_path=build.DEFAULT_OUT):
    """Run the stages once; always print a summary and return a process status."""
    counts = [None] * 6
    failed = False

    def error(step, detail="failed"):
        nonlocal failed
        failed = True
        print(f"error: {step}: {detail}", file=sys.stderr)

    hosted = os.environ.get("NEWSROOM_HOSTED") == "1"
    missing = hosted and any(not os.environ.get(name, "").strip() for name in
                             ("NEWS_MODEL_URL", "NEWS_MODEL_API_KEY", "NEWS_MODEL"))
    marker = os.environ.get("NEWSROOM_BUILD_SUCCESS") if hosted else None
    if marker:
        Path(marker).unlink(missing_ok=True)
    try:
        limit = article_limit() if missing else validate_settings()
        if hosted:
            validate_hosted_paths(db_path, articles_dir)
        sources = collector.load_sources(sources_path)
    except (ValueError, OSError, RecursionError, sqlite3.Error, ModelError) as exc:
        error("settings", redact(str(exc)))
    else:
        try:
            counts[0] = collector.collect(sources, db_path).new_items
        except Exception:
            error("collect")
        if not failed and missing:
            try:
                initialize_empty_group_schema(db_path)
                counts[2] = 0
                # Read holds without opening the writer, which may invalidate checks
                # during a policy migration. A fresh database has no mappings.
                with sqlite3.connect(db_path) as db:
                    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if "article_mapping" in tables:
                        held, incomplete = fact_check.enumerate_held(db)
                        if incomplete:
                            raise ValueError("held snapshot incomplete")
                        counts[4] = len(held)
                    else:
                        counts[4] = 0
                counts[3] = 0
                build.build(db_path, out_path, base=os.environ.get("NEWS_SITE_URL", build.DEFAULT_SITE))
                if marker:
                    Path(marker).write_text("success\n")
            except Exception:
                error("build", "failed; do not deploy")
        if not failed and not missing:
            try:
                counts[1] = grouper.group(sources, db_path).new_stories
            except ModelError as exc:
                error("group", redact(str(exc)))
            except Exception:
                error("group")
        if not failed and not missing:
            initial = None
            try:
                initial = fact_check.held_ids(db_path)
            except Exception:
                error("initial held snapshot")
            try:
                result = writer.write_result(db_path, articles_dir, limit=limit, quiet=True)
                if result.available:
                    counts[2] = result.created + result.updated
                if result.failed:
                    error("write")
            except Exception:
                error("write")
            try:
                result = fact_check.check_result(db_path, articles_dir, automatic=True, quiet=True)
                if result.available:
                    counts[5] = result.published
                if result.failed:
                    error("check")
            except Exception:
                error("check")
            try:
                final = fact_check.held_ids(db_path)
                counts[4] = len(final)
                counts[3] = len(final - initial) if initial is not None else "not available"
            except Exception:
                error("final held snapshot")
                counts[3] = counts[4] = "not available"
            try:
                build.build(db_path, out_path, base=os.environ.get("NEWS_SITE_URL", build.DEFAULT_SITE) if hosted else build.DEFAULT_SITE)
                if marker:
                    Path(marker).write_text("success\n")
            except Exception:
                error("build", "failed; public/ may be stale or partially updated; do not deploy until a successful rebuild")
    values = [str(value) if value is not None else "not run" for value in counts]
    print(f"update: {values[0]} new items; {values[1]} new stories; "
          f"{values[2]} articles written; {values[3]} newly held; "
          f"{values[4]} outstanding holds; {values[5]} published", flush=True)
    return int(failed)


def run(every, *, sleep=time.sleep):
    while True:
        update()
        sleep(every)


def terminate(signum, frame):
    raise KeyboardInterrupt


def redact(text):
    key = os.environ.get("NEWS_MODEL_API_KEY", "").strip()
    return text.replace(key, "[redacted]") if key else text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the news pipeline.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("update", help="run the complete newsroom once")
    run_parser = subparsers.add_parser("run", help="repeat complete updates")
    run_parser.add_argument("--every", required=True, type=interval, help="delay after each update, e.g. 10m")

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

    if args.command in ("update", "run"):
        # Feed diagnostics can include arbitrary server text. Never emit the model key.
        class Redact(logging.Filter):
            def filter(self, record):
                record.msg = redact(record.getMessage())
                record.args = ()
                return True
        redactor = Redact()
        collector.logger.addFilter(redactor)
        old_handler = signal.signal(signal.SIGTERM, terminate)
        try:
            with newsroom_lock():
                if args.command == "update":
                    return update()
                try:
                    validate_settings()
                except (ValueError, ModelError) as exc:
                    print(f"error: settings: {redact(str(exc))}", file=sys.stderr)
                    return 2
                run(args.every)
        except KeyboardInterrupt:
            print("newsroom stopped", file=sys.stderr)
            return 1 if args.command == "update" else 0
        except (OSError, RuntimeError) as exc:
            print(f"error: lock: {exc}", file=sys.stderr)
            return 1
        finally:
            signal.signal(signal.SIGTERM, old_handler)
            collector.logger.removeFilter(redactor)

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
