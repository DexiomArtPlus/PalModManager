#!/usr/bin/env python3
"""
PalModManager - a small, purpose-built mod manager for Palworld.

Drop .zip / .rar / .7z archives (or loose .pak files / folders) into Archive\,
hit Install, and the manager works out where each file belongs inside the game
folder, then deploys it with hardlinks so nothing is duplicated on disk.

Design notes
------------
* Staging library  : every mod is extracted to  <app>/staging/<ModName>/
* Deployment       : game-folder files are HARDLINKS back to staging.
                     Same file on disk, two names. Instant install/uninstall,
                     zero extra space. Falls back to copy if hardlink fails.
* Manifest         : <app>/data/mods.json records every file a mod placed, so
                     uninstall removes exactly what was added and nothing else.
* Ownership        : the manager refuses to overwrite a file it does not own,
                     so it can never clobber vanilla game files.

Requires Python 3.9+. Tkinter ships with the standard python.org installer.
Optional: `pip install rarfile py7zr tkinterdnd2` for .rar/.7z and drag-drop.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import base64
import ctypes
import socket
import webbrowser
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

APP_NAME = "PalModManager"
APP_TAGLINE = "Modding Community Edition"
APP_VERSION = "2.0"

FROZEN = getattr(sys, "frozen", False)


def _app_dir() -> Path:
    """Where the program lives: the .exe's folder when frozen, else the .py's."""
    if FROZEN:
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _bundle_dir() -> Path:
    """Read-only files baked into a PyInstaller one-file build."""
    return Path(getattr(sys, "_MEIPASS", _app_dir()))


def migrate_inbox() -> None:
    """Older versions called this folder 'inbox'. Move it across, once."""
    old = WORK_DIR / "inbox"
    if not old.is_dir():
        return
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    for item in list(old.iterdir()):
        target = ARCHIVE_DIR / item.name
        if not target.exists():
            try:
                shutil.move(str(item), str(target))
            except OSError:
                pass
    try:
        if not any(old.iterdir()):
            old.rmdir()
    except OSError:
        pass


def _work_dir() -> Path:
    """
    Where Archive/staging/data go. Normally next to the program - but if the
    bare .exe was dropped straight into the Palworld folder, tuck the working
    folders into a _PalModManager subfolder instead of littering the game dir.
    """
    base = _app_dir()
    if (base / "Palworld.exe").exists() or (base / "Pal" / "Content" / "Paks").is_dir():
        return base / "_PalModManager"
    return base


def asset_path(name: str) -> Path | None:
    """Prefer a loose asset the user can swap, fall back to the bundled copy."""
    for base in (_work_dir() / "assets", _app_dir() / "assets", _bundle_dir() / "assets"):
        p = base / name
        if p.exists():
            return p
    return None


APP_DIR = _app_dir()
WORK_DIR = _work_dir()
ARCHIVE_DIR = WORK_DIR / "Archive"   # downloaded / dropped mod archives live here
STAGING_DIR = WORK_DIR / "staging"
DATA_DIR = WORK_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
MANIFEST_PATH = DATA_DIR / "mods.json"

ARCHIVE_EXTS = {".zip", ".rar", ".7z"}

# Directories that must never be pruned even if they end up empty.
PROTECTED_DIRS = {
    "Pal/Content/Paks",
    "Pal/Binaries/Win64",
    "Pal/Binaries/WinGDK",
    "Pal",
    "Engine",
    "",
}

# --------------------------------------------------------------------------- #
# Steam vs Game Pass
# --------------------------------------------------------------------------- #
#
# The Xbox / Game Pass build is the same game with a different binaries folder:
#   Steam      ...\Palworld\Pal\Binaries\Win64\Palworld-Win64-Shipping.exe
#   Game Pass  ...\XboxGames\Palworld\Content\Pal\Binaries\WinGDK\Palworld-WinGDK-Shipping.exe
# Pak folders (~mods, LogicMods) are identical on both.
#
# Install plans always store the Steam-style path. Only when we touch the disk
# do we swap in the real folder name, so a library stays portable between the
# two and nothing in the routing code has to care.

STEAM_BIN, GAMEPASS_BIN = "Win64", "WinGDK"
_BIN_CACHE: dict[str, str] = {}
_CANON_BIN_RE = re.compile(r"^Pal/Binaries/Win64(?=/|$)", re.I)


def binaries_dir_name(game_root: Path | None) -> str:
    """'Win64' for Steam, 'WinGDK' for the Game Pass / Microsoft Store build."""
    if not game_root:
        return STEAM_BIN
    key = str(game_root)
    hit = _BIN_CACHE.get(key)
    if hit:
        return hit
    base = game_root / "Pal" / "Binaries"
    name = STEAM_BIN
    if (base / GAMEPASS_BIN).is_dir() and not (base / STEAM_BIN).is_dir():
        name = GAMEPASS_BIN
    _BIN_CACHE[key] = name
    return name


def is_gamepass(game_root: Path | None) -> bool:
    return binaries_dir_name(game_root) == GAMEPASS_BIN


def to_disk(game_root: Path, rel: str) -> Path:
    """Canonical (Steam-style) game-relative path -> real path on this install."""
    b = binaries_dir_name(game_root)
    if b != STEAM_BIN:
        rel = _CANON_BIN_RE.sub(f"Pal/Binaries/{b}", rel)
    return game_root / rel


def to_canon(game_root: Path, rel: str) -> str:
    """Real game-relative path -> the canonical form we store in plans."""
    b = binaries_dir_name(game_root)
    if b != STEAM_BIN:
        rel = re.sub(rf"^Pal/Binaries/{b}(?=/|$)", "Pal/Binaries/Win64", rel,
                     flags=re.I)
    return rel


def find_gamepass_install() -> Path | None:
    """Xbox app games live in <drive>:\\XboxGames\\<Game>\\Content."""
    if not sys.platform.startswith("win"):
        return None
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        root = Path(f"{letter}:/XboxGames/Palworld/Content")
        try:
            if (root / "Pal" / "Content" / "Paks").is_dir():
                return root
        except OSError:
            continue
    return None

# (path-segment tuple, destination relative to game root). Longest match wins.
_ANCHORS = [
    (("pal", "binaries", "win64", "ue4ss", "mods"), "Pal/Binaries/Win64/ue4ss/Mods"),
    (("pal", "binaries", "win64", "ue4ss"), "Pal/Binaries/Win64/ue4ss"),
    (("pal", "binaries", "win64", "mods"), "Pal/Binaries/Win64/Mods"),
    (("pal", "binaries", "win64"), "Pal/Binaries/Win64"),
    (("binaries", "win64", "ue4ss", "mods"), "Pal/Binaries/Win64/ue4ss/Mods"),
    (("binaries", "win64", "ue4ss"), "Pal/Binaries/Win64/ue4ss"),
    (("binaries", "win64"), "Pal/Binaries/Win64"),
    (("ue4ss", "mods"), "Pal/Binaries/Win64/ue4ss/Mods"),
    (("pal", "content", "paks", "logicmods"), "Pal/Content/Paks/LogicMods"),
    (("pal", "content", "paks", "~mods"), "Pal/Content/Paks/~mods"),
    (("pal", "content", "paks"), "Pal/Content/Paks"),
    (("content", "paks", "logicmods"), "Pal/Content/Paks/LogicMods"),
    (("content", "paks", "~mods"), "Pal/Content/Paks/~mods"),
    (("content", "paks"), "Pal/Content/Paks"),
    (("logicmods",), "Pal/Content/Paks/LogicMods"),
    (("~mods",), "Pal/Content/Paks/~mods"),
    (("animjson",), "Pal/Content/Paks/~mods/AnimJSON"),
    (("animconfig",), "Pal/Content/Paks/~mods/AnimConfig"),
    (("modeljson",), "Pal/Content/Paks/~mods/ModelJSON"),
    (("swapjson",), "Pal/Content/Paks/~mods/SwapJSON"),
    (("saveconfig",), "Pal/Content/Paks/~mods/SaveConfig"),
]
_ANCHORS.sort(key=lambda a: len(a[0]), reverse=True)

# UE4SS core loader filenames - if one of these is present the archive is UE4SS itself.
UE4SS_LOADER_NAMES = {"dwmapi.dll", "xinput1_3.dll", "ue4ss.dll"}

DOC_PATTERNS = re.compile(
    r"(readme|read[\s_-]?me|changelog|change[\s_-]?log|licen[cs]e|credits?|"
    r"patreon|screenshot|preview|thumbnail|installation|how[\s_-]?to)",
    re.I,
)
DOC_EXTS = {".md", ".pdf", ".html", ".htm", ".url", ".png", ".jpg", ".jpeg",
            ".gif", ".webp", ".bmp", ".psd", ".docx", ".rtf"}
JUNK_PARTS = {"__macosx", ".ds_store", "thumbs.db", "desktop.ini"}

PAK_SIBLING_EXTS = {".utoc", ".ucas", ".sig", ".pak"}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024.0
    return f"{n} B"


# One "noise token" at the end of a downloaded filename. Applied repeatedly.
_TRAIL_TOKEN = re.compile(
    r"[\s._-]*(?:"
    r"\d{4}-\d{2}-\d{2}[T_][\w.\-]*Z?"                  # 2026-07-29T17-41Z
    r"|\d{2,}(?:-\d+)+"                                 # Nexus 1234-1-2-0-16999
    r"|[vV]?\d+(?:[._]\d+)+"                            # 1.2.0  v2.1
    r"|\d{2,}"                                          # 3603
    r"|(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])"      # mixed letters+digits,
    r"[A-Za-z0-9]{8,}"                                  # e.g. kg3J2RxtF
    r"|\([^)]*\)|\[[^\]]*\]"                            # (1.2)  [FINAL]
    r")\s*$"
)


def slugify_mod_name(raw: str) -> str:
    """
    'CoolMod-1234-1-2-0-1699999999.zip'                      -> 'CoolMod'
    'Ultra Graphics 1.2.0 3603 1.2.0 2026-07-29T17-41Z kg3J.zip' -> 'Ultra Graphics'
    Words are never stripped: 'Altermatic Blueprint' stays intact.
    """
    name = Path(raw).stem
    for _ in range(10):
        stripped = _TRAIL_TOKEN.sub("", name).strip(" ._-")
        if stripped == name or len(stripped) < 2:
            break
        name = stripped
    return name.strip(" ._-") or Path(raw).stem


def source_fingerprint(source: Path) -> list | None:
    """
    Cheap identity for something you dropped in: filename + size. Enough to
    recognise the same archive on a later Scan Archive without hashing 500 MB.
    """
    try:
        if source.is_dir():
            total = count = 0
            for p in source.rglob("*"):
                if p.is_file():
                    total += p.stat().st_size
                    count += 1
            return [source.name.lower(), total, count]
        return [source.name.lower(), source.stat().st_size, 0]
    except OSError:
        return None


def safe_dir_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "mod"


def is_doc_or_junk(rel: PurePosixPath) -> bool:
    parts_lower = [p.lower() for p in rel.parts]
    if any(p in JUNK_PARTS for p in parts_lower):
        return True
    name = rel.name
    ext = rel.suffix.lower()
    if ext in DOC_EXTS:
        return True
    if ext in {".txt", ""} and DOC_PATTERNS.search(name):
        return True
    return False


def prune_empty_dirs(start: Path, game_root: Path, log=None) -> None:
    """Walk upward from `start`, deleting empty dirs until a protected one."""
    cur = start
    while True:
        try:
            rel = cur.relative_to(game_root).as_posix()
        except ValueError:
            return
        if rel in PROTECTED_DIRS or rel == ".":
            return
        if not cur.is_dir():
            cur = cur.parent
            continue
        try:
            if any(cur.iterdir()):
                return
            cur.rmdir()
            if log:
                log(f"    pruned empty dir  {rel}")
        except OSError:
            return
        cur = cur.parent


# --------------------------------------------------------------------------- #
# archive extraction
# --------------------------------------------------------------------------- #
#
# .zip is handled by Python itself. For .rar and .7z we look for any unpacker
# already on the machine, in order of preference, and cache what we find:
#
#   7-Zip / NanaZip   7z.exe        handles .rar and .7z
#   WinRAR            UnRAR.exe     handles .rar
#   bsdtar            tar.exe       ships with Windows 10 1803+ (libarchive)
#   rarfile / py7zr   Python module
#
# Nothing needs installing if the user already has 7-Zip, WinRAR, or a recent
# Windows - which covers almost everyone.

_BACKEND_CACHE: dict | None = None


def _reg_values() -> list[str]:
    """Paths advertised by 7-Zip / WinRAR / NanaZip in the Windows registry."""
    if not sys.platform.startswith("win"):
        return []
    try:
        import winreg
    except ImportError:
        return []
    out: list[str] = []
    probes = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\7-Zip", "Path", "7z.exe"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\7-Zip", "Path", "7z.exe"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\7-Zip", "Path", "7z.exe"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\NanaZip", "Path", "NanaZipC.exe"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\WinRAR", "exe64", None),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WinRAR", "exe64", None),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\WinRAR", "exe32", None),
    ]
    for hive, key, value, child in probes:
        try:
            with winreg.OpenKey(hive, key) as k:
                raw, _ = winreg.QueryValueEx(k, value)
        except OSError:
            continue
        p = Path(str(raw))
        out.append(str(p / child) if child else str(p))
    return out


def _first_existing(paths) -> str | None:
    for p in paths:
        if p and Path(p).exists():
            return str(p)
    return None


def detect_backends(force: bool = False) -> dict:
    """Work out, once, which unpackers this machine has."""
    global _BACKEND_CACHE
    if _BACKEND_CACHE is not None and not force:
        return _BACKEND_CACHE

    reg = _reg_values()
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")

    seven = _first_existing([
        *[r for r in reg if r.lower().endswith(("7z.exe", "nanazipc.exe"))],
        fr"{pf}\7-Zip\7z.exe",
        fr"{pf86}\7-Zip\7z.exe",
        fr"{pf}\NanaZip\NanaZipC.exe",
        fr"{local}\Programs\7-Zip\7z.exe",
        fr"{pf}\PeaZip\res\bin\7z\7z.exe",
        shutil.which("7z"), shutil.which("7za"), shutil.which("7zz"),
    ])

    # WinRAR: prefer the silent console UnRAR.exe sitting beside WinRAR.exe
    unrar_candidates: list[str] = []
    for r in reg:
        if r.lower().endswith("winrar.exe"):
            unrar_candidates += [str(Path(r).with_name("UnRAR.exe")), r]
    unrar_candidates += [
        fr"{pf}\WinRAR\UnRAR.exe", fr"{pf86}\WinRAR\UnRAR.exe",
        fr"{pf}\WinRAR\WinRAR.exe", fr"{pf86}\WinRAR\WinRAR.exe",
        shutil.which("unrar"), shutil.which("UnRAR"), shutil.which("rar"),
    ]
    unrar = _first_existing(unrar_candidates)

    bsdtar = _first_existing([
        os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "tar.exe"),
        shutil.which("bsdtar"),
        shutil.which("tar") if not sys.platform.startswith("win") else None,
    ])

    def _has(mod: str) -> bool:
        try:
            __import__(mod)
            return True
        except Exception:
            return False

    _BACKEND_CACHE = {
        "7z": seven,
        "unrar": unrar,
        "bsdtar": bsdtar,
        "rarfile": _has("rarfile"),
        "py7zr": _has("py7zr"),
    }
    return _BACKEND_CACHE


def find_seven_zip() -> str | None:
    return detect_backends().get("7z")


def support_summary() -> str:
    """One-line human summary for the log."""
    b = detect_backends()
    def _name(p): return Path(p).name if p else None
    rar = (_name(b["7z"]) or _name(b["unrar"])
           or (_name(b["bsdtar"]) and f"{_name(b['bsdtar'])} (libarchive)")
           or ("rarfile" if b["rarfile"] else None))
    sevenz = _name(b["7z"]) or ("py7zr" if b["py7zr"] else None) or _name(b["bsdtar"])
    return (f".zip built-in  |  .rar {rar or 'NOT AVAILABLE'}"
            f"  |  .7z {sevenz or 'NOT AVAILABLE'}")


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    kw = {}
    if sys.platform.startswith("win"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        kw["startupinfo"] = si                       # keep console windows hidden
        kw["creationflags"] = 0x08000000              # CREATE_NO_WINDOW
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", **kw)


def _try_tool(kind: str, archive: Path, dest: Path) -> str | None:
    """Run one external unpacker. Returns its name on success, None if absent."""
    b = detect_backends()
    exe = b.get(kind)
    if not exe:
        return None
    name = Path(exe).name

    if kind == "7z":
        cmd = [exe, "x", str(archive), f"-o{dest}", "-y", "-bso0", "-bse1"]
    elif kind == "unrar":
        if name.lower() == "winrar.exe":
            cmd = [exe, "x", "-y", "-ibck", str(archive), f"{dest}{os.sep}"]
        else:
            cmd = [exe, "x", "-y", "-o+", str(archive), f"{dest}{os.sep}"]
    elif kind == "bsdtar":
        cmd = [exe, "-xf", str(archive), "-C", str(dest)]
    else:
        return None

    res = _run(cmd)
    # UnRAR uses exit code 1 for "warnings" (e.g. skipped file attrs) - still ok
    ok = res.returncode == 0 or (kind == "unrar" and res.returncode == 1)
    if not ok:
        msg = (res.stderr or res.stdout or "").strip()[:300]
        raise RuntimeError(f"{name} failed (exit {res.returncode}): {msg}")
    if not any(dest.iterdir()):
        raise RuntimeError(f"{name} produced no files from {archive.name}")
    return name


def _no_backend_error(ext: str) -> RuntimeError:
    return RuntimeError(
        f"No unpacker on this PC can open {ext} files.\n\n"
        "Install any ONE of these, then press Scan Archive again:\n"
        "  * 7-Zip      https://www.7-zip.org        (free, handles .rar and .7z)\n"
        "  * WinRAR     https://www.win-rar.com      (handles .rar)\n"
        "  * or run:    pip install rarfile py7zr\n\n"
        "Tip: you can also just extract the archive yourself and drop the\n"
        "resulting folder into Archive\\ - folders are supported."
    )


def extract_archive(archive: Path, dest: Path, log=None) -> None:
    """Extract `archive` into `dest`, guarding against path traversal."""
    ext = archive.suffix.lower()
    dest.mkdir(parents=True, exist_ok=True)
    say = log or (lambda _m: None)

    if ext == ".zip":
        with zipfile.ZipFile(archive) as zf:
            root = dest.resolve()
            for member in zf.infolist():
                target = (dest / member.filename).resolve()
                if not str(target).startswith(str(root)):
                    raise RuntimeError(f"Unsafe path in archive: {member.filename}")
            zf.extractall(dest)
        return

    if ext not in (".rar", ".7z"):
        raise RuntimeError(f"Unsupported archive type: {ext}")

    order = ["7z", "unrar", "bsdtar"] if ext == ".rar" else ["7z", "bsdtar"]
    errors: list[str] = []

    for kind in order:
        try:
            used = _try_tool(kind, archive, dest)
        except RuntimeError as e:
            errors.append(str(e))
            for leftover in list(dest.iterdir()):     # clear a partial attempt
                if leftover.is_dir():
                    shutil.rmtree(leftover, ignore_errors=True)
                else:
                    leftover.unlink(missing_ok=True)
            continue
        if used:
            say(f"    unpacked with {used}")
            return

    # Python-module fallbacks
    if ext == ".rar" and detect_backends()["rarfile"]:
        try:
            import rarfile  # type: ignore
            rarfile.RarFile(str(archive)).extractall(str(dest))
            say("    unpacked with rarfile")
            return
        except Exception as e:
            errors.append(f"rarfile: {e}")

    if ext == ".7z" and detect_backends()["py7zr"]:
        try:
            import py7zr  # type: ignore
            with py7zr.SevenZipFile(str(archive), "r") as z:
                z.extractall(path=str(dest))
            say("    unpacked with py7zr")
            return
        except Exception as e:
            errors.append(f"py7zr: {e}")

    if errors:
        raise RuntimeError(
            f"Could not extract {archive.name}.\n\n" + "\n".join(errors[:3])
            + "\n\n" + str(_no_backend_error(ext))
        )
    raise _no_backend_error(ext)


# --------------------------------------------------------------------------- #
# routing / planning
# --------------------------------------------------------------------------- #

def match_anchor(rel: PurePosixPath) -> tuple[str, str] | None:
    """If the path contains a recognisable game subpath, replay it."""
    parts = [p.lower() for p in rel.parts[:-1]]  # directories only
    best = None  # (specificity, -index, dest_dir)
    for i in range(len(parts)):
        for anchor, dest in _ANCHORS:
            n = len(anchor)
            if tuple(parts[i:i + n]) == anchor:
                remainder = rel.parts[i + n:-1]
                full_dest = "/".join([dest, *remainder]) if remainder else dest
                key = (n, -i)
                if best is None or key > best[0]:
                    best = (key, full_dest)
    if best:
        return best[1], "matched game path inside archive"
    return None


def classify_pak(path: Path) -> tuple[str, str]:
    """Decide whether a .pak is a blueprint LogicMod or a content mod."""
    try:
        size = path.stat().st_size
    except OSError:
        size = 0

    # Blueprint mods are small; multi-hundred-MB paks are always content.
    if size > 30 * 1024 * 1024:
        return "Pal/Content/Paks/~mods", f"content pak ({human_size(size)})"

    needles = (b"/Game/Mods/", b"LogicMods", b"ModActor", b"BPModLoader")
    try:
        with open(path, "rb") as f:
            head = f.read(4 * 1024 * 1024)
            tail = b""
            if size > 4 * 1024 * 1024:
                f.seek(max(0, size - 8 * 1024 * 1024))
                tail = f.read()
        blob = head + tail
        for n in needles:
            if n in blob:
                return "Pal/Content/Paks/LogicMods", "blueprint mod markers found in pak"
    except OSError:
        pass

    if path.stem.lower().endswith("_p"):
        return "Pal/Content/Paks/~mods", "content pak (_P suffix)"
    return "Pal/Content/Paks/~mods", "content pak (default)"


def detect_ue4ss_mod_dirs(root: Path) -> dict[Path, str]:
    """
    Find directories that look like a UE4SS Lua/C++ mod:
        <ModName>/Scripts/main.lua   or   <ModName>/dlls/main.dll
    Returns {absolute_dir: mod_folder_name}.
    """
    found: dict[Path, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        lower_dirs = {x.lower() for x in dirnames}
        lower_files = {x.lower() for x in filenames}
        is_mod = False
        if "scripts" in lower_dirs:
            scripts = next(d / x for x in dirnames if x.lower() == "scripts")
            if (scripts / "main.lua").exists() or any(
                p.suffix.lower() == ".lua" for p in scripts.glob("*")
            ):
                is_mod = True
        if "dlls" in lower_dirs:
            dlls = next(d / x for x in dirnames if x.lower() == "dlls")
            if any(p.suffix.lower() == ".dll" for p in dlls.glob("*")):
                is_mod = True
        if "enabled.txt" in lower_files and ("scripts" in lower_dirs or "dlls" in lower_dirs):
            is_mod = True
        if is_mod and d != root:
            found[d] = d.name
        elif is_mod and d == root:
            found[d] = ""  # caller substitutes the mod name
    return found


def detect_ue4ss_core(root: Path) -> Path | None:
    """Return the directory that should map onto Pal/Binaries/Win64, if any."""
    for dirpath, dirnames, filenames in os.walk(root):
        lower = {f.lower() for f in filenames}
        if lower & UE4SS_LOADER_NAMES:
            d = Path(dirpath)
            # UE4SS.dll normally sits in .../ue4ss/, loader dll one level above
            if "ue4ss.dll" in lower and d.name.lower() == "ue4ss":
                return d.parent
            return d
    return None


def build_plan(staged_root: Path, mod_name: str) -> list[dict]:
    """
    Walk the staged mod tree and decide a destination for every file.
    Returns a list of {src, dst, reason, skip} with src/dst as posix strings
    relative to the staging dir and the game root respectively.
    """
    plan: list[dict] = []

    ue4ss_core = detect_ue4ss_core(staged_root)
    ue4ss_mods = detect_ue4ss_mod_dirs(staged_root)
    # longest paths first so nested matches win
    ue4ss_mod_items = sorted(ue4ss_mods.items(), key=lambda kv: len(kv[0].parts), reverse=True)

    pak_decisions: dict[str, str] = {}  # stem -> dest, keeps .utoc/.ucas with their .pak

    for dirpath, dirnames, filenames in os.walk(staged_root):
        dirnames[:] = [d for d in dirnames if d.lower() not in JUNK_PARTS]
        d = Path(dirpath)
        for fname in sorted(filenames):
            src_abs = d / fname
            rel = PurePosixPath(src_abs.relative_to(staged_root).as_posix())

            entry = {"src": str(rel), "dst": "", "reason": "", "skip": False}

            # 1. junk / documentation
            if is_doc_or_junk(rel):
                entry.update(skip=True, reason="documentation or junk - not deployed")
                plan.append(entry)
                continue

            # 2. explicit game path inside the archive
            anchored = match_anchor(rel)
            if anchored:
                dest_dir, reason = anchored
                entry.update(dst=f"{dest_dir}/{fname}", reason=reason)
                plan.append(entry)
                continue

            # 3. UE4SS core loader
            if ue4ss_core is not None and _is_under(src_abs, ue4ss_core):
                sub = src_abs.relative_to(ue4ss_core).as_posix()
                entry.update(dst=f"Pal/Binaries/Win64/{sub}",
                             reason="UE4SS core loader")
                plan.append(entry)
                continue

            # 4. UE4SS Lua / C++ mod folder
            routed = False
            for mod_dir, folder_name in ue4ss_mod_items:
                if _is_under(src_abs, mod_dir):
                    name = folder_name or safe_dir_name(mod_name)
                    sub = src_abs.relative_to(mod_dir).as_posix()
                    entry.update(dst=f"Pal/Binaries/Win64/ue4ss/Mods/{name}/{sub}",
                                 reason="UE4SS mod folder structure")
                    plan.append(entry)
                    routed = True
                    break
            if routed:
                continue

            ext = src_abs.suffix.lower()

            # 5. pak family
            if ext in PAK_SIBLING_EXTS:
                stem = src_abs.stem.lower()
                if ext == ".pak":
                    dest_dir, reason = classify_pak(src_abs)
                    pak_decisions[stem] = dest_dir
                else:
                    dest_dir = pak_decisions.get(stem, "Pal/Content/Paks/~mods")
                    reason = "follows its .pak"
                entry.update(dst=f"{dest_dir}/{fname}", reason=reason)
                plan.append(entry)
                continue

            # 6. loose lua / dll with no folder structure
            if ext == ".lua":
                entry.update(
                    dst=f"Pal/Binaries/Win64/ue4ss/Mods/{safe_dir_name(mod_name)}/Scripts/{fname}",
                    reason="loose Lua script - assumed UE4SS mod",
                )
                plan.append(entry)
                continue
            if ext == ".dll":
                entry.update(
                    dst=f"Pal/Binaries/Win64/ue4ss/Mods/{safe_dir_name(mod_name)}/dlls/{fname}",
                    reason="loose DLL - assumed UE4SS C++ mod  (REVIEW)",
                )
                plan.append(entry)
                continue

            # 7. config json
            if ext == ".json":
                entry.update(dst=f"Pal/Content/Paks/~mods/{fname}",
                             reason="config JSON - best guess  (REVIEW)")
                plan.append(entry)
                continue

            # 8. anything else
            entry.update(skip=True, reason=f"unrecognised file type '{ext}'  (REVIEW)")
            plan.append(entry)

    return plan


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False



def _collapse_wrapper(staged: Path) -> None:
    """Strip a single redundant top folder, e.g. Mod.zip -> Mod/ -> Scripts/."""
    entries = list(staged.iterdir())
    while len(entries) == 1 and entries[0].is_dir():
        inner = entries[0]
        if inner.name.lower() in {"scripts", "dlls", "ue4ss", "pal", "content",
                                  "binaries", "logicmods", "~mods"}:
            break
        for item in list(inner.iterdir()):
            shutil.move(str(item), str(staged / item.name))
        inner.rmdir()
        entries = list(staged.iterdir())


# --------------------------------------------------------------------------- #
# finding mods that are already installed by hand
# --------------------------------------------------------------------------- #

SCAN_DIRS = [
    "Pal/Content/Paks/~mods",
    "Pal/Content/Paks/LogicMods",
    "Pal/Binaries/Win64/ue4ss",
    "Pal/Binaries/Win64/Mods",
]
SCAN_LOOSE_DIR = "Pal/Content/Paks"
SCAN_LOADERS = ["Pal/Binaries/Win64/dwmapi.dll", "Pal/Binaries/Win64/xinput1_3.dll"]

# Files a mod writes while you play. Adopting these would mean 'uninstall mod'
# also deletes your settings and per-character saves, so they stay put.
RUNTIME_FILE = re.compile(
    r"(persist|charsave|systemconfig|saveconfig/|/settings/|settings\.json$"
    r"|\.log$|\.bak$|_loadlist\.json$|_manifestlist\.json$"
    r"|/_[^/]*\.json$)",           # ~mods/_Altermatic_Persist_.json convention
    re.I)

# Subfolders of ~mods that hold framework config, not a mod of their own.
CONFIG_SUBDIRS = {"animjson", "animconfig", "modeljson", "swapjson", "saveconfig"}

# Mods that ship inside UE4SS itself. They install, update and uninstall with
# UE4SS, so the detector folds them into the single "UE4SS" entry rather than
# listing ten things you never chose to install.
UE4SS_BUILTIN_MODS = {
    "bpml_genericfunctions", "bpmodloadermod", "cheatmanagerenablermod",
    "consolecommandsmod", "consoleenablermod", "keybinds", "linetracemod",
    "splitscreenmod", "jsbluaprofilermod", "shared", "uehelpers",
}


# Base-game files that are never mods. Used as a floor when Steam's manifests
# aren't there to tell us - a Game Pass install has no Manifest_*.txt at all,
# and without this the scanner would offer to "import" the whole base game.
VANILLA_PAK_NAMES = re.compile(
    r"^(pal-\w+|global|pakchunk\d*.*|pal-windows(noeditor)?)\.(pak|utoc|ucas|sig)$", re.I)


def looks_like_base_game(rel: str) -> bool:
    name = PurePosixPath(rel).name
    if VANILLA_PAK_NAMES.match(name):
        return True
    # a multi-GB file sitting loose in Paks\ is the game, not somebody's mod
    return False


def load_vanilla_manifest(game_root: Path) -> set[str]:
    """Steam's own file lists - the most reliable 'what is vanilla' answer."""
    out: set[str] = set()
    for name in ("Manifest_UFSFiles_Win64.txt", "Manifest_NonUFSFiles_Win64.txt",
                 "Manifest_DebugFiles_Win64.txt"):
        p = game_root / name
        if not p.exists():
            continue
        try:
            with open(p, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    rel = line.split("\t", 1)[0].strip().replace("\\", "/")
                    if rel:
                        out.add(rel.lower())
        except OSError:
            pass
    return out


def scan_unmanaged(game_root: Path, lib: "Library") -> tuple[list[str], list[str]]:
    """Return (mod files, runtime files) that exist in the game but aren't ours."""
    managed = {f.lower() for m in lib.mods for f in m.get("deployed", [])}
    vanilla = load_vanilla_manifest(game_root)
    mods: list[str] = []
    runtime: list[str] = []

    def consider(p: Path) -> None:
        try:
            rel = to_canon(game_root, p.relative_to(game_root).as_posix())
        except ValueError:
            return
        if _is_under(p, WORK_DIR):          # our own Archive/staging/data
            return
        low = rel.lower()
        if low in managed or low in vanilla:
            return
        if low.split("/")[0] in {"_palmodmanager", "engine"}:
            return
        if looks_like_base_game(rel):        # safety net when manifests are absent
            return
        try:                                 # nothing enormous is a mod
            if p.stat().st_size > 8 * 1024 ** 3:
                return
        except OSError:
            return
        (runtime if RUNTIME_FILE.search(rel) else mods).append(rel)

    for d in SCAN_DIRS:
        base = to_disk(game_root, d)
        if base.is_dir():
            for p in base.rglob("*"):
                if p.is_file():
                    consider(p)
    loose = game_root / SCAN_LOOSE_DIR
    if loose.is_dir():
        for p in loose.glob("*"):
            if p.is_file():
                consider(p)
    for lf in SCAN_LOADERS:
        p = to_disk(game_root, lf)
        if p.is_file():
            consider(p)

    return sorted(set(mods)), sorted(set(runtime))


def group_detected(game_root: Path, rels: list[str]) -> list[dict]:
    """Turn a flat list of stray files into plausible mods."""
    groups: dict[str, list[str]] = {}
    pak_stems: dict[str, str] = {}      # lowercase stem -> group name
    leftovers: list[str] = []

    def put(name: str, rel: str) -> None:
        groups.setdefault(name, []).append(rel)

    for rel in rels:
        parts = rel.split("/")
        low = rel.lower()

        # --- UE4SS and its Lua/C++ mods -----------------------------------
        if rel in SCAN_LOADERS:
            put("UE4SS", rel)
            continue
        if low.startswith("pal/binaries/win64/ue4ss/mods/") and len(parts) >= 7:
            # UE4SS's own bundled mods belong to UE4SS, not to themselves
            put("UE4SS" if parts[5].lower() in UE4SS_BUILTIN_MODS else parts[5], rel)
            continue
        if low.startswith("pal/binaries/win64/ue4ss/"):
            put("UE4SS", rel)                      # loader, settings, mods.txt
            continue
        if low.startswith("pal/binaries/win64/mods/") and len(parts) >= 6:
            put(parts[4], rel)
            continue

        # --- paks and their friends ---------------------------------------
        for base in ("pal/content/paks/~mods/", "pal/content/paks/logicmods/",
                     "pal/content/paks/"):
            if low.startswith(base):
                rest = rel[len(base):].split("/")
                break
        else:
            leftovers.append(rel)
            continue

        if len(rest) >= 2 and rest[0].lower() not in CONFIG_SUBDIRS:
            put(rest[0], rel)                      # a folder like ~mods/SugarCake/
            continue
        if len(rest) == 1 and Path(rest[0]).suffix.lower() == ".pak":
            name = Path(rest[0]).stem
            put(name, rel)
            pak_stems[name.lower()] = name
            continue
        leftovers.append(rel)

    # second pass: attach siblings and config JSON to the pak they belong to
    for rel in leftovers:
        stem = Path(rel).stem.lower()
        owner = pak_stems.get(stem)
        if owner is None:                          # BakkasAnimPak_Main.json -> BakkasAnimPak
            for pstem, pname in sorted(pak_stems.items(), key=lambda kv: -len(kv[0])):
                if stem.startswith(pstem):
                    owner = pname
                    break
        put(owner or "Unsorted files", rel)

    out = []
    for name, files in groups.items():
        size = 0
        for rel in files:
            try:
                size += to_disk(game_root, rel).stat().st_size
            except OSError:
                pass
        dirs = sorted({PurePosixPath(f).parent.as_posix() for f in files})
        common = os.path.commonpath(dirs).replace("\\", "/") if len(dirs) > 1 else dirs[0]
        out.append({"name": name, "files": sorted(files), "size": size,
                    "where": common + (f"\\...  ({len(dirs)} folders)" if len(dirs) > 1 else "")})
    return sorted(out, key=lambda g: g["name"].lower())


def same_file_on_disk(a: Path, b: Path) -> bool:
    """
    True when both paths are the SAME bytes on disk (a hardlink), not two
    copies. On NTFS st_ino is the file index and st_dev the volume serial,
    so this is exact; st_nlink is the fallback.
    """
    try:
        sa, sb = a.stat(), b.stat()
    except OSError:
        return False
    if sa.st_ino and sb.st_ino:
        return sa.st_ino == sb.st_ino and sa.st_dev == sb.st_dev
    return sb.st_nlink > 1 and sa.st_size == sb.st_size


def mod_link_status(lib: "Library", mod: dict) -> dict:
    """Per-mod tally of linked / copied / missing deployed files."""
    out = {"linked": 0, "copied": 0, "missing": 0, "extra_bytes": 0, "bytes": 0}
    if not lib.game_root:
        return out
    staged = STAGING_DIR / mod["staged"]
    prefix = lib.order_prefix(mod)
    # What was actually written wins over what we'd compute now: the load order
    # can shift (a mod removed, entries merged) without those files having been
    # re-deployed yet, and mods adopted by Detect Mods keep their real names.
    actual = {canon_dst(d): d for d in mod.get("deployed", [])}
    for entry in mod.get("plan", []):
        if entry["skip"] or not entry["dst"]:
            continue
        target = actual.get(canon_dst(entry["dst"])) or \
            lib.apply_order(entry["dst"], prefix)
        src, dst = staged / entry["src"], to_disk(lib.game_root, target)
        try:
            out["bytes"] += src.stat().st_size
        except OSError:
            pass
        if not dst.exists():
            if mod.get("enabled"):
                out["missing"] += 1
            continue
        if same_file_on_disk(src, dst):
            out["linked"] += 1
        else:
            out["copied"] += 1
            try:
                out["extra_bytes"] += dst.stat().st_size
            except OSError:
                pass
    return out


# --------------------------------------------------------------------------- #
# load order
# --------------------------------------------------------------------------- #
#
# Unreal mounts paks in filename order and the LAST one mounted overwrites the
# earlier ones. The list here reads top-down as priority - position 1 wins - so
# the top entry is given the HIGHEST-sorting prefix, mounting last.
#
#   list position 1 (wins)  ->  003_Sekhmet_SFW_P.pak    mounted last
#   list position 2         ->  002_Sekhmet_Dress_P.pak
#   list position 3         ->  001_Other_P.pak          mounted first
#
# Only the copy in the game folder is renamed. Staged files and archives keep
# their real names, and the trailing _P that marks a patch pak is preserved.

ORDER_PREFIX_RE = re.compile(r"^\d{3}_")
ORDERABLE_DIRS = ("pal/content/paks/~mods", "pal/content/paks/logicmods")


def strip_order_prefix(name: str) -> str:
    return ORDER_PREFIX_RE.sub("", name)


def canon_dst(dst: str) -> str:
    """A destination with any load-order prefix removed, for comparing paths."""
    p = PurePosixPath(dst)
    return str(p.parent / strip_order_prefix(p.name)).lower()


def is_orderable_dest(dst: str) -> bool:
    """Pak-family files under ~mods or LogicMods - the only ones order applies to."""
    low = dst.lower()
    if PurePosixPath(low).suffix not in PAK_SIBLING_EXTS:
        return False
    return any(low.startswith(d + "/") for d in ORDERABLE_DIRS)


def has_orderable_files(mod: dict) -> bool:
    return any(is_orderable_dest(e["dst"]) for e in mod.get("plan", [])
               if not e["skip"] and e.get("dst"))


def is_framework(mod: dict) -> bool:
    """UE4SS is the framework everything else needs - it's pinned to the top."""
    if mod.get("ue4ss"):
        return True
    dests = " ".join(e["dst"].lower() for e in mod.get("plan", []) if e.get("dst"))
    return "ue4ss/ue4ss.dll" in dests or "win64/dwmapi.dll" in dests


# --------------------------------------------------------------------------- #
# asset-level conflicts
# --------------------------------------------------------------------------- #
#
# Comparing destination filenames only catches two mods shipping the same .pak
# name. The conflict that actually bites is two paks with *different* names that
# both replace the same game asset - two versions of one character, say. Unreal
# mounts both and the last one alphabetically wins, silently.
#
# So we read the asset paths out of each pak. Rather than parse UE5's pak index
# (versioned, sometimes compressed), we scan for the /Game/... path strings that
# appear in every pak's index and package headers. That is enough to tell which
# game content a mod touches.

ASSET_RE = re.compile(rb"/Game/[A-Za-z0-9_\-/.]{3,180}")
ASSET_SCAN_EXTS = {".pak", ".ucas", ".utoc"}
ASSET_CACHE_DIR = DATA_DIR / "assets"
ASSET_LIMIT = 60000          # plenty to characterise a mod; keeps memory sane

# Paths so generic that sharing them means nothing.
ASSET_IGNORE = re.compile(
    r"^/game/(pal/(ui|texture|sound|effect)/common|engine|maps/common)?/?$|"
    r"^/game/?$|/__externalactors__|/collections?$", re.I)


def normalise_asset(raw: str) -> str:
    """'/Game/Pal/Character/Foo/SK_Foo.SK_Foo' -> '/game/pal/character/foo/sk_foo'"""
    s = raw.strip().rstrip("\x00").replace("\\", "/")
    s = s.split(".", 1)[0]                    # drop .uasset / .Object suffixes
    return s.rstrip("/").lower()


def pak_asset_paths(path: Path, limit: int = ASSET_LIMIT) -> set[str]:
    """Every /Game/... asset path referenced inside a pak-like file."""
    found: set[str] = set()
    try:
        with open(path, "rb") as f:
            tail = b""
            while True:
                chunk = f.read(8 * 1024 * 1024)
                if not chunk:
                    break
                blob = tail + chunk
                for m in ASSET_RE.finditer(blob):
                    s = normalise_asset(m.group().decode("ascii", "ignore"))
                    if len(s) > 8 and not ASSET_IGNORE.match(s):
                        found.add(s)
                        if len(found) >= limit:
                            return found
                tail = blob[-200:]            # don't miss paths split across reads
    except OSError:
        pass
    return found


def _asset_cache_path(mod: dict) -> Path:
    return ASSET_CACHE_DIR / f"{safe_dir_name(mod['id'])}.json"


def mod_assets(mod: dict, log=None, refresh: bool = False) -> set[str]:
    """Assets a mod touches, cached against the size of its staged files."""
    if mod.get("readonly"):
        targets = [Path(p) for p in mod.get("paks", [])]
    else:
        staged = STAGING_DIR / mod["staged"]
        targets = [staged / e["src"] for e in mod.get("plan", [])
                   if not e["skip"]
                   and Path(e["src"]).suffix.lower() in ASSET_SCAN_EXTS]
    targets = [p for p in targets if p.is_file()]
    stamp = sorted((p.name, p.stat().st_size) for p in targets)

    cache = _asset_cache_path(mod)
    if cache.exists() and not refresh:
        try:
            blob = json.loads(cache.read_text("utf-8"))
            if blob.get("stamp") == [list(x) for x in stamp]:
                return set(blob.get("assets") or [])
        except Exception:
            pass

    assets: set[str] = set()
    for p in targets:
        if log:
            log(f"    reading {p.name} ({human_size(p.stat().st_size)}) ...")
        assets |= pak_asset_paths(p)

    ASSET_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        cache.write_text(json.dumps({"stamp": [list(x) for x in stamp],
                                     "assets": sorted(assets)}), "utf-8")
    except OSError:
        pass
    return assets


def clear_assets(mod: dict) -> None:
    try:
        _asset_cache_path(mod).unlink(missing_ok=True)
    except OSError:
        pass


def find_asset_conflicts(lib: "Library", log=None, min_shared: int = 1) -> list[dict]:
    """
    Pairs of mods that write over the same game content. Only mods with pak-like
    files can conflict this way, so UE4SS Lua mods never show up here.
    """
    scanned: list[tuple[dict, set[str]]] = []
    for m in lib.all_mods():
        if not m.get("installed") and not m.get("enabled"):
            continue
        if log:
            log(f"  scanning '{m['name']}' ...")
        a = mod_assets(m, log)
        if a:
            scanned.append((m, a))

    out: list[dict] = []
    for i in range(len(scanned)):
        for j in range(i + 1, len(scanned)):
            (m1, a1), (m2, a2) = scanned[i], scanned[j]
            shared = a1 & a2
            if len(shared) < min_shared:
                continue
            out.append({
                "a": m1["name"], "b": m2["name"],
                "both_on": bool(m1.get("enabled") and m2.get("enabled")),
                "count": len(shared),
                "sample": sorted(shared)[:6],
                "winner": conflict_winner(m1, m2),
            })
    out.sort(key=lambda c: (not c["both_on"], -c["count"]))
    return out


def conflict_winner(m1: dict, m2: dict) -> str:
    """Higher in the load order wins. Workshop items sit outside our control."""
    if m1.get("readonly") or m2.get("readonly"):
        return "unknown - Workshop items aren't in the load order"
    a, b = m1.get("priority", 10 ** 6), m2.get("priority", 10 ** 6)
    if a == b:
        return "unknown"
    return (m1 if a < b else m2)["name"]


# --------------------------------------------------------------------------- #
# one-click UE4SS
# --------------------------------------------------------------------------- #
#
# Palworld needs the experimental Palworld-specific build of UE4SS, not the
# mainline one - Okaetsu maintains it because the game's engine edits broke
# upstream. Nothing else works without it, so hunting down the right zip is a
# silly first hurdle. We fetch it straight from the GitHub release.
#
#   repo   Okaetsu/RE-UE4SS
#   tag    experimental-palworld
#   asset  UE4SS-Palworld.zip        (UE4SS-Palworld_zDev.zip is for mod authors)

UE4SS_REPO = "Okaetsu/RE-UE4SS"
UE4SS_TAG = "experimental-palworld"
UE4SS_ASSET = "UE4SS-Palworld.zip"
UE4SS_DEV_ASSET = "UE4SS-Palworld_zDev.zip"
UE4SS_RELEASE_PAGE = f"https://github.com/{UE4SS_REPO}/releases/tag/{UE4SS_TAG}"
GITHUB_RELEASE_API = "https://api.github.com/repos/{repo}/releases/tags/{tag}"


def github_release(repo: str = UE4SS_REPO, tag: str = UE4SS_TAG) -> dict:
    url = GITHUB_RELEASE_API.format(repo=repo, tag=tag)
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise RuntimeError(
                "GitHub refused the request (rate limit or blocked network).\n"
                f"You can download it by hand from:\n{UE4SS_RELEASE_PAGE}") from e
        raise RuntimeError(f"GitHub returned {e.code} for {url}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Could not reach GitHub: {e.reason}") from e


def pick_ue4ss_asset(release: dict, dev: bool = False) -> dict:
    """The zip a player wants, or the zDev build for mod authors."""
    assets = release.get("assets") or []
    want = UE4SS_DEV_ASSET if dev else UE4SS_ASSET
    for a in assets:
        if a.get("name", "").lower() == want.lower():
            return a
    # naming changed? fall back to a sensible zip rather than giving up
    zips = [a for a in assets if a.get("name", "").lower().endswith(".zip")]
    if not dev:
        zips = [a for a in zips if "zdev" not in a.get("name", "").lower()] or zips
    if zips:
        return max(zips, key=lambda a: a.get("size") or 0)
    raise RuntimeError("That GitHub release has no .zip attached.")


def ue4ss_entry(lib: "Library") -> dict | None:
    """Whichever library entry is UE4SS, however it got its name."""
    for m in lib.mods:
        if m.get("ue4ss"):
            return m
    for m in lib.mods:
        dests = " ".join(e["dst"].lower() for e in m.get("plan", []) if e.get("dst"))
        if "ue4ss/ue4ss.dll" in dests or "win64/dwmapi.dll" in dests:
            return m
    return None


# --------------------------------------------------------------------------- #
# health check
# --------------------------------------------------------------------------- #
#
# Palworld modding has a few silent failure modes - things that break a mod
# without producing any error at all. These are the ones worth catching.

def health_check(lib: "Library") -> list[dict]:
    """[{level, title, detail}] - level is 'error', 'warn' or 'info'."""
    out: list[dict] = []
    if not lib.game_root:
        return out
    root = lib.game_root
    enabled = [m for m in lib.mods if m.get("enabled")]

    def dests(mod):
        return [e["dst"] for e in mod.get("plan", []) if not e["skip"] and e["dst"]]

    # --- is UE4SS actually loadable? --------------------------------------
    loader = any(to_disk(root, p).is_file() for p in SCAN_LOADERS)
    core = to_disk(root, "Pal/Binaries/Win64/ue4ss/UE4SS.dll").is_file()
    ue4ss_ok = loader and core

    lua_mods = [m for m in enabled
                if any("/ue4ss/mods/" in d.lower() for d in dests(m))]
    logic_mods = [m for m in enabled
                  if any("logicmods/" in d.lower() for d in dests(m))]

    if core and not loader:
        out.append({
            "level": "error",
            "title": "UE4SS is present but its loader is missing",
            "detail": "ue4ss\\UE4SS.dll exists, but there's no dwmapi.dll next to "
                      "the game exe, so nothing loads it. Re-enable the UE4SS mod.",
        })
    elif (lua_mods or logic_mods) and not ue4ss_ok:
        missing = []
        if not core:
            missing.append("ue4ss\\UE4SS.dll")
        if not loader:
            missing.append("the loader dll (dwmapi.dll)")
        out.append({
            "level": "error",
            "title": "UE4SS isn't installed, but mods that need it are enabled",
            "detail": (f"Missing: {', '.join(missing)}.\n"
                       f"{len(logic_mods)} blueprint mod(s) and {len(lua_mods)} "
                       f"script mod(s) will silently do nothing until UE4SS is "
                       f"installed and enabled."),
        })

    # --- blueprint mods need BPModLoaderMod --------------------------------
    if logic_mods and ue4ss_ok:
        bpml = to_disk(
            root, "Pal/Binaries/Win64/ue4ss/Mods/BPModLoaderMod/Scripts/main.lua")
        if not bpml.is_file():
            out.append({
                "level": "warn",
                "title": "LogicMods are enabled but BPModLoaderMod is missing",
                "detail": f"{len(logic_mods)} mod(s) in LogicMods\\ need "
                          f"BPModLoaderMod, which ships with UE4SS, to be loaded.",
            })

    # --- a Lua mod that UE4SS won't pick up --------------------------------
    mods_txt = to_disk(root, "Pal/Binaries/Win64/ue4ss/Mods/mods.txt")
    listed = ""
    if mods_txt.is_file():
        try:
            listed = mods_txt.read_text("utf-8", "ignore").lower()
        except OSError:
            pass
    for m in lua_mods:
        folders = set()
        for d in dests(m):
            if "/ue4ss/Mods/" not in d:
                continue
            rest = d.split("/ue4ss/Mods/", 1)[1]
            if "/" in rest:                 # a bare filename is not a mod folder
                folders.add(rest.split("/")[0])
        for f in folders:
            if f.lower() in UE4SS_BUILTIN_MODS:
                continue
            has_flag = to_disk(
                root, f"Pal/Binaries/Win64/ue4ss/Mods/{f}/enabled.txt").is_file()
            in_list = f"{f.lower()} : 1" in listed.replace("\t", " ")
            if not has_flag and not in_list:
                out.append({
                    "level": "warn",
                    "title": f"'{m['name']}' may not be loaded by UE4SS",
                    "detail": f"{f}\\ has no enabled.txt and isn't switched on in "
                              f"mods.txt, so UE4SS will skip it.",
                })

    # --- Workshop UE4SS mods that nothing is loading -----------------------
    unlinked = [m for m in getattr(lib, "workshop", [])
                if m.get("linkable") and not m.get("linked")]
    if unlinked:
        out.append({
            "level": "warn",
            "title": f"{len(unlinked)} Workshop UE4SS mod(s) aren't loaded",
            "detail": ("They declare a dependency on the Workshop build of UE4SS. "
                       "Because yours is installed here instead, their files stay "
                       "in the workshop folder where UE4SS never looks, and they "
                       "do nothing.\n"
                       + ", ".join(m["name"] for m in unlinked[:4])
                       + "\nTools -> Link Workshop UE4SS mods fixes this."),
        })

    # --- deployed files that went missing ----------------------------------
    missing_files = 0
    for m in enabled:
        missing_files += mod_link_status(lib, m)["missing"]
    if missing_files:
        out.append({
            "level": "error",
            "title": f"{missing_files} deployed file(s) are missing from the game",
            "detail": "Something outside the manager deleted them - a Steam file "
                      "verification will do this to Pal\\Binaries. Disable and "
                      "re-enable the affected mods to put them back.",
        })

    # --- conflicts, summarised ---------------------------------------------
    clashes = [c for c in find_conflicts(lib)]
    if clashes:
        out.append({
            "level": "warn",
            "title": f"{len(clashes)} file path(s) wanted by more than one mod",
            "detail": "The first mod installed wins; the others skipped that file. "
                      "Tools -> Check for conflicts has the details.",
        })

    if not out:
        out.append({"level": "info", "title": "No problems found",
                    "detail": "UE4SS looks correctly installed, every deployed "
                              "file is present, and nothing is fighting."})
    return out


# --------------------------------------------------------------------------- #
# save-game backups
# --------------------------------------------------------------------------- #
#
# Everything else here is replaceable - archives can be re-downloaded, staging
# rebuilt. A corrupted world save can't be. Mods that touch Pals or items are a
# known way to break one, so we snapshot before anything risky.

SAVE_BACKUP_DIR = WORK_DIR / "SaveBackups"
SAVE_BACKUP_KEEP = 12
AUTO_BACKUP_GAP = 600          # seconds; don't snapshot twice in a row


def save_games_dir() -> Path | None:
    """%LOCALAPPDATA%\\Pal\\Saved\\SaveGames, where Palworld keeps worlds."""
    candidates = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Pal" / "Saved" / "SaveGames")
    candidates.append(Path.home() / "AppData" / "Local" / "Pal" / "Saved" / "SaveGames")
    for c in candidates:
        try:
            if c.is_dir():
                return c
        except OSError:
            continue
    return None


def save_backups() -> list[dict]:
    """Newest first."""
    out = []
    if SAVE_BACKUP_DIR.is_dir():
        for p in SAVE_BACKUP_DIR.glob("*.zip"):
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({"path": p, "name": p.stem, "size": st.st_size,
                        "when": datetime.fromtimestamp(st.st_mtime)})
    return sorted(out, key=lambda b: b["when"], reverse=True)


def backup_saves(reason: str, log=None, keep: int = SAVE_BACKUP_KEEP) -> Path | None:
    src = save_games_dir()
    if not src:
        if log:
            log("  no Palworld save folder found - nothing to back up")
        return None
    files = [p for p in src.rglob("*") if p.is_file()]
    if not files:
        return None

    SAVE_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    dest = SAVE_BACKUP_DIR / f"{stamp}_{safe_dir_name(reason)[:40]}.zip"
    total = sum(f.stat().st_size for f in files)
    if log:
        log(f"  backing up saves ({len(files)} files, {human_size(total)}) ...")
    tmp = dest.with_suffix(".zip.part")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for f in files:
                z.write(f, f.relative_to(src).as_posix())
        tmp.replace(dest)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        if log:
            log(f"  save backup FAILED: {e}")
        return None

    for old in save_backups()[keep:]:          # keep the most recent N
        try:
            old["path"].unlink()
        except OSError:
            pass
    if log:
        log(f"  saved {dest.name} ({human_size(dest.stat().st_size)})")
    return dest


def restore_saves(backup: Path, log=None) -> bool:
    """Put a snapshot back, having first snapshotted whatever is there now."""
    dest = save_games_dir()
    if not dest:
        if log:
            log("  no Palworld save folder found")
        return False
    backup_saves("before-restore", log)
    try:
        with zipfile.ZipFile(backup) as z:
            root = dest.resolve()
            for member in z.infolist():
                target = (dest / member.filename).resolve()
                if not str(target).startswith(str(root)):
                    raise RuntimeError(f"unsafe path in backup: {member.filename}")
            z.extractall(dest)
    except Exception as e:
        if log:
            log(f"  restore FAILED: {e}")
        return False
    if log:
        log(f"  restored {backup.name}")
    return True


# --------------------------------------------------------------------------- #
# Steam Workshop (read-only)
# --------------------------------------------------------------------------- #
#
# Workshop items are owned by Steam: it downloads them, updates them, and will
# happily put back anything we delete while you're still subscribed. So the
# manager looks but never touches. Workshop mods appear in the list, count
# towards conflict checks, and cannot be enabled, disabled, updated or removed
# from here - you unsubscribe in Steam instead.

PALWORLD_APPID = "1623730"
WORKSHOP_URL = "https://steamcommunity.com/sharedfiles/filedetails/?id={}"
WORKSHOP_WEB = f"https://steamcommunity.com/app/{PALWORLD_APPID}/workshop/"
WORKSHOP_STEAM = f"steam://url/SteamWorkshopPage/{PALWORLD_APPID}"
WORKSHOP_POLL_MS = 6000        # how often to notice a sub/unsub


def steam_client_installed() -> bool:
    """Is the steam:// protocol registered, i.e. is the Steam client here?"""
    if not sys.platform.startswith("win"):
        return False
    try:
        import winreg
    except ImportError:
        return False
    for hive, key in ((winreg.HKEY_CLASSES_ROOT, r"steam\shell\open\command"),
                      (winreg.HKEY_CURRENT_USER,
                       r"Software\Classes\steam\shell\open\command")):
        try:
            with winreg.OpenKey(hive, key):
                return True
        except OSError:
            continue
    return False


def open_steam_workshop(log=None) -> None:
    """Open Palworld's Workshop in the Steam client, or the website if not."""
    if steam_client_installed():
        if log:
            log("Opening the Palworld Workshop in Steam ...")
        try:
            os.startfile(WORKSHOP_STEAM)          # noqa: S606
            return
        except Exception:
            pass
    if log:
        log(f"Opening {WORKSHOP_WEB}")
    webbrowser.open(WORKSHOP_WEB)


def workshop_root(game_root: Path | None) -> Path | None:
    """<library>/steamapps/workshop/content/1623730, if this is a Steam install."""
    if not game_root:
        return None
    for parent in [game_root, *game_root.parents]:
        if parent.name.lower() == "steamapps":
            d = parent / "workshop" / "content" / PALWORLD_APPID
            return d if d.is_dir() else None
    return None


def _workshop_name(folder: Path, files: list[Path]) -> str:
    paks = [f for f in files if f.suffix.lower() == ".pak"]
    if paks:
        biggest = max(paks, key=lambda f: f.stat().st_size)
        stem = biggest.stem
        if stem.lower().endswith("_p"):
            stem = stem[:-2]
        return stem.replace("_", " ").strip() or f"Workshop {folder.name}"
    for f in files:                       # some items ship a readme naming them
        if f.suffix.lower() in {".txt", ".md"} and f.stat().st_size < 4096:
            first = f.read_text("utf-8", "ignore").strip().splitlines()
            if first and 2 < len(first[0]) < 60:
                return first[0].strip("# ").strip()
    return f"Workshop item {folder.name}"


# ---- titles and preview images from Steam ---------------------------------
#
# The downloaded item folder holds the mod's files, not its store page. Titles
# and preview pictures come from Steam's public, keyless endpoint:
#   POST ISteamRemoteStorage/GetPublishedFileDetails/v1/  { itemcount,
#                                                           publishedfileids[n] }
# Results are cached so this is one call the first time an item appears and
# nothing at all afterwards.

STEAM_WS_DETAILS = ("https://api.steampowered.com/ISteamRemoteStorage/"
                    "GetPublishedFileDetails/v1/")
WORKSHOP_META_PATH = DATA_DIR / "workshop_meta.json"
WORKSHOP_META_MAX_AGE = 14 * 86400        # re-check a fortnight later
WORKSHOP_BATCH = 40


def load_workshop_meta() -> dict:
    try:
        return json.loads(WORKSHOP_META_PATH.read_text("utf-8"))
    except Exception:
        return {}


def save_workshop_meta(meta: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        WORKSHOP_META_PATH.write_text(json.dumps(meta, indent=2), "utf-8")
    except OSError:
        pass


def fetch_workshop_details(ids: list[str]) -> dict:
    """{id: {title, preview_url}} straight from Steam. No API key needed."""
    out: dict = {}
    for i in range(0, len(ids), WORKSHOP_BATCH):
        chunk = ids[i:i + WORKSHOP_BATCH]
        form = {"itemcount": len(chunk)}
        for n, wid in enumerate(chunk):
            form[f"publishedfileids[{n}]"] = wid
        req = urllib.request.Request(
            STEAM_WS_DETAILS, data=urllib.parse.urlencode(form).encode(),
            headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=25) as r:
            payload = json.loads(r.read().decode("utf-8", "replace"))
        for d in (payload.get("response") or {}).get("publishedfiledetails") or []:
            if int(d.get("result", 0)) != 1:      # 1 = ok, 9 = no such item
                continue
            out[str(d.get("publishedfileid"))] = {
                "title": (d.get("title") or "").strip(),
                "preview_url": d.get("preview_url") or "",
            }
    return out


def refresh_workshop_meta(ids: list[str], log=None) -> dict:
    """Fill in anything missing or stale, downloading previews as we go."""
    meta = load_workshop_meta()
    now = time.time()
    stale = [w for w in ids
             if w not in meta or now - meta[w].get("fetched", 0) > WORKSHOP_META_MAX_AGE]
    if not stale:
        return meta
    try:
        fresh = fetch_workshop_details(stale)
    except Exception as e:
        if log:
            log(f"  couldn't reach Steam for Workshop titles: {e}")
        return meta

    ART_DIR.mkdir(parents=True, exist_ok=True)
    for wid, d in fresh.items():
        entry = {"title": d["title"], "preview_url": d["preview_url"],
                 "fetched": now}
        url = d.get("preview_url")
        if url:
            try:
                req = urllib.request.Request(
                    sanitize_url(url),
                    headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
                with urllib.request.urlopen(req, timeout=25) as r:
                    blob = r.read()
                suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
                if suffix not in IMAGE_EXTS:
                    suffix = ".jpg"          # Steam's CDN often omits it
                art = ART_DIR / f"workshop-{safe_dir_name(wid)}{suffix}"
                for old in ART_DIR.glob(f"workshop-{safe_dir_name(wid)}.*"):
                    if old != art:
                        old.unlink(missing_ok=True)
                art.write_bytes(blob)
                entry["art"] = art.name
                clear_thumb({"id": f"workshop-{wid}"})
            except Exception:
                pass
        meta[wid] = entry
    save_workshop_meta(meta)
    if log and fresh:
        got = sum(1 for d in fresh.values() if d.get("preview_url"))
        log(f"  Steam: {len(fresh)} Workshop title(s), {got} preview image(s)")
    return meta


# ---- linking Workshop UE4SS mods into the manager's UE4SS ------------------
#
# Workshop items ship an Info.json describing where their files belong:
#
#   { "PackageName": "FullSphereSummon",
#     "Dependencies": ["UE4SSExperimentalPW"],
#     "InstallRule": [ { "Type": "Lua", "Targets": ["./Scripts"] } ] }
#
# Palworld only acts on that when the Workshop's own UE4SS is installed. If you
# run UE4SS from here instead, the files sit in the workshop folder where UE4SS
# never looks - so the mod silently does nothing.
#
# We honour the same rule ourselves: hardlink the declared targets into
# ue4ss\Mods\<PackageName>\ and drop in the enabled.txt UE4SS looks for. Steam's
# files are never touched, and unlinking removes only what we created.

# Info.json Type values, as authors actually write them. Singular and plural
# both occur in the wild ("Pak" and "Paks"), so normalise before matching.
WS_RULE_KIND = {
    "lua": "lua", "luas": "lua", "script": "lua", "scripts": "lua",
    "pak": "pak", "paks": "pak", "content": "pak",
    "blueprint": "logic", "blueprints": "logic",
    "logicmod": "logic", "logicmods": "logic",
    "dll": "dll", "dlls": "dll", "cpp": "dll",
}
WS_RULE_DEST = {
    "lua": "Pal/Binaries/Win64/ue4ss/Mods/{pkg}/{rel}",
    "pak": "Pal/Content/Paks/~mods",
    "logic": "Pal/Content/Paks/LogicMods",
    "dll": "Pal/Binaries/Win64/ue4ss/Mods/{pkg}/dlls",
}


def read_workshop_info(folder: Path) -> dict:
    for name in ("Info.json", "info.json"):
        p = folder / name
        if p.is_file():
            try:
                return json.loads(p.read_text("utf-8", "ignore"))
            except Exception:
                return {}
    return {}


def workshop_link_plan(item: dict) -> list[dict]:
    """[{src, dst, create}] - what linking this Workshop item would place."""
    info = item.get("info") or {}
    rules = info.get("InstallRule") or []
    if not rules:
        return []
    pkg = safe_dir_name(str(info.get("PackageName")
                            or info.get("ModName") or item["workshop_id"]))
    folder = Path(item["folder"])
    out: list[dict] = []
    needs_flag = False

    for rule in rules:
        raw = str(rule.get("Type") or "").strip().lower()
        kind = WS_RULE_KIND.get(raw)
        template = WS_RULE_DEST.get(kind) if kind else None
        if not template:
            if raw:
                out.append({"src": "", "dst": "", "create": False,
                            "unknown": raw})
            continue
        for target in rule.get("Targets") or []:
            rel = str(target).replace("\\", "/").lstrip("./").strip("/")
            base = folder / rel if rel else folder
            if not base.exists():
                continue
            dest_dir = template.format(pkg=pkg, rel=rel or "")
            dest_dir = dest_dir.rstrip("/")
            files = ([base] if base.is_file()
                     else [f for f in base.rglob("*") if f.is_file()])
            for f in files:
                sub = "" if base.is_file() else f.relative_to(base).as_posix()
                target_dir = dest_dir
                if kind == "pak" and f.suffix.lower() == ".pak":
                    # route it the same way any other pak would be routed
                    target_dir = classify_pak(f)[0]
                dst = f"{target_dir}/{sub}" if sub else f"{target_dir}/{f.name}"
                out.append({"src": str(f), "dst": dst, "create": False})
            if kind == "lua":
                needs_flag = True

    out = [e for e in out if e.get("dst")] + \
          [e for e in out if not e.get("dst")][:0]     # drop unknown-type markers
    if needs_flag:
        # UE4SS only loads a mod folder that is switched on
        out.append({"src": "", "create": True,
                    "dst": f"Pal/Binaries/Win64/ue4ss/Mods/{pkg}/enabled.txt"})
    return out


def workshop_needs_link(item: dict) -> bool:
    plan = item.get("link_plan")
    if plan is None:
        plan = workshop_link_plan(item)
    return bool(plan)


def workshop_signature(game_root: Path | None) -> tuple:
    """
    A cheap fingerprint of what's subscribed: one listdir, no file reads.
    Changes when Steam adds, updates or removes an item.
    """
    root = workshop_root(game_root)
    if not root:
        return ()
    out = []
    try:
        for d in sorted(root.iterdir()):
            if not d.is_dir() or not d.name.isdigit():
                continue
            try:
                st = d.stat()
                # an empty folder is a leftover, not a subscription
                if any(p.is_file() for p in d.rglob("*")):
                    out.append((d.name, int(st.st_mtime)))
            except OSError:
                continue
    except OSError:
        return ()
    return tuple(out)


def scan_workshop(game_root: Path | None, log=None) -> list[dict]:
    """One read-only pseudo-mod per subscribed Workshop item."""
    root = workshop_root(game_root)
    if not root:
        return []
    meta = load_workshop_meta()
    out: list[dict] = []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or not folder.name.isdigit():
            continue
        try:
            files = [p for p in folder.rglob("*") if p.is_file()]
        except OSError:
            continue
        if not files:
            continue
        size = 0
        for f in files:
            try:
                size += f.stat().st_size
            except OSError:
                pass
        info = meta.get(folder.name) or {}
        manifest = read_workshop_info(folder)
        entry = {
            "id": f"workshop-{folder.name}",
            "workshop_id": folder.name,
            "name": (info.get("title") or manifest.get("ModName")
                     or _workshop_name(folder, files)),
            "readonly": True,
            "folder": str(folder),
            "files": [str(f) for f in files],
            "paks": [str(f) for f in files
                     if f.suffix.lower() in ASSET_SCAN_EXTS],
            "size": size,
            # shaped like a normal entry so the rest of the UI doesn't special-case
            "plan": [], "deployed": [], "staged": "", "link_mode": "steam",
            "installed": True, "enabled": True,
            "source": "(Steam Workshop)",
            "info": manifest,
            "author": manifest.get("Author") or "",
            "version": manifest.get("Version") or "",
            "nexus": {"url": WORKSHOP_URL.format(folder.name),
                      "version": manifest.get("Version") or "",
                      "author": manifest.get("Author") or ""},
        }
        if info.get("art") and (ART_DIR / info["art"]).is_file():
            entry["art"] = info["art"]
        entry["link_plan"] = workshop_link_plan(entry)
        out.append(entry)
    if log and out:
        log(f"Steam Workshop: {len(out)} subscribed item(s) found (read-only).")
    return out


def find_conflicts(lib: "Library") -> list[tuple[str, list[str]]]:
    """Destinations that more than one mod in the library wants to write."""
    owners: dict[str, list[str]] = {}
    for m in lib.mods:
        prefix = lib.order_prefix(m)
        for e in m.get("plan", []):
            if e["skip"] or not e["dst"]:
                continue
            # load-order prefixes keep same-named paks apart, so compare the
            # path each mod will actually occupy
            key = lib.apply_order(e["dst"], prefix).lower()
            owners.setdefault(key, [])
            if m["name"] not in owners[key]:
                owners[key].append(m["name"])
    return sorted(((dst, names) for dst, names in owners.items() if len(names) > 1),
                  key=lambda kv: kv[0])


# --------------------------------------------------------------------------- #
# library / manifest
# --------------------------------------------------------------------------- #

class Library:
    def __init__(self) -> None:
        self.game_root: Path | None = None
        self.mods: list[dict] = []
        self.profiles: dict[str, dict] = {}
        self.active_profile: str = "Default"
        self.workshop: list[dict] = []      # read-only, never persisted
        self.workshop_links: dict[str, list[str]] = {}
        self.auto_backup: bool = True
        self.auto_link_workshop: bool = True
        self.nexus_key: str = ""
        self.nexus_user: dict = {}
        self.nexus_ok: bool = False
        self.load()

    # ---- persistence -----------------------------------------------------
    def load(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if CONFIG_PATH.exists():
            try:
                cfg = json.loads(CONFIG_PATH.read_text("utf-8"))
                gp = cfg.get("game_root")
                if gp:
                    self.game_root = Path(gp)
                self.nexus_key = unprotect_secret(cfg.get("nexus_key", ""))
                self.auto_backup = bool(cfg.get("auto_backup_saves", True))
                self.auto_link_workshop = bool(
                    cfg.get("auto_link_workshop", True))
                self.nexus_user = cfg.get("nexus_user") or {}
            except Exception:
                pass
        if self.game_root is None:
            self.game_root = self.guess_game_root()
        if MANIFEST_PATH.exists():
            try:
                data = json.loads(MANIFEST_PATH.read_text("utf-8"))
                self.mods = data.get("mods", [])
                self.profiles = data.get("profiles", {})
                self.workshop_links = data.get("workshop_links", {})
                self.active_profile = data.get("active_profile") or "Default"
                # older builds stored a plain list of enabled ids
                for name, val in list(self.profiles.items()):
                    if isinstance(val, list):
                        self.profiles[name] = {i: "enabled" for i in val}
            except Exception:
                self.mods, self.profiles = [], {}
        self.ensure_default_profile()
        # Entries added before duplicate-detection existed have no fingerprint.
        # Fill it in from the original archive so re-scanning skips them too.
        for m in self.mods:
            if "fingerprint" not in m:
                src = Path(m.get("source", ""))
                m["fingerprint"] = source_fingerprint(src) if src.is_file() else None

    def save(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps({"game_root": str(self.game_root) if self.game_root else "",
                        "nexus_key": protect_secret(self.nexus_key),
                        "auto_backup_saves": self.auto_backup,
                        "auto_link_workshop": self.auto_link_workshop,
                        "nexus_user": self.nexus_user}, indent=2),
            "utf-8",
        )
        MANIFEST_PATH.write_text(
            json.dumps({"version": APP_VERSION, "updated": now_iso(),
                        "mods": self.mods, "profiles": self.profiles,
                        "active_profile": self.active_profile,
                        "workshop_links": self.workshop_links}, indent=2),
            "utf-8",
        )

    @staticmethod
    def guess_game_root() -> Path | None:
        for cand in (APP_DIR, APP_DIR.parent, WORK_DIR.parent):
            if (cand / "Palworld.exe").exists() or (
                cand / "Pal" / "Binaries" / "Win64" / "Palworld-Win64-Shipping.exe"
            ).exists() or (
                cand / "Pal" / "Binaries" / "WinGDK" / "Palworld-WinGDK-Shipping.exe"
            ).exists():
                return cand
        return find_gamepass_install()

    def valid_game_root(self) -> bool:
        return bool(self.game_root) and (
            (self.game_root / "Pal" / "Content" / "Paks").is_dir()
        )

    # ---- lookups ---------------------------------------------------------
    # ---- load order ------------------------------------------------------
    def ordered_mods(self) -> list[dict]:
        """Top of the list first. UE4SS is always pinned there."""
        self.normalise_priorities()
        return sorted(self.mods,
                      key=lambda m: (0 if is_framework(m) else 1,
                                     m.get("priority", 10 ** 6),
                                     m["name"].lower()))

    def normalise_priorities(self) -> None:
        known = sorted(self.mods, key=lambda m: (0 if is_framework(m) else 1,
                                                 m.get("priority", 10 ** 6),
                                                 m["name"].lower()))
        for i, m in enumerate(known):
            m["priority"] = i

    def orderable(self) -> list[dict]:
        """The mods whose mount order we can actually influence."""
        return [m for m in self.ordered_mods()
                if has_orderable_files(m) and not is_framework(m)]

    def move_mod(self, mod: dict, delta: int) -> bool:
        seq = self.orderable()
        if mod not in seq:
            return False
        i = seq.index(mod)
        j = i + delta
        if not 0 <= j < len(seq):
            return False
        seq[i], seq[j] = seq[j], seq[i]
        return self.set_order([m["id"] for m in seq])

    def set_order(self, ids: list[str]) -> bool:
        """Renumber the orderable mods to match `ids`, framework stays first."""
        base = 1
        for m in self.ordered_mods():
            if is_framework(m):
                m["priority"] = 0
        for n, mid in enumerate(ids):
            m = self.by_id(mid)
            if m is not None:
                m["priority"] = base + n
        rest = [m for m in self.mods
                if not is_framework(m) and m["id"] not in ids]
        for k, m in enumerate(rest):
            m["priority"] = base + len(ids) + k
        self.save()
        return True

    def order_out_of_step(self, mod: dict) -> bool:
        """Is this mod deployed under prefixes that no longer match its slot?"""
        if not mod.get("enabled"):
            return False
        deployed = mod.get("deployed", [])
        if not any(ORDER_PREFIX_RE.match(PurePosixPath(d).name) for d in deployed):
            return False          # never renamed (e.g. adopted) - leave it alone
        prefix = self.order_prefix(mod)
        want = {self.apply_order(e["dst"], prefix) for e in mod.get("plan", [])
                if not e["skip"] and e.get("dst")}
        return want != set(deployed)

    def resync_order(self, log) -> int:
        """Re-deploy anything whose filenames have drifted from its position."""
        drifted = [m for m in self.mods if self.order_out_of_step(m)]
        for m in drifted:
            self.undeploy(m, lambda *_: None)
        for m in drifted:
            self.deploy(m, lambda *_: None)
            log(f"  renumbered {self.order_prefix(m)} {m['name']}")
        if drifted:
            self.save()
        return len(drifted)

    def order_prefix(self, mod: dict) -> str:
        """Top of the list gets the highest number, so it mounts last and wins."""
        seq = self.orderable()
        if mod not in seq:
            return ""
        return f"{len(seq) - seq.index(mod):03d}_"

    def apply_order(self, dst: str, prefix: str) -> str:
        if not prefix or not is_orderable_dest(dst):
            return dst
        p = PurePosixPath(dst)
        return str(p.parent / (prefix + strip_order_prefix(p.name)))

    def all_mods(self) -> list[dict]:
        """Managed mods plus read-only Workshop items, for display and conflicts."""
        return list(self.mods) + list(self.workshop)

    def refresh_workshop(self, log=None) -> None:
        self.workshop = scan_workshop(self.game_root, log)
        live = {m["workshop_id"] for m in self.workshop}
        # Unsubscribed items must stop working: tear their links down before
        # forgetting them, or the mod keeps loading from files Steam has gone.
        for gone in [w for w in self.workshop_links if w not in live]:
            removed = 0
            for rel in self.workshop_links.get(gone, []):
                if not self.game_root:
                    break
                p = to_disk(self.game_root, rel)
                try:
                    if p.exists():
                        p.unlink()
                        removed += 1
                    prune_empty_dirs(p.parent, self.game_root, log=None)
                except OSError:
                    pass
            self.workshop_links.pop(gone, None)
            if removed and log:
                log(f"    unsubscribed - removed {removed} linked file(s)")
        self.save()
        for m in self.workshop:
            m["linked"] = m["workshop_id"] in self.workshop_links
            m["linkable"] = workshop_needs_link(m)

    # ---- bridging Workshop UE4SS mods -----------------------------------
    def link_is_stale(self, item: dict) -> bool:
        """
        True when the links no longer point at the item's current files.
        Steam replaces files on update rather than editing them, so an existing
        hardlink can end up pinned to the old, deleted version.
        """
        recorded = self.workshop_links.get(item["workshop_id"])
        if not recorded or not self.game_root:
            return False
        plan = item.get("link_plan") or workshop_link_plan(item)
        if {e["dst"] for e in plan} != set(recorded):
            return True                      # the item gained or lost files
        for e in plan:
            dst = to_disk(self.game_root, e["dst"])
            if not dst.exists():
                return True
            if not e["create"] and not same_file_on_disk(Path(e["src"]), dst):
                return True                  # points at a stale copy
        return False

    def link_workshop(self, item: dict, log) -> int:
        """Hardlink a Workshop item's declared targets into the game folder."""
        assert self.game_root
        plan = item.get("link_plan") or workshop_link_plan(item)
        if not plan:
            log(f"  '{item['name']}' has no install rule to follow")
            return 0
        placed: list[str] = []
        for e in plan:
            dst = to_disk(self.game_root, e["dst"])
            if dst.exists():
                log(f"    already there: {e['dst']}")
                placed.append(e["dst"])
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                if e["create"]:
                    dst.write_text("", "utf-8")
                else:
                    try:
                        os.link(Path(e["src"]), dst)
                    except OSError:
                        shutil.copy2(Path(e["src"]), dst)
                placed.append(e["dst"])
            except OSError as err:
                log(f"    could not place {e['dst']}: {err}")
        self.workshop_links[item["workshop_id"]] = placed
        item["linked"] = True
        self.save()
        log(f"  linked {len(placed)} file(s) into UE4SS")
        return len(placed)

    def unlink_workshop(self, item: dict, log) -> int:
        removed = 0
        for rel in self.workshop_links.get(item["workshop_id"], []):
            p = to_disk(self.game_root, rel)
            try:
                if p.exists():
                    p.unlink()
                    removed += 1
                prune_empty_dirs(p.parent, self.game_root, log=None)
            except OSError as e:
                log(f"    could not remove {rel}: {e}")
        self.workshop_links.pop(item["workshop_id"], None)
        item["linked"] = False
        self.save()
        log(f"  removed {removed} linked file(s)")
        return removed

    def by_id(self, mod_id: str) -> dict | None:
        return next((m for m in self.all_mods() if m["id"] == mod_id), None)

    def owner_of(self, dst_rel: str, exclude_id: str | None = None) -> dict | None:
        for m in self.mods:
            if m["id"] == exclude_id or not m.get("enabled"):
                continue
            for f in m.get("deployed", []):
                if f.lower() == dst_rel.lower():
                    return m
        return None

    def unique_name(self, name: str) -> str:
        existing = {m["name"].lower() for m in self.mods}
        if name.lower() not in existing:
            return name
        i = 2
        while f"{name} ({i})".lower() in existing:
            i += 1
        return f"{name} ({i})"

    # ---- profiles --------------------------------------------------------
    @staticmethod
    def state_of(mod: dict) -> str:
        if mod.get("enabled"):
            return "enabled"
        return "disabled" if mod.get("installed") else "uninstalled"

    def capture_state(self) -> dict:
        return {m["id"]: self.state_of(m) for m in self.mods}

    def ensure_default_profile(self) -> None:
        """There is always a 'Default' profile, and it is always the fallback."""
        if "Default" not in self.profiles:
            self.profiles["Default"] = self.capture_state()
        if self.active_profile not in self.profiles:
            self.active_profile = "Default"

    def remember_current(self) -> None:
        """Write what's enabled right now into whichever profile is active."""
        self.ensure_default_profile()
        self.profiles[self.active_profile] = self.capture_state()
        self.save()

    def new_profile(self, name: str) -> None:
        """A fresh profile starts with everything switched off."""
        self.remember_current()          # bank the current setup first
        self.profiles[name] = {m["id"]: "uninstalled" if not m["installed"]
                               else "disabled" for m in self.mods}
        # deliberately NOT switching active_profile here: applying the profile
        # does that. Switching now would make the next remember_current() write
        # the still-enabled state straight over the empty profile we just made.
        self.save()

    def delete_profile(self, name: str) -> bool:
        if name == "Default" or name not in self.profiles:
            return False
        self.profiles.pop(name, None)
        if self.active_profile == name:
            self.active_profile = "Default"
        self.save()
        return True

    # ---- operations ------------------------------------------------------
    @staticmethod
    def _unpack_into(source: Path, staged: Path, log) -> None:
        if source.is_dir():
            log(f"  copying folder '{source.name}' into staging ...")
            shutil.copytree(source, staged, dirs_exist_ok=True)
        elif source.suffix.lower() in ARCHIVE_EXTS:
            log(f"  extracting '{source.name}' ...")
            extract_archive(source, staged, log=log)
        else:
            log(f"  staging loose file '{source.name}' ...")
            shutil.copy2(source, staged / source.name)

    def update_mod(self, mod: dict, source: Path, log) -> None:
        """
        Replace a mod's files with a newer archive, keeping its name, its
        position in the library and any destinations you corrected by hand.
        The caller is responsible for undeploying first / redeploying after.
        """
        keep = {e["src"]: (e["dst"], e["skip"]) for e in mod["plan"]
                if "manual override" in e["reason"] or e["reason"] == "excluded by you"}
        clear_thumb(mod)                 # new version may ship new artwork
        clear_assets(mod)
        mod.pop("thumb", None)
        staged = STAGING_DIR / mod["staged"]
        shutil.rmtree(staged, ignore_errors=True)
        staged.mkdir(parents=True, exist_ok=True)

        self._unpack_into(source, staged, log)
        _collapse_wrapper(staged)

        plan = build_plan(staged, mod["name"])
        carried = 0
        for e in plan:
            if e["src"] in keep:
                e["dst"], e["skip"] = keep[e["src"]]
                e["reason"] = "manual override (kept from previous version)"
                carried += 1

        old_source = mod.get("source")
        mod["plan"] = plan
        mod["source"] = str(source)
        mod["fingerprint"] = source_fingerprint(source)
        mod["updated"] = now_iso()
        if old_source and Path(old_source) != source:
            self._delete_archive({"source": old_source}, log)
        self.save()
        active = [p for p in plan if not p["skip"]]
        log(f"  updated '{mod['name']}': {len(active)} file(s) to deploy"
            + (f", {carried} manual override(s) carried over" if carried else ""))

    def find_by_fingerprint(self, fp: list | None) -> dict | None:
        if not fp:
            return None
        return next((m for m in self.mods if m.get("fingerprint") == fp), None)

    def find_by_source_name(self, filename: str) -> list[dict]:
        return [m for m in self.mods
                if (m.get("fingerprint") or [None])[0] == filename]

    def add_source(self, source: Path, log) -> dict | None:
        """Extract/copy a source into staging and compute its install plan."""
        STAGING_DIR.mkdir(parents=True, exist_ok=True)

        # Don't re-add something that's already in the library. This is what
        # makes pressing Scan Archive twice a no-op instead of a duplicate.
        fp = source_fingerprint(source)
        dup = self.find_by_fingerprint(fp)
        if dup:
            log(f"  already in the library as '{dup['name']}' - skipped")
            return None
        if fp:
            older = self.find_by_source_name(fp[0])
            if older:
                log(f"  note: '{older[0]['name']}' came from a file with the same "
                    f"name but a different size - adding separately "
                    f"(use Update... to replace it instead)")

        raw_name = slugify_mod_name(source.name if source.is_file() else source.name)
        name = self.unique_name(raw_name)
        staged = STAGING_DIR / safe_dir_name(name)
        if staged.exists():
            shutil.rmtree(staged, ignore_errors=True)
        staged.mkdir(parents=True, exist_ok=True)

        self._unpack_into(source, staged, log)
        _collapse_wrapper(staged)
        plan = build_plan(staged, name)
        mod = {
            "id": f"{safe_dir_name(name)}-{int(datetime.now().timestamp())}",
            "name": name,
            "source": str(source),
            "fingerprint": fp,
            "staged": staged.name,
            "added": now_iso(),
            "priority": (max((m.get("priority", 0) for m in self.mods), default=-1)
                         + 1),
            "installed": False,
            "enabled": False,
            "plan": plan,
            "deployed": [],
            "link_mode": "",
        }
        self.mods.append(mod)
        self.save()
        active = [p for p in plan if not p["skip"]]
        log(f"  staged as '{name}': {len(active)} file(s) to deploy, "
            f"{len(plan) - len(active)} skipped")
        return mod

    def import_detected(self, group: dict, log) -> dict | None:
        """
        Adopt mods that were installed by hand: move each file into staging,
        then hardlink it straight back where it was. The game folder ends up
        byte-identical, but the manager now owns the files.
        """
        assert self.game_root
        STAGING_DIR.mkdir(parents=True, exist_ok=True)
        name = self.unique_name(group["name"])
        staged = STAGING_DIR / safe_dir_name(name)
        staged.mkdir(parents=True, exist_ok=True)

        moved: list[tuple[Path, Path]] = []
        plan: list[dict] = []
        deployed: list[str] = []
        modes: set[str] = set()
        try:
            already = {f.lower() for m in self.mods for f in m.get("deployed", [])}
            for rel in group["files"]:
                src = to_disk(self.game_root, rel)
                dst = staged / rel                 # staging mirrors game paths
                if not src.is_file():
                    continue
                if rel.lower() in already:         # never steal a managed file
                    log(f"    skipped {rel} - already managed by another mod")
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))    # same volume => instant rename
                moved.append((src, dst))
                try:
                    os.link(dst, src)
                    modes.add("hardlink")
                except OSError:
                    shutil.copy2(dst, src)
                    modes.add("copy")
                plan.append({"src": rel, "dst": rel, "skip": False,
                             "reason": "adopted from the game folder"})
                deployed.append(rel)
        except Exception:
            log("  !! import failed - putting every file back where it was")
            for src, dst in moved:
                try:
                    if src.exists():
                        src.unlink()
                    shutil.move(str(dst), str(src))
                except OSError as e:
                    log(f"     could not restore {src}: {e}")
            shutil.rmtree(staged, ignore_errors=True)
            raise

        if not deployed:
            shutil.rmtree(staged, ignore_errors=True)
            log(f"  nothing left to import for '{group['name']}'")
            return None

        mod = {
            "id": f"{safe_dir_name(name)}-{int(datetime.now().timestamp())}",
            "name": name,
            "source": "(already in the game folder)",
            "staged": staged.name,
            "added": now_iso(),
            "installed": True,
            "enabled": True,
            "plan": plan,
            "deployed": deployed,
            "link_mode": "+".join(sorted(modes)) or "none",
        }
        self.mods.append(mod)
        self.save()
        log(f"  imported '{name}': {len(deployed)} file(s), still enabled")
        return mod

    def merge_mods(self, mods: list[dict], name: str, log) -> dict:
        """
        Fold several library entries into one. Staged files are moved into the
        first mod's folder; plans and deployed lists are combined. Nothing in
        the game folder moves, so enabled mods stay enabled.
        """
        target, rest = mods[0], mods[1:]
        tstage = STAGING_DIR / target["staged"]
        tstage.mkdir(parents=True, exist_ok=True)
        have_src = {e["src"] for e in target["plan"]}

        for m in rest:
            sstage = STAGING_DIR / m["staged"]
            if sstage.is_dir():
                for p in sorted(sstage.rglob("*")):
                    if not p.is_file():
                        continue
                    dest = tstage / p.relative_to(sstage)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.exists():
                        log(f"    '{p.relative_to(sstage).as_posix()}' already in "
                            f"'{target['name']}' - keeping the existing copy")
                        continue
                    shutil.move(str(p), str(dest))
                shutil.rmtree(sstage, ignore_errors=True)
            for e in m["plan"]:
                if e["src"] not in have_src:
                    target["plan"].append(e)
                    have_src.add(e["src"])
            for f in m.get("deployed", []):
                if f not in target["deployed"]:
                    target["deployed"].append(f)
            self.mods.remove(m)
            log(f"    merged in '{m['name']}'")

        target["plan"].sort(key=lambda e: e["src"].lower())
        target["deployed"].sort()
        target["name"] = self.unique_name(name) if name != target["name"] else name
        self.save()
        log(f"  '{target['name']}' now holds {len(target['deployed'])} deployed file(s)")
        return target

    def deploy(self, mod: dict, log) -> None:
        """Create hardlinks (or copies) in the game folder."""
        assert self.game_root
        staged = STAGING_DIR / mod["staged"]
        deployed: list[str] = []
        modes: set[str] = set()
        conflicts: list[str] = []

        prefix = self.order_prefix(mod)
        for entry in mod["plan"]:
            if entry["skip"] or not entry["dst"]:
                continue
            target = self.apply_order(entry["dst"], prefix)
            src = staged / entry["src"]
            dst = to_disk(self.game_root, target)
            if not src.exists():
                log(f"    MISSING in staging: {entry['src']}")
                continue

            other = self.owner_of(target, exclude_id=mod["id"])
            if other:
                conflicts.append(f"{target}  (owned by '{other['name']}')")
                continue
            if dst.exists() and target not in deployed:
                # never clobber a file this manager did not place
                conflicts.append(f"{target}  (file already exists - not overwritten)")
                continue

            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(src, dst)
                modes.add("hardlink")
            except OSError:
                shutil.copy2(src, dst)
                modes.add("copy")
            deployed.append(target)

        mod["deployed"] = deployed
        mod["installed"] = True
        mod["enabled"] = True
        mod["link_mode"] = "+".join(sorted(modes)) or "none"
        self.save()

        log(f"  deployed {len(deployed)} file(s) via {mod['link_mode']}")
        if conflicts:
            log(f"  !! {len(conflicts)} file(s) SKIPPED to avoid overwriting:")
            for c in conflicts:
                log(f"       {c}")

    def undeploy(self, mod: dict, log) -> None:
        assert self.game_root
        removed = 0
        for rel in list(mod.get("deployed", [])):
            p = to_disk(self.game_root, rel)
            try:
                if p.exists() or p.is_symlink():
                    p.unlink()
                    removed += 1
                prune_empty_dirs(p.parent, self.game_root, log=None)
            except OSError as e:
                log(f"    could not remove {rel}: {e}")
        mod["deployed"] = []
        mod["enabled"] = False
        self.save()
        log(f"  removed {removed} file(s) from the game folder")

    @staticmethod
    def _delete_archive(mod: dict, log) -> None:
        """
        Delete the archive a mod came from, but only when it lives in our own
        Archive folder - never touch a file you picked out of Downloads.
        """
        src = mod.get("source") or ""
        if not src or src.startswith("("):
            return
        p = Path(src)
        if not p.is_file() or not _is_under(p, ARCHIVE_DIR):
            return
        try:
            p.unlink()
            log(f"  deleted {p.name} from Archive")
        except OSError as e:
            log(f"  could not delete {p.name}: {e}")

    def forget(self, mod: dict, log) -> None:
        drop_art(mod)
        clear_assets(mod)
        self._delete_archive(mod, log)
        staged = STAGING_DIR / mod["staged"]
        if staged.exists():
            shutil.rmtree(staged, ignore_errors=True)
            log(f"  deleted staging copy of '{mod['name']}'")
        self.mods = [m for m in self.mods if m["id"] != mod["id"]]
        self.save()



# --------------------------------------------------------------------------- #
# mod artwork
# --------------------------------------------------------------------------- #

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
THUMB_DIR = DATA_DIR / "thumbs"
THUMB_W, THUMB_H = 320, 180          # cached at 16:9, drawn smaller

# Filenames that usually ARE the mod's preview picture...
PREVIEW_HINTS = re.compile(
    r"(preview|screenshot|thumb|cover|banner|splash|title|header|showcase|main)", re.I)
# ...and ones that definitely are not.
PREVIEW_JUNK = re.compile(
    r"(patreon|discord|ko-?fi|paypal|donate|logo|watermark|signature|qr)", re.I)


def find_thumbnail(staged: Path) -> Path | None:
    """Pick the most likely preview image shipped inside a mod archive."""
    best, best_score = None, 0
    if not staged.is_dir():
        return None
    for p in staged.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size < 1500:                        # spacers, bullet points, tiny icons
            continue
        score = 100
        if PREVIEW_HINTS.search(p.stem):
            score += 1000
        if p.parent == staged:                 # sitting at the top of the archive
            score += 400
        score += min(size // 2048, 400)        # bigger file, probably the real art
        depth = len(p.relative_to(staged).parts) - 1
        score -= depth * 60
        if PREVIEW_JUNK.search(p.stem):
            score -= 3000
        if score > best_score:
            best, best_score = p, score
    return best


def mod_kind(mod: dict) -> tuple[str, str]:
    """A short type badge and its colour, derived from where the files go."""
    if mod.get("readonly"):
        dests = " ".join(e.get("dst", "").lower()
                         for e in (mod.get("link_plan") or []))
        if "ue4ss" in dests:
            return "UE4SS", "#7857d2"
        if "logicmods" in dests:
            return "LogicMod", "#22a163"
        if "~mods" in dests:
            return "Pak", "#2f8fd8"
        names = " ".join(Path(f).suffix.lower() for f in mod.get("files", []))
        if ".pak" in names:
            return "Pak", "#2f8fd8"
        if ".lua" in names:
            return "UE4SS", "#7857d2"
        return "Workshop", "#1b6ec2"
    dests = " ".join(e["dst"].lower() for e in mod.get("plan", []) if e.get("dst"))
    if "ue4ss" in dests:
        return "UE4SS", "#7857d2"
    if "logicmods" in dests:
        return "LogicMod", "#22a163"
    if "win64/mods" in dests:
        return "DLL", "#cf6238"
    if "~mods" in dests or ".pak" in dests:
        return "Pak", "#2f8fd8"
    return "Mod", "#425468"


def mod_source(mod: dict) -> tuple[str, str]:
    """Where a mod came from, for the badge on its card."""
    if mod.get("readonly"):
        return "Steam Workshop", "#12558f"
    if (mod.get("nexus") or {}).get("mod_id"):
        return "Nexus", "#c2611f"
    if mod.get("ue4ss"):
        return "GitHub", "#4a4a58"
    return "Local", "#3f4c5c"


def thumb_cache_path(mod: dict) -> Path:
    return THUMB_DIR / f"{safe_dir_name(mod['id'])}.png"


def build_thumb(mod: dict) -> Path | None:
    """
    Make (or reuse) a cached 16:9 PNG for a mod. Returns None when the archive
    shipped no usable image. Needs Pillow to read jpg/webp and to resize.
    """
    cache = thumb_cache_path(mod)
    if cache.exists():
        return cache

    if mod.get("art"):                       # cover fetched from Nexus
        p = ART_DIR / mod["art"]
        if p.is_file():
            src = p
            return _render_thumb(src, cache)

    staged = STAGING_DIR / mod["staged"]
    src_rel = mod.get("thumb")
    src = (staged / src_rel) if src_rel else None
    if src is None or not src.is_file():
        found = find_thumbnail(staged)
        if not found:
            return None
        mod["thumb"] = found.relative_to(staged).as_posix()
        src = found
    return _render_thumb(src, cache)


def _render_thumb(src: Path, cache: Path) -> Path | None:
    try:
        from PIL import Image
    except Exception:
        return src if src.suffix.lower() == ".png" else None
    try:
        im = Image.open(src).convert("RGB")
        sw, sh = im.size
        scale = max(THUMB_W / sw, THUMB_H / sh)          # cover-crop, no letterbox
        im = im.resize((max(1, int(sw * scale)), max(1, int(sh * scale))),
                       Image.LANCZOS)
        left, top = (im.width - THUMB_W) // 2, (im.height - THUMB_H) // 2
        im = im.crop((left, top, left + THUMB_W, top + THUMB_H))
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        im.save(cache, "PNG", optimize=True)
        return cache
    except Exception:
        return None


# ---- card artwork: 16:9 crop, bottom gradient, rounded type pill ----------

CARD_ASPECT = 16 / 9
GRAD_RGB = (8, 15, 26)            # what the gradient fades to
GRAD_RGB_HEX = "#%02x%02x%02x" % GRAD_RGB
BAND_H = 34                       # solid strip at the bottom that holds the text
EMPTY_RGB = (16, 26, 42)          # tile for mods with no artwork


def _font(size: int, bold: bool = False):
    """Segoe UI on Windows, DejaVu elsewhere, PIL's built-in as a last resort."""
    from PIL import ImageFont
    names = (["segoeuib.ttf", "seguisb.ttf", "arialbd.ttf"] if bold
             else ["segoeui.ttf", "arial.ttf"])
    names += (["DejaVuSans-Bold.ttf"] if bold else ["DejaVuSans.ttf"])
    roots = [Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts",
             Path("/usr/share/fonts/truetype/dejavu"),
             Path("/usr/share/fonts/TTF")]
    for root in roots:
        for n in names:
            f = root / n
            if f.exists():
                try:
                    return ImageFont.truetype(str(f), size)
                except Exception:
                    pass
    try:
        return ImageFont.truetype(names[-1], size)
    except Exception:
        return ImageFont.load_default()


def compose_card(mod: dict, thumb: Path | None, w: int, h: int):
    """
    Build the finished card picture: cover-cropped art, a gradient that fades
    into a solid strip so overlaid text stays readable, and a rounded
    semi-transparent type pill in the corner. Returns a PIL RGB image.
    """
    from PIL import Image, ImageDraw

    if thumb and Path(thumb).is_file():
        try:
            im = Image.open(thumb).convert("RGB")
            sw, sh = im.size
            scale = max(w / sw, h / sh)                 # cover: fill, never letterbox
            im = im.resize((max(1, round(sw * scale)), max(1, round(sh * scale))),
                           Image.LANCZOS)
            left, top = (im.width - w) // 2, (im.height - h) // 2
            im = im.crop((left, top, left + w, top + h))
        except Exception:
            im = Image.new("RGB", (w, h), EMPTY_RGB)
    else:
        im = Image.new("RGB", (w, h), EMPTY_RGB)

    # a soft darkening toward the foot so the status pill always reads
    grad = Image.new("L", (1, h), 0)
    start = int(h * 0.55)
    for y in range(h):
        a = 0 if y <= start else int(190 * ((y - start) / max(1, h - start)) ** 1.5)
        grad.putpixel((0, y), a)
    im = Image.composite(Image.new("RGB", (w, h), GRAD_RGB), im, grad.resize((w, h)))

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    f = _font(11, bold=True)

    def pill(text, colour_hex, x, y, anchor_bottom=False):
        try:
            tw = int(d.textlength(text, font=f))
        except Exception:
            tw = len(text) * 7
        pad_x, ph = 8, 19
        top = (y - ph) if anchor_bottom else y
        rgb = tuple(int(colour_hex.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        box = (x, top, x + tw + pad_x * 2, top + ph)
        try:
            d.rounded_rectangle(box, radius=ph // 2, fill=rgb + (210,))
        except AttributeError:                          # very old Pillow
            d.rectangle(box, fill=rgb + (210,))
        d.text((x + pad_x, top + 3), text, font=f, fill=(255, 255, 255, 240))

    label, colour = mod_kind(mod)
    pill(label, colour, 8, 8)                            # type, top-left

    label, scol = mod_source(mod)
    pill(label, scol, 8, h - 8, anchor_bottom=True)      # source, bottom-left

    return Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB")


def clear_thumb(mod: dict) -> None:
    try:
        thumb_cache_path(mod).unlink(missing_ok=True)
    except OSError:
        pass



# --------------------------------------------------------------------------- #
# protecting the API key at rest
# --------------------------------------------------------------------------- #
#
# The Nexus key is a credential: anyone holding it can act as your account
# against the API. Storing it in plain text means it travels with any backup,
# cloud sync or copy of this folder.
#
# Windows DPAPI (CryptProtectData) encrypts it against your Windows user
# account on this machine, so the stored bytes are useless anywhere else. No
# password to remember and no dependencies - it's a ctypes call into crypt32.
#
# What this does NOT protect against: malware already running as you, which can
# simply ask DPAPI to decrypt it too. It defends against the file leaving this
# machine or being read by another local account - which is how keys actually
# get exposed in practice. The key is revocable on Nexus either way.

DPAPI_PREFIX = "dpapi:"          # marks a value as encrypted in config.json


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32),
                ("pbData", ctypes.POINTER(ctypes.c_char))]

    def raw(self) -> bytes:
        return ctypes.string_at(self.pbData, self.cbData)


def _dpapi_available() -> bool:
    return sys.platform.startswith("win")


def _blob(data: bytes) -> _Blob:
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def protect_secret(text: str) -> str:
    """Plain text -> 'dpapi:<base64>'. Returns the input unchanged elsewhere."""
    if not text or not _dpapi_available() or text.startswith(DPAPI_PREFIX):
        return text
    try:
        crypt32 = ctypes.windll.crypt32
        out = _Blob()
        ok = crypt32.CryptProtectData(
            ctypes.byref(_blob(text.encode("utf-8"))),
            "PalModManager Nexus API key", None, None, None, 0, ctypes.byref(out))
        if not ok:
            return text
        try:
            return DPAPI_PREFIX + base64.b64encode(out.raw()).decode("ascii")
        finally:
            ctypes.windll.kernel32.LocalFree(out.pbData)
    except Exception:
        return text                      # never lose the key over this


def unprotect_secret(value: str) -> str:
    """'dpapi:<base64>' -> plain text. Plain values pass straight through."""
    if not value or not value.startswith(DPAPI_PREFIX):
        return value
    if not _dpapi_available():
        return ""                        # encrypted elsewhere: unreadable here
    try:
        raw = base64.b64decode(value[len(DPAPI_PREFIX):])
        crypt32 = ctypes.windll.crypt32
        out = _Blob()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(_blob(raw)), None, None, None, None, 0, ctypes.byref(out))
        if not ok:
            return ""
        try:
            return out.raw().decode("utf-8", "replace")
        finally:
            ctypes.windll.kernel32.LocalFree(out.pbData)
    except Exception:
        return ""


def secret_is_protected(value: str) -> bool:
    return bool(value) and value.startswith(DPAPI_PREFIX)


# --------------------------------------------------------------------------- #
# Nexus Mods integration
# --------------------------------------------------------------------------- #
#
# We do NOT scrape or automate the Nexus website. We use the route Nexus built
# for mod managers:
#
#   1. PalModManager registers itself as the handler for  nxm://  links.
#   2. You browse Nexus in your normal browser and press "Mod Manager Download".
#   3. Windows hands us an nxm:// URL containing a short-lived download token.
#   4. We ask the official API for the real download URL, fetch the file into
#      Archive\, and pull the mod's own name, version and thumbnail from the API.
#
# This needs a personal API key, free from your Nexus account settings under
# "API Keys". It is stored locally in data\config.json - treat it like a
# password and don't share it or commit it anywhere.

NEXUS_API = "https://api.nexusmods.com/v1"
NEXUS_SITE = "https://www.nexusmods.com/palworld"
# where you actually get a key. Nexus moved this to the new settings app; the
# old URL still exists but 404s for some accounts, so it's the fallback.
NEXUS_API_KEYS = "https://next.nexusmods.com/settings/api-keys"
NEXUS_API_KEYS_LEGACY = "https://www.nexusmods.com/users/myaccount?tab=api"
# NOTE: users/validate.json returns a field called "profile_url", but it is the
# account's avatar image, not the profile page. The page is built from user_id.
NEXUS_PROFILE = "https://www.nexusmods.com/users/{}"
NEXUS_GAME_FALLBACK = "palworld"
IPC_HOST, IPC_PORT = "127.0.0.1", 51789      # hand nxm links to a running copy


def parse_nxm(url: str) -> dict:
    """nxm://palworld/mods/123/files/456?key=abc&expires=169... -> dict"""
    u = urllib.parse.urlparse(url)
    if u.scheme.lower() != "nxm":
        raise ValueError(f"not an nxm link: {url}")
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 4 or parts[0].lower() != "mods" or parts[2].lower() != "files":
        raise ValueError(f"unexpected nxm link shape: {url}")
    q = urllib.parse.parse_qs(u.query)
    one = lambda k: (q.get(k) or [None])[0]
    return {
        "game": (u.netloc or NEXUS_GAME_FALLBACK).lower(),
        "mod_id": int(parts[1]),
        "file_id": int(parts[3]),
        "key": one("key"),
        "expires": one("expires"),
        "user_id": one("user_id"),
    }


class NexusError(RuntimeError):
    pass


class NexusClient:
    """Thin wrapper over the documented v1 API. stdlib only, no requests."""

    def __init__(self, api_key: str, base: str = None) -> None:
        self.api_key = (api_key or "").strip()
        self.base = (base or NEXUS_API).rstrip("/")

    def _headers(self) -> dict:
        return {
            "apikey": self.api_key,
            "Accept": "application/json",
            "Application-Name": APP_NAME,
            "Application-Version": APP_VERSION,
            "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        }

    def _get(self, path: str, params: dict | None = None) -> object:
        if not self.api_key:
            raise NexusError("No Nexus API key set. Open Nexus... and paste one in.")
        url = f"{self.base}/{path.lstrip('/')}"
        if params:
            clean = {k: v for k, v in params.items() if v not in (None, "")}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read().decode("utf-8", "replace")).get("message", "")
            except Exception:
                pass
            if e.code in (401, 403):
                raise NexusError(f"Nexus rejected the API key ({e.code}). {detail}") from e
            if e.code == 404:
                raise NexusError(f"Not found on Nexus ({e.code}). {detail}") from e
            if e.code == 429:
                raise NexusError("Nexus rate limit reached - wait a while.") from e
            raise NexusError(f"Nexus API error {e.code}. {detail}") from e
        except urllib.error.URLError as e:
            raise NexusError(f"Could not reach Nexus: {e.reason}") from e

    def validate(self) -> dict:
        return self._get("users/validate.json")

    def mod_info(self, game: str, mod_id: int) -> dict:
        return self._get(f"games/{game}/mods/{mod_id}.json")

    def file_info(self, game: str, mod_id: int, file_id: int) -> dict:
        return self._get(f"games/{game}/mods/{mod_id}/files/{file_id}.json")

    def mod_files(self, game: str, mod_id: int) -> dict:
        return self._get(f"games/{game}/mods/{mod_id}/files.json")

    def latest_main_file(self, game: str, mod_id: int) -> dict | None:
        """The newest file in the MAIN category (falling back to any file)."""
        files = (self.mod_files(game, mod_id) or {}).get("files") or []
        live = [f for f in files
                if str(f.get("category_name") or "").upper() not in
                ("OLD_VERSION", "ARCHIVED", "DELETED") and f.get("category_name")]
        mains = [f for f in live
                 if str(f.get("category_name")).upper() == "MAIN"] or live or files
        if not mains:
            return None
        return max(mains, key=lambda f: (f.get("uploaded_timestamp") or 0,
                                         f.get("file_id") or 0))

    def download_link(self, game: str, mod_id: int, file_id: int,
                      key: str | None = None, expires: str | None = None) -> str:
        """
        With key+expires (as supplied by the nxm link) this works for free
        accounts too; without them Nexus only answers for premium members.
        """
        data = self._get(f"games/{game}/mods/{mod_id}/files/{file_id}/download_link.json",
                         {"key": key, "expires": expires})
        if isinstance(data, list) and data:
            return data[0].get("URI") or data[0].get("uri")
        raise NexusError("Nexus returned no download URL for that file.")


# Characters already legal in each URL component. Anything else - notably the
# spaces Nexus leaves in CDN filenames - gets percent-encoded. Existing %XX
# escapes are preserved because '%' is in the safe set.
_SAFE_PATH = "/:@!$&'()*+,;=~-._%"
_SAFE_QUERY = "/?:@!$&'()*+,;=~-._%"


def sanitize_url(url: str) -> str:
    """
    Make a URL safe for urllib. Nexus hands back links like
    '/cdn/.../Some Mod Name-1369-1-0.rar?expires=...' with real spaces in them,
    which urllib rejects outright as control characters.
    """
    parts = urllib.parse.urlsplit(url.strip())
    return urllib.parse.urlunsplit((
        parts.scheme,
        parts.netloc,
        urllib.parse.quote(parts.path, safe=_SAFE_PATH),
        urllib.parse.quote(parts.query, safe=_SAFE_QUERY),
        urllib.parse.quote(parts.fragment, safe=_SAFE_QUERY),
    ))


def download_to(url: str, dest: Path, log=None, chunk: int = 256 * 1024) -> Path:
    """Stream a URL to disk via a .part file so a failure leaves no half-file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(sanitize_url(url),
                                 headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last = -1
        with open(part, "wb") as f:
            while True:
                buf = r.read(chunk)
                if not buf:
                    break
                f.write(buf)
                done += len(buf)
                if log and total:
                    pct = done * 100 // total
                    if pct >= last + 10:
                        last = pct
                        log(f"    {pct}%  ({human_size(done)} of {human_size(total)})")
    if dest.exists():
        dest.unlink()
    part.rename(dest)
    return dest


# ---- artwork supplied by the API ------------------------------------------

ART_DIR = DATA_DIR / "art"


def store_art(mod: dict, data: bytes, suffix: str) -> None:
    ART_DIR.mkdir(parents=True, exist_ok=True)
    stem = safe_dir_name(mod["id"])
    for old in ART_DIR.glob(stem + ".*"):
        try:
            old.unlink()
        except OSError:
            pass
    dest = ART_DIR / (stem + (suffix if suffix in IMAGE_EXTS else ".png"))
    dest.write_bytes(data)
    mod["art"] = dest.name
    clear_thumb(mod)


def drop_art(mod: dict) -> None:
    name = mod.pop("art", None)
    if name:
        try:
            (ART_DIR / name).unlink(missing_ok=True)
        except OSError:
            pass
    clear_thumb(mod)


# ---- nxm:// protocol registration (Windows) --------------------------------

def launcher_command() -> str:
    """The command Windows should run for an nxm:// link."""
    if FROZEN:
        return f'"{sys.executable}" "%1"'
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    return f'"{exe}" "{Path(__file__).resolve()}" "%1"'


def nxm_registered() -> str | None:
    if not sys.platform.startswith("win"):
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Classes\nxm\shell\open\command") as k:
            return winreg.QueryValueEx(k, "")[0]
    except OSError:
        return None


def register_nxm() -> str:
    if not sys.platform.startswith("win"):
        raise RuntimeError("nxm:// registration is Windows-only.")
    import winreg
    cmd = launcher_command()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\nxm") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:NXM Protocol")
        winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
    icon = sys.executable if FROZEN else str(asset_path("icon.ico") or sys.executable)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                          r"Software\Classes\nxm\DefaultIcon") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, f'"{icon}",0')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                          r"Software\Classes\nxm\shell\open\command") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
    return cmd


