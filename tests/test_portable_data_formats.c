#include "client.h"
#include "game_stats_layout.h"
#include "common/intreadwrite.h"
#include "shared/game.h"

#include <assert.h>
#include <setjmp.h>
#include <zlib.h>

client_static_t cls;
cvar_t *developer;
sizebuf_t msg_read, msg_write;
byte msg_read_buffer[MAX_MSGLEN];
static int failures;
static bool llp64;
static bool ff_teamflags_known;
static bool server_coop;
static int ff_teamflags;
static cvar_t geometry;
cvar_t *vid_geometry = &geometry;
static char saved_value[64];

static void check(bool passed, const char *description)
{
    printf("%s %s\n", passed ? "PASS" : "FAIL", description);
    failures += !passed;
}

void Com_LPrintf(print_type_t type, const char *fmt, ...) {}
void Com_Error(error_type_t type, const char *fmt, ...) { abort(); }
const char *Q_ErrorString(int error) { return "unexpected FS error"; }
char *Com_MakePrintable(const char *text) { return va("%s", text); }

void Cvar_SetByVar(cvar_t *var, const char *value, from_t source)
{
    Q_strlcpy(saved_value, value, sizeof(saved_value));
}

static jmp_buf md5_error;
static void MD5_ParseError(const char *text) { longjmp(md5_error, 1); }

static long model_strtol(const char *text, char **end, int base)
{
    long value = strtol(text, end, base);
    if (llp64 && (value < INT32_MIN || value > INT32_MAX)) {
        errno = ERANGE;
        return value < 0 ? INT32_MIN : INT32_MAX;
    }
    return value;
}

static unsigned long model_strtoul(const char *text, char **end, int base)
{
    if (!llp64)
        return strtoul(text, end, base);

    while (Q_isspace(*text))
        text++;
    bool negative = *text == '-';
    const char *digits = text + negative;
    unsigned long value = strtoul(digits, end, base);
    if (*end == digits) {
        *end = (char *)text;
        return 0;
    }
    if (value > UINT32_MAX) {
        errno = ERANGE;
        return UINT32_MAX;
    }
    return negative ? -(uint32_t)value : (uint32_t)value;
}

#define ROUTE_CAP 10
static struct {
    int count, slot, split[ROUTE_CAP], best[ROUTE_CAP];
    unsigned fingerprint;
} run;
static cvar_t record;
static cvar_t *records[] = { &record };
static unsigned course;
static unsigned course_id(void) { return course; }

#define strtol model_strtol
#define strtoul model_strtoul
#include "game_stats_layout.c"
#include "geometry.inc"
#include "md5.inc"
#include "dmflags.inc"
#include "protocol.inc"
#include "hud.inc"
#include "route.inc"
#include "entities.inc"
#undef strtol
#undef strtoul

static size_t read_offset, file_size;
static byte file_data[32];

int FS_Read(void *buf, size_t len, qhandle_t file)
{
    len = min(len, file_size - read_offset);
    memcpy(buf, file_data + read_offset, len);
    read_offset += len;
    return len;
}

int FS_Write(const void *buf, size_t len, qhandle_t file)
{
    assert(file_size + len <= sizeof(file_data));
    memcpy(file_data + file_size, buf, len);
    file_size += len;
    return len;
}

int FS_CloseFile(qhandle_t file) { return 0; }
static size_t format_demo_size(char *buffer, size_t size) { buffer[0] = 0; return 0; }
void CL_UpdateRecordingSetting(void) {}
#include "demo.inc"
#include "message.inc"

static q_noreturn void save_error(const char *fmt, ...) { abort(); }
static game_import_t gi = { .error = save_error };
#include "save.inc"

