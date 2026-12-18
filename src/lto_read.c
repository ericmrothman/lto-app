/*
 * lto_read — thin, stateless, one-operation-per-run SCSI CLI for an LTO tape
 * drive on macOS (SCSITaskLib user client).
 *
 * Every subcommand prints exactly one JSON object on stdout.
 * All CDBs are read-only (INQUIRY, TEST UNIT READY, READ POSITION, READ ATTRIBUTE,
 * MODE SENSE, LOG SENSE, REWIND, LOCATE, SPACE, READ) EXCEPT the explicit `unload`
 * subcommand (LOAD/UNLOAD with Load=0). lto_scsi.h enforces that list at run time:
 * any other opcode aborts the process before it reaches the drive.
 * bru-scan and extract are the long-running subcommands: they stream progress
 * lines and end with a {"type":"done"} line (see cmd_bru_scan, cmd_extract).
 * extract --verify-only reads and hashes (MD5 + XXH64) without writing a byte to disk.
 * LTO_SIM_TAPE=<dir> runs every subcommand against the simulator in lto_sim.h.
 *
 * Exit codes: 0 ok, 1 command-level failure (see JSON), 2 usage,
 *             3 device open failure, 128+signal forced interrupt.
 */
#include "lto_scsi.h"
/* ------------------------------------------------------------------ */
/* Subcommands                                                         */
/* ------------------------------------------------------------------ */
static int cmd_status(double timeout_s)
{
    uint8_t inq[96], vpd[256];
    memset(inq, 0, sizeof inq); memset(vpd, 0, sizeof vpd);
    scsi_result ri, rv;

    uint8_t c1[6] = { 0x12, 0x00, 0x00, 0x00, sizeof inq, 0x00 };
    scsi_exec(&ri, "INQUIRY", c1, 6, g_buf, sizeof inq, kSCSIDataTransfer_FromTargetToInitiator, T_SHORT_MS);
    memcpy(inq, g_buf, sizeof inq);
    size_t inq_n = ri.realized < sizeof inq ? (size_t)ri.realized : sizeof inq;

    uint8_t c2[6] = { 0x12, 0x01, 0x80, 0x00, 0xFF, 0x00 };   /* VPD 0x80 unit serial number */
    scsi_exec(&rv, "INQUIRY VPD 0x80", c2, 6, g_buf, 0xFF, kSCSIDataTransfer_FromTargetToInitiator, T_SHORT_MS);
    memcpy(vpd, g_buf, 0xFF);

    turwait_t w;
    tur_wait(&w, timeout_s, 0);

    position_t pos; int have_pos = 0;
    capacity_t cap; memset(&cap, 0, sizeof cap);
    modeinfo_t mi; memset(&mi, 0, sizeof mi);
    if (!strcmp(w.state, "ready")) { read_position(&pos); have_pos = 1; log_capacity(&cap); mode_info(&mi); }

    int ok = is_good(&ri);
    emit_header(ok);
    JO("inquiry");
    emit_scsi_fields(&ri);
    if (is_good(&ri) && inq_n >= 36) {
        jint("peripheral_type", inq[0] & 0x1F);
        jbool("removable", (inq[1] >> 7) & 1);
        jstrn("vendor", inq + 8, trimlen(inq + 8, 8));
        jstrn("product", inq + 16, trimlen(inq + 16, 16));
        jstrn("revision", inq + 32, trimlen(inq + 32, 4));
    }
    if (is_good(&rv) && vpd[1] == 0x80) {
        size_t n = vpd[3]; if (n > 251) n = 251;
        const uint8_t *s = vpd + 4;
        while (n && *s == ' ') { s++; n--; }
        jstrn("unit_serial", s, trimlen(s, n));
    } else jnull("unit_serial");
    JC();
    emit_turwait("tur", &w);
    if (have_pos) emit_position("position", &pos); else jnull("position");
    emit_capacity("capacity", &cap);
    emit_modeinfo("mode", &mi);
    JC(); jend();
    return ok ? 0 : 1;
}

static int cmd_wait_ready(double timeout_s)
{
    turwait_t w;
    tur_wait(&w, timeout_s, 1);
    int ok = !strcmp(w.state, "ready") && w.consecutive_good >= 2;
    emit_header(ok);
    jstr("state", w.state);
    emit_turwait("tur", &w);
    JC(); jend();
    return ok ? 0 : 1;
}

static const char *attr_name(unsigned id)
{
    switch (id) {
    case 0x0000: return "REMAINING CAPACITY IN PARTITION (MiB)";
    case 0x0001: return "MAXIMUM CAPACITY IN PARTITION (MiB)";
    case 0x0002: return "TAPEALERT FLAGS";
    case 0x0003: return "LOAD COUNT";
    case 0x0004: return "MAM SPACE REMAINING";
    case 0x0005: return "ASSIGNING ORGANIZATION";
    case 0x0006: return "FORMATTED DENSITY CODE";
    case 0x0007: return "INITIALIZATION COUNT";
    case 0x0008: return "VOLUME IDENTIFIER";
    case 0x0009: return "VOLUME CHANGE REFERENCE";
    case 0x020A: return "DEVICE VENDOR/SERIAL NUMBER AT LAST LOAD";
    case 0x020B: return "DEVICE VENDOR/SERIAL NUMBER AT LOAD-1";
    case 0x020C: return "DEVICE VENDOR/SERIAL NUMBER AT LOAD-2";
    case 0x020D: return "DEVICE VENDOR/SERIAL NUMBER AT LOAD-3";
    case 0x0220: return "TOTAL MiB WRITTEN IN MEDIUM LIFE";
    case 0x0221: return "TOTAL MiB READ IN MEDIUM LIFE";
    case 0x0222: return "TOTAL MiB WRITTEN IN CURRENT/LAST LOAD";
    case 0x0223: return "TOTAL MiB READ IN CURRENT/LAST LOAD";
    case 0x0224: return "LOGICAL POSITION OF FIRST ENCRYPTED BLOCK";
    case 0x0225: return "LOGICAL POSITION OF FIRST UNENCRYPTED BLOCK AFTER FIRST ENCRYPTED BLOCK";
    case 0x0400: return "MEDIUM MANUFACTURER";
    case 0x0401: return "MEDIUM SERIAL NUMBER";
    case 0x0402: return "MEDIUM LENGTH (m)";
    case 0x0403: return "MEDIUM WIDTH (0.1 mm)";
    case 0x0404: return "ASSIGNING ORGANIZATION";
    case 0x0405: return "MEDIUM DENSITY CODE";
    case 0x0406: return "MEDIUM MANUFACTURE DATE";
    case 0x0407: return "MAM CAPACITY";
    case 0x0408: return "MEDIUM TYPE";
    case 0x0409: return "MEDIUM TYPE INFORMATION";
    case 0x040A: return "NUMERIC MEDIUM SERIAL NUMBER";
    case 0x0800: return "APPLICATION VENDOR";
    case 0x0801: return "APPLICATION NAME";
    case 0x0802: return "APPLICATION VERSION";
    case 0x0803: return "USER MEDIUM TEXT LABEL";
    case 0x0804: return "DATE AND TIME LAST WRITTEN";
    case 0x0805: return "TEXT LOCALIZATION IDENTIFIER";
    case 0x0806: return "BARCODE";
    case 0x0807: return "OWNING HOST TEXTUAL NAME";
    case 0x0808: return "MEDIA POOL";
    case 0x0809: return "PARTITION USER TEXT LABEL";
    case 0x080A: return "LOAD/UNLOAD AT PARTITION";
    case 0x080B: return "APPLICATION FORMAT VERSION";
    case 0x080C: return "VOLUME COHERENCY INFORMATION";
    default:     return NULL;
    }
}

/* SSC-4 Volume Coherency Information: length-prefixed fields. */
static void emit_vci(const uint8_t *v, size_t len)
{
    JO("vci");
    if (len < 1) { jbool("valid", 0); JC(); return; }
    size_t n = v[0];
    if (1 + n + 8 + 8 + 2 > len) { jbool("valid", 0); jstr("error", "truncated"); JC(); return; }
    jbool("valid", 1);
    jhex("vcr_hex", v + 1, n);
    juint("coherency_count", be64(v + 1 + n));
    juint("set_identifier", be64(v + 9 + n));
    size_t al = be16(v + 17 + n), avail = len - (19 + n);
    if (al > avail) al = avail;
    const uint8_t *a = v + 19 + n;
    jhex("acsi_hex", a, al);
    char asc[256]; size_t k = 0;
    for (size_t i = 0; i < al && k < sizeof asc - 1; i++) asc[k++] = (a[i] >= 0x20 && a[i] < 0x7F) ? (char)a[i] : '.';
    jstrn("acsi_ascii", asc, k);
    JC();
}

