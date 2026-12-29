#include "g_local.h"
#include "shared/files.h"

#include <assert.h>
#include <errno.h>
#include <sys/stat.h>
#include <unistd.h>

game_import_t gi;
const filesystem_api_v1_t *gi_fs;
static cvar_t debug = { .value = 1 };
static cvar_t game_dir = { .string = "nonempty-fs-gamedir" };
static cvar_t legacy_game = { .string = "" };
static cvar_t home_dir = { .string = "" };
static cvar_t filter_ban = { .value = 1 };
static cvar_t *cv_mutate_debug = &debug;
cvar_t *filterban = &filter_ban;
static int opens, writes, flushes, closes;
static bool bad_open, short_write, bad_flush, bad_close;
static bool bad_replace;
static FILE *ip_stream;
static char ip_temp[MAX_OSPATH];
static char log_text[4096];

void Com_Error(error_type_t type, const char *fmt, ...) { abort(); }

static void capture(const char *fmt, va_list ap)
{
    size_t len = strlen(log_text);
    Q_vsnprintf(log_text + len, sizeof(log_text) - len, fmt, ap);
}

static void debug_print(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    capture(fmt, ap);
    va_end(ap);
}

static void client_print(edict_t *ent, int priority, const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    capture(fmt, ap);
    va_end(ap);
}

static cvar_t *get_cvar(const char *name, const char *value, int flags)
{
    if (!strcmp(name, "game"))
        return &legacy_game;
    if (!strcmp(name, "homedir"))
        return &home_dir;
    assert(!strcmp(name, "fs_gamedir"));
    return &game_dir;
}

static int64_t open_file(const char *path, qhandle_t *file, unsigned mode)
{
    opens++;
    if (!strncmp(path, "listip.cfg.", 11)) {
        assert(mode == (FS_MODE_WRITE | FS_FLAG_EXCL));
        assert(!strchr(path, '/') && !strcmp(path + strlen(path) - 4, ".tmp"));
        assert(Q_snprintf(ip_temp, sizeof(ip_temp), "%s/%s", game_dir.string, path) < sizeof(ip_temp));
        if (!bad_open) {
            ip_stream = fopen(ip_temp, "wbx");
            assert(ip_stream);
        }
    } else {
        assert(!strcmp(path, "q2pro-x/sp_mutator_debug.log") && mode == (FS_MODE_WRITE | FS_FLAG_TEXT));
    }
    *file = bad_open ? 0 : 1;
    return bad_open ? -EACCES : 0;
}

static int write_file(const void *data, size_t len, qhandle_t file)
{
    assert(file == 1 && len && ((const char *)data)[len - 1] == '\n');
    writes++;
    if (ip_stream)
        return fwrite(data, 1, len - short_write, ip_stream);
    return len - short_write;
}

static int flush_file(qhandle_t file)
{
    assert(file == 1);
    flushes++;
    return bad_flush ? -ENOSPC : 0;
}

static int close_file(qhandle_t file)
{
    assert(file == 1);
    closes++;
    if (ip_stream) {
        assert(fclose(ip_stream) == 0);
        ip_stream = NULL;
    }
    return bad_close ? -EIO : 0;
}

static const char *error_string(int error) { return strerror(-error); }

static const filesystem_api_v1_t fs = {
    .OpenFile = open_file, .WriteFile = write_file, .FlushFile = flush_file,
    .CloseFile = close_file, .ErrorString = error_string,
};

static int replace_file(const char *from, const char *to)
{
    if (!bad_replace)
        return rename(from, to);
    errno = EACCES;
    return -1;
}

#define rename replace_file
#include "game_writers.inc"
#undef rename

static void check_bytes(const char *path, const char *expected)
{
    char content[256] = { 0 };
    FILE *file = fopen(path, "rb");
    assert(file);
    assert(fread(content, 1, sizeof(content), file) == strlen(expected));
    assert(!strcmp(content, expected));
    assert(fclose(file) == 0);
}

static void check_file(const char *path, const char *expected)
{
    check_bytes(path, expected);
    assert(unlink(path) == 0);
}

static const char old_list[] = "set filterban 1\nsv addip 1.2.3.4\n";
static const char list_path[] = "nonempty-fs-gamedir/listip.cfg";

static void check_ip_refusal(const char *message)
{
    log_text[0] = '\0';
    SVCmd_WriteIP_f();
    assert(strstr(log_text, message) && strstr(log_text, list_path));
    assert(!ip_stream && access(ip_temp, F_OK) < 0 && errno == ENOENT);
    check_bytes(list_path, old_list);
}

