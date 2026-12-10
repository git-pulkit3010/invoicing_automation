"""Build the self-contained Claude Code skill zip.

    python scripts/build_skill.py [--out dist/invoice-check-skill.zip] [--include-data]

The zip holds one folder, invoice-check/, that unzips straight into ~/.claude/skills/ (or a
project's .claude/skills/). It carries the engine, the rules extractor, the extraction prompt,
the skill instructions and the user guide - and, by default, never any data, database, run
output, tests, venv or git metadata. Entries are sorted with a fixed timestamp, so the same
tree builds the same zip byte for byte.

`--include-data` adds the invoice files under data/ (PDFs and timesheet Excels only, so stray
non-invoice files are left out) into invoice-check/data/. That is a convenience for trying the
skill end to end; it is NOT the shipping zip, since data/ holds real, private documents.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

PROJECT = Path(__file__).resolve().parent.parent
SKILL_NAME = "invoice-check"

FILES = ["SKILL.md", "USER_GUIDE.md", "README.md", "requirements.txt", "session_hook.py",
         "prompts/EXTRACTION.md"]
DIRS = ["invoice_check", "vendor"]
FIXED_DATE = (1980, 1, 1, 0, 0, 0)

#: The only kinds of file that belong in data/ - so --include-data skips anything else
#: (a stray installer, a notes file, a database) without anyone having to name it.
DATA_EXTS = {".pdf", ".xlsx", ".xlsm", ".xls"}
SPREADSHEET_EXTS = {".xlsx", ".xlsm", ".xls"}

#: The billing-period stamp in an invoice file name (`_1001-103126` = 1-31 Oct 2026). The engine
#: reads a file's month from exactly this (see watcher.invoice_month), so it is also how the trial
#: bundle tells an invoice from a work order: a period in the name is an invoice, any other PDF is
#: a work order, and a spreadsheet is a timesheet. The three inbox folder names match the watcher's.
_INVOICE_PERIOD = re.compile(r"_\d{4}-\d{6}(?:\D|$)")


def data_kind(name: str) -> str:
    """Which inbox folder a data file belongs in: timesheets, work_orders or invoices."""
    ext = Path(name).suffix.lower()
    if ext in SPREADSHEET_EXTS:
        return "timesheets"
    if ext == ".pdf" and _INVOICE_PERIOD.search(name):
        return "invoices"
    return "work_orders"


def data_files(project: Path = PROJECT) -> list[str]:
    """Invoice files under data/, as project-relative posix source paths, sorted."""
    data = project / "data"
    if not data.is_dir():
        return []
    return sorted(str(p.relative_to(project).as_posix())
                  for p in data.rglob("*") if p.is_file() and p.suffix.lower() in DATA_EXTS)


def arcname(rel: str) -> str:
    """Where a source file lands in the zip. Data files are filed into their inbox folder so
    seeding a watch root is one copy: `cp -r invoice-check/data/* ROOT/inbox/`."""
    p = Path(rel)
    if p.parts[:1] == ("data",) and len(p.parts) >= 2:
        return f"data/{data_kind(p.name)}/{p.name}"
    return rel


def skill_files(project: Path = PROJECT, include_data: bool = False) -> list[str]:
    """Every file that goes into the zip, as project-relative posix paths, sorted."""
    out = list(FILES)
    for d in DIRS:
        out += [str(p.relative_to(project).as_posix())
                for p in (project / d).rglob("*.py")
                if "__pycache__" not in p.parts]
    if include_data:
        out += data_files(project)
    missing = [f for f in out if not (project / f).is_file()]
    if missing:
        raise SystemExit(f"missing from {project}: {', '.join(missing)}")
    return sorted(out)


def build(out: Path, project: Path = PROJECT, include_data: bool = False) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(out, "w", ZIP_DEFLATED) as z:
        for rel in sorted(skill_files(project, include_data), key=arcname):
            info = ZipInfo(f"{SKILL_NAME}/{arcname(rel)}", date_time=FIXED_DATE)
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, (project / rel).read_bytes())
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, default=PROJECT / "dist" / f"{SKILL_NAME}-skill.zip")
    p.add_argument("--include-data", action="store_true",
                   help="also pack the invoice files under data/ (for an end-to-end trial; "
                        "not the shipping zip, since data/ holds real documents)")
    a = p.parse_args(argv)
    out = build(a.out, include_data=a.include_data)
    names = sorted((arcname(r) for r in skill_files(include_data=a.include_data)))
    print(f"built {out} ({out.stat().st_size:,} bytes, {len(names)} files"
          + (", includes data/ filed into inbox folders" if a.include_data else "") + ")")
    for n in names:
        print(f"  {SKILL_NAME}/{n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
