/*
 * lto_scsi.h — the SCSI layer of lto_read.c. Static functions, included once. Holds the device
 * open/release (SCSITaskLib user client), scsi_once / scsi_exec, sense parsing, the JSON writer,
 * big-endian helpers, READ POSITION, the TEST UNIT READY wait, MAM / MODE SENSE / LOG SENSE 0x31
 * helpers, the sleep assertion, MD5 and XXH64 (seed 0).
 *
 * Read-only by construction: scsi_exec() is the only caller of scsi_once(), the only place a CDB reaches
 * the drive, and it refuses (and aborts the process on) any CDB outside the opcode allowlist, including
 * LOAD (only UNLOAD is allowed). `make check-readonly` tests that mechanically on every build.
 *
 * LTO_SIM_TAPE=<dir> swaps the drive for the CDB-level simulator in lto_sim.h; IOKit is never touched.
 */
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOCFPlugIn.h>
#include <IOKit/pwr_mgt/IOPMLib.h>
#include <IOKit/scsi/SCSITaskLib.h>
#include <CommonCrypto/CommonDigest.h>
#include <sys/stat.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define LTO_PROG "lto_read"

#define MIB          (1024u * 1024u)
#define T_SHORT_MS   60000u    /* INQUIRY, TUR, READ POSITION, READ ATTRIBUTE, MODE/LOG SENSE */
#define T_READ_MS    300000u   /* READ(6) */
#define T_MOVE_MS    600000u   /* REWIND, LOCATE, SPACE */
#define T_UNLOAD_MS  300000u   /* LOAD/UNLOAD */
#define READ6_MAX    0xFFFFFFu
#define MAM_ALLOC    65536u

/* ------------------------------------------------------------------ */
/* Device state — released on every exit path (normal, error, signal). */
/* ------------------------------------------------------------------ */
static io_service_t                   g_service = IO_OBJECT_NULL;
static IOCFPlugInInterface          **g_plugin  = NULL;
static SCSITaskDeviceInterface      **g_dev     = NULL;
static SCSITaskInterface **volatile   g_task    = NULL;
static volatile sig_atomic_t g_exclusive = 0, g_dispatcher = 0;
static volatile sig_atomic_t g_sigcount = 0, g_in_cmd = 0;
static volatile int g_out_fd = -1;
static const char *g_cmd = "?";
static int g_sim = 0;                    /* LTO_SIM_TAPE: the simulator stands in for the drive */

static uint8_t *g_buf = NULL;
static size_t   g_buflen = 0;

static char g_vendor[64], g_product[64], g_revision[32];
static uint64_t g_regid = 0;

static void sim_close(void);

static void release_device(void)
{
    if (g_sim) { sim_close(); return; }
    SCSITaskInterface **t = g_task;
    if (t) { g_task = NULL; (*t)->Release(t); }
    if (g_dev) {
        if (g_exclusive)  { g_exclusive = 0;  (*g_dev)->ReleaseExclusiveAccess(g_dev); }
        if (g_dispatcher) { g_dispatcher = 0; (*g_dev)->RemoveCallbackDispatcherFromRunLoop(g_dev); }
        (*g_dev)->Release(g_dev);
        g_dev = NULL;
    }
    /* Plug-in interface must outlive the device interface. */
    if (g_plugin)  { IODestroyPlugInInterface(g_plugin); g_plugin = NULL; }
    if (g_service) { IOObjectRelease(g_service); g_service = IO_OBJECT_NULL; }
}

static void put_fd(int fd, const char *s) { ssize_t r = write(fd, s, strlen(s)); (void)r; }

/*
 * First signal while a SCSI command is in flight: let it finish (a drive mid-
 * rewind keeps rewinding regardless), then the subcommand stops and reports.
 * Second signal: release the drive immediately and exit.
 */
static void on_signal(int sig)
{
    g_sigcount++;
    if (g_in_cmd && g_sigcount == 1) {
        put_fd(2, LTO_PROG ": interrupt received; finishing in-flight SCSI command "
                  "(send again to force release)\n");
        return;
    }
    if (g_in_cmd) {
        g_task = NULL;                   /* never Release() a task that is executing */
        if (g_out_fd >= 0) { close(g_out_fd); g_out_fd = -1; }
        release_device();
        char num[4] = { (char)('0' + (sig / 10) % 10), (char)('0' + sig % 10), 0, 0 };
        put_fd(1, "{\"ok\":false,\"cmd\":\"");
        put_fd(1, g_cmd);
        put_fd(1, "\",\"error\":\"interrupted\",\"forced_release\":true,\"signal\":");
        put_fd(1, num[0] == '0' ? num + 1 : num);
        put_fd(1, "}\n");
        _exit(128 + sig);
    }
    /* Not in a command: main code polls g_sigcount between commands. */
}

/* ------------------------------------------------------------------ */
/* Minimal JSON writer                                                 */
/* ------------------------------------------------------------------ */
static int jd = 0;
static unsigned char jf[64];
static FILE *g_jout = NULL;              /* NULL -> stdout; bru-scan points it at the NDJSON file */
#define JOUT (g_jout ? g_jout : stdout)

