import sqlite3
from contextlib import contextmanager
from pathlib import Path


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    for pragma in ("journal_mode=WAL", "synchronous=FULL", "busy_timeout=5000"):
        db.execute("pragma " + pragma)
    db.execute("create table if not exists schema_version(version integer primary key)")
    for file in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
        v = int(file.name.split("_")[0])
        if not db.execute(
            "select 1 from schema_version where version=?", (v,)
        ).fetchone():
            db.executescript(
                f"BEGIN IMMEDIATE;{file.read_text()} INSERT INTO schema_version VALUES({v}); COMMIT;"
            )
    return db


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield db
