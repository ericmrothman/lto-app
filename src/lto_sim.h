/*
 * lto_sim.h — a CDB-level LTO-5 tape simulator, for tests. Included by lto_scsi.h only.
 *
 * LTO_SIM_TAPE=<dir> makes scsi_once() hand every CDB to sim_exec() instead of IOKit, so every
 * real code path runs: CDB builders, the allowlist, sense parsing, the scanner, deep scan, restore.
 * IOKit is never touched in sim mode. Read-only: it implements no command that writes, and opens the
 * tape's record files O_RDONLY, so a test can never change its fixture's data. Tapes are built by
 * tests/sim_suite.py (TapeImage) straight into the files below.
 *
 * <dir> is the drive. If <dir>/current is a symlink to another folder, that folder is the loaded
 * tape; otherwise <dir> itself is the tape. <dir>/unloaded means no tape in the drive (UNLOAD makes
 * it; delete it to "insert" the tape again). <dir>/becoming_ready holding a number N makes the next N
 * medium commands answer 2/04/01 (a cartridge still loading). A missing tape folder is a factory-blank
 * cartridge (no partitions, nothing on it).
 *
 * Tape folder:
 *   config     key=value, edited by hand or a test (read on every open):
 *              capacity_mib (blank single partition), eom_at_bytes / eom_at_mib (early warning on
 *              the last partition), wp, density, worm, serial, ua_at_op
 *   state      "key value" lines: nparts, cap0, cap1 (bytes), serial, vcr, position and mode settings
 *              (part, blk, buffered, blocklen, dce), loads, written_life, and MAM attributes as
 *              "attr <part> <id hex> <format> <value hex>": part -1 for host attributes, except 0x080C
 *              (VCI) on its own partition. The simulator saves position and counters here.
 *   pN.dat     partition N's records, back to back
 *   pN.idx     one 16-byte entry per logical object: offset(8) length(4) type(4: 0 data, 1 filemark)
 * Environment overrides (per process): LTO_SIM_UA_AT_OP (UNIT ATTENTION on the Nth command, like a
 * bus reset), LTO_SIM_EOM_AT_BYTES.
 *
 * Commands: TEST UNIT READY, REWIND, READ(6), SPACE(6), INQUIRY, MODE SENSE(6/10), LOAD/UNLOAD,
 * READ POSITION (long), LOG SENSE (0x31), READ ATTRIBUTE, LOCATE(16). Anything else: 5/20/00.
 */
#include <sys/file.h>
#include <limits.h>

#define SIM_MAX_ATTR 64
#define SIM_LTO5_TOTAL_MIB 1430511ull

typedef struct { int part; unsigned id; int fmt; size_t len; uint8_t v[160]; } sim_attr;
typedef struct { uint64_t off; uint32_t len; uint32_t type; } sim_rec;

static struct {
    int on;
    char root[PATH_MAX], tape[PATH_MAX];
    int lockfd, fd_dat[2], fd_idx[2];
    uint64_t nrec[2], used[2];
    /* config */
    uint64_t cfg_cap_single, eom_at;
    int wp, density, worm;
    long ua_at_op, ops;
    /* state */
    int nparts, part, buffered, dce, unloaded, loading;
    uint64_t blk, cap[2], written_life, loads;
    uint32_t blocklen, vcr;
    char serial[33];
    sim_attr attr[SIM_MAX_ATTR]; int nattr;
} S;

static uint64_t sim_u64(const char *s) { return s ? strtoull(s, NULL, 0) : 0; }

static void sim_path(char *out, size_t n, const char *base, const char *name) { snprintf(out, n, "%s/%s", base, name); }

/* key=value / "key value" lines -> callback */
static void sim_kv(const char *path, void (*fn)(const char *k, const char *v))
{
    FILE *f = fopen(path, "r");
    if (!f) return;
    char line[1024];
    while (fgets(line, sizeof line, f)) {
        size_t n = strlen(line);
        while (n && (line[n - 1] == '\n' || line[n - 1] == '\r')) line[--n] = 0;
        if (!n || line[0] == '#') continue;
        char *sep = strpbrk(line, "= ");
        if (!sep) continue;
        *sep = 0;
        fn(line, sep + 1);
    }
    fclose(f);
}

