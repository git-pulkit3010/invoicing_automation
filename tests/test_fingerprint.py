"""The reference fingerprint describes the data a check depended on - nothing else.

Three things can arrive that a user would call "the same timesheet": the identical file copied in
again, the same hours saved out of Excel a second time, and a genuinely corrected month. The first
two must not re-check anything; the third must. Re-checking means writing a second report and, with
a real agent configured, sending every invoice of the month to Claude again - all for a verdict that
cannot change.

An .xlsx is a zip archive whose entries carry save timestamps, so the *bytes* of a file are not the
*data* in it: that is the whole reason the fingerprint hashes the parsed rows rather than
`source_sha256`.
"""

import logging
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from fixtures import make_invoice, make_timesheet, make_work_order, weekdays
from invoice_check import timesheet
from invoice_check.db import connect as connect_db
from invoice_check.watcher import (WatchConfig, ensure_layout, load_state, reference_fingerprint,
                                   scan_once)

OCT = weekdays(2026, 10)
PEOPLE = [{"attuid": "jl001", "first": "JORDAN", "last": "LEE", "days": OCT[:19]}]      # 152 h
CORRECTED = [{"attuid": "jl001", "first": "JORDAN", "last": "LEE", "days": OCT[:19], "hours": 7}]  # 133 h

#: A month with two people in it, used by the unit-level tests below.
ROWS = [{"attuid": "jl001", "day": "2026-10-01", "regular": "8"},
        {"attuid": "jl001", "day": "2026-10-02", "regular": "8"},
        {"attuid": "ab999", "day": "2026-10-01", "regular": "4", "ot": "2", "correcting": 1}]


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "watched"
    ensure_layout(r)
    return r


def cfg_for(root: Path, **kw) -> WatchConfig:
    defaults = dict(root=root, db=root / "recon.db", interval=0.2, settle=0,
                    agent_cmd=None, agent_workers=4, agent_timeout=60)
    defaults.update(kw)
    return WatchConfig(**defaults)


def staged_timesheet(staging: Path, people: list[dict], name: str = "ATT Time Report Oct.xlsx") -> Path:
    staging.mkdir(exist_ok=True, parents=True)
    return make_timesheet(staging / name, 2026, 10, people)


