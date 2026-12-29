/*
Copyright (C) 2026 Q2PRO-X

This program is free software; you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation; either version 2 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License along
with this program; if not, write to the Free Software Foundation, Inc.,
51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.
*/

// q2prox_modscan.c -- Q2PRO-X mod discovery scanner + cache.
//
// Scans first-level mod folders in the game library roots (homedir, then libdir).
// Windows probes PE headers and can list legacy DLLs for the Win64 bridge.
// Linux probes the ELF header of the file SV_LoadGameLibrary would try per root.
// The scanner never loads libraries. Hashes are cached in mods_cache.dat.

#include "client.h"
#include "client/q2prox_modscan.h"
#include "system/system.h"
#include "common/mdfour.h"

#ifndef _WIN32
#include <fcntl.h>
#endif

#define MODSCAN_MAX_MODS    256
#define MODSCAN_CACHE_PATH  "q2pro-x/mods_cache.dat"   /* under baseq2 (FS_PATH_BASE) */
#define MODSCAN_CACHE_MAGIC "Q2PROX_MODSCAN"
#define MODSCAN_CACHE_VER   1
#ifdef __linux__
#define MODSCAN_KEY_SIZE    (MAX_OSPATH + 80)
#else
#define MODSCAN_KEY_SIZE    256
#endif
#define MODSCAN_ROW_SIZE    (MODSCAN_KEY_SIZE + 256)

/* full internal record (cache columns) */
typedef struct {
    char          folder[64];
    q2x_modkind_t kind;
    char          path_key[MODSCAN_KEY_SIZE];
#ifdef __linux__
    char          root[MAX_OSPATH];
    char          path[MAX_OSPATH];
#endif
    int64_t       size;
    int64_t       mtime;
    char          hash[33];       /* md4 hex (32) + NUL */
    char          display[96];
} modscan_entry_t;

static cvar_t          *cl_q2prox_modscan;

static modscan_entry_t  ms_mods[MODSCAN_MAX_MODS];
static int              ms_count;

/* cache snapshot loaded from disk (for the size+mtime fast path) */
static modscan_entry_t  ms_cache[MODSCAN_MAX_MODS];
static int              ms_cache_count;

/* last-scan diagnostics */
static int              ms_stat_folders, ms_stat_native, ms_stat_bridge;
static int              ms_stat_hits, ms_stat_misses, ms_stat_skipped;
static bool             ms_scanned_once;

// ------------------------------------------------------------------
// helpers
// ------------------------------------------------------------------

static const char *modscan_native_name(void)
{
    return "game" CPUSTRING LIBSUFFIX;   /* e.g. gamex86_64.dll */
}

static bool modscan_same_path(const char *a, const char *b)
{
#ifdef __linux__
    return !strcmp(a, b);
#else
    return !Q_stricmp(a, b);
#endif
}

#ifndef __linux__
static bool modscan_folder_known(const char (*names)[64], int n, const char *name)
{
    for (int i = 0; i < n; i++)
        if (modscan_same_path(names[i], name))
            return true;
    return false;
}

/* enumerate immediate subdirectories of `root` into `names` (deduped) */
static void modscan_collect_dirs(const char *root, char names[][64], int *n, int max)
{
    if (!root || !root[0])
        return;

    listfiles_t list = {
        .flags   = FS_SEARCH_DIRSONLY,
        .baselen = strlen(root) + 1,
    };
    Sys_ListFiles_r(&list, root, 0);

    for (int i = 0; i < list.count; i++) {
        char *s = list.files[i];
        if (*n < max && COM_IsPath(s) && Q_stricmp(s, "q2pro-x") &&
            !modscan_folder_known(names, *n, s)) {
            Q_strlcpy(names[*n], s, sizeof(names[0]));
            (*n)++;
        }
        Z_Free(s);
    }
    Z_Free(list.files);
}
#endif

