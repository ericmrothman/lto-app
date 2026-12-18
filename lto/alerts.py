"""TapeAlert flags and the human-readable strings built from them (sizes, health)."""
from .common import GIB


# --------------------------------------------------------------------------- #
# TapeAlert (T10 SSC-4 / LTO): the single source of truth for flag names.
# MAM attribute 0x0002 holds the flags left by the drive that last loaded/unloaded
# the tape, so every flag is history from that session, not a live drive reading.
# --------------------------------------------------------------------------- #
# flag: (name, T10 spec severity, catalog impact, plain-English summary)
_MEDIA = "Problem with this tape's media or cartridge."
_DRIVE = "Drive needed attention during the session that last used this tape."
TAPE_ALERT_FLAGS = {
    1: ("Read warning", "warning", "warn", "The drive had trouble reading this tape (recovered)."),
    2: ("Write warning", "warning", "warn", "The drive had trouble writing this tape (recovered)."),
    3: ("Hard error", "warning", "bad", "An unrecoverable read, write or positioning error occurred."),
    4: ("Media", "critical", "bad", "The tape is damaged or faulty; data may be at risk."),
    5: ("Read failure", "critical", "bad", "The drive could not read data from this tape."),
    6: ("Write failure", "critical", "bad", "The drive could not write data to this tape."),
    7: ("Media life", "warning", "bad", "This tape has reached the end of its rated life."),
    8: ("Not data grade", "warning", "bad", "The cartridge is not data-grade media."),
    9: ("Write protect", "critical", "info", "A write was attempted while the tape was write-protected."),
    10: ("No removal", "informational", "info", "Software prevented removal while the tape was in use."),
    11: ("Cleaning media", "informational", "info", "This is a cleaning cartridge."),
    12: ("Unsupported format", "informational", "bad", "The tape format is not supported by the drive."),
    13: ("Recoverable mechanical cartridge failure", "critical", "bad", _MEDIA),
    14: ("Unrecoverable mechanical cartridge failure", "critical", "bad", _MEDIA),
    15: ("Cartridge memory failure", "warning", "bad", "The cartridge memory chip failed."),
    16: ("Forced eject", "critical", "bad", "The tape was manually ejected while in use."),
    17: ("Read-only format", "warning", "info", "The tape is in a read-only format for this drive."),
    18: ("Tape directory corrupted on load", "warning", "bad", "The tape directory was corrupted; reads may be slow."),
    19: ("Nearing media life", "informational", "bad", "This tape is nearing the end of its rated life."),
    20: ("Clean now", "critical", "warn", "The drive that last used this tape needed cleaning."),
    21: ("Clean periodic", "warning", "warn", "The drive that last used this tape was due for routine cleaning."),
    22: ("Expired cleaning media", "critical", "warn", "A worn-out cleaning cartridge was used."),
    23: ("Invalid cleaning tape", "critical", "warn", "An invalid cleaning cartridge was used."),
    24: ("Retension requested", "warning", "warn", "The drive asked for the tape to be retensioned."),
    25: ("Dual-port interface error", "warning", "warn", _DRIVE),
    26: ("Cooling fan failure", "warning", "warn", _DRIVE),
    27: ("Power supply failure", "warning", "warn", _DRIVE),
    28: ("Power consumption", "warning", "warn", _DRIVE),
    29: ("Drive maintenance", "warning", "warn", _DRIVE),
    30: ("Hardware A", "critical", "warn", "The drive that last used this tape reported a hardware fault."),
    31: ("Hardware B", "critical", "warn", "The drive that last used this tape reported a hardware fault."),
    32: ("Interface", "warning", "warn", "The drive that last used this tape reported a host-interface problem."),
    33: ("Eject media", "critical", "warn", "The drive asked for the tape to be ejected and reloaded."),
    34: ("Microcode update fail", "warning", "warn", _DRIVE),
    35: ("Drive humidity", "warning", "warn", _DRIVE),
    36: ("Drive temperature", "warning", "warn", _DRIVE),
    37: ("Drive voltage", "warning", "warn", _DRIVE),
    38: ("Predictive failure", "critical", "warn", "The drive that last used this tape predicted its own failure."),
    39: ("Diagnostics required", "warning", "warn", _DRIVE),
    49: ("Diminished native capacity", "informational", "warn", "The tape's usable capacity was reduced."),
    50: ("Lost statistics", "warning", "info", "Usage statistics were lost at some point (often a power-off or reset)."),
    51: ("Tape directory invalid at unload", "warning", "bad", "The tape directory was not written cleanly at unload."),
    52: ("Tape system area write failure", "critical", "bad", "The tape's system area could not be written."),
    53: ("Tape system area read failure", "critical", "bad", "The tape's system area could not be read."),
    54: ("No start of data", "critical", "bad", "The start of data could not be found on the tape."),
    55: ("Loading failure", "critical", "bad", "The tape could not be loaded or threaded."),
    56: ("Unrecoverable unload failure", "critical", "bad", "The tape could not be unloaded."),
    57: ("Automation interface failure", "critical", "warn", _DRIVE),
    58: ("Firmware failure", "warning", "warn", _DRIVE),
    59: ("WORM integrity check failed", "warning", "bad", "The WORM cartridge failed its integrity check."),
    60: ("WORM overwrite attempted", "warning", "warn", "An overwrite of WORM data was attempted."),
}
for _n in range(40, 49):
    TAPE_ALERT_FLAGS[_n] = (f"Obsolete flag {_n} (loader)", "warning", "warn", _DRIVE)