static void layout(void)
{
    gsl_state_t result;
    check(!GSL_Parse("1 g:-4294967295", &result), "layout rejects negative tab mask");
    const unsigned masks[] = {0, 1, (1u << DLI_MODE_COUNT) - 1};
    char text[1024], serialized[1024];
    for (size_t i = 0; i < q_countof(masks); i++) {
        Q_snprintf(text, sizeof(text), "1 g:%u", masks[i]);
        bool ok = GSL_Parse(text, &result);
        for (int bit = 0; bit < DLI_MODE_COUNT; bit++)
            ok &= result.collapsed[bit] == !!(masks[i] & (1u << bit));
        GSL_Serialize(&result, serialized, sizeof(serialized));
        ok &= GSL_Parse(serialized, &result);
        for (int bit = 0; bit < DLI_MODE_COUNT; bit++)
            ok &= result.collapsed[bit] == !!(masks[i] & (1u << bit));
        check(ok, text);
    }

    const struct { int64_t input; int expected; } cases[] = {
        { -1, -1 }, { 0, 0 }, { GSL_MAX_COLS - 1, GSL_MAX_COLS - 1 },
        { GSL_MAX_COLS, -1 }, { INT64_C(4294967296), -1 },
    };
    for (size_t i = 0; i < q_countof(cases); i++) {
        Q_snprintf(text, sizeof(text), "1 t:1:1:0.500:%" PRId64 ":1", cases[i].input);
        bool ok = GSL_Parse(text, &result);
        GSL_Serialize(&result, serialized, sizeof(serialized));
        ok &= GSL_Parse(serialized, &result);
        char label[256];
        Q_snprintf(label, sizeof(label), "%s expected sort_col=%d (got %d)",
                   text, cases[i].expected, result.sort_col[1]);
        check(ok && result.sort_col[1] == cases[i].expected &&
              result.detail_open[1] && result.sort_desc[1] && result.detail_frac[1] == 0.5f,
              label);
    }
}

static void geometry_cases(void)
{
    vrect_t rect;
    geometry.string = "800x600-17+22";
    bool ok = VID_GetGeometry(&rect);
    VID_SetGeometry(&rect);
    check(ok && !strcmp(saved_value, geometry.string), "geometry normal coordinates round trip");
    geometry.string = "800x600+2147483647-2147483648";
    ok = VID_GetGeometry(&rect);
    VID_SetGeometry(&rect);
    check(ok && !strcmp(saved_value, geometry.string), "geometry exact int bounds round trip");
    geometry.string = "800x600+2147483648-2147483649";
    ok = VID_GetGeometry(&rect);
    VID_SetGeometry(&rect);
    printf("geometry overflow accepted=%d serialized=%s\n", ok, saved_value);
    check(!ok, "geometry refuses overflowing x and y");
    geometry.string = "800x600+0-2147483649";
    check(!VID_GetGeometry(&rect), "geometry refuses overflowing y alone");
    geometry.string = "-4294966496x600";
    check(!VID_GetGeometry(&rect), "geometry refuses negative width");
    geometry.string = "800x -4294966696";
    check(!VID_GetGeometry(&rect), "geometry refuses negative height after whitespace");
}

static void display_text_fields(void)
{
    char name[32];
    int hp, armor, power;
    check(oth_parse_id_view_line("player 100/50/-1", name, sizeof(name), &hp, &armor, &power) &&
          !strcmp(name, "player") && hp == 100 && armor == 50 && power == -1, "HUD reads ordinary fields");
    check(!oth_parse_id_view_line("player 4294967396/50/0", name, sizeof(name), &hp, &armor, &power),
          "HUD rejects oversized HP");
    check(!oth_parse_id_view_line("player 100/-4294967246/0", name, sizeof(name), &hp, &armor, &power),
          "HUD rejects oversized negative armor");
    char entities[] = "&#65; &#4294967361; &#x100000041;";
    decode_entities(entities);
    check(!strcmp(entities, "A &#4294967361; &#x100000041;"), "numeric entity checks width before UTF-8 encoding");
}

