"""The one database (SQLite file) every step reads from.

Tables
  work_orders         one row per work order (rate, validity, ATT ID link)
  timesheet_loads     one row per loaded *file*: a month can arrive as several files (one per
                      consultant, per vendor, per week), so it is keyed (month, source_sha256).
                      This is the audit trail of which files a month came from and when.
  timesheet_days      every daily row, identified by what makes a row mean something:
                      (month, attuid, day). `source_sha256` says which file a row came from, which
                      is what lets loading one file replace exactly its own rows and leave the
                      rows another file contributed alone.
  processed_invoices  decisions saved with --record (duplicate-approval check)
View
  monthly_hours       total / regular / overtime hours and days per ATT ID per month

A database written by an older version is brought up to date by `migrate()`, which inspects the
schema that is actually on disk rather than trusting a stored version number.

`timesheet_days` used to declare `month REFERENCES timesheet_loads(month)`. That has gone: SQLite
needs the parent column to be unique, and `month` is no longer unique now that a month can be
loaded from several files. The tool never relied on it - every write of the two tables happens in
one transaction in `timesheet.store()`.

All lookups the agent needs go through queries.py, never through the files.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

#: Kept as separate pieces because `migrate()` has to create the same two tables under a temporary
#: name in order to replace an old version of them. `{name}` is filled in with a literal.
TIMESHEET_LOADS = """CREATE TABLE IF NOT EXISTS {name} (
    month           TEXT NOT NULL,             -- YYYY-MM
    period_start    TEXT NOT NULL,
    period_end      TEXT NOT NULL,
    source_file     TEXT NOT NULL,
    source_sha256   TEXT NOT NULL,
    rows_loaded     INTEGER NOT NULL,
    rows_excluded   INTEGER NOT NULL,          -- rows dated outside the report period
    loaded_at       TEXT NOT NULL,
    PRIMARY KEY (month, source_sha256)         -- a month may arrive as more than one file
)"""

TIMESHEET_DAYS = """CREATE TABLE IF NOT EXISTS {name} (
    month           TEXT NOT NULL,
    attuid          TEXT NOT NULL,
    name            TEXT NOT NULL,
    day             TEXT,                      -- YYYY-MM-DD (NULL if the row's date is unreadable)
    in_period       INTEGER NOT NULL,          -- 0 = dated outside the report month: kept, not counted
    regular_hours   TEXT NOT NULL,             -- decimals stored as text: exact
    ot_hours        TEXT NOT NULL,
    correcting      INTEGER NOT NULL DEFAULT 0,
    source_row      INTEGER NOT NULL,
    source_sha256   TEXT NOT NULL DEFAULT ''   -- which file this row came from ('' = predates this)
)"""

#: The view is dropped and rebuilt around the table rebuild below: SQLite refuses to rename a table
#: while a view still points at the old one, even transiently.
MONTHLY_HOURS = """CREATE VIEW IF NOT EXISTS {name} AS
SELECT month, attuid, MAX(name) AS name,
       SUM(CAST(regular_hours AS REAL)) AS regular_hours,
       SUM(CAST(ot_hours AS REAL))      AS ot_hours,
       SUM(CAST(regular_hours AS REAL) + CAST(ot_hours AS REAL)) AS total_hours,
       COUNT(DISTINCT day) AS days_recorded
FROM timesheet_days WHERE in_period = 1 GROUP BY month, attuid"""

SCHEMA = "\n".join([
    """CREATE TABLE IF NOT EXISTS work_orders (
    id              INTEGER PRIMARY KEY,
    attuid          TEXT,
    consultant_name TEXT NOT NULL,
    aliases         TEXT NOT NULL DEFAULT '[]',
    vendor          TEXT,
    rate            TEXT,
    currency        TEXT,
    rate_basis      TEXT,
    start_date      TEXT,
    end_date        TEXT,
    status          TEXT,
    source_file     TEXT,
    source_sha256   TEXT UNIQUE,
    link_method     TEXT,
    confirmed       INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT
);
CREATE INDEX IF NOT EXISTS ix_wo_attuid ON work_orders(attuid);""",
    TIMESHEET_LOADS.format(name="timesheet_loads") + ";",
    TIMESHEET_DAYS.format(name="timesheet_days") + ";",
    """CREATE INDEX IF NOT EXISTS ix_tsd_month_attuid ON timesheet_days(month, attuid);
CREATE INDEX IF NOT EXISTS ix_tsd_identity ON timesheet_days(month, attuid, day);
CREATE INDEX IF NOT EXISTS ix_tsl_month ON timesheet_loads(month);""",
    MONTHLY_HOURS.format(name="monthly_hours") + ";",
    """CREATE TABLE IF NOT EXISTS processed_invoices (
    vendor_key      TEXT NOT NULL,
    invoice_number  TEXT NOT NULL,
    file_sha256     TEXT,
    decision        TEXT NOT NULL,
    total           TEXT,
    decided_at      TEXT NOT NULL,
    PRIMARY KEY (vendor_key, invoice_number, decided_at)
);""",
])


def connect(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    migrate(con)
    return con


# ---------------------------------------------------------------- migration --
def _columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [r["name"] for r in con.execute(f"PRAGMA table_info({table})")]


def _primary_key(con: sqlite3.Connection, table: str) -> list[str]:
    return [r["name"] for r in con.execute(f"PRAGMA table_info({table})") if r["pk"]]


def _foreign_keys(con: sqlite3.Connection, table: str) -> list[str]:
    return [r["table"] for r in con.execute(f"PRAGMA foreign_key_list({table})")]


def migrate(con: sqlite3.Connection) -> list[str]:
    """Bring a database written by an older version of this tool up to date; says what it changed.

    Inspection rather than a stored version number, for two reasons: a database written before any
    version was recorded has no version to read, and checking what is really on disk is idempotent -
    it does nothing at all to a fresh database, and repairing one twice repairs it once.

    Two things have to change for a month to be loadable from several files:

      timesheet_loads primary key   `month` becomes `(month, source_sha256)`. SQLite cannot alter a
                                    primary key, so the table is rebuilt: create the new one beside
                                    the old, copy the rows across, drop the old, rename.
      timesheet_days                loses its `month REFERENCES timesheet_loads(month)` (a parent
                                    column that can repeat is not a valid key target - SQLite
                                    refuses the child insert outright) and gains `source_sha256`.

    Rows written by the older version get `source_sha256 = ''`: which file they came from is not
    known any more, and an empty value can never match a real file's hash, so such a row is only
    replaced when a later load covers its exact (month, attuid, day) - never by a stray NULL.
    """
    changed: list[str] = []
    if _primary_key(con, "timesheet_loads") != ["month", "source_sha256"] or \
            _foreign_keys(con, "timesheet_days"):
        _rebuild_timesheet_tables(con)
        changed.append("timesheet_loads re-keyed to (month, source_sha256) and timesheet_days "
                       "rebuilt without the old external key")
    if "source_sha256" not in _columns(con, "timesheet_days"):
        con.execute("ALTER TABLE timesheet_days ADD COLUMN source_sha256 TEXT NOT NULL DEFAULT ''")
        changed.append("timesheet_days gained source_sha256")
    for stmt in ("CREATE INDEX IF NOT EXISTS ix_tsd_month_attuid ON timesheet_days(month, attuid)",
                 "CREATE INDEX IF NOT EXISTS ix_tsd_identity ON timesheet_days(month, attuid, day)",
                 "CREATE INDEX IF NOT EXISTS ix_tsl_month ON timesheet_loads(month)"):
        con.execute(stmt)
    return changed


def _rebuild_timesheet_tables(con: sqlite3.Connection) -> None:
    """Replace both timesheet tables with the current definition, keeping every row.

    One transaction, so a rebuild that fails halfway leaves the old tables exactly as they were
    rather than a month with its rows in two places.
    """
    con.commit()
    own, con.isolation_level = con.isolation_level, None      # BEGIN ourselves, not the module
    con.execute("PRAGMA foreign_keys = OFF")                   # a no-op inside a transaction
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DROP VIEW IF EXISTS monthly_hours")
        for ddl, table, name in ((TIMESHEET_LOADS, "timesheet_loads", "_new_loads"),
                                 (TIMESHEET_DAYS, "timesheet_days", "_new_days")):
            con.execute(ddl.format(name=name))
            keep = [c for c in _columns(con, table) if c in _columns(con, name)]
            cols = ", ".join(keep)
            con.execute(f"INSERT INTO {name} ({cols}) SELECT {cols} FROM {table}")
            con.execute(f"DROP TABLE {table}")
            con.execute(f"ALTER TABLE {name} RENAME TO {table}")
        con.execute(MONTHLY_HOURS.format(name="monthly_hours"))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.isolation_level = own
        con.execute("PRAGMA foreign_keys = ON")
