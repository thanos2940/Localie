"""Unit and contract tests for the shared dirty-state guard registry and SPA wiring."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC_DIR = Path(__file__).resolve().parent.parent / "localie" / "server" / "static"


def _require_node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


def test_static_js_modules_pass_syntax_check() -> None:
    node = _require_node()
    js_files = [STATIC_DIR / "app.js", *sorted((STATIC_DIR / "js").glob("*.js"))]
    assert js_files
    for path in js_files:
        proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        assert proc.returncode == 0, f"Syntax error in {path.name}: {proc.stderr}"


def test_core_dirty_guard_registry_and_beforeunload() -> None:
    node = _require_node()
    core_url = (STATIC_DIR / "js" / "core.js").as_uri()
    script = f"""
const listeners = new Map();
globalThis.Node = class Node {{}};
globalThis.HTMLElement = class HTMLElement extends globalThis.Node {{}};
globalThis.localStorage = {{ getItem: () => null, setItem: () => {{}} }};
globalThis.document = {{
  querySelector: () => null,
  activeElement: null,
  body: {{ append: () => {{}} }},
  createElement: () => ({{
    setAttribute: () => {{}},
    addEventListener: () => {{}},
    append: () => {{}},
    replaceChildren: () => {{}},
    showModal: () => {{}},
    close: () => {{}},
    remove: () => {{}},
    focus: () => {{}},
    querySelectorAll: () => [],
    style: {{}},
  }}),
  createTextNode: (t) => ({{ textContent: t }}),
  documentElement: {{ dataset: {{}} }},
}};
globalThis.window = {{
  addEventListener: (ev, fn) => {{
    if (!listeners.has(ev)) listeners.set(ev, []);
    listeners.get(ev).push(fn);
  }},
}};

const core = await import({json.dumps(core_url)});
const results = {{}};

results.beforeunloadListeners = (listeners.get('beforeunload') || []).length;
results.initialDirty = core.hasUnsavedChanges();

// Clean beforeunload does not preventDefault
let prevented = false;
let returnVal = undefined;
for (const fn of listeners.get('beforeunload') || []) {{
  fn({{ preventDefault: () => {{ prevented = true; }}, set returnValue(v) {{ returnVal = v; }} }});
}}
results.cleanPrevented = prevented;

// Register dirty guard
let dirty = false;
let saving = false;
const unregister = core.registerDirtyGuard({{
  isDirty: () => dirty,
  isSaving: () => saving,
}});
results.registeredClean = core.hasUnsavedChanges();
results.cleanConfirmImmediate = await core.confirmDiscardChanges();

dirty = true;
results.dirtyActive = core.hasUnsavedChanges();

prevented = false;
returnVal = undefined;
for (const fn of listeners.get('beforeunload') || []) {{
  fn({{ preventDefault: () => {{ prevented = true; }}, set returnValue(v) {{ returnVal = v; }} }});
}}
results.dirtyPrevented = prevented;
results.dirtyReturnVal = returnVal;

// isSaving also activates guard
dirty = false;
saving = true;
results.savingActive = core.hasUnsavedChanges();

// Stale unregister does not clear a newer guard
const unregister2 = core.registerDirtyGuard(() => true);
unregister();
results.newerGuardPreserved = core.hasUnsavedChanges();

// clearDirtyGuard clears active guard
core.clearDirtyGuard();
results.clearedGuard = core.hasUnsavedChanges();
unregister2();

console.log(JSON.stringify(results));
"""
    proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, f"Node test failed: {proc.stderr}"
    data = json.loads(proc.stdout.strip())
    assert data["beforeunloadListeners"] == 1
    assert data["initialDirty"] is False
    assert data["cleanPrevented"] is False
    assert data["registeredClean"] is False
    assert data["cleanConfirmImmediate"] is True
    assert data["dirtyActive"] is True
    assert data["dirtyPrevented"] is True
    assert data["dirtyReturnVal"] == ""
    assert data["savingActive"] is True
    assert data["newerGuardPreserved"] is True
    assert data["clearedGuard"] is False