static int cmd_mam(int partition)
{
    uint8_t cdb[16] = { 0x8C, 0x00 };           /* READ ATTRIBUTE, SA 0x00 ATTRIBUTE VALUES */
    cdb[7] = (uint8_t)partition;
    /* first attribute id 0x0000 (bytes 8-9) */
    put_be32(cdb + 10, MAM_ALLOC);
    memset(g_buf, 0, MAM_ALLOC);
    scsi_result r;
    scsi_exec(&r, "READ ATTRIBUTE", cdb, 16, g_buf, MAM_ALLOC, kSCSIDataTransfer_FromTargetToInitiator, T_SHORT_MS);

    int ok = is_good(&r);
    emit_header(ok);
    jint("partition", partition);
    emit_scsi_fields(&r);
    if (!ok) { JC(); jend(); return 1; }

    const uint8_t *b = g_buf;
    uint32_t avail = be32(b);
    size_t end = 4 + (size_t)avail;
    int truncated = 0;
    if (end > MAM_ALLOC) { end = MAM_ALLOC; truncated = 1; }
    if (r.realized && end > r.realized) { end = (size_t)r.realized; truncated = 1; }
    juint("available_data_length", avail);
    jbool("truncated", truncated);
    jhex("raw_hex", b, end);

    const uint8_t *vcr = NULL, *vci = NULL; size_t vcr_n = 0, vci_n = 0;
    JA("attributes");
    for (size_t p = 4; p + 5 <= end;) {
        unsigned id = be16(b + p);
        int ro = (b[p + 2] >> 7) & 1, fmt = b[p + 2] & 0x03;
        size_t len = be16(b + p + 3);
        const uint8_t *v = b + p + 5;
        if (p + 5 + len > end) { truncated = 1; break; }
        char ids[8]; snprintf(ids, sizeof ids, "0x%04X", id);
        JO(NULL);
        jstr("id", ids);
        juint("id_num", id);
        jstr("name", attr_name(id));
        jstr("format", fmt == 0 ? "binary" : fmt == 1 ? "ascii" : fmt == 2 ? "text" : "reserved");
        jbool("readonly", ro);
        juint("length", len);
        if (fmt == 1 || fmt == 2) jstrn("value", v, trimlen(v, len));
        else if (fmt == 0 && len >= 1 && len <= 8) juint("value", beN(v, len));
        else jnull("value");
        if (fmt == 0 || fmt == 3) jhex("hex", v, len);
        if (id == 0x080C) { emit_vci(v, len); vci = v; vci_n = len; }
        if (id == 0x0009) { vcr = v; vcr_n = len; }
        JC();
        p += 5 + len;
    }
    JAC();
    JO("raw");
    if (vcr) jhex("0x0009", vcr, vcr_n); else jnull("0x0009");
    if (vci) jhex("0x080C", vci, vci_n); else jnull("0x080C");
    JC();
    JC(); jend();
    return 0;
}

/* Polite background poll: one TUR, and if ready one READ ATTRIBUTE for 0x0401, one LOG SENSE 0x31
 * (live free space) and one MODE SENSE header (write protect). No sleeps, no READ POSITION, no sleep
 * assertion; main() releases the drive right after. */
static int cmd_probe(void)
{
    scsi_result t, m;
    capacity_t cap; memset(&cap, 0, sizeof cap);
    modeinfo_t mi; memset(&mi, 0, sizeof mi);
    tur(&t);
    const char *state = tur_state(&t);
    char serial[64]; serial[0] = 0;
    int have_mam = 0;
    if (!strcmp(state, "ready")) {
        log_capacity(&cap);
        mode_info(&mi);
        uint8_t cdb[16] = { 0x8C, 0x00 };       /* READ ATTRIBUTE, ATTRIBUTE VALUES, partition 0 */
        cdb[8] = 0x04; cdb[9] = 0x01;           /* first attribute: 0x0401 MEDIUM SERIAL NUMBER */
        put_be32(cdb + 10, 512);
        memset(g_buf, 0, 512);
        scsi_exec(&m, "READ ATTRIBUTE", cdb, 16, g_buf, 512, kSCSIDataTransfer_FromTargetToInitiator, T_SHORT_MS);
        have_mam = 1;
        const uint8_t *b = g_buf;
        if (is_good(&m) && be32(b) >= 5 && be16(b + 4) == 0x0401) {
            size_t len = be16(b + 7);
            size_t room = (size_t)be32(b) - 5;              /* value bytes after the 5-byte header */
            if (room > 512 - 9) room = 512 - 9;
            if (len > room) len = 0;                        /* malformed: ignore */
            if (len > sizeof serial - 1) len = sizeof serial - 1;
            const uint8_t *v = b + 9;
            while (len && *v == ' ') { v++; len--; }
            len = trimlen(v, len);
            memcpy(serial, v, len); serial[len] = 0;
        }
    }
    emit_header(1);
    jstr("state", state);
    jstr("serial", serial[0] ? serial : NULL);
    emit_scsi("tur", &t);
    if (have_mam) emit_scsi("mam", &m);
    emit_capacity("capacity", &cap);
    if (mi.valid) jbool("write_protect", mi.write_protect); else jnull("write_protect");
    JC(); jend();
    return 0;
}

static int emit_motion(const scsi_result *r)
{
    position_t pos; read_position(&pos);
    int ok = is_good(r);
    emit_header(ok);
    emit_scsi_fields(r);
    jbool("interrupted", g_sigcount != 0);
    emit_position("position", &pos);
    JC(); jend();
    return ok ? 0 : 1;
}

static int cmd_rewind(void)
{
    uint8_t cdb[6] = { 0x01, 0x00 };            /* Immed=0 */
    scsi_result r;
    scsi_exec(&r, "REWIND", cdb, 6, NULL, 0, kSCSIDataTransfer_NoDataTransfer, T_MOVE_MS);
    return emit_motion(&r);
}

static int cmd_locate(int partition, uint64_t block)
{
    uint8_t cdb[16] = { 0x92 };
    /* DEST_TYPE=000 (logical object), CP when a partition is given, Immed=0 */
    if (partition >= 0) { cdb[1] = 0x02; cdb[3] = (uint8_t)partition; }
    put_be64(cdb + 4, block);
    scsi_result r;
    scsi_exec(&r, "LOCATE(16)", cdb, 16, NULL, 0, kSCSIDataTransfer_NoDataTransfer, T_MOVE_MS);
    return emit_motion(&r);
}

static int cmd_space(int code, int32_t count)
{
    uint8_t cdb[6] = { 0x11, (uint8_t)(code & 0x0F) };
    put_be24(cdb + 2, (uint32_t)count & 0xFFFFFFu);
    scsi_result r;
    scsi_exec(&r, code == 3 ? "SPACE(6) EOD" : "SPACE(6) FILEMARKS", cdb, 6, NULL, 0,
              kSCSIDataTransfer_NoDataTransfer, T_MOVE_MS);
    return emit_motion(&r);
}

static int cmd_unload(void)
{
    uint8_t cdb[6] = { 0x1B, 0x00, 0x00, 0x00, 0x00, 0x00 };  /* Immed=0, Load=0 */
    scsi_result r;
    scsi_exec(&r, "LOAD/UNLOAD (unload)", cdb, 6, NULL, 0, kSCSIDataTransfer_NoDataTransfer, T_UNLOAD_MS);
    int ok = is_good(&r);
    emit_header(ok);
    emit_scsi_fields(&r);
    JC(); jend();
    return ok ? 0 : 1;
}

/* One variable-length READ(6), SILI=1. Classifies the outcome and derives the true byte count. */
typedef struct {
    scsi_result r;
    const char *result;   /* data | filemark | eod | eom | overlength | error */
    uint64_t bytes;       /* bytes valid in g_buf */
    int64_t block_len;    /* actual block length when known (overlength: > requested) */
    const char *bytes_source;
} read_t;

static void read6(read_t *rd, uint32_t want)
{
    uint8_t cdb[6] = { 0x08, 0x02 };            /* SILI=1, FIXED=0 */
    put_be24(cdb + 2, want);
    scsi_exec(&rd->r, "READ(6)", cdb, 6, g_buf, want, kSCSIDataTransfer_FromTargetToInitiator, T_READ_MS);
    scsi_result *r = &rd->r;
    rd->bytes = r->realized; rd->bytes_source = "realized"; rd->block_len = -1;
    if (r->kr != kIOReturnSuccess || !r->executed) { rd->result = "error"; rd->bytes = 0; return; }
    if (r->status == kSCSITaskStatus_GOOD) {
        rd->result = "data"; rd->block_len = (int64_t)rd->bytes; return;
    }
    if (r->status != kSCSITaskStatus_CHECK_CONDITION || !r->sense_valid) { rd->result = "error"; return; }

    if (r->ili && r->info_valid) {
        if (r->info < 0) {                      /* block larger than buffer: data truncated */
            rd->result = "overlength"; rd->bytes = want; rd->bytes_source = "requested";
            rd->block_len = (int64_t)want - r->info; return;
        }
        rd->bytes = (uint64_t)((int64_t)want - r->info); rd->bytes_source = "residue";
        rd->block_len = (int64_t)rd->bytes;
    }
    if (rd->bytes > want) rd->bytes = want;
    if (r->fm) { rd->result = "filemark"; return; }
    if (r->key == 0x8 || (r->asc == 0x00 && r->ascq == 0x05)) { rd->result = "eod"; return; }
    if (r->eom || (r->asc == 0x00 && r->ascq == 0x02)) { rd->result = "eom"; return; }
    if (r->key == 0x0 || r->key == 0x1) { rd->result = "data"; return; }   /* NO SENSE / RECOVERED */
    rd->result = "error";
}

static int open_out(const char *path)
{
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd >= 0) g_out_fd = fd;
    return fd;
}

static int write_all(int fd, const uint8_t *p, size_t n)
{
    while (n) {
        ssize_t w = write(fd, p, n);
        if (w < 0) { if (errno == EINTR) continue; return -1; }
        p += w; n -= (size_t)w;
    }
    return 0;
}

static void close_out(void) { int fd = g_out_fd; g_out_fd = -1; if (fd >= 0) close(fd); }

static int cmd_read_block(uint32_t bufsize, const char *out, uint32_t preview)
{
    read_t rd; memset(&rd, 0, sizeof rd);
    int fd = -1, werr = 0;
    if (out && (fd = open_out(out)) < 0) {
        int e = errno;
        emit_header(0); jstr("error", "cannot open --out file"); jstr("strerror", strerror(e)); JC(); jend();
        return 1;
    }
    read6(&rd, bufsize);
    if (fd >= 0) {
        if (rd.bytes && write_all(fd, g_buf, (size_t)rd.bytes) < 0) werr = errno;
        if (fsync(fd) < 0 && !werr) werr = errno;
        close_out();
    }
    int ok = !werr && (!strcmp(rd.result, "data") || !strcmp(rd.result, "filemark") ||
                       !strcmp(rd.result, "eod") || !strcmp(rd.result, "eom"));
    emit_header(ok);
    jstr("result", rd.result);
    juint("requested", bufsize);
    juint("bytes", rd.bytes);
    jstr("bytes_source", rd.bytes_source);
    if (rd.block_len >= 0) jint("block_len", rd.block_len); else jnull("block_len");
    jbool("truncated", !strcmp(rd.result, "overlength"));
    emit_scsi_fields(&rd.r);
    if (out) { jstr("out", out); if (werr) jstr("write_error", strerror(werr)); }
    else {
        size_t n = rd.bytes < preview ? (size_t)rd.bytes : preview;
        jhex("hex", g_buf, n);
        char asc[4096]; size_t k = 0;
        for (size_t i = 0; i < n && k < sizeof asc - 1; i++)
            asc[k++] = (g_buf[i] >= 0x20 && g_buf[i] < 0x7F) ? (char)g_buf[i] : '.';
        jstrn("ascii", asc, k);
        juint("preview_bytes", n);
    }
    JC(); jend();
    return ok ? 0 : 1;
}