static int hexv(int c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static void sim_cfg(const char *k, const char *v)
{
    if (!strcmp(k, "capacity_mib")) S.cfg_cap_single = sim_u64(v) * MIB;
    else if (!strcmp(k, "eom_at_bytes")) S.eom_at = sim_u64(v);
    else if (!strcmp(k, "eom_at_mib")) S.eom_at = sim_u64(v) * MIB;
    else if (!strcmp(k, "wp")) S.wp = (int)sim_u64(v);
    else if (!strcmp(k, "density")) S.density = (int)sim_u64(v);
    else if (!strcmp(k, "worm")) S.worm = (int)sim_u64(v);
    else if (!strcmp(k, "serial")) snprintf(S.serial, sizeof S.serial, "%s", v);
    else if (!strcmp(k, "ua_at_op")) S.ua_at_op = (long)sim_u64(v);
}

static void sim_state_kv(const char *k, const char *v)
{
    if (!strcmp(k, "nparts")) S.nparts = (int)sim_u64(v);
    else if (!strcmp(k, "part")) S.part = (int)sim_u64(v);
    else if (!strcmp(k, "blk")) S.blk = sim_u64(v);
    else if (!strcmp(k, "buffered")) S.buffered = (int)sim_u64(v);
    else if (!strcmp(k, "blocklen")) S.blocklen = (uint32_t)sim_u64(v);
    else if (!strcmp(k, "dce")) S.dce = (int)sim_u64(v);
    else if (!strcmp(k, "vcr")) S.vcr = (uint32_t)sim_u64(v);
    else if (!strcmp(k, "written_life")) S.written_life = sim_u64(v);
    else if (!strcmp(k, "loads")) S.loads = sim_u64(v);
    else if (!strcmp(k, "serial") && !S.serial[0]) snprintf(S.serial, sizeof S.serial, "%s", v);
    else if (!strcmp(k, "cap0")) S.cap[0] = sim_u64(v);
    else if (!strcmp(k, "cap1")) S.cap[1] = sim_u64(v);
    else if (!strcmp(k, "attr") && S.nattr < SIM_MAX_ATTR) {
        int part; unsigned id; int fmt; char hex[400] = "";
        if (sscanf(v, "%d %x %d %399s", &part, &id, &fmt, hex) >= 3) {
            sim_attr *a = &S.attr[S.nattr++];
            memset(a, 0, sizeof *a);
            a->part = part; a->id = id; a->fmt = fmt;
            size_t hl = strlen(hex);
            for (size_t i = 0; i + 1 < hl && a->len < sizeof a->v; i += 2)
                a->v[a->len++] = (uint8_t)(hexv(hex[i]) << 4 | hexv(hex[i + 1]));
        }
    }
}

static void sim_save(void)
{
    char path[PATH_MAX], tmp[PATH_MAX];
    sim_path(path, sizeof path, S.tape, "state");
    snprintf(tmp, sizeof tmp, "%s.tmp", path);
    FILE *f = fopen(tmp, "w");
    if (!f) return;
    fprintf(f, "nparts %d\npart %d\nblk %" PRIu64 "\nbuffered %d\nblocklen %u\ndce %d\nvcr %u\n"
               "written_life %" PRIu64 "\nloads %" PRIu64 "\nserial %s\ncap0 %" PRIu64 "\ncap1 %" PRIu64 "\n",
            S.nparts, S.part, S.blk, S.buffered, S.blocklen, S.dce, S.vcr, S.written_life, S.loads, S.serial,
            S.cap[0], S.cap[1]);
    for (int i = 0; i < S.nattr; i++) {
        fprintf(f, "attr %d %04x %d ", S.attr[i].part, S.attr[i].id, S.attr[i].fmt);
        for (size_t j = 0; j < S.attr[i].len; j++) fprintf(f, "%02x", S.attr[i].v[j]);
        fputc('\n', f);
    }
    if (fclose(f) == 0) rename(tmp, path);
}

static void sim_open_parts(void)
{
    for (int p = 0; p < 2; p++) {
        if (S.fd_dat[p] >= 0) { close(S.fd_dat[p]); S.fd_dat[p] = -1; }
        if (S.fd_idx[p] >= 0) { close(S.fd_idx[p]); S.fd_idx[p] = -1; }
        S.nrec[p] = S.used[p] = 0;
        if (p >= S.nparts) continue;
        char path[PATH_MAX], name[16];
        snprintf(name, sizeof name, "p%d.dat", p); sim_path(path, sizeof path, S.tape, name);
        S.fd_dat[p] = open(path, O_RDONLY);
        snprintf(name, sizeof name, "p%d.idx", p); sim_path(path, sizeof path, S.tape, name);
        S.fd_idx[p] = open(path, O_RDONLY);
        struct stat st;
        if (S.fd_idx[p] >= 0 && fstat(S.fd_idx[p], &st) == 0) S.nrec[p] = (uint64_t)st.st_size / sizeof(sim_rec);
        if (S.fd_dat[p] >= 0 && fstat(S.fd_dat[p], &st) == 0) S.used[p] = (uint64_t)st.st_size;
    }
}

static int sim_rec_get(int p, uint64_t i, sim_rec *r)
{
    return pread(S.fd_idx[p], r, sizeof *r, (off_t)(i * sizeof *r)) == (ssize_t)sizeof *r ? 0 : -1;
}

/* Returns 0, or -1 when the tape folder is held by another process (like ObtainExclusiveAccess: busy). */
static int sim_open(const char *root)
{
    memset(&S, 0, sizeof S);
    S.on = 1; S.lockfd = -1;
    S.fd_dat[0] = S.fd_dat[1] = S.fd_idx[0] = S.fd_idx[1] = -1;
    snprintf(S.root, sizeof S.root, "%s", root);
    mkdir(S.root, 0755);
    char path[PATH_MAX];
    sim_path(path, sizeof path, S.root, ".drive.lock");
    S.lockfd = open(path, O_RDWR | O_CREAT, 0644);
    if (S.lockfd < 0 || flock(S.lockfd, LOCK_EX | LOCK_NB) < 0) return -1;
    sim_path(path, sizeof path, S.root, "current");
    char real[PATH_MAX];
    struct stat st;
    if (lstat(path, &st) == 0 && realpath(path, real)) snprintf(S.tape, sizeof S.tape, "%s", real);
    else snprintf(S.tape, sizeof S.tape, "%s", S.root);
    mkdir(S.tape, 0755);
    sim_path(path, sizeof path, S.root, "unloaded");
    S.unloaded = access(path, F_OK) == 0;
    sim_path(path, sizeof path, S.root, "becoming_ready");
    FILE *lf = fopen(path, "r");
    if (lf) { if (fscanf(lf, "%d", &S.loading) != 1) S.loading = 0; fclose(lf); }

    /* defaults: a factory-blank LTO-5 data cartridge */
    S.density = 0x58; S.buffered = 1; S.nparts = 1; S.blocklen = 0; S.dce = 1; S.vcr = 1;
    sim_path(path, sizeof path, S.tape, "config");
    sim_kv(path, sim_cfg);
    const char *e;
    if ((e = getenv("LTO_SIM_UA_AT_OP")) && *e) S.ua_at_op = atol(e);
    if ((e = getenv("LTO_SIM_EOM_AT_BYTES")) && *e) S.eom_at = strtoull(e, NULL, 0);
    sim_path(path, sizeof path, S.tape, "state");
    int fresh = access(path, F_OK) != 0;
    sim_kv(path, sim_state_kv);
    if (fresh) {
        S.cap[0] = S.cfg_cap_single ? S.cfg_cap_single : SIM_LTO5_TOTAL_MIB * MIB;
        if (!S.serial[0]) {             /* a stable 10-character serial from the folder name */
            uint32_t h = 2166136261u;
            for (const char *c = S.tape; *c; c++) h = (h ^ (uint8_t)*c) * 16777619u;
            snprintf(S.serial, sizeof S.serial, "SIM%07X", h & 0xFFFFFFF);
        }
    }
    S.loads++;
    sim_open_parts();
    sim_save();
    return 0;
}

static void sim_close(void)
{
    if (!S.on) return;
    sim_save();
    for (int p = 0; p < 2; p++) {
        if (S.fd_dat[p] >= 0) close(S.fd_dat[p]);
        if (S.fd_idx[p] >= 0) close(S.fd_idx[p]);
        S.fd_dat[p] = S.fd_idx[p] = -1;
    }
    if (S.lockfd >= 0) { close(S.lockfd); S.lockfd = -1; }
    S.on = 0;
}

/* ---- sense ---- */
static void sim_sense(scsi_result *r, int key, int asc, int ascq, int fm, int eom, int ili, int64_t info)
{
    r->status = kSCSITaskStatus_CHECK_CONDITION;
    uint8_t *s = r->sense;
    memset(s, 0, sizeof r->sense);
    s[0] = 0x70 | (info ? 0x80 : 0);
    s[2] = (uint8_t)(key | (fm ? 0x80 : 0) | (eom ? 0x40 : 0) | (ili ? 0x20 : 0));
    put_be32(s + 3, (uint32_t)(int32_t)info);
    s[7] = 10;
    s[12] = (uint8_t)asc; s[13] = (uint8_t)ascq;
    parse_sense(r);
}

static uint64_t sim_eom_at(int p)
{
    uint64_t cap = S.cap[p];
    if (S.eom_at && p == S.nparts - 1 && S.eom_at < cap) return S.eom_at;
    uint64_t margin = cap / 64 > MIB ? cap / 64 : (cap > MIB ? MIB : cap / 2);
    return cap - margin;
}

static uint64_t sim_file_no(int p, uint64_t blk)
{
    uint64_t n = 0; sim_rec r;
    for (uint64_t i = 0; i < blk && i < S.nrec[p]; i++) if (sim_rec_get(p, i, &r) == 0 && r.type == 1) n++;
    return n;
}

/* ---- MAM ---- */
static sim_attr *sim_attr_find(int part, unsigned id)
{
    for (int i = 0; i < S.nattr; i++) if (S.attr[i].id == id && S.attr[i].part == part) return &S.attr[i];
    return NULL;
}

static size_t sim_put_attr(uint8_t *b, unsigned id, int ro, int fmt, const void *v, size_t len)
{
    b[0] = (uint8_t)(id >> 8); b[1] = (uint8_t)id; b[2] = (uint8_t)((ro ? 0x80 : 0) | fmt);
    b[3] = (uint8_t)(len >> 8); b[4] = (uint8_t)len;
    memcpy(b + 5, v, len);
    return 5 + len;
}

static size_t sim_put_attr_u(uint8_t *b, unsigned id, uint64_t v, size_t n)
{
    uint8_t t[8];
    for (size_t i = 0; i < n; i++) t[i] = (uint8_t)(v >> (8 * (n - 1 - i)));
    return sim_put_attr(b, id, 1, 0, t, n);
}

static size_t sim_put_attr_s(uint8_t *b, unsigned id, const char *s, size_t n)
{
    uint8_t t[64]; memset(t, ' ', n);
    memcpy(t, s, strlen(s) < n ? strlen(s) : n);
    return sim_put_attr(b, id, 1, 1, t, n);
}

static size_t sim_mam(int part, unsigned first, uint8_t *out)
{
    uint8_t *b = out + 4;
    size_t n = 0;
    uint64_t cap = S.cap[part], used = S.used[part];
    struct { unsigned id; int kind; uint64_t v; size_t n; const char *s; } dev[] = {
        {0x0000, 0, (cap > used ? cap - used : 0) / MIB, 8, NULL},
        {0x0001, 0, cap / MIB, 8, NULL},
        {0x0002, 0, 0, 8, NULL},
        {0x0003, 0, S.loads, 8, NULL},
        {0x0004, 0, 4096, 8, NULL},
        {0x0005, 1, 0, 8, "LTO-CVE"},
        {0x0006, 0, (uint64_t)S.density, 1, NULL},
        {0x0007, 0, 1, 2, NULL},
        {0x0009, 0, S.vcr, 4, NULL},
        {0x0220, 0, S.written_life / MIB, 8, NULL},
        {0x0221, 0, 0, 8, NULL},
        {0x0222, 0, 0, 8, NULL},
        {0x0223, 0, 0, 8, NULL},
        {0x0400, 1, 0, 8, "SIMTAPE"},
        {0x0401, 1, 0, 32, S.serial},
        {0x0402, 0, 846, 4, NULL},
        {0x0403, 0, 127, 4, NULL},
        {0x0404, 1, 0, 8, "LTO-CVE"},
        {0x0405, 0, (uint64_t)S.density, 1, NULL},
        {0x0406, 1, 0, 8, "20260101"},
        {0x0407, 0, 16384, 8, NULL},
        {0x0408, 0, S.worm ? 0x80 : 0x00, 1, NULL},
        {0x0409, 0, 0, 2, NULL},
    };
    for (size_t i = 0; i < sizeof dev / sizeof dev[0]; i++) {
        if (dev[i].id < first) continue;
        n += dev[i].kind ? sim_put_attr_s(b + n, dev[i].id, dev[i].s, dev[i].n)
                         : sim_put_attr_u(b + n, dev[i].id, dev[i].v, dev[i].n);
    }
    /* host attributes, ascending: 0x080C belongs to its partition, the rest show on partition 0 */
    for (unsigned id = 0x0800; id <= 0x0FFF; id++) {
        if (id < first) continue;
        sim_attr *a = id == 0x080C ? sim_attr_find(part, id) : (part == 0 ? sim_attr_find(-1, id) : NULL);
        if (a) n += sim_put_attr(b + n, a->id, 0, a->fmt, a->v, a->len);
    }
    put_be32(out, (uint32_t)n);
    return n + 4;
}

/* ---- mode pages ---- */
static size_t sim_page(int page, int pc, uint8_t *b)
{
    if (page == 0x0F) {
        memset(b, 0, 16); b[0] = 0x0F; b[1] = 0x0E;
        if (pc == 1) { b[2] = 0x80; return 16; }
        b[2] = (uint8_t)((S.dce ? 0x80 : 0) | 0x40); b[3] = 0x80;
        put_be32(b + 4, S.dce ? 1 : 0); put_be32(b + 8, 1);
        return 16;
    }
    if (page == 0x10) {
        memset(b, 0, 16); b[0] = 0x10; b[1] = 0x0E;
        if (pc == 1) return 16;
        b[8] = 0x00; b[10] = 0x18;           /* SEW: synchronize at early warning */
        return 16;
    }
    return 0;
}

static void sim_mode_sense(scsi_result *r, int ten, uint8_t *out, uint64_t alloc, const uint8_t *cdb)
{
    int dbd = (cdb[1] >> 3) & 1, pc = cdb[2] >> 6, page = cdb[2] & 0x3F;
    uint8_t b[256]; memset(b, 0, sizeof b);
    size_t h = ten ? 8 : 4, n = h;
    if (!dbd) {
        uint8_t *d = b + n;
        d[0] = pc == 1 ? 0 : (uint8_t)S.density;
        put_be24(d + 5, pc == 1 ? 0xFFFFFFu : S.blocklen);
        n += 8;
    }
    if (page == 0x3F) { n += sim_page(0x0F, pc, b + n); n += sim_page(0x10, pc, b + n); }
    else if (page == 0x0F || page == 0x10) n += sim_page(page, pc, b + n);
    else if (page != 0x00) { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); return; }
    uint8_t dev = pc == 1 ? 0x70 : (uint8_t)((S.wp ? 0x80 : 0) | (S.buffered << 4));
    if (ten) { put_be16(b, (uint16_t)(n - 2)); b[3] = dev; put_be16(b + 6, dbd ? 0 : 8); }
    else { b[0] = (uint8_t)(n - 1); b[2] = dev; b[3] = dbd ? 0 : 8; }
    size_t give = n < alloc ? n : (size_t)alloc;
    memcpy(out, b, give);
    r->status = kSCSITaskStatus_GOOD; r->realized = give;
}

