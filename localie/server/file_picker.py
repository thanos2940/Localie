"""Static native file/folder picker helper invoked via ``python -m localie.server.file_picker``.

Reads validated JSON parameters from ``stdin`` and prints ``{"path": "<chosen>"}`` to
``stdout``. Uses only Python standard library modules so the web server never builds
or executes inline ``python -c`` strings.
"""
from __future__ import annotations

import json
import sys

DEFAULT_TITLE_FILE = "Choose a file"
DEFAULT_TITLE_FOLDER = "Choose a folder"
DEFAULT_TYPES: list[list[str]] = [
    [
        "Localization files",
        "*.pak *.loca *.xml *.csv *.tsv *.txt *.json *.yml *.po *.mo *.ini *.int "
        "*.lang *.properties *.locres *.loc *.strings *.dlstrings *.ilstrings *.rpy *.resx *.xlf",
    ],
    ["All files", "*.*"],
]


def validate_request(payload: object) -> dict:
    """Validate and normalize picker parameters from JSON."""
    if not isinstance(payload, dict):
        raise ValueError("Picker request must be a JSON object.")
    folder = bool(payload.get("folder", False))
    raw_title = payload.get("title")
    if raw_title is None:
        title = DEFAULT_TITLE_FOLDER if folder else DEFAULT_TITLE_FILE
    else:
        if not isinstance(raw_title, str):
            raise ValueError("Picker title must be a string.")
        title = raw_title.strip()[:200] or (DEFAULT_TITLE_FOLDER if folder else DEFAULT_TITLE_FILE)

    raw_types = payload.get("types")
    if raw_types is None:
        filetypes: list[tuple[str, str]] = [(label, pat) for label, pat in DEFAULT_TYPES]
    else:
        if not isinstance(raw_types, list):
            raise ValueError("Picker types must be a list of [label, pattern] pairs.")
        filetypes = []
        for entry in raw_types:
            if (
                not isinstance(entry, (list, tuple))
                or len(entry) != 2
                or not isinstance(entry[0], str)
                or not isinstance(entry[1], str)
                or not entry[0].strip()
                or not entry[1].strip()
            ):
                raise ValueError("Each picker file type must be a [label, pattern] pair of non-empty strings.")
            filetypes.append((entry[0].strip()[:120], entry[1].strip()[:500]))
    return {"folder": folder, "title": title, "filetypes": filetypes}


def main(argv: list[str] | None = None) -> int:
    del argv
    raw = sys.stdin.read()
    try:
        parsed = json.loads(raw) if raw.strip() else {}
        params = validate_request(parsed)
    except (json.JSONDecodeError, ValueError) as exc:
        sys.stderr.write(f"Invalid file picker parameters: {exc}\n")
        return 2

    try:
        import tkinter as tk
        import tkinter.filedialog as filedialog
    except Exception as exc:
        sys.stderr.write(f"Native file picker is unavailable (tkinter could not be imported): {exc}\n")
        return 3

    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", 1)
        except Exception:
            pass
        if params["folder"]:
            chosen = filedialog.askdirectory(title=params["title"]) or ""
        else:
            chosen = filedialog.askopenfilename(title=params["title"], filetypes=params["filetypes"]) or ""
    except Exception as exc:
        sys.stderr.write(f"Native file picker failed: {exc}\n")
        return 4
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass

    sys.stdout.write(json.dumps({"path": chosen}, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
