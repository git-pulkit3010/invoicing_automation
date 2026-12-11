"""Tests for the three additions: single-folder intake, work-order
extension, and 28-day billing cycles + the final Excel.

    python -m unittest tests.test_new_features -v
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from invoicing import billing_cycle, excel_report, sorter, wo_extension  # noqa: E402
from invoicing.config import BASE_DIR as PROJECT  # noqa: E402
from invoicing.db import connect  # noqa: E402


class SorterTests(unittest.TestCase):
    """The sorter must place documents by content, never by file name."""

    def test_sample_documents_are_classified(self):
        invoices = sorted((PROJECT / "invoices").glob("*.pdf"))
        work_orders = sorted((PROJECT / "work_orders").glob("*.pdf"))
        self.assertTrue(invoices and work_orders, "sample documents are missing")
        for path in invoices:
            kind, evidence = sorter.classify(path)
            self.assertEqual(kind, "invoice", f"{path.name} -> {evidence}")
        for path in work_orders:
            kind, evidence = sorter.classify(path)
            self.assertEqual(kind, "work_order", f"{path.name} -> {evidence}")

    def test_workbook_is_recognised(self):
        workbooks = sorted(PROJECT.glob("*.xlsx"))
        self.assertTrue(workbooks, "sample workbook is missing")
        kind, _ = sorter.classify(workbooks[0])
        self.assertEqual(kind, "timesheet")

    def test_unsupported_type_is_not_moved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notes.txt"
            path.write_text("hello", encoding="utf-8")
            kind, evidence = sorter.classify(path)
            self.assertEqual(kind, "unsorted")
            self.assertIn("unsupported", evidence["reason"])

    def test_sort_moves_files_and_reports_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            invoices = root / "invoices"
            work_orders = root / "work_orders"
            for folder in (inbox, invoices, work_orders):
                folder.mkdir()
            sample_invoice = sorted((PROJECT / "invoices").glob("*.pdf"))[0]
            sample_wo = sorted((PROJECT / "work_orders").glob("*.pdf"))[0]
            shutil.copy2(sample_invoice, inbox / sample_invoice.name)
            shutil.copy2(sample_wo, inbox / sample_wo.name)

            report = sorter.sort_inbox(
                inbox=inbox, invoices_dir=invoices,
                work_orders_dir=work_orders, excel_path=root / "master.xlsx",
                unsorted_dir=inbox / "_unsorted",
            )
            self.assertEqual(report["counts"]["sorted"], 2)
            self.assertTrue((invoices / sample_invoice.name).is_file())
            self.assertTrue((work_orders / sample_wo.name).is_file())
            self.assertFalse((inbox / sample_invoice.name).exists())

            # Dropping the same document again must not create a second copy.
            shutil.copy2(sample_invoice, inbox / sample_invoice.name)
            again = sorter.sort_inbox(
                inbox=inbox, invoices_dir=invoices,
                work_orders_dir=work_orders, excel_path=root / "master.xlsx",
                unsorted_dir=inbox / "_unsorted",
            )
            self.assertEqual(again["counts"]["duplicates"], 1)
            self.assertEqual(again["counts"]["sorted"], 0)
            self.assertTrue((inbox / sample_invoice.name).is_file())


class _Fixture(unittest.TestCase):
    """A small database with one expired work order and one invoice."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = connect(self.root / "test.db")
        self.conn.execute(
            "INSERT INTO contractors (contractor_id, first_name, last_name, "
            "full_name, normalized_name, vendor_name) VALUES "
            "('ab1234','Ann','Bee','Ann Bee','ann bee','Vendor Co')"
        )
        self.conn.execute(
            "INSERT INTO work_orders (source_file, consultant_id, work_order_ref, "
            "vendor_name, consultant_name, billing_rate, rate_unit, start_date, "
            "end_date, extraction_status) VALUES "
            "('wo.pdf','ab1234','WO-1','Vendor Co','Ann Bee','100','hourly',"
            "'2026-01-01','2026-03-31','verified')"
        )
        # Two worked days after the work order expired.
        for day, row in (("2026-10-01", 11), ("2026-10-02", 12)):
            self.conn.execute(
                "INSERT INTO timesheet_entries (contractor_id, work_date, "
                "period_year, period_month, regular_hours, ot_hours, total_hours, "
                "source_row) VALUES ('ab1234', ?, 2026, 10, 8, 0, 8, ?)",
                (day, row),
            )
        self.conn.execute(
            "INSERT INTO invoices (source_file, contractor_id, contractor_name, "
            "billing_period, period_year, period_month, extracted_json) VALUES "
            "('inv.pdf','ab1234','Ann Bee','10/01/2026 - 10/28/2026',2026,10,?)",
            (json.dumps({"line_items": [{"quantity": "16"}]}),),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()


class WorkOrderExtensionTests(_Fixture):
    def test_continued_work_is_verified(self):
        check = wo_extension.verify_continued_work(
            self.conn, "ab1234", 2026, 10, "inv.pdf"
        )
        self.assertTrue(check["verified"])
        self.assertEqual(check["hours_after_end"], 16.0)
        self.assertEqual(check["proposed_end_date"], "2026-10-02")
        self.assertEqual(check["invoice_hours"], 16.0)

    def test_extension_requires_an_approver(self):
        result = wo_extension.extend_work_order(
            self.conn, "ab1234", 2026, 10, "inv.pdf"
        )
        self.assertFalse(result["applied"])
        row = self.conn.execute(
            "SELECT end_date FROM work_orders WHERE source_file = 'wo.pdf'"
        ).fetchone()
        self.assertEqual(row["end_date"], "2026-03-31")

    def test_extension_is_applied_and_recorded(self):
        result = wo_extension.extend_work_order(
            self.conn, "ab1234", 2026, 10, "inv.pdf",
            approved_by="ap@example.com", note="checked",
            output_dir=self.root,
        )
        self.assertTrue(result["applied"])
        self.assertEqual(result["new_end_date"], "2026-10-02")
        row = self.conn.execute(
            "SELECT end_date FROM work_orders WHERE source_file = 'wo.pdf'"
        ).fetchone()
        self.assertEqual(row["end_date"], "2026-10-02")
        self.assertEqual(len(wo_extension.amendments(self.conn, "ab1234")), 1)

    def test_invoice_that_bills_less_blocks_the_extension(self):
        self.conn.execute(
            "UPDATE invoices SET extracted_json = ? WHERE source_file = 'inv.pdf'",
            (json.dumps({"line_items": [{"quantity": "8"}]}),),
        )
        self.conn.commit()
        check = wo_extension.verify_continued_work(
            self.conn, "ab1234", 2026, 10, "inv.pdf"
        )
        self.assertFalse(check["verified"])
        self.assertIn("does not corroborate", check["reasons"][0])

    def test_no_hours_after_the_end_date_blocks_the_extension(self):
        self.conn.execute("DELETE FROM timesheet_entries")
        self.conn.commit()
        check = wo_extension.verify_continued_work(
            self.conn, "ab1234", 2026, 10, "inv.pdf"
        )
        self.assertFalse(check["verified"])
        self.assertIn("no evidence of continued work", check["reasons"][0])


class BillingCycleTests(_Fixture):
    def test_28_day_span_is_detected(self):
        findings = billing_cycle.detect_from_invoices(self.conn)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["spans_days"], [28])
        self.assertEqual(findings[0]["proposed_cycle_days"], 28)

    def test_dates_are_empty_until_confirmed(self):
        start, end = billing_cycle.cycle_dates(
            self.conn, "ab1234", 2026, 10, "10/01/2026 - 10/28/2026",
            registry={"contractors": {}},
        )
        self.assertIsNone(start)
        self.assertIsNone(end)

    def test_confirmed_contractor_gets_the_invoice_dates(self):
        registry_path = self.root / "cycles.json"
        billing_cycle.confirm(self.conn, "ab1234", path=registry_path)
        registry = billing_cycle.load_registry(registry_path)
        start, end = billing_cycle.cycle_dates(
            self.conn, "ab1234", 2026, 10, "10/01/2026 - 10/28/2026", registry
        )
        self.assertEqual((start, end), ("2026-10-01", "2026-10-28"))

    def test_registry_dates_win(self):
        registry = {"contractors": {"ab1234": {
            "cycle_days": 28, "cycle_start": "2026-09-04", "cycle_end": "2026-10-01",
        }}}
        start, end = billing_cycle.cycle_dates(
            self.conn, "ab1234", 2026, 10, "10/01/2026 - 10/28/2026", registry
        )
        self.assertEqual((start, end), ("2026-09-04", "2026-10-01"))