static void sim_logsense(scsi_result *r, uint8_t *out, uint64_t alloc, int page)
{
    uint8_t b[64]; memset(b, 0, sizeof b);
    size_t n = 4;
    if (page == 0x00) { b[0] = 0; b[4] = 0x00; b[5] = 0x31; n = 6; }
    else if (page == 0x31) {
        b[0] = 0x31;
        uint64_t v[4] = { (S.cap[0] > S.used[0] ? S.cap[0] - S.used[0] : 0) / MIB,
                          S.nparts > 1 ? (S.cap[1] > S.used[1] ? S.cap[1] - S.used[1] : 0) / MIB : 0,
                          S.cap[0] / MIB, S.nparts > 1 ? S.cap[1] / MIB : 0 };
        for (int i = 0; i < 4; i++) {
            put_be16(b + n, (uint16_t)(i + 1)); b[n + 2] = 0x03; b[n + 3] = 4; put_be32(b + n + 4, (uint32_t)v[i]);
            n += 8;
        }
    } else { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); return; }
    put_be16(b + 2, (uint16_t)(n - 4));
    size_t give = n < alloc ? n : (size_t)alloc;
    memcpy(out, b, give);
    r->status = kSCSITaskStatus_GOOD; r->realized = give;
}

/* ---- motion ---- */
static void sim_space(scsi_result *r, int code, int32_t count)
{
    int p = S.part;
    sim_rec rec;
    if (code == 3) { S.blk = S.nrec[p]; r->status = kSCSITaskStatus_GOOD; return; }
    if (code != 0 && code != 1) { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); return; }
    int32_t left = count < 0 ? -count : count;
    while (left > 0) {
        if (count > 0) {
            if (S.blk >= S.nrec[p]) { sim_sense(r, 8, 0x00, 0x05, 0, 0, 0, left); return; }
            sim_rec_get(p, S.blk, &rec);
            S.blk++;
            if (rec.type == 1) {
                if (code != 1) { sim_sense(r, 0, 0x00, 0x01, 1, 0, 0, left - 1); return; }
                left--;
            } else if (code == 0) left--;
        } else {
            if (S.blk == 0) { sim_sense(r, 0, 0x00, 0x04, 0, 1, 0, left); return; }
            sim_rec_get(p, S.blk - 1, &rec);
            S.blk--;
            if (rec.type == 1) {
                if (code != 1) { sim_sense(r, 0, 0x00, 0x01, 1, 0, 0, left - 1); return; }
                left--;
            } else if (code == 0) left--;
        }
    }
    r->status = kSCSITaskStatus_GOOD;
}

