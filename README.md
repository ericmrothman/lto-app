# LTO App

Catalog and restore **LTFS** and legacy **BRU PE** LTO tapes natively on Apple silicon and Intel
Macs. Put a tape in the drive and the catalog records what is on it: the cartridge's identity and
health, and every file and folder with its size, date and checksums. Search and browse every tape
without one loaded, then restore files, folders or whole tapes, verified against the tape's own
checksums.

## Why it is safe on irreplaceable tapes

LTO App never sends a command that writes to a tape.

- **There is no tape-writing code in this repository.** Nothing here can write, format or erase a
  tape.
- **Only 12 drive commands are allowed.** Every command goes through one function in
  `bin/lto_read`. It checks a compiled-in allowlist of 12 read-only SCSI opcodes (TEST UNIT
  READY, REWIND, READ, SPACE, INQUIRY, MODE SENSE, LOAD/UNLOAD, READ POSITION, LOG SENSE, READ
  ATTRIBUTE, LOCATE). Anything else aborts the program before it reaches the drive, and so does
  LOAD (only unload is allowed).
- **Every build proves it.** `make check-readonly` runs on every app build. It runs all 256
  possible opcodes through that check. It also confirms that the one IOKit call that executes a
  command can only be reached through the allowlist, and that no build switch can turn it off.

A restore writes files to your Mac's disk, never to the tape.

## Install

```sh
git clone https://github.com/ericmrothman/lto-app.git
cd lto-app
./install.sh
```

`install.sh` builds the app from source, installs it in `/Applications` (or `~/Applications` if
you cannot write there, never with sudo) and opens it. The build takes a few seconds.

Because the app is built on your Mac, macOS does not quarantine it. Gatekeeper's "unidentified
developer" warning never appears and no notarization is needed. There is nothing else to
install: the build uses only Apple's Command Line Tools (`clang`, `swiftc`, `make` and the
system `python3`), with no Homebrew, pip or npm. If the Command Line Tools are missing,
`install.sh` opens Apple's installer; run it again once that finishes.

To update, `git pull` and run `./install.sh` again. Your catalogs live outside the app, so
reinstalling never touches them.

### Requirements

- macOS 12 or later, Apple silicon or Intel.
- An LTO drive that macOS can see. LTO App uses the first SCSI device with Peripheral Device Type 1
  (sequential access) through IOKit. It has been tested with an HP Ultrium 5 (LTO-5) SAS drive on
  an ATTO ExpressSAS HBA in a Thunderbolt chassis. Other drives that macOS exposes the same way
  should work. A SAS drive needs the HBA vendor's macOS driver.
- LTO App takes exclusive access to the drive. Quit other tape software (LTFS, BRU, YoYotta)
  first; the app tells you when something else holds the drive.

## Using it

The window has **Scan** and **Restore** on top and the **Tape shelf** and **All files** below.

- **Scan tape** catalogs the tape in the drive (tick **Deep scan BRU** to read BRU tapes in full).
  **Start conveyor** keeps going: insert a tape and it scans, ejects and chimes, then waits for
  the next one.
- **Search** finds any part of a file or folder name on every tape (3 characters minimum).
- **All files** lists or browses every tape at once, with folders merged across tapes, and
  exports CSV.
- The tape shelf keeps your own barcode, label and notes for each tape, in an order you set by
  dragging. Renaming a tape here never changes the tape itself.
- **Restore** copies the selected files, folders or tapes into a new dated folder.

**File > Open in Browser** opens the same page in your web browser.

## Catalogs

A catalog is a folder holding `catalog.db` and, after the first scan, `indexes/`. The first time
you open the app, it offers to create a new catalog or open an existing one. You can keep several
(one per client, say) and switch between them from the **Catalog** menu:

- **New catalog…** creates a folder with an empty catalog.
- **Open catalog…** opens any catalog `.db`. A file named `Archive.db` keeps its indexes in
  `Archive indexes/` beside it. A catalog on a locked file or a read-only volume opens read-only:
  search, browse, CSV export and restore still work.
- **Export copy…** writes a copy to share: a single browse-only `.db`, or the full folder with
  the tape indexes, which can also restore.

Keep catalogs out of iCloud Drive, Dropbox and network volumes, where sync can corrupt a database
in use. The app warns when one is there.

## LTFS tapes

A scan reads the cartridge memory, the LTFS label and the newest index; it never reads file
data. It finds the index from the volume coherency information in cartridge memory. If a tape was
not closed cleanly, the scan walks the data partition back to the last complete index it can
find, skips an index cut off mid-write, and tells you which generation it cataloged.

A restore reads only the cartridge in the drive, in tape order. It hashes every file as it reads
it and compares the result with the MD5 in the tape's index (`com.yoyotta.ch.md5`). A file that
has only an XXH64 (`ltfs.hash.xxhash64sum`) is checked against that instead. Mismatches are
reported. Nothing is overwritten: a name clash gets a ` (2)` suffix.

## BRU PE tapes

