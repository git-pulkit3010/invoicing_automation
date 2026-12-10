"""The skill zip: everything the engine needs, nothing the user's data folder holds."""

import importlib.util
from pathlib import Path
from zipfile import ZipFile

PROJECT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("build_skill", PROJECT / "scripts" / "build_skill.py")
build_skill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_skill)


def test_zip_contents(tmp_path):
    out = build_skill.build(tmp_path / "skill.zip")
    names = ZipFile(out).namelist()
    assert names and all(n.startswith("invoice-check/") for n in names)
    for need in ("SKILL.md", "USER_GUIDE.md", "README.md", "requirements.txt", "session_hook.py",
                 "prompts/EXTRACTION.md", "invoice_check/__main__.py", "invoice_check/hook.py",
                 "invoice_check/watcher.py", "vendor/pulkit/invoicing/extract.py"):
        assert f"invoice-check/{need}" in names
    for bad in ("tests/", "data/", "work/", ".venv/", ".git/", "__pycache__", ".pyc"):
        assert not any(bad in n for n in names), bad


def test_same_tree_same_bytes(tmp_path):
    a = build_skill.build(tmp_path / "a.zip")
    b = build_skill.build(tmp_path / "b.zip")
    assert a.read_bytes() == b.read_bytes()


# --include-data is tested against a synthetic project so it never touches the real data/
# folder (which is private, git-ignored, and absent on CI).
def _synthetic_project(tmp_path):
    proj = tmp_path / "proj"
    for f in build_skill.FILES:
        p = proj / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    (proj / "data").mkdir(parents=True, exist_ok=True)
    (proj / "data" / "Vendor_Person_1001-103126.pdf").write_bytes(b"x")   # period -> invoices
    (proj / "data" / "Someone_Work_Order_CN.pdf").write_bytes(b"x")        # no period -> work_orders
    (proj / "data" / "CMPM Report.xlsx").write_bytes(b"x")                 # spreadsheet -> timesheets
    (proj / "data" / "stray-installer.deb").write_bytes(b"x")              # must be skipped
    (proj / "data" / "notes.txt").write_bytes(b"x")                        # must be skipped
    return proj


def test_data_kind_classification():
    assert build_skill.data_kind("CMPM Report_1001-103126_Final.xlsx") == "timesheets"
    assert build_skill.data_kind("Edge Centric_Person_1001-103126.pdf") == "invoices"
    assert build_skill.data_kind("Harish Giriraju Vendor_Work_Order_CN.pdf") == "work_orders"
    assert build_skill.data_kind("Harshini Barla_WO.pdf") == "work_orders"


def test_data_files_keeps_only_invoice_kinds(tmp_path):
    proj = _synthetic_project(tmp_path)
    assert build_skill.data_files(proj) == ["data/CMPM Report.xlsx",
                                            "data/Someone_Work_Order_CN.pdf",
                                            "data/Vendor_Person_1001-103126.pdf"]


def test_default_zip_excludes_data(tmp_path):
    proj = _synthetic_project(tmp_path)
    assert not any(n.startswith("data/") for n in build_skill.skill_files(proj))


def test_include_data_files_into_inbox_folders(tmp_path):
    proj = _synthetic_project(tmp_path)
    out = build_skill.build(tmp_path / "with-data.zip", proj, include_data=True)
    names = ZipFile(out).namelist()
    assert "invoice-check/data/invoices/Vendor_Person_1001-103126.pdf" in names
    assert "invoice-check/data/work_orders/Someone_Work_Order_CN.pdf" in names
    assert "invoice-check/data/timesheets/CMPM Report.xlsx" in names
    # non-invoice files are skipped entirely
    assert not any("stray-installer.deb" in n or n.endswith("data/notes.txt") for n in names)
    # every packed data file is a pdf or spreadsheet
    assert not any(n.startswith("invoice-check/data/") and not n.endswith((".pdf", ".xlsx"))
                   for n in names)