def unregister_nxm() -> None:
    if not sys.platform.startswith("win"):
        return
    import winreg
    for sub in (r"Software\Classes\nxm\shell\open\command",
                r"Software\Classes\nxm\shell\open",
                r"Software\Classes\nxm\shell",
                r"Software\Classes\nxm\DefaultIcon",
                r"Software\Classes\nxm"):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
        except OSError:
            pass


# ---- handing a link to an already-running copy -----------------------------

def send_to_running(url: str) -> bool:
    try:
        with socket.create_connection((IPC_HOST, IPC_PORT), timeout=1.0) as s:
            s.sendall(url.encode("utf-8"))
        return True
    except OSError:
        return False


def start_ipc_server(on_url) -> socket.socket | None:
    """Listen for nxm links forwarded by a second instance."""
    try:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((IPC_HOST, IPC_PORT))
        srv.listen(4)
    except OSError:
        return None

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                try:
                    data = conn.recv(4096).decode("utf-8", "replace").strip()
                except OSError:
                    continue
            if data:
                on_url(data)

    threading.Thread(target=loop, daemon=True).start()
    return srv


# --------------------------------------------------------------------------- #
# theme
# --------------------------------------------------------------------------- #

C_PANEL      = "#111d2f"
C_PANEL_HI   = "#1a2b44"
C_BORDER     = "#31527f"
C_TEXT       = "#e9f2fc"
C_MUTED      = "#9db3cf"
C_WHITE      = "#ffffff"
C_INK        = "#16202e"
C_LOG_BG     = "#0b1421"
C_LOG_FG     = "#bcd3ee"
C_ACCENT     = "#4fb3f0"

