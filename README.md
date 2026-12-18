# LTO App

If you have a shelf of LTO tapes from old shoots or backups, getting files off them on a modern Mac
has gotten harder than it should be. Tolis Group's **BRU PE** was discontinued before Apple silicon
existed, and macOS **LTFS** tools rely on FUSE and kernel-extension setups that routinely break
across OS updates.

**LTO App** talks straight to your tape drive through macOS IOKit, with no LTFS, macFUSE, or BRU
install required. Feed your cartridges in one by one to build a local catalog you can search in
milliseconds with the drive turned off. When you need a project back, queue the files or folders
you want, load the cartridge it asks for, and restore them to disk, verified against the tape's MD5
or XXH64 checksums on LTFS and checked block by block on BRU.

![LTO App showing the Scan tab, search bar, and Tape shelf](docs/screenshot.png)

## Why it is safe on irreplaceable tapes

LTO App cannot write to, format, or erase a tape.

- **No tape-writing code exists in this repository.** There is no writer, formatter, or build flag
  to enable one.
- **A 12-command hardware allowlist.** Every drive command passes through one gate in
  `bin/lto_read` (`cdb_allowed` in `src/lto_scsi.h`). It permits only 12 read and positioning SCSI
  opcodes: `TEST UNIT READY`, `REWIND`, `READ(6)`, `SPACE(6)`, `INQUIRY`, `MODE SENSE(6)`,
  `MODE SENSE(10)`, `LOAD/UNLOAD` (eject only; the load bit is refused), `READ POSITION`,
  `LOG SENSE`, `READ ATTRIBUTE`, and `LOCATE(16)`. Any other opcode aborts the process before it
  ever reaches the drive.
- **Proven on every build.** `make check-readonly` runs automatically whenever the app builds. It
  tests all 256 possible SCSI opcodes against that gate, verifies that macOS's `ExecuteTaskSync`
  call can only be reached through it, and confirms that no compile-time switch can turn it off.

Restores write only into a new dated folder on your Mac's disk, never to the tape.

## Install

```sh
git clone https://github.com/ericmrothman/lto-app.git
cd lto-app
./install.sh
```

`install.sh` compiles the app from source in about five seconds, places `LTO App.app` in
`/Applications` (or `~/Applications` if your account cannot write there, never using `sudo`), and
opens it.

Because the app compiles right on your Mac, macOS does not mark it as a quarantined web download,
so Gatekeeper's "unidentified developer" warning never appears. The build uses only Apple's Command
Line Tools (`clang`, `swiftc`, `make`, and the system `python3`), with no Homebrew, pip, or npm. If
the Command Line Tools aren't installed yet, `install.sh` opens Apple's installer; run
`./install.sh` again once it finishes.

To update later, run `git pull` and `./install.sh`. Your catalogs live outside the app bundle, so
reinstalling never touches them.

### Requirements

- **macOS 12 or later**, Apple silicon or Intel.
- **An LTO drive visible to macOS**, typically a SAS or Fibre Channel deck connected through a
  Thunderbolt HBA (ATTO, Promise, and similar). You only need your HBA vendor's macOS driver so the
  OS can see the deck, **not** LTFS, macFUSE, or BRU. Under the hood, LTO App opens the first
  sequential-access SCSI device (`Peripheral Device Type 1`) macOS reports through IOKit. Tested on
  an HP Ultrium 5 (LTO-5) SAS drive over an ATTO ExpressSAS HBA in a Thunderbolt chassis.
- **Exclusive drive access.** Quit other tape software (LTFS, BRU, YoYotta, Canister) before
  scanning or restoring. If another program is holding the drive, LTO App tells you right away.

## What tapes it reads

| Tape format | Cataloging | Restore | Verification & format limits |
| :--- | :--- | :--- | :--- |
| **LTFS** | Seconds (reads index only) | Files, folders, or full tape | Verified against MD5 (`com.yoyotta.ch.md5`) or XXH64 (`ltfs.hash.xxhash64sum`). Symbolic links are cataloged in the file tree but skipped during restore. |
| **BRU PE** | Seconds for header; ~1–3 hr deep scan on LTO-5 for full file list | Files, folders, full tape, and multi-tape spanned sets | Standard BRU PE archives (including normal LTO hardware drive compression). Verified block by block (block numbers, file sequence, and path). BRU's header format caps paths at 128 bytes; longer paths are cut short on tape and flagged. |
| **BRU PE** (with `-Z` software flag) | Header and deep-scan file list | Not supported (requires BRU) | Rare legacy `bru -Z` software compression (off by default in BRU PE on LTO), detected from the archive header's recorded command line. |
| **`tar` / encrypted** | Identified during scan | Not supported | Reports what kind of tape is in the drive rather than failing mysteriously. |