static void route_records(void)
{
    run.count = 3;
    run.fingerprint = course = 0x00abcdef;
    run.split[1] = 123;
    run.split[2] = 3600000;
    save_best();
    check(!strcmp(saved_value, "00abcdef:123:3600000"), "route preserves eight hex digits and splits");
    record.string = saved_value;
    memset(run.best, 0, sizeof(run.best));
    load_best();
    check(run.best[1] == 123 && run.best[2] == 3600000, "route loads saved record");

    const struct { unsigned id; char *text; } invalid[] = {
        { 0x00abcdef, "100abcdef:1:2" }, { 0x00abcdef, "000abcdef:1:2" },
        { 0x00abcdef, "abcdef:1:2" }, { 0x00abcdef, "0xabcdef:1:2" },
        { 0x00abcdef, "+0abcdef:1:2" }, { 0x00abcdef, " 0abcdef:1:2" },
        { 0x00abcdef, "00abcdee:1:2" }, { UINT32_MAX, "-0000001:1:2" },
        { UINT32_MAX, "fffffffffffffffff:1:2" }, { 0, "100000000:1:2" },
        { 0, "00000000:0:1" }, { 0, "00000000:1:1" }, { 0, "00000000:2:1" },
        { 0, "00000000:1:3600001" }, { 0, "00000000:1:99999999999999999999" },
        { 0, "00000000:1" }, { 0, "00000000:1:" }, { 0, "00000000:1:2:3" },
        { 0, "00000000:1:2x" }, { 0, "00000000:+1:2" }, { 0, "00000000:1: 2" }
    };
    for (size_t i = 0; i < q_countof(invalid); i++) {
        course = invalid[i].id;
        record.string = invalid[i].text;
        load_best();
        check(!run.best[1] && !run.best[2], record.string);
    }
    course = 0;
    record.string = "00000000:1:2";
    load_best();
    check(run.best[1] == 1 && run.best[2] == 2, "route accepts eight zeros");
    course = UINT32_MAX;
    errno = ERANGE;
    record.string = "FFFFFFFF:1:2";
    load_best();
    check(run.best[1] == 1 && run.best[2] == 2, "route accepts UINT32_MAX after overflow");
}

static void protocol_fields(void)
{
    check(CL_ProtocolMask("35,36") == 3, "protocol list keeps the two supported IDs");
    check(CL_ProtocolMask("4294967331,36") == 2, "protocol list ignores oversized IDs");
}

static bool md5_uint(const char *input, uint32_t *value)
{
    errno = ERANGE;
    if (setjmp(md5_error))
        return false;
    *value = MD5_ParseUint(&input, 0, UINT32_MAX);
    return true;
}

static bool md5_int(const char *input, int32_t *value)
{
    errno = ERANGE;
    if (setjmp(md5_error))
        return false;
    *value = MD5_ParseInt(&input, INT32_MIN, INT32_MAX);
    return true;
}

static void dmflags(const char *info, int expected)
{
    char label[128];
    errno = ERANGE;
    FragFeed_OnServerStatus(&cls.serverAddress, info);
    Q_snprintf(label, sizeof(label), "%s expected %d (got %d)", info, expected, ff_teamflags);
    check(ff_teamflags_known && ff_teamflags == expected, label);
}

static void text_fields(void)
{
    uint32_t unsigned_value;
    int32_t signed_value;
    check(!md5_uint("4294967296", &unsigned_value), "MD5 flags refuses UINT32_MAX+1");
    check(!md5_uint("-4294967295", &unsigned_value), "MD5 flags refuses negative input");
    check(!md5_uint("9999999999999999999999999", &unsigned_value), "MD5 flags refuses huge overflow");
    check(md5_uint("4294967295", &unsigned_value) && unsigned_value == UINT32_MAX,
          "MD5 flags accepts exact UINT32_MAX after error");
    check(!md5_int("2147483648", &signed_value), "MD5 signed field refuses INT32_MAX+1");
    check(!md5_int("-2147483649", &signed_value), "MD5 signed field refuses INT32_MIN-1");
    check(md5_int("-2147483648", &signed_value) && signed_value == INT32_MIN,
          "MD5 signed field accepts exact INT32_MIN after error");

    cls.state = ca_connected;
    cls.serverAddress.type = NA_LOOPBACK;
    ff_teamflags_known = false;
    dmflags("\\dmflags\\7", 7);
    dmflags("\\dmflags\\2147483648", 7);
    dmflags("\\dmflags\\9999999999999999999999999", 7);
    dmflags("\\dmflags\\-1", 7);
    dmflags("\\dmflags\\2147483647", INT32_MAX);
}