static int cmd_read_to_fm(uint32_t bufsize, const char *out)
{
    int fd = open_out(out);
    if (fd < 0) {
        int e = errno;
        emit_header(0); jstr("error", "cannot open --out file"); jstr("strerror", strerror(e)); JC(); jend();
        return 1;
    }
    read_t rd; memset(&rd, 0, sizeof rd);
    uint64_t blocks = 0, total = 0, maxb = 0, minb = UINT64_MAX;
    const char *stop = NULL; int werr = 0;
    double t0 = now_s();
    for (;;) {
        if (g_sigcount) { stop = "interrupted"; break; }
        read6(&rd, bufsize);
        if (rd.bytes && strcmp(rd.result, "overlength") != 0) {
            if (write_all(fd, g_buf, (size_t)rd.bytes) < 0) { werr = errno; stop = "write_error"; break; }
            blocks++; total += rd.bytes;
            if (rd.bytes > maxb) maxb = rd.bytes;
            if (rd.bytes < minb) minb = rd.bytes;
        }
        if (!strcmp(rd.result, "data")) continue;
        stop = rd.result;
        break;
    }
    if (fsync(fd) < 0 && !werr) werr = errno;
    close_out();
    double el = now_s() - t0;
    int ok = !werr && (!strcmp(stop, "filemark") || !strcmp(stop, "eod") || !strcmp(stop, "eom"));
    emit_header(ok);
    jstr("out", out);
    juint("blocks_read", blocks);
    juint("total_bytes", total);
    jstr("stop_reason", stop);
    juint("bufsize", bufsize);
    juint("max_block", maxb);
    juint("min_block", blocks ? minb : 0);
    jnum("elapsed_s", el);
    jnum("mib_per_s", el > 0 ? (double)total / MIB / el : 0.0);
    if (rd.block_len >= 0 && !strcmp(stop, "overlength")) jint("overlength_block_len", rd.block_len);
    if (werr) jstr("write_error", strerror(werr));
    emit_scsi("last", &rd.r);
    JC(); jend();
    return ok ? 0 : 1;
}

/* ------------------------------------------------------------------ */
/* bru-scan: walk every 2048-byte BRU PE block from BOP to EOD.        */
/*                                                                    */
/* Every block carries an ASCII-hex header (space padded, NUL = end):  */
/*   0x088 blk_num  0x090 file_blk  0x098 arch_ts  0x0A0 bufsize       */
/*   0x0B0 magic: 1234 archive header, 2345 file/dir header,           */
/*                3456 file data, 6789 xattr/ACL, 4567 trailer         */
/*   0x0B4 volume_num (0 = first tape)                                 */
/*   0x0C4 file_seq  0x0DC data_len (payload bytes in this block)      */
/* 2345 blocks add: 0x000 path (128 B), 0x180 mode, 0x1B8 size low     */
/*   32 bits, 0x1C8 mtime, 0x278 size high 32 bits.                    */
/* 1234 blocks add: 0x1D0 archive label.                               */
/* Writes one NDJSON record per file/dir and per archive to --out.     */
/* Stdout: progress lines every ~2 s, then one {"type":"done"} line.   */
/* ------------------------------------------------------------------ */
#define BRU_BLK 2048u

/* Space-padded ASCII hex; stops at the first NUL or trailing space. Returns 0 if not hex. */
static int bru_hex(const uint8_t *p, size_t n, uint64_t *out)
{
    size_t i = 0;
    uint64_t v = 0;
    while (i < n && p[i] == ' ') i++;
    for (; i < n && p[i] && p[i] != ' '; i++) {
        uint8_t c = p[i];
        int d = (c >= '0' && c <= '9') ? c - '0' : (c >= 'a' && c <= 'f') ? c - 'a' + 10
              : (c >= 'A' && c <= 'F') ? c - 'A' + 10 : -1;
        if (d < 0) return 0;
        v = (v << 4) | (uint64_t)d;
    }
    for (; i < n; i++) if (p[i] && p[i] != ' ') return 0;   /* junk after the number */
    *out = v;
    return 1;
}

static uint64_t bru_hexd(const uint8_t *p, size_t n) { uint64_t v = 0; return bru_hex(p, n, &v) ? v : 0; }

typedef struct {
    FILE *out, *lp;
    /* current file/dir record */
    int have_file, long_path, is_dir, continued;   /* continued: header is on an earlier tape */
    uint8_t path[128]; size_t path_len;
    uint64_t mode, header_size, measured, xattr_bytes, mtime, start_block, file_seq, file_blk;
    /* current archive */
    int archive_idx, in_archive, implicit;
    uint64_t arch_ts, expect_blk, arch_entries;
    uint8_t label[64]; size_t label_len;
    /* totals */
    uint64_t blocks, files, dirs, archives, terminated, gaps, long_paths, bad_blocks, orphan_blocks;
    int unterminated;          /* an archive ran into EOD/EOM/stop without its 4567 trailer */
} bru_t;

static void bru_flush_file(bru_t *s, int truncated)
{
    if (!s->have_file) return;
    s->have_file = 0;
    if (s->continued) {
        if (s->measured == 0) return;            /* only xattr/ACL blocks of a file from the last tape */
        s->arch_entries++;
        s->files++;
    }
    g_jout = s->out;
    JO(NULL);
    jstr("type", "entry");
    jstrn("path", s->path, s->path_len);
    jbool("is_dir", s->is_dir);
    juint("mode", s->mode);
    juint("header_size", s->header_size);
    juint("measured_bytes", s->measured);
    juint("xattr_bytes", s->xattr_bytes);
    juint("mtime", s->mtime);
    juint("start_block", s->start_block);
    juint("file_seq", s->file_seq);
    jint("archive_idx", s->archive_idx);
    jbool("long_path", s->long_path);
    jbool("truncated", truncated);
    jbool("continued", s->continued);
    if (s->continued) juint("file_blk", s->file_blk);
    JC();
    fputc('\n', s->out);
    g_jout = NULL;
}

/* Path from bytes 0..127 of a 2345/3456/6789 block; a path with no NUL is cut at 128 bytes. */
static void bru_set_path(bru_t *s, const uint8_t *b)
{
    const uint8_t *z = memchr(b, 0, 128);
    s->long_path = !z;
    s->path_len = z ? (size_t)(z - b) : 128;
    memcpy(s->path, b, s->path_len);
    if (!z) {
        s->long_paths++;
        if (s->lp) fwrite(b, 1, BRU_BLK, s->lp);
    }
}

static void bru_end_archive(bru_t *s, int terminated)
{
    if (!s->in_archive) return;
    bru_flush_file(s, !terminated);
    s->in_archive = 0;
    if (terminated) s->terminated++; else s->unterminated = 1;
    g_jout = s->out;
    JO(NULL);
    jstr("type", "archive");
    jint("archive_idx", s->archive_idx);
    jstrn("label", s->label, s->label_len);
    juint("arch_ts", s->arch_ts);
    juint("entries", s->arch_entries);
    jbool("terminated", terminated);
    jbool("implicit", s->implicit);
    JC();
    fputc('\n', s->out);
    g_jout = NULL;
}

static void bru_begin_archive(bru_t *s, const uint8_t *b, int implicit)
{
    bru_end_archive(s, 0);           /* a new header while one is open: the old one never finished */
    s->archive_idx++;
    s->in_archive = 1; s->implicit = implicit; s->arch_entries = 0;
    s->archives++;
    s->arch_ts = bru_hexd(b + 0x98, 8);
    s->label_len = 0;
    if (!implicit) {
        const uint8_t *z = memchr(b + 0x1D0, 0, 64);
        s->label_len = z ? (size_t)(z - (b + 0x1D0)) : 64;
        memcpy(s->label, b + 0x1D0, s->label_len);
    }
}

static void bru_block(bru_t *s, const uint8_t *b)
{
    const uint8_t *m = b + 0xB0;
    uint64_t blk;
    int known = !memcmp(m, "1234", 4) || !memcmp(m, "2345", 4) || !memcmp(m, "3456", 4) ||
                !memcmp(m, "6789", 4) || !memcmp(m, "4567", 4);
    s->blocks++;
    if (!known || !bru_hex(b + 0x88, 8, &blk)) {
        /* Padding after a trailer, or damage. A damaged block shows up as a blk_num gap below. */
        if (s->in_archive) s->bad_blocks++;
        return;
    }
    if (!memcmp(m, "1234", 4)) {
        bru_begin_archive(s, b, 0);
        s->expect_blk = blk + 1;
        return;
    }
    uint64_t ts;
    int new_ts = bru_hex(b + 0x98, 8, &ts) && ts != s->arch_ts;
    if (!s->in_archive) {
        if (s->archive_idx >= 0 && !new_ts) { s->bad_blocks++; return; }   /* stray block after a trailer */
        bru_begin_archive(s, b, 1);  /* tape starts mid-archive, or an appended archive lost its 1234 */
        s->expect_blk = blk;
        if (s->archive_idx > 0) s->gaps++;
    } else if (new_ts) {
        /* A different archive's block while one is open: its 1234 header was lost. Keep its files. */
        bru_begin_archive(s, b, 1);
        s->expect_blk = blk;
        s->gaps++;
    }
    if (blk != s->expect_blk) s->gaps++;            /* resync on this valid header */
    s->expect_blk = blk + 1;

    uint64_t seq = bru_hexd(b + 0xC4, 8), len = bru_hexd(b + 0xDC, 4);
    if (len > BRU_BLK) len = 0;                      /* nonsense length: do not count it */

    if (!memcmp(m, "2345", 4)) {
        bru_flush_file(s, 0);
        s->have_file = 1;
        s->continued = 0;
        s->file_blk = 0;
        bru_set_path(s, b);
        s->mode = bru_hexd(b + 0x180, 8);
        s->is_dir = (s->mode & 0xF000) == 0x4000;
        s->header_size = (bru_hexd(b + 0x278, 8) << 32) | bru_hexd(b + 0x1B8, 8);
        s->mtime = bru_hexd(b + 0x1C8, 8);
        s->start_block = blk;
        s->file_seq = seq;
        s->measured = len;
        s->xattr_bytes = 0;
        s->arch_entries++;
        if (s->is_dir) s->dirs++; else s->files++;
    } else if (!memcmp(m, "3456", 4) || !memcmp(m, "6789", 4)) {
        if (!s->have_file && s->implicit && s->arch_entries == 0 && s->archive_idx == 0) {
            /* Continuation tape: it starts inside a file whose 2345 header is on the previous tape. */
            s->have_file = 1;
            s->continued = 1;
            bru_set_path(s, b);
            s->file_blk = bru_hexd(b + 0x90, 8);
            s->start_block = blk;
            s->file_seq = seq;
            s->is_dir = 0;
            s->mode = s->header_size = s->mtime = 0;
            s->measured = s->xattr_bytes = 0;
        }
        if (!s->have_file || seq != s->file_seq) { s->orphan_blocks++; return; }   /* its header was lost */
        if (m[0] == '3') s->measured += len; else s->xattr_bytes += len;
    } else {                                         /* 4567 trailer */
        bru_end_archive(s, 1);
    }
}