### LTFS tapes

Every LTO cartridge carries a tiny contactless memory chip inside its shell. When you scan an LTFS
tape, LTO App reads the volume coherency pointer from that chip first, seeks straight to the newest
XML index, and catalogs the cartridge in seconds without winding through your media files. If a
tape lost power before closing cleanly, the scan walks backward from the end of the data partition
to recover the last complete index it can find, skips any index cut off mid-write, and tells you
which generation it recovered.

During a restore, LTO App reads only the cartridge currently in the drive, sorted into physical
tape order so the deck streams forward in one pass. Each file is hashed as it comes off tape and
checked against its recorded MD5 (or XXH64 if no MD5 was stored), with any mismatch reported
explicitly.

### BRU PE tapes

BRU tapes store no central directory; files sit end to end across the tape. A quick scan reads
block 0 (volume label, write date, host machine, and original `bru` command line) and marks the
cartridge as needing a deep scan. Tick **Deep scan BRU** before scanning (or run
`./lto_catalog.py deepscan`) to stream the whole cartridge and catalog every archive and file.

Multi-tape spanned BRU sets link together automatically. A continuation cartridge borrows its title
from the set's first tape as `Label (vol 2)`. When a large file splits across two cartridges, LTO
App restores `name.part1-of-2` from the first tape and `name.part2-of-2` from the next, writing a
`JOIN.txt` beside them with the exact `cat` command to stitch the parts back together. (If you
restore from a continuation cartridge whose first volume is not in your catalog, the original
command line isn't known upfront, so `-Z` compression cannot be ruled out in advance, though every
block header is still verified.)

### A/B mirror tapes

Post houses often write two identical cartridges (an A and B copy) for the same job. When a scanned
tape holds the exact same files as one already in your catalog (matching paths, sizes, and
modification times while ignoring macOS volume litter like `.DS_Store`, AppleDouble `._` files,
`Icon\r`, `.Spotlight-V100`, `.Trashes`, and `.fseventsd`), LTO App records the second cartridge's
serial and health as a **mirror** without duplicating millions of file rows. Either cartridge can
fulfill a restore; if the primary tape recorded Finder litter that the mirror lacks, those litter
files are quietly skipped rather than counted as missing.

## How a session works

1. **Feed the stack.** Click **Scan tape** for one cartridge (with **Deep scan BRU** checked for
   BRU archives), or click **Start conveyor** to work through a stack hands-free: each time you
   slide a tape in, LTO App catalogs it, ejects it, plays a chime, and waits for the next one.
2. **Search and organize offline.** Once cataloged, your tapes are searchable with the drive
   powered down. Type 3 or more characters to match any part of a file or folder path across every
   tape. Browse merged folder trees across all cartridges in **All files** (and export CSVs), or
   drag tapes into custom order on the **Tape shelf** and add your own barcode, label, and notes.
   Those edits live only in your catalog and never touch the tape.
3. **Pull and restore.** Queue individual files, folders, or entire tapes into the **Restore** tab.
   LTO App tells you which cartridges you'll need, restores each loaded tape into a fresh dated
   folder, and adds a ` (2)` suffix if two restored items share a name so nothing on disk is ever
   overwritten.

**File > Open in Browser** opens the same live interface in your default web browser.

### Managing and sharing catalogs

A catalog is a regular folder holding `catalog.db` and, after your first scan, `indexes/`. On first
launch LTO App offers to create a new catalog or open an existing one, and you can keep separate
catalogs (one per client or show, say) from the **Catalog** menu:

- **New catalog…** creates a folder with a fresh empty database.
- **Open catalog…** opens any `.db` catalog. A standalone file named `Archive.db` keeps its saved
  tape indexes beside it in `Archive indexes/`. If the file is locked or sits on a read-only drive,
  it opens in read-only mode: search, folder browsing, CSV export, and restores all still work.