# button palette: (normal, hover, disabled)
BTN_COLORS = {
    "blue":   ("#2f8fd8", "#4aa5e8", "#2a4361"),
    "navy":   ("#2477b8", "#3a8fd0", "#27405c"),
    "green":  ("#22a163", "#2fbc78", "#254a3b"),
    "teal":   ("#1a9c93", "#26b6ac", "#22474a"),
    "amber":  ("#cf8a1c", "#e6a132", "#4a3a1e"),
    "orange": ("#cf6238", "#e57a4e", "#4a3026"),
    "red":    ("#bf443e", "#d65a53", "#472628"),
    "violet": ("#7857d2", "#8f70e4", "#332a55"),
    "slate":  ("#425468", "#566b83", "#2a343f"),
}

FONT_UI    = ("Segoe UI", 9)
FONT_BOLD  = ("Segoe UI", 9, "bold")
FONT_TITLE = ("Segoe UI Semibold", 15)
FONT_SUB   = ("Segoe UI", 8)
FONT_MONO  = ("Consolas", 9)


class ColorButton(tk.Button):
    """Flat, coloured button with a hover state."""

    def __init__(self, master, text, command, colour="slate", width=None, **kw):
        self.c_normal, self.c_hover, self.c_disabled = BTN_COLORS[colour]
        super().__init__(
            master, text=text, command=command,
            bg=self.c_normal, fg=C_WHITE,
            activebackground=self.c_hover, activeforeground=C_WHITE,
            disabledforeground="#7d8ea3",
            relief="flat", bd=0, highlightthickness=0,
            font=FONT_BOLD, cursor="hand2",
            padx=10, pady=5, **({"width": width} if width else {}), **kw,
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def _on_enter(self, _=None):
        if str(self["state"]) != "disabled":
            self.configure(bg=self.c_hover)

    def _on_leave(self, _=None):
        if str(self["state"]) != "disabled":
            self.configure(bg=self.c_normal)

    def set_enabled(self, enabled: bool) -> None:
        if enabled:
            self.configure(state="normal", bg=self.c_normal, cursor="hand2")
        else:
            self.configure(state="disabled", bg=self.c_disabled, cursor="")


class ImageButton(tk.Button):
    """A toolbar button that is a picture - the Nexus and Workshop logos."""

    def __init__(self, master, asset: str, command, tooltip: str = "", **kw):
        self.images = {}
        for suffix, key in (("", "normal"), ("_hover", "hover"), ("_off", "off")):
            p = asset_path(f"{asset}{suffix}.png")
            if p:
                try:
                    self.images[key] = tk.PhotoImage(file=str(p))
                except Exception:
                    pass
        if "normal" not in self.images:
            raise FileNotFoundError(asset)
        super().__init__(master, image=self.images["normal"], command=command,
                         bg=C_PANEL, activebackground=C_PANEL, bd=0,
                         relief="flat", highlightthickness=0, cursor="hand2",
                         padx=0, pady=0, **kw)
        self.tooltip = tooltip
        self.bind("<Enter>", lambda e: self._swap("hover"))
        self.bind("<Leave>", lambda e: self._swap("normal"))

    def _swap(self, key: str) -> None:
        if str(self["state"]) == "disabled":
            return
        self.configure(image=self.images.get(key, self.images["normal"]))

    def set_enabled(self, enabled: bool) -> None:
        self.configure(state="normal" if enabled else "disabled",
                       cursor="hand2" if enabled else "",
                       image=self.images.get("normal" if enabled else "off",
                                             self.images["normal"]))


class MenuButton(tk.Menubutton):
    """Dropdown styled to match ColorButton, for actions that don't earn a slot."""

    def __init__(self, master, text, items, colour="slate", **kw):
        self.c_normal, self.c_hover, self.c_disabled = BTN_COLORS[colour]
        super().__init__(
            master, text=text + "  \u25be",
            bg=self.c_normal, fg=C_WHITE,
            activebackground=self.c_hover, activeforeground=C_WHITE,
            disabledforeground="#7d8ea3",
            relief="flat", bd=0, highlightthickness=0,
            font=FONT_BOLD, cursor="hand2", padx=10, pady=5, **kw)
        self.menu = tk.Menu(self, tearoff=0, bg=C_PANEL_HI, fg=C_TEXT,
                            activebackground="#2f8fd8", activeforeground=C_WHITE,
                            bd=0, font=FONT_UI)
        self._dynamic: list[tuple[int, object]] = []
        index = 0
        for entry in items:
            if entry is None:
                self.menu.add_separator()
            else:
                label, cmd = entry
                if callable(label):
                    self.menu.add_command(label=label(), command=cmd)
                    self._dynamic.append((index, label))
                else:
                    self.menu.add_command(label=label, command=cmd)
            index += 1
        if self._dynamic:
            self.menu.configure(postcommand=self._refresh_labels)
        self.configure(menu=self.menu)
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))

    def _refresh_labels(self) -> None:
        """Keep entries whose text reflects current state up to date."""
        for index, label in self._dynamic:
            try:
                self.menu.entryconfigure(index, label=label())
            except tk.TclError:
                pass

    def _hover(self, on: bool) -> None:
        if str(self["state"]) != "disabled":
            self.configure(bg=self.c_hover if on else self.c_normal)

    def set_enabled(self, enabled: bool) -> None:
        self.configure(state="normal" if enabled else "disabled",
                       bg=self.c_normal if enabled else self.c_disabled,
                       cursor="hand2" if enabled else "")