static void sim_read6(scsi_result *r, uint8_t *out, const uint8_t *cdb)
{
    int fixed = cdb[1] & 1, sili = (cdb[1] >> 1) & 1, p = S.part;
    uint32_t want = (uint32_t)((cdb[2] << 16) | (cdb[3] << 8) | cdb[4]);
    if (fixed) { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); return; }
    if (S.blk >= S.nrec[p]) { sim_sense(r, 8, 0x00, 0x05, 0, 0, 0, want); return; }
    sim_rec rec; sim_rec_get(p, S.blk, &rec);
    S.blk++;
    if (rec.type == 1) { sim_sense(r, 0, 0x00, 0x01, 1, 0, 0, want); return; }
    uint32_t give = rec.len < want ? rec.len : want;
    if (give && pread(S.fd_dat[p], out, give, (off_t)rec.off) != (ssize_t)give) {
        sim_sense(r, 3, 0x11, 0, 0, 0, 0, want);
        return;
    }
    r->realized = give;
    if (rec.len > want) {
        sim_sense(r, 0, 0, 0, 0, 0, 1, (int64_t)want - (int64_t)rec.len);
        r->realized = give;
        return;
    }
    if (rec.len < want && !sili) {
        sim_sense(r, 0, 0, 0, 0, 0, 1, (int64_t)(want - rec.len));
        r->realized = give;
        return;
    }
    r->status = kSCSITaskStatus_GOOD;
}

