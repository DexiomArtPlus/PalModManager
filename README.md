# PalModManager

A small mod manager built for one game: Palworld. Drop an archive in, press
Install, and it works out where every file belongs.

No deployment nagging, no "external changes detected", no reverting your work.
If you edit the game folder by hand, this tool simply doesn't care.

---

## First run

1. Install **Python 3.11+** from <https://www.python.org/downloads/> and tick
   **"Add python.exe to PATH"** during setup.
2. Double-click **`Run PalModManager.bat`**.
3. The Palworld folder is auto-detected (this tool lives inside it). If the box
   at the top is empty, click **Browse...** and select
   `F:\SteamLibrary\steamapps\common\Palworld`.

Optional extras, only if you want them:

```
pip install tkinterdnd2 Pillow
```

| Package       | What it adds                                                    |
|---------------|-----------------------------------------------------------------|
| `tkinterdnd2` | true drag-and-drop of files onto the window                       |
| `Pillow`      | background image rescales smoothly when you resize the window     |

---

## Archive support

`.zip` is built into Python. For `.rar` and `.7z` the manager hunts for an
unpacker already on your PC and uses the first one that works:

| Order | Unpacker                        | Handles       | Found via                          |
|-------|---------------------------------|---------------|------------------------------------|
| 1     | 7-Zip / NanaZip `7z.exe`        | `.rar` `.7z`  | registry, Program Files, PATH      |
| 2     | WinRAR `UnRAR.exe`              | `.rar`        | registry, Program Files, PATH      |
| 3     | `tar.exe` (bsdtar/libarchive)   | `.rar` `.7z`  | ships with Windows 10 1803+        |
| 4     | `rarfile` / `py7zr` modules     | `.rar` / `.7z`| if pip-installed                   |

Because of #3 most Windows machines can already open `.rar` with **nothing
installed at all**. If one unpacker chokes on an archive the manager wipes the
partial extraction and tries the next.

The log prints which tool it used on every extraction, and what's available at
startup. Installed 7-Zip while the app was open? Press **Recheck** — no restart
needed.

If nothing is found you get a message naming your options, and you can always
extract the archive yourself and drop the resulting **folder** into Archive\.

---

## Daily use

1. Drop mod archives into the **`Archive`** folder (or press **Add Archives...**,
   or drag them onto the window if `tkinterdnd2` is installed).
2. Press **Scan Archive**. Each archive is extracted into `staging\<ModName>\` and
   an install plan is worked out.

   Archives stay in the Archive folder afterwards, and scanning again **skips anything
   already in the library** — so you can leave them there and press Scan Archive
   as often as you like without creating duplicates. The log says how many were
   added and how many were skipped. A file with the same name but a different
   size is treated as a new version and added separately, with a note
   suggesting **Update...** if you meant to replace the old one.
3. Click the mod and glance at the **Install plan** panel beside the log. It
   lists the destination folders and which files land in each. Anything the
   router wasn't sure about is named on a `check:` line.
4. Press **Install**.

Buttons:

| Button                | Effect                                                                 |
|-----------------------|------------------------------------------------------------------------|
| **Install**           | Deploys the mod into the game folder                                    |
| **Disable**           | Pulls its files out of the game, keeps it in the library                |
| **Enable**            | Puts them back                                                          |
| **Uninstall**         | Removes its files, mod stays in the library as `Staged`                 |
| **Remove** | Uninstalls, deletes the staged copy **and** its archive from `Archive\` |
| **Detect Mods...**    | Finds mods already installed by hand and adopts them (see below)        |
| **Update...**         | Checks Nexus for a newer file and swaps it in (see below)               |
| **Conflicts**         | Finds mods that clash, by filename *and* by game content (see below)    |
| **Profiles...**       | Named setups — see below                                               |
| **Nexus**             | Opens the Nexus Palworld mod list in your browser                       |
| **Workshop**          | Opens Palworld's Steam Workshop, in the Steam client if it's installed  |
| **Merge...**          | Folds several entries into one (Ctrl+click to pick them)                |

Each card carries two badges: the **type** top-left (`Pak`, `LogicMod`, `UE4SS`,
`DLL`) and where it **came from** bottom-left — orange **Nexus**, grey **Local**
for anything you added yourself, blue **Steam Workshop**, or **GitHub** for
UE4SS. Enabled / disabled status lives on the text line beneath, so nothing is
said twice.

**Grid view** is the default: a wall of 16:9 cards. Artwork is cover-cropped so
nothing stretches or leaves bars, and a gradient fades the bottom of each
picture so the badges stay readable over any image. Click to select, Ctrl+click
for several, double-click to rename, right-click for more.

**List view** shows the same information as a table — Mod, Status, Source, Type,
Files, Deploy — so the badges and the columns always agree. The same buttons act
on your selection in either view.

The toolbar keeps actions bright and utilities slate: the top row is how mods
get in, the second row is what happens to the selected one, and everything
occasional lives under **Tools**. **Nexus**, **Updates** and **Profiles** sit on
the icon rail down the right-hand edge.

Cover art comes from two places:

1. **Nexus**, for mods downloaded through the `nxm://` handler — the official
   thumbnail, name, version and author come straight from the API. This is the
   reliable source.