def drop(src: Path, dest_dir: Path) -> Path:
    """Copy a file into an inbox folder, the way a person dropping it from Explorer does."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    shutil.copy2(src, dest)
    return dest


def setup_matched_invoice(root: Path, staging: Path) -> None:
    """One batch, checked and reported, with a work order and a timesheet in place."""
    staging.mkdir(exist_ok=True, parents=True)
    make_work_order(staging / "wo_jl.pdf", "Northwind Systems LLC", "Jordan Lee", "90", "01/01/26", "12/31/26")
    drop(staging / "wo_jl.pdf", root / "inbox" / "work_orders")
    make_invoice(staging / "Northwind Systems_Jordan Lee_1001-103126.pdf", "Northwind Systems LLC", "NW-4417",
                 [("Jordan Lee", "152", "90.00", "$13,680.00")], "$13,680.00")
    drop(staging / "Northwind Systems_Jordan Lee_1001-103126.pdf", root / "inbox" / "invoices")
    drop(staged_timesheet(staging, PEOPLE), root / "inbox" / "timesheets")
    assert scan_once(cfg_for(root)) is not None


def reports(root: Path) -> set[str]:
    return {p.name for p in (root / "reports").glob("*.xlsx")}


def seed(db: Path, rows: list[dict] = ROWS, period=("2026-10-01", "2026-10-31"),
         month: str = "2026-10") -> None:
    con = connect_db(db)
    con.execute("INSERT INTO timesheet_loads VALUES (?,?,?,?,?,?,?,?)",
                (month, period[0], period[1], "oct.xlsx", "filesha", len(rows), 0,
                 "2026-11-01T09:00:00"))
    for i, row in enumerate(rows):
        con.execute("INSERT INTO timesheet_days (month, attuid, name, day, in_period, regular_hours, "
                    "ot_hours, correcting, source_row) VALUES (?,?,?,?,?,?,?,?,?)",
                    (month, row["attuid"], row.get("name", "Jordan Lee"), row["day"],
                     row.get("in_period", 1), row.get("regular", "8"), row.get("ot", "0"),
                     row.get("correcting", 0), row.get("source_row", i + 1)))
    con.commit()
    con.close()


def mutate(db: Path, sql: str) -> None:
    con = connect_db(db)
    con.execute(sql)
    con.commit()
    con.close()


# --------------------------------------------- an xlsx's bytes are not its data --
def test_the_same_data_written_twice_gives_different_bytes(tmp_path):
    """The premise of everything below: openpyxl stamps the save time into the zip."""
    people = [{"attuid": "jl001", "first": "J", "last": "L", "days": OCT[:5]}]
    first = make_timesheet(tmp_path / "first.xlsx", 2026, 10, people)
    time.sleep(1.1)
    again = make_timesheet(tmp_path / "again.xlsx", 2026, 10, people)
    assert first.read_bytes() != again.read_bytes(), \
        "these two files are now byte-identical; this test no longer proves what it exists to prove"


def test_two_files_with_the_same_data_fingerprint_the_same(root):
    """Different bytes, different file name, different load time - the same month's numbers."""
    db = root / "recon.db"
    people = [{"attuid": "jl001", "first": "J", "last": "L", "days": OCT[:6]}]
    first = make_timesheet(root / "one.xlsx", 2026, 10, people)
    time.sleep(1.1)
    again = make_timesheet(root / "two.xlsx", 2026, 10, people)
    assert first.read_bytes() != again.read_bytes()

    con = connect_db(db)
    timesheet.store(con, first)
    after_first = reference_fingerprint(db, "2026-10")
    timesheet.store(con, again)                       # ts-load replaces the month
    after_again = reference_fingerprint(db, "2026-10")
    con.close()
    assert after_first == after_again
    assert sqlite3.connect(db).execute(
        "SELECT source_sha256 FROM timesheet_loads").fetchone()[0] != ""


def test_source_sha256_is_still_recorded(root):
    """The file hash stays in the database as the audit trail of which file was loaded."""
    db = root / "recon.db"
    con = connect_db(db)
    timesheet.store(con, make_timesheet(root / "oct.xlsx", 2026, 10, PEOPLE))
    row = con.execute("SELECT source_sha256, source_file FROM timesheet_loads").fetchone()
    con.close()
    assert len(row["source_sha256"]) == 64 and row["source_file"] == "oct.xlsx"


def test_fingerprint_ignores_which_file_a_month_came_from(root):
    """Name, bytes and load time are all about the file; none of them decide a number."""
    db = root / "recon.db"
    seed(db)
    base = reference_fingerprint(db, "2026-10")
    for sql in ("UPDATE timesheet_loads SET source_sha256='deadbeef' WHERE month='2026-10'",
                "UPDATE timesheet_loads SET source_file='renamed by hand.xlsx' WHERE month='2026-10'",
                "UPDATE timesheet_loads SET loaded_at='2099-01-01T00:00:00' WHERE month='2026-10'",
                "UPDATE timesheet_loads SET rows_loaded=999, rows_excluded=7 WHERE month='2026-10'"):
        mutate(db, sql)
        assert reference_fingerprint(db, "2026-10") == base, f"still covered: {sql}"


def test_fingerprint_ignores_the_row_number_when_the_data_is_the_same(root):
    """source_row orders the hash but is not hashed: a row can move down the sheet."""
    db = root / "recon.db"
    seed(db)
    base = reference_fingerprint(db, "2026-10")
    mutate(db, "UPDATE timesheet_days SET source_row=100-source_row")
    assert reference_fingerprint(db, "2026-10") == base


def test_fingerprint_does_not_depend_on_the_order_rows_were_stored_in(tmp_path):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    seed(a)
    seed(b, list(reversed(ROWS)))
    assert reference_fingerprint(a, "2026-10") == reference_fingerprint(b, "2026-10")