static void sim_exec(scsi_result *r, void *buf, uint64_t len, UInt8 dir)
{
    const uint8_t *c = r->cdb;
    uint8_t *b = (uint8_t *)buf;
    r->kr = kIOReturnSuccess; r->executed = 1; r->status = kSCSITaskStatus_GOOD;
    r->response = kSCSIServiceResponse_TASK_COMPLETE;
    (void)dir;
    S.ops++;
    if (S.ua_at_op && S.ops == S.ua_at_op) {
        /* power-on reset: position and mode settings are gone */
        S.part = 0; S.blk = 0; S.blocklen = 0; S.buffered = 1;
        sim_sense(r, 6, 0x29, 0x00, 0, 0, 0, 0);
        sim_save();
        return;
    }
    int medium = !(c[0] == 0x12 || c[0] == 0x1A || c[0] == 0x5A || c[0] == 0x1B || c[0] == 0x4D);
    if (S.unloaded && (medium || (c[0] == 0x1B && !(c[4] & 1)))) { sim_sense(r, 2, 0x3A, 0x00, 0, 0, 0, 0); return; }
    if (S.loading > 0 && medium) {
        char p[PATH_MAX]; sim_path(p, sizeof p, S.root, "becoming_ready");
        if (--S.loading > 0) { FILE *lf = fopen(p, "w"); if (lf) { fprintf(lf, "%d\n", S.loading); fclose(lf); } }
        else unlink(p);
        sim_sense(r, 2, 0x04, 0x01, 0, 0, 0, 0);
        return;
    }
    switch (c[0]) {
    case 0x00: break;                                                    /* TEST UNIT READY */
    case 0x01: S.part = 0; S.blk = 0; break;                             /* REWIND: BOP of partition 0 */
    case 0x08: sim_read6(r, b, c); break;                               /* READ(6) */
    case 0x11: {                                                         /* SPACE(6) */
        int32_t n = (int32_t)((c[2] << 16) | (c[3] << 8) | c[4]);
        if (n & 0x800000) n -= 0x1000000;
        sim_space(r, c[1] & 0x07, n);
        break;
    }
    case 0x12: {                                                         /* INQUIRY */
        uint8_t q[96]; memset(q, 0, sizeof q);
        size_t n;
        if (c[1] & 1) {
            if (c[2] == 0x80) { q[1] = 0x80; q[3] = 10; memcpy(q + 4, "SIMDRV0001", 10); n = 14; }
            else if (c[2] == 0x00) { q[1] = 0x00; q[3] = 2; q[4] = 0x00; q[5] = 0x80; n = 6; }
            else { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); break; }
        } else {
            q[0] = 0x01; q[1] = 0x80; q[2] = 0x06; q[3] = 0x02; q[4] = 91;
            memcpy(q + 8, "HP      ", 8); memcpy(q + 16, "Ultrium 5-SCSI  ", 16); memcpy(q + 32, "Z64D", 4);
            n = 96;
        }
        size_t alloc = (size_t)c[4] | ((size_t)c[3] << 8), give = n < alloc ? n : alloc;
        if (give > len) give = (size_t)len;
        memcpy(b, q, give); r->realized = give;
        break;
    }
    case 0x1A: sim_mode_sense(r, 0, b, c[4] < len ? c[4] : len, c); break;
    case 0x5A: { uint64_t a = be16(c + 7); sim_mode_sense(r, 1, b, a < len ? a : len, c); break; }
    case 0x1B:                                                           /* LOAD/UNLOAD */
        if (c[4] & 1) {
            char p[PATH_MAX];
            sim_path(p, sizeof p, S.root, "unloaded");
            unlink(p);
            S.unloaded = 0;
            S.loads++;
        } else {
            char p[PATH_MAX];
            sim_path(p, sizeof p, S.root, "unloaded");
            int fd = open(p, O_CREAT | O_WRONLY, 0644);
            if (fd >= 0) close(fd);
            S.unloaded = 1;
        }
        S.part = 0; S.blk = 0;
        break;
    case 0x34: {                                                         /* READ POSITION, long form */
        if ((c[1] & 0x1F) != 0x06) { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); break; }
        uint8_t q[32]; memset(q, 0, sizeof q);
        q[0] = (uint8_t)((S.blk == 0 ? 0x80 : 0) | (S.used[S.part] > sim_eom_at(S.part) ? 0x40 : 0));
        put_be32(q + 4, (uint32_t)S.part);
        put_be64(q + 8, S.blk);
        put_be64(q + 16, sim_file_no(S.part, S.blk));
        size_t give = len < 32 ? (size_t)len : 32;
        memcpy(b, q, give); r->realized = give;
        break;
    }
    case 0x4D: { uint64_t a = be16(c + 7); sim_logsense(r, b, a < len ? a : len, c[2] & 0x3F); break; }
    case 0x8C: {                                                         /* READ ATTRIBUTE */
        if ((c[1] & 0x1F) != 0) { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); break; }
        if (c[7] >= S.nparts) { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); break; }
        uint8_t *tmp = calloc(1, 8192);
        if (!tmp) { sim_sense(r, 4, 0x44, 0, 0, 0, 0, 0); break; }
        size_t n = sim_mam(c[7], be16(c + 8), tmp);
        uint64_t alloc = be32(c + 10);
        size_t give = (size_t)(n < alloc ? n : alloc);
        if (give > len) give = (size_t)len;
        memcpy(b, tmp, give); r->realized = give;
        free(tmp);
        break;
    }
    case 0x92: {                                                         /* LOCATE(16) */
        if (((c[1] >> 3) & 7) != 0) { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); break; }
        if (c[1] & 0x02) {
            if (c[3] >= S.nparts) { sim_sense(r, 5, 0x24, 0, 0, 0, 0, 0); break; }
            S.part = c[3];
        }
        uint64_t to = be64(c + 4);
        if (to > S.nrec[S.part]) { S.blk = S.nrec[S.part]; sim_sense(r, 8, 0x00, 0x05, 0, 0, 0, 0); break; }
        S.blk = to;
        break;
    }
    default:
        sim_sense(r, 5, 0x20, 0x00, 0, 0, 0, 0);
    }
    sim_save();
}