#ifdef _WIN32
static unsigned modscan_probe_path(const char *abs)
{
    if (os_access(abs, R_OK) != 0)
        return 0;
    return Sys_GetPEMachine(abs);
}
#else
static FILE *modscan_probe_path(const char *abs, Q_STATBUF *stamp)
{
    int fd = open(abs, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0)
        return NULL;

    FILE *file = NULL;
    if (fstat(fd, stamp) == 0 && S_ISREG(stamp->st_mode) && stamp->st_nlink && Sys_IsGameELF(fd))
        file = fdopen(fd, "rb");
    if (!file)
        close(fd);
    return file;
}
#endif

/* Find the game library across the loader roots. */
static q2x_modkind_t modscan_detect(const char *folder,
                                   const char *const *roots, int nroots,
                                   const char **out_root,
                                   char abs[MAX_OSPATH], FILE **out_file,
                                   Q_STATBUF *stamp q_unused)
{
    const char *nat = modscan_native_name();
    const char *suffixes[2] = { "q2pro-x" PATH_SEP_STRING, "" };  /* q2pro-x/ first */
    *out_file = NULL;

    /* pass 1: native 64-bit (preferred) */
    for (int r = 0; r < nroots; r++) {
        for (int s = 0; s < 2; s++) {
            if (Q_concat(abs, MAX_OSPATH, roots[r], PATH_SEP_STRING, folder,
                         PATH_SEP_STRING, suffixes[s], nat) >= MAX_OSPATH)
                continue;
#ifdef _WIN32
            if (modscan_probe_path(abs) != SYS_PE_MACHINE_AMD64)
                continue;
#else
            if (os_access(abs, X_OK) != 0)
                continue;
            // SV_LoadGameLibrary tries only the first executable path in a root.
            *out_file = modscan_probe_path(abs, stamp);
            if (!*out_file)
                break;
#endif
            *out_root = roots[r];
            return Q2X_MOD_NATIVE64;
        }
    }

#ifdef _WIN32
    /* pass 2: legacy 32-bit (bridge) */
    for (int r = 0; r < nroots; r++) {
        for (int s = 0; s < 2; s++) {
            if (Q_concat(abs, MAX_OSPATH, roots[r], PATH_SEP_STRING, folder,
                         PATH_SEP_STRING, suffixes[s], "gamex86" LIBSUFFIX) >= MAX_OSPATH)
                continue;
            if (modscan_probe_path(abs) == SYS_PE_MACHINE_I386) {
                *out_root = roots[r];
                return Q2X_MOD_BRIDGE32;
            }
        }
    }
#endif

    return Q2X_MOD_NONE;
}

/* md4 of the open file -> 32-char hex. */
static bool modscan_hash_stream(FILE *fp, char out_hex[33])
{
    mdfour_t md;
    mdfour_begin(&md);
    uint8_t buf[8192];
    size_t got;
    while ((got = fread(buf, 1, sizeof(buf), fp)) > 0)
        mdfour_update(&md, buf, got);
#ifdef __linux__
    if (ferror(fp))
        return false;
#endif

    uint8_t digest[16];
    mdfour_result(&md, digest);
    for (int i = 0; i < 16; i++)
        sprintf(out_hex + i * 2, "%02x", digest[i]);
    out_hex[32] = 0;
    return true;
}

static const modscan_entry_t *modscan_cache_find(const char *folder, const char *path_key)
{
    for (int i = 0; i < ms_cache_count; i++)
        if (modscan_same_path(ms_cache[i].folder, folder) && !strcmp(ms_cache[i].path_key, path_key))
            return &ms_cache[i];
    return NULL;
}

// ------------------------------------------------------------------
// cache file (structured, tab-separated, one record per line)
//   line 0: "Q2PROX_MODSCAN<TAB>1"
//   record: folder \t kind \t path_key \t size \t mtime \t hash \t display
// Linux extends the path key with the selected root and file identity.
// values are paths/names/ints/hex/folder-derived text; any control char or TAB
// in a value is replaced with a space when written, so a record is exactly one
// line with fixed field count.
// ------------------------------------------------------------------