# ------------------------------------------------- what the timesheet part covers --
@pytest.mark.parametrize("sql", [
    "UPDATE timesheet_days SET regular_hours='9' WHERE attuid='jl001' AND day='2026-10-01'",
    "UPDATE timesheet_days SET ot_hours='3' WHERE attuid='jl001' AND day='2026-10-01'",
    "UPDATE timesheet_days SET in_period=0 WHERE attuid='jl001' AND day='2026-10-01'",
    "UPDATE timesheet_days SET correcting=1 WHERE attuid='jl001' AND day='2026-10-01'",
    "UPDATE timesheet_days SET attuid='zz001' WHERE attuid='jl001' AND day='2026-10-01'",
    "UPDATE timesheet_days SET day='2026-10-09' WHERE attuid='jl001' AND day='2026-10-01'",
    "UPDATE timesheet_days SET regular_hours='7.5' WHERE attuid='ab999'",
    "UPDATE timesheet_days SET correcting=0 WHERE attuid='ab999'",
    "DELETE FROM timesheet_days WHERE attuid='ab999'",
])
def test_everything_that_changes_an_expected_amount_changes_the_fingerprint(root, sql):
    db = root / "recon.db"
    seed(db)
    base = reference_fingerprint(db, "2026-10")
    mutate(db, sql)
    assert reference_fingerprint(db, "2026-10") != base, f"not covered: {sql}"


@pytest.mark.parametrize("sql", [
    "UPDATE timesheet_loads SET period_start='2026-10-02' WHERE month='2026-10'",
    "UPDATE timesheet_loads SET period_end='2026-10-30' WHERE month='2026-10'",
])
def test_the_period_the_month_covers_is_part_of_the_data(root, sql):
    """Which days count as in-month is decided by the period, so it is part of the reference."""
    db = root / "recon.db"
    seed(db)
    base = reference_fingerprint(db, "2026-10")
    mutate(db, sql)
    assert reference_fingerprint(db, "2026-10") != base, f"not covered: {sql}"


def test_a_name_on_the_timesheet_alone_is_not_reference_data(root):
    """`name` is how a person is labelled; the hours are what an invoice is checked against."""
    db = root / "recon.db"
    seed(db)
    base = reference_fingerprint(db, "2026-10")
    mutate(db, "UPDATE timesheet_days SET name='Jordan L. Lee'")
    assert reference_fingerprint(db, "2026-10") == base


# ------------------------------------------------------- the work orders --
def test_fingerprint_ignores_when_a_work_order_was_touched(root):
    """`wo-set` stamps updated_at on every write, so it cannot be part of the hash."""
    db = root / "recon.db"
    con = connect_db(db)
    con.execute("INSERT INTO work_orders (id, attuid, consultant_name, rate, start_date, end_date, "
                "status, confirmed, updated_at) VALUES (1,'jl001','Jordan Lee','90','2026-01-01',"
                "'2026-12-31','Verified',0,'2026-11-01T09:00:00')")
    con.commit()
    before = reference_fingerprint(db, "2026-10")
    con.execute("UPDATE work_orders SET updated_at='2026-11-02T17:30:00' WHERE id=1")
    con.commit()
    con.close()
    assert reference_fingerprint(db, "2026-10") == before


@pytest.mark.parametrize("sql", [
    "UPDATE work_orders SET rate='95' WHERE id=1",
    "UPDATE work_orders SET confirmed=1 WHERE id=1",
    "UPDATE work_orders SET status='Expired' WHERE id=1",
    "UPDATE work_orders SET end_date='2026-10-31' WHERE id=1",
    "UPDATE work_orders SET start_date='2026-06-01' WHERE id=1",
    "UPDATE work_orders SET attuid='zz001' WHERE id=1",
])
def test_everything_about_a_work_order_that_changes_a_verdict_changes_the_fingerprint(root, sql):
    db = root / "recon.db"
    con = connect_db(db)
    con.execute("INSERT INTO work_orders (id, attuid, consultant_name, rate, start_date, end_date, "
                "status, confirmed, updated_at) VALUES (1,'jl001','Jordan Lee','90','2026-01-01',"
                "'2026-12-31','Verified',0,'2026-11-01T09:00:00')")
    con.commit()
    con.close()
    base = reference_fingerprint(db, "2026-10")
    mutate(db, sql)
    assert reference_fingerprint(db, "2026-10") != base, f"not covered: {sql}"