2. **The archive**, if it shipped an image — any `preview` / `screenshot` /
   `cover` file is picked up automatically, ignoring Patreon and Discord
   banners. Most mods ship nothing, so expect this to miss often.

Nexus art wins over the archive's own. It lives in `data\art\`, not in staging,
so **Update...** and **Merge...** never lose it. Everything is cover-cropped to
16:9 and cached in `data\thumbs\`.

---

## Downloading from Nexus

There is no built-in browser — Nexus is a JavaScript-heavy site behind
Cloudflare, and no embeddable Tkinter widget can render it. Instead the manager
uses the route Nexus built for mod managers, the same one Vortex and MO2 use.

Open **Nexus...** and:

> **Use the VORTEX key.** On the Nexus API page, scroll to the list of
> applications and copy the key shown for **Vortex**. That is the one that works
> for downloading through this app. The *personal API key* further down the page
> will not download files.

1. Press **Get an API key** — it opens
   <https://next.nexusmods.com/settings/api-keys>. If that page comes up empty,
   the log also prints the older `users/myaccount?tab=api` address, which some
   accounts still use.
2. Paste the key in and press **Test**. That confirms it works and records which
   account it belongs to, which enables the **My Nexus profile** button and shows
   your name and whether you're premium.
3. Press **Register** to claim `nxm://` links.

The dot beside **PalModManager 2.0** at the top of the window shows the
connection: **red** when there's no key or Nexus rejected it, **amber** while
checking, **green** with your username once it's working. It's checked at
startup and whenever you save a key, and clicking it opens this dialog.

---

## Steam and Game Pass

Both are supported. The Xbox / Microsoft Store build is the same game with a
different binaries folder:

