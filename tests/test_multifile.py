"""A month may arrive as more than one Excel file.

One file per consultant, one per vendor, one per week, or one for the whole month - which of these
it is, and in what order they land, is not something the tool gets to choose. A daily row is
identified by (month, attuid, day): the person and the date. Loading a file replaces the rows it
speaks for and leaves every other row of that month alone, so a second file cannot silently wipe
the first one's hours and produce confident, wrong verdicts.

These drive the real `ts-load` / `timesheet.store()`, not a stand-in.
"""

import shutil
import sqlite3
import time
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from fixtures import make_invoice, make_timesheet, make_work_order, weekdays
from invoice_check import queries, timesheet
from invoice_check.db import connect
from invoice_check.watcher import WatchConfig, ensure_layout, reference_fingerprint, scan_once

OCT = weekdays(2026, 10)          # 22 weekdays
JORDAN = {"attuid": "jl001", "first": "JORDAN", "last": "LEE", "days": OCT[:19]}            # 152 h
TOMAS = {"attuid": "tb006", "first": "TOMAS", "last": "BERG", "days": OCT[:20]}             # 160 h
MAYA = {"attuid": "mr002", "first": "MAYA", "last": "RAO", "days": OCT[:17]}                # 136 h

#: The schema as it stood before several files per month were allowed: `month` was the primary key
#: of timesheet_loads, timesheet_days had an external key on it, and neither knew the other's files.
OLD_SCHEMA = """
CREATE TABLE work_orders (
    id INTEGER PRIMARY KEY, attuid TEXT, consultant_name TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '[]', vendor TEXT, rate TEXT, currency TEXT, rate_basis TEXT,
    start_date TEXT, end_date TEXT, status TEXT, source_file TEXT, source_sha256 TEXT UNIQUE,
    link_method TEXT, confirmed INTEGER NOT NULL DEFAULT 0, updated_at TEXT);
CREATE TABLE timesheet_loads (
    month TEXT PRIMARY KEY, period_start TEXT NOT NULL, period_end TEXT NOT NULL,
    source_file TEXT NOT NULL, source_sha256 TEXT NOT NULL, rows_loaded INTEGER NOT NULL,
    rows_excluded INTEGER NOT NULL, loaded_at TEXT NOT NULL);
CREATE TABLE timesheet_days (
    month TEXT NOT NULL REFERENCES timesheet_loads(month), attuid TEXT NOT NULL, name TEXT NOT NULL,
    day TEXT, in_period INTEGER NOT NULL, regular_hours TEXT NOT NULL, ot_hours TEXT NOT NULL,
    correcting INTEGER NOT NULL DEFAULT 0, source_row INTEGER NOT NULL);
CREATE VIEW monthly_hours AS
SELECT month, attuid, MAX(name) AS name, SUM(CAST(regular_hours AS REAL)) AS regular_hours,
       SUM(CAST(ot_hours AS REAL)) AS ot_hours,
       SUM(CAST(regular_hours AS REAL) + CAST(ot_hours AS REAL)) AS total_hours,
       COUNT(DISTINCT day) AS days_recorded
FROM timesheet_days WHERE in_period = 1 GROUP BY month, attuid;
"""


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "recon.db")
    yield c
    c.close()


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "watched"
    ensure_layout(r)
    return r


def load(con, path: Path, people: list[dict], banner: str = "auto", year=2026, month=10) -> dict:
    """Write a report and load it, the way ts-load does."""
    make_timesheet(path, year, month, people, banner=banner)
    return timesheet.store(con, path)


def db_of(con) -> Path:
    return Path(con.execute("PRAGMA database_list").fetchone()[2])


def hours_for(con, attuid: str, month: str = "2026-10") -> Decimal:
    return queries.hours(con, attuid, month)["total_hours"]


def day_owners(con, attuid: str) -> dict[str, str]:
    """Which file each of a person's stored days came from."""
    return {r["day"]: r["source_sha256"] for r in con.execute(
        "SELECT day, source_sha256 FROM timesheet_days WHERE attuid=? AND day IS NOT NULL", (attuid,))}


def weeks(days: list[date]) -> list[list[date]]:
    """Group weekdays into calendar weeks, the shape of a per-week export."""
    out: list[list[date]] = []
    for d in days:
        if out and out[-1][-1].isocalendar()[:2] == d.isocalendar()[:2]:
            out[-1].append(d)
        else:
            out.append([d])
    return out