def test_fingerprint_without_a_database(root):
    assert reference_fingerprint(root / "nothing.db", "2026-10") == "no-db"


def test_fingerprint_covers_every_month_when_no_month_is_given(root):
    """month=None hashes the whole database; a named month hashes only that month."""
    db = root / "recon.db"
    seed(db)
    october, everything = reference_fingerprint(db, "2026-10"), reference_fingerprint(db, None)
    seed(db, rows=[{"attuid": "jl001", "day": "2026-11-03", "regular": "6"}],
         period=("2026-11-01", "2026-11-30"), month="2026-11")
    assert reference_fingerprint(db, None) != everything, "another month changed and it did not notice"
    assert reference_fingerprint(db, "2026-10") == october, "asking about October picked up November"


# ------------------------------------------------------------- end to end --
def test_case_1_the_identical_file_dropped_again_does_not_recheck(root, tmp_path):
    """Byte for byte the same file: no re-check, no second report, stored fingerprint unchanged."""
    s1 = tmp_path / "s1"
    setup_matched_invoice(root, s1)
    before, fingerprint = reports(root), load_state(root)["fingerprints"]["2026-10"]

    time.sleep(1.1)                       # report names carry a second-resolution stamp
    drop(s1 / "ATT Time Report Oct.xlsx", root / "inbox" / "timesheets")
    assert scan_once(cfg_for(root)) is None, "the identical timesheet triggered a re-check"
    assert reports(root) == before
    state = load_state(root)
    assert state["fingerprints"]["2026-10"] == fingerprint and len(state["batches"]) == 1


def test_case_2_the_same_data_saved_again_does_not_recheck(root, tmp_path):
    """The broken case: opened in Excel and saved without touching a number.

    New bytes, same hours. This is what a user means by "the same file, slightly corrected".
    """
    s1 = tmp_path / "s1"
    setup_matched_invoice(root, s1)
    before, fingerprint = reports(root), load_state(root)["fingerprints"]["2026-10"]

    time.sleep(1.1)
    resaved = staged_timesheet(tmp_path / "s2", PEOPLE, "ATT Time Report Oct.xlsx")
    assert (s1 / "ATT Time Report Oct.xlsx").read_bytes() != resaved.read_bytes(), \
        "the re-saved file is not actually a different file; this case is not being tested"

    drop(resaved, root / "inbox" / "timesheets")
    assert scan_once(cfg_for(root)) is None, "re-saving the same data triggered a re-check"
    assert reports(root) == before, "a second report was written for data that did not change"
    assert load_state(root)["fingerprints"]["2026-10"] == fingerprint


def test_case_2_also_holds_for_a_month_that_has_not_been_checked_yet(root, tmp_path):
    """No batch in state yet: the fingerprint itself must still be the same across re-saves."""
    s1 = tmp_path / "s1"
    staged = staged_timesheet(s1, PEOPLE)
    drop(staged, root / "inbox" / "timesheets")
    scan_once(cfg_for(root))
    first = reference_fingerprint(root / "recon.db", "2026-10")

    time.sleep(1.1)
    drop(staged_timesheet(tmp_path / "s2", PEOPLE, "ATT Time Report Oct.xlsx"),
         root / "inbox" / "timesheets")
    scan_once(cfg_for(root))
    assert reference_fingerprint(root / "recon.db", "2026-10") == first