- **Export copy…** saves a clean copy to hand off to a collaborator: either a single browse-only
  `.db` file, or a full folder including `indexes/` so they can run restores too.

Keep working catalogs on a local disk rather than inside iCloud Drive, Dropbox, or network shares,
where background sync can corrupt an active SQLite database. The app warns you if a catalog sits in
a synced or network folder.

## Command line

Every catalog and restore operation also runs from Terminal. By default the CLI uses whichever
catalog is currently open in LTO App; pass `--db` (or set `LTO_CATALOG_DB`) to target another.

```sh
make                                          # build bin/lto_read (install.sh already runs this)
./lto_catalog.py scan --notes "Client master" # catalog the tape in the drive
./lto_catalog.py watch --eject                # conveyor mode: scan and eject each tape you insert
./lto_catalog.py deepscan --eject             # read an entire BRU tape and catalog every file
./lto_catalog.py tapes                        # list all cataloged tapes
./lto_catalog.py show LTO01A                  # health, usage, and top-level folders for one tape
./lto_catalog.py search "Clip_007" --tape LTO01A
./lto_catalog.py restore LTO01A --path /Projects/Film --dest ~/Desktop/Restores
./lto_catalog.py restore LTO01B --all --dest ~/Desktop/Restores
./lto_catalog.py remove LTO01A                # remove a tape from the catalog (prompts first)
./lto_catalog.py --db ~/Tapes/Archive/catalog.db tapes
```

You can refer to any tape by its barcode, label, or cartridge serial. Only one process talks to the
tape drive at a time: the app, CLI, and web server coordinate through a shared lock in
`~/Library/Application Support/LTO Catalog/` (which also holds `settings.json`).

## Architecture

```
src/lto_read.c   bin/lto_read: one SCSI operation per process, emitting JSON on stdout. Long reads
                 (bru-scan, extract) stream progress and stop cleanly after the read in flight.
src/lto_scsi.h   the IOKit SCSI layer, 12-opcode allowlist, sense decoding, JSON, MD5, and XXH64
src/lto_sim.h    a read-only SCSI tape drive simulator (set LTO_SIM_TAPE=<folder>)
lto/             Python 3.9 standard-library package: scan orchestration, LTFS XML parser, BRU
                 deep-scan parser, restore planner/verifier, and SQLite catalog + trigram FTS5
lto_catalog.py   command-line interface
lto_web.py       local HTTP server on 127.0.0.1:8765: one worker thread owns the drive and streams
                 live state to the UI over Server-Sent Events
web/             index.html, app.js, and style.css (no bundler or build step); Hanken Grotesk (OFL)
macos/           LTO App.app: native WKWebView shell, menus, file panels, and generated app icon
tests/           sim_suite.py: builds synthetic LTFS and BRU tapes in Python and tests end-to-end
                 through the SCSI simulator; ui_webkit.py: headless WebKit UI suite (Playwright)
```

The catalog runs on SQLite in WAL mode with an external-content trigram FTS5 index over paths.
`indexes/` preserves the raw metadata read during each scan (LTFS index XML, cartridge memory dumps,
BRU block 0 headers, and BRU deep-scan file records) so restores can plan exact block offsets
offline. Paths inside `catalog.db` are stored relative to the catalog folder so you can move or
rename the folder freely.

`lto_web.py` binds exclusively to `127.0.0.1` for single-user local access, validates `Host` and
`Origin` headers, and requires a custom header on every state-changing request.

To run the simulator test suite locally (no tape drive required):

```sh
make && /usr/bin/python3 tests/sim_suite.py
```

## Operational notes

- **One tape drive at a time.** LTO App opens the first sequential-access device macOS reports.
- **Keep laptop lids open during long jobs.** LTO App holds a macOS power assertion so an idle Mac
  won't fall asleep mid-scan or mid-restore, but closing a MacBook lid still forces system sleep.
- **Deep-scan progress is an estimate.** Cartridge memory reports space used *after* hardware tape
  compression, so BRU deep-scan percentages and remaining-time estimates adjust as reading
  proceeds.
- **TapeAlert flags reflect the cartridge's last session.** TapeAlert warnings are read from the
  cartridge's memory chip and describe whichever drive and session used the tape most recently.

## License

MIT. See [LICENSE](LICENSE).