def banner_for(days: list[date]) -> str:
    lo, hi = min(days), max(days)
    return f"HOURS: {lo.month}/{lo.day}/{lo.year} - {hi.month}/{hi.day}/{hi.year}"


def drop(src: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    return shutil.copy2(src, folder / src.name)


def cfg_for(root: Path, **kw) -> WatchConfig:
    defaults = dict(root=root, db=root / "recon.db", interval=0.2, settle=0,
                    agent_cmd=None, agent_workers=4, agent_timeout=60)
    defaults.update(kw)
    return WatchConfig(**defaults)


# ------------------------------------------------------------ case A ----------
def test_case_a_one_file_for_everyone_is_the_month(con, tmp_path):
    r = load(con, tmp_path / "all.xlsx", [JORDAN, TOMAS, MAYA])
    assert (r["month"], r["contractors"], r["files"]) == ("2026-10", 3, 1)
    assert (hours_for(con, "jl001"), hours_for(con, "tb006"), hours_for(con, "mr002")) == \
        (Decimal(152), Decimal(160), Decimal(136))


# ------------------------------------------------------------ case B ----------
def test_case_b_one_file_per_consultant_keeps_them_all(con, tmp_path):
    load(con, tmp_path / "jordan.xlsx", [JORDAN])
    load(con, tmp_path / "tomas.xlsx", [TOMAS])
    load(con, tmp_path / "maya.xlsx", [MAYA])
    assert (hours_for(con, "jl001"), hours_for(con, "tb006"), hours_for(con, "mr002")) == \
        (Decimal(152), Decimal(160), Decimal(136))
    assert con.execute("SELECT COUNT(*) FROM timesheet_loads").fetchone()[0] == 3


def test_case_b_does_not_depend_on_the_order_the_files_arrive(tmp_path):
    """Same three files, dropped in a different order: the month comes out identical."""
    for tag, order in (("a", [JORDAN, TOMAS, MAYA]), ("b", [MAYA, JORDAN, TOMAS])):
        c = connect(tmp_path / f"{tag}.db")
        for i, person in enumerate(order):
            load(c, tmp_path / f"{tag}{i}.xlsx", [person])
        c.close()
    assert reference_fingerprint(tmp_path / "a.db", "2026-10") == \
        reference_fingerprint(tmp_path / "b.db", "2026-10")


def test_a_second_file_does_not_reach_into_another_ones_rows(con, tmp_path):
    whole = load(con, tmp_path / "all.xlsx", [JORDAN, TOMAS])
    just_jordan = load(con, tmp_path / "jordan.xlsx", [dict(JORDAN, hours=6)])

    assert day_owners(con, "jl001") == {d.isoformat(): just_jordan["source_sha256"]
                                        for d in JORDAN["days"]}
    assert day_owners(con, "tb006") == {d.isoformat(): whole["source_sha256"] for d in TOMAS["days"]}
    assert hours_for(con, "jl001") == Decimal(6 * 19) and hours_for(con, "tb006") == Decimal(160)
    assert just_jordan["rows_kept_from_other_files"] == len(TOMAS["days"])


# ------------------------------------------------------------ case C ----------
def test_case_c_one_file_per_week_adds_up_to_the_month(con, tmp_path):
    for i, week in enumerate(weeks(OCT)):
        people = [dict(p, days=[d for d in p["days"] if d in week])
                  for p in (dict(JORDAN, days=OCT), dict(TOMAS, days=OCT))]
        load(con, tmp_path / f"week{i}.xlsx", people, banner=banner_for(week))
    assert hours_for(con, "jl001") == Decimal(8 * len(OCT)) == Decimal(176)
    assert hours_for(con, "tb006") == Decimal(176)
    assert con.execute("SELECT COUNT(*) FROM timesheet_loads").fetchone()[0] == len(weeks(OCT))


def test_the_month_span_is_the_union_of_the_files_that_make_it_up(con, tmp_path):
    """A month arrived at as weekly files still has to be measured as a whole month."""
    for i, week in enumerate(weeks(OCT)):
        load(con, tmp_path / f"w{i}.xlsx", [dict(JORDAN, days=week)], banner=banner_for(week))
    ts = timesheet.from_db(con, "2026-10")
    assert (ts.period_start, ts.period_end) == (OCT[0], OCT[-1])
    assert len(ts.weekdays()) == len(OCT), "the month shrank to the size of the last file loaded"


def test_queries_show_one_line_per_month_whatever_the_number_of_files(con, tmp_path):
    load(con, tmp_path / "oct1.xlsx", [JORDAN])
    load(con, tmp_path / "oct2.xlsx", [TOMAS])
    load(con, tmp_path / "nov.xlsx", [dict(JORDAN, days=weekdays(2026, 11)[:10])], year=2026, month=11)
    rows = queries.months(con)
    assert [r["month"] for r in rows] == ["2026-10", "2026-11"]
    assert [r["files"] for r in rows] == [2, 1]
    assert rows[0]["rows"] == len(JORDAN["days"]) + len(TOMAS["days"])
    assert "oct1.xlsx" in rows[0]["source_files"] and "oct2.xlsx" in rows[0]["source_files"]


def test_from_db_names_the_file_loaded_last(con, tmp_path):
    load(con, tmp_path / "first.xlsx", [JORDAN])
    time.sleep(1.1)                       # loaded_at has second resolution
    load(con, tmp_path / "second.xlsx", [TOMAS])
    assert timesheet.from_db(con, "2026-10").path.name == "second.xlsx"


# ------------------------------------------------------------ case D ----------
def test_case_d_a_correction_for_one_person_leaves_the_others_alone(con, tmp_path):
    load(con, tmp_path / "month.xlsx", [JORDAN, TOMAS, MAYA])
    fixed = load(con, tmp_path / "jordan-fixed.xlsx", [dict(JORDAN, hours=10)])
    assert (hours_for(con, "jl001"), hours_for(con, "tb006"), hours_for(con, "mr002")) == \
        (Decimal(190), Decimal(160), Decimal(136))
    assert fixed["rows_kept_from_other_files"] == len(TOMAS["days"]) + len(MAYA["days"])


# ------------------------------------------------------------ case E ----------
def test_case_e_the_same_file_loaded_twice_changes_nothing(con, tmp_path):
    p = tmp_path / "month.xlsx"
    load(con, p, [JORDAN, TOMAS])
    stamp = reference_fingerprint(db_of(con), "2026-10")
    rows = con.execute("SELECT COUNT(*) FROM timesheet_days").fetchone()[0]

    again = timesheet.store(con, p)
    assert again["files"] == 1, "the same file recorded itself twice"
    assert con.execute("SELECT COUNT(*) FROM timesheet_days").fetchone()[0] == rows
    assert reference_fingerprint(db_of(con), "2026-10") == stamp


def test_case_e_a_re_saved_file_with_the_same_hours_changes_nothing(con, tmp_path):
    """Same numbers, different bytes: the fingerprint is about the data, not the file."""
    a = load(con, tmp_path / "one.xlsx", [JORDAN])
    stamp = reference_fingerprint(db_of(con), "2026-10")
    time.sleep(1.1)
    b = load(con, tmp_path / "two.xlsx", [JORDAN])
    assert a["source_sha256"] != b["source_sha256"], "these are not actually two different files"
    assert reference_fingerprint(db_of(con), "2026-10") == stamp, \
        "a no-op re-save counted as a data change"


# ------------------------------------------------------------ case F ----------
def test_case_f_a_corrected_month_wide_file_becomes_the_month(con, tmp_path):
    load(con, tmp_path / "month.xlsx", [JORDAN, TOMAS])
    before = day_owners(con, "jl001")
    fixed = load(con, tmp_path / "month-v2.xlsx", [dict(JORDAN, hours=7), dict(TOMAS, hours=9)])

    assert fixed["rows_replaced"] == len(JORDAN["days"]) + len(TOMAS["days"])
    assert day_owners(con, "jl001") != before
    assert set(day_owners(con, "jl001").values()) == {fixed["source_sha256"]}
    assert set(day_owners(con, "tb006").values()) == {fixed["source_sha256"]}
    assert (hours_for(con, "jl001"), hours_for(con, "tb006")) == (Decimal(133), Decimal(180))


def test_the_file_a_row_came_from_is_not_part_of_the_fingerprint(con, tmp_path):
    """Consistent with the rule already established: the fingerprint is data, never the file."""
    load(con, tmp_path / "month.xlsx", [JORDAN])
    stamp = reference_fingerprint(db_of(con), "2026-10")
    con.execute("UPDATE timesheet_days SET source_sha256='a-different-file.xlsx'")
    con.commit()
    assert reference_fingerprint(db_of(con), "2026-10") == stamp


# ------------------------------------------------- a row whose date is unreadable --
def test_an_unreadable_date_is_superseded_by_a_later_file_for_that_person(con, tmp_path):
    """Such a row cannot be named by (attuid, day), so the person's own file owns it."""
    stray = [2026, 10, "1", 99, None, None, "V1", "Vendor", "s", 1, "Seg", "jl001", "JORDAN", "LEE",
             "N", 8, 0, 40, 0]
    make_timesheet(tmp_path / "month.xlsx", 2026, 10, [JORDAN], extra_rows=[stray])
    timesheet.store(con, tmp_path / "month.xlsx")
    assert con.execute("SELECT COUNT(*) FROM timesheet_days WHERE day IS NULL").fetchone()[0] == 1

    load(con, tmp_path / "jordan.xlsx", [dict(JORDAN, days=OCT[:3])], banner="HOURS: 10/1/2026 - 10/3/2026")
    assert con.execute("SELECT COUNT(*) FROM timesheet_days WHERE day IS NULL").fetchone()[0] == 0, \
        "a row the new file speaks for survived because its own date was unreadable"
    assert con.execute("SELECT COUNT(*) FROM timesheet_days WHERE attuid='jl001'").fetchone()[0] == \
        len(JORDAN["days"]), "the unreadable row went, but so did days this file never mentioned"


# --------------------------------------------------------- the watcher, end to end --
def test_the_watcher_ingests_a_month_that_arrives_as_several_files(root, tmp_path):
    """Not a test of the loader: the point is that dropping files in just works."""
    stage = tmp_path / "stage"
    stage.mkdir()
    make_work_order(stage / "wo_j.pdf", "Northwind Systems LLC", "Jordan Lee", "90", "01/01/26", "12/31/26")
    make_invoice(stage / "j.pdf", "Northwind Systems LLC", "NW-1",
                 [("Jordan Lee", "152", "90.00", "$13,680.00")], "$13,680.00")
    make_timesheet(stage / "jordan.xlsx", 2026, 10, [JORDAN])
    for f in ("jordan.xlsx", "wo_j.pdf", "j.pdf"):
        drop(stage / f, root / "inbox" / ("timesheets" if f.endswith("xlsx") else
                                          "work_orders" if f == "wo_j.pdf" else "invoices"))
    scan_once(cfg_for(root))

    time.sleep(1.1)                       # Tomas's file lands a moment later
    make_work_order(stage / "wo_t.pdf", "Kestrel Partners LLC", "Tomas Berg", "70", "01/01/26", "12/31/26")
    make_timesheet(stage / "tomas.xlsx", 2026, 10, [TOMAS])
    drop(stage / "tomas.xlsx", root / "inbox" / "timesheets")
    drop(stage / "wo_t.pdf", root / "inbox" / "work_orders")
    scan_once(cfg_for(root))

    with connect(root / "recon.db") as c:
        assert hours_for(c, "jl001") == Decimal(152), "Jordan's hours were wiped by Tomas's file"
        assert hours_for(c, "tb006") == Decimal(160)
        assert c.execute("SELECT COUNT(*) FROM timesheet_loads").fetchone()[0] == 2


# ------------------------------------------------------------ old databases --
def seed_old(db: Path) -> None:
    old = sqlite3.connect(db)
    old.executescript(OLD_SCHEMA)
    old.execute("INSERT INTO timesheet_loads VALUES (?,?,?,?,?,?,?,?)",
                ("2026-10", "2026-10-01", "2026-10-31", "oct.xlsx", "shaA", 3, 0, "2026-11-01T09:00:00"))
    old.executemany("INSERT INTO timesheet_days VALUES (?,?,?,?,?,?,?,?,?)",
                    [("2026-10", "jl001", "Jordan Lee", "2026-10-01", 1, "8", "0", 0, 1),
                     ("2026-10", "jl001", "Jordan Lee", "2026-10-02", 1, "8", "0", 0, 2),
                     ("2026-10", "jl001", "Jordan Lee", None, 0, "8", "0", 0, 3)])
    old.execute("INSERT INTO work_orders (id, attuid, consultant_name, rate) VALUES (1,'jl001','Jordan Lee','90')")
    old.commit()
    old.close()


def test_an_old_database_is_upgraded_and_keeps_every_row(tmp_path):
    db = tmp_path / "recon.db"
    seed_old(db)
    c = connect(db)
    assert [r["name"] for r in c.execute("PRAGMA table_info(timesheet_loads)") if r["pk"]] == \
        ["month", "source_sha256"]
    assert [r["table"] for r in c.execute("PRAGMA foreign_key_list(timesheet_days)")] == []
    assert c.execute("SELECT COUNT(*) FROM timesheet_days").fetchone()[0] == 3
    assert c.execute("SELECT source_file FROM timesheet_loads").fetchone()[0] == "oct.xlsx"
    assert c.execute("SELECT rate FROM work_orders").fetchone()[0] == "90"
    assert c.execute("SELECT total_hours FROM monthly_hours").fetchone()[0] == 16.0
    assert hours_for(c, "jl001") == Decimal(16)
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    c.close()


def test_old_rows_record_no_file_rather_than_a_wrong_one(tmp_path):
    seed_old(tmp_path / "recon.db")
    c = connect(tmp_path / "recon.db")
    assert {r[0] for r in c.execute("SELECT source_sha256 FROM timesheet_days")} == {""}
    c.close()


def test_opening_an_old_database_twice_upgrades_it_once(tmp_path):
    db = tmp_path / "recon.db"
    seed_old(db)
    connect(db).close()
    connect(db).close()
    c = connect(db)
    assert c.execute("SELECT COUNT(*) FROM timesheet_days").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM timesheet_loads").fetchone()[0] == 1
    c.close()


def test_a_second_file_can_still_not_wipe_rows_written_by_the_old_version(tmp_path):
    """Rows written before the file column existed carry ''; a load naming their day replaces them
    and a load that does not mention that day must leave them alone."""
    db = tmp_path / "recon.db"
    seed_old(db)
    c = connect(db)
    timesheet.store(c, make_timesheet(tmp_path / "v2.xlsx", 2026, 10,
                                      [{"attuid": "jl001", "first": "JORDAN", "last": "LEE",
                                        "days": [date(2026, 10, 1)], "hours": 5}],
                                      banner="HOURS: 10/1/2026 - 10/1/2026"))
    days = {r[0]: r[1] for r in c.execute(
        "SELECT day, regular_hours FROM timesheet_days WHERE attuid='jl001' AND day IS NOT NULL")}
    assert days["2026-10-01"] == "5", "the day the new file covered was not replaced"
    assert days["2026-10-02"] == "8", "a day the new file never mentioned was overwritten"
    assert c.execute("SELECT COUNT(*) FROM timesheet_loads").fetchone()[0] == 2
    c.close()


# ------------------------------------------------- corrections that remove days --
def test_a_corrected_month_wide_file_removes_a_day_that_should_not_be_there(con, tmp_path):
    """The overpayment case: the first report had a day Jordan didn't work. The corrected report
    for the month leaves it out, and that day must go, or the invoice for it still matches."""
    load(con, tmp_path / "month.xlsx", [JORDAN, TOMAS])
    assert hours_for(con, "jl001") == Decimal(152)
    load(con, tmp_path / "month-v2.xlsx", [dict(JORDAN, days=OCT[:18]), TOMAS])
    assert hours_for(con, "jl001") == Decimal(144)
    assert hours_for(con, "tb006") == Decimal(160)


def test_a_one_person_correction_for_the_month_removes_that_persons_extra_days(con, tmp_path):
    load(con, tmp_path / "month.xlsx", [JORDAN, TOMAS, MAYA])
    load(con, tmp_path / "tomas-fixed.xlsx", [dict(TOMAS, days=OCT[:15])])
    assert (hours_for(con, "jl001"), hours_for(con, "tb006"), hours_for(con, "mr002")) == \
        (Decimal(152), Decimal(120), Decimal(136))


def test_a_weekly_file_only_replaces_its_own_week(con, tmp_path):
    load(con, tmp_path / "month.xlsx", [JORDAN])
    load(con, tmp_path / "week1-fix.xlsx", [dict(JORDAN, days=OCT[:3])], banner="HOURS: 10/1/2026 - 10/7/2026")
    assert hours_for(con, "jl001") == Decimal(152 - 2 * 8)        # first week had 5 days, now 3