static void bru_progress(const bru_t *s, uint64_t bytes, double t0, double *tlast, uint64_t *blast)
{
    double t = now_s(), dt = t - *tlast;
    JO(NULL);
    jstr("type", "progress");
    juint("bytes_read", bytes);
    jnum("mb_per_sec", dt > 0 ? (double)(bytes - *blast) / 1e6 / dt : 0.0);
    jnum("avg_mb_per_sec", t > t0 ? (double)bytes / 1e6 / (t - t0) : 0.0);
    juint("files_found", s->files);
    juint("dirs_found", s->dirs);
    juint("archives", s->archives);
    juint("gaps", s->gaps);
    jnum("elapsed_s", t - t0);
    jstrn("label", s->label, s->label_len);
    if (s->have_file) jstrn("last_path", s->path, s->path_len); else jnull("last_path");
    JC(); jend();
    *tlast = t; *blast = bytes;
}


static int cmd_bru_scan(uint32_t bufsize, const char *out, const char *from_file, const char *lp_path)
{
    bru_t s; memset(&s, 0, sizeof s);
    s.archive_idx = -1;
    int in_fd = -1;
    const char *err = NULL; int err_no = 0;

    s.out = fopen(out, "w");
    if (!s.out) { err = "cannot open --out file"; err_no = errno; }
    if (!err && lp_path && !(s.lp = fopen(lp_path, "w"))) { err = "cannot open --long-path-dump file"; err_no = errno; }
    if (!err && from_file && (in_fd = open(from_file, O_RDONLY)) < 0) {
        err = "cannot open --from-file";
        err_no = errno;
    }
    if (err) {
        if (s.out) fclose(s.out);
        if (s.lp) fclose(s.lp);
        emit_header(0); jstr("type", "done"); jstr("error", err); jstr("strerror", strerror(err_no)); JC(); jend();
        return 1;
    }
    if (!from_file) hold_sleep_assertion(CFSTR("LTO App deep scan is reading a tape"));

    read_t rd; memset(&rd, 0, sizeof rd);
    uint64_t bytes = 0, records = 0, tail_bytes = 0, blast = 0;
    double t0 = now_s(), tlast = t0;
    const char *stop = NULL;
    int consecutive_fm = 0, read_err = 0, werr = 0;
    uint32_t chunk = from_file ? (bufsize / BRU_BLK ? bufsize / BRU_BLK * BRU_BLK : BRU_BLK) : bufsize;

    for (;;) {
        if (g_sigcount) { stop = "interrupted"; break; }
        uint64_t got = 0;
        const char *res;
        if (from_file) {
            ssize_t n = read(in_fd, g_buf, chunk);
            if (n < 0 && errno == EINTR) continue;
            if (n < 0) { read_err = errno; res = "error"; }
            else { got = (uint64_t)n; res = n ? "data" : "eod"; }
        } else {
            read6(&rd, bufsize);
            res = rd.result;
            if (strcmp(res, "overlength") != 0) got = rd.bytes;
        }
        if (got) {
            records++;
            bytes += got;
            for (uint64_t off = 0; off + BRU_BLK <= got; off += BRU_BLK) bru_block(&s, g_buf + off);
            tail_bytes += got % BRU_BLK;
            consecutive_fm = 0;
        }
        if (now_s() - tlast >= 2.0) {
            errno = 0;   /* a full disk must stop the scan now, not after hours of tape reading */
            if (fflush(s.out) != 0 || ferror(s.out)) { werr = errno ? errno : EIO; stop = "write_error"; break; }
            bru_progress(&s, bytes, t0, &tlast, &blast);
        }
        if (!strcmp(res, "data")) continue;
        if (!strcmp(res, "filemark")) {
            if (++consecutive_fm >= 2) { stop = "double_filemark"; break; }
            continue;                    /* another archive may follow */
        }
        stop = res;                      /* eod | eom | overlength | error */
        break;
    }
    int stopped = !strcmp(stop, "interrupted");
    int clean_end = !strcmp(stop, "eod") || !strcmp(stop, "eom") || !strcmp(stop, "double_filemark");
    bru_end_archive(&s, 0);          /* still open at the end: spanned onto another tape (or stopped) */

    errno = 0;
    if ((fflush(s.out) != 0 || ferror(s.out)) && !werr) werr = errno ? errno : EIO;
    if (fsync(fileno(s.out)) < 0 && !werr) werr = errno;
    if (fclose(s.out) != 0 && !werr) werr = errno;
    if (s.lp) fclose(s.lp);
    if (in_fd >= 0) close(in_fd);
    release_sleep_assertion();

    double el = now_s() - t0;
    int ok = clean_end && !stopped && !werr && s.archives > 0;
    emit_header(ok);
    jstr("type", "done");
    jstr("source", from_file ? "file" : "drive");
    jbool("stopped", stopped);
    jbool("spanned", !stopped && clean_end && s.unterminated);
    jstr("stop_reason", stop);
    juint("bytes_read", bytes);
    juint("records", records);
    juint("blocks_read", s.blocks);
    juint("files_found", s.files);
    juint("dirs_found", s.dirs);
    juint("archives", s.archives);
    juint("archives_terminated", s.terminated);
    juint("gaps", s.gaps);
    juint("bad_blocks", s.bad_blocks);
    juint("orphan_blocks", s.orphan_blocks);
    juint("tail_bytes", tail_bytes);
    juint("long_paths", s.long_paths);
    jnum("elapsed_s", el);
    jnum("mb_per_sec", el > 0 ? (double)bytes / 1e6 / el : 0.0);
    jstr("out", out);
    if (s.archives == 0 && clean_end) jstr("error", "no BRU archive header found");
    if (werr) jstr("write_error", strerror(werr));
    if (read_err) jstr("read_error", strerror(read_err));
    if (!from_file) emit_scsi("last", &rd.r);
    JC(); jend();
    return ok ? 0 : 1;
}

/* ------------------------------------------------------------------ */
/* extract: restore files named by a plan into <stage_dir>/<id>.        */
/*                                                                    */
/* Read-only: REWIND, LOCATE(16), SPACE(6) filemarks, READ POSITION,   */
/* READ(6). Never rewinds on stop; the caller rewinds or ejects.       */
/* Plan (one item per line, numbers in decimal):                       */
/*   LTFS <blocksize>                                                  */
/*   E <id> <partition> <start_block> <byte_offset> <byte_count>       */
/*     <file_offset> <file_len>        one line per extent             */
/* or                                                                  */
/*   BRU <bufsize> <vol_first_block>                                   */
/*   B <id> <archive_idx> <start_block> <continued> <path_hex | ->     */
/* Stdout: {"type":"file"} per finished file, {"type":"progress"}      */
/* every ~2 s, then one {"type":"done"} line.                          */
/* ------------------------------------------------------------------ */

#define SEEK_THROUGH (256ull * MIB)     /* read through gaps up to this size instead of LOCATE */

/* One position-tracking reader over the drive, or over a raw dump (--from-file) for offline tests. */
typedef struct {
    int fd;                    /* >= 0: --from-file */
    uint32_t rec;              /* record size (from-file record emulation; drive READ size floor) */
    int pos_valid;
    uint32_t part;
    uint64_t blk;              /* logical object number of the next record */
    uint64_t bytes_read;
    char err[256];
} rd_t;

static int rd_fail_scsi(rd_t *d, const char *what, const scsi_result *r)
{
    if (r->sense_valid)
        snprintf(d->err, sizeof d->err, "%s failed: %X/%02X/%02X%s%s", what, r->key, r->asc, r->ascq,
                 asc_desc(r->asc, r->ascq) ? " " : "", asc_desc(r->asc, r->ascq) ? asc_desc(r->asc, r->ascq) : "");
    else
        snprintf(d->err, sizeof d->err, "%s failed: %s (kr 0x%08x)", what,
                 r->executed ? status_name(r->status) : "not executed", (unsigned)r->kr);
    d->pos_valid = 0;
    return -1;
}

static int rd_locate(rd_t *d, int part, uint64_t blk)
{
    if (d->fd >= 0) { d->pos_valid = 1; d->part = part < 0 ? 0 : (uint32_t)part; d->blk = blk; return 0; }
    uint8_t cdb[16] = { 0x92 };
    if (part >= 0) { cdb[1] = 0x02; cdb[3] = (uint8_t)part; }
    put_be64(cdb + 4, blk);
    scsi_result r;
    scsi_exec(&r, "LOCATE(16)", cdb, 16, NULL, 0, kSCSIDataTransfer_NoDataTransfer, T_MOVE_MS);
    if (!is_good(&r)) return rd_fail_scsi(d, "LOCATE", &r);
    d->pos_valid = 1; if (part >= 0) d->part = (uint32_t)part; d->blk = blk;
    return 0;
}