static size_t utf8_seq(const uint8_t *s, size_t n)
{
    uint8_t c = s[0];
    size_t L; uint32_t cp;
    if (c < 0x80) return 1;
    if ((c & 0xE0) == 0xC0)      { L = 2; cp = c & 0x1F; }
    else if ((c & 0xF0) == 0xE0) { L = 3; cp = c & 0x0F; }
    else if ((c & 0xF8) == 0xF0) { L = 4; cp = c & 0x07; }
    else return 0;
    if (L > n) return 0;
    for (size_t i = 1; i < L; i++) {
        if ((s[i] & 0xC0) != 0x80) return 0;
        cp = (cp << 6) | (s[i] & 0x3F);
    }
    if ((L == 2 && cp < 0x80) || (L == 3 && cp < 0x800) ||
        (L == 4 && (cp < 0x10000 || cp > 0x10FFFF)) || (cp >= 0xD800 && cp <= 0xDFFF))
        return 0;
    return L;
}

static void jesc(const uint8_t *s, size_t n)
{
    fputc('"', JOUT);
    for (size_t i = 0; i < n;) {
        uint8_t c = s[i];
        if (c == '"' || c == '\\') { fputc('\\', JOUT); fputc(c, JOUT); i++; }
        else if (c < 0x20 || c == 0x7F) { fprintf(JOUT, "\\u%04x", c); i++; }
        else if (c < 0x80) { fputc(c, JOUT); i++; }
        else {
            size_t L = utf8_seq(s + i, n - i);
            if (L) { fwrite(s + i, 1, L, JOUT); i += L; }
            else   { fprintf(JOUT, "\\u%04x", c); i++; }   /* invalid UTF-8 -> Latin-1 */
        }
    }
    fputc('"', JOUT);
}

static void jsep(const char *k)
{
    if (jd > 0) { if (!jf[jd]) fputc(',', JOUT); jf[jd] = 0; }
    if (k) { jesc((const uint8_t *)k, strlen(k)); fputc(':', JOUT); }
}
static void jopen(const char *k, char c) { jsep(k); fputc(c, JOUT); jf[++jd] = 1; }
static void jclose(char c) { fputc(c, JOUT); jd--; }
#define JO(k) jopen((k), '{')
#define JA(k) jopen((k), '[')
#define JC()  jclose('}')
#define JAC() jclose(']')
static void jnull(const char *k) { jsep(k); fputs("null", JOUT); }
static void jstrn(const char *k, const void *s, size_t n) { jsep(k); jesc((const uint8_t *)s, n); }
static void jstr(const char *k, const char *s) { if (!s) jnull(k); else jstrn(k, s, strlen(s)); }
static void jint(const char *k, int64_t v) { jsep(k); fprintf(JOUT, "%" PRId64, v); }
static void juint(const char *k, uint64_t v) { jsep(k); fprintf(JOUT, "%" PRIu64, v); }
static void jbool(const char *k, int v) { jsep(k); fputs(v ? "true" : "false", JOUT); }
static void jnum(const char *k, double v) { jsep(k); fprintf(JOUT, "%.3f", v); }
static void jhex(const char *k, const uint8_t *b, size_t n)
{
    jsep(k); fputc('"', JOUT);
    for (size_t i = 0; i < n; i++) fprintf(JOUT, "%02x", b[i]);
    fputc('"', JOUT);
}
static void jend(void) { fputc('\n', JOUT); fflush(JOUT); }

/* ------------------------------------------------------------------ */
/* Helpers                                                             */
/* ------------------------------------------------------------------ */
static uint16_t be16(const uint8_t *p) { return (uint16_t)((p[0] << 8) | p[1]); }
static uint32_t be32(const uint8_t *p)
{ return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3]; }
static uint64_t be64(const uint8_t *p) { return ((uint64_t)be32(p) << 32) | be32(p + 4); }
static uint64_t beN(const uint8_t *p, size_t n)
{ uint64_t v = 0; for (size_t i = 0; i < n; i++) v = (v << 8) | p[i]; return v; }
static void put_be16(uint8_t *p, uint16_t v) { p[0] = (uint8_t)(v >> 8); p[1] = (uint8_t)v; }
static void put_be24(uint8_t *p, uint32_t v) { p[0] = (uint8_t)(v >> 16); p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)v; }
static void put_be32(uint8_t *p, uint32_t v) { p[0] = (uint8_t)(v >> 24); put_be24(p + 1, v); }
static void put_be64(uint8_t *p, uint64_t v) { put_be32(p, (uint32_t)(v >> 32)); put_be32(p + 4, (uint32_t)v); }

