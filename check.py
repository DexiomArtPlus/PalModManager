#!/usr/bin/env python3
"""
Sanity checks that run without a display.

The GUI can't be launched here, so these catch the class of mistake that
otherwise only shows up when you double-click the exe: a method or attribute
that got deleted while something still calls it.

    py -3 check.py
"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TARGET = HERE / "palmodmanager.py"


def run(label, cmd):
    print(f"\n--- {label} ---")
    r = subprocess.run(cmd, capture_output=True, text=True)
    out = (r.stdout + r.stderr).strip()
    # an unused optional import is fine; undefined names are not
    lines = [l for l in out.splitlines() if "imported but unused" not in l]
    print("\n".join(lines) if lines else "  clean")
    return 0 if not lines or r.returncode == 0 else 1


def main() -> int:
    bad = 0
    try:
        compile(TARGET.read_text(encoding="utf-8"), str(TARGET), "exec")
        print("--- syntax ---\n  clean")
    except SyntaxError as e:
        print(f"--- syntax ---\n  {e}")
        return 1
    try:
        import pyflakes  # noqa: F401
        bad |= run("undefined names (pyflakes)",
                   [sys.executable, "-m", "pyflakes", str(TARGET)])
    except ImportError:
        print("\n--- undefined names ---\n  skipped (pip install pyflakes)")
    bad |= run("self.<attr> resolves", [sys.executable, str(HERE / "selfcheck.py"), str(TARGET)])
    bad |= run("app./lib./grid_view. resolve", [sys.executable, str(HERE / "crosscheck.py"), str(TARGET)])
    print("\nOK" if not bad else "\nPROBLEMS FOUND")
    return bad


if __name__ == "__main__":
    sys.exit(main())
