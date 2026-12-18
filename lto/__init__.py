"""LTO tape catalog library (Python 3.9 stdlib only). Reads tapes, never writes them. Dependencies point one way, top to bottom:

    common   paths, units, ScanError, small helpers
    alerts   TapeAlert flags, human-readable sizes and health
    bruhdr   BRU block-0 and continuation header parsers (pure)
    drive    bin/lto_read runner, drive lock, MAM helpers
    db       schema, migrations, ingest, folder totals, search, renames, shelf order
    queries  read-side catalog queries for the web app: tapes, browse, search, All files, CSV
    ltfs     LTFS index parsing and ingest, the LTFS part of a scan
    bru      BRU deep scan and NDJSON ingest
    restore  restore plans, staging, MD5 checks
    scan     scan the tape in the drive

lto_catalog.py re-exports all of it and holds the CLI.
"""