static double now_s(void)
{
    struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

/* Sleep in small slices so signals are noticed promptly. Returns 1 if interrupted. */
static int nap_ms(int ms)
{
    for (int t = 0; t < ms; t += 50) {
        if (g_sigcount) return 1;
        usleep(50000);
    }
    return g_sigcount ? 1 : 0;
}

/* Trim trailing spaces / NULs (ASCII attribute and INQUIRY fields). */
static size_t trimlen(const uint8_t *s, size_t n)
{
    while (n > 0 && (s[n - 1] == ' ' || s[n - 1] == 0)) n--;
    return n;
}

/* ------------------------------------------------------------------ */
/* SCSI execution with sense decoding                                  */
/* ------------------------------------------------------------------ */
typedef struct {
    const char *op;
    uint8_t cdb[16]; int cdb_len;
    IOReturn kr;
    int executed;                  /* the task ran (IOKit returned kIOReturnSuccess) */
    SCSITaskStatus status;
    SCSIServiceResponse response;
    uint64_t realized;
    uint8_t sense[sizeof(SCSI_Sense_Data)];
    int sense_valid, key, asc, ascq, fm, eom, ili, info_valid;
    int deferred;                  /* response code 0x71/0x73: an earlier (buffered) command failed */
    int64_t info;
    int ua_retried, ua_key, ua_asc, ua_ascq;
    double elapsed;
} scsi_result;

static const char *sense_key_name(int k)
{
    static const char *n[16] = {
        "NO SENSE", "RECOVERED ERROR", "NOT READY", "MEDIUM ERROR", "HARDWARE ERROR",
        "ILLEGAL REQUEST", "UNIT ATTENTION", "DATA PROTECT", "BLANK CHECK", "VENDOR SPECIFIC",
        "COPY ABORTED", "ABORTED COMMAND", "RESERVED", "VOLUME OVERFLOW", "MISCOMPARE", "COMPLETED" };
    return (k >= 0 && k < 16) ? n[k] : "?";
}

static const char *asc_desc(int asc, int ascq)
{
    struct { int a, q; const char *d; } t[] = {
        {0x00, 0x00, "no additional sense information"},
        {0x00, 0x01, "filemark detected"},
        {0x00, 0x02, "end-of-partition/medium detected"},
        {0x00, 0x04, "beginning-of-partition/medium detected"},
        {0x00, 0x05, "end-of-data detected"},
        {0x00, 0x07, "programmable early warning detected"},
        {0x04, 0x00, "not ready, cause not reportable"},
        {0x04, 0x01, "becoming ready"},
        {0x04, 0x02, "initializing command required"},
        {0x04, 0x03, "manual intervention required"},
        {0x04, 0x04, "format in progress"},
        {0x0C, 0x00, "write error"},
        {0x11, 0x00, "unrecovered read error"},
        {0x14, 0x00, "recorded entity not found"},
        {0x14, 0x03, "end-of-data not found"},
        {0x20, 0x00, "invalid command operation code"},
        {0x24, 0x00, "invalid field in CDB"},
        {0x26, 0x00, "invalid field in parameter list"},
        {0x27, 0x00, "write protected"},
        {0x28, 0x00, "not ready to ready change, medium may have changed"},
        {0x29, 0x00, "power on, reset, or bus device reset occurred"},
        {0x2A, 0x01, "mode parameters changed"},
        {0x2C, 0x00, "command sequence error"},
        {0x30, 0x00, "incompatible medium installed"},
        {0x30, 0x01, "cannot read medium, unknown format"},
        {0x30, 0x02, "cannot read medium, incompatible format"},
        {0x30, 0x03, "cleaning cartridge installed"},
        {0x31, 0x00, "medium format corrupted"},
        {0x3A, 0x00, "medium not present"},
        {0x3B, 0x00, "sequential positioning error"},
        {0x50, 0x00, "write append error"},
        {0x52, 0x00, "cartridge fault"},
        {0x53, 0x02, "medium removal prevented"},
        {0x74, 0x00, "security error"},
        {0x74, 0x01, "unable to decrypt data"},
        {0x74, 0x02, "unencrypted data encountered while decrypting"},
        {0x74, 0x03, "incorrect data encryption key"},
    };
    for (size_t i = 0; i < sizeof t / sizeof t[0]; i++)
        if (t[i].a == asc && t[i].q == ascq) return t[i].d;
    if (asc == 0x30) return "incompatible medium (other)";
    if (asc == 0x74) return "security/encryption error (other)";
    return NULL;
}

static const char *status_name(SCSITaskStatus s)
{
    switch ((int)s) {
    case 0x00: return "GOOD";
    case 0x02: return "CHECK CONDITION";
    case 0x04: return "CONDITION MET";
    case 0x08: return "BUSY";
    case 0x18: return "RESERVATION CONFLICT";
    case 0x28: return "TASK SET FULL";
    case 0x30: return "ACA ACTIVE";
    case 0x40: return "TASK ABORTED";
    default:   return "OTHER";
    }
}

static void parse_sense(scsi_result *r)
{
    const uint8_t *s = r->sense;
    int rc = s[0] & 0x7F;
    r->deferred = (rc == 0x71 || rc == 0x73);
    if (rc == 0x70 || rc == 0x71) {              /* fixed format */
        r->sense_valid = 1;
        r->key = s[2] & 0x0F;
        r->fm  = (s[2] >> 7) & 1;
        r->eom = (s[2] >> 6) & 1;
        r->ili = (s[2] >> 5) & 1;
        r->info_valid = (s[0] >> 7) & 1;
        r->info = (int32_t)be32(s + 3);          /* signed: READ residue */
        r->asc = s[12]; r->ascq = s[13];
    } else if (rc == 0x72 || rc == 0x73) {       /* descriptor format */
        r->sense_valid = 1;
        r->key = s[1] & 0x0F; r->asc = s[2]; r->ascq = s[3];
        size_t end = 8 + (size_t)s[7];
        if (end > sizeof r->sense) end = sizeof r->sense;
        for (size_t p = 8; p + 2 <= end;) {
            uint8_t type = s[p], len = s[p + 1];
            if (type == 0x00 && p + 12 <= end) {
                r->info_valid = (s[p + 2] >> 7) & 1;
                r->info = (int64_t)be64(s + p + 4);
            } else if (type == 0x04 && p + 4 <= end) {
                r->fm = (s[p + 3] >> 7) & 1; r->eom = (s[p + 3] >> 6) & 1; r->ili = (s[p + 3] >> 5) & 1;
            }
            p += 2 + (size_t)len;
        }
    }
}

static int is_good(const scsi_result *r) { return r->executed && r->status == kSCSITaskStatus_GOOD; }
static int is_check(const scsi_result *r) { return r->executed && r->status == kSCSITaskStatus_CHECK_CONDITION; }
static int sense_is(const scsi_result *r, int key, int asc, int ascq)
{
    return is_check(r) && r->sense_valid && r->key == key &&
           (asc < 0 || r->asc == asc) && (ascq < 0 || r->ascq == ascq);
}

#include "lto_sim.h"

/* The reader's whole vocabulary. Everything else (WRITE, WRITE FILEMARKS, FORMAT, ERASE, MODE SELECT,
 * WRITE ATTRIBUTE, LOG SELECT, LOAD, ...) never reaches the drive from bin/lto_read. */
static const uint8_t READER_OPCODES[] = { 0x00, 0x01, 0x08, 0x11, 0x12, 0x1A, 0x1B, 0x34, 0x4D, 0x5A, 0x8C, 0x92 };

static int cdb_allowed(const uint8_t *cdb, int len)
{
    if (len < 6) return 0;
    if (cdb[0] == 0x1B) return (cdb[4] & 0x01) == 0;     /* LOAD/UNLOAD: unload only (Load = 0) */
    for (size_t i = 0; i < sizeof READER_OPCODES; i++) if (cdb[0] == READER_OPCODES[i]) return 1;
    return 0;
}

/* Executes one CDB. Called only by scsi_exec(), which checks the allowlist first. */
static void scsi_once(scsi_result *r, void *buf, uint64_t len, UInt8 dir, uint32_t timeout_ms)
{
    double t0 = now_s();
    r->executed = 0; r->sense_valid = 0; r->key = r->asc = r->ascq = 0;
    r->fm = r->eom = r->ili = r->info_valid = r->deferred = 0; r->info = 0; r->realized = 0;
    r->status = kSCSITaskStatus_No_Status; r->response = kSCSIServiceResponse_Request_In_Process;
    memset(r->sense, 0, sizeof r->sense);

    if (g_sim) {
        g_in_cmd = 1;
        sim_exec(r, buf, len, dir);
        g_in_cmd = 0;
        r->elapsed = now_s() - t0;
        return;
    }

    SCSITaskInterface **task = (*g_dev)->CreateSCSITask(g_dev);
    if (!task) { r->kr = kIOReturnNoMemory; r->elapsed = now_s() - t0; return; }
    g_task = task;

    r->kr = (*task)->SetCommandDescriptorBlock(task, r->cdb, (UInt8)r->cdb_len);
    if (r->kr == kIOReturnSuccess) {
        if (len > 0) {
            SCSITaskSGElement sg;
            sg.address = (mach_vm_address_t)(uintptr_t)buf;
            sg.length  = (mach_vm_size_t)len;
            r->kr = (*task)->SetScatterGatherEntries(task, &sg, 1, len, dir);
        } else {
            r->kr = (*task)->SetScatterGatherEntries(task, NULL, 0, 0, kSCSIDataTransfer_NoDataTransfer);
        }
    }
    if (r->kr == kIOReturnSuccess) r->kr = (*task)->SetTimeoutDuration(task, timeout_ms);
    if (r->kr == kIOReturnSuccess) {
        SCSI_Sense_Data sd; memset(&sd, 0, sizeof sd);
        SCSITaskStatus st = kSCSITaskStatus_No_Status;
        UInt64 xfer = 0;
        g_in_cmd = 1;
        r->kr = (*task)->ExecuteTaskSync(task, &sd, &st, &xfer);
        g_in_cmd = 0;
        (*task)->GetSCSIServiceResponse(task, &r->response);
        if (r->kr == kIOReturnSuccess) {
            r->executed = 1; r->status = st; r->realized = xfer;
            if (st == kSCSITaskStatus_CHECK_CONDITION) {
                memcpy(r->sense, &sd, sizeof r->sense);
                parse_sense(r);
            }
        }
    }
    if (g_task) { g_task = NULL; (*task)->Release(task); }
    r->elapsed = now_s() - t0;
}

static void scsi_exec(scsi_result *r, const char *op, const uint8_t *cdb, int cdb_len,
                      void *buf, uint64_t len, UInt8 dir, uint32_t timeout_ms)
{
    memset(r, 0, sizeof *r);
    r->op = op; r->cdb_len = cdb_len; memcpy(r->cdb, cdb, (size_t)cdb_len);
    if (!cdb_allowed(cdb, cdb_len)) {
        char msg[96];
        snprintf(msg, sizeof msg, LTO_PROG ": refusing CDB opcode 0x%02X: not a read-only command\n", cdb[0]);
        put_fd(2, msg);
        release_device();
        abort();
    }
    scsi_once(r, buf, len, dir, timeout_ms);
    if (sense_is(r, 0x6, -1, -1)) {             /* UNIT ATTENTION: command not executed; retry once */
        int k = r->key, a = r->asc, q = r->ascq;
        scsi_once(r, buf, len, dir, timeout_ms);
        r->ua_retried = 1; r->ua_key = k; r->ua_asc = a; r->ua_ascq = q;
    }
}

static void emit_scsi_fields(const scsi_result *r)
{
    char tmp[32];
    jstr("op", r->op);
    jhex("cdb", r->cdb, (size_t)r->cdb_len);
    jint("kr", (int64_t)r->kr);
    snprintf(tmp, sizeof tmp, "0x%08x", (unsigned)r->kr); jstr("kr_hex", tmp);
    if (r->executed) {
        jint("scsi_status", (int64_t)r->status);
        jstr("scsi_status_name", status_name(r->status));
    } else { jnull("scsi_status"); jnull("scsi_status_name"); }
    jint("service_response", (int64_t)r->response);
    juint("realized_bytes", r->realized);
    jbool("sense_valid", r->sense_valid);
    if (r->sense_valid) {
        jint("sense_key", r->key);
        jstr("sense_key_name", sense_key_name(r->key));
        jint("asc", r->asc);
        jint("ascq", r->ascq);
        snprintf(tmp, sizeof tmp, "%X/%02X/%02X", r->key, r->asc, r->ascq); jstr("sense", tmp);
        jstr("sense_desc", asc_desc(r->asc, r->ascq));
        jhex("sense_raw", r->sense, sizeof r->sense);
        jbool("deferred", r->deferred);
    } else {
        jnull("sense_key"); jnull("sense_key_name"); jnull("asc"); jnull("ascq");
        jnull("sense"); jnull("sense_desc"); jnull("sense_raw");
    }
    jbool("filemark", r->fm);
    jbool("eom", r->eom);
    jbool("ili", r->ili);
    jbool("info_valid", r->info_valid);
    jint("info", r->info);
    jbool("ua_retried", r->ua_retried);
    if (r->ua_retried) {
        snprintf(tmp, sizeof tmp, "%X/%02X/%02X", r->ua_key, r->ua_asc, r->ua_ascq);
        jstr("ua_sense", tmp);
    }
    jnum("elapsed_s", r->elapsed);
}

static void emit_scsi(const char *key, const scsi_result *r) { JO(key); emit_scsi_fields(r); JC(); }

/* ------------------------------------------------------------------ */
/* Device discovery / open                                             */
/* ------------------------------------------------------------------ */
static void reg_string(io_service_t s, const char *key, char *out, size_t outlen)
{
    out[0] = 0;
    CFStringRef k = CFStringCreateWithCString(NULL, key, kCFStringEncodingUTF8);
    CFTypeRef v = IORegistryEntryCreateCFProperty(s, k, kCFAllocatorDefault, 0);
    CFRelease(k);
    if (v) {
        if (CFGetTypeID(v) == CFStringGetTypeID())
            CFStringGetCString((CFStringRef)v, out, (CFIndex)outlen, kCFStringEncodingUTF8);
        CFRelease(v);
    }
    size_t n = trimlen((const uint8_t *)out, strlen(out)); out[n] = 0;
}

static int reg_pdt(io_service_t s)
{
    int pdt = -1;
    CFTypeRef v = IORegistryEntryCreateCFProperty(s, CFSTR("Peripheral Device Type"), kCFAllocatorDefault, 0);
    if (v) {
        if (CFGetTypeID(v) == CFNumberGetTypeID()) CFNumberGetValue((CFNumberRef)v, kCFNumberIntType, &pdt);
        CFRelease(v);
    }
    return pdt;
}

static io_service_t find_tape(const char *cls, int index)
{
    io_iterator_t it = IO_OBJECT_NULL;
    if (IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching(cls), &it) != KERN_SUCCESS)
        return IO_OBJECT_NULL;
    io_service_t s, found = IO_OBJECT_NULL;
    int n = 0;
    while ((s = IOIteratorNext(it)) != IO_OBJECT_NULL) {
        if (!found && reg_pdt(s) == 1 && n++ == index) { found = s; continue; }
        IOObjectRelease(s);
    }
    IOObjectRelease(it);
    return found;
}