/* strip trailing whitespace/control (defends against legacy CRLF caches whose
 * display field accumulated trailing spaces -> stray gap in the menu label) */
static void modscan_rstrip(char *s)
{
    size_t n = strlen(s);
    while (n > 0 && (unsigned char)s[n - 1] <= ' ')
        s[--n] = 0;
}

static void modscan_sanitize(const char *in, char *out, size_t size)
{
    size_t j = 0;
    for (size_t i = 0; in[i] && j + 1 < size; i++) {
        char c = in[i];
        out[j++] = (c == '\t' || c == '\n' || c == '\r' || (unsigned char)c < 0x20) ? ' ' : c;
    }
    out[j] = 0;
}

static void modscan_cache_save(void)
{
    char buf[MODSCAN_MAX_MODS * MODSCAN_ROW_SIZE];
    size_t len = 0;

    len += Q_scnprintf(buf + len, sizeof(buf) - len, "%s\t%d\n",
                       MODSCAN_CACHE_MAGIC, MODSCAN_CACHE_VER);

    for (int i = 0; i < ms_count && len < sizeof(buf) - MODSCAN_ROW_SIZE; i++) {
        modscan_entry_t *m = &ms_mods[i];
#ifdef __linux__
        if (!m->path_key[0] || strpbrk(m->root, "\t\r\n"))
            continue;
#endif
        char disp[96];
        modscan_sanitize(m->display, disp, sizeof(disp));
        len += Q_scnprintf(buf + len, sizeof(buf) - len,
                           "%s\t%d\t%s\t%" PRId64 "\t%" PRId64 "\t%s\t%s\n",
                           m->folder, (int)m->kind, m->path_key,
                           m->size, m->mtime, m->hash[0] ? m->hash : "-", disp);
    }

    qhandle_t f;
    /* binary write (no FS_FLAG_TEXT): keep exact '\n' line endings. On Windows
     * text mode would emit '\r\n', and the trailing '\r' would survive into the
     * last (display) field on read and render as a stray glyph in the menu. */
    if (FS_OpenFile(MODSCAN_CACHE_PATH, &f, FS_MODE_WRITE | FS_PATH_BASE) < 0)
        return;
    FS_Write(buf, len, f);
    FS_CloseFile(f);
}

static void modscan_cache_load(void)
{
    ms_cache_count = 0;

    char *data = NULL;
    int len = FS_LoadFileEx(MODSCAN_CACHE_PATH, (void **)&data, FS_PATH_BASE, TAG_FILESYSTEM);
    if (len <= 0 || !data)
        return;

    char *p = data;
    char *line = p;
    bool first = true;
    for (int i = 0; i <= len; i++) {
        if (p[i] != '\n' && p[i] != 0)
            continue;
        p[i] = 0;
        if (i > 0 && p[i - 1] == '\r')   /* tolerate CRLF caches: strip trailing '\r' */
            p[i - 1] = 0;

        if (first) {
            first = false;   /* magic/version header line — accept leniently */
        } else if (line[0] && ms_cache_count < MODSCAN_MAX_MODS) {
            modscan_entry_t *m = &ms_cache[ms_cache_count];
            char fields[7][MODSCAN_KEY_SIZE];
            int nf = 0;
            const char *s = line;
            while (nf < 7) {
                const char *tab = strchr(s, '\t');
                size_t fl = tab ? (size_t)(tab - s) : strlen(s);
                if (fl >= sizeof(fields[0])) fl = sizeof(fields[0]) - 1;
                memcpy(fields[nf], s, fl);
                fields[nf][fl] = 0;
                nf++;
                if (!tab) break;
                s = tab + 1;
            }
            if (nf >= 6) {
                memset(m, 0, sizeof(*m));
                Q_strlcpy(m->folder, fields[0], sizeof(m->folder));
                m->kind = (q2x_modkind_t)atoi(fields[1]);
                Q_strlcpy(m->path_key, fields[2], sizeof(m->path_key));
                m->size  = strtoll(fields[3], NULL, 10);
                m->mtime = strtoll(fields[4], NULL, 10);
                Q_strlcpy(m->hash, fields[5], sizeof(m->hash));
                if (nf >= 7)
                    Q_strlcpy(m->display, fields[6], sizeof(m->display));
                ms_cache_count++;
            }
        }

        if (i == len)
            break;
        line = &p[i + 1];
    }

    FS_FreeFile(data);
}