class ExcelReportTests(_Fixture):
    def _store_result(self):
        self.conn.execute(
            "INSERT INTO reconciliation_results (invoice_file, status, "
            "contractor_id, result_json, created_at) VALUES (?,?,?,?,?)",
            (
                "inv.pdf", "MATCH", "ab1234",
                json.dumps({
                    "invoice_file": "inv.pdf",
                    "contractor_id": "ab1234",
                    "contractor_name": "Ann Bee",
                    "status": "MATCH",
                    "period_year": 2026,
                    "period_month": 10,
                    "reasons": ["ok"],
                    "warnings": [],
                    "audit": {"work_order": {"end_date": "2026-03-31"}},
                }),
                "2026-10-31T00:00:00+00:00",
            ),
        )
        self.conn.commit()

    def test_cycle_columns_only_for_confirmed_contractors(self):
        self._store_result()
        rows = excel_report.collect_rows(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["cycle_start_date"])
        self.assertIsNone(rows[0]["cycle_end_date"])

        billing_cycle.confirm(self.conn, "ab1234", path=self.root / "cycles.json")
        # excel_report imported load_registry by name, so patch it there.
        original = excel_report.load_registry
        excel_report.load_registry = lambda path=None: original(self.root / "cycles.json")
        try:
            rows = excel_report.collect_rows(self.conn)
        finally:
            excel_report.load_registry = original
        self.assertEqual(rows[0]["cycle_days"], 28)
        self.assertEqual(rows[0]["cycle_start_date"], "2026-10-01")
        self.assertEqual(rows[0]["cycle_end_date"], "2026-10-28")

    def test_workbook_is_written(self):
        self._store_result()
        target = self.root / "out.xlsx"
        summary = excel_report.write_excel(self.conn, target)
        self.assertTrue(target.is_file())
        self.assertEqual(summary["rows"], 1)


if __name__ == "__main__":
    unittest.main()