static const char *g_open_err = NULL;
static IOReturn g_open_kr = kIOReturnSuccess;

static int open_device(int index)
{
    const char *sim = getenv("LTO_SIM_TAPE");
    if (sim && *sim) {
        g_sim = 1;
        snprintf(g_vendor, sizeof g_vendor, "HP");
        snprintf(g_product, sizeof g_product, "Ultrium 5-SCSI");
        snprintf(g_revision, sizeof g_revision, "Z64D");
        if (sim_open(sim) < 0) {
            g_open_kr = kIOReturnBusy; g_open_err = "ObtainExclusiveAccess: device busy";
            return 0;
        }
        return 1;
    }
    g_service = find_tape("IOSCSIMultipathedLogicalUnit", index);
    if (!g_service) g_service = find_tape("IOSCSIPeripheralDeviceNub", index);
    if (!g_service) {
        g_open_err = "no SCSI device with Peripheral Device Type 1 found";
        g_open_kr = kIOReturnNotFound;
        return 0;
    }

    reg_string(g_service, "Vendor Identification", g_vendor, sizeof g_vendor);
    reg_string(g_service, "Product Identification", g_product, sizeof g_product);
    reg_string(g_service, "Product Revision Level", g_revision, sizeof g_revision);
    IORegistryEntryGetRegistryEntryID(g_service, &g_regid);

    SInt32 score = 0;
    g_open_kr = IOCreatePlugInInterfaceForService(g_service, kIOSCSITaskDeviceUserClientTypeID,
                                                  kIOCFPlugInInterfaceID, &g_plugin, &score);
    if (g_open_kr != kIOReturnSuccess || !g_plugin) {
        g_open_err = "IOCreatePlugInInterfaceForService failed";
        return 0;
    }

    HRESULT hr = (*g_plugin)->QueryInterface(g_plugin, CFUUIDGetUUIDBytes(kIOSCSITaskDeviceInterfaceID),
                                             (LPVOID *)&g_dev);
    if (hr != S_OK || !g_dev) {
        g_dev = NULL;
        g_open_kr = (IOReturn)hr;
        g_open_err = "QueryInterface(SCSITaskDeviceInterface) failed";
        return 0;
    }

    g_open_kr = (*g_dev)->AddCallbackDispatcherToRunLoop(g_dev, CFRunLoopGetCurrent());
    if (g_open_kr != kIOReturnSuccess) { g_open_err = "AddCallbackDispatcherToRunLoop failed"; return 0; }
    g_dispatcher = 1;

    g_open_kr = (*g_dev)->ObtainExclusiveAccess(g_dev);
    if (g_open_kr != kIOReturnSuccess) {
        g_open_err = (g_open_kr == kIOReturnBusy)
                   ? "ObtainExclusiveAccess: device busy"
                   : (g_open_kr == kIOReturnExclusiveAccess)
                   ? "ObtainExclusiveAccess: another client holds exclusive access"
                   : "ObtainExclusiveAccess failed";
        return 0;
    }
    g_exclusive = 1;
    return 1;
}

