"""Frontend unit tests for editor dirty-state guards and keyboard navigation."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS_TEST = ROOT / "tests" / "js" / "dirty_guards.test.mjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required for JS DOM tests")
def test_frontend_dirty_guards_and_keyboard_navigation():
    res = subprocess.run(
        ["node", "--test", str(JS_TEST)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert res.returncode == 0, f"JS tests failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