int main(void)
{
    gi.cvar = get_cvar;
    gi.dprintf = debug_print;
    gi.cprintf = client_print;
    assert(gi.cvar("fs_gamedir", "", 0)->string[0]);
    ipfilters[0].compare = MakeRawLong(1, 2, 3, 4);
    numipfilters = 1;
    SVCmd_WriteIP_f();
    check_file(list_path, old_list);
    game_dir.string = "";
    SVCmd_WriteIP_f();
    check_file("baseq2/listip.cfg", old_list);
    legacy_game.string = "legacy-mod";
    SVCmd_WriteIP_f();
    check_file("legacy-mod/listip.cfg", old_list);
    home_dir.string = "nonempty-fs-gamedir";
    assert(mkdir("nonempty-fs-gamedir/legacy-mod", 0700) == 0);
    SVCmd_WriteIP_f();
    check_file("nonempty-fs-gamedir/legacy-mod/listip.cfg", old_list);
    assert(rmdir("nonempty-fs-gamedir/legacy-mod") == 0);
    game_dir.string = "nonempty-fs-gamedir";
    numipfilters = 0;

    diag_log_open("base1");
    mut_dlog("console survives\n");
    check_file("baseq2/q2pro-x/sp_mutator_debug.log",
               "==== q2px_sp_mutator OnMapLoad map=base1 ====\nconsole survives\n");
    Q2PX_SpMutator_Shutdown();
    assert(strstr(log_text, "console survives"));
    assert(!s_diag_stdio);
    assert(!opens && !writes && !flushes && !closes);
    assert(access("nonempty-fs-gamedir/listip.cfg", F_OK) < 0);
    assert(access("nonempty-fs-gamedir/q2pro-x/sp_mutator_debug.log", F_OK) < 0);

    // Directories at the log paths make fopen fail regardless of permissions.
    assert(mkdir("baseq2/q2pro-x/sp_mutator_debug.log", 0700) == 0);
    assert(mkdir("q2pro-x/sp_mutator_debug.log", 0700) == 0);
    assert(mkdir("sp_mutator_debug.log", 0700) == 0);
    log_text[0] = '\0';
    diag_log_open("base1");
    assert(!strcmp(log_text, "[q2px_sp_mutator] diag log FAILED to open; tried:\n"
                            "    baseq2/q2pro-x/sp_mutator_debug.log\n"
                            "    q2pro-x/sp_mutator_debug.log\n"
                            "    sp_mutator_debug.log\n"));
    assert(!s_diag_stdio && !opens);
    assert(rmdir("sp_mutator_debug.log") == 0);
    assert(rmdir("q2pro-x/sp_mutator_debug.log") == 0);
    assert(rmdir("baseq2/q2pro-x/sp_mutator_debug.log") == 0);

    numipfilters = 1;
    SVCmd_WriteIP_f();
    numipfilters = 0;
    gi_fs = &fs;
    bad_open = true;
    check_ip_refusal("Couldn't open listip.cfg:");
    diag_log_open("base1");
    assert(opens == 2 && !writes && !flushes && !closes);
    bad_open = false;

    short_write = true;
    check_ip_refusal("Couldn't write listip.cfg: short write");
    diag_log_open("base1");
    assert(opens == 4 && writes == 2 && !flushes && closes == 2 && !s_diag_log);
    assert(strstr(log_text, "Couldn't write listip.cfg: short write"));
    assert(strstr(log_text, "couldn't write q2pro-x/sp_mutator_debug.log: short write"));
    short_write = false;

    bad_flush = true;
    diag_log_open("base1");
    assert(opens == 5 && writes == 3 && flushes == 1 && closes == 3 && !s_diag_log);
    assert(strstr(log_text, "couldn't flush q2pro-x/sp_mutator_debug.log:"));
    bad_flush = false;

    bad_close = true;
    check_ip_refusal("Couldn't close listip.cfg:");
    diag_log_open("base1");
    Q2PX_SpMutator_Shutdown();
    assert(opens == 7 && writes == 5 && flushes == 2 && closes == 5 && !s_diag_log);
    assert(strstr(log_text, "Couldn't close listip.cfg:"));
    assert(strstr(log_text, "couldn't close q2pro-x/sp_mutator_debug.log:"));
    bad_close = false;
    bad_replace = true;
    check_ip_refusal("Couldn't replace");
    bad_replace = false;
    SVCmd_WriteIP_f();
    check_file(list_path, "set filterban 1\n");
    puts("PASS missing FILESYSTEM_API_V1, open refusal, short write, flush, close, atomic replacement and old bytes");
    return 0;
}