static void emit_header(int ok)
{
    JO(NULL);
    jbool("ok", ok);
    jstr("cmd", g_cmd);
    JO("device");
    jstr("vendor", g_vendor); jstr("product", g_product); jstr("revision", g_revision);
    juint("registry_id", g_regid);
    if (g_sim) jbool("simulated", 1);
    JC();
}

/* ------------------------------------------------------------------ */
/* Common operations                                                   */
/* ------------------------------------------------------------------ */
typedef struct {
    scsi_result r;
    int valid, bop, eop, mpu, lonu;
    uint32_t partition;
    uint64_t block, file, set;
} position_t;

static void read_position(position_t *p)
{
    memset(p, 0, sizeof *p);
    uint8_t cdb[10] = { 0x34, 0x06 };           /* long form; allocation length must be 0 */
    memset(g_buf, 0, 32);
    scsi_exec(&p->r, "READ POSITION", cdb, 10, g_buf, 32, kSCSIDataTransfer_FromTargetToInitiator, T_SHORT_MS);
    if (is_good(&p->r)) {
        const uint8_t *b = g_buf;
        p->valid = 1;
        p->bop = (b[0] >> 7) & 1; p->eop = (b[0] >> 6) & 1;
        p->mpu = (b[0] >> 3) & 1; p->lonu = (b[0] >> 2) & 1;
        p->partition = be32(b + 4);
        p->block = be64(b + 8);
        p->file  = be64(b + 16);
        p->set   = be64(b + 24);
    }
}

