"""Static ES module syntax checks for the web UI."""

from pathlib import Path
import shutil
import subprocess

import pytest

STATIC_DIR = Path(__file__).resolve().parent.parent / "localie" / "server" / "static"
JS_FILES = sorted(STATIC_DIR.rglob("*.js"))


def test_static_js_files_discovered():
    assert JS_FILES, f"No .js files found under {STATIC_DIR}"


@pytest.mark.parametrize(
    "js_file",
    JS_FILES,
    ids=[str(p.relative_to(STATIC_DIR)).replace("\\", "/") for p in JS_FILES],
)
def test_static_js_es_module_syntax(js_file: Path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    res = subprocess.run(
        [node, "--input-type=module", "--check"],
        input=js_file.read_bytes(),
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        pytest.fail(f"ES module syntax error in {js_file.relative_to(STATIC_DIR)}:\n{err}")
