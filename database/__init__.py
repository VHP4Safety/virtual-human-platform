"""Database of the platform, one SQLite file in PLATFORM_STATE."""

import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session

from database.tables import Base
from linkeddata.profile import RELEASE, TABLES

STATE_DIR = Path(os.environ.get("PLATFORM_STATE", "instance"))
# The write-ahead log on a local disk. On a network file system, such as GlusterFS, the shared memory of the
# write-ahead log corrupts the database, so the rollback journal ("delete") is used there.
JOURNAL = os.environ.get("PLATFORM_JOURNAL", "wal").lower()
if JOURNAL not in ("wal", "delete"):
    raise RuntimeError(f"PLATFORM_JOURNAL is {JOURNAL!r}, where it is wal or delete.")
_engines = {}
# The engine is made once, by the first request of any thread.
_making = threading.Lock()
# An in-memory copy that is used in place of the database, such as for a page preview.


def columns(connection: sqlite3.Connection) -> dict[str, list[str]]:
    """Return the columns of each table of a database, by table name."""
    found = {}
    for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"):
        found[name] = [row[1] for row in connection.execute(f'PRAGMA table_info("{name}")')]
    return found


def differences(path: Path) -> list[str]:
    """Return the differences between the tables of the database at path and the release tables."""
    with closing(sqlite3.connect(":memory:")) as release:
        release.executescript(TABLES.read_text(encoding="utf-8"))
        expected = columns(release)
    with closing(sqlite3.connect(path)) as kept:
        found = columns(kept)
    for name in Base.metadata.tables:
        found.pop(name, None)
    problems = []
    # Columns are compared by name, so that their order does not matter, such as after columns are added.
    for name in sorted(set(expected) | set(found)):
        if sorted(expected.get(name) or []) != sorted(found.get(name) or []) or (name in expected) != (name in found):
            problems.append(f"{path}, table {name}: columns {found.get(name)}, release {RELEASE} has {expected.get(name)}.")
    return problems


def engine() -> Engine:
    """Return the database engine and write the file and the tables on first use."""
    path = STATE_DIR / "platform.sqlite"
    with _making:
        if path not in _engines:
            if path.exists():
                problems = differences(path)
                if problems:
                    raise RuntimeError(" ".join(problems))
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            made = create_engine(f"sqlite:///{path}", connect_args={"timeout": 30})
            event.listen(made, "connect", journal)
            with made.begin() as connection:
                # The tables are made in one transaction, not one transaction for each statement, which is slow on a
                # network file system.
                connection.exec_driver_sql("BEGIN")
                Base.metadata.create_all(connection)
                for statement in TABLES.read_text(encoding="utf-8").split(";"):
                    if statement.strip():
                        connection.exec_driver_sql(statement)
            _engines[path] = made
    return _engines[path]


def journal(connection, _record) -> None:
    """Use the journal of PLATFORM_JOURNAL. With the write-ahead log, pages are read while a record is written."""
    cursor = connection.cursor()
    cursor.execute(f"PRAGMA journal_mode={JOURNAL}")
    if JOURNAL == "delete":
        # A write larger than the page cache writes into the file before its end, which locks out the readers until
        # it ends, such as the reads of an import on other connections in its own write. Without that, the readers
        # read the last committed records until the commit, as with the write-ahead log.
        cursor.execute("PRAGMA cache_spill=OFF")
    cursor.close()
    # The case of texts is ignored in searches with casefold, as lower of SQLite changes only the letters of ASCII.
    connection.create_function("casefold", 1, lambda text: text.casefold() if isinstance(text, str) else text, deterministic=True)


def backup(keep: int = 14) -> Path:
    """Copy the database to PLATFORM_STATE/backups, keep the latest copies, and return the path."""
    engine()
    return copied(keep)


def copied(keep: int) -> Path:
    folder = STATE_DIR / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"platform-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}.sqlite"
    with closing(sqlite3.connect(STATE_DIR / "platform.sqlite")) as source, closing(sqlite3.connect(target)) as copy:
        source.backup(copy)
    for old in sorted(folder.glob("platform-*.sqlite"))[:-keep]:
        old.unlink()
    return target


def migrate() -> list[str]:
    """Add the tables that the release adds to the database, after a backup, and return the differences left.

    Leave a database with changed or removed tables as it is: it needs a new launch."""
    path = STATE_DIR / "platform.sqlite"
    if not path.exists() or not differences(path):
        return []
    with closing(sqlite3.connect(":memory:")) as release:
        release.executescript(TABLES.read_text(encoding="utf-8"))
        expected = columns(release)
    with closing(sqlite3.connect(path)) as kept:
        found = columns(kept)
    for name in Base.metadata.tables:
        found.pop(name, None)
    if any(name not in expected or sorted(found[name]) != sorted(expected[name]) for name in found):
        return differences(path)
    added = set(expected) - set(found)
    copied(14)
    with closing(sqlite3.connect(path)) as kept:
        kept.executescript(TABLES.read_text(encoding="utf-8"))
    # Re-save the records that hold values of the new fields in the statements table, so that they move to the new tables.
    from rdfsolve.client.sql_tables import layout
    from database import records
    from linkeddata.profile import shapes_text
    paths = set()
    for of_layout in layout(shapes_text()).classes.values():
        if of_layout.name in added:
            paths |= set(of_layout.single)
        paths |= {path for path, name in of_layout.several.items() if of_layout.field_table(name) in added}
    with session() as db, db.begin():
        held = sorted({row[0] for row in db.connection().exec_driver_sql(
            f"SELECT DISTINCT record FROM statements WHERE property IN ({', '.join('?' * len(paths))})", tuple(paths))}) if paths else []
        for record in held:
            records.save(db, records.read([record]), record)
    return differences(path)


def session() -> Session:
    return Session(engine(), expire_on_commit=False)