static void emit_position(const char *key, const position_t *p)
{
    JO(key);
    emit_scsi_fields(&p->r);
    jbool("position_valid", p->valid);
    if (p->valid) {
        jbool("bop", p->bop); jbool("eop", p->eop); jbool("mpu", p->mpu); jbool("lonu", p->lonu);
        juint("partition", p->partition); juint("block", p->block);
        juint("file", p->file); juint("set", p->set);
    }
    JC();
}

static void tur(scsi_result *r)
{
    uint8_t cdb[6] = { 0x00 };
    scsi_exec(r, "TEST UNIT READY", cdb, 6, NULL, 0, kSCSIDataTransfer_NoDataTransfer, T_SHORT_MS);
}

static const char *tur_state(const scsi_result *r)
{
    if (r->kr != kIOReturnSuccess || !r->executed) return "error";
    if (r->status == kSCSITaskStatus_GOOD) return "ready";
    if (r->status == kSCSITaskStatus_BUSY) return "busy";
    if (r->status != kSCSITaskStatus_CHECK_CONDITION || !r->sense_valid) return "error";
    if (r->key == 0x2 && r->asc == 0x3A) return "no_medium";
    if (r->key == 0x2 && r->asc == 0x04 && r->ascq == 0x01) return "becoming_ready";
    if (r->key == 0x2 && r->asc == 0x04 && r->ascq == 0x04) return "formatting";
    if (r->key == 0x2 && r->asc == 0x30 && r->ascq == 0x03) return "cleaning_cartridge";
    if (r->key == 0x2 && r->asc == 0x30) return "incompatible_medium";
    if (r->key == 0x6) return "unit_attention";
    if (r->key == 0x2) return "not_ready";
    return "check_condition";
}

typedef struct {
    const char *state;
    int polls, consecutive_good, timed_out, interrupted;
    double waited;
    scsi_result last;
} turwait_t;

/* Poll TUR until 2 consecutive GOODs. Terminal states return immediately. */
static void tur_wait(turwait_t *w, double timeout_s, int wait_for_medium)
{
    memset(w, 0, sizeof *w);
    double t0 = now_s();
    for (;;) {
        tur(&w->last);
        w->polls++;
        w->state = tur_state(&w->last);
        w->waited = now_s() - t0;
        if (strcmp(w->state, "ready") == 0) {
            if (++w->consecutive_good >= 2) return;
            if (nap_ms(g_sim ? 0 : 200)) { w->interrupted = 1; return; }
            continue;
        }
        w->consecutive_good = 0;
        if (!strcmp(w->state, "cleaning_cartridge") || !strcmp(w->state, "incompatible_medium") ||
            !strcmp(w->state, "error"))
            return;
        if (!strcmp(w->state, "no_medium") && !wait_for_medium) return;
        if (w->waited >= timeout_s) { w->timed_out = 1; return; }
        if (nap_ms(g_sim ? 50 : 1000)) { w->interrupted = 1; return; }
    }
}