for _n in range(61, 65):
    TAPE_ALERT_FLAGS[_n] = (f"Reserved flag {_n}", "unknown", "warn", "Undefined flag; check the drive's documentation.")
IMPACT_RANK = {"none": 0, "info": 1, "warn": 2, "bad": 3}


def decode_tape_alert(val):
    """MAM 0x0002 value (may be a signed SQLite int) -> list of set flags, MSB first (flag n = bit 64 - n)."""
    if not val:
        return []
    val = int(val) & ((1 << 64) - 1)
    out = []
    for n in range(1, 65):
        if val >> (64 - n) & 1:
            name, sev, impact, summary = TAPE_ALERT_FLAGS[n]
            out.append({"flag": n, "name": name, "spec_severity": sev, "impact": impact, "summary": summary})
    return out


def tape_alert_impact(flags):
    return max((f["impact"] for f in flags), key=IMPACT_RANK.get, default="none")


def tape_health(tape_alert, coherent):
    """-> (flags, impact, health_ok). Informational flags alone keep a tape healthy."""
    flags = decode_tape_alert(tape_alert)
    impact = tape_alert_impact(flags)
    return flags, impact, impact in ("none", "info") and coherent != 0


def human(n):
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def gib(n):
    return "-" if n is None else f"{n / GIB:,.0f}"


def alert_str(v):
    if v is None:
        return "-"
    v &= (1 << 64) - 1
    return "0" if v == 0 else f"0x{v:016X}"


def alert_names(v):
    flags = decode_tape_alert(v)
    return ", ".join(f["name"] for f in flags) if flags else ("-" if v is None else "clear")


def health_str(s):
    bits = []
    ta = s.get("tape_alert")
    flags = decode_tape_alert(ta)
    if not flags:
        bits.append("TapeAlert clear")
    else:
        impact = tape_alert_impact(flags)
        label = {"info": "TapeAlert info", "warn": "TapeAlert warning", "bad": "TapeAlert PROBLEM"}[impact]
        bits.append(f"{label}: {alert_names(ta)} (from the tape's previous load)")
    if s.get("load_count") is not None:
        bits.append(f"{s['load_count']} loads")
    c = s.get("coherent")
    bits.append({1: "coherent", 0: "NOT coherent (check warnings)", None: "coherency unknown"}[c])
    if s.get("total_bytes"):
        bits.append(f"{gib(s.get('used_bytes'))}/{gib(s['total_bytes'])} GiB used")
    return ", ".join(bits)
