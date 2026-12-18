"""LTO tape catalog library (Python 3.9 stdlib only). Imports point one way, top to bottom:

    common   paths, units, settings, helpers
    alerts   TapeAlert flags, sizes, health
    bruhdr   BRU header parsers
    drive    bin/lto_read runner, drive lock, MAM
    db       schema, migrations, ingest, search, renames
    queries  read-side queries for the web app
    ltfs     LTFS index parse and ingest
    bru      BRU deep scan and NDJSON ingest
    restore  restore plans, staging, MD5 checks
    scan     scan entry point

lto_catalog.py re-exports all of it and holds the CLI.
"""