def make_card(parent, title: str, accent: str = C_ACCENT):
    """A bordered panel with a small caption bar. Returns (card, body)."""
    card = tk.Frame(parent, bg=C_PANEL, highlightbackground=C_BORDER,
                    highlightcolor=C_BORDER, highlightthickness=1)
    cap = tk.Frame(card, bg=C_PANEL_HI, height=24)
    cap.pack(fill="x", side="top")
    tk.Frame(cap, bg=accent, width=3, height=14).place(x=8, y=5)
    tk.Label(cap, text=title, bg=C_PANEL_HI, fg=C_TEXT,
             font=FONT_BOLD).place(x=18, y=3)
    body = tk.Frame(card, bg=C_PANEL)
    body.pack(fill="both", expand=True, padx=1, pady=(1, 1))
    return card, body


def apply_ttk_theme(root: tk.Tk) -> None:
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    style.configure("Pal.Treeview",
                    background=C_WHITE, fieldbackground=C_WHITE, foreground=C_INK,
                    rowheight=25, borderwidth=0, font=FONT_UI)
    style.map("Pal.Treeview",
              background=[("selected", "#2f8fd8")],
              foreground=[("selected", C_WHITE)])
    style.configure("Pal.Treeview.Heading",
                    background=C_PANEL_HI, foreground=C_TEXT,
                    relief="flat", borderwidth=0, font=FONT_BOLD, padding=(6, 5))
    style.map("Pal.Treeview.Heading", background=[("active", "#27395a")])

    style.configure("Pal.Vertical.TScrollbar",
                    background=C_PANEL_HI, troughcolor=C_PANEL,
                    bordercolor=C_PANEL, arrowcolor=C_MUTED,
                    darkcolor=C_PANEL_HI, lightcolor=C_PANEL_HI, width=12)
    style.map("Pal.Vertical.TScrollbar", background=[("active", C_BORDER)])
    style.configure("Pal.Horizontal.TScrollbar",
                    background=C_PANEL_HI, troughcolor=C_PANEL,
                    bordercolor=C_PANEL, arrowcolor=C_MUTED,
                    darkcolor=C_PANEL_HI, lightcolor=C_PANEL_HI)

    style.configure("Pal.TCombobox",
                    fieldbackground=C_WHITE, background=C_PANEL_HI,
                    foreground=C_INK, arrowcolor=C_TEXT, borderwidth=0)