static void emit_turwait(const char *key, const turwait_t *w)
{
    JO(key);
    jstr("state", w->state);
    jint("polls", w->polls);
    jint("consecutive_good", w->consecutive_good);
    jbool("timed_out", w->timed_out);
    jbool("interrupted", w->interrupted);
    jnum("waited_s", w->waited);
    JO("last"); emit_scsi_fields(&w->last); JC();
    JC();
}

/* ------------------------------------------------------------------ */
/* MODE SENSE(10), LOG SENSE 0x31                                     */
/* ------------------------------------------------------------------ */
typedef struct {
    scsi_result r;
    int valid;
    uint64_t remaining_mib[2], max_mib[2];    /* partition 0 (main) and 1 (alternate) */
} capacity_t;

/* LOG SENSE page 0x31 (Tape Capacity): live remaining and maximum MiB per partition. */
static void log_capacity(capacity_t *c)
{
    memset(c, 0, sizeof *c);
    uint8_t cdb[10] = { 0x4D, 0x00, 0x40 | 0x31, 0x00, 0x00, 0x00, 0x00, 0x00, 0x80, 0x00 };
    memset(g_buf, 0, 128);
    scsi_exec(&c->r, "LOG SENSE 0x31", cdb, 10, g_buf, 128, kSCSIDataTransfer_FromTargetToInitiator, T_SHORT_MS);
    if (!is_good(&c->r) || (g_buf[0] & 0x3F) != 0x31) return;
    size_t end = 4 + (size_t)be16(g_buf + 2);
    if (end > 128) end = 128;
    for (size_t p = 4; p + 4 <= end;) {
        unsigned code = be16(g_buf + p); size_t len = g_buf[p + 3];
        if (p + 4 + len > end) break;
        uint64_t v = beN(g_buf + p + 4, len > 8 ? 8 : len);
        if (code == 1) c->remaining_mib[0] = v;
        else if (code == 2) c->remaining_mib[1] = v;
        else if (code == 3) c->max_mib[0] = v;
        else if (code == 4) c->max_mib[1] = v;
        p += 4 + len;
    }
    c->valid = 1;
}

static void emit_capacity(const char *key, const capacity_t *c)
{
    if (!c->valid) { jnull(key); return; }
    JO(key);
    juint("p0_remaining_mib", c->remaining_mib[0]); juint("p0_max_mib", c->max_mib[0]);
    juint("p1_remaining_mib", c->remaining_mib[1]); juint("p1_max_mib", c->max_mib[1]);
    JC();
}

/* MODE SENSE(10). pc: 0 current, 1 changeable. dbd: leave out the block descriptor. */
static void mode_sense10(scsi_result *r, int page, int pc, int dbd, uint8_t *buf, uint16_t alloc)
{
    uint8_t cdb[10] = { 0x5A, (uint8_t)(dbd ? 0x08 : 0x00), (uint8_t)((pc << 6) | (page & 0x3F)), 0 };
    put_be16(cdb + 7, alloc);
    memset(buf, 0, alloc);
    scsi_exec(r, "MODE SENSE(10)", cdb, 10, buf, alloc, kSCSIDataTransfer_FromTargetToInitiator, T_SHORT_MS);
}

typedef struct {
    scsi_result r;
    int valid, write_protect, buffered;
    unsigned density;
    uint32_t block_length;
} modeinfo_t;

/* The mode parameter header and block descriptor: write protect, buffered mode, density, block length. */
static void mode_info(modeinfo_t *m)
{
    memset(m, 0, sizeof *m);
    uint8_t b[64];
    mode_sense10(&m->r, 0x00, 0, 0, b, sizeof b);
    if (!is_good(&m->r)) return;
    m->valid = 1;
    m->write_protect = (b[3] >> 7) & 1;
    m->buffered = (b[3] >> 4) & 7;
    if (be16(b + 6) >= 8) { m->density = b[8]; m->block_length = (uint32_t)beN(b + 13, 3); }
}

static void emit_modeinfo(const char *key, const modeinfo_t *m)
{
    if (!m->valid) { jnull(key); return; }
    JO(key);
    jbool("write_protect", m->write_protect);
    jint("buffered_mode", m->buffered);
    juint("density_code", m->density);
    juint("block_length", m->block_length);
    JC();
}

/* ------------------------------------------------------------------ */
/* Sleep assertion                                                     */
/* ------------------------------------------------------------------ */
static IOPMAssertionID g_pm_assert = kIOPMNullAssertionID;

static void hold_sleep_assertion(CFStringRef why)
{
    if (!g_sim && g_pm_assert == kIOPMNullAssertionID)
        IOPMAssertionCreateWithName(kIOPMAssertionTypePreventUserIdleSystemSleep, kIOPMAssertionLevelOn,
        why, &g_pm_assert);
}

static void release_sleep_assertion(void)
{
    if (g_pm_assert != kIOPMNullAssertionID) { IOPMAssertionRelease(g_pm_assert); g_pm_assert = kIOPMNullAssertionID; }
}