// ------------------------------------------------------------------
// scan
// ------------------------------------------------------------------

static bool modscan_read_entry(modscan_entry_t *m, const char *root, const char *abs,
                               FILE *file, const Q_STATBUF *stamp q_unused)
{
#ifdef __linux__
    Q_strlcpy(m->root, root, sizeof(m->root));
    Q_strlcpy(m->path, abs, sizeof(m->path));
    m->size  = (int64_t)stamp->st_size;
    m->mtime = (int64_t)stamp->st_mtime;
    // A replacement may preserve size and mtime, even in the same root.
    Q_snprintf(m->path_key, sizeof(m->path_key), "@%ju:%ju:%jd:%ld:%ld:%s",
               (uintmax_t)stamp->st_dev, (uintmax_t)stamp->st_ino,
               (intmax_t)stamp->st_ctim.tv_sec, stamp->st_ctim.tv_nsec, stamp->st_mtim.tv_nsec, abs);
#else
    Q_STATBUF st;
    Q_strlcpy(m->path_key, abs + strlen(root) + 1, sizeof(m->path_key));
    if (os_stat(abs, &st) == 0) {
        m->size  = (int64_t)st.st_size;
        m->mtime = (int64_t)st.st_mtime;
    }
#endif

    /* fast path: unchanged size+mtime -> reuse cached hash, skip rehash */
    const modscan_entry_t *c = modscan_cache_find(m->folder, m->path_key);
    if (c && c->size == m->size && c->mtime == m->mtime && c->hash[0] && c->hash[0] != '-') {
        Q_strlcpy(m->hash, c->hash, sizeof(m->hash));
        if (c->display[0]) Q_strlcpy(m->display, c->display, sizeof(m->display));
        ms_stat_hits++;
    } else {
        ms_stat_misses++;
#ifdef __linux__
        if (!modscan_hash_stream(file, m->hash))
            return false;
#else
        file = fopen(abs, "rb");
        if (file) {
            modscan_hash_stream(file, m->hash);
            fclose(file);
        }
#endif
    }

#ifdef __linux__
    // The path can change while the opened file still has the same metadata.
    Q_STATBUF after;
    return stat(abs, &after) == 0 &&
           stamp->st_dev == after.st_dev && stamp->st_ino == after.st_ino &&
           stamp->st_size == after.st_size &&
           stamp->st_mtim.tv_sec == after.st_mtim.tv_sec && stamp->st_mtim.tv_nsec == after.st_mtim.tv_nsec &&
           stamp->st_ctim.tv_sec == after.st_ctim.tv_sec && stamp->st_ctim.tv_nsec == after.st_ctim.tv_nsec;
#else
    return true;
#endif
}

static void modscan_scan_folder(const char *folder, const char *const *roots, int nroots)
{
    if (!Q_stricmp(folder, BASEGAME))
        return;   /* baseq2 is the synthetic row 0, never a discovered mod */

    ms_stat_folders++;

    const char *root;
    char abs[MAX_OSPATH];
    FILE *file;
    Q_STATBUF stamp;
    q2x_modkind_t kind = modscan_detect(folder, roots, nroots, &root, abs, &file, &stamp);
    if (kind == Q2X_MOD_NONE) {
        ms_stat_skipped++;
        return;   /* folder without a game DLL is not a mod */
    }

    modscan_entry_t *m = &ms_mods[ms_count];
    memset(m, 0, sizeof(*m));
    Q_strlcpy(m->folder, folder, sizeof(m->folder));
    m->kind = kind;
    Q_strlcpy(m->display, folder, sizeof(m->display));

    bool valid = modscan_read_entry(m, root, abs, file, &stamp);
    if (file)
        fclose(file);
    if (!valid) {
        ms_stat_skipped++;
        return;
    }

    modscan_rstrip(m->display);   /* heal legacy padded display from old caches */
    if (!m->display[0])
        Q_strlcpy(m->display, m->folder, sizeof(m->display));

    if (kind == Q2X_MOD_NATIVE64) ms_stat_native++;
    else                          ms_stat_bridge++;
    ms_count++;
}