| | Steam | Game Pass |
|---|---|---|
| Install | `steamapps\common\Palworld\` | `<drive>:\XboxGames\Palworld\Content\` |
| Binaries | `Pal\Binaries\Win64\` | `Pal\Binaries\WinGDK\` |
| Pak mods | `Pal\Content\Paks\~mods\` | identical |

Auto-detection knows both, and scans every drive for `\XboxGames\Palworld\`.
Install plans always record the Steam-style path and the real folder name is
substituted only when files are written, so a library moved between the two
installs keeps working.

Two caveats on Game Pass, both the platform's rather than this tool's:

- **UE4SS is unreliable on the WinGDK build.** Files are placed correctly, but
  whether UE4SS itself loads is out of the manager's hands. Pak mods are fine.
- **The Xbox games folder is permission-restricted.** If installs fail with a
  permission error, run PalModManager as administrator.

The app says so in the log when it spots a Game Pass install.

> **Untested.** This was written from the documented layout of the Xbox build;
> nobody has run it against a real Game Pass install yet. The Steam path is
> unaffected either way.

Related: on a Game Pass install there are no Steam `Manifest_*.txt` files, so
**Detect Mods** has no authoritative list of vanilla files. It falls back to
recognising base-game pak names (`Pal-Windows.pak`, `global.utoc`, `pakchunk*`)
and ignores anything over 8 GB, so it won't ever offer to "import" the base
game.

---

## Profiles

A profile remembers the state of every mod: **enabled**, **disabled**, or
**not installed**. There is always a profile called **Default**, and it can't
be deleted.

- **Switching** saves your current setup into whichever profile is active
  first, then moves every mod into the state the target remembers. Nothing is
  lost by switching back and forth.
- **New profile** starts with everything switched off, so you build a setup up
  from nothing rather than pruning a copy of your existing one. Your current
  setup is banked into the active profile before the switch.
- **Save current** re-captures the active profile without switching.

Profiles only change what's deployed. Staged files and archives are untouched,
so switching is instant and reversible.

---

## Steam Workshop mods (read-only)

Subscribed Workshop items are found automatically at
`steamapps\workshop\content\1623730\` and listed alongside your other mods with
a blue **Workshop** tag. The manager only ever reads them.

The folder is **watched while the app is open** — every few seconds, and
whenever the window regains focus. Subscribe or unsubscribe in Steam and the
list updates on its own, with a log line saying which item appeared or went
away. Nothing to press. The watch is a single directory listing, and the list is
only rebuilt when something actually changed. Empty folders Steam sometimes
leaves behind after an unsubscribe are ignored.

They can't be enabled, disabled, updated, merged, renamed or removed from here,
and the buttons say so rather than failing quietly. Steam owns those files: it
re-downloads anything you delete while you're still subscribed, so **the way to
remove one is to unsubscribe in Steam**. Right-click gives you the Workshop page
and the folder.

Their **real Workshop titles and preview images** come from Steam's public
`GetPublishedFileDetails` endpoint — no API key, one batched call the first time
an item appears and nothing afterwards. Results cache in `data\workshop_meta.json`
and previews in `data\art\`. Offline, they fall back to a name guessed from the
pak file and no artwork.

### Workshop UE4SS mods that don't work

Some Workshop items are UE4SS script mods. Their `Info.json` declares where the
files belong and a dependency on the **Workshop** build of UE4SS:

```json
"PackageName": "FullSphereSummon",
"Dependencies": ["UE4SSExperimentalPW"],
"InstallRule": [{ "Type": "Lua", "Targets": ["./Scripts"] }]
```

If you run UE4SS from here instead of subscribing to the Workshop one, nothing
ever acts on that rule — the scripts sit in the workshop folder, UE4SS never
looks there, and the mod silently does nothing.

**This happens automatically.** Subscribe to a UE4SS mod in Steam and the
manager links it the moment it notices — no button, no prompt. It honours the
item's own install rule, hardlinking the declared targets into
`ue4ss\Mods\<PackageName>\` and writing the `enabled.txt` UE4SS needs.

It also keeps them working:

- **Steam updates an item** — Steam replaces files rather than editing them, so
  an existing hardlink would silently pin you to the old version. The manager
  spots that and relinks, so the game always runs the current script.
- **An item gains or loses files** — same check, same repair.
- **You unsubscribe** — the links are torn down and the folder pruned, so the
  mod actually stops working rather than lingering.

Steam's own files are never touched by any of it.

**Tools -> Auto-link Workshop mods: ON/OFF** turns the behaviour off if you'd
rather do it by hand, and **Link Workshop UE4SS mods now** forces a pass.
**Enable** and **Disable** also link and unlink individual items.

Restart Palworld after a link — UE4SS reads its mod folder at startup.

They're never written to `data\mods.json`, never offered by **Detect Mods**, and
ignored by Verify and Profiles — none of that applies to files the manager
doesn't own.

They *are* included in **conflict checks**, which is the point of listing them at
all. A Workshop mod and a Nexus mod that both replace the same character will
now be reported as a clash, which was previously a blind spot.

---

## Save backups

Everything else here is replaceable; a corrupted world save isn't. Palworld
keeps saves in `%LOCALAPPDATA%\Pal\Saved\SaveGames`, and mods that touch Pals
or items are a known way to break one.

A snapshot is taken automatically before installing, enabling, or switching
profiles — rate-limited to once every ten minutes so a batch of changes doesn't
produce a pile of them. The last 12 are kept, in `SaveBackups\`.

**Tools -> Save backups...** lists them with date and size, and restores one.
Restoring snapshots your current saves first, so it's reversible. Close Palworld
before restoring. The automatic behaviour can be switched off there.

---

## Installing UE4SS

Palworld needs a **Palworld-specific experimental build** of UE4SS, not the
mainline one — the game's engine edits broke upstream, so Okaetsu maintains a
fork. Nothing script- or blueprint-based works without it, and finding the right
zip is an annoying first hurdle.

**Tools -> Install / update UE4SS (Palworld)** fetches it straight from the
GitHub release:

| | |
|---|---|
| Repo | [`Okaetsu/RE-UE4SS`](https://github.com/Okaetsu/RE-UE4SS) |
| Release | `experimental-palworld` |
| File | `UE4SS-Palworld.zip` (the `_zDev` build is for mod authors) |

It asks before downloading and shows exactly what it's about to fetch — this
installs a dll next to the game exe, so it shouldn't happen silently. Then it's
staged, installed and enabled like any other mod, as a single entry rather than
ten separate ones.

Run it again later and it compares the release timestamp against what you have,
so it either updates in place or tells you you're current. If GitHub is
unreachable or rate-limits you, the error names the release page so you can grab
it by hand.

The **health check** offers this directly when it spots blueprint or script mods
enabled with no UE4SS installed.

---

## Health check

**Tools -> Health check** catches the silent failures — the ones where a mod is
installed correctly and simply does nothing:

- blueprint or script mods enabled while **UE4SS isn't installed**
- `UE4SS.dll` present but **no loader dll**, so nothing starts it
- LogicMods enabled without **BPModLoaderMod**
- a Lua mod with **no `enabled.txt` and no entry in `mods.txt`**, which UE4SS skips
- deployed files that have **gone missing** (a Steam verify does this)
- a summary of file conflicts

---

## Load order

Unreal mounts pak files in filename order and the **last one mounted wins**, so
two mods replacing the same asset are decided purely by filename. **Tools ->
Load order...** puts that under your control.

The list reads top-down as priority: **position 1 wins.** To make that true the
top entry is given the highest-sorting prefix, so it mounts last:

```
1.  Sekhmet SFW      ->  003_Sekhmet_SFW_P.pak      mounted last, overrides
2.  Sekhmet Dress    ->  002_Sekhmet_Dress_P.pak
3.  Magic            ->  001_Magic.pak              mounted first
```

Only the copy in the game folder is renamed — your staged files and archives
keep their real names, and the trailing `_P` that marks a patch pak is
preserved. Prefixes are replaced rather than stacked when you reorder.

Up / Down / To top / To bottom, then **Apply** re-deploys the affected mods so
the filenames on disk match. That's a hardlink rename, so it's instant.

What isn't in the list:

- **UE4SS** is pinned to the top. It's a dll loaded by the game, not a pak, so
  it has no mount position — but it's the framework everything else needs.
- **Script and blueprint mods** with no pak files. Their order is UE4SS's
  business, via `mods.txt`.
- **Workshop items.** Steam owns those files and renaming them would be undone
  on the next update, so their precedence can't be set here. The conflict report
  says so rather than guessing a winner.

Mods adopted by **Detect Mods** keep their original filenames — the import
guarantees your game folder is untouched — and pick up a prefix the next time
they're deployed.

---

## Conflicts

**Tools → Check for conflicts** looks for two different problems.

**Same file.** Two mods want to write the same path. The first to install wins
and the rest skip that file rather than overwriting it, so this one is already
handled safely — it's reported so you know it happened.

**Same game content.** This is the one that actually ruins things. Two mods with
*different* pak filenames that both replace the same character, item or texture
don't collide on disk at all — Unreal mounts both and the later filename
silently wins. Two versions of one character is the classic case.

To catch it the manager reads the `/Game/...` asset paths out of each pak and
compares them between mods. The report names the pair, how many assets they
share, examples, and **which one currently wins** based on pak load order.
Anything where both mods are enabled right now is flagged in red.

Scanning a large pak takes a few seconds the first time; results are cached in
`data\assets\` against file size, so repeat checks are instant. UE4SS Lua mods
have no pak content and never appear here.

The window paints `assets\background.png` behind everything. Swap that file for
any PNG you like and it picks it up on next launch — it is scaled to fill and
centre-cropped, so anything roughly 16:10 or wider works well. Darken your image
first if you replace it; the header and log text assume a dim backdrop.

`assets\icon.png` is the window icon and `assets\icon.ico` is the exe icon.
Both are safe to delete — the app just falls back to a plain dark background.

The `.ico` holds ten sizes from 16px to 256px. The small ones are stored as
BMP/DIB rather than PNG on purpose: Explorer's list and small-icon views don't
reliably render PNG-compressed icon frames, which is why an icon can look
correct at "Large icons" and stay stale everywhere else.

If a rebuilt exe still shows its old icon, that's the Windows icon cache, not
the build. Run **`Refresh Icon Cache.bat`** — option 1 first, option 2 (which
restarts Explorer) if it's stubborn.

---

## Adopting mods you already installed by hand

**Detect Mods...** scans the game folder for anything that isn't vanilla and
isn't already managed, groups it into plausible mods, and offers to adopt them.

It works out what's vanilla from Steam's own `Manifest_*.txt` files, so it
won't ever mistake a game file for a mod. Grouping rules:

- `ue4ss\Mods\<Name>\` → one mod per folder — **except** UE4SS's own bundled
  mods (`BPModLoaderMod`, `ConsoleEnablerMod`, `Keybinds`, `shared`, and the
  rest), which fold into a single **UE4SS** entry along with the loader,
  `UE4SS.dll`, its settings and `mods.txt`. They ship and update together, so
  listing them separately is noise. Third-party Lua mods stay separate.
- `Win64\Mods\<Name>\` → one mod per folder
- each `.pak` becomes a mod, and its `.utoc` / `.ucas` / `.sig` siblings plus
  any matching config JSON follow it — `AnimJSON\BakkasAnimPak_Main.json` is
  attached to `BakkasAnimPak.pak` automatically
- a folder inside `~mods\` (like `SugarCake\`) becomes one mod

Importing **moves** each file into `staging\` and immediately **hardlinks it
back**, so the game folder ends up byte-for-byte identical and every mod stays
enabled. If anything fails halfway through, every file is put back and the
library is left untouched.

Settings and save data are deliberately **left alone** — `_*Persist*.json`,
`SaveConfig\`, `LogicMods\Settings\`, `*.log`. Adopting those would mean
uninstalling a mod also deletes your settings. They're reported, not imported.

Anything the grouper can't place lands in **Unsorted files**. Double-click any
imported mod to rename it.

---

## How it decides where files go

Checked in this order, first match wins:

1. **Readme / images / junk** — `readme.txt`, `*.md`, screenshots, `__MACOSX`
   — staged but never deployed.
2. **A real game path inside the archive.** If the archive contains
   `Pal/Content/Paks/~mods/foo.pak`, or even just a `LogicMods\` or `~mods\`
   folder, that path is replayed relative to the game root. This handles most
   well-packaged mods perfectly.
3. **UE4SS itself.** An archive containing `dwmapi.dll` / `xinput1_3.dll` /
   `ue4ss\UE4SS.dll` is recognised as the loader and mapped onto
   `Pal\Binaries\Win64\`.
4. **A UE4SS mod folder.** Any directory containing `Scripts\main.lua` or
   `dlls\*.dll` becomes `Pal\Binaries\Win64\ue4ss\Mods\<FolderName>\`.
5. **`.pak` files.** The pak is scanned for blueprint markers
   (`/Game/Mods/`, `BPModLoader`, `ModActor`):
   - markers found → `Pal\Content\Paks\LogicMods\`
   - otherwise → `Pal\Content\Paks\~mods\`
   - anything over 30 MB skips the scan and goes to `~mods` (blueprint mods are
     always small)
   - `.utoc` / `.ucas` / `.sig` always follow their matching `.pak`
6. **Loose `.lua` / `.dll` / `.json`** — best-guess destination, flagged
   `(REVIEW)` so you can check before installing.

A redundant single wrapper folder at the top of an archive is collapsed
automatically, so `MyMod-1234.zip\MyMod\Scripts\main.lua` routes correctly.

---

## How files are deployed

Every mod is extracted once into `staging\`. Installing creates **hardlinks**
in the game folder pointing at the staged files.

- Same bytes on disk, two filenames — a 470 MB skin pack costs 470 MB, not 940.
- The game sees ordinary files; it cannot tell the difference.
- Install and uninstall are effectively instant.
- Requires the manager and the game to be on the **same drive** (both are on
  `F:` here). If a hardlink ever fails it silently falls back to a plain copy
  and says so in the `Deploy` column.

### "The file is in staging AND still in the game folder — did it duplicate?"

No. That's what a hardlink is: **one** set of bytes on disk with **two** names.
Both paths point at the same data, so editing or deleting through one doesn't
copy anything, and the game can't tell the difference from an ordinary file.

Windows Explorer has no idea hardlinks exist. It reports the full size at every
path, so `staging\` and the game folder each appear to hold the full amount —
the space is only used once. `dir /s` and folder Properties lie the same way.

Press **Verify** to see the truth: it compares each deployed file with its
staged twin by file index, and reports how many are genuinely linked, how much
space that saved, and whether any turned into real copies (which only happens
if staging and the game end up on different drives). The plan panel shows the
same thing per-mod when you select one.

To check yourself in a terminal:

```
fsutil hardlink list "F:\...\Palworld\Pal\Content\Paks\~mods\SomeMod.pak"
```

It will list both paths. One file, two names.

Every deployed path is recorded in `data\mods.json`, so uninstall removes
exactly what was added and nothing else. Empty folders are pruned afterwards,
except protected ones like `Pal\Content\Paks` and `Pal\Binaries\Win64`.

**It will never overwrite a file it did not place.** If two mods want the same
path, or a file is already there, the install is skipped for that file and the
conflict is printed in the log. Your vanilla `Pal-Windows.pak` is safe by
construction.

---

## Building an .exe

Double-click **`Build EXE.bat`** (or `py -3 build_exe.py`). It installs
PyInstaller if needed, bundles Pillow and tkinterdnd2 so the smooth background
and drag-and-drop work with nothing else to install, and produces:

```
dist\PalModManager.exe            single file, ~20-25 MB, no Python needed
dist\share\                       exe + assets + readme
dist\PalModManager-2.0.zip        <- the packaged release
```

The build must run **on Windows** — PyInstaller cannot cross-compile.

Unzip it and put `PalModManager.exe` anywhere. Dropped straight into a
Palworld folder it finds the game by itself and tucks
`inbox\ staging\ data\` into a `_PalModManager` subfolder rather than littering
the game directory. Anywhere else, they point it at the game with **Browse...**.

The `assets` folder beside the exe is optional — a copy is baked inside, so the
exe works alone. A loose `assets\background.png` overrides the built-in one,
which is how anyone reskins it.

Two things worth knowing:

- **SmartScreen** will say "unknown publisher" because the exe isn't
  code-signed. *More info* → *Run anyway*. Code signing certificates cost money.
- Some antivirus engines flag PyInstaller executables generically. If that's a
  problem, run the `.py` version instead — it's the same program.

If it fails to start, a `crash.log` appears next to the exe and the error is
shown in a dialog rather than disappearing silently.

---

## Folder layout

```
_PalModManager\
  Run PalModManager.bat     <- double-click this
  palmodmanager.py
  README.md
  Archive\                  <- downloaded and dropped mod archives
  staging\                  <- extracted mods (the real files live here)
  data\
    config.json             <- game folder path
    mods.json               <- library + per-file manifest
```

Safe to move the whole `_PalModManager` folder anywhere on `F:`. Just point it
back at the game folder with **Browse...** on first launch.

To back up your setup, copy `staging\` and `data\`. To start over, delete
`data\mods.json` — but uninstall everything first, or the game folder keeps the
orphaned files.

---

## Notes

- Palworld does not create `~mods` or `LogicMods` by default. The manager makes
  them as needed.
- Load order for pak mods is alphabetical, as the engine mounts them; rename a
  pak in `staging\` if you need one to win.
- `Mods\PalModSettings.ini` in the game root belongs to Palworld's own built-in
  mod system and is left alone.
- Steam's *Verify integrity of game files* will not remove mods in `~mods` or
  `LogicMods`, but it will restore `Pal\Binaries\Win64` — reinstall UE4SS after
  a verify.