static void byte_fields(const char *save_path)
{
    static const byte demo[] = { 3, 0, 0, 0, 0x11, 0x12, 0x13, 0xff, 0xff, 0xff, 0xff };
    static const byte invalid[] = { 0, 0, 0, 0x80 };
    static const byte field[] = { 0x78, 0x56, 0x34, 0x92 };
    const int32_t signed_field = -1842063752;  // 0x92345678

    byte payload[] = { 0x11, 0x12, 0x13 };
    sizebuf_t packet;
    SZ_InitRead(&packet, payload, sizeof(payload));
    cls.demo.recording = 1;
    bool ok = CL_WriteDemoMessage(&packet);
    CL_Stop_f();
    check(ok && file_size == sizeof(demo) && !memcmp(file_data, demo, sizeof(demo)),
          "demo writer: 4-byte little-endian length and ff ff ff ff terminator");

    memcpy(file_data, demo, sizeof(demo));
    file_size = sizeof(demo);
    check(read_next_message(1) == 1 && msg_read.cursize == sizeof(payload) &&
          !memcmp(msg_read.data, payload, sizeof(payload)), "demo reader: positive length");
    check(read_next_message(1) == 0, "demo reader: ff ff ff ff is EOF");
    memcpy(file_data, invalid, sizeof(invalid));
    file_size = sizeof(invalid);
    read_offset = 0;
    check(read_next_message(1) == Q_ERR_INVALID_FORMAT, "demo reader: 00 00 00 80 is invalid");

    SZ_InitWrite(&msg_write, file_data, sizeof(file_data));
    MSG_WriteLong(signed_field);
    check(msg_write.cursize == sizeof(field) && !memcmp(file_data, field, sizeof(field)),
          "network field: exactly four little-endian bytes");
    SZ_InitRead(&msg_read, field, sizeof(field));
    check(MSG_ReadLong_From(&msg_read) == signed_field && msg_read.readcount == sizeof(field),
          "network field: reads the high bit and consumes four bytes");

    gzFile save = gzopen(save_path, "wb");
    assert(save);
    write_int(save, signed_field);
    assert(gzclose(save) == Z_OK);
    save = gzopen(save_path, "rb");
    assert(save);
    check(gzread(save, file_data, sizeof(file_data)) == sizeof(field) &&
          !memcmp(file_data, field, sizeof(field)), "save field: exactly four little-endian bytes");
    assert(gzclose(save) == Z_OK);
    save = gzopen(save_path, "wb");
    assert(save && gzwrite(save, field, sizeof(field)) == sizeof(field));
    assert(gzclose(save) == Z_OK);
    save = gzopen(save_path, "rb");
    assert(save);
    check(read_int(save) == signed_field && gztell(save) == sizeof(field),
          "save field: reads the high bit and consumes four bytes");
    assert(gzclose(save) == Z_OK);
}

int main(int argc, char **argv)
{
    assert(argc == 2 && sizeof(long) == 8);
    for (int model = 0; model < 2; model++) {
        llp64 = model;
        puts(llp64 ? "LLP64 libc component model" : "LP64 native libc");
        layout();
        geometry_cases();
        display_text_fields();
        protocol_fields();
        route_records();
        text_fields();
    }
    byte_fields(argv[1]);
    return failures != 0;
}
