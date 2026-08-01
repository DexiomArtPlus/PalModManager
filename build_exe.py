#!/usr/bin/env python3
"""
Builds PalModManager.exe and a packaged zip.

Run this on Windows (it produces a Windows executable - PyInstaller cannot
cross-compile). Double-click 'Build EXE.bat', or:

    py -3 build_exe.py

Output:
    dist\\PalModManager.exe                 <- the single-file executable
    dist\\share\\                           <- exe + assets + readme, ready to zip
    dist\\PalModManager-<version>.zip       <- the packaged release
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIST = HERE / "dist"
BUILD = HERE / "build"
SHARE = DIST / "share"

APP = "PalModManager"
ENTRY = HERE / "palmodmanager.py"
ICON = HERE / "assets" / "icon.ico"

# Bundled so the built exe has the extras without anything to install:
# Pillow -> smooth background scaling, tkinterdnd2 -> drag files onto the window.
NICE_TO_HAVE = ["Pillow", "tkinterdnd2"]


def sh(cmd: list[str], **kw) -> int:
    print("  >", " ".join(str(c) for c in cmd))
    return subprocess.call(cmd, **kw)


def have(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def version() -> str:
    for line in ENTRY.read_text(encoding="utf-8").splitlines():
        if line.startswith("APP_VERSION"):
            return line.split("=", 1)[1].strip().strip('"\'')
    return "1.0"


def main() -> int:
    print(f"\n=== Building {APP} ===\n")

    if not ENTRY.exists():
        print(f"ERROR: {ENTRY.name} not found next to this script.")
        return 1
    if sys.version_info < (3, 9):
        print(f"ERROR: Python 3.9+ required, you have {sys.version.split()[0]}")
        return 1
    if not sys.platform.startswith("win"):
        print("WARNING: not running on Windows - the result will not be a .exe.")

    # ---- dependencies -----------------------------------------------------
    print("[1/4] Checking build dependencies")
    if not have("PyInstaller"):
        print("  installing PyInstaller ...")
        if sh([sys.executable, "-m", "pip", "install", "--upgrade", "pyinstaller"]):
            print("ERROR: could not install PyInstaller.")
            return 1

    for pkg in NICE_TO_HAVE:
        mod = {"Pillow": "PIL"}.get(pkg, pkg)
        if not have(mod):
            print(f"  installing {pkg} (optional, improves the build) ...")
            sh([sys.executable, "-m", "pip", "install", pkg])

    # ---- clean ------------------------------------------------------------
    print("\n[2/4] Cleaning previous build")
    for d in (BUILD, DIST):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
            print(f"  removed {d.name}\\")

    # ---- build ------------------------------------------------------------
    print("\n[3/4] Running PyInstaller (this takes a minute)")
    sep = ";" if os.name == "nt" else ":"
    assets = HERE / "assets"
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onefile",
        "--windowed",                       # no console window behind the GUI
        "--name", APP,
        "--distpath", str(DIST),
        "--workpath", str(BUILD),
        "--specpath", str(BUILD),
    ]
    # NOTE: --add-data source paths are resolved relative to --specpath, not the
    # current directory, so this must be absolute.
    if assets.is_dir():
        cmd += ["--add-data", f"{assets}{sep}assets"]   # baked-in background + icons
    else:
        print("  (no assets folder - the exe will use a plain dark background)")
    if ICON.exists():
        cmd += ["--icon", str(ICON)]
    if have("tkinterdnd2"):
        cmd += ["--collect-all", "tkinterdnd2"]   # ships its tcl helper files
    if have("PIL"):
        cmd += ["--collect-submodules", "PIL"]
    # things PyInstaller sometimes misses / things we never need
    cmd += ["--hidden-import", "tkinter.simpledialog"]
    for junk in ("numpy", "pandas", "matplotlib", "pytest"):
        cmd += ["--exclude-module", junk]
    cmd += [str(ENTRY)]

    if sh(cmd):
        print("\nERROR: PyInstaller failed. Scroll up for the reason.")
        return 1

    exe = DIST / f"{APP}.exe"
    if not exe.exists():                       # non-Windows build
        exe = DIST / APP
    if not exe.exists():
        print("\nERROR: no executable was produced.")
        return 1

    # ---- package ----------------------------------------------------------
    print("\n[4/4] Packaging")
    SHARE.mkdir(parents=True, exist_ok=True)
    shutil.copy2(exe, SHARE / exe.name)

    # loose assets so the background can be swapped without a rebuild
    if (HERE / "assets").is_dir():
        shutil.copytree(HERE / "assets", SHARE / "assets", dirs_exist_ok=True)
    for doc in ("README.md",):
        if (HERE / doc).exists():
            shutil.copy2(HERE / doc, SHARE / doc)

    (SHARE / "READ ME FIRST.txt").write_text(
        "PalModManager - a mod manager for Palworld\n"
        "==========================================\n\n"
        "1. Put PalModManager.exe inside your Palworld folder, e.g.\n"
        "     ...\\steamapps\\common\\Palworld\\\n"
        "   (anywhere works - you can point it at the game with Browse...)\n\n"
        "2. Run it. Nothing to install: no Python, no dependencies.\n\n"
        "3. Drop mod archives (.zip .rar .7z) into the 'Archive' folder it\n"
        "   creates, press Scan Local, then Install.\n\n"
        "The 'assets' folder next to the exe is optional - delete it and the\n"
        "exe uses its own built-in copies. Swap assets\\background.png for any\n"
        "PNG to reskin the window.\n\n"
        "Windows SmartScreen may warn about an unknown publisher. That is\n"
        "because the exe is not code-signed (signing costs money); click\n"
        "'More info' -> 'Run anyway'. Full source is in README.md.\n",
        encoding="utf-8",
    )

    zip_path = DIST / f"{APP}-{version()}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(SHARE.rglob("*")):
            if p.is_file():
                z.write(p, Path(APP) / p.relative_to(SHARE))

    size = exe.stat().st_size / (1024 * 1024)
    zsize = zip_path.stat().st_size / (1024 * 1024)
    print(f"\n  {exe}   ({size:.1f} MB)")
    print(f"  {zip_path}   ({zsize:.1f} MB)")
    print("\nDone. The zip is self-contained - unzip and run, nothing to install.")
    print("\nNote: Windows caches program icons. If the exe still shows an old\n"
          "icon in list or small-icon view, run 'Refresh Icon Cache.bat'.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