def test_case_3_a_corrected_timesheet_still_rechecks(root, tmp_path):
    """Same month, different hours: the month is replaced, the fingerprint moves, a report lands."""
    s1 = tmp_path / "s1"
    setup_matched_invoice(root, s1)
    before, fingerprint = reports(root), load_state(root)["fingerprints"]["2026-10"]
    assert newest_verdicts(root) == {"NW-4417": "MATCH"}

    time.sleep(1.1)
    drop(staged_timesheet(tmp_path / "s2", CORRECTED, "ATT Time Report Oct v2.xlsx"),
         root / "inbox" / "timesheets")
    assert scan_once(cfg_for(root)) is not None, "a corrected timesheet did not trigger a re-check"

    assert reports(root) == before, "the re-check wrote a second report instead of updating the first"
    from openpyxl import load_workbook
    changes = list(load_workbook(sorted((root / "reports").glob("*.xlsx"))[-1])["Changes"]
                   .iter_rows(min_row=2, values_only=True))
    assert changes and changes[-1][3] == "MATCH" and changes[-1][4] != "MATCH", changes
    current = reference_fingerprint(root / "recon.db", "2026-10")
    assert current != fingerprint, "the corrected hours did not change the fingerprint"
    assert load_state(root)["fingerprints"]["2026-10"] == current, "the new fingerprint was not stored"
    # 133 h against an invoice claiming 152 h is not something the rules can settle, and this test
    # runs with no agent, so the invoice comes back needing review - but not as the old MATCH
    assert "MATCH" not in newest_verdicts(root).values(), "the old verdict was carried over untouched"


def newest_verdicts(root: Path) -> dict:
    from openpyxl import load_workbook
    files = sorted((root / "reports").glob("*.xlsx"), key=lambda p: p.stat().st_mtime)
    ws = load_workbook(files[-1])["Results"]
    hdr = [c.value for c in ws[1]]
    return {d["Invoice #"]: d["Verdict"] for d in (dict(zip(hdr, r)) for r in
            ws.iter_rows(min_row=2, values_only=True))}


# ------------------------------------------------------------- the log --
def test_the_log_says_what_did_not_change_when_a_timesheet_is_re_dropped(root, tmp_path, caplog):
    s1 = tmp_path / "s1"
    setup_matched_invoice(root, s1)
    time.sleep(1.1)
    with caplog.at_level(logging.INFO, logger="invoice_check.watch"):
        drop(s1 / "ATT Time Report Oct.xlsx", root / "inbox" / "timesheets")
        scan_once(cfg_for(root))
    assert "data unchanged" in caplog.text and "nothing was re-checked" in caplog.text
    assert "reference data changed" not in caplog.text


def test_the_log_says_when_the_data_really_changed(root, tmp_path, caplog):
    s1 = tmp_path / "s1"
    setup_matched_invoice(root, s1)
    time.sleep(1.1)
    with caplog.at_level(logging.INFO, logger="invoice_check.watch"):
        drop(staged_timesheet(tmp_path / "s2", CORRECTED, "Oct v2.xlsx"), root / "inbox" / "timesheets")
        scan_once(cfg_for(root))
    assert "timesheet loaded:" in caplog.text
    assert "reference data changed for 2026-10" in caplog.text
    assert "data unchanged" not in caplog.text


def test_the_first_load_of_a_month_is_logged_as_loaded(root, tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger="invoice_check.watch"):
        setup_matched_invoice(root, tmp_path / "s1")
    assert "timesheet loaded:" in caplog.text and "data unchanged" not in caplog.text


def test_an_open_report_gets_its_update_beside_it_and_the_next_update_replaces_it(root, tmp_path, monkeypatch):
    """On Windows a report open in Excel can't be replaced: the update must not be lost."""
    import os as _os
    from invoice_check import watcher as w
    setup_matched_invoice(root, tmp_path / "s1")
    report = next((root / "reports").glob("*.xlsx"))
    real_replace = _os.replace

    def locked(src, dst):
        if Path(dst) == report:
            raise PermissionError(13, "The process cannot access the file", str(dst))
        return real_replace(src, dst)
    monkeypatch.setattr(w.os, "replace", locked)
    time.sleep(1.1)
    drop(staged_timesheet(tmp_path / "s2", CORRECTED, "ATT Time Report Oct v2.xlsx"),
         root / "inbox" / "timesheets")
    scan_once(cfg_for(root))
    side = report.with_name(report.stem + "_updated.xlsx")
    assert side.exists(), "the update was lost because the report was open"
    assert "MATCH" not in newest_verdicts(root).values()

    monkeypatch.setattr(w.os, "replace", real_replace)               # report closed again
    w.update_report(report, side, "test")
    assert not side.exists(), "the side copy stayed after the report could be replaced"