#ifdef __linux__
static void modscan_scan_dirs(const char *const *roots, int nroots)
{
    listfiles_t dirs[2] = { 0 };
    for (int r = 0; r < nroots; r++) {
        listfiles_t *list = &dirs[r];
        list->flags = FS_SEARCH_DIRSONLY;
        list->baselen = strlen(roots[r]) + 1;
        Sys_ListFiles_r(list, roots[r], 0);

        for (int i = 0; i < list->count && ms_count < MODSCAN_MAX_MODS; i++) {
            const char *name = list->files[i];
            if (!COM_IsPath(name) || !Q_stricmp(name, "q2pro-x") ||
                strlen(name) >= sizeof(ms_mods[0].folder))
                continue;
            if (r && dirs[0].count &&
                bsearch(&list->files[i], dirs[0].files, dirs[0].count,
                        sizeof(list->files[0]), SortStrcmp))
                continue;
            modscan_scan_folder(name, roots, nroots);
        }

        if (ms_count == MODSCAN_MAX_MODS)
            break;
        // Keep discovery order and sort only for detecting duplicates in the next root.
        if (!r && nroots > 1 && list->count > 1)
            qsort(list->files, list->count, sizeof(list->files[0]), SortStrcmp);
    }

    for (int r = 0; r < nroots; r++) {
        for (int i = 0; i < dirs[r].count; i++)
            Z_Free(dirs[r].files[i]);
        Z_Free(dirs[r].files);
    }
}
#endif

void CL_ModScan_Refresh(bool force)
{
    ms_count = 0;
    ms_stat_folders = ms_stat_native = ms_stat_bridge = 0;
    ms_stat_hits = ms_stat_misses = ms_stat_skipped = 0;
    ms_scanned_once = true;

    if (!force && cl_q2prox_modscan && !cl_q2prox_modscan->integer)
        return;   /* scanning disabled — menu shows only baseq2 (local) */

    /* Gather candidate roots in the SAME order and set the game-DLL loader uses
     * (SV_InitGameProgs / SV_TryLoadGame32Bridge_ in src/server/game.c): homedir
     * first (when set), then libdir. basedir is intentionally NOT a loader root,
     * so a mod that only lives under basedir would not be loadable and must not be
     * listed/cached with a DLL the loader can't actually use. Dedup + skip empty. */
    const char *roots[2];
    int nroots = 0;
    const char *cand[2] = {
        (sys_homedir && sys_homedir->string[0]) ? sys_homedir->string : NULL,
        sys_libdir ? sys_libdir->string : NULL,
    };
    for (int i = 0; i < 2; i++) {
        if (!cand[i] || !cand[i][0]) continue;
        bool dup = false;
        for (int j = 0; j < nroots; j++)
            if (modscan_same_path(roots[j], cand[i])) { dup = true; break; }
        if (!dup) roots[nroots++] = cand[i];
    }

#ifndef __linux__
    static char folders[MODSCAN_MAX_MODS][64];
    int nfolders = 0;
    for (int r = 0; r < nroots; r++)
        modscan_collect_dirs(roots[r], folders, &nfolders, MODSCAN_MAX_MODS);

    for (int i = 0; i < nfolders; i++)
        modscan_scan_folder(folders[i], roots, nroots);
#else
    modscan_scan_dirs(roots, nroots);
#endif

    modscan_cache_save();
    /* refresh the in-memory cache snapshot so a later in-session refresh hits */
    memcpy(ms_cache, ms_mods, sizeof(modscan_entry_t) * ms_count);
    ms_cache_count = ms_count;
}

