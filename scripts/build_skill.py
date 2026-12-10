"""Build the self-contained Claude Code skill zip.

    python scripts/build_skill.py [--out dist/invoice-check-skill.zip]

The zip holds one folder, invoice-check/, that unzips straight into ~/.claude/skills/ (or a
project's .claude/skills/). It carries the engine, the rules extractor, the extraction prompt,
the skill instructions and the user guide - and never any data, database, run output, tests,
venv or git metadata. Entries are sorted with a fixed timestamp, so the same tree builds the
same zip byte for byte.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

PROJECT = Path(__file__).resolve().parent.parent
SKILL_NAME = "invoice-check"

FILES = ["SKILL.md", "USER_GUIDE.md", "README.md", "requirements.txt", "session_hook.py",
         "prompts/EXTRACTION.md"]
DIRS = ["invoice_check", "vendor"]
FIXED_DATE = (1980, 1, 1, 0, 0, 0)


def skill_files(project: Path = PROJECT) -> list[str]:
    """Every file that goes into the zip, as project-relative posix paths, sorted."""
    out = list(FILES)
    for d in DIRS:
        out += [str(p.relative_to(project).as_posix())
                for p in (project / d).rglob("*.py")
                if "__pycache__" not in p.parts]
    missing = [f for f in out if not (project / f).is_file()]
    if missing:
        raise SystemExit(f"missing from {project}: {', '.join(missing)}")
    return sorted(out)


def build(out: Path, project: Path = PROJECT) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(out, "w", ZIP_DEFLATED) as z:
        for rel in skill_files(project):
            info = ZipInfo(f"{SKILL_NAME}/{rel}", date_time=FIXED_DATE)
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, (project / rel).read_bytes())
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, default=PROJECT / "dist" / f"{SKILL_NAME}-skill.zip")
    a = p.parse_args(argv)
    out = build(a.out)
    names = skill_files()
    print(f"built {out} ({out.stat().st_size:,} bytes, {len(names)} files)")
    for n in names:
        print(f"  {SKILL_NAME}/{n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
