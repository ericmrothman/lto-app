# make                bin/lto_read (universal: Apple silicon and Intel, macOS 12 or later)
# make check-readonly prove bin/lto_read cannot send a command that writes to the drive (every build runs it)
# make stage-app      the whole signed app at build/LTO App.app; safe while the app runs a tape job
# make app            LTO App.app in this folder, signed (ad hoc unless CODESIGN_IDENTITY is set).
#                     Refuses while a running LTO App server on $(LTO_PORT) is busy with a tape:
#                     replacing the bundle deletes the bin/lto_read a deep scan re-runs for every step.
# make install        make app, then copy LTO App.app into $(APPDIR): /Applications when you can write
#                     there, else ~/Applications. Never uses sudo. Same busy-tape guard as make app.

CC        = clang
MINOS     = 12.0
CFLAGS    = -O2 -Wall -Wextra -arch arm64 -arch x86_64 -mmacosx-version-min=$(MINOS)
LDFLAGS   = -framework IOKit -framework CoreFoundation
SWIFTC    = swiftc
SWIFTFLAGS = -swift-version 5 -O
BUILD     = build
APP       = LTO App.app
STAGE     = $(BUILD)/LTO App.app
SSERVER   = $(STAGE)/Contents/Resources/server
SIGN_ID   = $${CODESIGN_IDENTITY:--}
LTO_PORT ?= 8765
HEADERS   = src/lto_scsi.h src/lto_sim.h
APPDIR   ?= $(shell if [ -w /Applications ]; then echo /Applications; else echo "$(HOME)/Applications"; fi)

all: bin/lto_read

bin/lto_read: src/lto_read.c $(HEADERS)
	@mkdir -p bin
	$(CC) $(CFLAGS) -o $@ src/lto_read.c $(LDFLAGS)