// ------------------------------------------------------------------
// menu API (row 0 = synthetic "baseq2 (local)")
// ------------------------------------------------------------------

int CL_ModScan_Count(void)
{
    return 1 + ms_count;
}

bool CL_ModScan_Get(int index, q2x_mod_view_t *out)
{
    if (!out || index < 0 || index >= 1 + ms_count)
        return false;

    memset(out, 0, sizeof(*out));
    if (index == 0) {
        Q_strlcpy(out->folder, BASEGAME, sizeof(out->folder));
        Q_strlcpy(out->display, BASEGAME, sizeof(out->display));
        out->kind = Q2X_MOD_NATIVE64;
        out->is_base = true;
        return true;
    }

    const modscan_entry_t *m = &ms_mods[index - 1];
    Q_strlcpy(out->folder, m->folder, sizeof(out->folder));
    Q_strlcpy(out->display, m->display[0] ? m->display : m->folder, sizeof(out->display));
    out->kind = m->kind;
    out->is_base = false;
    return true;
}

// ------------------------------------------------------------------
// commands
// ------------------------------------------------------------------

static void modscan_info_f(void)
{
    Com_Printf("---- modscan ----\n");
    Com_Printf("scan enabled  : %d\n", cl_q2prox_modscan ? cl_q2prox_modscan->integer : 1);
    /* cache uses FS_PATH_BASE, so it always lives under the base game (baseq2),
     * NOT the currently active gamedir — print it that way to avoid implying it
     * is written under <mod>/q2pro-x/ while a mod is loaded. */
    Com_Printf("cache file    : %s/%s (FS_PATH_BASE)\n", BASEGAME, MODSCAN_CACHE_PATH);
    Com_Printf("scanned once  : %s\n", ms_scanned_once ? "yes" : "no");
    Com_Printf("folders seen  : %d (skipped no-dll %d)\n", ms_stat_folders, ms_stat_skipped);
    Com_Printf("mods found    : %d  (native64 %d, bridge32 %d)\n",
               ms_count, ms_stat_native, ms_stat_bridge);
    Com_Printf("cache hits/miss: %d / %d\n", ms_stat_hits, ms_stat_misses);
    for (int i = 0; i < ms_count; i++) {
        const modscan_entry_t *m = &ms_mods[i];
#ifdef __linux__
        Com_Printf("  %-20s native    root=%s path=%s md4=%s\n",
                   m->folder, m->root, m->path, m->hash);
#else
        Com_Printf("  %-20s %-9s %s\n", m->folder,
                   m->kind == Q2X_MOD_NATIVE64 ? "native64" : "bridge32", m->path_key);
#endif
    }
}

static void modscan_refresh_f(void)
{
    /* respect the cvar policy (TZ): when scanning is disabled this clears the
     * list rather than forcing a scan. */
    CL_ModScan_Refresh(false);
    if (cl_q2prox_modscan && !cl_q2prox_modscan->integer)
        Com_Printf("modscan: scanning disabled (cl_q2prox_modscan 0); list cleared\n");
    else
        Com_Printf("modscan: rescanned, %d mod(s) (native64 %d, bridge32 %d)\n",
                   ms_count, ms_stat_native, ms_stat_bridge);
}

// ------------------------------------------------------------------
// init / shutdown
// ------------------------------------------------------------------

void CL_ModScan_Init(void)
{
    cl_q2prox_modscan = Cvar_Get("cl_q2prox_modscan", "1",
                                 CVAR_ARCHIVE | CVAR_Q2PROXCFG_GLOBAL);

    Cmd_AddCommand("modscan_info", modscan_info_f);
    Cmd_AddCommand("modscan_refresh", modscan_refresh_f);

    modscan_cache_load();
    CL_ModScan_Refresh(false);
}

void CL_ModScan_Shutdown(void)
{
    Cmd_RemoveCommand("modscan_info");
    Cmd_RemoveCommand("modscan_refresh");
}