class ModGrid(tk.Frame):
    """
    A scrollable wall of mod cards. Tkinter has no flow layout, so cards are
    grid()ed into an inner frame and re-columned whenever the width changes.
    """

    CARD_W, IMG_H, TEXT_H, GAP = 240, 135, 46, 10   # image is exactly 16:9
    CARD_H = IMG_H + TEXT_H

    def __init__(self, parent, app: "App") -> None:
        super().__init__(parent, bg=C_PANEL)
        self.app = app
        self.cards: dict[str, dict] = {}      # mod id -> widgets
        self.photos: dict[str, object] = {}   # keep PhotoImage refs alive
        self.order: list[str] = []
        self.cols = 0
        self._job = None

        self.canvas = tk.Canvas(self, bg=C_PANEL, highlightthickness=0, bd=0)
        self.vs = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview,
                                style="Pal.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=self.vs.set)
        self.vs.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.scrollable = False
        self.inner = tk.Frame(self.canvas, bg=C_PANEL)
        self.win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self._schedule_sync())
        self.canvas.bind("<Configure>", self._on_configure)
        for w in (self.canvas, self.inner):
            w.bind("<MouseWheel>", self._on_wheel)
            w.bind("<Button-4>", self._on_wheel)
            w.bind("<Button-5>", self._on_wheel)

        self.empty = tk.Label(self.inner, bg=C_PANEL, fg=C_MUTED, font=FONT_UI,
                              text="No mods yet - drop an archive on this window.")

    # ---- scrolling / layout ---------------------------------------------
    def _on_wheel(self, event):
        if not self.scrollable:            # nothing to scroll to
            return "break"
        delta = 1 if getattr(event, "num", 0) == 5 else -1 if getattr(event, "num", 0) == 4 \
            else (-1 if event.delta > 0 else 1)
        self.canvas.yview_scroll(delta * 2, "units")

    def _schedule_sync(self) -> None:
        """Coalesce the flurry of <Configure> events a relayout produces."""
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
        self._job = self.after(30, self._sync_scroll)

    def _sync_scroll(self) -> None:
        """
        Keep the scroll region honest: exactly the content, but never smaller
        than the viewport. Stretching the inner frame to the full canvas height
        also pins the cards to the top instead of letting them float.
        """
        self._job = None
        if not self.canvas.winfo_exists():
            return
        self.inner.update_idletasks()
        view_h = max(self.canvas.winfo_height(), 1)
        view_w = max(self.canvas.winfo_width(), 1)
        need_h = max(self.inner.winfo_reqheight(), 1)

        self.canvas.itemconfigure(self.win, width=view_w, height=max(need_h, view_h))
        self.canvas.configure(scrollregion=(0, 0, view_w, max(need_h, view_h)))

        self.scrollable = need_h > view_h
        if self.scrollable:
            if not self.vs.winfo_ismapped():
                self.vs.pack(side="right", fill="y", before=self.canvas)
        else:
            if self.vs.winfo_ismapped():
                self.vs.pack_forget()
            self.canvas.yview_moveto(0)

    def _on_configure(self, event):
        cols = max(1, (event.width - self.GAP) // (self.CARD_W + self.GAP))
        if cols != self.cols:
            self.cols = cols
            self._reflow()
        self._schedule_sync()

    def _reflow(self):
        for i, mid in enumerate(self.order):
            card = self.cards.get(mid)
            if card:
                card["frame"].grid(row=i // self.cols, column=i % self.cols,
                                   padx=self.GAP // 2, pady=self.GAP // 2,
                                   sticky="nw")
        # any unused columns from a wider layout must not hold space open
        for c in range(self.cols, 12):
            try:
                self.inner.grid_columnconfigure(c, minsize=0, weight=0)
            except tk.TclError:
                pass
        self._schedule_sync()

    # ---- building --------------------------------------------------------
    def rebuild(self, mods: list[dict]) -> None:
        for c in self.cards.values():
            c["frame"].destroy()
        self.cards.clear()
        self.order = []
        self.empty.grid_forget()

        if not mods:
            self.empty.grid(row=0, column=0, padx=16, pady=16, sticky="nw")
            self.canvas.yview_moveto(0)
            self._schedule_sync()
            return

        for mod in mods:
            self.order.append(mod["id"])
            self.cards[mod["id"]] = self._make_card(mod)
        if self.cols == 0:
            self.cols = max(1, (self.canvas.winfo_width() - self.GAP)
                            // (self.CARD_W + self.GAP))
        self.canvas.yview_moveto(0)      # a fresh list always starts at the top
        self._reflow()
        self._load_images(list(mods))

    def _make_card(self, mod: dict) -> dict:
        if mod.get("readonly"):
            state, colour = "Steam Workshop", "#6fbaf0"
            n = len(mod.get("files", []))
        else:
            state, colour = (("Enabled", "#6fe0a4") if mod["enabled"] else
                             ("Disabled", "#ffc861") if mod["installed"] else
                             ("Not installed", "#9db3cf"))
            n = len([p for p in mod["plan"] if not p["skip"]])
        version = (mod.get("nexus") or {}).get("version") or ""

        f = tk.Frame(self.inner, bg=C_PANEL_HI, width=self.CARD_W, height=self.CARD_H,
                     highlightbackground=C_BORDER, highlightthickness=1)
        f.grid_propagate(False)

        art = tk.Label(f, bg="#0a121e", bd=0, highlightthickness=0)
        art.place(x=0, y=0, width=self.CARD_W, height=self.IMG_H)

        ty = self.IMG_H + 6
        name = tk.Label(f, text=mod["name"], bg=C_PANEL_HI, fg=C_TEXT,
                        font=("Segoe UI", 9, "bold"), anchor="w")
        name.place(x=9, y=ty, width=self.CARD_W - 70, height=16)

        ver = tk.Label(f, text=version, bg=C_PANEL_HI, fg=C_MUTED,
                       font=("Segoe UI", 8), anchor="e")
        ver.place(x=self.CARD_W - 66, y=ty, width=57, height=16)

        sub = tk.Label(f, text=f"\u25cf  {state}   \u2022   {n} file(s)",
                       bg=C_PANEL_HI, fg=colour, font=("Segoe UI", 8), anchor="w")
        sub.place(x=9, y=ty + 18, width=self.CARD_W - 18, height=14)

        widgets = [f, art, name, ver, sub]
        for w in widgets:
            w.bind("<Button-1>", lambda e, m=mod: self._click(m, e))
            w.bind("<Double-1>", lambda e, m=mod: self._double(m))
            w.bind("<Button-3>", lambda e, m=mod: self.app.context_menu(e, m))
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                w.bind(seq, self._on_wheel)
        return {"frame": f, "art": art, "widgets": widgets, "mod": mod}

    # ---- thumbnails (built off-thread, applied on the main thread) -------
    def _load_images(self, mods: list[dict]) -> None:
        def worker():
            found = False
            for mod in mods:
                try:
                    path = build_thumb(mod)
                except Exception:
                    path = None
                found = found or bool(path)
                try:
                    img = compose_card(mod, path, self.CARD_W, self.IMG_H)
                except Exception:
                    continue
                self.after(0, lambda m=mod, i=img: self._apply_image(m, i))
            if found:
                self.after(0, self.app.lib.save)   # persist any thumb paths found
        threading.Thread(target=worker, daemon=True).start()

    def _apply_image(self, mod: dict, image) -> None:
        card = self.cards.get(mod["id"])
        if not card:
            return
        try:
            from PIL import ImageTk
            photo = ImageTk.PhotoImage(image)
        except Exception:
            return
        self.photos[mod["id"]] = photo
        try:
            card["art"].configure(image=photo)
            card["art"].lower()          # keep the text labels on top
        except tk.TclError:
            pass

    # ---- selection -------------------------------------------------------
    def _click(self, mod: dict, event) -> None:
        additive = bool(event.state & 0x0004) or bool(event.state & 0x0001)  # Ctrl/Shift
        tree = self.app.tree
        if additive and mod["id"] in tree.selection():
            tree.selection_remove(mod["id"])
        elif additive:
            tree.selection_add(mod["id"])
        else:
            tree.selection_set(mod["id"])
        self.highlight(tree.selection())

    def _double(self, mod: dict) -> None:
        self.app.tree.selection_set(mod["id"])
        self.app.rename_selected()

    def highlight(self, ids) -> None:
        chosen = set(ids)
        for mid, card in self.cards.items():
            on = mid in chosen
            card["frame"].configure(
                highlightbackground="#4fb3f0" if on else C_BORDER,
                highlightthickness=2 if on else 1,
                bg="#22344f" if on else C_PANEL_HI)
            for w in card["widgets"][3:]:
                try:
                    w.configure(bg="#22344f" if on else C_PANEL_HI)
                except tk.TclError:
                    pass


class App(tk.Frame):

    PAD = 12
    HEADER_H = 52
    ROW_H = 34
    BTN_H = 78
    LOG_H = 148
    STATUS_H = 26

    def __init__(self, master: tk.Tk) -> None:
        super().__init__(master, bg=C_PANEL)
        self.master = master
        self.lib = Library()
        self.log_q: queue.Queue[str] = queue.Queue()
        self.busy = False
        self._bg_src = None      # PIL image if Pillow is available
        self._bg_photo = None    # tk.PhotoImage currently drawn
        self._bg_item = None
        self._last_size = (0, 0)
        self._resize_job = None
        self.pending_meta: dict[str, dict] = {}
        self.pending_update: dict[int, str] = {}   # nexus mod_id -> our mod id
        self._ipc = None
        self._last_save_backup = 0.0
        self._ws_sig = None

        master.title(f"{APP_NAME} {APP_VERSION}  -  Palworld")
        master.geometry("1120x720")
        master.minsize(940, 600)
        master.configure(bg=C_PANEL)
        apply_ttk_theme(master)
        self._set_icon()

        self.pack(fill="both", expand=True)
        self._build_ui()
        self._poll_log()
        self.refresh_list()
        self._try_enable_dnd()

        for d in (ARCHIVE_DIR, STAGING_DIR, DATA_DIR):
            d.mkdir(parents=True, exist_ok=True)
        migrate_inbox()

        if not self.lib.valid_game_root():
            self.log("Set your Palworld folder first (Browse... at the top).")
        else:
            self.log(f"Game folder: {self.lib.game_root}")
            self.log(f"Drop archives into: {ARCHIVE_DIR}   then press 'Scan Archive'.")
        self.after(200, self._report_archive_support)
        self.after(400, self._report_platform)
        self.after(600, self._load_workshop)
        self.after(900, lambda: self.check_nexus_connection(announce=True))

    def _fetch_workshop_meta(self) -> None:
        """Titles and preview images from Steam, off the UI thread."""
        ids = [m["workshop_id"] for m in self.lib.workshop]
        if not ids:
            return

        def work():
            before = load_workshop_meta()
            meta = refresh_workshop_meta(ids, self.log)
            if meta != before:
                self.after(0, self._apply_workshop_meta)

        threading.Thread(target=work, daemon=True).start()

    def _apply_workshop_meta(self) -> None:
        self.lib.refresh_workshop()
        self.refresh_list()

    def auto_link_workshop(self, quiet: bool = False) -> int:
        """
        Link any Workshop UE4SS mod that isn't linked, and repair links Steam
        has broken by updating an item. Hardlinks are instant, so this is cheap
        enough to run whenever the workshop folder changes.
        """
        if not self.lib.auto_link_workshop or not self.lib.valid_game_root():
            return 0
        done = 0
        for m in self.lib.workshop:
            if not m.get("linkable"):
                continue
            if not m.get("linked"):
                self.log(f"Auto-linking '{m['name']}' into UE4SS ...")
                self.lib.link_workshop(m, self.log)
                done += 1
            elif self.lib.link_is_stale(m):
                self.log(f"'{m['name']}' changed in Steam - relinking ...")
                self.lib.unlink_workshop(m, lambda *_: None)
                self.lib.link_workshop(m, self.log)
                done += 1
        if done:
            self.lib.refresh_workshop()
            if not quiet:
                self.log(f"{done} Workshop mod(s) linked - restart Palworld to "
                         f"load them.")
        return done

    def _load_workshop(self) -> None:
        """First scan, then keep watching so subscribing/unsubscribing shows up."""
        self._ws_sig = workshop_signature(self.lib.game_root)
        self.lib.refresh_workshop(self.log)
        if self.lib.workshop:
            self.auto_link_workshop()
            self.refresh_list()
            self._fetch_workshop_meta()
        self.master.bind("<FocusIn>", lambda e: self._check_workshop(), add="+")
        self._poll_workshop()

    def _poll_workshop(self) -> None:
        self._check_workshop()
        self.after(WORKSHOP_POLL_MS, self._poll_workshop)

    def _check_workshop(self) -> None:
        """Re-read only when the set of subscribed items has actually changed."""
        if self.busy or not self.lib.valid_game_root():
            return
        sig = workshop_signature(self.lib.game_root)
        if sig == getattr(self, "_ws_sig", None):
            return
        before = {m["workshop_id"]: m["name"] for m in self.lib.workshop}
        self._ws_sig = sig
        self.lib.refresh_workshop()
        after = {m["workshop_id"]: m["name"] for m in self.lib.workshop}

        for wid, name in after.items():
            if wid not in before:
                self.log(f"Steam Workshop: subscribed to '{name}'")
        for wid, name in before.items():
            if wid not in after:
                self.log(f"Steam Workshop: '{name}' is gone (unsubscribed)")
        for wid, name in after.items():
            if wid in before and before[wid] != name:
                self.log(f"Steam Workshop: '{before[wid]}' updated")
        self.auto_link_workshop()        # new or updated items get bridged
        self.refresh_list()
        self._fetch_workshop_meta()      # new subscriptions need their artwork

    def _report_platform(self) -> None:
        if not self.lib.valid_game_root():
            return
        if not is_gamepass(self.lib.game_root):
            return
        self.log("!! Game Pass / Microsoft Store install detected "
                 f"(Pal\\Binaries\\{GAMEPASS_BIN}).")
        self.log("    Pak mods (~mods, LogicMods) install normally.")
        self.log("    UE4SS and other DLL mods are aimed at the right folder, but "
                 "UE4SS itself is unreliable on this build of the game.")
        self.log("    If installs fail with a permission error, run "
                 "PalModManager as administrator.")

    def _report_archive_support(self) -> None:
        self.log(f"Archive support: {support_summary()}")
        b = detect_backends()
        if not (b["7z"] or b["unrar"] or b["bsdtar"] or b["rarfile"]):
            self.log("!! No .rar unpacker found. Install 7-Zip (www.7-zip.org) or "
                     "WinRAR, then press Recheck.")

    # ---- chrome ----------------------------------------------------------
    def _set_icon(self) -> None:
        for name in ("icon.png", "icon_64.png"):
            p = asset_path(name)
            if p:
                try:
                    self._icon = tk.PhotoImage(file=str(p))
                    self.master.iconphoto(True, self._icon)
                    return
                except Exception:
                    pass

    def _load_background(self) -> None:
        path = asset_path("background.png")
        if path is None:
            return
        try:
            from PIL import Image, ImageTk  # noqa: F401
            from PIL import Image as _Image
            self._bg_src = _Image.open(path).convert("RGB")
        except Exception:
            self._bg_src = None
            try:
                self._bg_photo = tk.PhotoImage(file=str(path))
            except Exception:
                self._bg_photo = None

    def _draw_background(self, w: int, h: int) -> None:
        if self._bg_src is not None:
            from PIL import Image, ImageTk
            sw, sh = self._bg_src.size
            scale = max(w / sw, h / sh)
            img = self._bg_src.resize((max(1, int(sw * scale)), max(1, int(sh * scale))),
                                      Image.LANCZOS)
            left = (img.width - w) // 2
            top = (img.height - h) // 2
            img = img.crop((left, top, left + w, top + h))
            self._bg_photo = ImageTk.PhotoImage(img)
        if self._bg_photo is None:
            return
        if self._bg_item is None:
            self._bg_item = self.canvas.create_image(0, 0, anchor="nw",
                                                     image=self._bg_photo)
        else:
            self.canvas.itemconfigure(self._bg_item, image=self._bg_photo)
        self.canvas.tag_lower(self._bg_item)

    # ---- layout ----------------------------------------------------------
    def _build_ui(self) -> None:
        self.canvas = tk.Canvas(self, bg="#0a1220", highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self._load_background()

        # ---- title (drawn on the canvas so the art shows through) --------
        self.t_title = self.canvas.create_text(
            self.PAD + 4, 10, anchor="nw", text=f"{APP_NAME} {APP_VERSION}",
            fill=C_WHITE, font=("Segoe UI Semibold", 16))
        self.t_sub = self.canvas.create_text(
            self.PAD + 6, 34, anchor="nw",
            text=APP_TAGLINE, fill=C_MUTED, font=FONT_SUB)
        self.t_count = self.canvas.create_text(
            0, 20, anchor="ne", text="", fill=C_MUTED, font=FONT_BOLD)
        # API connection light: red until the key checks out, then green
        self.t_dot = self.canvas.create_text(0, 0, anchor="w", text="\u25cf",
                                             fill="#e05c5c", font=("Segoe UI", 15))
        self.t_dot_text = self.canvas.create_text(0, 0, anchor="w", text="Nexus API",
                                                  fill=C_MUTED, font=FONT_SUB)
        for item in (self.t_dot, self.t_dot_text):
            self.canvas.tag_bind(item, "<Button-1>", lambda e: self.show_nexus())

        # ---- path bar ----------------------------------------------------
        self.p_path = tk.Frame(self.canvas, bg=C_PANEL,
                               highlightbackground=C_BORDER, highlightthickness=1)
        tk.Label(self.p_path, text="Game Path:", bg=C_PANEL, fg=C_TEXT,
                 font=FONT_BOLD).pack(side="left", padx=(10, 8))
        self.path_var = tk.StringVar(value=str(self.lib.game_root or ""))
        tk.Entry(self.p_path, textvariable=self.path_var, bg=C_WHITE, fg=C_INK,
                 relief="flat", font=FONT_UI, insertbackground=C_INK).pack(
            side="left", fill="both", expand=True, pady=6)
        ColorButton(self.p_path, "Open", self.open_game_folder, "slate").pack(
            side="right", padx=(0, 6), pady=4)
        ColorButton(self.p_path, "Browse", self.pick_game_root, "slate").pack(
            side="right", padx=(8, 6), pady=4)

        # ---- action bar (two rows: library actions / deployment actions) --
        self.p_bar = tk.Frame(self.canvas, bg=C_PANEL,
                              highlightbackground=C_BORDER, highlightthickness=1)
        self.buttons: list[ColorButton] = []
        row1 = tk.Frame(self.p_bar, bg=C_PANEL)
        row1.pack(fill="x")
        row2 = tk.Frame(self.p_bar, bg=C_PANEL)
        row2.pack(fill="x")

        tk.Label(row2, text="Mod Operations:", bg=C_PANEL, fg=C_MUTED,
                 font=FONT_UI).pack(side="left", padx=(10, 2))
        layout = [
            (row1, "left", [
                ("+  Add Mods", self.add_archives, "blue"),
                ("Scan Local", self.scan_archive, "slate"),
            ]),
            (row1, "right", [
                ("Open archive", lambda: self.open_path(ARCHIVE_DIR), "slate"),
                ("List view", self.toggle_view, "slate"),
            ]),
            (row2, "left", [
                ("Install", self.install_selected, "slate"),
                ("Enable", self.enable_selected, "green"),
                ("Disable", self.disable_selected, "amber"),
                ("Remove", self.remove_selected, "red"),
            ]),
            # Update and Profiles live on the right-hand rail, not here
            (row2, "right", [
                ("Merge...", self.merge_selected, "slate"),
            ]),
        ]
        for parent, side, spec in layout:
            for text, cmd, colour in spec:
                b = ColorButton(parent, text, cmd, colour)
                b.pack(side=side, padx=(6, 0) if side == "left" else (0, 6), pady=4)
                self.buttons.append(b)
                if text == "List view":
                    self.btn_view = b

        # the Nexus and Workshop logos, falling back to plain buttons if the
        # image assets are missing
        for asset, cmd, label in (("btn_nexus", self.open_mod_center, "Nexus"),
                                  ("btn_workshop", self.open_workshop, "Workshop")):
            try:
                b = ImageButton(row1, asset, cmd)
            except Exception:
                b = ColorButton(row1, label, cmd, "slate")
            b.pack(side="left", padx=(6, 0), pady=4)
            self.buttons.append(b)

        tools = MenuButton(row2, "Tools", [
            ("Detect mods already installed", self.detect_mods),
            ("Uninstall selected (keep in library)", self.uninstall_selected),
            None,
            ("Install / update UE4SS (Palworld)", self.install_ue4ss),
            ("Open the UE4SS release page", self.open_ue4ss_page),
            None,
            (lambda: f"Auto-link Workshop mods: "
                     f"{'ON' if self.lib.auto_link_workshop else 'OFF'}",
             self.toggle_auto_link),
            ("Link Workshop UE4SS mods now", self.link_all_workshop),
            ("Health check", self.show_health),
            None,
            ("Back up saves now", self.backup_saves_now),
            ("Save backups...", self.show_save_backups),
            None,
            ("Load order...", self.show_load_order),
            ("Check for conflicts", self.show_conflicts),
            ("Verify hardlinks", self.verify_library),
            None,
            ("Re-check archive unpackers", self.recheck_backends),
            ("Open staging folder", self.open_staging_selected),
            ("Open game folder", self.open_game_folder),
        ], "slate")
        tools.pack(side="right", padx=(0, 6), pady=4)
        self.buttons.append(tools)

        # ---- mod list card ----------------------------------------------
        self.c_list, body = make_card(self.canvas, "Installed Mods", "#4fb3f0")

        bar = tk.Frame(body, bg=C_PANEL)
        bar.pack(fill="x", padx=6, pady=(6, 2))
        tk.Label(bar, text="\U0001f50d", bg=C_PANEL, fg=C_MUTED,
                 font=("Segoe UI", 9)).pack(side="left", padx=(4, 4))
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *a: self._filter_changed())
        se = tk.Entry(bar, textvariable=self.search_var, bg=C_WHITE, fg=C_INK,
                      relief="flat", font=FONT_UI, insertbackground=C_INK)
        se.pack(side="left", fill="x", expand=True, ipady=3)
        se.bind("<Escape>", lambda e: self.search_var.set(""))
        self.filter_var = tk.StringVar(value="All")
        self.filter_menu = MenuButton(bar, "All", [
            ("All", lambda: self._set_filter("All")),
            ("Enabled", lambda: self._set_filter("Enabled")),
            ("Disabled", lambda: self._set_filter("Disabled")),
            ("Not installed", lambda: self._set_filter("Not installed")),
            None,
            ("Workshop", lambda: self._set_filter("Workshop")),
            ("Needs review", lambda: self._set_filter("Needs review")),
        ], "slate")
        self.filter_menu.pack(side="left", padx=(6, 4))
        self.t_shown = tk.Label(bar, text="", bg=C_PANEL, fg=C_MUTED,
                                font=("Segoe UI", 8))
        self.t_shown.pack(side="left", padx=(2, 6))

        self.tree_wrap = tk.Frame(body, bg=C_PANEL)
        cols = ("status", "source", "type", "files", "mode")
        self.tree = ttk.Treeview(self.tree_wrap, columns=cols, show="tree headings",
                                 selectmode="extended", style="Pal.Treeview")
        self.tree.heading("#0", text="Mod")
        self.tree.heading("status", text="Status")
        self.tree.heading("source", text="Source")
        self.tree.heading("type", text="Type")
        self.tree.heading("files", text="Files")
        self.tree.heading("mode", text="Deploy")
        self.tree.column("#0", width=230, anchor="w")
        self.tree.column("status", width=80, anchor="center", stretch=False)
        self.tree.column("source", width=110, anchor="center", stretch=False)
        self.tree.column("type", width=80, anchor="center", stretch=False)
        self.tree.column("files", width=52, anchor="center", stretch=False)
        self.tree.column("mode", width=74, anchor="center", stretch=False)
        self.tree.tag_configure("enabled", foreground="#137a45")
        self.tree.tag_configure("disabled", foreground="#9a6a10")
        self.tree.tag_configure("staged", foreground="#5b6b7f")
        self.tree.tag_configure("workshop", foreground="#1b6ec2")
        vs = ttk.Scrollbar(self.tree_wrap, orient="vertical", command=self.tree.yview,
                           style="Pal.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=vs.set)
        vs.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
        self.tree.bind("<Double-1>", self.rename_selected)
        self.tree.bind("<Button-3>", self._tree_menu)

        # grid is the default; the list is one click away
        self.grid_view = ModGrid(body, self)
        self.view_mode = None
        self._set_view("grid")

        # ---- right hand rail --------------------------------------------
        self.rail = tk.Frame(self.canvas, bg=C_PANEL,
                             highlightbackground=C_BORDER, highlightthickness=1)
        for glyph, label, cmd in (
            ("\u2b21", "Nexus", self.show_nexus),
            ("\u27f3", "Updates", self.update_selected),
            ("\u2630", "Profiles", self.show_profiles),
        ):
            item = tk.Frame(self.rail, bg=C_PANEL, cursor="hand2")
            item.pack(fill="x", pady=(10, 0))
            g = tk.Label(item, text=glyph, bg=C_PANEL, fg=C_ACCENT,
                         font=("Segoe UI", 15))
            g.pack()
            n = tk.Label(item, text=label, bg=C_PANEL, fg=C_MUTED,
                         font=("Segoe UI", 7))
            n.pack()
            for w in (item, g, n):
                w.bind("<Button-1>", lambda e, c=cmd: c())
                w.bind("<Enter>", lambda e, a=g, b=n: (a.configure(fg=C_WHITE),
                                                       b.configure(fg=C_TEXT)))
                w.bind("<Leave>", lambda e, a=g, b=n: (a.configure(fg=C_ACCENT),
                                                       b.configure(fg=C_MUTED)))

        # ---- plan card ---------------------------------------------------
        self.c_plan, body = make_card(self.canvas, "Install / Deploy Plan", "#8f70e4")
        self.plan = ttk.Treeview(body, show="tree", style="Pal.Treeview")
        ps = ttk.Scrollbar(body, orient="vertical", command=self.plan.yview,
                           style="Pal.Vertical.TScrollbar")
        self.plan.configure(yscrollcommand=ps.set)
        ps.pack(side="right", fill="y")
        self.plan.pack(side="left", fill="both", expand=True)
        self.plan.tag_configure("folder", foreground="#1668b8")
        self.plan.tag_configure("head", foreground=C_INK,
                                font=("Segoe UI Semibold", 9))
        self.plan.tag_configure("note", foreground="#6b7b8f")
        self.plan.tag_configure("check", foreground="#c2620f")

        # ---- log card ----------------------------------------------------
        self.c_log, body = make_card(self.canvas, "Log", "#22a163")
        self.logbox = tk.Text(body, wrap="word", bg=C_LOG_BG, fg=C_LOG_FG,
                              relief="flat", font=FONT_MONO, padx=8, pady=6,
                              highlightthickness=0, insertbackground=C_LOG_FG)
        ls = ttk.Scrollbar(body, orient="vertical", command=self.logbox.yview,
                           style="Pal.Vertical.TScrollbar")
        self.logbox.configure(yscrollcommand=ls.set, state="disabled")
        ls.pack(side="right", fill="y")
        self.logbox.pack(side="left", fill="both", expand=True)
        self.logbox.tag_configure("warn", foreground="#ffc861")
        self.logbox.tag_configure("err", foreground="#ff8b7a")
        self.logbox.tag_configure("ok", foreground="#6fe0a4")

        # ---- status bar --------------------------------------------------
        self.p_status = tk.Frame(self.canvas, bg=C_PANEL_HI)
        self.status = tk.Label(self.p_status, text="Ready", anchor="w",
                               bg=C_PANEL_HI, fg=C_MUTED, font=FONT_UI)
        self.status.pack(side="left", padx=10)
        self.dot = tk.Label(self.p_status, text="idle", bg=C_PANEL_HI,
                            fg="#6fe0a4", font=FONT_BOLD)
        self.dot.pack(side="right", padx=10)

        self.canvas.bind("<Configure>", self._on_resize)

    def _on_resize(self, event) -> None:
        w, h = event.width, event.height
        if (w, h) == self._last_size or w < 50 or h < 50:
            return
        self._last_size = (w, h)
        # lay the widgets out immediately, but debounce the (costly) image
        # rescale so dragging the window edge stays smooth
        self._layout(w, h)
        if self._resize_job is not None:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after(90, lambda: self._draw_background(*self._last_size))

    def _layout(self, w: int, h: int) -> None:
        P = self.PAD
        self.canvas.coords(self.t_count, w - P - 4, 20)
        box = self.canvas.bbox(self.t_title)
        x = (box[2] if box else P + 200) + 14
        self.canvas.coords(self.t_dot, x, 21)
        self.canvas.coords(self.t_dot_text, x + 15, 22)

        y = self.HEADER_H
        self.p_path.place(x=P, y=y, width=w - 2 * P, height=self.ROW_H)
        y += self.ROW_H + 8
        self.p_bar.place(x=P, y=y, width=w - 2 * P, height=self.BTN_H)
        y += self.BTN_H + 10

        status_y = h - self.STATUS_H
        log_y = status_y - self.LOG_H - 8
        content_h = max(120, log_y - y - 8)

        # mods take the content area, with the icon rail down the right edge
        rail_w = 62
        self.c_list.place(x=P, y=y, width=w - 2 * P - rail_w - 6, height=content_h)
        self.rail.place(x=w - P - rail_w, y=y, width=rail_w, height=content_h)
        log_w = int((w - 2 * P - 8) * 0.62)
        self.c_log.place(x=P, y=log_y, width=log_w, height=self.LOG_H)
        self.c_plan.place(x=P + log_w + 8, y=log_y,
                          width=w - 2 * P - log_w - 8, height=self.LOG_H)
        self.p_status.place(x=0, y=status_y, width=w, height=self.STATUS_H)

    def _try_enable_dnd(self) -> None:
        """Accept files dropped on the mod list (or anywhere else in the window)."""
        try:
            from tkinterdnd2 import DND_FILES  # type: ignore
        except Exception:
            self.dnd_ready = False
            self.log("Drag-and-drop is off (tkinterdnd2 not installed). "
                     "Use 'Add Archives...' or the Archive folder instead.")
            self.log("    to turn it on:  pip install tkinterdnd2")
            return

        self.dnd_ready = True
        for widget in (self.tree, self.c_list, self.canvas, self.master):
            try:
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop)
                widget.dnd_bind("<<DropEnter>>", self._on_drop_enter)
                widget.dnd_bind("<<DropLeave>>", self._on_drop_leave)
            except Exception:
                pass
        self.log("Drag-and-drop ready - drop archives straight onto the mod list.")

    def _on_drop_enter(self, event=None):
        try:
            self.c_list.configure(highlightbackground="#4fb3f0", highlightthickness=2)
            self.status.configure(text="Drop to add these mods")
        except Exception:
            pass
        return event.action if event is not None else None

    def _on_drop_leave(self, event=None):
        try:
            self.c_list.configure(highlightbackground=C_BORDER, highlightthickness=1)
            if not self.busy:
                self.status.configure(text="Ready")
        except Exception:
            pass

    def _on_drop(self, event):
        self._on_drop_leave()
        raw = event.data or ""
        # Tk quotes paths containing spaces with braces: {C:\a b\x.zip} C:\y.rar
        paths = [Path(a or b) for a, b in re.findall(r"\{([^}]*)\}|(\S+)", raw)]
        usable, ignored = [], []
        for p in paths:
            if not p.exists():
                continue
            if p.is_dir() or p.suffix.lower() in ARCHIVE_EXTS | {".pak"}:
                usable.append(p)
            else:
                ignored.append(p.name)
        if ignored:
            self.log(f"Ignored {len(ignored)} unsupported file(s): "
                     + ", ".join(ignored[:4]) + (" ..." if len(ignored) > 4 else ""))
        if usable:
            self.log(f"Dropped {len(usable)} item(s).")
            self.add_sources(usable)
        elif not ignored:
            self.log("Nothing usable in that drop.")
        return getattr(event, "action", None)

    # ---- logging / async -------------------------------------------------
    def log(self, msg: str) -> None:
        self.log_q.put(msg)

    def _poll_log(self) -> None:
        try:
            while True:
                msg = self.log_q.get_nowait()
                low = msg.lower()
                tag = ("err" if "error" in low or "failed" in low
                       else "warn" if "!!" in msg or "skipped" in low or "missing" in low
                       else "ok" if "deployed" in low or "removed" in low else "")
                self.logbox.configure(state="normal")
                self.logbox.insert("end", msg + "\n", tag)
                self.logbox.see("end")
                self.logbox.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(120, self._poll_log)

    def set_busy(self, busy: bool, text: str = "Ready") -> None:
        self.busy = busy
        for b in self.buttons:
            b.set_enabled(not busy)
        self.status.configure(text=text)
        self.dot.configure(text="working" if busy else "idle",
                           fg="#ffc861" if busy else "#6fe0a4")
        self.master.configure(cursor="watch" if busy else "")

    def run_async(self, fn, done_text: str = "Ready", busy_text: str = "Working...",
                  after=None) -> None:
        if self.busy:
            self.log("Busy - wait for the current job to finish.")
            return
        self.set_busy(True, busy_text)

        def finish():
            self.set_busy(False, done_text)
            self.refresh_list()
            if after:
                try:
                    after()
                except Exception as e:
                    self.log(f"ERROR: {e}")

        def worker():
            try:
                fn()
            except Exception as e:
                self.log(f"ERROR: {e}")
                self.log(traceback.format_exc(limit=3))
            finally:
                self.after(0, finish)

        threading.Thread(target=worker, daemon=True).start()

    # ---- game path -------------------------------------------------------
    def pick_game_root(self) -> None:
        d = filedialog.askdirectory(title="Select your Palworld folder",
                                    initialdir=self.path_var.get() or "F:/")
        if not d:
            return
        p = Path(d)
        if not (p / "Pal" / "Content" / "Paks").is_dir():
            messagebox.showerror(APP_NAME,
                                 "That does not look like a Palworld install "
                                 "(no Pal\\Content\\Paks folder).")
            return
        self.lib.game_root = p
        self.path_var.set(str(p))
        self.lib.save()
        self.log(f"Game folder set to {p}")

    def open_game_folder(self) -> None:
        if self.lib.game_root:
            self.open_path(self.lib.game_root)

    @staticmethod
    def open_path(p: Path) -> None:
        p.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(str(p))  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.run(["open", str(p)])
        else:
            subprocess.run(["xdg-open", str(p)])

    def _require_game(self) -> bool:
        if not self.lib.valid_game_root():
            messagebox.showwarning(APP_NAME, "Set a valid Palworld folder first.")
            return False
        return True

    # ---- adding ----------------------------------------------------------
    def add_archives(self) -> None:
        files = filedialog.askopenfilenames(
            title="Select mod archives",
            filetypes=[("Mod archives", "*.zip *.rar *.7z *.pak"), ("All files", "*.*")],
        )
        if files:
            self.add_sources([Path(f) for f in files])

    def scan_archive(self) -> None:
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        items = [p for p in ARCHIVE_DIR.iterdir()
                 if p.is_dir() or p.suffix.lower() in ARCHIVE_EXTS | {".pak"}]
        if not items:
            self.log(f"Archive folder is empty: {ARCHIVE_DIR}")
            return
        self.add_sources(items)

    def add_sources(self, sources: list[Path]) -> None:
        if not sources:
            return

        def work():
            added = skipped = failed = 0
            for s in sources:
                self.log(f"Adding: {s.name}")
                try:
                    ahead = self.pending_meta.get(s.name) or {}
                    target = self.lib.by_id(ahead.get("update_for") or "")
                    if target is not None:
                        self.pending_meta.pop(s.name, None)
                        was_on = target["enabled"]
                        self.log(f"Updating '{target['name']}' ...")
                        if was_on:
                            self.lib.undeploy(target, self.log)
                        self.lib.update_mod(target, s, self.log)
                        self.apply_nexus_meta(target, ahead)
                        if was_on or ahead.get("autoinstall"):
                            self.lib.deploy(target, self.log)
                        added += 1
                        continue
                    mod = self.lib.add_source(s, self.log)
                    if mod is None:
                        skipped += 1
                    else:
                        added += 1
                        meta = self.pending_meta.pop(s.name, None)
                        if meta:
                            self.apply_nexus_meta(mod, meta)
                            if meta.get("autoinstall") and self.lib.valid_game_root():
                                self.log(f"  installing '{mod['name']}' ...")
                                self.lib.deploy(mod, self.log)
                except Exception as e:
                    failed += 1
                    self.log(f"  FAILED: {e}")
            parts = [f"{added} added"]
            if skipped:
                parts.append(f"{skipped} already in the library")
            if failed:
                parts.append(f"{failed} failed")
            self.log("Done: " + ", ".join(parts) + ".")
            if added:
                self.log("Select the new mod(s) and press Install.")

        self.run_async(work, busy_text="Extracting...")

    # ---- selection helpers ----------------------------------------------
    def selected_mods(self) -> list[dict]:
        ids = self.tree.selection()
        return [m for m in (self.lib.by_id(i) for i in ids) if m]

    def selected_managed(self) -> list[dict]:
        """Selection minus Workshop items - those are Steam's to manage."""
        mods = self.selected_mods()
        blocked = [m for m in mods if m.get("readonly")]
        if blocked:
            names = ", ".join(m["name"] for m in blocked[:3])
            self.log(f"Skipped {len(blocked)} Workshop mod(s): {names}")
            self.log("    Steam owns those files - unsubscribe there to remove one. "
                     "Enable/Disable will link them into UE4SS instead.")
        return [m for m in mods if not m.get("readonly")]

    # ---- operations ------------------------------------------------------
    def install_selected(self) -> None:
        if not self._require_game():
            return
        mods = [m for m in self.selected_managed() if not m["installed"]]
        if not mods:
            self.log("Nothing to install (select a mod that is not installed).")
            return

        def work():
            self.maybe_backup_saves("before-install")
            for m in mods:
                self.log(f"Installing '{m['name']}' ...")
                self.lib.deploy(m, self.log)
        self.run_async(work, busy_text="Installing...")

    def enable_selected(self) -> None:
        if not self._require_game():
            return
        ws = [m for m in self.selected_mods()
              if m.get("readonly") and m.get("linkable") and not m.get("linked")]
        if ws:
            self.link_workshop_mods(ws)
            return
        mods = [m for m in self.selected_managed() if m["installed"] and not m["enabled"]]
        if not mods:
            self.log("Nothing to enable.")
            return

        def work():
            self.maybe_backup_saves("before-enable")
            for m in mods:
                self.log(f"Enabling '{m['name']}' ...")
                self.lib.deploy(m, self.log)
        self.run_async(work, busy_text="Enabling...")

    def disable_selected(self) -> None:
        if not self._require_game():
            return
        ws = [m for m in self.selected_mods()
              if m.get("readonly") and m.get("linked")]
        if ws:
            self.unlink_workshop_mods(ws)
            return
        mods = [m for m in self.selected_managed() if m["enabled"]]
        if not mods:
            self.log("Nothing to disable.")
            return

        def work():
            for m in mods:
                self.log(f"Disabling '{m['name']}' ...")
                self.lib.undeploy(m, self.log)
                m["installed"] = True
                self.lib.save()
        self.run_async(work, busy_text="Disabling...")

    def uninstall_selected(self) -> None:
        if not self._require_game():
            return
        mods = self.selected_managed()
        if not mods:
            return

        def work():
            for m in mods:
                self.log(f"Uninstalling '{m['name']}' ...")
                self.lib.undeploy(m, self.log)
                m["installed"] = False
                self.lib.save()
        self.run_async(work, busy_text="Uninstalling...")

    def remove_selected(self) -> None:
        mods = self.selected_managed()
        if not mods:
            return
        names = ", ".join(m["name"] for m in mods[:5])
        archives = [Path(m.get("source", "")) for m in mods]
        archives = [a for a in archives if a.is_file() and _is_under(a, ARCHIVE_DIR)]
        detail = (f"\n\nThis also deletes {len(archives)} archive(s) from your "
                  f"Archive folder, so you'd have to download them again."
                  if archives else "")
        if not messagebox.askyesno(
            APP_NAME,
            f"Remove {len(mods)} mod(s) from the library?\n\n{names}\n\n"
            f"They will be uninstalled from the game folder and their staged "
            f"copies deleted.{detail}",
        ):
            return

        def work():
            for m in mods:
                self.log(f"Removing '{m['name']}' ...")
                self.lib.undeploy(m, self.log)
                self.lib.forget(m, self.log)
            n = self.lib.resync_order(self.log)
            if n:
                self.log(f"  load order closed up ({n} mod(s) renumbered)")
        self.run_async(work, busy_text="Removing...")

    # ---- details / plan editor ------------------------------------------
    def show_details(self) -> None:
        """Fill the Install / Deploy Plan tree for the selected mod."""
        self.plan.delete(*self.plan.get_children())
        mods = self.selected_mods()
        if len(mods) != 1:
            msg = (f"{len(mods)} mods selected" if mods
                   else "Select a mod to see where its files go")
            self.plan.insert("", "end", text="  " + msg, tags=("note",))
            for m in mods[:15]:
                self.plan.insert("", "end", text="    " + m["name"], tags=("note",))
            return

        m = mods[0]
        if m.get("readonly"):
            root = self.plan.insert("", "end", text="  " + m["name"], open=True,
                                    tags=("head",))
            self.plan.insert(root, "end", tags=("note",),
                             text=f"   Steam Workshop  -  {len(m.get('files', []))}"
                                  f" file(s)  -  {human_size(m.get('size', 0))}")
            self.plan.insert(root, "end", tags=("check",),
                             text="   Managed by Steam - unsubscribe in Steam to "
                                  "remove it")
            self.plan.insert(root, "end", tags=("note",),
                             text="   Deleting it here would only be re-downloaded")
            folder = self.plan.insert(root, "end", open=True, tags=("folder",),
                                      text="  " + m.get("folder", ""))
            for f in sorted(m.get("files", []))[:40]:
                self.plan.insert(folder, "end", text="  " + Path(f).name)
            return
        live = [e for e in m["plan"] if not e["skip"]]
        skipped = len(m["plan"]) - len(live)
        kind, _ = mod_kind(m)
        head = [kind, f"{len(live)} file(s)"]
        if m["installed"]:
            st = mod_link_status(self.lib, m)
            head.append(human_size(st["bytes"]))
            if st["copied"] or st["missing"]:
                if st["copied"]:
                    head.append(f"{st['copied']} copied")
                if st["missing"]:
                    head.append(f"{st['missing']} MISSING")
            else:
                head.append("all hardlinked")
        else:
            head.append("not installed")
        root = self.plan.insert("", "end", text="  " + m["name"], open=True,
                                tags=("head",))
        self.plan.insert(root, "end", text="   " + "  -  ".join(head), tags=("note",))

        by_dest: dict[str, list[str]] = {}
        reviews: list[str] = []
        for e in live:
            by_dest.setdefault(str(PurePosixPath(e["dst"]).parent), []).append(
                PurePosixPath(e["src"]).name)
            if "REVIEW" in e["reason"]:
                reviews.append(PurePosixPath(e["src"]).name)
        for dest, names in sorted(by_dest.items()):
            node = self.plan.insert(root, "end", text="  " + dest, open=True,
                                    tags=("folder",))
            for n in sorted(names):
                self.plan.insert(node, "end", text="  " + n)
        if reviews:
            self.plan.insert(root, "end", tags=("check",),
                             text="  check: " + ", ".join(reviews[:6]))
        if skipped:
            self.plan.insert(root, "end", tags=("note",),
                             text=f"  {skipped} file(s) not deployed (readme / images)")

    # ---- Workshop UE4SS mods --------------------------------------------
    def link_workshop_mods(self, items: list[dict]) -> None:
        def work():
            for m in items:
                self.log(f"Linking '{m['name']}' into UE4SS ...")
                self.lib.link_workshop(m, self.log)
            self.lib.refresh_workshop()
            self.log("Linked. Restart Palworld for UE4SS to pick them up.")
        self.run_async(work, busy_text="Linking...")

    def unlink_workshop_mods(self, items: list[dict]) -> None:
        def work():
            for m in items:
                self.log(f"Unlinking '{m['name']}' ...")
                self.lib.unlink_workshop(m, self.log)
            self.lib.refresh_workshop()
        self.run_async(work, busy_text="Unlinking...")

    def link_all_workshop(self) -> None:
        """Force a linking pass now, regardless of the automatic setting."""
        if not self._require_game():
            return
        self.lib.refresh_workshop()
        todo = [m for m in self.lib.workshop if m.get("linkable")
                and (not m.get("linked") or self.lib.link_is_stale(m))]
        if not todo:
            self.log("All Workshop UE4SS mods are already linked and current.")
            return

        def work():
            for m in todo:
                if m.get("linked"):
                    self.lib.unlink_workshop(m, lambda *_: None)
                self.log(f"Linking '{m['name']}' ...")
                self.lib.link_workshop(m, self.log)
            self.lib.refresh_workshop()
            self.log("Done - restart Palworld to load them.")
        self.run_async(work, busy_text="Linking...")

    def toggle_auto_link(self) -> None:
        self.lib.auto_link_workshop = not self.lib.auto_link_workshop
        self.lib.save()
        state = "on" if self.lib.auto_link_workshop else "off"
        self.log(f"Automatic Workshop linking is {state}.")
        if self.lib.auto_link_workshop:
            self.auto_link_workshop()
            self.refresh_list()

    # ---- detect / import -------------------------------------------------
    def detect_mods(self) -> None:
        if not self._require_game():
            return
        result: dict = {}

        def work():
            self.lib.refresh_workshop(self.log)
            self.log("Scanning the game folder for mods that aren't managed yet ...")
            files, runtime = scan_unmanaged(self.lib.game_root, self.lib)
            result["groups"] = group_detected(self.lib.game_root, files)
            result["runtime"] = runtime
            self.log(f"  {len(files)} unmanaged file(s) in "
                     f"{len(result['groups'])} group(s)")
            if runtime:
                self.log(f"  {len(runtime)} settings/save file(s) left alone on purpose")

        def done():
            groups = result.get("groups") or []
            if not groups:
                messagebox.showinfo(
                    APP_NAME,
                    "Nothing to import - every mod file in the game folder is "
                    "either vanilla or already managed here.")
                return
            DetectDialog(self.master, self, groups, result.get("runtime", []))

        self.run_async(work, busy_text="Scanning...", after=done)

    def import_groups(self, groups: list[dict]) -> None:
        def work():
            for g in groups:
                self.log(f"Importing '{g['name']}' ({len(g['files'])} files) ...")
                try:
                    self.lib.import_detected(g, self.log)
                except Exception as e:
                    self.log(f"  FAILED: {e}")
            self.log("Import finished. The game folder is unchanged - these mods "
                     "are now managed and still enabled.")
        self.run_async(work, busy_text="Importing...")

    # ---- update ----------------------------------------------------------
    def update_selected(self) -> None:
        """Ask Nexus whether a newer file exists; fall back to picking a file."""
        mods = self.selected_managed()
        if len(mods) != 1:
            self.log("Select exactly one mod to update.")
            return
        mod = mods[0]
        nx = mod.get("nexus") or {}
        if not nx.get("mod_id") or not self.lib.nexus_key:
            if not nx.get("mod_id"):
                self.log(f"'{mod['name']}' didn't come from Nexus - pick a file.")
            else:
                self.log("No Nexus API key set - picking a file by hand instead.")
            self.update_from_file(mod)
            return

        game, mod_id = nx.get("game") or "palworld", int(nx["mod_id"])
        result: dict = {}

        def work():
            client = NexusClient(self.lib.nexus_key)
            self.log(f"Checking Nexus for updates to '{mod['name']}' ...")
            latest = client.latest_main_file(game, mod_id)
            if not latest:
                self.log("  Nexus listed no downloadable files for that mod.")
                return
            result["latest"] = latest
            have = nx.get("file_id")
            newer = (latest.get("file_id") != have) if have else \
                    (str(latest.get("version")) != str(nx.get("version")))
            if not newer:
                self.log(f"  already on the latest version "
                         f"({latest.get('version') or latest.get('file_name')}).")
                result["uptodate"] = True
                return
            self.log(f"  newer file available: {latest.get('file_name')} "
                     f"(v{latest.get('version')})")
            try:
                link = client.download_link(game, mod_id, int(latest["file_id"]))
            except NexusError as e:
                result["needs_browser"] = str(e)
                return
            dest = ARCHIVE_DIR / safe_dir_name(latest.get("file_name") or "update.zip")
            self.log(f"Downloading {dest.name} ...")
            download_to(link, dest, self.log)
            self.pending_meta[dest.name] = {
                "name": nx.get("name"), "version": latest.get("version"),
                "author": nx.get("author"), "picture_url": None,
                "mod_id": mod_id, "file_id": latest.get("file_id"),
                "game": game, "url": nx.get("url"),
                "autoinstall": True, "update_for": mod["id"],
            }
            result["downloaded"] = dest.name

        def done():
            if result.get("downloaded"):
                self.scan_archive()
                return
            if result.get("uptodate"):
                messagebox.showinfo(APP_NAME,
                                    f"'{mod['name']}' is already up to date.")
                return
            if result.get("needs_browser"):
                latest = result.get("latest") or {}
                self.pending_update[mod_id] = mod["id"]
                url = (nx.get("url") or
                       f"https://www.nexusmods.com/{game}/mods/{mod_id}") + "?tab=files"
                self.log("  a direct download link needs Nexus Premium - opening "
                         "the mod's files page instead.")
                if messagebox.askyesno(
                    APP_NAME,
                    f"A newer file is available:\n\n{latest.get('file_name')}  "
                    f"(v{latest.get('version')})\n\nNexus only gives direct "
                    f"download links to Premium accounts, so open the Files page "
                    f"and press 'Mod Manager Download'. It will update this mod "
                    f"in place.\n\nOpen the page now?"):
                    webbrowser.open(url)

        self.run_async(work, busy_text="Checking Nexus...", after=done)

    def update_from_file(self, mod: dict) -> None:
        f = filedialog.askopenfilename(
            title=f"Newer version of {mod['name']}",
            filetypes=[("Mod archives", "*.zip *.rar *.7z *.pak"), ("All files", "*.*")])
        if not f:
            return
        source = Path(f)

        def work():
            was_enabled = mod["enabled"]
            self.log(f"Updating '{mod['name']}' from {source.name} ...")
            if was_enabled:
                self.lib.undeploy(mod, self.log)
            self.lib.update_mod(mod, source, self.log)
            if was_enabled:
                self.lib.deploy(mod, self.log)
            else:
                mod["installed"] = False
                self.lib.save()
        self.run_async(work, busy_text="Updating...")

    # ---- load order ------------------------------------------------------
    def show_load_order(self) -> None:
        if not self._require_game():
            return
        if not self.lib.orderable():
            messagebox.showinfo(
                APP_NAME,
                "No pak mods to order yet.\n\nLoad order only applies to mods "
                "that install .pak files into ~mods or LogicMods. UE4SS, script "
                "mods and Workshop items aren't affected.")
            return
        LoadOrderDialog(self.master, self)

    # ---- conflicts -------------------------------------------------------
    def show_conflicts(self) -> None:
        result: dict = {}

        def work():
            self.log("Checking for conflicts ...")
            result["files"] = find_conflicts(self.lib)
            self.log("Reading pak contents to compare game assets ...")
            result["assets"] = find_asset_conflicts(self.lib, self.log)
            self.log(f"  {len(result['files'])} file clash(es), "
                     f"{len(result['assets'])} mod pair(s) sharing game assets.")

        def done():
            files = result.get("files") or []
            assets = result.get("assets") or []
            if not files and not assets:
                messagebox.showinfo(
                    APP_NAME,
                    "No conflicts found.\n\nNo two mods write the same file, and "
                    "no two replace the same game assets.")
                return
            ConflictDialog(self.master, files, assets)

        self.run_async(work, busy_text="Checking conflicts...", after=done)

    # ---- verify ----------------------------------------------------------
    def verify_library(self) -> None:
        if not self._require_game():
            return
        totals = {"linked": 0, "copied": 0, "missing": 0, "extra_bytes": 0, "bytes": 0}
        broken: list[str] = []

        def work():
            self.log("Verifying every deployed file against its staged copy ...")
            for m in self.lib.mods:
                st = mod_link_status(self.lib, m)
                for k in totals:
                    totals[k] += st[k]
                if st["missing"] or st["copied"]:
                    bits = []
                    if st["missing"]:
                        bits.append(f"{st['missing']} missing from the game folder")
                    if st["copied"]:
                        bits.append(f"{st['copied']} real copies "
                                    f"({human_size(st['extra_bytes'])} extra)")
                    broken.append(f"{m['name']}: " + ", ".join(bits))
            for line in broken:
                self.log(f"  !! {line}")

        def done():
            saved = totals["bytes"] - totals["extra_bytes"]
            msg = (f"{totals['linked']} file(s) are hardlinks - the copy in staging "
                   f"and the one in the game folder are the SAME bytes on disk.\n\n"
                   f"Staged library:      {human_size(totals['bytes'])}\n"
                   f"Actually on disk:    "
                   f"{human_size(totals['bytes'] + totals['extra_bytes'])}\n"
                   f"Saved by hardlinks:  {human_size(saved)}\n\n")
            if totals["copied"]:
                msg += (f"{totals['copied']} file(s) are real copies using "
                        f"{human_size(totals['extra_bytes'])} extra - that happens "
                        f"when staging and the game are on different drives.\n")
            if totals["missing"]:
                msg += (f"{totals['missing']} file(s) are enabled but missing from "
                        f"the game folder. Disable and re-enable that mod to put "
                        f"them back.\n")
            if not totals["copied"] and not totals["missing"]:
                msg += ("Windows Explorer counts a hardlink's full size in every "
                        "folder it appears in, so it will look like the space is "
                        "used twice. It isn't.")
            self.log(f"Verify: {totals['linked']} linked, {totals['copied']} copied, "
                     f"{totals['missing']} missing. "
                     f"{human_size(saved)} saved by hardlinking.")
            messagebox.showinfo(f"{APP_NAME} - verify", msg)

        self.run_async(work, busy_text="Verifying...", after=done)

    # ---- UE4SS -----------------------------------------------------------
    def install_ue4ss(self, confirmed: bool = False) -> None:
        """Fetch the Palworld build of UE4SS from its GitHub release."""
        if not self._require_game():
            return
        existing = ue4ss_entry(self.lib)
        result: dict = {}

        def work():
            self.log(f"Looking up {UE4SS_REPO} ({UE4SS_TAG}) on GitHub ...")
            rel = github_release()
            asset = pick_ue4ss_asset(rel)
            result["asset"] = asset
            result["published"] = rel.get("published_at") or ""
            stamp = asset.get("updated_at") or result["published"]
            have = (existing or {}).get("ue4ss", {}).get("updated_at")
            self.log(f"  {asset['name']}  {human_size(asset.get('size') or 0)}"
                     f"  (updated {stamp[:10]})")
            if existing and have and have == stamp:
                result["uptodate"] = True
                return
            dest = ARCHIVE_DIR / safe_dir_name(asset["name"])
            self.log(f"Downloading {dest.name} ...")
            download_to(asset["browser_download_url"], dest, self.log)
            result["file"] = dest
            result["stamp"] = stamp

        def done():
            if result.get("uptodate"):
                messagebox.showinfo(
                    APP_NAME, "UE4SS is already the latest Palworld build.")
                return
            f = result.get("file")
            if not f:
                return

            def install():
                meta = {"repo": UE4SS_REPO, "tag": UE4SS_TAG,
                        "asset": result["asset"]["name"],
                        "updated_at": result["stamp"]}
                if existing:
                    was = existing["enabled"]
                    self.log(f"Updating '{existing['name']}' ...")
                    if was:
                        self.lib.undeploy(existing, self.log)
                    self.lib.update_mod(existing, f, self.log)
                    existing["ue4ss"] = meta
                    existing["name"] = "UE4SS-Palworld"
                    self.lib.deploy(existing, self.log)
                else:
                    mod = self.lib.add_source(f, self.log)
                    if mod is None:
                        self.log("  that archive is already in the library.")
                        return
                    # the entry is already in the library, so only rename it if
                    # it isn't effectively called this already - otherwise
                    # unique_name() collides with the entry itself and appends (2)
                    if mod["name"].strip().lower() != "ue4ss-palworld":
                        mod["name"] = self.lib.unique_name("UE4SS-Palworld")
                    mod["ue4ss"] = meta
                    self.lib.deploy(mod, self.log)
                self.lib.save()
                self.log("UE4SS installed and enabled.")

            self.run_async(install, busy_text="Installing UE4SS...")

        if not confirmed:
            if not messagebox.askyesno(
                APP_NAME,
                "Download UE4SS for Palworld?\n\n"
                f"From:  github.com/{UE4SS_REPO}\n"
                f"Release:  {UE4SS_TAG}\n"
                f"File:  {UE4SS_ASSET}\n\n"
                "This is the Palworld-specific experimental build that script and "
                "blueprint mods need. It installs a dll next to the game exe, so "
                "only continue if you're happy with that.\n\n"
                "It will be installed and enabled straight away."):
                return
        self.run_async(work, busy_text="Checking GitHub...", after=done)

    def open_ue4ss_page(self) -> None:
        webbrowser.open(UE4SS_RELEASE_PAGE)

    # ---- health ----------------------------------------------------------
    def show_health(self) -> None:
        if not self._require_game():
            return
        result: dict = {}

        def work():
            self.log("Running a health check ...")
            result["rows"] = health_check(self.lib)
            for r in result["rows"]:
                if r["level"] != "info":
                    self.log(f"  [{r['level']}] {r['title']}")

        def done():
            rows = result.get("rows") or []
            bad = [r for r in rows if r["level"] != "info"]
            body = "\n\n".join(f"{'!!' if r['level'] == 'error' else '*'} "
                                f"{r['title']}\n    {r['detail']}" for r in rows)
            needs_ue4ss = any("UE4SS isn't installed" in r["title"] for r in rows)
            if needs_ue4ss:
                if messagebox.askyesno(
                    f"{APP_NAME} - health check",
                    body + "\n\n\nDownload and install UE4SS for Palworld now?"):
                    self.install_ue4ss()
                return
            if bad:
                messagebox.showwarning(f"{APP_NAME} - health check", body)
            else:
                messagebox.showinfo(f"{APP_NAME} - health check", body)

        self.run_async(work, busy_text="Checking...", after=done)

    # ---- save backups ----------------------------------------------------
    def maybe_backup_saves(self, reason: str) -> None:
        """Snapshot saves before a risky change, at most once every 10 minutes."""
        if not self.lib.auto_backup:
            return
        now = time.time()
        if now - self._last_save_backup < AUTO_BACKUP_GAP:
            return
        self._last_save_backup = now
        backup_saves(reason, self.log)

    def backup_saves_now(self) -> None:
        def work():
            self.log("Backing up Palworld saves ...")
            if backup_saves("manual", self.log) is None:
                self.log("  nothing backed up.")
        self.run_async(work, busy_text="Backing up saves...")

    def show_save_backups(self) -> None:
        SaveBackupDialog(self.master, self)

    # ---- profiles --------------------------------------------------------
    def show_profiles(self) -> None:
        ProfileDialog(self.master, self)

    def apply_profile(self, name: str) -> None:
        """Save what's on now, then switch every mod to the target's state."""
        if not self._require_game() or name not in self.lib.profiles:
            return
        self.lib.remember_current()
        target = dict(self.lib.profiles.get(name) or {})

        def work():
            self.maybe_backup_saves(f"before-profile-{name}")
            self.log(f"Saved '{self.lib.active_profile}', switching to '{name}' ...")
            for m in self.lib.mods:
                want = target.get(m["id"], "uninstalled")
                if want == self.lib.state_of(m):
                    continue
                if want == "enabled":
                    self.log(f"  enable   {m['name']}")
                    self.lib.deploy(m, self.log)
                elif want == "disabled":
                    if m["enabled"]:
                        self.log(f"  disable  {m['name']}")
                        self.lib.undeploy(m, self.log)
                    m["installed"] = True
                else:
                    if m["enabled"]:
                        self.log(f"  remove   {m['name']}")
                        self.lib.undeploy(m, self.log)
                    m["installed"] = False
            self.lib.active_profile = name
            self.lib.save()
            self.log(f"Profile '{name}' active.")

        self.run_async(work, busy_text=f"Switching to '{name}'...")

    def create_profile(self) -> None:
        """New profiles start empty - everything switched off."""
        if not self._require_game():
            return
        name = simpledialog.askstring(
            "New profile",
            "Name for the new profile:\n\nIt starts with every mod disabled, so "
            "you build it up from nothing. Your current setup is saved first.",
            parent=self.master)
        if not name or not name.strip():
            return
        name = name.strip()
        if name in self.lib.profiles:
            messagebox.showwarning(APP_NAME, f"'{name}' already exists.")
            return
        self.lib.new_profile(name)
        self.log(f"Created profile '{name}' - switching everything off ...")
        self.apply_profile(name)

    # ---- API connection light --------------------------------------------
    def set_nexus_status(self, state: str, detail: str = "") -> None:
        colour, label = {
            "ok":       ("#6fe0a4", "Nexus API connected"),
            "checking": ("#ffc861", "Nexus API checking..."),
            "bad":      ("#e05c5c", "Nexus API rejected"),
            "none":     ("#e05c5c", "Nexus API not connected"),
        }.get(state, ("#e05c5c", "Nexus API not connected"))
        self.lib.nexus_ok = state == "ok"
        try:
            self.canvas.itemconfigure(self.t_dot, fill=colour)
            self.canvas.itemconfigure(self.t_dot_text,
                                      text=detail or label,
                                      fill=C_TEXT if state == "ok" else C_MUTED)
        except tk.TclError:
            pass

    def check_nexus_connection(self, announce: bool = False) -> None:
        """Validate the stored key in the background and colour the light."""
        if not self.lib.nexus_key:
            self.set_nexus_status("none")
            if announce:
                self.log("Nexus API: no key set - open Nexus... to add one.")
            return
        self.set_nexus_status("checking")

        def work():
            try:
                who = NexusClient(self.lib.nexus_key).validate()
            except Exception as e:
                self.after(0, lambda: self.set_nexus_status("bad"))
                if announce:
                    self.log(f"Nexus API: key rejected - {e}")
                return
            name = who.get("name", "?")
            self.lib.nexus_user = {
                "name": name, "user_id": who.get("user_id"),
                "avatar_url": who.get("profile_url") or "",
                "is_premium": bool(who.get("is_premium")),
            }
            self.lib.save()
            self.after(0, lambda: self.set_nexus_status(
                "ok", f"Nexus API connected  \u2022  {name}"))
            if announce:
                self.log(f"Nexus API connected as {name}.")

        threading.Thread(target=work, daemon=True).start()

    # ---- Nexus -----------------------------------------------------------
    def start_ipc(self) -> None:
        self._ipc = start_ipc_server(lambda u: self.after(0, self.on_nxm, u))

    def open_mod_center(self) -> None:
        """Straight to the Palworld mod list on Nexus."""
        self.log(f"Opening {NEXUS_SITE}")
        webbrowser.open(NEXUS_SITE)

    def open_workshop(self) -> None:
        """Palworld's Steam Workshop - in the Steam client where possible."""
        open_steam_workshop(self.log)

    def show_nexus(self) -> None:
        NexusDialog(self.master, self)

    def on_nxm(self, url: str) -> None:
        """Handle a 'Mod Manager Download' click from the Nexus website."""
        self.master.deiconify()
        self.master.lift()
        try:
            info = parse_nxm(url)
        except ValueError as e:
            self.log(f"ERROR: {e}")
            return
        if not self.lib.nexus_key:
            self.log("!! No Nexus API key set - open Nexus... and paste one in.")
            messagebox.showwarning(
                APP_NAME,
                "A Nexus API key is needed to download.\n\nOpen Nexus..., then "
                "paste a personal API key from your Nexus account settings.")
            return

        def work():
            client = NexusClient(self.lib.nexus_key)
            self.log(f"Nexus: looking up mod {info['mod_id']}, "
                     f"file {info['file_id']} ...")
            mi = client.mod_info(info["game"], info["mod_id"])
            fi = client.file_info(info["game"], info["mod_id"], info["file_id"])
            fname = fi.get("file_name") or f"{mi.get('name', 'mod')}.zip"
            self.log(f"  {mi.get('name')}  -  {fname}")
            link = client.download_link(info["game"], info["mod_id"],
                                        info["file_id"], info["key"], info["expires"])
            dest = ARCHIVE_DIR / safe_dir_name(fname)
            self.log(f"Downloading to Archive: {dest.name}")
            download_to(link, dest, self.log)
            self.pending_meta[dest.name] = {
                "name": mi.get("name"),
                "version": fi.get("version") or mi.get("version"),
                "author": mi.get("author"),
                "picture_url": mi.get("picture_url"),
                "mod_id": info["mod_id"], "file_id": info["file_id"],
                "game": info["game"],
                "url": f"https://www.nexusmods.com/{info['game']}/mods/{info['mod_id']}",
                "autoinstall": True,
                "update_for": self.pending_update.pop(info["mod_id"], None),
            }
            self.log("Download complete - scanning the Archive folder ...")

        self.run_async(work, busy_text="Downloading from Nexus...",
                       after=self.scan_archive)

    def apply_nexus_meta(self, mod: dict, meta: dict) -> None:
        """Name the mod properly and use the official artwork."""
        nice = (meta.get("name") or "").strip()
        if nice and nice.lower() != mod["name"].lower():
            clash = any(m["name"].lower() == nice.lower() and m["id"] != mod["id"]
                        for m in self.lib.mods)
            if not clash:
                self.log(f"  named '{nice}' from Nexus")
                mod["name"] = nice
        keep = mod.get("nexus") or {}
        mod["nexus"] = {k: (meta.get(k) if meta.get(k) is not None else keep.get(k))
                        for k in ("mod_id", "game", "url", "version", "author",
                                  "file_id", "name")}
        pic = meta.get("picture_url")
        if pic:
            try:
                req = urllib.request.Request(
                    sanitize_url(pic),
                    headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = r.read()
                suffix = Path(urllib.parse.urlparse(pic).path).suffix.lower()
                store_art(mod, data, suffix)
                self.log("  cover image fetched from Nexus")
            except Exception as e:
                self.log(f"  could not fetch the cover image: {e}")
        self.lib.save()

    # ---- context menu ----------------------------------------------------
    def context_menu(self, event, mod: dict | None = None) -> None:
        if mod is not None and mod["id"] not in self.tree.selection():
            self.tree.selection_set(mod["id"])
            if self.view_mode == "grid":
                self.grid_view.highlight(self.tree.selection())
        if not self.selected_mods():
            return
        menu = tk.Menu(self.master, tearoff=0, bg=C_PANEL_HI, fg=C_TEXT,
                       activebackground="#2f8fd8", activeforeground="#ffffff",
                       bd=0, font=FONT_UI)
        sel = self.selected_mods()
        if any(m.get("readonly") for m in sel):
            menu.add_command(label="Open Workshop page",
                             command=self.open_nexus_page)
            menu.add_command(label="Open Workshop folder",
                             command=self.open_workshop_folder)
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
            return
        menu.add_command(label="Rename...", command=self.rename_selected)
        menu.add_command(label="Check for update", command=self.update_selected)
        menu.add_separator()
        menu.add_command(label="Open staging folder",
                         command=self.open_staging_selected)
        menu.add_command(label="Open mod page on Nexus", command=self.open_nexus_page)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def open_workshop_folder(self) -> None:
        mods = [m for m in self.selected_mods() if m.get("readonly")]
        if mods:
            self.open_path(Path(mods[0]["folder"]))

    def open_staging_selected(self) -> None:
        mods = self.selected_mods()
        if mods:
            self.open_path(STAGING_DIR / mods[0]["staged"])

    def open_nexus_page(self) -> None:
        mods = self.selected_mods()
        url = (mods[0].get("nexus") or {}).get("url") if mods else None
        if url:
            webbrowser.open(url)
        else:
            self.log("That mod didn't come from Nexus, so there's no page to open.")

    # ---- merge -----------------------------------------------------------
    def merge_selected(self) -> None:
        mods = self.selected_managed()
        if len(mods) < 2:
            self.log("Select two or more mods (Ctrl+click) to merge them into one.")
            return
        if len({m["enabled"] for m in mods}) > 1:
            messagebox.showwarning(
                APP_NAME,
                "Enable or disable them all first.\n\nMerging mods in different "
                "states would leave the combined entry half-deployed.")
            return
        name = simpledialog.askstring(
            "Merge mods", f"Merge these {len(mods)} into one entry named:",
            initialvalue=min((m["name"] for m in mods), key=len), parent=self.master)
        if not name or not name.strip():
            return
        name, picked = name.strip(), list(mods)

        def work():
            self.log(f"Merging {len(picked)} mods into '{name}' ...")
            self.lib.merge_mods(picked, name, self.log)
            self.lib.resync_order(self.log)
        self.run_async(work, busy_text="Merging...")

    # ---- archive backends ------------------------------------------------
    def recheck_backends(self) -> None:
        detect_backends(force=True)
        b = detect_backends()
        self.log("Rechecked unpackers:")
        for key, label in [("7z", "7-Zip / NanaZip"), ("unrar", "WinRAR / unrar"),
                           ("bsdtar", "bsdtar (Windows tar.exe)")]:
            self.log(f"    {label:26s} {b[key] or 'not found'}")
        for key in ("rarfile", "py7zr"):
            self.log(f"    {key:26s} {'installed' if b[key] else 'not installed'}")
        self.log(f"Archive support: {support_summary()}")

    def rename_selected(self, event=None) -> None:
        """Double-click a row to give the mod a tidier display name."""
        mods = self.selected_managed()
        if len(mods) != 1:
            return
        mod = mods[0]
        new = simpledialog.askstring(
            "Rename mod", "Display name:", initialvalue=mod["name"], parent=self.master)
        if not new:
            return
        new = new.strip()
        if not new or new == mod["name"]:
            return
        if any(m["name"].lower() == new.lower() and m["id"] != mod["id"]
               for m in self.lib.mods):
            messagebox.showwarning(APP_NAME, "A mod with that name already exists.")
            return
        old = mod["name"]
        mod["name"] = new
        self.lib.save()
        self.log(f"Renamed '{old}' -> '{new}'")
        self.refresh_list()

    # ---- search / filter -------------------------------------------------
    def _set_filter(self, name: str) -> None:
        self.filter_var.set(name)
        self.filter_menu.configure(text=name + "  ▾")
        self.refresh_list()

    def _filter_changed(self) -> None:
        if getattr(self, "_filter_job", None):
            try:
                self.after_cancel(self._filter_job)
            except Exception:
                pass
        self._filter_job = self.after(150, self.refresh_list)

    def visible_mods(self) -> list[dict]:
        """The library narrowed by the search box and the state filter."""
        needle = (self.search_var.get() or "").strip().lower()
        state = self.filter_var.get()
        out = []
        for m in self.lib.all_mods():
            ro = bool(m.get("readonly"))
            if state == "Enabled" and not (m["enabled"] and not ro):
                continue
            if state == "Disabled" and not (m["installed"] and not m["enabled"]
                                            and not ro):
                continue
            if state == "Not installed" and (m["installed"] or ro):
                continue
            if state == "Workshop" and not ro:
                continue
            if state == "Needs review" and not any(
                    "REVIEW" in e.get("reason", "") for e in m.get("plan", [])):
                continue
            if needle:
                nx = m.get("nexus") or {}
                hay = " ".join([m["name"], mod_kind(m)[0],
                                nx.get("author") or "",
                                str(nx.get("version") or "")]).lower()
                if needle not in hay:
                    continue
            out.append(m)
        return out

    # ---- view switching --------------------------------------------------
    def _set_view(self, mode: str) -> None:
        if mode == self.view_mode:
            return
        self.view_mode = mode
        if mode == "grid":
            self.tree_wrap.pack_forget()
            self.grid_view.pack(fill="both", expand=True)
            self.btn_view.configure(text="List view")
            self.grid_view.rebuild(self.visible_mods())
            self.grid_view.highlight(self.tree.selection())
        else:
            self.grid_view.pack_forget()
            self.tree_wrap.pack(fill="both", expand=True)
            self.btn_view.configure(text="Grid view")

    def toggle_view(self) -> None:
        self._set_view("list" if self.view_mode == "grid" else "grid")

    def _tree_menu(self, event) -> None:
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
        self.context_menu(event)

    def _on_select(self) -> None:
        self.show_details()
        if self.view_mode == "grid":
            self.grid_view.highlight(self.tree.selection())

    # ---- list ------------------------------------------------------------
    def refresh_list(self) -> None:
        sel = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        n_on = 0
        shown = self.visible_mods()
        for m in shown:
            if m.get("readonly"):
                status, tag = "Active", "workshop"
            elif m["enabled"]:
                status, tag = "Enabled", "enabled"
                n_on += 1
            elif m["installed"]:
                status, tag = "Disabled", "disabled"
            else:
                status, tag = "Staged", "staged"
            n = (len(m.get("files", [])) if m.get("readonly")
                 else len([p for p in m["plan"] if not p["skip"]]))
            self.tree.insert("", "end", iid=m["id"], text="  " + m["name"],
                             values=(status, mod_source(m)[0], mod_kind(m)[0], n,
                                     m.get("link_mode") or "-"),
                             tags=(tag,))
        for i in sel:
            if self.tree.exists(i):
                self.tree.selection_add(i)
        total = len(self.lib.all_mods())
        self.t_shown.configure(
            text="" if len(shown) == total else f"showing {len(shown)} of {total}")
        n_on = sum(1 for m in self.lib.mods if m["enabled"])
        parts = [f"{n_on} enabled", f"{len(self.lib.mods)} in library"]
        if self.lib.workshop:
            parts.append(f"{len(self.lib.workshop)} Workshop")
        self.canvas.itemconfigure(self.t_count, text="   /   ".join(parts))
        if getattr(self, "view_mode", None) == "grid":
            self.grid_view.rebuild(shown)
            self.grid_view.highlight(self.tree.selection())
        self.show_details()


class DetectDialog(tk.Toplevel):
    """Shows mods found sitting in the game folder and offers to adopt them."""

    def __init__(self, master, app: "App", groups: list[dict], runtime: list[str]) -> None:
        super().__init__(master, bg=C_PANEL)
        self.app, self.groups = app, groups
        self.title("Mods found in your Palworld folder")
        self.geometry("940x580")
        self.transient(master)
        self.grab_set()

        tk.Label(self, text="Found mods that aren't managed yet", bg=C_PANEL,
                 fg=C_TEXT, font=FONT_TITLE).pack(anchor="w", padx=12, pady=(10, 0))
        tk.Label(self, text="Importing moves the files into staging and hardlinks them "
                            "straight back. Your game folder ends up exactly as it is "
                            "now - nothing is disabled or removed.",
                 bg=C_PANEL, fg=C_MUTED, font=FONT_UI, justify="left",
                 wraplength=880).pack(anchor="w", padx=12, pady=(2, 0))

        card, body = make_card(self, "Detected", "#8f70e4")
        card.pack(fill="both", expand=True, padx=12, pady=10)
        cols = ("files", "size", "where")
        self.tree = ttk.Treeview(body, columns=cols, show="tree headings",
                                 selectmode="extended", style="Pal.Treeview")
        self.tree.heading("#0", text="Looks like")
        self.tree.heading("files", text="Files")
        self.tree.heading("size", text="Size")
        self.tree.heading("where", text="Lives in")
        self.tree.column("#0", width=230)
        self.tree.column("files", width=55, anchor="center", stretch=False)
        self.tree.column("size", width=80, anchor="e", stretch=False)
        self.tree.column("where", width=480)
        vs = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview,
                           style="Pal.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=vs.set)
        vs.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        for i, g in enumerate(groups):
            self.tree.insert("", "end", iid=str(i), text="  " + g["name"],
                             values=(len(g["files"]), human_size(g["size"]), g["where"]))
        self.tree.selection_set([str(i) for i in range(len(groups))])

        if runtime:
            tk.Label(self, bg=C_PANEL, fg="#ffc861", font=FONT_UI, justify="left",
                     wraplength=880,
                     text=f"{len(runtime)} settings / save file(s) were left alone "
                          "(mod persist data, LogicMods\\Settings, logs). Adopting "
                          "those would mean uninstalling a mod deletes your "
                          "settings.").pack(anchor="w", padx=12, pady=(0, 6))

        btns = tk.Frame(self, bg=C_PANEL)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        ColorButton(btns, "Import selected", self.import_selected, "green").pack(side="right")
        ColorButton(btns, "Close", self.destroy, "slate").pack(side="right", padx=8)
        tk.Label(btns, text="Tip: rename anything odd afterwards by double-clicking it.",
                 bg=C_PANEL, fg=C_MUTED, font=FONT_UI).pack(side="left")

    def import_selected(self) -> None:
        chosen = [self.groups[int(i)] for i in self.tree.selection()]
        if not chosen:
            return
        self.destroy()
        self.app.import_groups(chosen)


class NexusDialog(tk.Toplevel):
    """API key, nxm:// registration, and a shortcut to the Palworld mod list."""

    def __init__(self, master, app: "App") -> None:
        super().__init__(master, bg=C_PANEL)
        self.app, self.lib = app, app.lib
        self.title("Nexus Mods")
        self.transient(master)
        self.grab_set()

        tk.Label(self, text="Nexus Mods", bg=C_PANEL, fg=C_TEXT,
                 font=FONT_TITLE).pack(anchor="w", padx=12, pady=(10, 0))
        tk.Label(self, bg=C_PANEL, fg=C_MUTED, font=FONT_UI, justify="left",
                 wraplength=600,
                 text="Register the nxm:// handler, then press \"Mod Manager "
                      "Download\" on any Palworld mod page in your normal browser. "
                      "The file lands in your Archive folder, is installed "
                      "and enabled automatically, and picks up the mod's real name and art."
                 ).pack(anchor="w", padx=12, pady=(2, 8))

        # the bit everyone gets wrong
        warn = tk.Frame(self, bg="#3a2a12", highlightbackground="#cf8a1c",
                        highlightthickness=1)
        warn.pack(fill="x", padx=12, pady=(0, 8))
        tk.Label(warn, text="\u26a0  Use the VORTEX key, not a personal one",
                 bg="#3a2a12", fg="#ffc861", font=("Segoe UI", 10, "bold"),
                 anchor="w").pack(anchor="w", padx=10, pady=(7, 0))
        tk.Label(warn, bg="#3a2a12", fg="#e6d3ae", font=FONT_UI, justify="left",
                 wraplength=590,
                 text="On the Nexus API page, scroll to the list of applications "
                      "and copy the key shown for VORTEX. That is the one that "
                      "works for downloading here. The \"personal API key\" lower "
                      "down the page will not download files."
                 ).pack(anchor="w", padx=10, pady=(2, 8))

        card, body = make_card(self, "Personal API key", "#cf6238")
        card.pack(fill="x", padx=12)
        inner = tk.Frame(body, bg=C_PANEL)
        inner.pack(fill="x", padx=8, pady=8)
        self.key_var = tk.StringVar(value=self.lib.nexus_key)
        self.entry = tk.Entry(inner, textvariable=self.key_var, bg=C_WHITE, fg=C_INK,
                              relief="flat", font=FONT_MONO, show="*")
        self.entry.pack(side="left", fill="x", expand=True, ipady=3)
        self.show = tk.IntVar(value=0)
        tk.Checkbutton(inner, text="show", variable=self.show, command=self._toggle_show,
                       bg=C_PANEL, fg=C_MUTED, selectcolor=C_PANEL_HI,
                       activebackground=C_PANEL, activeforeground=C_TEXT,
                       font=FONT_UI, bd=0, highlightthickness=0).pack(side="left", padx=6)
        ColorButton(inner, "Save", self.save_key, "green").pack(side="left")
        ColorButton(inner, "Test", self.test_key, "blue").pack(side="left", padx=6)

        links = tk.Frame(body, bg=C_PANEL)
        links.pack(fill="x", padx=8, pady=(2, 4))
        ColorButton(links, "Get an API key", self.open_api_keys, "orange").pack(
            side="left")
        self.btn_profile = ColorButton(links, "My Nexus profile",
                                       self.open_profile, "slate")
        self.btn_profile.pack(side="left", padx=6)
        self.btn_signout = ColorButton(links, "Sign out", self.sign_out, "red")
        self.btn_signout.pack(side="left")
        self.who = tk.Label(body, bg=C_PANEL, fg=C_MUTED, font=("Segoe UI", 8),
                            anchor="w", justify="left", wraplength=590)
        self.who.pack(anchor="w", padx=10, pady=(2, 0))

        tk.Label(body, bg=C_PANEL, fg=C_MUTED, font=("Segoe UI", 8), justify="left",
                 wraplength=580,
                 text="Get one from your Nexus account settings -> API Keys "
                      "(free accounts included). It is stored in data\\config.json, "
                      "encrypted with your Windows account so a copy of the file "
                      "is useless on any other PC. Treat it like a password and "
                      "don't share it - and if it ever gets out, regenerate it on "
                      "Nexus, which kills the old one."
                 ).pack(anchor="w", padx=8, pady=(0, 8))

        card2, body2 = make_card(self, "nxm:// links", "#7857d2")
        card2.pack(fill="x", padx=12, pady=10)
        self.status = tk.Label(body2, bg=C_PANEL, fg=C_MUTED, font=("Segoe UI", 8),
                               justify="left", wraplength=580, anchor="w")
        self.status.pack(anchor="w", padx=8, pady=(8, 4))
        row = tk.Frame(body2, bg=C_PANEL)
        row.pack(fill="x", padx=8, pady=(0, 8))
        ColorButton(row, "Register", self.do_register, "violet").pack(side="left")
        ColorButton(row, "Unregister", self.do_unregister, "slate").pack(side="left", padx=6)
        ColorButton(row, "Open Palworld mods", lambda: webbrowser.open(NEXUS_SITE),
                    "slate").pack(side="right")

        ColorButton(self, "Close", self.destroy, "slate").pack(side="right",
                                                               padx=12, pady=(0, 12))
        self.refresh_status()
        self.refresh_who()
        self.fit_to_content()

    def open_api_keys(self) -> None:
        """Nexus moved this page; offer the old one if the new one is empty."""
        self.app.log(f"Opening {NEXUS_API_KEYS}")
        webbrowser.open(NEXUS_API_KEYS)
        self.app.log(f"    if that page doesn't show a key, try the older one:\n"
                     f"    {NEXUS_API_KEYS_LEGACY}")

    def open_profile(self) -> None:
        u = self.lib.nexus_user or {}
        url = NEXUS_PROFILE.format(u["user_id"]) if u.get("user_id") else ""
        if url:
            webbrowser.open(url)
        else:
            messagebox.showinfo(
                APP_NAME,
                "Press Test first - that's how the app learns which account the "
                "key belongs to.", parent=self)

    def fit_to_content(self) -> None:
        """Grow to whatever the content needs - it has outgrown fixed sizes before."""
        self.update_idletasks()
        w = max(660, self.winfo_reqwidth())
        h = min(self.winfo_reqheight() + 8, self.winfo_screenheight() - 120)
        self.geometry(f"{w}x{h}")
        self.minsize(660, min(h, 520))

    def key_storage_note(self) -> str:
        raw = ""
        try:
            import json as _json
            raw = _json.loads(CONFIG_PATH.read_text("utf-8")).get("nexus_key", "")
        except Exception:
            pass
        if secret_is_protected(raw):
            return "key encrypted (Windows DPAPI)"
        if self.lib.nexus_key and not sys.platform.startswith("win"):
            return "key stored as plain text (DPAPI is Windows only)"
        if self.lib.nexus_key:
            return "key not encrypted yet - press Save"
        return ""

    def refresh_who(self) -> None:
        u = self.lib.nexus_user or {}
        note = self.key_storage_note()
        if u.get("name"):
            self.who.configure(
                text=f"signed in as {u['name']}"
                     + ("  (premium)" if u.get("is_premium") else "")
                     + (f"  \u2022  {note}" if note else ""))
            self.btn_profile.set_enabled(True)
        else:
            self.who.configure(
                text=note or ("not verified yet" if self.lib.nexus_key
                              else "not signed in"))
            self.btn_profile.set_enabled(False)
        self.btn_signout.set_enabled(
            bool(self.lib.nexus_key or self.lib.nexus_user))

    def _toggle_show(self) -> None:
        self.entry.configure(show="" if self.show.get() else "*")

    def save_key(self) -> None:
        key = self.key_var.get().strip()
        self.lib.nexus_key = key
        if not key:
            # an emptied box means signed out - don't keep claiming otherwise
            self.lib.nexus_user = {}
        self.lib.save()
        self.app.log("Nexus API key saved." if key else "Nexus API key cleared.")
        self.refresh_who()
        self.app.check_nexus_connection()

    def sign_out(self) -> None:
        """Forget the key and the account it belonged to."""
        if not self.lib.nexus_key and not self.lib.nexus_user:
            self.app.log("Not signed in.")
            return
        who = (self.lib.nexus_user or {}).get("name", "this account")
        if not messagebox.askyesno(
            APP_NAME,
            f"Sign out of Nexus?\n\nThis removes the stored API key for "
            f"{who} from this PC. Downloads through nxm:// links will stop "
            f"working until you paste a key in again.\n\nYour Nexus account "
            f"is unaffected - the key itself stays valid unless you "
            f"regenerate it on the website.", parent=self):
            return
        self.lib.nexus_key = ""
        self.lib.nexus_user = {}
        self.lib.save()
        self.key_var.set("")
        self.refresh_who()
        self.app.set_nexus_status("none")
        self.app.log(f"Signed out of Nexus ({who}).")

    def test_key(self) -> None:
        self.save_key()
        try:
            who = NexusClient(self.lib.nexus_key).validate()
        except Exception as e:
            self.app.set_nexus_status("bad")
            messagebox.showerror(APP_NAME, str(e), parent=self)
            self.app.log(f"Nexus key test failed: {e}")
            return
        name = who.get("name", "?")
        prem = "premium" if who.get("is_premium") else "free"
        self.lib.nexus_user = {
            "name": name,
            "user_id": who.get("user_id"),
            # named profile_url by the API, but it's the avatar picture
            "avatar_url": who.get("profile_url") or "",
            "is_premium": bool(who.get("is_premium")),
        }
        self.lib.save()
        self.refresh_who()
        self.app.set_nexus_status("ok", f"Nexus API connected  \u2022  {name}")
        messagebox.showinfo(APP_NAME, f"Key works.\n\nSigned in as {name} ({prem}).",
                            parent=self)
        self.app.log(f"Nexus key OK - {name} ({prem} account).")

    def refresh_status(self) -> None:
        cmd = nxm_registered()
        if not sys.platform.startswith("win"):
            self.status.configure(text="nxm:// registration is Windows-only.")
        elif cmd:
            mine = launcher_command()
            self.status.configure(
                text=("Registered to this copy." if cmd == mine
                      else f"Registered, but to something else:\n{cmd}\n"
                           f"Press Register to point it here."),
                fg="#6fe0a4" if cmd == mine else "#ffc861")
        else:
            self.status.configure(text="Not registered yet - press Register.",
                                  fg=C_MUTED)

    def do_register(self) -> None:
        try:
            cmd = register_nxm()
        except Exception as e:
            messagebox.showerror(APP_NAME, str(e), parent=self)
            return
        self.app.log(f"nxm:// links now open: {cmd}")
        self.refresh_status()

    def do_unregister(self) -> None:
        unregister_nxm()
        self.app.log("nxm:// registration removed.")
        self.refresh_status()


class SaveBackupDialog(tk.Toplevel):
    """Snapshots of %LOCALAPPDATA%\\Pal\\Saved\\SaveGames."""

    def __init__(self, master, app: "App") -> None:
        super().__init__(master, bg=C_PANEL)
        self.app = app
        self.title("Save backups")
        self.geometry("640x460")
        self.transient(master)
        self.grab_set()

        tk.Label(self, text="Save backups", bg=C_PANEL, fg=C_TEXT,
                 font=FONT_TITLE).pack(anchor="w", padx=12, pady=(10, 0))
        where = save_games_dir()
        tk.Label(self, bg=C_PANEL, fg=C_MUTED, font=FONT_UI, justify="left",
                 wraplength=600,
                 text=(f"Saves: {where}" if where else
                       "No Palworld save folder found on this PC.")
                 ).pack(anchor="w", padx=12)

        self.auto = tk.IntVar(value=1 if app.lib.auto_backup else 0)
        tk.Checkbutton(self, variable=self.auto, command=self.toggle_auto,
                       text="Snapshot automatically before installing, enabling "
                            "or switching profiles",
                       bg=C_PANEL, fg=C_TEXT, selectcolor=C_PANEL_HI,
                       activebackground=C_PANEL, activeforeground=C_TEXT,
                       font=FONT_UI, bd=0, highlightthickness=0,
                       anchor="w").pack(anchor="w", padx=10, pady=(6, 0))

        card, body = make_card(self, "Snapshots", "#22a163")
        card.pack(fill="both", expand=True, padx=12, pady=10)
        self.tree = ttk.Treeview(body, columns=("when", "size"),
                                 show="tree headings", style="Pal.Treeview")
        self.tree.heading("#0", text="Backup")
        self.tree.heading("when", text="Taken")
        self.tree.heading("size", text="Size")
        self.tree.column("#0", width=300)
        self.tree.column("when", width=150, anchor="center", stretch=False)
        self.tree.column("size", width=90, anchor="e", stretch=False)
        vs = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview,
                           style="Pal.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=vs.set)
        vs.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)

        btns = tk.Frame(self, bg=C_PANEL)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        ColorButton(btns, "Back up now", self.make_now, "green").pack(side="left")
        ColorButton(btns, "Open folder",
                    lambda: self.app.open_path(SAVE_BACKUP_DIR), "slate").pack(
            side="left", padx=6)
        ColorButton(btns, "Delete", self.delete, "red").pack(side="left")
        ColorButton(btns, "Restore", self.restore, "amber").pack(side="right")
        ColorButton(btns, "Close", self.destroy, "slate").pack(side="right", padx=8)
        self.populate()

    def populate(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.items = save_backups()
        for i, b in enumerate(self.items):
            self.tree.insert("", "end", iid=str(i), text="  " + b["name"],
                             values=(b["when"].strftime("%d %b %Y  %H:%M"),
                                     human_size(b["size"])))
        if not self.items:
            self.tree.insert("", "end", text="  no snapshots yet")

    def toggle_auto(self) -> None:
        self.app.lib.auto_backup = bool(self.auto.get())
        self.app.lib.save()
        self.app.log(f"Automatic save backups "
                     f"{'on' if self.app.lib.auto_backup else 'off'}.")

    def _selected(self):
        sel = self.tree.selection()
        if not sel or not self.items:
            return None
        try:
            return self.items[int(sel[0])]
        except (ValueError, IndexError):
            return None

    def make_now(self) -> None:
        backup_saves("manual", self.app.log)
        self.populate()

    def delete(self) -> None:
        b = self._selected()
        if b and messagebox.askyesno(APP_NAME, f"Delete {b['name']}?", parent=self):
            b["path"].unlink(missing_ok=True)
            self.populate()

    def restore(self) -> None:
        b = self._selected()
        if not b:
            return
        if not messagebox.askyesno(
            APP_NAME,
            f"Restore {b['name']}?\n\nThis writes those saves back over your "
            f"current ones. A snapshot of what's there now is taken first.\n\n"
            f"Close Palworld before restoring.", parent=self):
            return
        if restore_saves(b["path"], self.app.log):
            messagebox.showinfo(APP_NAME, "Saves restored.", parent=self)
        self.populate()


class LoadOrderDialog(tk.Toplevel):
    """Which pak mod wins when two of them touch the same asset."""

    def __init__(self, master, app: "App") -> None:
        super().__init__(master, bg=C_PANEL)
        self.app, self.lib = app, app.lib
        self.title("Load order")
        self.geometry("700x520")
        self.transient(master)
        self.grab_set()

        tk.Label(self, text="Load order", bg=C_PANEL, fg=C_TEXT,
                 font=FONT_TITLE).pack(anchor="w", padx=12, pady=(10, 0))
        tk.Label(self, bg=C_PANEL, fg=C_MUTED, font=FONT_UI, justify="left",
                 wraplength=660,
                 text="Top of the list wins. When two pak mods replace the same "
                      "asset, the one higher up overrides the one below it.\n"
                      "UE4SS is pinned to the top and Workshop items aren't "
                      "listed - Steam owns those files, so their order can't be "
                      "set from here.").pack(anchor="w", padx=12, pady=(2, 6))

        card, body = make_card(self, "Pak mods, highest priority first", "#cf8a1c")
        card.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        self.tree = ttk.Treeview(body, columns=("kind", "file"),
                                 show="tree headings", style="Pal.Treeview")
        self.tree.heading("#0", text="#   Mod")
        self.tree.heading("kind", text="Type")
        self.tree.heading("file", text="Deployed as")
        self.tree.column("#0", width=250)
        self.tree.column("kind", width=90, anchor="center", stretch=False)
        self.tree.column("file", width=280)
        self.tree.tag_configure("off", foreground="#9aa7b5")
        vs = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview,
                           style="Pal.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=vs.set)
        vs.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)

        btns = tk.Frame(self, bg=C_PANEL)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        ColorButton(btns, "\u25b2  Up", lambda: self.move(-1), "slate").pack(side="left")
        ColorButton(btns, "\u25bc  Down", lambda: self.move(1), "slate").pack(
            side="left", padx=6)
        ColorButton(btns, "To top", lambda: self.jump(True), "slate").pack(side="left")
        ColorButton(btns, "To bottom", lambda: self.jump(False), "slate").pack(
            side="left", padx=6)
        ColorButton(btns, "Apply", self.apply, "green").pack(side="right")
        ColorButton(btns, "Close", self.destroy, "slate").pack(side="right", padx=8)
        self.dirty = False
        self.populate()

    def populate(self, keep: str = "") -> None:
        self.tree.delete(*self.tree.get_children())
        self.seq = self.lib.orderable()
        n = len(self.seq)
        for i, m in enumerate(self.seq):
            prefix = f"{n - i:03d}_"
            names = sorted({PurePosixPath(e["dst"]).name
                            for e in m["plan"]
                            if not e["skip"] and is_orderable_dest(e["dst"])})
            shown = ", ".join(prefix + strip_order_prefix(x) for x in names[:2])
            if len(names) > 2:
                shown += f"  (+{len(names) - 2})"
            self.tree.insert("", "end", iid=m["id"],
                             text=f"  {i + 1:>2}.  {m['name']}",
                             values=(mod_kind(m)[0], shown),
                             tags=() if m["enabled"] else ("off",))
        if keep and self.tree.exists(keep):
            self.tree.selection_set(keep)
            self.tree.see(keep)

    def _sel(self) -> dict | None:
        sel = self.tree.selection()
        return self.lib.by_id(sel[0]) if sel else None

    def move(self, delta: int) -> None:
        m = self._sel()
        if m and self.lib.move_mod(m, delta):
            self.dirty = True
            self.populate(keep=m["id"])

    def jump(self, top: bool) -> None:
        m = self._sel()
        if not m:
            return
        ids = [x["id"] for x in self.lib.orderable() if x["id"] != m["id"]]
        ids = ([m["id"]] + ids) if top else (ids + [m["id"]])
        self.lib.set_order(ids)
        self.dirty = True
        self.populate(keep=m["id"])

    def apply(self) -> None:
        """Re-deploy so the files on disk pick up their new prefixes."""
        if not self.dirty:
            self.destroy()
            return
        live = [m for m in self.lib.orderable() if m["enabled"]]
        self.destroy()
        if not live:
            self.app.log("Load order saved.")
            return

        def work():
            self.app.log(f"Re-deploying {len(live)} mod(s) in the new order ...")
            for m in live:
                self.app.lib.undeploy(m, lambda *_: None)
            for m in live:
                self.app.lib.deploy(m, lambda *_: None)
                pre = self.app.lib.order_prefix(m)
                self.app.log(f"  {pre}  {m['name']}")
            self.app.lib.save()
            self.app.log("Load order applied.")

        self.app.run_async(work, busy_text="Applying load order...")


class ConflictDialog(tk.Toplevel):
    """Two kinds of clash: same destination file, and same game content."""

    def __init__(self, master, files: list, assets: list) -> None:
        super().__init__(master, bg=C_PANEL)
        self.title("Mod conflicts")
        self.geometry("900x560")
        self.transient(master)
        self.grab_set()

        active = sum(1 for c in assets if c["both_on"])
        tk.Label(self, text=f"{len(files)} file clash(es), "
                            f"{len(assets)} content overlap(s)",
                 bg=C_PANEL, fg=C_TEXT, font=FONT_TITLE).pack(anchor="w", padx=12,
                                                              pady=(10, 0))
        tk.Label(self, bg=C_PANEL, fg=C_MUTED, font=FONT_UI, justify="left",
                 wraplength=850,
                 text=("Two mods can clash without sharing a filename: if both "
                       "replace the same character or item, Unreal mounts both "
                       "paks and the later name silently wins. "
                       + (f"{active} of these are between mods that are both "
                          f"enabled right now." if active else
                          "None are between two enabled mods.")
                       )).pack(anchor="w", padx=12, pady=(2, 6))

        card, body = make_card(self, "Conflicts", "#cf6238")
        card.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        txt = tk.Text(body, wrap="word", bg=C_WHITE, fg=C_INK, relief="flat",
                      font=FONT_MONO, padx=10, pady=8, highlightthickness=0)
        vs = ttk.Scrollbar(body, orient="vertical", command=txt.yview,
                           style="Pal.Vertical.TScrollbar")
        txt.configure(yscrollcommand=vs.set)
        vs.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        txt.tag_configure("h", font=("Segoe UI Semibold", 10), foreground=C_INK)
        txt.tag_configure("hot", foreground="#b3261e",
                          font=("Consolas", 9, "bold"))
        txt.tag_configure("warm", foreground="#8a6d1f")
        txt.tag_configure("path", foreground="#1668b8")
        txt.tag_configure("dim", foreground="#6b7b8f")

        if assets:
            txt.insert("end", "Mods replacing the same game content\n", "h")
            for c in assets:
                tag = "hot" if c["both_on"] else "warm"
                state = "both enabled" if c["both_on"] else "not both enabled"
                txt.insert("end", f"\n  {c['a']}  vs  {c['b']}\n", tag)
                txt.insert("end", f"    {c['count']} shared asset(s) - {state}\n",
                           "dim")
                txt.insert("end", f"    '{c['winner']}' loads later, so it wins\n",
                           "dim")
                for s in c["sample"]:
                    txt.insert("end", f"      {s}\n", "path")
                if c["count"] > len(c["sample"]):
                    txt.insert("end",
                               f"      ... and {c['count'] - len(c['sample'])} more\n",
                               "dim")
            txt.insert("end", "\n")

        if files:
            txt.insert("end", "Mods writing the same file\n", "h")
            txt.insert("end", "  The first to install wins; the rest skip that "
                              "file rather than overwriting it.\n", "dim")
            for dst, names in files:
                txt.insert("end", f"\n  {dst}\n", "path")
                txt.insert("end", f"    wanted by: {', '.join(names)}\n", "warm")

        txt.insert("end", "\n\nDisable one of a pair to settle it.\n", "dim")
        txt.configure(state="disabled")

        ColorButton(self, "Close", self.destroy, "slate").pack(
            side="right", padx=12, pady=(0, 12))


class ProfileDialog(tk.Toplevel):
    """Named setups. A profile remembers enabled / disabled / uninstalled."""

    def __init__(self, master, app: "App") -> None:
        super().__init__(master, bg=C_PANEL)
        self.app, self.lib = app, app.lib
        self.lib.ensure_default_profile()
        self.title("Profiles")
        self.geometry("620x470")
        self.transient(master)
        self.grab_set()

        tk.Label(self, text="Profiles", bg=C_PANEL, fg=C_TEXT,
                 font=FONT_TITLE).pack(anchor="w", padx=12, pady=(10, 0))
        tk.Label(self, bg=C_PANEL, fg=C_MUTED, font=FONT_UI, justify="left",
                 wraplength=580,
                 text="Switching profiles saves the current setup first, then puts "
                      "every mod into the state the target profile remembers - "
                      "enabled, disabled, or not installed. A new profile starts "
                      "with everything off.").pack(anchor="w", padx=12)

        card, body = make_card(self, "Saved profiles", "#1a9c93")
        card.pack(fill="both", expand=True, padx=12, pady=10)
        self.tree = ttk.Treeview(body, columns=("on", "off", "out"),
                                 show="tree headings", style="Pal.Treeview")
        self.tree.heading("#0", text="Profile")
        self.tree.heading("on", text="Enabled")
        self.tree.heading("off", text="Disabled")
        self.tree.heading("out", text="Not installed")
        self.tree.column("#0", width=250)
        for c in ("on", "off", "out"):
            self.tree.column(c, width=90, anchor="center", stretch=False)
        self.tree.tag_configure("active", foreground="#137a45",
                                font=("Segoe UI", 9, "bold"))
        vs = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview,
                           style="Pal.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=vs.set)
        vs.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.apply())

        btns = tk.Frame(self, bg=C_PANEL)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        ColorButton(btns, "New profile", self.new, "blue").pack(side="left")
        ColorButton(btns, "Save current", self.save_current, "slate").pack(
            side="left", padx=6)
        ColorButton(btns, "Delete", self.delete, "red").pack(side="left")
        ColorButton(btns, "Switch to", self.apply, "green").pack(side="right")
        ColorButton(btns, "Close", self.destroy, "slate").pack(side="right", padx=8)

        self.populate()

    def populate(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.names = sorted(self.lib.profiles,
                            key=lambda n: (n != "Default", n.lower()))
        for name in self.names:
            st = self.lib.profiles[name] or {}
            live = {m["id"] for m in self.lib.mods}
            counts = {"enabled": 0, "disabled": 0, "uninstalled": 0}
            for mid in live:
                counts[st.get(mid, "uninstalled")] = \
                    counts.get(st.get(mid, "uninstalled"), 0) + 1
            active = name == self.lib.active_profile
            self.tree.insert("", "end", iid=name,
                             text=("  " + name + ("   (active)" if active else "")),
                             values=(counts["enabled"], counts["disabled"],
                                     counts["uninstalled"]),
                             tags=("active",) if active else ())

    def _selected(self) -> str | None:
        sel = self.tree.selection()
        return sel[0] if sel else None

    def new(self) -> None:
        self.destroy()
        self.app.create_profile()

    def save_current(self) -> None:
        self.lib.remember_current()
        self.app.log(f"Saved current setup into '{self.lib.active_profile}'.")
        self.populate()

    def delete(self) -> None:
        name = self._selected()
        if not name:
            return
        if name == "Default":
            messagebox.showinfo(APP_NAME, "The Default profile can't be deleted.",
                                parent=self)
            return
        if messagebox.askyesno(APP_NAME, f"Delete profile '{name}'?", parent=self):
            self.lib.delete_profile(name)
            self.app.log(f"Deleted profile '{name}'.")
            self.populate()

    def apply(self) -> None:
        name = self._selected()
        if not name or name == self.lib.active_profile:
            return
        self.destroy()
        self.app.apply_profile(name)


def main() -> None:
    # Windows launches a fresh copy for every nxm:// click. If one is already
    # running, hand the link over and get out of the way.
    nxm = next((a for a in sys.argv[1:] if a.lower().startswith("nxm://")), None)
    if nxm and send_to_running(nxm):
        return

    # --windowed builds have no console, so a startup crash would vanish
    # silently. Show it instead, and leave a log next to the program.
    try:
        try:
            from tkinterdnd2 import TkinterDnD  # type: ignore
            root = TkinterDnD.Tk()
        except Exception:
            root = tk.Tk()
        app = App(root)
        app.start_ipc()
        if nxm:
            root.after(600, lambda: app.on_nxm(nxm))
        root.mainloop()
    except Exception:
        tb = traceback.format_exc()
        try:
            WORK_DIR.mkdir(parents=True, exist_ok=True)
            (WORK_DIR / "crash.log").write_text(tb, encoding="utf-8")
        except Exception:
            pass
        try:
            err = tk.Tk()
            err.withdraw()
            messagebox.showerror(
                f"{APP_NAME} could not start",
                f"{tb[-1200:]}\n\nA copy was saved to:\n{WORK_DIR / 'crash.log'}")
            err.destroy()
        except Exception:
            print(tb, file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