BRU tapes have no index. A scan reads the BRU volume header (label, write time, host and command
line) and marks the tape as needing a deep scan. Tick **Deep scan BRU** before scanning (or run
`lto_catalog.py deepscan`) to read the whole tape and list every archive and file. On LTO-5 that
takes one to three hours.

Multi-tape BRU sets are recognized. A continuation volume borrows its name from the set's first
tape, as `Label (vol 2)`. A file split across two tapes is restored in parts: `name.part1-of-2`
from one tape and `name.part2-of-2` from the next. A `JOIN.txt` beside them gives the `cat`
command that joins them.

BRU keeps no checksums, so restored BRU files are checked block by block (block numbers, file
sequence and path) rather than against a hash.

## Mirror tapes

A tape that holds exactly the same files as a tape already in the catalog (an A/B copy) is
cataloged as its mirror. "The same files" means the same paths, sizes and modification times.
Finder and volume litter is ignored (`.DS_Store`, AppleDouble `._` files, `Icon\r`,
`.Spotlight-V100`, `.Trashes`, `.fseventsd` and so on). A mirror keeps its own cartridge data, but
its files are not stored twice. Either cartridge restores the files. Litter that the primary
holds and the mirror does not is skipped, not failed.

## Command line

The same catalog from Terminal. Commands use the catalog open in the app; `--db` (or the
`LTO_CATALOG_DB` environment variable) names another.

```sh
make                                          # build bin/lto_read (install.sh does this for you)
./lto_catalog.py scan --box "Shelf 3"         # catalog the tape in the drive
./lto_catalog.py watch --eject                # conveyor: scan each tape you insert
./lto_catalog.py deepscan                     # read a whole BRU tape
./lto_catalog.py tapes                        # list cataloged tapes
./lto_catalog.py show LTO01A                  # one tape: health, contents, top folders
./lto_catalog.py search "Clip #7" --tape LTO01A
./lto_catalog.py restore LTO01A --path /Projects/Film --dest ~/Desktop/Restores
./lto_catalog.py restore LTO01B --all --dest ~/Desktop/Restores
./lto_catalog.py remove LTO01A                # take a tape out of the catalog (asks first)
./lto_catalog.py --db ~/Tapes/Archive/catalog.db tapes
```

A tape is named by barcode, label or cartridge serial. One program at a time uses the drive. The
app, the CLI and the browser server share a lock in
`~/Library/Application Support/LTO Catalog/`, which also holds `settings.json`.

## Architecture

```
src/lto_read.c   bin/lto_read: one SCSI operation per run, one JSON object on stdout. Long reads
                 (bru-scan, extract) stream progress and stop cleanly after the read in flight.
src/lto_scsi.h   the SCSI layer: IOKit, the opcode allowlist, sense data, JSON, MD5 and XXH64
src/lto_sim.h    a read-only tape drive simulator at the SCSI command level (LTO_SIM_TAPE=<folder>)
lto/             the library (Python 3.9 standard library only): scan, LTFS index parsing, BRU
                 deep scan, restore planning and verification, the SQLite catalog and search
lto_catalog.py   the command line
lto_web.py       the local server on 127.0.0.1:8765: one worker thread owns the drive, and the
                 page gets live state over server-sent events
web/             index.html, app.js and style.css, with no build step; Hanken Grotesk font (OFL)
macos/           LTO App.app: a WKWebView window with native panels and menus, and the icon
tests/           sim_suite.py: LTFS and BRU tapes built in Python and run through the simulator
                 (no drive needed); ui_webkit.py: the page in headless WebKit (needs Playwright)
```

The catalog is SQLite (WAL) with a trigram full-text index over paths. `indexes/` keeps what
each scan read from tape: the LTFS index XML, the cartridge memory dump, BRU block 0 and the BRU
deep-scan file lists. Restores plan their reads from these files. The database stores their
paths relative to the catalog folder, so you can move or rename the folder.

The server answers only on 127.0.0.1, checks the Host and Origin headers, and needs a custom
header on every request that changes something.

To run the tests: `make && /usr/bin/python3 tests/sim_suite.py`.

## Limitations

- BRU archives written with compression (`-Z`) cannot be restored here; use BRU for those. If a
  BRU tape's command line is unknown (a continuation tape whose first tape is not cataloged),
  compression cannot be ruled out, though every block is still checked.
- BRU stores at most 128 bytes of each path. Longer paths are cut short in the catalog and
  flagged.
- tar tapes are detected but not listed. Encrypted tapes are only detected.
- LTFS symbolic links are cataloged but not restored.
- One drive: the first sequential-access device macOS reports.
- Deep-scan progress and time left are estimates, because the cartridge memory reports space used
  after drive compression.
- TapeAlert flags come from the cartridge memory and describe the session that last used the tape,
  which may have been on another drive.
- The server has no login. It is for one person on one Mac.
- The app keeps the Mac awake during tape jobs, but a laptop still sleeps when its lid closes.

## License

MIT. See [LICENSE](LICENSE).
