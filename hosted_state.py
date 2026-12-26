"""Block hosted deployment until interrupted article operations are resolved."""
import sqlite3
from pathlib import Path

with sqlite3.connect("data/news.db") as db:
    pending = db.execute("SELECT count(*) FROM pending_writes").fetchone()[0]
    reservations = db.execute("SELECT count(*) FROM write_reservations").fetchone()[0]
    checking = db.execute("SELECT count(*) FROM article_checks WHERE verdict='checking'").fetchone()[0]

# Successful rewrites and checks retain their displaced originals. Keep those
# backups in Git, but block incomplete backups and stray temporary files.
recovery = []
if Path("articles").exists():
    for path in Path("articles").rglob("*"):
        if path.name.endswith(".tmp.backup"):
            if (path.is_symlink() or not path.is_dir() or
                    not (path / "owner").is_file() or not (path / "displaced").is_file()):
                recovery.append(path)
        elif path.name.startswith(".news-write-") and path.name.endswith(".tmp"):
            recovery.append(path)
journals = [Path("data/news.db" + suffix) for suffix in ("-journal", "-wal", "-shm")]
if pending or reservations or checking or recovery or any(path.exists() for path in journals):
    raise SystemExit("Unresolved article recovery state saved; refusing deployment")
