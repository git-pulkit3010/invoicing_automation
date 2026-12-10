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