/* ------------------------------------------------------------------ */
/* MD5 (CommonCrypto) and XXH64 (seed 0)                               */
/* ------------------------------------------------------------------ */
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"   /* CC_MD5: fine for integrity checks */
typedef CC_MD5_CTX md5_ctx;
static void md5_init(md5_ctx *c) { CC_MD5_Init(c); }
static void md5_update(md5_ctx *c, const void *p, size_t n)
{
    while (n) {                     /* CC_LONG is 32 bits: feed at most 1 GiB per call */
        CC_LONG k = n > 0x40000000u ? 0x40000000u : (CC_LONG)n;
        CC_MD5_Update(c, p, k);
        p = (const uint8_t *)p + k;
        n -= k;
    }
}
static void md5_final(md5_ctx *c, char hex[33])
{
    uint8_t d[CC_MD5_DIGEST_LENGTH];
    CC_MD5_Final(d, c);
    for (int i = 0; i < CC_MD5_DIGEST_LENGTH; i++) snprintf(hex + 2 * i, 3, "%02x", d[i]);
}
#pragma clang diagnostic pop

/* XXH64 (xxHash, BSD-2-Clause algorithm by Yann Collet), streaming, seed 0. */
#define XXH_P1 11400714785074694791ULL
#define XXH_P2 14029467366897019727ULL
#define XXH_P3 1609587929392839161ULL
#define XXH_P4 9650029242287828579ULL
#define XXH_P5 2870177450012600261ULL
typedef struct { uint64_t total, v[4]; uint8_t mem[32]; uint32_t memsize; } xxh64_ctx;

static uint64_t xxh_rotl(uint64_t x, int r) { return (x << r) | (x >> (64 - r)); }
static uint64_t xxh_rd64(const uint8_t *p) { uint64_t v; memcpy(&v, p, 8); return v; }   /* little-endian hosts */
static uint32_t xxh_rd32(const uint8_t *p) { uint32_t v; memcpy(&v, p, 4); return v; }
static uint64_t xxh_round(uint64_t acc, uint64_t in)
{
    acc += in * XXH_P2;
    return xxh_rotl(acc, 31) * XXH_P1;
}
static uint64_t xxh_merge(uint64_t acc, uint64_t v) { acc ^= xxh_round(0, v); return acc * XXH_P1 + XXH_P4; }

static void xxh64_init(xxh64_ctx *s)
{
    memset(s, 0, sizeof *s);
    s->v[0] = XXH_P1 + XXH_P2; s->v[1] = XXH_P2; s->v[2] = 0; s->v[3] = 0 - XXH_P1;
}

static void xxh64_update(xxh64_ctx *s, const void *data, size_t len)
{
    const uint8_t *p = data, *end = p + len;
    s->total += len;
    if (s->memsize + len < 32) { memcpy(s->mem + s->memsize, p, len); s->memsize += (uint32_t)len; return; }
    if (s->memsize) {
        memcpy(s->mem + s->memsize, p, 32 - s->memsize);
        for (int i = 0; i < 4; i++) s->v[i] = xxh_round(s->v[i], xxh_rd64(s->mem + 8 * i));
        p += 32 - s->memsize; s->memsize = 0;
    }
    while (p + 32 <= end) {
        for (int i = 0; i < 4; i++) s->v[i] = xxh_round(s->v[i], xxh_rd64(p + 8 * i));
        p += 32;
    }
    if (p < end) { memcpy(s->mem, p, (size_t)(end - p)); s->memsize = (uint32_t)(end - p); }
}

static void xxh64_final(const xxh64_ctx *s, char hex[17])
{
    uint64_t h;
    if (s->total >= 32) {
        h = xxh_rotl(s->v[0], 1) + xxh_rotl(s->v[1], 7) + xxh_rotl(s->v[2], 12) + xxh_rotl(s->v[3], 18);
        for (int i = 0; i < 4; i++) h = xxh_merge(h, s->v[i]);
    } else h = XXH_P5;
    h += s->total;
    const uint8_t *p = s->mem, *end = p + s->memsize;
    while (p + 8 <= end) { h ^= xxh_round(0, xxh_rd64(p)); h = xxh_rotl(h, 27) * XXH_P1 + XXH_P4; p += 8; }
    if (p + 4 <= end) { h ^= (uint64_t)xxh_rd32(p) * XXH_P1; h = xxh_rotl(h, 23) * XXH_P2 + XXH_P3; p += 4; }
    while (p < end) { h ^= (*p) * XXH_P5; h = xxh_rotl(h, 11) * XXH_P1; p++; }
    h ^= h >> 33; h *= XXH_P2; h ^= h >> 29; h *= XXH_P3; h ^= h >> 32;
    snprintf(hex, 17, "%016" PRIx64, h);
}

/* Both digests over the same bytes. */
typedef struct { md5_ctx m; xxh64_ctx x; } hash2_t;
static void hash2_init(hash2_t *h) { md5_init(&h->m); xxh64_init(&h->x); }
static void hash2_update(hash2_t *h, const void *p, size_t n) { md5_update(&h->m, p, n); xxh64_update(&h->x, p, n); }
static void hash2_zeros(hash2_t *h, uint64_t n)
{
    static const uint8_t z[65536];
    while (n) { size_t k = n > sizeof z ? sizeof z : (size_t)n; hash2_update(h, z, k); n -= k; }
}
static void hash2_final(hash2_t *h, char md5[33], char xxh[17]) { md5_final(&h->m, md5); xxh64_final(&h->x, xxh); }