static int rd_rewind(rd_t *d)
{
    if (d->fd >= 0) { d->pos_valid = 1; d->part = 0; d->blk = 0; return 0; }
    uint8_t cdb[6] = { 0x01, 0x00 };
    scsi_result r;
    scsi_exec(&r, "REWIND", cdb, 6, NULL, 0, kSCSIDataTransfer_NoDataTransfer, T_MOVE_MS);
    if (!is_good(&r)) return rd_fail_scsi(d, "REWIND", &r);
    d->pos_valid = 1; d->part = 0; d->blk = 0;
    return 0;
}

/* SPACE forward over n filemarks, then READ POSITION. */
static int rd_space_fm(rd_t *d, uint32_t n)
{
    if (d->fd >= 0) { snprintf(d->err, sizeof d->err, "a raw dump has no filemarks (archive_idx > 0)"); return -1; }
    uint8_t cdb[6] = { 0x11, 0x01 };
    put_be24(cdb + 2, n & 0xFFFFFFu);
    scsi_result r;
    scsi_exec(&r, "SPACE(6) FILEMARKS", cdb, 6, NULL, 0, kSCSIDataTransfer_NoDataTransfer, T_MOVE_MS);
    if (!is_good(&r)) return rd_fail_scsi(d, "SPACE filemarks", &r);
    position_t p; read_position(&p);
    if (!p.valid) return rd_fail_scsi(d, "READ POSITION", &p.r);
    d->pos_valid = 1; d->part = p.partition; d->blk = p.block;
    return 0;
}

/* Read the next record into g_buf. Returns data | filemark | eod | eom | error; *n = bytes. */
static const char *rd_next(rd_t *d, uint64_t *n)
{
    *n = 0;
    if (d->fd >= 0) {
        off_t at = (off_t)(d->blk * d->rec);
        ssize_t k;
        do { k = pread(d->fd, g_buf, d->rec, at); } while (k < 0 && errno == EINTR);
        if (k < 0) {
            snprintf(d->err, sizeof d->err, "read --from-file: %s", strerror(errno));
            d->pos_valid = 0;
            return "error";
        }
        if (k == 0) return "eod";
        *n = (uint64_t)k; d->blk++; d->bytes_read += *n;
        return "data";
    }
    read_t r; memset(&r, 0, sizeof r);
    uint32_t want = (uint32_t)(g_buflen < READ6_MAX ? g_buflen : READ6_MAX);
    read6(&r, want);
    if (!strcmp(r.result, "data")) { *n = r.bytes; d->blk++; d->bytes_read += r.bytes; return "data"; }
    if (!strcmp(r.result, "filemark")) { d->blk++; return "filemark"; }
    if (!strcmp(r.result, "eod") || !strcmp(r.result, "eom")) return r.result;
    if (!strcmp(r.result, "overlength"))
        snprintf(d->err, sizeof d->err, "record of %" PRId64 " bytes is larger than the %u-byte buffer",
                 r.block_len, want);
    else rd_fail_scsi(d, "READ", &r.r);
    d->pos_valid = 0;
    return "error";
}

/* Move so the next rd_next() returns record blk of part (part < 0: current partition). */
static int rd_seek(rd_t *d, int part, uint64_t blk, uint64_t rec_bytes)
{
    if (d->pos_valid && (part < 0 || (uint32_t)part == d->part) && blk >= d->blk &&
        (blk - d->blk) * rec_bytes <= SEEK_THROUGH) {
        while (d->blk < blk) {                     /* read through: cheaper than a LOCATE */
            if (g_sigcount) { snprintf(d->err, sizeof d->err, "stopped"); return -1; }
            uint64_t n; const char *res = rd_next(d, &n);
            if (!strcmp(res, "error")) return -1;
            if (strcmp(res, "data") != 0 && strcmp(res, "filemark") != 0) break;  /* eod: let LOCATE decide */
        }
        if (d->blk == blk) return 0;
    }
    return rd_locate(d, part, blk);
}

/* ---- shared reporting ---- */
typedef struct {
    double t0, tlast;
    uint64_t blast, written;
    uint64_t files_done, files_failed;
    int64_t current_id;
    rd_t *d;
} xstat_t;

static void x_progress(xstat_t *x, int force)
{
    double t = now_s();
    if (!force && t - x->tlast < 2.0) return;
    double dt = t - x->tlast;
    JO(NULL);
    jstr("type", "progress");
    juint("bytes_read", x->d->bytes_read);
    juint("bytes_written", x->written);
    jnum("mb_per_sec", dt > 0 ? (double)(x->d->bytes_read - x->blast) / 1e6 / dt : 0.0);
    jnum("avg_mb_per_sec", t > x->t0 ? (double)x->d->bytes_read / 1e6 / (t - x->t0) : 0.0);
    juint("files_done", x->files_done);
    juint("files_failed", x->files_failed);
    if (x->current_id >= 0) jint("current_id", x->current_id); else jnull("current_id");
    jnum("elapsed_s", t - x->t0);
    JC(); jend();
    x->tlast = t; x->blast = x->d->bytes_read;
}

static void x_file(xstat_t *x, int64_t id, const char *err, uint64_t written, const char *md5, const char *xxh,
                   int bru, int truncated, int64_t expected, const char *end)
{
    if (err) x->files_failed++; else x->files_done++;
    JO(NULL);
    jstr("type", "file");
    jint("id", id);
    jbool("ok", !err);
    juint("bytes_written", written);
    if (md5 && !err) jstr("md5", md5); else jnull("md5");
    if (xxh && !err && xxh[0]) jstr("xxh64", xxh); else jnull("xxh64");
    if (bru) {
        jbool("truncated", truncated);
        if (expected >= 0) jint("expected_size", expected); else jnull("expected_size");
        jstr("end", end);
    }
    jstr("error", err);
    JC(); jend();
}

static int write_at(int fd, const uint8_t *p, size_t n, off_t at)
{
    while (n) {
        ssize_t w = pwrite(fd, p, n, at);
        if (w < 0) { if (errno == EINTR) continue; return -1; }
        p += w; n -= (size_t)w; at += w;
    }
    return 0;
}

static int stage_open(const char *dir, int64_t id, int create)
{
    char path[4096];
    snprintf(path, sizeof path, "%s/%" PRId64, dir, id);
    return open(path, create ? (O_WRONLY | O_CREAT | O_TRUNC) : O_WRONLY, 0644);
}

static void stage_unlink(const char *dir, int64_t id)
{
    char path[4096];
    snprintf(path, sizeof path, "%s/%" PRId64, dir, id);
    unlink(path);
}

/* Hash a staged file from disk (its extents arrived out of order). */
static int stage_rehash(const char *dir, int64_t id, char hex[33], char xxh[17])
{
    char path[4096];
    snprintf(path, sizeof path, "%s/%" PRId64, dir, id);
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    hash2_t c; hash2_init(&c);
    uint8_t tmp[1 << 16];
    for (;;) {
        ssize_t k = read(fd, tmp, sizeof tmp);
        if (k < 0 && errno == EINTR) continue;
        if (k < 0) { close(fd); return -1; }
        if (k == 0) break;
        hash2_update(&c, tmp, (size_t)k);
    }
    close(fd);
    hash2_final(&c, hex, xxh);
    return 0;
}

/* ---- plan ---- */
typedef struct {
    int64_t id;
    uint64_t file_len;
    int next, ndone, created, done, rehash;
    uint64_t md5_off, written;
    hash2_t h;
    char err[256];
} xfile_t;

typedef struct { int64_t id; int part; uint64_t start, boff, bcount, foff; int file; } xext_t;

typedef struct {
    int64_t id; int arch, continued;
    uint64_t start;
    uint8_t path[128]; size_t path_len; int check_path;
} xbru_t;

typedef struct {
    int ltfs;
    uint64_t rec;               /* LTFS blocksize or BRU bufsize */
    uint64_t vol_first;
    xfile_t *f; size_t nf, cf;
    xext_t *e; size_t ne, ce;
    xbru_t *b; size_t nb, cb;
} plan_t;

static void *grow(void *p, size_t *cap, size_t need, size_t elem)
{
    if (need <= *cap) return p;
    size_t c = *cap ? *cap * 2 : 256;
    while (c < need) c *= 2;
    void *q = realloc(p, c * elem);
    if (!q) return NULL;
    *cap = c;
    return q;
}