# The reader may only ever send these opcodes: TEST UNIT READY, REWIND, READ(6), SPACE(6), INQUIRY,
# MODE SENSE(6), LOAD/UNLOAD (unload only), READ POSITION, LOG SENSE, MODE SENSE(10), READ ATTRIBUTE,
# LOCATE(16). Checked five ways:
#   1. lto_read.c never builds a CDB with a write opcode;
#   2. no build switch can turn the allowlist off;
#   3. the one IOKit call that runs a command (ExecuteTaskSync) appears once, in scsi_once, and scsi_once
#      is called only from scsi_exec, after the allowlist check;
#   4. the allowlist is exactly that set;
#   5. all 256 opcodes go through the compiled-in check (LOAD refused, UNLOAD allowed).
check-readonly: bin/lto_read
	@! grep -n -E '(\{ *|cdb\[0\] *= *)0x(0[Aa]|10|04|19|15|55|8[Dd]|4[Cc]|8[Aa]|80|93)\b' src/lto_read.c \
		|| { echo "check-readonly: src/lto_read.c builds a CDB with a write opcode" >&2; exit 1; }
	@! grep -rn 'LTO_[W]RITER' src Makefile \
		|| { echo "check-readonly: a writer build switch is back" >&2; exit 1; }
	@test "$$(grep -rho 'ExecuteTaskSync' src | wc -l | tr -d ' ')" = 1 \
		|| { echo "check-readonly: ExecuteTaskSync must appear exactly once in src/ (in scsi_once)" >&2; exit 1; }
	@awk 'FNR == 1 { fn = "" } \
		/^[A-Za-z].*[a-z_0-9]\(/ && !/;[ \t]*$$/ { match($$0, /[a-z_0-9]+\(/); fn = substr($$0, RSTART, RLENGTH - 1) } \
		/scsi_once\(/ && !/^[ \t]*(\*|\/\*|\/\/)/ && fn != "scsi_once" { n++; \
			if (fn != "scsi_exec") { print FILENAME ":" FNR ": scsi_once() called from " fn "(), not scsi_exec()"; bad = 1 } } \
		END { if (n != 2) { print "expected 2 scsi_once() calls, both in scsi_exec(); found " n; bad = 1 }; exit bad }' \
		src/*.c src/*.h >&2 || { echo "check-readonly: scsi_once() is reachable without the allowlist" >&2; exit 1; }
	@grep -q 'READER_OPCODES\[\] = { 0x00, 0x01, 0x08, 0x11, 0x12, 0x1A, 0x1B, 0x34, 0x4D, 0x5A, 0x8C, 0x92 };' src/lto_scsi.h \
		|| { echo "check-readonly: the reader's opcode allowlist changed" >&2; exit 1; }
	@mkdir -p $(BUILD)
	@printf '%s\n' '#include "../src/lto_scsi.h"' \
		'int main(void) { int bad = 0; uint8_t c[16] = {0};' \
		'  for (int op = 0; op < 256; op++) { c[0] = (uint8_t)op; c[4] = 0; int ok = cdb_allowed(c, 16), want = 0;' \
		'    for (size_t i = 0; i < sizeof READER_OPCODES; i++) if (READER_OPCODES[i] == op) want = 1;' \
		'    if (ok != want) { printf("opcode 0x%02X: allowed=%d\n", op, ok); bad = 1; } }' \
		'  c[0] = 0x1B; c[4] = 0x01; if (cdb_allowed(c, 6)) { printf("LOAD (0x1B, Load=1) allowed\n"); bad = 1; }' \
		'  c[4] = 0x00; if (!cdb_allowed(c, 6)) { printf("UNLOAD refused\n"); bad = 1; }' \
		'  puts(bad ? "check-readonly: FAILED" : "check-readonly: bin/lto_read can send only the 12 read-only opcodes (LOAD refused)");' \
		'  return bad; }' > $(BUILD)/check_readonly.c
	@$(CC) -O0 -w -o $(BUILD)/check_readonly $(BUILD)/check_readonly.c $(LDFLAGS)
	@$(BUILD)/check_readonly

$(BUILD)/LTOApp: macos/LTOApp.swift
	@mkdir -p $(BUILD)
	$(SWIFTC) $(SWIFTFLAGS) -target arm64-apple-macos$(MINOS) -o $(BUILD)/LTOApp-arm64 $<
	$(SWIFTC) $(SWIFTFLAGS) -target x86_64-apple-macos$(MINOS) -o $(BUILD)/LTOApp-x86_64 $<
	lipo -create -output $@ $(BUILD)/LTOApp-arm64 $(BUILD)/LTOApp-x86_64

$(BUILD)/AppIcon.icns: macos/make_icon.swift
	@mkdir -p $(BUILD)
	$(SWIFTC) $(SWIFTFLAGS) -o $(BUILD)/make_icon $<
	rm -rf $(BUILD)/AppIcon.iconset
	$(BUILD)/make_icon $(BUILD)/AppIcon.iconset
	iconutil -c icns -o $@ $(BUILD)/AppIcon.iconset

# The complete app, built and signed under build/. Never touches ./LTO App.app, so it is safe while
# that app is running a scan. check-readonly runs first, so every build shows its result. The server
# runs with python3 -B, and the bundle is checked for __pycache__ before signing: a .pyc written into a
# signed bundle breaks its signature. lto_read is signed on its own first, then the bundle.
stage-app: check-readonly bin/lto_read $(BUILD)/LTOApp $(BUILD)/AppIcon.icns
	rm -rf "$(STAGE)"
	mkdir -p "$(STAGE)/Contents/MacOS" "$(SSERVER)/bin" "$(SSERVER)/lto" "$(SSERVER)/web"
	cp macos/Info.plist "$(STAGE)/Contents/Info.plist"
	cp $(BUILD)/LTOApp "$(STAGE)/Contents/MacOS/LTOApp"
	cp $(BUILD)/AppIcon.icns "$(STAGE)/Contents/Resources/AppIcon.icns"
	cp lto_web.py lto_catalog.py "$(SSERVER)/"
	cp lto/*.py "$(SSERVER)/lto/"
	rsync -a --exclude '.*' --exclude '__pycache__' --exclude '*.pyc' web/ "$(SSERVER)/web/"
	cp bin/lto_read "$(SSERVER)/bin/lto_read"
	codesign --force --identifier com.ltocatalog.lto_read -s "$(SIGN_ID)" "$(SSERVER)/bin/lto_read"
	/usr/bin/python3 -B -E -s -c 'import sys; sys.path.insert(0, sys.argv[1]); import lto_web; print(lto_web.build_id())' \
		"$(SSERVER)" > "$(STAGE)/Contents/Resources/build-id"
	@if [ -n "$$(find "$(STAGE)" -name __pycache__ -o -name '*.pyc')" ]; then echo "__pycache__ in the bundle" >&2; exit 1; fi
	codesign --force --identifier com.ltocatalog.app -s "$(SIGN_ID)" "$(STAGE)"
	codesign --verify --deep --strict "$(STAGE)"
	@echo "Staged $(STAGE) (build $$(cat "$(STAGE)/Contents/Resources/build-id"))"

# Refuse while the LTO App server on $(LTO_PORT) reports a tape job. No server answering is fine;
# a server that answers with anything but activity "idle" (or answers garbage) is not.
guard-idle:
	@out=$$(curl -s -m 3 "http://127.0.0.1:$(LTO_PORT)/api/status" 2>/dev/null); rc=$$?; \
	if [ $$rc -eq 0 ] && [ -n "$$out" ]; then \
		act=$$(printf '%s' "$$out" | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin).get("activity") or "")' 2>/dev/null); \
		if [ "$$act" != "idle" ]; then \
			echo "LTO App on port $(LTO_PORT) is busy (activity: $${act:-unknown}). Not touching $(APP)." >&2; \
			echo "Wait for the tape job to finish, or run 'make stage-app' to build $(STAGE) now." >&2; \
			exit 1; \
		fi; \
	fi

app: guard-idle stage-app
	@$(MAKE) --no-print-directory guard-idle
	rm -rf "$(APP)"
	ditto "$(STAGE)" "$(APP)"
	codesign --verify --deep --strict "$(APP)"
	@# First build on this Mac, beside an existing catalog: the app opens that catalog. Never overwrites settings.
	@/usr/bin/python3 -B -E -s -c 'import os, sys; sys.path.insert(0, "."); from lto import common; \
		p, db = common.settings_path(), sys.argv[1]; \
		print("Settings: kept " + str(p)) if p.exists() else \
		(common.remember_catalog(db), print("Settings: the app opens " + db)) if os.path.isfile(db) else \
		print("Settings: none yet; the app starts on its welcome page")' "$(CURDIR)/catalog.db"
	@echo "Built $(APP)"

# The catalog lives outside the bundle (settings in ~/Library/Application Support/LTO Catalog, the
# catalog wherever you keep it), so replacing the installed app never touches it.
install: guard-idle app
	@mkdir -p "$(APPDIR)"
	@$(MAKE) --no-print-directory guard-idle
	rm -rf "$(APPDIR)/$(APP)"
	ditto "$(APP)" "$(APPDIR)/$(APP)"
	codesign --verify --deep --strict "$(APPDIR)/$(APP)"
	@echo "Installed $(APPDIR)/$(APP)"
	@if pgrep -f 'LTO App.app/Contents/MacOS/LTOApp' >/dev/null 2>&1; then \
		echo "LTO App is open: quit it and open it again to use the new build."; fi

clean: guard-idle
	rm -rf bin/lto_read $(BUILD) "$(APP)"

.PHONY: all app stage-app guard-idle check-readonly install clean
