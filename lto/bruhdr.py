"""Pure parsers for BRU PE tape headers: block 0 of a first tape and of a continuation volume."""
import datetime as dt
import re


# --------------------------------------------------------------------------- #
# BRU PE volume header (block 0). Fixed-width layout verified on a BRU PE tape:
#   0x80..0xAF  six 8-byte space-padded hex fields (0x98 = write time, 0xA0 = buffer size)
#   0xB0..0xB3  magic '1234'
#   0x1D0       archive label (-L), NUL-terminated
#   0x210/0x219/0x222/0x234  9-byte slots: OS, host, OS release, arch
#   0x2A1       command line, NUL-terminated
# --------------------------------------------------------------------------- #
BRU_MAGIC = b"1234"
BRU_SIGNATURE = b"*** BRU BACKUP DATA ***"


def is_bru_block(data):
    return len(data) >= 0x240 and data[0xB0:0xB4] == BRU_MAGIC and BRU_SIGNATURE in data


def _bru_str(data, off, maxlen):
    """NUL-terminated printable ASCII at a fixed offset; anything else -> ''."""
    raw = data[off:off + maxlen].split(b"\0", 1)[0]
    if not raw or any(c < 0x20 or c > 0x7E for c in raw):
        return ""
    return raw.decode("ascii").strip()


def _bru_hex(data, off):
    s = data[off:off + 8].decode("ascii", "replace").strip()
    return int(s, 16) if s and re.fullmatch(r"[0-9a-fA-F]{1,8}", s) else None


def parse_bru_header(raw_bytes):
    data = bytes(raw_bytes or b"")
    if not is_bru_block(data):
        return None
    hex_fields = [_bru_hex(data, off) for off in range(0x80, 0xB0, 8)]
    ts, bufsize = hex_fields[3], hex_fields[4]
    format_time = None
    if ts is not None and 631152000 <= ts < 4102444800:        # 1990-01-01 .. 2100-01-01 UTC
        format_time = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    h = {
        "magic": BRU_MAGIC.decode(),
        "hex_fields": hex_fields,
        "timestamp": ts if format_time else None,
        "format_time": format_time,
        "bufsize": bufsize or None,
        "label": _bru_str(data, 0x1D0, 64),
        "os": _bru_str(data, 0x210, 9),
        "host": _bru_str(data, 0x219, 9),
        "release": _bru_str(data, 0x222, 9),
        "arch": _bru_str(data, 0x234, 9),
        "command": _bru_str(data, 0x2A1, 512),
    }
    sysinfo = " ".join(x for x in (h["os"], h["release"]) if x)
    inner = ", ".join(x for x in (h["host"], sysinfo) if x)
    h["creator"] = f"BRU PE ({inner})" if inner else "BRU PE"
    return h


def _bru_iso(ts):
    if ts is not None and 631152000 <= ts < 4102444800:        # 1990-01-01 .. 2100-01-01 UTC
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def _bru_hexn(data, off, n):
    """Exactly n bytes of space-padded hex (all digits, no junk); None otherwise."""
    s = data[off:off + n].decode("ascii", "replace").strip(" ")
    return int(s, 16) if s and re.fullmatch(r"[0-9a-fA-F]+", s) else None


BRU_CONT_MAGICS = (b"2345", b"3456", b"6789", b"4567")


def parse_bru_continuation(raw_bytes):
    """Block 0 of a BRU PE continuation tape (Volume 2, 3, ...): no 1234 archive header; the tape starts
    mid-archive on an ordinary file/data/xattr/trailer block. Every block carries blk_num (0x88), arch_ts
    (0x98), bufsize (0xA0) and the 0-based volume number (0xB4). When block 1 is available it must
    continue block 0 (blk_num + 1, same arch_ts) so random data cannot pass."""
    data = bytes(raw_bytes or b"")
    if len(data) < 0x100 or data[0xB0:0xB4] not in BRU_CONT_MAGICS:
        return None
    blk, ts, bufsize = _bru_hexn(data, 0x88, 8), _bru_hexn(data, 0x98, 8), _bru_hexn(data, 0xA0, 8)
    vol = _bru_hexn(data, 0xB4, 4)
    format_time = _bru_iso(ts)
    if not (blk and format_time and bufsize and 0x800 <= bufsize <= 0x1000000 and vol):
        return None
    if len(data) >= 4096:
        b1 = data[2048:4096]
        if _bru_hexn(b1, 0x88, 8) != blk + 1 or _bru_hexn(b1, 0x98, 8) != ts:
            return None
    return {
        "magic": data[0xB0:0xB4].decode(),
        "hex_fields": [_bru_hex(data, off) for off in range(0x80, 0xB0, 8)],
        "timestamp": ts,
        "format_time": format_time,
        "bufsize": bufsize,
        "label": "",
        "os": "", "host": "", "release": "", "arch": "", "command": "",
        "creator": "BRU PE",
        "continuation": True,
        "volume": vol + 1,
        "first_block": blk,
    }


def parse_bru_any(raw_bytes):
    """A BRU PE first tape (1234 header) or a continuation volume; None if neither."""
    return parse_bru_header(raw_bytes) or parse_bru_continuation(raw_bytes)


def bru_tape_fields(h):
    return {"label": h["label"] or None, "format_time": h["format_time"], "creator": h["creator"]}


_BRU_PLACEHOLDER = re.compile(r"(\(vol \d+\)$)|(^BRU continuation)")


def is_bru_placeholder_label(label):
    """Empty, or a label this program made up for a continuation tape."""
    return not label or bool(_BRU_PLACEHOLDER.search(label))