static int hexval(int c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

/* Returns NULL or an error message (static buffer). */
static const char *plan_load(const char *path, plan_t *p)
{
    static char msg[256];
    memset(p, 0, sizeof *p);
    FILE *fp = fopen(path, "r");
    if (!fp) { snprintf(msg, sizeof msg, "cannot open --plan: %s", strerror(errno)); return msg; }
    char *line = NULL; size_t cap = 0; ssize_t len; int ln = 0, hdr = 0;
    int64_t last_file_id = INT64_MIN; int last_file = -1;
    const char *err = NULL;
    while (!err && (len = getline(&line, &cap, fp)) >= 0) {
        ln++;
        while (len && (line[len - 1] == '\n' || line[len - 1] == '\r')) line[--len] = 0;
        if (!len || line[0] == '#') continue;
        if (!hdr) {
            unsigned long long a = 0, b = 0;
            if (sscanf(line, "LTFS %llu", &a) == 1 && a > 0 && a <= READ6_MAX) { p->ltfs = 1; p->rec = a; }
            else if (sscanf(line, "BRU %llu %llu", &a, &b) == 2 && a >= BRU_BLK && a % BRU_BLK == 0 && a <= READ6_MAX) {
                p->rec = a; p->vol_first = b;
            } else {
                snprintf(msg, sizeof msg,
                         "plan line %d: expected 'LTFS <blocksize>' or 'BRU <bufsize> <first_block>'", ln);
                err = msg;
            }
            hdr = 1;
            continue;
        }
        if (p->ltfs) {
            long long id; int part; unsigned long long st, bo, bc, fo, fl;
            if (sscanf(line, "E %lld %d %llu %llu %llu %llu %llu", &id, &part, &st, &bo, &bc, &fo, &fl) != 7 ||
                part < 0 || part > 255 || bo >= p->rec || fo + bc > fl) {
                snprintf(msg, sizeof msg, "plan line %d: bad extent line", ln); err = msg; break;
            }
            int fi = -1;
            if (id == last_file_id) fi = last_file;
            else {                                  /* rare: a split file */
                for (size_t i = 0; i < p->nf; i++)
                    if (p->f[i].id == id) { fi = (int)i; break; }
            }
            if (fi < 0) {
                if (!(p->f = grow(p->f, &p->cf, p->nf + 1, sizeof *p->f))) { err = "out of memory"; break; }
                xfile_t *f = &p->f[p->nf]; memset(f, 0, sizeof *f);
                f->id = id; f->file_len = fl;
                fi = (int)p->nf++;
            } else if (p->f[fi].file_len != fl) {
                snprintf(msg, sizeof msg, "plan line %d: file_len differs between extents", ln);
                err = msg;
                break;
            }
            last_file_id = id; last_file = fi;
            p->f[fi].next++;
            if (!(p->e = grow(p->e, &p->ce, p->ne + 1, sizeof *p->e))) { err = "out of memory"; break; }
            p->e[p->ne++] = (xext_t){ id, part, st, bo, bc, fo, fi };
        } else {
            long long id; int arch, cont; unsigned long long st; char hex[300] = "";
            if (sscanf(line, "B %lld %d %llu %d %299s", &id, &arch, &st, &cont, hex) != 5 ||
                arch < 0 || arch > 0xFFFFFF || (cont != 0 && cont != 1)) {
                snprintf(msg, sizeof msg, "plan line %d: bad BRU line", ln); err = msg; break;
            }
            if (!(p->b = grow(p->b, &p->cb, p->nb + 1, sizeof *p->b))) { err = "out of memory"; break; }
            xbru_t *b = &p->b[p->nb]; memset(b, 0, sizeof *b);
            b->id = id; b->arch = arch; b->start = st; b->continued = cont;
            if (strcmp(hex, "-") != 0) {
                size_t hl = strlen(hex);
                if (hl % 2) { snprintf(msg, sizeof msg, "plan line %d: odd-length path hex", ln); err = msg; break; }
                for (size_t i = 0; i < hl / 2 && i < 128; i++) {
                    int hi = hexval(hex[2 * i]), lo = hexval(hex[2 * i + 1]);
                    if (hi < 0 || lo < 0) {
                        snprintf(msg, sizeof msg, "plan line %d: bad path hex", ln);
                        err = msg;
                        break;
                    }
                    b->path[i] = (uint8_t)(hi << 4 | lo);
                    b->path_len = i + 1;
                }
                b->check_path = b->path_len > 0;
            }
            p->nb++;
        }
    }
    free(line);
    fclose(fp);
    if (!err && !hdr) err = "empty plan";
    return err;
}

/* ---- LTFS: extents, streamed in partition/block order ---- */
typedef struct { int valid; uint32_t part; uint64_t blk, len; } cache_t;

/* stage == NULL: verify only. Nothing is written to disk; holes and a short tail hash as zeros, and a file
 * whose extents run backwards (never written by LTO App) fails instead of being re-read from disk. */
static void ltfs_finish(plan_t *p, xfile_t *f, const char *stage, xstat_t *x)
{
    if (f->done) return;
    f->done = 1;
    char hex[33] = "", xxh[17] = "";
    if (!f->err[0]) {
        if (!f->created) {            /* never written: a file with zero-length extents only */
            if (stage) {
                int fd = stage_open(stage, f->id, 1);
                if (fd < 0 || ftruncate(fd, (off_t)f->file_len) < 0)
                    snprintf(f->err, sizeof f->err, "stage file: %s", strerror(errno));
                if (fd >= 0) close(fd);
            }
            f->created = 1;
            hash2_init(&f->h);
        }
        if (!f->err[0] && f->rehash) {
            if (!stage) snprintf(f->err, sizeof f->err, "extents out of order; cannot verify while streaming");
            else if (stage_rehash(stage, f->id, hex, xxh) < 0)
                snprintf(f->err, sizeof f->err, "re-hash: %s", strerror(errno));
        } else if (!f->err[0]) {
            if (f->md5_off < f->file_len) hash2_zeros(&f->h, f->file_len - f->md5_off);   /* sparse tail */
            hash2_final(&f->h, hex, xxh);
        }
    }
    if (f->err[0] && stage) stage_unlink(stage, f->id);
    x_file(x, f->id, f->err[0] ? f->err : NULL, f->written, hex, xxh, 0, 0, -1, NULL);
    (void)p;
}

static int extract_ltfs(plan_t *p, const char *stage, rd_t *d, xstat_t *x, char *fatal, size_t fatal_n)
{
    cache_t c = { 0 };
    int seek_fail = 0;
    for (size_t i = 0; i < p->ne; i++) {
        if (g_sigcount) return 1;
        xext_t *e = &p->e[i];
        xfile_t *f = &p->f[e->file];
        x->current_id = f->id;
        if (f->err[0]) { if (++f->ndone == f->next) ltfs_finish(p, f, stage, x); continue; }

        int fd = -1;
        if (stage) {
            fd = stage_open(stage, f->id, !f->created);
            if (fd < 0) { snprintf(f->err, sizeof f->err, "stage file: %s", strerror(errno)); goto ext_done; }
        }
        if (!f->created) {
            f->created = 1;
            hash2_init(&f->h);
            if (fd >= 0 && ftruncate(fd, (off_t)f->file_len) < 0) {
                snprintf(f->err, sizeof f->err, "stage file: %s", strerror(errno));
                close(fd);
                goto ext_done;
            }
        }
        uint64_t blk = e->start, off = e->boff, need = e->bcount, foff = e->foff;
        while (need > 0) {
            if (g_sigcount) { if (fd >= 0) close(fd); return 1; }
            uint64_t n = 0;
            if (c.valid && c.part == (uint32_t)e->part && c.blk == blk) {
                n = c.len;                                  /* record already in g_buf */
            } else {
                if (!(d->pos_valid && d->part == (uint32_t)e->part && d->blk == blk)) {
                    if (rd_seek(d, e->part, blk, p->rec) < 0) {
                        if (g_sigcount) { if (fd >= 0) close(fd); return 1; }
                        snprintf(f->err, sizeof f->err, "%s", d->err);
                        c.valid = 0;
                        if (++seek_fail >= 3) {
                            snprintf(fatal, fatal_n, "positioning keeps failing: %s", d->err);
                            if (fd >= 0) close(fd);
                            return -1;
                        }
                        break;
                    }
                    seek_fail = 0;
                }
                const char *res = rd_next(d, &n);
                c.valid = 0;
                if (strcmp(res, "data") != 0) {
                    if (!strcmp(res, "error")) snprintf(f->err, sizeof f->err, "%s", d->err);
                    else snprintf(f->err, sizeof f->err, "unexpected %s at partition %d block %" PRIu64,
                                  res, e->part, blk);
                    break;
                }
                c = (cache_t){ 1, (uint32_t)e->part, blk, n };
            }
            if (off >= n) {
                snprintf(f->err, sizeof f->err,
                         "extent offset %" PRIu64 " beyond %" PRIu64 "-byte record at block %" PRIu64,
                         off, n, blk);
                break;
            }
            uint64_t take = n - off < need ? n - off : need;
            if (fd >= 0 && write_at(fd, g_buf + off, (size_t)take, (off_t)foff) < 0) {
                /* disk full: stop now */
                snprintf(fatal, fatal_n, "writing the restored file failed: %s", strerror(errno));
                close(fd); stage_unlink(stage, f->id);
                return -1;
            }
            if (!f->rehash && foff > f->md5_off) {           /* a hole reads as zeros */
                hash2_zeros(&f->h, foff - f->md5_off);
                f->md5_off = foff;
            }
            if (!f->rehash && f->md5_off == foff) {
                hash2_update(&f->h, g_buf + off, (size_t)take);
                f->md5_off += take;
            }
            else f->rehash = 1;
            f->written += take; x->written += take;
            foff += take; need -= take; off = 0; blk++;
            x_progress(x, 0);
        }
        if (fd >= 0) close(fd);
    ext_done:
        if (++f->ndone == f->next) ltfs_finish(p, f, stage, x);
        x_progress(x, 0);
    }
    return 0;
}

/* ---- BRU: one file at a time, verified block by block ---- */
typedef struct {
    int valid; uint64_t nblk, first;   /* record in g_buf: blocks and blk_num of block 0 */
    uint64_t cur;                      /* cursor: block index within the record */
} brec_t;

static int bru_known(const uint8_t *b)
{
    const uint8_t *m = b + 0xB0;
    return !memcmp(m, "1234", 4) || !memcmp(m, "2345", 4) || !memcmp(m, "3456", 4) ||
           !memcmp(m, "6789", 4) || !memcmp(m, "4567", 4);
}

/* blk_num of block 0 of the record in g_buf, derived from the first block that carries one. */
static int brec_first(uint64_t nblk, uint64_t *first)
{
    for (uint64_t j = 0; j < nblk; j++) {
        const uint8_t *b = g_buf + j * BRU_BLK;
        uint64_t v;
        if (bru_known(b) && bru_hex(b + 0x88, 8, &v) && v >= j) { *first = v - j; return 1; }
    }
    return 0;
}

static const char *brec_read(rd_t *d, brec_t *r)
{
    uint64_t n;
    const char *res = rd_next(d, &n);
    r->valid = 0;
    if (strcmp(res, "data") != 0) return res;
    r->nblk = n / BRU_BLK;
    if (!r->nblk || !brec_first(r->nblk, &r->first)) {
        snprintf(d->err, sizeof d->err, "record without BRU block headers");
        return "junk";
    }
    r->valid = 1; r->cur = 0;
    return "data";
}

typedef struct { int arch; uint64_t base_rec, base_blk; } barch_t;

/* Put the cursor on block `target` of archive `arch`. Returns 0, or -1 with d->err set. */
static int bru_seek(plan_t *p, rd_t *d, brec_t *r, barch_t *a, int arch, uint64_t target)
{
    uint64_t bpr = p->rec / BRU_BLK;
    if (a->arch != arch) {
        if (arch == 0) { a->base_rec = 0; a->base_blk = p->vol_first; }
        else {
            /* archive k starts after k filemarks: measure where, and its first blk_num */
            if (rd_rewind(d) < 0 || rd_space_fm(d, (uint32_t)arch) < 0) return -1;
            a->base_rec = d->blk;
            const char *res = brec_read(d, r);
            if (strcmp(res, "data") != 0) {
                if (strcmp(res, "error") != 0 && strcmp(res, "junk") != 0)
                    snprintf(d->err, sizeof d->err, "archive %d: %s right after its filemark", arch, res);
                return -1;
            }
            a->base_blk = r->first;
        }
        a->arch = arch;
    }
    if (r->valid && target >= r->first && target < r->first + r->nblk) { r->cur = target - r->first; return 0; }
    if (target < a->base_blk) {
        snprintf(d->err, sizeof d->err, "block %" PRIu64 " is before this tape's first block %" PRIu64,
                 target, a->base_blk);
        return -1;
    }

    uint64_t est = a->base_rec + (target - a->base_blk) / bpr;
    for (int tries = 0; tries < 3; tries++) {           /* first try + up to 2 corrections */
        if (g_sigcount) { snprintf(d->err, sizeof d->err, "stopped"); return -1; }
        if (rd_seek(d, -1, est, p->rec) < 0) return -1;
        const char *res = brec_read(d, r);
        if (!strcmp(res, "error")) return -1;
        if (strcmp(res, "data") != 0 && strcmp(res, "junk") != 0) {
            snprintf(d->err, sizeof d->err, "%s while seeking block %" PRIu64, res, target);
            return -1;
        }
        if (r->valid && target >= r->first && target < r->first + r->nblk) { r->cur = target - r->first; return 0; }
        if (!r->valid) { est++; continue; }
        int64_t delta = ((int64_t)target - (int64_t)r->first);
        delta = delta >= 0 ? delta / (int64_t)bpr : -((-delta + (int64_t)bpr - 1) / (int64_t)bpr);
        if (delta == 0) delta = 1;
        if ((int64_t)est + delta < 0) break;
        est = (uint64_t)((int64_t)est + delta);
    }
    /* last resort: read forward from where we are */
    while (r->valid && target >= r->first + r->nblk && (target - r->first) * BRU_BLK <= SEEK_THROUGH) {
        if (g_sigcount) { snprintf(d->err, sizeof d->err, "stopped"); return -1; }
        const char *res = brec_read(d, r);
        if (strcmp(res, "data") != 0) break;
        if (target >= r->first && target < r->first + r->nblk) { r->cur = target - r->first; return 0; }
    }
    snprintf(d->err, sizeof d->err, "could not find BRU block %" PRIu64 " (landed at %" PRIu64 ")",
             target, r->valid ? r->first : 0);
    return -1;
}

/* Path at 0x000 (NUL-terminated within 128 bytes) equals the plan's path? */
static int bru_path_ok(const xbru_t *f, const uint8_t *b)
{
    if (!f->check_path) return 1;
    const uint8_t *z = memchr(b, 0, 128);
    size_t n = z ? (size_t)(z - b) : 128;
    return n == f->path_len && !memcmp(b, f->path, n);
}

static int extract_bru(plan_t *p, const char *stage, rd_t *d, xstat_t *x, char *fatal, size_t fatal_n)
{
    brec_t r = { 0 };
    barch_t a = { -1, 0, 0 };
    int seek_fail = 0;
    for (size_t i = 0; i < p->nb; i++) {
        if (g_sigcount) return 1;
        xbru_t *f = &p->b[i];
        x->current_id = f->id;
        char err[256] = "";
        const char *end = "error";
        uint64_t written = 0; int64_t expected = -1; int truncated = 0;
        char hex[33] = "", xxh[17] = "";
        hash2_t md5; hash2_init(&md5);
        int fd = -1;

        if (bru_seek(p, d, &r, &a, f->arch, f->start) < 0) {
            if (g_sigcount) return 1;
            snprintf(err, sizeof err, "%s", d->err);
            r.valid = 0;
            if (++seek_fail >= 3) { snprintf(fatal, fatal_n, "positioning keeps failing: %s", d->err); return -1; }
            goto done;
        }
        seek_fail = 0;
        {
            const uint8_t *b = g_buf + r.cur * BRU_BLK;
            uint64_t blk = 0, seq = 0, len = 0;
            /* A file continued from an earlier tape may resume on an xattr/ACL block (6789)
             * before its data blocks (3456): accept either, and never write a 6789 payload. */
            const char *want = f->continued ? "3456" : "2345";
            int xattr_start = f->continued && !memcmp(b + 0xB0, "6789", 4);
            if ((memcmp(b + 0xB0, want, 4) != 0 && !xattr_start) || !bru_hex(b + 0x88, 8, &blk) || blk != f->start) {
                snprintf(err, sizeof err, "block %" PRIu64 " is not the expected %s block (magic %.4s)", f->start,
                         f->continued ? "3456 or 6789" : want, (const char *)(b + 0xB0));
                goto done;
            }
            if (!bru_path_ok(f, b)) {
                snprintf(err, sizeof err, "path at block %" PRIu64 " does not match the catalog", blk);
                goto done;
            }
            seq = bru_hexd(b + 0xC4, 8);
            len = xattr_start ? 0 : bru_hexd(b + 0xDC, 4);
            if (!f->continued) expected = (int64_t)((bru_hexd(b + 0x278, 8) << 32) | bru_hexd(b + 0x1B8, 8));
            uint64_t poff = f->continued ? 0x100 : 0x400, pmax = BRU_BLK - poff;
            if (len > pmax) {
                snprintf(err, sizeof err, "bad data length %" PRIu64 " at block %" PRIu64, len, blk);
                goto done;
            }
            if ((fd = stage_open(stage, f->id, 1)) < 0) {
                snprintf(err, sizeof err, "stage file: %s", strerror(errno));
                goto done;
            }
            if (len && write_at(fd, b + poff, (size_t)len, 0) < 0) goto write_fail;
            hash2_update(&md5, b + poff, (size_t)len);
            written = len; x->written += len;
            uint64_t expect = blk + 1;
            for (;;) {
                if (g_sigcount) { close(fd); stage_unlink(stage, f->id); return 1; }
                r.cur++;
                if (r.cur >= r.nblk) {
                    const char *res = brec_read(d, &r);
                    if (!strcmp(res, "error")) { snprintf(err, sizeof err, "%s", d->err); break; }
                    if (!strcmp(res, "junk")) { end = "padding"; break; }
                    if (strcmp(res, "data") != 0) { end = res; break; }       /* filemark | eod | eom */
                }
                b = g_buf + r.cur * BRU_BLK;
                if (!bru_known(b)) { end = "padding"; break; }
                if (!memcmp(b + 0xB0, "1234", 4) || !memcmp(b + 0xB0, "2345", 4) || !memcmp(b + 0xB0, "4567", 4)) {
                    end = "next_header";
                    break;
                }
                if (bru_hexd(b + 0xC4, 8) != seq) { end = "next_file"; break; }
                if (!bru_hex(b + 0x88, 8, &blk) || blk != expect) {
                    snprintf(err, sizeof err, "block numbering jumps from %" PRIu64 " to %" PRIu64 "; data missing",
                             expect - 1, blk);
                    break;
                }
                if (!bru_path_ok(f, b)) {
                    snprintf(err, sizeof err, "path at block %" PRIu64 " does not match the catalog", blk);
                    break;
                }
                expect++;
                if (!memcmp(b + 0xB0, "6789", 4)) continue;            /* xattr/ACL block */
                len = bru_hexd(b + 0xDC, 4);
                if (len > 0x700) {
                    snprintf(err, sizeof err, "bad data length %" PRIu64 " at block %" PRIu64, len, blk);
                    break;
                }
                if (len && write_at(fd, b + 0x100, (size_t)len, (off_t)written) < 0) goto write_fail;
                hash2_update(&md5, b + 0x100, (size_t)len);
                written += len; x->written += len;
                x_progress(x, 0);
            }
        }
        if (!err[0]) {
            int tape_end = !strcmp(end, "filemark") || !strcmp(end, "eod") || !strcmp(end, "eom");
            /* A header size can be 0 for a file with data (seen on real tapes), so a size
             * difference is reported (expected_size) and judged by the caller, not failed here. */
            truncated = tape_end && (f->continued || expected <= 0 || written < (uint64_t)expected);
        }
        goto done;
    write_fail:
        snprintf(fatal, fatal_n, "writing the restored file failed: %s", strerror(errno));
        close(fd); stage_unlink(stage, f->id);
        return -1;
    done:
        if (fd >= 0) close(fd);
        if (err[0]) stage_unlink(stage, f->id);
        else hash2_final(&md5, hex, xxh);
        x_file(x, f->id, err[0] ? err : NULL, written, hex, xxh, 1, truncated, expected, end);
        x_progress(x, 0);
    }
    return 0;
}

/* stage == NULL: --verify-only (LTFS plans only): read and hash, write nothing. */
static int cmd_extract(const char *plan_path, const char *stage, const char *from_file)
{
    plan_t p;
    const char *perr = plan_load(plan_path, &p);
    rd_t d; memset(&d, 0, sizeof d); d.fd = -1;
    xstat_t x; memset(&x, 0, sizeof x);
    x.d = &d; x.current_id = -1;
    char fatal[300] = "";
    struct stat st;
    if (!perr && stage && (stat(stage, &st) < 0 || !S_ISDIR(st.st_mode))) perr = "--stage-dir is not a directory";
    if (!perr && !stage && !p.ltfs) perr = "--verify-only reads LTFS plans only";
    if (!perr && from_file && (d.fd = open(from_file, O_RDONLY)) < 0) perr = "cannot open --from-file";
    if (!perr && p.rec > g_buflen) {
        long pg = sysconf(_SC_PAGESIZE); if (pg <= 0) pg = 16384;
        void *mem = NULL;
        size_t want = ((size_t)p.rec + (size_t)pg - 1) / (size_t)pg * (size_t)pg;
        if (posix_memalign(&mem, (size_t)pg, want) != 0) perr = "out of memory";
        else { free(g_buf); g_buf = mem; g_buflen = want; }
    }
    if (perr) {
        JO(NULL); jbool("ok", 0); jstr("cmd", g_cmd); jstr("type", "done"); jstr("error", perr); JC(); jend();
        if (d.fd >= 0) close(d.fd);
        free(p.f); free(p.e); free(p.b);
        return 1;
    }
    d.rec = (uint32_t)p.rec;
    if (!from_file) hold_sleep_assertion(stage ? CFSTR("LTO App is restoring files from a tape")
                                               : CFSTR("LTO App is verifying a tape"));
    x.t0 = x.tlast = now_s();
    int rc = p.ltfs ? extract_ltfs(&p, stage, &d, &x, fatal, sizeof fatal)
                    : extract_bru(&p, stage, &d, &x, fatal, sizeof fatal);
    int stopped = g_sigcount != 0;
    release_sleep_assertion();
    if (d.fd >= 0) close(d.fd);
    double el = now_s() - x.t0;
    int ok = rc == 0 && !stopped;
    JO(NULL);
    jbool("ok", ok);
    jstr("cmd", g_cmd);
    jstr("type", "done");
    jstr("mode", p.ltfs ? "ltfs" : "bru");
    jbool("verify_only", !stage);
    jstr("source", from_file ? "file" : "drive");
    jbool("stopped", stopped);
    juint("files_planned", p.ltfs ? p.nf : p.nb);
    juint("files_done", x.files_done);
    juint("files_failed", x.files_failed);
    juint("bytes_read", d.bytes_read);
    juint("bytes_written", x.written);
    jnum("elapsed_s", el);
    jnum("mb_per_sec", el > 0 ? (double)d.bytes_read / 1e6 / el : 0.0);
    jstr("error", fatal[0] ? fatal : NULL);
    JC(); jend();
    free(p.f); free(p.e); free(p.b);
    return ok ? 0 : 1;
}

/* ------------------------------------------------------------------ */
/* CLI                                                                 */
/* ------------------------------------------------------------------ */
static void usage_json(const char *msg)
{
    JO(NULL);
    jbool("ok", 0); jstr("cmd", g_cmd); jstr("error", "usage"); jstr("detail", msg);
    jstr("usage",
         "lto_read [--device-index N] <probe | status [--timeout S] | mam [--partition 0|1] | rewind | "
         "locate [--partition P] --block B | space-eod | space-fm --count N | "
         "read-block [--bufsize N] [--out FILE] [--preview N] | read-to-fm --out FILE [--bufsize N] | "
         "unload | wait-ready [--timeout S] | "
         "bru-scan --out NDJSON [--from-file RAW] [--bufsize N] [--long-path-dump FILE] | "
         "extract --plan FILE (--stage-dir DIR | --verify-only) [--from-file RAW] [--bufsize N]>");
    JC(); jend();
}

static int parse_i64(const char *s, int64_t *out)
{
    char *e; errno = 0;
    long long v = strtoll(s, &e, 0);
    if (errno || !*s || *e) return 0;
    *out = v; return 1;
}

static void cleanup(void) { close_out(); release_sleep_assertion(); release_device(); }

int main(int argc, char **argv)
{
    int64_t partition = -1, count = 0, bufsize = MIB, preview = 256, devidx = 0;
    int64_t block = -1;
    double timeout_s = -1;
    int have_count = 0, verify_only = 0;
    const char *out = NULL, *sub = NULL, *from_file = NULL, *lp_dump = NULL, *plan = NULL, *stage = NULL;

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        int64_t v;
        int has_val = (i + 1 < argc);
        if (a[0] != '-' || a[1] != '-') {
            if (sub) { usage_json("unexpected argument"); return 2; }
            sub = a; g_cmd = a; continue;
        }
        if (!strcmp(a, "--verify-only")) { verify_only = 1; continue; }
        if (!has_val) { usage_json("option needs a value"); return 2; }
        const char *val = argv[++i];
        if (!strcmp(a, "--out")) { out = val; continue; }
        if (!strcmp(a, "--from-file")) { from_file = val; continue; }
        if (!strcmp(a, "--long-path-dump")) { lp_dump = val; continue; }
        if (!strcmp(a, "--plan")) { plan = val; continue; }
        if (!strcmp(a, "--stage-dir")) { stage = val; continue; }
        if (!parse_i64(val, &v)) { usage_json("option value must be an integer"); return 2; }
        if      (!strcmp(a, "--partition"))    partition = v;
        else if (!strcmp(a, "--block"))        block = v;
        else if (!strcmp(a, "--count"))        { count = v; have_count = 1; }
        else if (!strcmp(a, "--bufsize"))      bufsize = v;
        else if (!strcmp(a, "--preview"))      preview = v;
        else if (!strcmp(a, "--timeout"))      timeout_s = (double)v;
        else if (!strcmp(a, "--device-index")) devidx = v;
        else { usage_json("unknown option"); return 2; }
    }
    if (!sub) { usage_json("missing subcommand"); return 2; }

    static const char *subs[] = { "status", "mam", "rewind", "locate", "space-eod", "space-fm",
                                  "read-block", "read-to-fm", "unload", "wait-ready", "bru-scan", "extract", "probe" };
    int known = 0;
    for (size_t i = 0; i < sizeof subs / sizeof subs[0]; i++) if (!strcmp(sub, subs[i])) known = 1;
    if (!known) { usage_json("unknown subcommand"); return 2; }
    if (bufsize < 1 || bufsize > READ6_MAX) { usage_json("--bufsize must be 1..16777215"); return 2; }
    if (preview < 0 || preview > 4095) { usage_json("--preview must be 0..4095"); return 2; }
    if (devidx < 0) { usage_json("--device-index must be >= 0"); return 2; }
    if (!strcmp(sub, "mam") && partition < 0) partition = 0;
    if (!strcmp(sub, "mam") && partition > 1) { usage_json("--partition must be 0 or 1"); return 2; }
    if (!strcmp(sub, "locate") && (block < 0 || partition > 255)) {
        usage_json("locate needs --block B (>=0), --partition 0..255");
        return 2;
    }
    if (!strcmp(sub, "space-fm") && (!have_count || count < -8388608 || count > 8388607)) {
        usage_json("space-fm needs --count N (signed 24-bit)"); return 2;
    }
    if (!strcmp(sub, "read-to-fm") && !out) { usage_json("read-to-fm needs --out FILE"); return 2; }
    if (!strcmp(sub, "bru-scan") && !out) { usage_json("bru-scan needs --out FILE"); return 2; }
    if (!strcmp(sub, "extract") && (!plan || (!stage == !verify_only))) {
        usage_json("extract needs --plan FILE and one of --stage-dir DIR or --verify-only"); return 2;
    }
    if (verify_only && strcmp(sub, "extract") != 0) { usage_json("--verify-only only applies to extract"); return 2; }
    if (from_file && strcmp(sub, "bru-scan") != 0 && strcmp(sub, "extract") != 0) {
        usage_json("--from-file only applies to bru-scan and extract"); return 2;
    }

    struct sigaction sa; memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_signal; sa.sa_flags = SA_RESTART; sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);
    atexit(cleanup);

    long pg = sysconf(_SC_PAGESIZE); if (pg <= 0) pg = 16384;
    size_t want = (size_t)bufsize > MIB ? (size_t)bufsize : MIB;
    g_buflen = (want + (size_t)pg - 1) / (size_t)pg * (size_t)pg;
    void *mem = NULL;
    if (posix_memalign(&mem, (size_t)pg, g_buflen) != 0) {
        JO(NULL); jbool("ok", 0); jstr("cmd", g_cmd); jstr("error", "posix_memalign failed"); JC(); jend();
        return 3;
    }
    g_buf = mem; memset(g_buf, 0, g_buflen);

    if (from_file) {                 /* offline: parse a raw dump, never touch the drive */
        int rc = !strcmp(sub, "extract") ? cmd_extract(plan, verify_only ? NULL : stage, from_file)
                                         : cmd_bru_scan((uint32_t)bufsize, out, from_file, lp_dump);
        free(g_buf);
        if (g_sigcount && rc == 0) rc = 130;
        return rc;
    }

    if (!open_device((int)devidx)) {
        char tmp[16]; snprintf(tmp, sizeof tmp, "0x%08x", (unsigned)g_open_kr);
        emit_header(0); jstr("error", g_open_err); jint("kr", (int64_t)g_open_kr); jstr("kr_hex", tmp);
        jint("open_kr", (int64_t)g_open_kr); jstr("open_kr_hex", tmp);
        JC(); jend();
        cleanup(); free(g_buf);
        return 3;
    }

    int rc;
    if      (!strcmp(sub, "probe"))      rc = cmd_probe();
    else if (!strcmp(sub, "status"))     rc = cmd_status(timeout_s < 0 ? 10 : timeout_s);
    else if (!strcmp(sub, "wait-ready")) rc = cmd_wait_ready(timeout_s < 0 ? 300 : timeout_s);
    else if (!strcmp(sub, "mam"))        rc = cmd_mam((int)partition);
    else if (!strcmp(sub, "rewind"))     rc = cmd_rewind();
    else if (!strcmp(sub, "locate"))     rc = cmd_locate((int)partition, (uint64_t)block);
    else if (!strcmp(sub, "space-eod"))  rc = cmd_space(3, 0);
    else if (!strcmp(sub, "space-fm"))   rc = cmd_space(1, (int32_t)count);
    else if (!strcmp(sub, "read-block")) rc = cmd_read_block((uint32_t)bufsize, out, (uint32_t)preview);
    else if (!strcmp(sub, "read-to-fm")) rc = cmd_read_to_fm((uint32_t)bufsize, out);
    else if (!strcmp(sub, "bru-scan"))   rc = cmd_bru_scan((uint32_t)bufsize, out, NULL, lp_dump);
    else if (!strcmp(sub, "extract"))    rc = cmd_extract(plan, verify_only ? NULL : stage, NULL);
    else                                 rc = cmd_unload();

    cleanup();
    free(g_buf);
    if (g_sigcount && rc == 0) rc = 130;
    return rc;
}
