#!/bin/bash
# Build LTO App on this Mac and install it in /Applications (or ~/Applications if you cannot write
# there). Needs only Apple's Command Line Tools. Never uses sudo, never touches a tape or a catalog.
# Set APPDIR to install somewhere else: APPDIR=~/Apps ./install.sh
set -euo pipefail
cd "$(dirname "$0")"

if [ "$(uname -s)" != "Darwin" ]; then
  echo "LTO App runs on macOS only." >&2
  exit 1
fi

# clang, swiftc, make and python3 come with the Command Line Tools. An old install can lack swiftc.
if ! dev=$(xcode-select -p 2>/dev/null) || [ ! -d "$dev" ] || ! xcrun --find swiftc >/dev/null 2>&1; then
  echo "LTO App is built with Apple's Command Line Tools (clang, swiftc, make, python3)."
  echo "Opening Apple's installer. When it has finished, run ./install.sh again."
  xcode-select --install >/dev/null 2>&1 || true
  exit 1
fi

if [ -z "${APPDIR:-}" ]; then
  if [ -w /Applications ]; then APPDIR=/Applications; else APPDIR="$HOME/Applications"; fi
fi

make install APPDIR="$APPDIR"
open "$APPDIR/LTO App.app"
