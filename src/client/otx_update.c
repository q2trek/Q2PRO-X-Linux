/*
Copyright (C) 2026 Q2PRO-X

OpenTDM-X package updater (integration contract v1, §6).

Discovery reads the public release repository anonymously through the GitHub
REST API (conditional requests, bounded redirects, rate-limit backoff). Only a
release carrying exactly one *_windows-x86_64.otxpkg.json descriptor and the
archive it names is a candidate; recovery/backup releases, source snapshots,
Ubuntu assets and anything without a descriptor are ignored. The greatest
compatible release_seq of the chosen channel wins; a newer local generation is
never downgraded. Archives are verified (SHA-256, then every manifest file) in a
staging folder; activation happens at the next client start, journaled, with
rollback when the first local-session handshake of the new generation fails.
*/

#include "client.h"
#include "otx_host.h"
#include "otx_archive.h"
#include "otx_schedule.h"

#include <time.h>

#ifdef _WIN32
#include <windows.h>
#include <shellapi.h>
#else
#include <dirent.h>
#include <fcntl.h>
#include <ftw.h>
#include <pthread.h>
#include <sys/file.h>
#include <sys/statvfs.h>
#include <unistd.h>
typedef long LONG;
static inline long InterlockedExchange(volatile long *p, long v)
{
    return __atomic_exchange_n(p, v, __ATOMIC_SEQ_CST);
}
static inline long InterlockedCompareExchange(volatile long *p, long x, long c)
{
    __atomic_compare_exchange_n(p, &c, x, false, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
    return c;
}
#endif
#if USE_CURL
#include "client/curl_protocols.h"
#endif

#ifdef __linux__
#define OTX_RELEASES_API    "https://api.github.com/repos/q2trek/Q2PRO-X-Linux"
#else
#define OTX_RELEASES_API    "https://api.github.com/repos/Quake-Journey/OpenTDM-X-Releases"
#endif
#ifdef _WIN32
#define OTX_DESCRIPTOR_TAIL "_windows-x86_64.otxpkg.json"
#endif
#define OTX_MAX_LIST        (4 << 20)
#define OTX_MAX_DESCRIPTOR  (1 << 20)
#define OTX_MAX_ARCHIVE     ((int64_t)1 << 31)

typedef enum {
    U_IDLE, U_CHECKING, U_AVAILABLE, U_UP_TO_DATE, U_NEWER_LOCAL, U_NO_RELEASE, U_CHECK_FAILED,
    U_DOWNLOADING, U_VALIDATING, U_STAGED, U_ACTIVATING, U_READY, U_CANCELLED, U_ERROR, U_ROLLED_BACK
} ustate_t;

typedef enum { JOB_NONE, JOB_CHECK, JOB_DOWNLOAD } job_t;
enum { CHECK_MANUAL = 1, CHECK_INSTALL = 2 };

static cvar_t *cl_otx_update_mode;          // 0 manual, 1 schedule
static cvar_t *cl_otx_update_auto_download; // download/prepare automatically
static cvar_t *cl_otx_update_frequency;     // 0 daily, 1 weekdays, 2 every N days
static cvar_t *cl_otx_update_weekdays;      // bit 0 = Monday ... bit 6 = Sunday
static cvar_t *cl_otx_update_every_days;
static cvar_t *cl_otx_update_window_start;  // "HH:MM" local
static cvar_t *cl_otx_update_window_end;
static cvar_t *cl_otx_update_channel;       // 0 released, 1 released + previews
static cvar_t *cl_otx_update_source;        // session-only test override of the API base
static cvar_t *cl_otx_update_test_slow_ms;  // session-only: slows unpacking/checking for cancel tests

static struct {
    ustate_t state;
    char message[256];
    oj_node_t *saved;              // updater.json
    // candidate (main-thread copy)
    oj_node_t *candidate;          // descriptor
    char archive_url[512], tag[96];
    // schedule
    char due_key[24];
    unsigned due_at;               // Sys_Milliseconds when the jittered check is due
    unsigned check_flags;  // set for each new check, retained across lock waits
    bool restart_requested;
    bool auto_download_requested;
    // worker
#ifdef _WIN32
    intptr_t writer;
    int writer_depth;
    oj_node_t *check_saved;
    char check_source[512];
    int check_seq, slow_ms;
    bool previews;
    HANDLE thread;
    CRITICAL_SECTION lock;
#else
    pthread_t thread;
    // Frozen until join; only the worker writes the result fields.
    struct {
        char *source, *proxy, *agent;
        oj_node_t *saved;
        int release_seq, slow_ms;
        bool previews, loopback;
    } input;
    int staging_fd, stage_fd, prepared_fd;
    bool revoke_pending, revoke_marked;
    bool saved_bad;
    job_t pending_job;
    char selection[65];             // belongs to the check and its candidate, including lock waits
    char replacing_tx[96];
    char initial_source[512];
    bool initial_source_truncated;
    char pending_generation[96];
    bool pending_handshake_ok;
    char result_rejections[8192];
#endif
    job_t job;
    volatile LONG cancel;
    volatile LONG done;
    _Atomic int64_t progress, total;
    // worker results (read after done)
    ustate_t result_state;
    char result_message[256];
    char *result_etag, *result_list, *result_descriptor;
    char result_archive_url[512], result_tag[96];
    int result_retry_after;
    char staged_tx[96];
} up;

#ifndef _WIN32
static pthread_mutex_t up_result_lock = PTHREAD_MUTEX_INITIALIZER;
#endif

static const char *otx_ustr(bool ru, const char *en, const char *rus)
{
    return ru ? rus : en;
}

// ---------------------------------------------------------------- persistent state

#ifndef _WIN32
static bool up_loopback_source(const char *source)
{
    const char prefix[] = "http://127.0.0.1:";
    size_t len = sizeof(prefix) - 1;
    return !strncmp(source, prefix, len) && Q_isdigit(source[len]) &&
           source[len + strspn(source + len, "0123456789")] == '\0';
}

static bool up_previews(void)
{
    return !strcmp(cl_otx_update_channel->string, "1");
}

static const char *up_source(void)
{
    const char *source = cl_otx_update_source->string;
    return *source ? source : OTX_RELEASES_API;
}

// Only this fingerprint may outlive the session-only source URL.
static void up_selection_key(char key[65])
{
    otx_sha256_t sha;
    unsigned char digest[32];
    const char *source = up_source();
    const char *channel = cl_otx_update_channel->string;
    OTX_Sha256Init(&sha);
    OTX_Sha256Update(&sha, source, strlen(source) + 1);
    OTX_Sha256Update(&sha, channel, strlen(channel));
    OTX_Sha256Final(&sha, digest);
    OTX_Sha256Hex(digest, key);
}

static bool up_selected(const char *key)
{
    char current[65];
    up_selection_key(current);
    return !strcmp(key, current);
}

static int up_slow_ms(void)
{
    return up_loopback_source(up_source()) ?
           Q_clip(cl_otx_update_test_slow_ms->integer, 0, 1000) : 0;
}

void OTX_UpdateTestPause(void)
{
    int ms = up_slow_ms();
    if (ms)
        Sys_Sleep(ms);
}

static bool up_write_atomic(const char *path, const oj_writer_t *w, int slow_ms)
{
    char tmp[MAX_OSPATH];
    if (w->bad || Q_snprintf(tmp, sizeof(tmp), "%s.tmp", path) >= sizeof(tmp)) {
        errno = w->bad ? ENOMEM : ENAMETOOLONG;
        return false;
    }
    // The root lock also protects the temporary names after a killed writer.
    if (unlink(tmp) && errno != ENOENT)
        return false;
    int fd = open(tmp, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);
    if (fd < 0)
        return false;
    int err = 0;
    for (size_t written = 0; written < w->len;) {
        ssize_t n = write(fd, w->buf + written, w->len - written);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0) {
            err = n < 0 ? errno : EIO;
            break;
        }
        written += n;
    }
    if (close(fd) && !err)
        err = errno;
    if (!err && slow_ms)
        Sys_Sleep(slow_ms);
    if (!err && rename(tmp, path))
        err = errno;
    if (!err)
        return true;
    unlink(tmp);
    errno = err;
    return false;
}

static void up_report(const char *what, const char *why)
{
    up.state = U_ERROR;
    Q_snprintf(up.message, sizeof(up.message), "%s: %s", what, why);
    Com_Printf("OpenTDM-X: %s.\n", up.message);
}

static oj_node_t *up_load_saved(void)
{
    char path[MAX_OSPATH], err[64];
    struct stat st;
    if (!OTX_RootPath(path, sizeof(path), "updater.json")) {
        errno = ENAMETOOLONG;
        return NULL;
    }
    if (lstat(path, &st))
        return NULL;
    if (!S_ISREG(st.st_mode)) {
        errno = EINVAL;
        return NULL;
    }
    oj_node_t *doc = OJ_LoadFile(path, 4 << 20, err, sizeof(err));
    const oj_node_t *failed = OJ_Get(doc, "failed_packages");
    if (!doc || doc->type != OJ_OBJECT || (failed && failed->type != OJ_ARRAY)) {
        OJ_Free(doc);
        errno = EINVAL;
        return NULL;
    }
    return doc;
}

int OTX_LockRoot(void)
{
    char path[MAX_OSPATH];
    if (!OTX_StateWritable()) {
        errno = EROFS;
        return -1;
    }
    if (!OTX_RootPath(path, sizeof(path), ".updater.lock")) {
        errno = ENAMETOOLONG;
        return -1;
    }
    int err = FS_CreatePath(path);
    if (err < 0) {
        errno = -err;
        return -1;
    }
    int fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0)
        return -1;
    int rc;
    do {
        rc = flock(fd, LOCK_EX | LOCK_NB);
    } while (rc < 0 && errno == EINTR);
    if (rc < 0) {
        err = errno;
        close(fd);
        errno = err;
        return -1;
    }
    return fd;
}

static int up_root_lock(void)
{
    int fd = OTX_LockRoot();
    if (fd < 0)
        return -1;
    oj_node_t *saved = up_load_saved();
    if (!saved && errno != ENOENT) {
        int err = errno;
        close(fd);
        errno = err;
        return -1;
    }
    OJ_Free(up.saved);
    up.saved = saved;
    up.saved_bad = false;
    return fd;
}

typedef struct {
    unsigned start;
    bool announced;
} up_startup_wait_t;

static bool up_startup_wait(up_startup_wait_t *wait, const char *lock)
{
    unsigned elapsed = Sys_Milliseconds() - wait->start;
    if (elapsed < 30000) {
        if (!wait->announced) {
            Com_Printf("OpenTDM-X: waiting up to 30 seconds for %s before startup activation.\n", lock);
            wait->announced = true;
        }
        Sys_Sleep(min(50u, 30000 - elapsed));
        if (Sys_Milliseconds() - wait->start < 30000)
            return true;
    }
    errno = ETIMEDOUT;
    return false;
}

static int up_root_lock_startup(up_startup_wait_t *wait)
{
    for (;;) {
        int fd = up_root_lock();
        if (fd >= 0 || errno != EWOULDBLOCK || !up_startup_wait(wait, "the bot directory lock"))
            return fd;
    }
}
#else
static bool up_acquire(void)
{
    if (!up.writer_depth) {
        char path[MAX_OSPATH], why[128];
        oj_node_t *disk = NULL;
        up.writer = OTX_TryLock("updater.lock", why, sizeof(why));
        if (up.writer == -1)
            return false;
        if (!OTX_RootPath(path, sizeof(path), "updater.json") ||
            !OTX_ReadRecord(path, 4 << 20, &disk, why, sizeof(why))) {
            OTX_Unlock(up.writer);
            return false;
        }
        OJ_Free(up.saved);
        up.saved = disk;
    }
    up.writer_depth++;
    return true;
}

static void up_release(void)
{
    if (!--up.writer_depth)
        OTX_Unlock(up.writer);
}
#endif

static bool up_blocked(const oj_node_t *saved, const char *id)
{
    const oj_node_t *list = OJ_Get(saved, "failed_packages");
    for (int i = 0; i < OJ_Len(list); i++)
        if (!strcmp(OJ_Str(OJ_At(list, i), ""), id))
            return true;
    return false;
}

#ifdef _WIN32
static bool up_save(void)
#else
static bool up_save(int slow_ms)
#endif
{
#ifdef _WIN32
    char path[MAX_OSPATH], why[128];
#else
    char path[MAX_OSPATH];
#endif
    oj_writer_t w = { 0 };
    const oj_node_t *s = up.saved;
#ifdef _WIN32
    if (!up.writer_depth || !OTX_StateWritable() || !OTX_RootPath(path, sizeof(path), "updater.json"))
        return false;
#else
    if (up.saved_bad || !OTX_RootPath(path, sizeof(path), "updater.json")) {
        up_report("cannot write updater.json", up.saved_bad ? "out of memory" : "path too long");
        return false;
    }
#endif
    OJW_Open(&w, '{');
    OJW_KeyStr(&w, "format", "q2prox-otx-updater");
    OJW_KeyInt(&w, "format_version", 1);
    for (int k = 0; k < OJ_Len(s); k++) {
        const oj_node_t *m = OJ_At(s, k);
        if (!strcmp(m->key, "format") || !strcmp(m->key, "format_version"))
            continue;
        OJW_Key(&w, m->key);
        if (m->type == OJ_STRING)
            OJW_Str(&w, m->str);
        else if (m->type == OJ_NUMBER || m->type == OJ_BOOL)
            OJW_Raw(&w, m->str);
        else if (m->type == OJ_ARRAY) {
            OJW_Open(&w, '[');
            for (int i = 0; i < OJ_Len(m); i++)
                OJW_Str(&w, OJ_Str(OJ_At(m, i), ""));
            OJW_Close(&w, ']');
        } else
            OJW_Raw(&w, "null");
    }
    OJW_Close(&w, '}');
#ifdef _WIN32
    bool ok = !w.bad && OTX_WriteAtomic(path, w.buf, w.len, why, sizeof(why));
    if (!ok)
        Com_WPrintf("OpenTDM-X: cannot save updater.json\n");
    OJW_Free(&w);
    return ok;
#else
    bool ok = up_write_atomic(path, &w, slow_ms);
    int err = errno;
    OJW_Free(&w);
    if (!ok)
        up_report("cannot write updater.json", strerror(err));
    return ok;
#endif
}

static oj_node_t *up_member(const char *key)
{
    oj_node_t *n;
    char err[64];
    if (!up.saved)
        up.saved = OJ_Parse("{}", 2, err, sizeof(err));
    if (!up.saved)
        return NULL;
    n = OJ_Get(up.saved, key);
    if (!n) {
        oj_node_t **items = realloc(up.saved->items, sizeof(*items) * (up.saved->count + 1));
        if (!items)
            return NULL;
        up.saved->items = items;
        n = calloc(1, sizeof(*n));
        if (!n)
            return NULL;
        n->key = strdup(key);
        if (!n->key) {
            free(n);
            return NULL;
        }
        up.saved->items[up.saved->count++] = n;
    }
    return n;
}

// Sets a scalar member of updater.json (strings and numbers only).
static void up_set(const char *key, const char *value, bool number)
{
    oj_node_t *n = up_member(key);
    if (!n) {
#ifndef _WIN32
        up.saved_bad = true;
#endif
        return;
    }
    free(n->str);
    n->type = value ? (number ? OJ_NUMBER : OJ_STRING) : OJ_NULL;
    n->str = value ? strdup(value) : NULL;
#ifdef _WIN32
    up_save();
#else
    if (value && !n->str)
        up.saved_bad = true;
#endif
}

static const char *up_get(const char *key, const char *def)
{
    return OJ_GetStr(up.saved, key, def);
}

// ---------------------------------------------------------------- filesystem helpers

#ifdef _WIN32
static bool up_rmtree(const char *path)
{
    char pattern[MAX_OSPATH], child[MAX_OSPATH];
    WIN32_FIND_DATAA fd;
    DWORD attr = GetFileAttributesA(path);
    if (attr == INVALID_FILE_ATTRIBUTES)
        return true;
    if (!(attr & FILE_ATTRIBUTE_DIRECTORY) || (attr & FILE_ATTRIBUTE_REPARSE_POINT))
        return (attr & FILE_ATTRIBUTE_DIRECTORY) ? RemoveDirectoryA(path) : DeleteFileA(path);
    Q_snprintf(pattern, sizeof(pattern), "%s/*", path);
    HANDLE h = FindFirstFileA(pattern, &fd);
    if (h != INVALID_HANDLE_VALUE) {
        do {
            if (!strcmp(fd.cFileName, ".") || !strcmp(fd.cFileName, ".."))
                continue;
            Q_snprintf(child, sizeof(child), "%s/%s", path, fd.cFileName);
            if (fd.dwFileAttributes & FILE_ATTRIBUTE_READONLY)
                SetFileAttributesA(child, fd.dwFileAttributes & ~FILE_ATTRIBUTE_READONLY);
            up_rmtree(child);
        } while (FindNextFileA(h, &fd));
        FindClose(h);
    }
    return RemoveDirectoryA(path);
}

// A whole generation goes, or none of it. Every file below it is first
// opened with no sharing and with write access: a file another process has
// open (another client's lease on manifest.json) refuses the sharing, and a
// mapped image (the EXE of a running dedicated, a loaded game DLL) refuses
// write access. Then nothing is deleted and the generation is retired at a
// later start. While all files are held nobody can open them, so the
// deletion cannot race a starting process; a deletion mark that does not
// take is undone on every file before the handles close.
typedef struct {
    HANDLE *files;
    char **dirs;                   // children before their parents
    int num_files, num_dirs;
} up_hold_t;

static bool up_hold_tree(const char *dir, up_hold_t *hold)
{
    char pattern[MAX_OSPATH], child[MAX_OSPATH];
    WIN32_FIND_DATAA fd;
    bool ok = true;
    Q_snprintf(pattern, sizeof(pattern), "%s/*", dir);
    HANDLE f = FindFirstFileA(pattern, &fd);
    if (f == INVALID_HANDLE_VALUE)
        return false;
    do {
        if (!strcmp(fd.cFileName, ".") || !strcmp(fd.cFileName, ".."))
            continue;
        Q_snprintf(child, sizeof(child), "%s/%s", dir, fd.cFileName);
        if ((fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) && !(fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT)) {
            ok = up_hold_tree(child, hold);
        } else {
            DWORD access = DELETE | FILE_WRITE_DATA, flags = FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS;
            HANDLE h = CreateFileA(child, access, 0, NULL, OPEN_EXISTING, flags, NULL);
            if (h == INVALID_HANDLE_VALUE && (fd.dwFileAttributes & FILE_ATTRIBUTE_READONLY) &&
                SetFileAttributesA(child, fd.dwFileAttributes & ~FILE_ATTRIBUTE_READONLY))
                h = CreateFileA(child, access, 0, NULL, OPEN_EXISTING, flags, NULL);
            ok = h != INVALID_HANDLE_VALUE;
            if (ok) {
                hold->files = Z_Realloc(hold->files, sizeof(*hold->files) * (hold->num_files + 1));
                hold->files[hold->num_files++] = h;
            }
        }
    } while (ok && FindNextFileA(f, &fd));
    FindClose(f);
    if (ok) {
        hold->dirs = Z_Realloc(hold->dirs, sizeof(*hold->dirs) * (hold->num_dirs + 1));
        hold->dirs[hold->num_dirs++] = Z_CopyString(dir);
    }
    return ok;
}

static bool up_retire_generation(const char *dir)
{
    up_hold_t hold = { 0 };
    bool held;
    if (GetFileAttributesA(dir) == INVALID_FILE_ATTRIBUTES)
        return GetLastError() == ERROR_FILE_NOT_FOUND || GetLastError() == ERROR_PATH_NOT_FOUND;
    held = up_hold_tree(dir, &hold);
    int marked = 0;
    for (FILE_DISPOSITION_INFO del = { .DeleteFile = TRUE }; held && marked < hold.num_files; marked++)
        held = SetFileInformationByHandle(hold.files[marked], FileDispositionInfo, &del, sizeof(del));
    if (!held)
        for (FILE_DISPOSITION_INFO keep = { .DeleteFile = FALSE }; marked > 0; marked--)
            SetFileInformationByHandle(hold.files[marked - 1], FileDispositionInfo, &keep, sizeof(keep));
    for (int k = 0; k < hold.num_files; k++)
        CloseHandle(hold.files[k]);
    for (int k = 0; k < hold.num_dirs; k++) {
        if (held)
            RemoveDirectoryA(hold.dirs[k]);
        Z_Free(hold.dirs[k]);
    }
    Z_Free(hold.files);
    Z_Free(hold.dirs);
    if (!held)
        Com_Printf("OpenTDM-X: %s is in use; it is removed at a later start.\n", COM_SkipPath(dir));
    return held && GetFileAttributesA(dir) == INVALID_FILE_ATTRIBUTES &&
           (GetLastError() == ERROR_FILE_NOT_FOUND || GetLastError() == ERROR_PATH_NOT_FOUND);
}

static bool up_count_files(const char *dir, const char *rel, const oj_node_t *files, int *extra)
{
    char pattern[MAX_OSPATH], child[MAX_OSPATH], crel[MAX_OSPATH];
    WIN32_FIND_DATAA fd;
    Q_snprintf(pattern, sizeof(pattern), "%s/*", dir);
    HANDLE h = FindFirstFileA(pattern, &fd);
    if (h == INVALID_HANDLE_VALUE)
        return true;
    do {
        if (!strcmp(fd.cFileName, ".") || !strcmp(fd.cFileName, ".."))
            continue;
        if (fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) {
            (*extra)++;
            continue;
        }
        Q_snprintf(child, sizeof(child), "%s/%s", dir, fd.cFileName);
        Q_snprintf(crel, sizeof(crel), "%s%s%s", rel, *rel ? "/" : "", fd.cFileName);
        if (fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) {
            up_count_files(child, crel, files, extra);
        } else if (strcmp(crel, "manifest.json")) {
            bool listed = false;
            for (int k = 0; k < OJ_Len(files) && !listed; k++)
                listed = !strcmp(OJ_GetStr(OJ_At(files, k), "path", ""), crel);
            if (!listed)
                (*extra)++;
        }
    } while (FindNextFileA(h, &fd));
    FindClose(h);
    return true;
}
#else
static void up_close_preserving_errno(int fd)
{
    int err = errno;
    close(fd);
    errno = err;
}

int OTX_OpenRootDir(const char *name, mode_t mode)
{
    // The bot root itself may be a symlink to a user-chosen location.
    int root = open(otx.root, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (root < 0)
        return -1;
    int fd = OTX_OpenDir(root, name, mode);
    up_close_preserving_errno(root);
    return fd;
}

static int up_open_runtime_dir(const char *name, bool create)
{
    int runtime = OTX_OpenRootDir("runtime", create ? 0775 : 0);
    if (runtime < 0)
        return -1;
    int fd = OTX_OpenDir(runtime, name, create ? 0775 : 0);
    up_close_preserving_errno(runtime);
    return fd;
}

// Takes ownership of fd on success and on failure.
static DIR *up_dir_stream(int fd)
{
    if (fd < 0)
        return NULL;
    DIR *dir = fdopendir(fd);
    if (!dir)
        up_close_preserving_errno(fd);
    return dir;
}

static int up_rename_noreplace(int from, const char *name, int to, const char *dest)
{
#if defined(__linux__) && defined(RENAME_NOREPLACE)
    if (!renameat2(from, name, to, dest, RENAME_NOREPLACE))
        return 0;
    if (errno != ENOSYS && errno != EINVAL && errno != EOPNOTSUPP)
        return -1;
#endif
    // shortcut: the fallback protects against cooperative writers under the root lock.
    struct stat st;
    if (!fstatat(to, dest, &st, AT_SYMLINK_NOFOLLOW)) {
        errno = EEXIST;
        return -1;
    }
    return errno == ENOENT ? renameat(from, name, to, dest) : -1;
}

static bool up_same_dir(int parent, const char *name, int fd)
{
    struct stat opened, named;
    if (fstat(fd, &opened) || fstatat(parent, name, &named, AT_SYMLINK_NOFOLLOW))
        return false;
    if (opened.st_dev == named.st_dev && opened.st_ino == named.st_ino)
        return true;
    errno = ESTALE;
    return false;
}

bool OTX_RemoveTreeAt(int parent, const char *name, int fd)
{
    DIR *dir = up_dir_stream(fd);
    if (!dir)
        return false;
    int err;
    for (;;) {
        errno = 0;
        const struct dirent *entry = readdir(dir);
        if (!entry) {
            err = errno;
            break;
        }
        const char *child = entry->d_name;
        if (!strcmp(child, ".") || !strcmp(child, ".."))
            continue;
        int sub = OTX_OpenDir(fd, child, 0);
        if (sub >= 0) {
            if (OTX_RemoveTreeAt(fd, child, sub))
                continue;
        } else if (errno == ENOTDIR || errno == ELOOP) {
            if (!unlinkat(fd, child, 0))
                continue;
        }
        if (errno != ENOENT) {
            err = errno;
            break;
        }
    }
    if (!err && (!up_same_dir(parent, name, fd) || unlinkat(parent, name, AT_REMOVEDIR)))
        err = errno;
    closedir(dir);
    if (err) {
        errno = err;
        return false;
    }
    return true;
}
#endif

#if USE_CURL
static void up_test_tick(void *unused);
#endif

#ifndef _WIN32
static _Thread_local struct {
    const oj_node_t *files;
    const volatile long *cancel;
    size_t root_len;
    int extra;
} up_walk;

static int up_count_entry(const char *path, const struct stat *st, int type, struct FTW *where)
{
    if (up_walk.cancel && __atomic_load_n(up_walk.cancel, __ATOMIC_RELAXED))
        return 1;
    if (type == FTW_D)
        return 0;
    if (type == FTW_F && S_ISREG(st->st_mode)) {
        const char *rel = path + up_walk.root_len + 1;
        if (!strcmp(rel, "manifest.json"))
            return 0;
        for (int i = 0; i < OJ_Len(up_walk.files); i++)
            if (!strcmp(rel, OJ_GetStr(OJ_At(up_walk.files, i), "path", "")))
                return 0;
    }
    up_walk.extra++;
    return 0;
}
#endif

// Every listed file present with its size and SHA-256, nothing else present.
static bool up_verify_tree(const char *dir, const oj_node_t *manifest, const volatile long *cancel,
                           char *why, size_t size)
{
    const oj_node_t *files = OJ_Get(manifest, "files");
    int extra = 0;
    if (!OJ_Len(files)) {
        Q_snprintf(why, size, "manifest lists no files");
        return false;
    }
#ifndef _WIN32
    up_walk.files = files;
    up_walk.root_len = strlen(dir);
    up_walk.cancel = cancel;
    up_walk.extra = 0;
    if (nftw(dir, up_count_entry, 16, FTW_PHYS) != 0) {
        Q_snprintf(why, size, "cannot enumerate the package or verification was cancelled");
        return false;
    }
    extra = up_walk.extra;
    if (extra) {
        Q_snprintf(why, size, "%d unexpected file(s) in the package", extra);
        return false;
    }
#endif
    for (int k = 0; k < OJ_Len(files); k++) {
        const oj_node_t *f = OJ_At(files, k);
        const char *rel = OJ_GetStr(f, "path", "");
        char path[MAX_OSPATH], hex[65];
        int64_t got = -1;
        if (!*rel || strstr(rel, "..") || strchr(rel, '\\') || strchr(rel, ':') || rel[0] == '/') {
            Q_snprintf(why, size, "manifest path %s is not allowed", rel);
            return false;
        }
#ifdef _WIN32
        Q_snprintf(path, sizeof(path), "%s/%s", dir, rel);
#else
        struct stat st;
        if (Q_snprintf(path, sizeof(path), "%s/%s", dir, rel) >= sizeof(path) ||
            lstat(path, &st) || !S_ISREG(st.st_mode)) {
            Q_snprintf(why, size, "%s is not a regular package file", rel);
            return false;
        }
#endif
        bool cancelled = false;
        bool hashed = OTX_Sha256FileCancel(path, hex, &got, cancel, &cancelled);
        if (cancelled) {
            Q_snprintf(why, size, "cancelled");
            return false;
        }
#if USE_CURL
        if (cancel)
            up_test_tick(NULL);
#endif
        if (!hashed || got != (int64_t)atoll(OJ_GetStr(f, "size", "-1")) ||
            Q_stricmp(hex, OJ_GetStr(f, "sha256", ""))) {
            Q_snprintf(why, size, "%s does not match the manifest", rel);
            return false;
        }
    }
#ifdef _WIN32
    up_count_files(dir, "", files, &extra);
#endif
    if (extra) {
        Q_snprintf(why, size, "%d unexpected file(s) in the package", extra);
        return false;
    }
    return true;
}

// ---------------------------------------------------------------- descriptor rules

static bool up_known_feature(const char *f)
{
    return !strcmp(f, "menu.conditions") || !strcmp(f, "menu.group") || !strcmp(f, "menu.host_conditions") || !strcmp(f, "maps.installed");
}

static bool up_range(const oj_node_t *host, const char *key, int mine)
{
    const oj_node_t *r = OJ_Get(host, key);
    return OJ_Len(r) == 2 && atoi(OJ_Str(OJ_At(r, 0), "0")) <= mine && mine <= atoi(OJ_Str(OJ_At(r, 1), "0"));
}

static bool up_package_ok(const oj_node_t *d, bool descriptor, char *why, size_t size);
static bool up_id_ok(const char *id);

static bool up_descriptor_ok(const oj_node_t *d, char *why, size_t size)
{
    return up_package_ok(d, true, why, size);
}

// Release descriptor (with "archive") or the manifest inside the archive.
static bool up_package_ok(const oj_node_t *d, bool descriptor, char *why, size_t size)
{
    const oj_node_t *host = OJ_Get(d, "host"), *req = OJ_Get(d, "requires"), *arc = OJ_Get(d, "archive");
    const char *id = OJ_GetStr(d, "package_id", "");
    if (strcmp(OJ_GetStr(d, "format", ""), "q2prox-otx-package") || strcmp(OJ_GetStr(d, "product", ""), "OpenTDM-X") ||
#ifdef _WIN32
        strcmp(OJ_GetStr(d, "os", ""), "windows") || strcmp(OJ_GetStr(d, "arch", ""), "x86_64")) {
        Q_snprintf(why, size, "not a Windows x86_64 OpenTDM-X package");
#else
        strcmp(OJ_GetStr(d, "os", ""), OTX_PACKAGE_OS) || strcmp(OJ_GetStr(d, "arch", ""), OTX_PACKAGE_ARCH)) {
        Q_snprintf(why, size, "wrong package format or platform (expected %s %s)", OTX_PACKAGE_OS, OTX_PACKAGE_ARCH);
#endif
        return false;
    }
    if (!up_range(host, "ui", OTX_HOST_UI) || !up_range(host, "catalog", OTX_HOST_CATALOG) ||
        !up_range(host, "ipc", OTX_HOST_IPC) || !up_range(host, "package", OTX_HOST_PACKAGE)) {
        Q_snprintf(why, size, "needs a different Q2PRO-X integration version");
        return false;
    }
    for (int k = 0; k < OJ_Len(req); k++)
        if (!up_known_feature(OJ_Str(OJ_At(req, k), ""))) {
            Q_snprintf(why, size, "requires unknown feature %s", OJ_Str(OJ_At(req, k), ""));
            return false;
        }
    if (!*id || strlen(id) > 64 || OJ_GetInt(d, "release_seq", 0) <= 0 || (descriptor && !arc)) {
        Q_snprintf(why, size, "incomplete descriptor");
        return false;
    }
#ifndef _WIN32
    if (descriptor && (!*OJ_GetStr(d, "channel", "") || !*OJ_GetStr(d, "version", ""))) {
        Q_snprintf(why, size, "missing release channel or version");
        return false;
    }
#endif
    if (!up_id_ok(id)) {
        Q_snprintf(why, size, "invalid package id");
        return false;
    }
    return true;
}

// ---------------------------------------------------------------- HTTP (worker thread)

#if USE_CURL
typedef struct {
    char *buf;
    size_t len, max;
    FILE *file;
    otx_sha256_t *sha;
    int64_t written;
    char etag[160];
    long retry_after, reset_at;
} up_sink_t;

static size_t up_write(char *data, size_t size, size_t n, void *ctx)
{
    up_sink_t *s = ctx;
    size_t bytes = size * n;
    if (InterlockedCompareExchange(&up.cancel, 0, 0))
        return 0;
    if (s->file) {
        if (fwrite(data, 1, bytes, s->file) != bytes)
            return 0;
        OTX_Sha256Update(s->sha, data, bytes);
        s->written += bytes;
        if (s->max && s->written > (int64_t)s->max)
            return 0;
        up.progress = s->written;
        return bytes;
    }
    if (s->len + bytes > s->max)
        return 0;
    char *p = realloc(s->buf, s->len + bytes + 1);
    if (!p)
        return 0;
    s->buf = p;
    memcpy(s->buf + s->len, data, bytes);
    s->len += bytes;
    s->buf[s->len] = 0;
    return bytes;
}

static size_t up_header(char *data, size_t size, size_t n, void *ctx)
{
    up_sink_t *s = ctx;
    size_t bytes = size * n;
    char line[256];
    size_t len = bytes < sizeof(line) - 1 ? bytes : sizeof(line) - 1;
    memcpy(line, data, len);
    line[len] = 0;
    for (char *e = line + strlen(line) - 1; e >= line && (*e == '\r' || *e == '\n'); e--)
        *e = 0;
    if (!Q_strncasecmp(line, "ETag:", 5)) {
        const char *v = line + 5;
        while (*v == ' ')
            v++;
        Q_strlcpy(s->etag, v, sizeof(s->etag));
    } else if (!Q_strncasecmp(line, "Retry-After:", 12)) {
        s->retry_after = atol(line + 12);
    } else if (!Q_strncasecmp(line, "X-RateLimit-Reset:", 18)) {
        s->reset_at = atol(line + 18);
    }
    return bytes;
}

static int up_progress(void *ctx, curl_off_t dltotal, curl_off_t dlnow, curl_off_t ultotal, curl_off_t ulnow)
{
    (void)ctx; (void)dlnow; (void)ultotal; (void)ulnow;
    if (dltotal > 0)
        up.total = dltotal;
    return InterlockedCompareExchange(&up.cancel, 0, 0) ? 1 : 0;
}

static bool up_test_source(void)
{
#ifdef _WIN32
    return !strncmp(up.check_source, "http://127.0.0.1:", 17);
#else
    return up.input.loopback;
#endif
}

// Test fixtures only (loopback source): a pause per archive chunk or checked
// file, so a cancel or a quit can land inside those phases.
static void up_test_tick(void *unused)
{
    (void)unused;
#ifdef _WIN32
    if (up.slow_ms > 0 && up_test_source())
        Sleep((DWORD)Q_clip(up.slow_ms, 1, 1000));
#else
    if (up.input.slow_ms && !InterlockedCompareExchange(&up.cancel, 0, 0))
        Sys_Sleep(up.input.slow_ms);
#endif
}

// GET with the host's policy: HTTPS (loopback HTTP only for the session-only
// test source), at most 5 redirects, timeouts, no credentials.
static long up_http_get(const char *url, bool api, const char *etag, up_sink_t *sink, char *why, size_t size)
{
#ifndef _WIN32
    if (InterlockedCompareExchange(&up.cancel, 0, 0)) {
        Q_snprintf(why, size, "cancelled");
        return -1;
    }
    if (up_test_source()) {
        size_t len = strlen(up.input.source);
        if (strncmp(url, up.input.source, len) || url[len] != '/') {
            Q_snprintf(why, size, "test asset is outside the loopback source");
            return 0;
        }
    }
#endif
    CURL *c = curl_easy_init();
    struct curl_slist *h = NULL;
    long status = 0;
    CURLcode rc;
    if (!c) {
        Q_snprintf(why, size, "HTTP unavailable");
        return 0;
    }
    rc = CL_CurlSetHttpProtocols(c, up_test_source());
    if (rc != CURLE_OK) {
        Q_snprintf(why, size, "Cannot restrict HTTP protocols: %s", curl_easy_strerror(rc));
        fprintf(stderr, "OpenTDM-X: %s\n", why);
        curl_easy_cleanup(c);
        return 0;
    }
    curl_easy_setopt(c, CURLOPT_URL, url);
#ifdef _WIN32
    curl_easy_setopt(c, CURLOPT_FOLLOWLOCATION, 1L);
#else
    curl_easy_setopt(c, CURLOPT_FOLLOWLOCATION, up_test_source() ? 0L : 1L);
#endif
    curl_easy_setopt(c, CURLOPT_MAXREDIRS, 5L);
    curl_easy_setopt(c, CURLOPT_CONNECTTIMEOUT, 15L);
    curl_easy_setopt(c, CURLOPT_LOW_SPEED_LIMIT, 256L);
    curl_easy_setopt(c, CURLOPT_LOW_SPEED_TIME, 30L);
    curl_easy_setopt(c, CURLOPT_TIMEOUT, sink->file ? 0L : 30L);
    curl_easy_setopt(c, CURLOPT_NOSIGNAL, 1L);
#ifdef _WIN32
    curl_easy_setopt(c, CURLOPT_USERAGENT, va("Q2PRO-X/%s (OpenTDM-X updater)", com_version->string));
#else
    curl_easy_setopt(c, CURLOPT_USERAGENT, up.input.agent);
#endif
    curl_easy_setopt(c, CURLOPT_WRITEFUNCTION, up_write);
    curl_easy_setopt(c, CURLOPT_WRITEDATA, sink);
    curl_easy_setopt(c, CURLOPT_HEADERFUNCTION, up_header);
    curl_easy_setopt(c, CURLOPT_HEADERDATA, sink);
    curl_easy_setopt(c, CURLOPT_NOPROGRESS, 0L);
    curl_easy_setopt(c, CURLOPT_XFERINFOFUNCTION, up_progress);
#ifdef _WIN32
    const char *proxy = Cvar_VariableString("cl_http_proxy");
    curl_easy_setopt(c, CURLOPT_PROXY, *proxy ? proxy : NULL);
#else
    curl_easy_setopt(c, CURLOPT_PROXY, up_test_source() ? "" : *up.input.proxy ? up.input.proxy : NULL);
#endif
    if (api) {
        h = curl_slist_append(h, "Accept: application/vnd.github+json");
        h = curl_slist_append(h, "X-GitHub-Api-Version: 2022-11-28");
#ifdef _WIN32
        if (etag && *etag)
            h = curl_slist_append(h, va("If-None-Match: %s", etag));
#else
        if (etag && *etag) {
            char conditional[192];
            Q_snprintf(conditional, sizeof(conditional), "If-None-Match: %s", etag);
            h = curl_slist_append(h, conditional);
        }
#endif
    } else {
        h = curl_slist_append(h, "Accept: application/octet-stream");
    }
    curl_easy_setopt(c, CURLOPT_HTTPHEADER, h);
    rc = curl_easy_perform(c);
    curl_easy_getinfo(c, CURLINFO_RESPONSE_CODE, &status);
    curl_slist_free_all(h);
    curl_easy_cleanup(c);
    if (InterlockedCompareExchange(&up.cancel, 0, 0)) {
        Q_snprintf(why, size, "cancelled");
        return -1;
    }
    if (rc != CURLE_OK) {
        Q_snprintf(why, size, "%s", curl_easy_strerror(rc));
        return 0;
    }
    return status;
}
#endif

// ---------------------------------------------------------------- worker jobs

static void up_result(ustate_t state, const char *message)
{
    up.result_state = state;
    Q_strlcpy(up.result_message, message ? message : "", sizeof(up.result_message));
}

static void up_job_check(void)
{
#if USE_CURL
    char why[256], url[512], err[128];
#ifdef _WIN32
    const char *base = (up_test_source() || !strncmp(up.check_source, "https://", 8)) ?
                       up.check_source : OTX_RELEASES_API;
#else
    const char *base = up.input.source;
    if (!up_test_source() && strncmp(base, "https://", 8)) {
        up_result(U_CHECK_FAILED, "invalid release source");
        return;
    }
#endif
    up_sink_t sink = { .max = OTX_MAX_LIST };
    long status;
    oj_node_t *list = NULL;
#ifdef _WIN32
    bool previews = up.previews;
    const char *etag = OJ_GetStr(up.check_saved, "etag", "");
    const oj_node_t *saved = up.check_saved;
    int installed_seq = up.check_seq;
#else
    bool previews = up.input.previews;
    const char *etag = NULL;
    const oj_node_t *saved = up.input.saved;
    int installed_seq = up.input.release_seq;
#endif
    int best_seq = 0;

    if (Q_snprintf(url, sizeof(url), "%s/releases?per_page=30", base) >= sizeof(url)) {
        up_result(U_CHECK_FAILED, "release list URL too long");
        return;
    }
    status = up_http_get(url, true, etag, &sink, why, sizeof(why));
#ifdef _WIN32
    if (status == 304) {
        // unchanged: use the last good list
        char path[MAX_OSPATH];
        if (OTX_RootPath(path, sizeof(path), "cache/releases.json"))
            list = OJ_LoadFile(path, OTX_MAX_LIST, err, sizeof(err));
    } else if (status == 200 && sink.buf) {
#else
    if (status == 200 && sink.buf) {
#endif
        list = OJ_Parse(sink.buf, sink.len, err, sizeof(err));
#ifdef _WIN32
        if (list && list->type == OJ_ARRAY) {
            up.result_list = sink.buf;
            sink.buf = NULL;
            up.result_etag = strdup(sink.etag);
        }
#endif
    } else if (status == 403 || status == 429) {
        up.result_retry_after = sink.retry_after > 0 ? (int)sink.retry_after :
                                sink.reset_at > time(NULL) ? (int)(sink.reset_at - time(NULL)) : 3600;
        free(sink.buf);
        up_result(U_CHECK_FAILED, "GitHub rate limit reached; will retry later");
        return;
    } else if (status > 0 || status == 0) {
        free(sink.buf);
#ifdef _WIN32
        up_result(U_CHECK_FAILED, status > 0 ? va("GitHub answered %ld", status) : why);
#else
        if (status > 0)
            Q_snprintf(why, sizeof(why), "release source answered HTTP %ld", status);
        up_result(U_CHECK_FAILED, why);
#endif
        return;
    }
    free(sink.buf);
    if (status < 0) {
        up_result(U_CANCELLED, "cancelled");
        return;
    }
    if (!list || list->type != OJ_ARRAY) {
        OJ_Free(list);
        up_result(U_CHECK_FAILED, "malformed release list");
        return;
    }
    for (int r = 0; r < OJ_Len(list); r++) {
#ifndef _WIN32
        if (InterlockedCompareExchange(&up.cancel, 0, 0))
            break;
#endif
        const oj_node_t *rel = OJ_At(list, r), *assets = OJ_Get(rel, "assets"), *desc_asset = NULL, *arc_asset = NULL;
        oj_node_t *desc;
        int descriptors = 0;
        if (OJ_GetBool(rel, "draft", false) || (OJ_GetBool(rel, "prerelease", false) && !previews))
            continue;
        for (int a = 0; a < OJ_Len(assets); a++) {
            const char *name = OJ_GetStr(OJ_At(assets, a), "name", "");
            size_t n = strlen(name), t = strlen(OTX_DESCRIPTOR_TAIL);
            if (n > t && !strcmp(name + n - t, OTX_DESCRIPTOR_TAIL)) {
                desc_asset = OJ_At(assets, a);
                descriptors++;
            }
        }
        if (descriptors != 1 || OJ_GetInt(desc_asset, "size", 0) > OTX_MAX_DESCRIPTOR ||
            strcmp(OJ_GetStr(desc_asset, "state", "uploaded"), "uploaded"))
            continue;
        up_sink_t ds = { .max = OTX_MAX_DESCRIPTOR };
        if (up_http_get(OJ_GetStr(desc_asset, "browser_download_url", ""), false, NULL, &ds, why, sizeof(why)) != 200 || !ds.buf) {
            free(ds.buf);
            continue;
        }
        desc = OJ_Parse(ds.buf, ds.len, err, sizeof(err));
#ifndef _WIN32
        Q_strlcpy(why, desc ? "preview builds are disabled" : err, sizeof(why));
#endif
        if (!desc || !up_descriptor_ok(desc, why, sizeof(why)) ||
            (!previews && strcmp(OJ_GetStr(desc, "channel", ""), "release"))) {
#ifndef _WIN32
            size_t used = strlen(up.result_rejections);
            Q_snprintf(up.result_rejections + used, sizeof(up.result_rejections) - used,
                       "OpenTDM-X: %.128s: %.128s.\n", OJ_GetStr(desc_asset, "name", ""), why);
#endif
            OJ_Free(desc);
            free(ds.buf);
            continue;
        }
        const char *arc_name = OJ_GetStr(OJ_Get(desc, "archive"), "name", "");
        for (int a = 0; a < OJ_Len(assets); a++)
            if (!strcmp(OJ_GetStr(OJ_At(assets, a), "name", ""), arc_name))
                arc_asset = OJ_At(assets, a);
        if (!arc_asset || strcmp(OJ_GetStr(arc_asset, "state", "uploaded"), "uploaded") ||
            OJ_GetInt(arc_asset, "size", -1) != OJ_GetInt(OJ_Get(desc, "archive"), "size", -2)) {
            OJ_Free(desc);
            free(ds.buf);
            continue;   // incomplete upload or mismatched archive: not a candidate
        }
        // a package that failed its first start here is not offered again
        bool is_blocked = up_blocked(saved, OJ_GetStr(desc, "package_id", ""));
        int seq = OJ_GetInt(desc, "release_seq", 0);
        if (!is_blocked && seq > best_seq) {
            best_seq = seq;
            free(up.result_descriptor);
            up.result_descriptor = ds.buf;
            ds.buf = NULL;
            Q_strlcpy(up.result_archive_url, OJ_GetStr(arc_asset, "browser_download_url", ""),
                      sizeof(up.result_archive_url));
            Q_strlcpy(up.result_tag, OJ_GetStr(rel, "tag_name", ""), sizeof(up.result_tag));
        }
        OJ_Free(desc);
        free(ds.buf);
    }
    OJ_Free(list);
#ifndef _WIN32
    if (InterlockedCompareExchange(&up.cancel, 0, 0))
        up_result(U_CANCELLED, "cancelled");
    else
#endif
    if (!best_seq)
        up_result(U_NO_RELEASE, "no compatible release published");
    else if (best_seq > installed_seq)
        up_result(U_AVAILABLE, NULL);
    else if (best_seq == installed_seq)
        up_result(U_UP_TO_DATE, NULL);
    else
        up_result(U_NEWER_LOCAL, NULL);
#else
    up_result(U_CHECK_FAILED, "this build has no HTTP support");
#endif
}

static void up_job_download(void)
{
#if USE_CURL
#ifdef _WIN32
    char why[256], err[128], dl[MAX_OSPATH], part[MAX_OSPATH], staging[MAX_OSPATH], hex[65], dir[MAX_OSPATH];
    oj_node_t *desc = OJ_Parse(up.result_descriptor, strlen(up.result_descriptor), err, sizeof(err));
    const oj_node_t *arc = OJ_Get(desc, "archive");
    const char *id = OJ_GetStr(desc, "package_id", "");
    int64_t size = (int64_t)atoll(OJ_GetStr(arc, "size", "0")), got = 0;
    otx_sha256_t sha;
    unsigned char digest[32];
    FILE *f;

    if (!desc || size <= 0 || size > OTX_MAX_ARCHIVE) {
        OJ_Free(desc);
        up_result(U_ERROR, "invalid descriptor");
        return;
    }
    OTX_RootPath(dir, sizeof(dir), "downloads");
    Q_snprintf(part, sizeof(part), "%s/%s.zip.part", dir, id);
    Q_snprintf(dl, sizeof(dl), "%s/%s.zip", dir, id);
    if (FS_CreatePath(part) < 0) {
        OJ_Free(desc);
        up_result(U_ERROR, "cannot create the download directory");
        return;
    }
    ULARGE_INTEGER free_bytes;
    if (GetDiskFreeSpaceExA(otx.root, &free_bytes, NULL, NULL) && (int64_t)free_bytes.QuadPart < size * 4) {
        OJ_Free(desc);
        up_result(U_ERROR, "not enough free disk space");
        return;
    }
    // an archive already downloaded and intact is not fetched again
    if (!(OTX_Sha256FileCancel(dl, hex, &got, &up.cancel, NULL) && got == size &&
          !Q_stricmp(hex, OJ_GetStr(arc, "sha256", "")))) {
        up_sink_t sink = { .max = (size_t)size };
        remove(part);
        if (!(f = fopen(part, "wb"))) {
            OJ_Free(desc);
            up_result(U_ERROR, "cannot write the download");
            return;
        }
        OTX_Sha256Init(&sha);
        sink.file = f;
        sink.sha = &sha;
        up.total = size;
        long status = up_http_get(up.result_archive_url, false, NULL, &sink, why, sizeof(why));
        fclose(f);
        if (status != 200 || sink.written != size) {
            remove(part);
            OJ_Free(desc);
            up_result(status < 0 ? U_CANCELLED : U_ERROR, status < 0 ? "cancelled" :
                      va("download failed (%s)", status > 0 ? va("HTTP %ld", status) : why));
            return;
        }
        OTX_Sha256Final(&sha, digest);
        OTX_Sha256Hex(digest, hex);
        if (Q_stricmp(hex, OJ_GetStr(arc, "sha256", ""))) {
            remove(part);
            OJ_Free(desc);
            up_result(U_ERROR, "the archive does not match its published SHA-256");
            return;
        }
        remove(dl);
        if (rename(part, dl)) {
            OJ_Free(desc);
            up_result(U_ERROR, "cannot keep the download");
            return;
        }
    }
    // extract into a fresh staging folder and verify every file
    {
        char tx[96], suffix[16];
        Q_snprintf(suffix, sizeof(suffix), "%08x", (unsigned)Sys_Milliseconds() ^ (unsigned)time(NULL));
        Q_snprintf(tx, sizeof(tx), "%s-%s", id, suffix);
        OTX_RootPath(dir, sizeof(dir), "staging");
        CreateDirectoryA(dir, NULL);
        Q_snprintf(staging, sizeof(staging), "%s/%s", dir, tx);
        CreateDirectoryA(staging, NULL);
        Q_strlcat(staging, "/package", sizeof(staging));
        CreateDirectoryA(staging, NULL);
        otx_zip_limits_t limits = { .max_entry_size = (int64_t)512 << 20, .max_total_size = (int64_t)2 << 30,
                                    .max_entries = 8192, .cancel = &up.cancel, .tick = up_test_tick };
        char parent[MAX_OSPATH];
        Q_snprintf(parent, sizeof(parent), "%s", staging);
        *strrchr(parent, '/') = 0;
        up.progress = -2;   // unpacking
        if (!OTX_ZipExtract(dl, staging, &limits, NULL, NULL, why, sizeof(why))) {
            bool cancelled = InterlockedCompareExchange(&up.cancel, 0, 0) != 0;
            up_rmtree(parent);
            if (!cancelled)
                remove(dl);     // a refused archive is not kept; a verified one is
            OJ_Free(desc);
            up_result(cancelled ? U_CANCELLED : U_ERROR, cancelled ? "cancelled" : va("unsafe or broken archive: %s", why));
            return;
        }
        char mpath[MAX_OSPATH];
        Q_snprintf(mpath, sizeof(mpath), "%s/manifest.json", staging);
        oj_node_t *manifest = OJ_LoadFile(mpath, 8 << 20, err, sizeof(err));
        bool ok = manifest && up_package_ok(manifest, false, why, sizeof(why));
        if (ok && (strcmp(OJ_GetStr(manifest, "package_id", ""), id) ||
                   OJ_GetInt(manifest, "release_seq", 0) != OJ_GetInt(desc, "release_seq", -1))) {
            Q_snprintf(why, sizeof(why), "the manifest does not match the release descriptor");
            ok = false;
        } else if (!manifest) {
            Q_snprintf(why, sizeof(why), "manifest.json missing");
        }
        up.progress = -1;   // validating
        if (ok)
            ok = up_verify_tree(staging, manifest, &up.cancel, why, sizeof(why));
        OJ_Free(manifest);
        // a cancel during the last step never publishes a prepared update
        bool cancelled = InterlockedCompareExchange(&up.cancel, 0, 0) != 0;
        if (!ok || cancelled) {
            up_rmtree(parent);
            if (!cancelled)
                remove(dl);
            OJ_Free(desc);
            up_result(cancelled ? U_CANCELLED : U_ERROR, cancelled ? "cancelled" : va("package rejected: %s", why));
            return;
        }
        Q_strlcpy(up.staged_tx, tx, sizeof(up.staged_tx));
    }
    OJ_Free(desc);
    up_result(U_STAGED, NULL);
#else
    char why[256], part[40], staging[40], path[64], hex[65], *end;
    oj_node_t *desc = OJ_Parse(up.result_descriptor, strlen(up.result_descriptor), why, sizeof(why));
    const oj_node_t *arc = OJ_Get(desc, "archive");
    const char *id = OJ_GetStr(desc, "package_id", "");
    int64_t size = strtoll(OJ_GetStr(arc, "size", ""), &end, 10);
    oj_node_t *manifest = NULL;
    FILE *f = NULL;
    int package = -1;
    struct statvfs space;

    if (!desc || *end || size <= 0 || size > OTX_MAX_ARCHIVE) {
        Q_strlcpy(why, "invalid archive size in descriptor", sizeof(why));
        goto failed;
    }
    if (!statvfs(otx.root, &space) && space.f_frsize && space.f_bavail < (uint64_t)size * 4 / space.f_frsize) {
        Q_strlcpy(why, "not enough free disk space", sizeof(why));
        goto failed;
    }
    int fd = openat(up.stage_fd, "archive.zip.part", O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0666);
    if (fd >= 0)
        f = fdopen(fd, "wb");
    if (!f) {
        Q_snprintf(why, sizeof(why), "cannot write the download: %s", strerror(errno));
        if (fd >= 0)
            close(fd);
        goto failed;
    }
    otx_sha256_t sha;
    OTX_Sha256Init(&sha);
    up_sink_t sink = { .max = size, .file = f, .sha = &sha };
    up.total = size;
    long status = up_http_get(up.archive_url, false, NULL, &sink, why, sizeof(why));
    if (fflush(f)) {
        Q_snprintf(why, sizeof(why), "cannot finish the download: %s", strerror(errno));
        goto failed;
    }
    if (status > 0 && status != 200)
        Q_snprintf(why, sizeof(why), "download failed (HTTP %ld)", status);
    else if (sink.written != size && (status == 200 || sink.written))
        Q_snprintf(why, sizeof(why), "archive size differs from descriptor (%lld instead of %lld)",
                   (long long)sink.written, (long long)size);
    if (status != 200 || sink.written != size)
        goto failed;
    unsigned char digest[32];
    OTX_Sha256Final(&sha, digest);
    OTX_Sha256Hex(digest, hex);
    if (Q_stricmp(hex, OJ_GetStr(arc, "sha256", ""))) {
        Q_strlcpy(why, "the archive does not match its published SHA-256", sizeof(why));
        goto failed;
    }
    if (mkdirat(up.stage_fd, "package", 0775) || (package = OTX_OpenDir(up.stage_fd, "package", 0)) < 0) {
        Q_snprintf(why, sizeof(why), "cannot create the staging directory: %s", strerror(errno));
        goto failed;
    }
    otx_zip_limits_t limits = { .max_entry_size = (int64_t)512 << 20, .max_total_size = (int64_t)2 << 30,
                                .max_entries = 8192, .cancel = &up.cancel, .tick = up_test_tick };
    up.progress = -2;
    // Keep the file and directory pinned for the path-based archive and manifest readers.
    Q_snprintf(part, sizeof(part), "/proc/self/fd/%d", fd);
    Q_snprintf(staging, sizeof(staging), "/proc/self/fd/%d/.", package);
    if (!OTX_ZipExtract(part, staging, &limits, NULL, NULL, why, sizeof(why)))
        goto failed;
    Q_snprintf(path, sizeof(path), "%s/manifest.json", staging);
    manifest = OJ_LoadFile(path, 8 << 20, why, sizeof(why));
    up.progress = -1;
    if (!manifest || !up_package_ok(manifest, false, why, sizeof(why)))
        goto failed;
    if (strcmp(OJ_GetStr(manifest, "package_id", ""), id) ||
        OJ_GetInt(manifest, "release_seq", 0) != OJ_GetInt(desc, "release_seq", -1) ||
        strcmp(OJ_GetStr(manifest, "version", ""), OJ_GetStr(desc, "version", "")) ||
        strcmp(OJ_GetStr(manifest, "channel", ""), OJ_GetStr(desc, "channel", ""))) {
        Q_strlcpy(why, "the manifest does not match the release descriptor", sizeof(why));
        goto failed;
    }
    if (!up_verify_tree(staging, manifest, &up.cancel, why, sizeof(why)))
        goto failed;
    if (!up_same_dir(up.stage_fd, "package", package)) {
        Q_snprintf(why, sizeof(why), "staging package changed: %s", strerror(errno));
        goto failed;
    }
    int close_error = fclose(f);
    f = NULL;
    if (close_error) {
        Q_snprintf(why, sizeof(why), "cannot finish the download: %s", strerror(errno));
        goto failed;
    }
    close(package);
    OJ_Free(manifest);
    OJ_Free(desc);
    up_result(U_STAGED, NULL);
    return;

failed:
    if (package >= 0)
        close(package);
    if (f)
        fclose(f);
    OJ_Free(manifest);
    OJ_Free(desc);
    if (InterlockedCompareExchange(&up.cancel, 0, 0))
        up_result(U_CANCELLED, "cancelled");
    else
        up_result(U_ERROR, why);
#endif
#else
    up_result(U_ERROR, "this build has no HTTP support");
#endif
}

#ifdef _WIN32
static DWORD WINAPI up_worker(LPVOID unused)
{
    (void)unused;
    if (up.job == JOB_CHECK)
        up_job_check();
    else if (up.job == JOB_DOWNLOAD)
        up_job_download();
    InterlockedExchange(&up.done, 1);
    return 0;
}
#else
static void *up_worker(void *unused)
{
    if (up.job == JOB_CHECK)
        up_job_check();
    else
        up_job_download();
    pthread_mutex_lock(&up_result_lock);
    up.done = 1;
    pthread_mutex_unlock(&up_result_lock);
    return NULL;
}

static bool up_worker_done(void)
{
    pthread_mutex_lock(&up_result_lock);
    bool done = up.done;
    pthread_mutex_unlock(&up_result_lock);
    return done;
}

static void up_free_input(void)
{
    OJ_Free(up.input.saved);
    free(up.input.source);
    free(up.input.proxy);
    free(up.input.agent);
    memset(&up.input, 0, sizeof(up.input));
}

// Each worker has its own directory, leased until its result is published.
static bool up_create_stage(void)
{
    uint32_t seed;
    if (getentropy(&seed, sizeof(seed)))
        return false;
    int staging = OTX_OpenRootDir("staging", 0775);
    if (staging < 0)
        return false;
    for (unsigned i = 0; i < 256; i++) {
        char tx[sizeof("txn-XXXXXX")];
        Q_snprintf(tx, sizeof(tx), "txn-%06x", (unsigned)((seed + i) & 0xffffff));
        if (mkdirat(staging, tx, 0700)) {
            if (errno == EEXIST)
                continue;
            break;
        }
        int fd = OTX_OpenDir(staging, tx, 0);
        if (fd >= 0 && !flock(fd, LOCK_EX | LOCK_NB)) {
            up.staging_fd = staging;
            up.stage_fd = fd;
            Q_strlcpy(up.staged_tx, tx, sizeof(up.staged_tx));
            return true;
        }
        int err = errno;
        if (fd >= 0) {
            if (up_same_dir(staging, tx, fd))
                unlinkat(staging, tx, AT_REMOVEDIR);
            close(fd);
        }
        errno = err;
        break;
    }
    up_close_preserving_errno(staging);
    return false;
}

static void up_release_stage(bool keep)
{
    if (up.stage_fd < 0)
        return;
    if (keep) {
        // Retain the identity of our transaction, never another client's lease.
        if (up.prepared_fd >= 0)
            close(up.prepared_fd);
        up.prepared_fd = up.stage_fd;
        int rc;
        do {
            rc = flock(up.prepared_fd, LOCK_UN);
        } while (rc < 0 && errno == EINTR);
        if (rc < 0) {
            up_report("cannot unlock the prepared update", strerror(errno));
            close(up.prepared_fd);
            up.prepared_fd = -1;
        }
    } else {
        OTX_RemoveTreeAt(up.staging_fd, up.staged_tx, up.stage_fd);
    }
    close(up.staging_fd);
    up.staging_fd = up.stage_fd = -1;
}

static int up_active_seq(void);
static bool up_recover_journal(void);
static void up_forget_staged(void);
static void up_cleanup_stages(void);

static int up_commit_lock(int transaction, bool wait)
{
    int fd = openat(transaction, ".commit-lock", O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0)
        return -1;
    struct stat st;
    if (fstat(fd, &st)) {
        int err = errno;
        close(fd);
        errno = err;
        return -1;
    }
    if (!S_ISREG(st.st_mode)) {
        close(fd);
        errno = EINVAL;
        return -1;
    }
    int rc;
    do {
        rc = flock(fd, LOCK_EX | (wait ? 0 : LOCK_NB));
    } while (rc < 0 && errno == EINTR);
    if (rc < 0) {
        int err = errno;
        close(fd);
        errno = err;
        return -1;
    }
    return fd;
}

static void up_record_revocation(bool wait_for_commit)
{
    if (!up.revoke_marked) {
        int lock = up_commit_lock(up.prepared_fd, wait_for_commit);
        if (lock < 0) {
            int err = errno;
            struct stat st;
            if (err == ENOENT && !fstat(up.prepared_fd, &st) && !st.st_nlink) {
                // The activation already retired this transaction.
                up.revoke_marked = true;
            } else {
                if (err != EWOULDBLOCK)
                    up_report("cannot lock the prepared update for cancellation", strerror(err));
                return;
            }
        } else {
            int mark = openat(up.prepared_fd, "revoked", O_CREAT | O_EXCL | O_CLOEXEC | O_WRONLY, 0600);
            int err = errno;
            if (mark >= 0)
                close(mark);
            close(lock);
            if (mark < 0 && err != EEXIST && err != ENOENT) {
                up_report("cannot mark the prepared update cancelled", strerror(err));
                return;
            }
            up.revoke_marked = true;
        }
    }
    int fd = up_root_lock();
    if (fd < 0 && errno == EWOULDBLOCK)
        return;
    if (fd < 0) {
        up_report("cannot record cancellation", strerror(errno));
    } else {
        if (!strcmp(up.staged_tx, up_get("staged_tx", "")) && up_recover_journal() &&
            !strcmp(up.staged_tx, up_get("staged_tx", ""))) {
            int staging = OTX_OpenRootDir("staging", 0);
            if (staging >= 0) {
                if (up_same_dir(staging, up.staged_tx, up.prepared_fd)) {
                    up_set("staged_selection", NULL, false);
                    up_save(0);
                }
                close(staging);
            }
        }
        close(fd);
    }
    close(up.prepared_fd);
    up.prepared_fd = -1;
    up.revoke_pending = up.revoke_marked = false;
}

static void up_selection_changed(cvar_t *self)
{
    if (self == cl_otx_update_source && up_selected(up.selection))
        return;
    up.due_key[0] = 0;
    up.auto_download_requested = false;
    if (up.prepared_fd >= 0 && !up.revoke_pending) {
        up.revoke_pending = true;
        up_record_revocation(false);
    }
    if (!up.selection[0])
        return;
    // Invalidate even if the player switches back before the worker finishes.
    up.selection[0] = 0;
    up.pending_job = JOB_NONE;
    OJ_Free(up.candidate);
    up.candidate = NULL;
    if (up.job != JOB_NONE)
        InterlockedExchange(&up.cancel, 1);
    else if (!OTX_UpdateStaged())
        up_report("update source or channel changed", "check again");
    UI_OTXInvalidate();
}
#endif

static bool up_busy(void)
{
#ifndef _WIN32
    if (up.pending_job != JOB_NONE)
        return true;
#endif
    return up.job != JOB_NONE;
}

#ifdef _WIN32
static bool up_known_generation(void);
#endif

static void up_start(job_t job)
{
#ifdef _WIN32
    if (up_busy())
        return;
    if (!up_acquire()) {
        Q_strlcpy(up.message, "updater state is busy or unreadable", sizeof(up.message));
        up.state = U_ERROR;
        return;
    }
    char path[MAX_OSPATH], why[96];
    OJ_Free(up.check_saved);
    up.check_saved = NULL;
    if (Q_strlcpy(up.check_source, cl_otx_update_source->string, sizeof(up.check_source)) >= sizeof(up.check_source) ||
        !OTX_RootPath(path, sizeof(path), "updater.json") ||
        !OTX_ReadRecord(path, 4 << 20, &up.check_saved, why, sizeof(why)) || !up_known_generation() ||
        (job == JOB_DOWNLOAD && up_blocked(up.saved, OJ_GetStr(up.candidate, "package_id", "")))) {
        up.state = U_ERROR;
        Q_strlcpy(up.message, "update source or candidate is invalid", sizeof(up.message));
        up_release();
        return;
    }
    up.check_seq = otx.release_seq;
    up.previews = cl_otx_update_channel->integer != 0;
    up.slow_ms = cl_otx_update_test_slow_ms->integer;
    if (job == JOB_CHECK)
        up_set("last_attempt", va("%lld", (long long)time(NULL)), true);
    up.job = job;
    up.done = 0;
    up.cancel = 0;
    up.progress = up.total = 0;
    up.result_retry_after = 0;
    if (job == JOB_CHECK) {
        free(up.result_descriptor);
        up.result_descriptor = NULL;
    }
    up.state = job == JOB_CHECK ? U_CHECKING : U_DOWNLOADING;
    up.thread = CreateThread(NULL, 0, up_worker, NULL, 0, NULL);
    if (!up.thread) {
        up_release();
        up.job = JOB_NONE;
        up.state = U_ERROR;
        Q_strlcpy(up.message, "cannot start the update worker", sizeof(up.message));
    }
    UI_OTXInvalidate();
#else
    if (up.job != JOB_NONE)
        return;
    bool was_waiting = up.pending_job != JOB_NONE;
    up.pending_job = JOB_NONE;
    if (job == JOB_CHECK && !was_waiting) {
        OJ_Free(up.candidate);
        up.candidate = NULL;
        up_selection_key(up.selection);
    } else if (!up_selected(up.selection)) {
        up_selection_changed(NULL);
        return;
    }
    if (up.revoke_pending) {
        up.pending_job = job;
        return;
    }
    int fd = up_root_lock();
    if (fd < 0) {
        if (errno == EWOULDBLOCK) {
            up.pending_job = job;
            if (!was_waiting)
                UI_OTXInvalidate();
        } else {
            up_report("cannot lock the bot directory", strerror(errno));
            UI_OTXInvalidate();
        }
        return;
    }
    int seq = up_active_seq();
    if (seq < 0) {
        close(fd);
        return;
    }
    if (job == JOB_CHECK) {
        up.input.release_seq = seq;
        bool discard = OTX_UpdateCanRestart() && !*up_get("staged_selection", "");
        if (discard)
            up_forget_staged();
        up_set("last_attempt", va("%lld", (long long)time(NULL)), true);
        if (!up_save(0)) {
            close(fd);
            return;
        }
        if (discard)
            up_cleanup_stages();
        up.input.saved = up_load_saved();
        free(up.result_descriptor);
        up.result_descriptor = NULL;
    } else if (OTX_UpdateStaged() || seq >= OJ_GetInt(up.candidate, "release_seq", 0)) {
        up.state = OTX_UpdateStaged() ? U_STAGED : U_UP_TO_DATE;
        close(fd);
        return;
    } else if (up_blocked(up.saved, OJ_GetStr(up.candidate, "package_id", ""))) {
        up_report("cannot download", "package has already failed");
        close(fd);
        return;
    } else if (Q_strlcpy(up.replacing_tx, up_get("staged_tx", ""), sizeof(up.replacing_tx)) >= sizeof(up.replacing_tx)) {
        up_report("cannot download", "prepared transaction is invalid");
        close(fd);
        return;
    } else if (!up_create_stage()) {
        up_report("cannot prepare the download directory", strerror(errno));
        close(fd);
        return;
    }
    close(fd);
    up.input.source = strdup(up_source());
    up.input.proxy = strdup(Cvar_VariableString("cl_http_proxy"));
    up.input.agent = strdup(va("Q2PRO-X/%s (OpenTDM-X updater)", com_version->string));
    up.input.previews = up_previews();
    up.input.loopback = up_loopback_source(up_source());
    up.input.slow_ms = up_slow_ms();
    up.job = job;
    up.done = 0;
    InterlockedExchange(&up.cancel, 0);
    up.progress = up.total = 0;
    up.result_retry_after = 0;
    up.result_rejections[0] = 0;
    up.state = job == JOB_CHECK ? U_CHECKING : U_DOWNLOADING;
    int rc = up.input.source && up.input.proxy && up.input.agent ?
             pthread_create(&up.thread, NULL, up_worker, NULL) : ENOMEM;
    if (rc) {
        up.job = JOB_NONE;
        up_report("cannot start the update worker", strerror(rc));
        up_release_stage(false);
        up_free_input();
    }
    UI_OTXInvalidate();
#endif
}

// ---------------------------------------------------------------- activation (startup)

// current.json: the active generation, whether it has started a local game
// here (verified), and the last generation that did (fallback, never the
// active one), kept on disk for a rollback until a newer one is verified.
typedef struct {
    char active[96], fallback[96];
    bool verified, present, unreadable;
} up_current_t;

static bool up_id_ok(const char *id)
{
    if (!*id || !strcmp(id, ".") || !strcmp(id, "..") || strlen(id) > 64)
        return false;
#ifndef _WIN32
    if (id[0] == '.')
        return false;
#endif
    for (const char *c = id; *c; c++)
        if (!Q_isalnum(*c) && *c != '.' && *c != '_' && *c != '-')
            return false;
    return true;
}

#ifdef _WIN32
static bool up_version_exists(const char *id)
{
    char dir[MAX_OSPATH];
    if (!up_id_ok(id) || !OTX_RootPath(dir, sizeof(dir), va("runtime/versions/%s", id)))
        return false;
    DWORD a = GetFileAttributesA(dir);
    return a != INVALID_FILE_ATTRIBUTES && (a & FILE_ATTRIBUTE_DIRECTORY);
}
#else
// 1 for an existing directory, 0 for an absent generation, -1 on error.
static int up_version_exists(const char *id)
{
    struct stat st;
    if (!*id)
        return 0;
    if (!up_id_ok(id)) {
        up_report("cannot inspect the generation directory", "invalid generation or path");
        return -1;
    }
    int versions = up_open_runtime_dir("versions", false);
    int rc = versions < 0 ? -1 : fstatat(versions, id, &st, AT_SYMLINK_NOFOLLOW);
    if (versions >= 0)
        up_close_preserving_errno(versions);
    if (rc < 0) {
        if (errno == ENOENT)
            return 0;
        up_report("cannot inspect the generation directory", strerror(errno));
        return -1;
    }
    if (!S_ISDIR(st.st_mode)) {
        up_report("cannot inspect the generation directory", "not a directory");
        return -1;
    }
    return 1;
}
#endif

static up_current_t up_read_current(void)
{
    char path[MAX_OSPATH], err[64];
    up_current_t c = { 0 };
    oj_node_t *cur;
#ifdef _WIN32
    if (!OTX_RootPath(path, sizeof(path), "current.json") ||
        !OTX_ReadRecord(path, 65536, &cur, err, sizeof(err))) {
        c.unreadable = true;
        return c;
    }
    if (!cur)
        return c;
    if (strcmp(OJ_GetStr(cur, "format", ""), "q2prox-otx-current") ||
        OJ_GetInt(cur, "format_version", 0) != 1 || !up_id_ok(OJ_GetStr(cur, "active", "")) ||
        (*OJ_GetStr(cur, "fallback", "") && !up_id_ok(OJ_GetStr(cur, "fallback", "")))) {
        OJ_Free(cur);
        c.unreadable = true;
        return c;
    }
#else
    struct stat st;
    if (!OTX_RootPath(path, sizeof(path), "current.json")) {
        Q_strlcpy(err, "path is too long", sizeof(err));
    } else if (lstat(path, &st)) {
        if (errno == ENOENT)
            return c;
        Q_strlcpy(err, strerror(errno), sizeof(err));
    } else if (!S_ISREG(st.st_mode)) {
        Q_strlcpy(err, "not a regular file", sizeof(err));
    } else if ((cur = OJ_LoadFile(path, 65536, err, sizeof(err)))) {
        const oj_node_t *active = OJ_Get(cur, "active"), *verified = OJ_Get(cur, "verified");
        const oj_node_t *fallback = OJ_Get(cur, "fallback");
        if (active && active->type == OJ_STRING && up_id_ok(active->str) &&
            verified && verified->type == OJ_BOOL &&
            (!fallback || (fallback->type == OJ_STRING && up_id_ok(fallback->str))))
            goto loaded;
        OJ_Free(cur);
        Q_strlcpy(err, "invalid generation pointer", sizeof(err));
    }
    up_report("cannot read current.json", err);
    c.unreadable = true;
    return c;
loaded:
#endif
    c.present = true;
    Q_strlcpy(c.active, OJ_GetStr(cur, "active", ""), sizeof(c.active));
    c.verified = OJ_GetBool(cur, "verified", false);
    Q_strlcpy(c.fallback, OJ_GetStr(cur, "fallback", ""), sizeof(c.fallback));
    if (!up_id_ok(c.fallback) || !strcmp(c.fallback, c.active))
        c.fallback[0] = 0;
    OJ_Free(cur);
    return c;
}

#ifdef _WIN32
static bool up_known_generation(void)
{
    up_current_t c = up_read_current();
    return !c.unreadable && (!c.present ||
        (otx.loaded && otx.release_seq > 0 && !strcmp(otx.package_id, c.active)));
}
#else
// Positive release number for a usable generation, 0 if absent, -1 on error.
static int up_version_seq(const char *id)
{
    char path[MAX_OSPATH], why[128];
    int exists = up_version_exists(id);
    if (exists <= 0)
        return exists;
    if (Q_snprintf(path, sizeof(path), "%s/runtime/versions/%s/manifest.json", otx.root, id) >= sizeof(path)) {
        up_report("cannot read the generation manifest", "path is too long");
        return -1;
    }
    struct stat st;
    if (lstat(path, &st)) {
        up_report("cannot read the generation manifest", strerror(errno));
        return -1;
    }
    if (!S_ISREG(st.st_mode)) {
        up_report("unusable generation manifest", "not a regular file");
        return -1;
    }
    oj_node_t *manifest = OJ_LoadFile(path, 8 << 20, why, sizeof(why));
    if (!manifest) {
        up_report("cannot read the generation manifest", why);
        return -1;
    }
    int seq = -1;
    if (strcmp(OJ_GetStr(manifest, "package_id", ""), id))
        Q_strlcpy(why, "manifest names a different generation", sizeof(why));
    else if (up_package_ok(manifest, false, why, sizeof(why)))
        seq = OJ_GetInt(manifest, "release_seq", 0);
    OJ_Free(manifest);
    if (seq < 0)
        up_report("unusable generation manifest", why);
    return seq;
}

static int up_current_seq(const up_current_t *current)
{
    return current->unreadable ? -1 : up_version_seq(current->active);
}

static int up_active_seq(void)
{
    up_current_t current = up_read_current();
    return up_current_seq(&current);
}

// Only detachment needs the root lock. A detached tree can be swept even
// after its manifest was removed by a process that did not finish cleaning.
static bool up_move_to_cleanup(int parent, const char *name, const char *kind)
{
    struct stat st;
    if (fstatat(parent, name, &st, AT_SYMLINK_NOFOLLOW))
        return errno == ENOENT;
    int cleanup = up_open_runtime_dir("cleanup", true);
    if (cleanup < 0)
        return false;
    char dst[sizeof("version-") + 20];
    Q_snprintf(dst, sizeof(dst), "%s-%" PRIu64, kind, (uint64_t)st.st_ino);
    bool ok = !up_rename_noreplace(parent, name, cleanup, dst);
    up_close_preserving_errno(cleanup);
    return ok;
}

static void up_sweep_cleanup(void)
{
    DIR *d = up_dir_stream(up_open_runtime_dir("cleanup", false));
    if (!d)
        return;
    if (flock(dirfd(d), LOCK_EX | LOCK_NB)) {
        closedir(d);
        return;
    }
    struct dirent *entry;
    while ((entry = readdir(d))) {
        const char *name = entry->d_name;
        bool version = !strncmp(name, "version-", 8) && up_id_ok(name + 8);
        bool stage = !strncmp(name, "stage-", 6) && up_id_ok(name + 6);
        if (!version && !stage)
            continue;
        int fd = OTX_OpenDir(dirfd(d), name, 0);
        if (fd < 0)
            continue;
        int manifest = version ? openat(fd, "manifest.json", O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK) : -1;
        bool held = manifest < 0 ? !version || errno == ENOENT || errno == ELOOP : !flock(manifest, LOCK_EX | LOCK_NB);
        if (held) {
            if (!OTX_RemoveTreeAt(dirfd(d), name, fd) && errno != ENOENT)
                up_report("cannot clean retired OpenTDM-X files", strerror(errno));
        } else {
            close(fd);
        }
        if (manifest >= 0)
            close(manifest);
    }
    closedir(d);
}

static bool up_retire_generation_at(int versions, const char *id)
{
    int dir = OTX_OpenDir(versions, id, 0);
    if (dir < 0)
        return false;
    int fd = openat(dir, "manifest.json", O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    up_close_preserving_errno(dir);
    if (fd < 0)
        return false;
    bool ok = !flock(fd, LOCK_EX | LOCK_NB) && up_move_to_cleanup(versions, id, "version");
    up_close_preserving_errno(fd);
    return ok;
}

static bool up_retire_generation(const char *id)
{
    int versions = up_open_runtime_dir("versions", false);
    if (versions < 0)
        return false;
    bool ok = up_retire_generation_at(versions, id);
    up_close_preserving_errno(versions);
    return ok;
}
#endif

static bool up_write_current(const char *active, const char *fallback, bool verified, char *why, size_t size)
{
#ifdef _WIN32
    char path[MAX_OSPATH], tmp[MAX_OSPATH];
#else
    char path[MAX_OSPATH];
#endif
    oj_writer_t w = { 0 };
#ifdef _WIN32
    FILE *f;
    bool ok = false;
    OTX_RootPath(path, sizeof(path), "current.json");
#else
    if (!OTX_RootPath(path, sizeof(path), "current.json")) {
        Q_snprintf(why, size, "current.json path is too long");
        return false;
    }
#endif
    OJW_Open(&w, '{');
    OJW_KeyStr(&w, "format", "q2prox-otx-current");
    OJW_KeyInt(&w, "format_version", 1);
    OJW_KeyStr(&w, "active", active);
    if (fallback && *fallback && strcmp(fallback, active))
        OJW_KeyStr(&w, "fallback", fallback);
    OJW_Key(&w, "verified");
    OJW_Bool(&w, verified);
    OJW_Close(&w, '}');
#ifdef _WIN32
    Q_snprintf(tmp, sizeof(tmp), "%s.tmp", path);
    if (!w.bad && (f = fopen(tmp, "wb"))) {
        ok = fwrite(w.buf, 1, w.len, f) == w.len;
        ok &= !fclose(f);
        ok = ok && MoveFileExA(tmp, path, MOVEFILE_REPLACE_EXISTING);
        if (!ok)
            remove(tmp);
    }
    if (!ok)
        Q_snprintf(why, size, "cannot write current.json");
#else
    bool ok = up_write_atomic(path, &w, 0);
    if (!ok)
        Q_snprintf(why, size, "cannot write current.json: %s", strerror(errno));
#endif
    OJW_Free(&w);
    return ok;
}

static bool up_verify_fallback(const char *dir, const char *id, char *why, size_t size)
{
    char path[MAX_OSPATH];
    if (Q_snprintf(path, sizeof(path), "%s/manifest.json", dir) >= sizeof(path)) {
        Q_strlcpy(why, "manifest path is too long", size);
        return false;
    }
    oj_node_t *manifest = OJ_LoadFile(path, 8 << 20, why, size);
    if (!manifest)
        return false;
    bool valid = !strcmp(id, OJ_GetStr(manifest, "package_id", ""));
    if (!valid)
        Q_strlcpy(why, "manifest names a different generation", size);
    else
        valid = up_package_ok(manifest, false, why, size) && up_verify_tree(dir, manifest, NULL, why, size);
    OJ_Free(manifest);
    return valid;
}

// A package that did not start or load here is never offered again.
static bool up_add_failed(const char *id)
{
    oj_node_t *list = OJ_Get(up.saved, "failed_packages");
    if (!list) {
        list = up_member("failed_packages");
        if (!list)
            goto oom;
        list->type = OJ_ARRAY;
    }
    if (list->type != OJ_ARRAY)
        return false;
    if (!up_blocked(up.saved, id)) {
        oj_node_t **items = realloc(list->items, sizeof(*items) * (list->count + 1));
        if (!items)
            goto oom;
        list->items = items;
        oj_node_t *n = calloc(1, sizeof(*n));
        if (!n || !(n->str = strdup(id))) {
            free(n);
            goto oom;
        }
        n->type = OJ_STRING;
        list->items[list->count++] = n;
#ifndef _WIN32
        if (!up_save(0)) {
            list->count--;
            OJ_Free(n);
            return false;
        }
#endif
    }
#ifdef _WIN32
    return up_save();
#else
    return true;
#endif
oom:
#ifndef _WIN32
    up_report("cannot record a rejected package", "out of memory");
#endif
    return false;
}

#ifndef _WIN32
static bool up_journal(const char *path, const char *state, const char *tx, const char *to, const char *from);

static bool up_restore_fallback(const char *to, const char *from, const char *new_journal)
{
    char dir[MAX_OSPATH], why[128];
    if (!OTX_RootPath(dir, sizeof(dir), va("runtime/versions/%s", to))) {
        up_report("cannot restore the working generation", "generation path is too long");
        return false;
    }
    if (!up_verify_fallback(dir, to, why, sizeof(why)) || !OTX_HostValidateDir(dir, why, sizeof(why))) {
        up_report("cannot restore the working generation", why);
        return false;
    }
    if (new_journal && !up_journal(new_journal, "rollback", "", to, from))
        return false;
    if (!up_write_current(to, NULL, true, why, sizeof(why))) {
        up_report("cannot restore the working generation", why);
        return false;
    }
    return true;
}
#endif

// Keeps the named generations (empty names ignored); removes the others.
static void up_prune_versions(const char *keep1, const char *keep2)
{
#ifdef _WIN32
    char dir[MAX_OSPATH], pattern[MAX_OSPATH], path[MAX_OSPATH];
    WIN32_FIND_DATAA fd;
    OTX_RootPath(dir, sizeof(dir), "runtime/versions");
    Q_snprintf(pattern, sizeof(pattern), "%s/*", dir);
    HANDLE h = FindFirstFileA(pattern, &fd);
    if (h == INVALID_HANDLE_VALUE)
        return;
    do {
        if (!(fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) || fd.cFileName[0] == '.' ||
            (keep1 && *keep1 && !strcmp(fd.cFileName, keep1)) || (keep2 && *keep2 && !strcmp(fd.cFileName, keep2)))
            continue;
        Q_snprintf(path, sizeof(path), "%s/%s", dir, fd.cFileName);
        up_retire_generation(path);
    } while (FindNextFileA(h, &fd));
    FindClose(h);
#else
    DIR *d = up_dir_stream(up_open_runtime_dir("versions", false));
    if (!d)
        return;
    struct dirent *entry;
    while ((entry = readdir(d))) {
        const char *name = entry->d_name;
        if (!up_id_ok(name) || (keep1 && !strcmp(name, keep1)) || (keep2 && !strcmp(name, keep2)))
            continue;
        up_retire_generation_at(dirfd(d), name);
    }
    closedir(d);
#endif
}

// The active generation cannot be used: the last generation that started a
// local game here becomes active again. An untested generation is never
// turned into a verified one.
static bool up_return_to_fallback(const up_current_t *c, const char *what)
{
#ifdef _WIN32
    char why[128], failed[96], good[96];
    if (!*c->fallback || !up_version_exists(c->fallback))
        return false;
    Q_strlcpy(failed, c->active, sizeof(failed));
    Q_strlcpy(good, c->fallback, sizeof(good));
    char dir[MAX_OSPATH];
    if (!OTX_RootPath(dir, sizeof(dir), va("runtime/versions/%s", good)) ||
        !up_verify_fallback(dir, good, why, sizeof(why)) ||
        !up_add_failed(failed) || !up_write_current(good, NULL, true, why, sizeof(why)))
        return false;
#else
    char journal[MAX_OSPATH];
    const char *failed = c->active, *good = c->fallback;
    if (up_current_seq(c) < 0)
        return false;
    int seq = up_version_seq(good);
    if (seq < 0)
        return false;
    if (!seq) {
        up_report(failed, "no earlier working version to return to");
        return false;
    }
    if (!OTX_RootPath(journal, sizeof(journal), "journal.json")) {
        up_report("cannot record the rollback", "journal path is too long");
        return false;
    }
    if (!up_restore_fallback(good, failed, journal) || !up_recover_journal())
        return false;
#endif
    up.state = U_ROLLED_BACK;
    Q_snprintf(up.message, sizeof(up.message), "%s", failed);
    Com_Printf("OpenTDM-X: %s %s; the last working version %s is active again.\n", failed, what, good);
    return true;
}

static void up_forget_staged(void)
{
    up_set("staged_package", NULL, false);
    up_set("staged_tx", NULL, false);
#ifndef _WIN32
    up_set("staged_version", NULL, false);
    up_set("staged_selection", NULL, false);
    up_set("staged_channel", NULL, false);
    up_set("staged_seq", NULL, false);
#endif
}

#ifndef _WIN32
static bool up_tx_ok(const char *tx)
{
    return strlen(tx) == sizeof("txn-XXXXXX") - 1 && !strncmp(tx, "txn-", 4) && up_id_ok(tx);
}

static void up_cleanup_stages(void)
{
    DIR *d = up_dir_stream(OTX_OpenRootDir("staging", 0));
    if (!d)
        return;
    struct dirent *entry;
    while ((entry = readdir(d))) {
        const char *tx = entry->d_name;
        if (!up_tx_ok(tx) || !strcmp(tx, up_get("staged_tx", "")))
            continue;
        int fd = OTX_OpenDir(dirfd(d), tx, 0);
        if (fd >= 0) {
            if (!flock(fd, LOCK_EX | LOCK_NB) && !up_move_to_cleanup(dirfd(d), tx, "stage"))
                up_report("cannot remove abandoned staging files", strerror(errno));
            close(fd);
        }
    }
    closedir(d);
}

static bool up_journal(const char *path, const char *state, const char *tx, const char *to, const char *from)
{
    oj_writer_t w = { 0 };
    OJW_Open(&w, '{');
    OJW_KeyStr(&w, "format", "q2prox-otx-journal");
    OJW_KeyStr(&w, "state", state);
    OJW_KeyStr(&w, "tx", tx);
    OJW_KeyStr(&w, "to", to);
    OJW_KeyStr(&w, "from", from);
    OJW_Close(&w, '}');
    bool ok = up_write_atomic(path, &w, 0);
    int err = errno;
    OJW_Free(&w);
    if (!ok)
        up_report("cannot write activation journal", strerror(err));
    return ok;
}

static oj_node_t *up_load_activation_manifest(int package, char *why, size_t size)
{
    int fd = openat(package, "manifest.json", O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        Q_snprintf(why, size, "cannot open the prepared manifest: %s", strerror(errno));
        return NULL;
    }
    struct stat st;
    FILE *f = NULL;
    if (fstat(fd, &st)) {
        Q_snprintf(why, size, "cannot inspect the prepared manifest: %s", strerror(errno));
    } else if (!S_ISREG(st.st_mode)) {
        Q_snprintf(why, size, "the prepared manifest is not a regular file");
    } else if (st.st_size < 0 || st.st_size > (8 << 20)) {
        Q_snprintf(why, size, "the prepared manifest is too large or unreadable");
    } else if (!(f = fdopen(fd, "rb"))) {
        Q_snprintf(why, size, "cannot read the prepared manifest: %s", strerror(errno));
    }
    if (!f) {
        close(fd);
        return NULL;
    }

    size_t len = st.st_size;
    char *data = malloc(len + 1);
    oj_node_t *manifest = NULL;
    if (data && fread(data, 1, len, f) == len) {
        data[len] = 0;
        manifest = OJ_Parse(data, len, why, size);
    } else {
        Q_snprintf(why, size, "cannot read the prepared manifest");
    }
    free(data);
    fclose(f);
    return manifest;
}

static bool up_activation_allowed(int lease)
{
    struct stat st;
    return up_selected(up_get("staged_selection", "")) &&
           fstatat(lease, "revoked", &st, AT_SYMLINK_NOFOLLOW) < 0 && errno == ENOENT;
}

static int up_verify_activation(int package, const char *id, char *why, size_t size)
{
    char src[40];
    char path[MAX_OSPATH];
    Q_snprintf(src, sizeof(src), "/proc/self/fd/%d/.", package);
    oj_node_t *manifest = up_load_activation_manifest(package, why, size);
    if (!manifest)
        return 0;
    int seq = 0;
    if (!up_selected(up_get("staged_selection", "")) ||
        (!up_previews() && strcmp(OJ_GetStr(manifest, "channel", ""), "release"))) {
        Q_snprintf(why, size, "update source or channel changed, check again");
    } else if (strcmp(OJ_GetStr(manifest, "package_id", ""), id) ||
               strcmp(OJ_GetStr(manifest, "version", ""), up_get("staged_version", "")) ||
               strcmp(OJ_GetStr(manifest, "channel", ""), up_get("staged_channel", "")) ||
               OJ_GetInt(manifest, "release_seq", 0) != OJ_GetInt(up.saved, "staged_seq", -1)) {
        Q_snprintf(why, size, "staged manifest changed, check again");
    } else if (up_package_ok(manifest, false, why, size) &&
               up_verify_tree(src, manifest, NULL, why, size) &&
               OTX_HostValidateDir(src, why, size)) {
        // Host validation requires the dedicated server to be in the manifest.
        if (Q_strlcpy(path, OJ_GetStr(OJ_Get(manifest, "runtime"), "dedicated", ""), sizeof(path)) >= sizeof(path)) {
            Q_snprintf(why, size, "server path is too long");
        } else {
            const char *name;
            int parent = OTX_OpenParent(package, path, 0, &name);
            int fd = parent < 0 ? -1 : openat(parent, name, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
            struct stat st;
            if (fd < 0 || fstat(fd, &st))
                Q_snprintf(why, size, "cannot open the dedicated server: %s", strerror(errno));
            else if (!S_ISREG(st.st_mode) || st.st_nlink != 1)
                Q_snprintf(why, size, "the dedicated server is not a regular file with one link");
            else if (fchmod(fd, 0755))
                Q_snprintf(why, size, "cannot make the server executable: %s", strerror(errno));
            else
                seq = OJ_GetInt(manifest, "release_seq", 0);
            if (fd >= 0)
                close(fd);
            if (parent >= 0)
                close(parent);
        }
    }
    OJ_Free(manifest);
    return seq;
}
#endif

#ifdef _WIN32
static void up_activate_staged(void)
#else
// A busy transaction is retried with no root lock held.
static bool up_activate_staged(int *root_fd, up_startup_wait_t *wait)
#endif
{
#ifdef _WIN32
    const char *id = up_get("staged_package", ""), *tx = up_get("staged_tx", "");
    char src[MAX_OSPATH], dst[MAX_OSPATH], journal[MAX_OSPATH], why[256], err[64], fallback[96];
    char staged_id[96], installed_version[128];
    why[0] = 0;
    oj_node_t *manifest;
    up_current_t c = up_read_current();
    bool created = false;

    if (c.unreadable || up_blocked(up.saved, id) || !up_id_ok(id) || !*tx || strchr(tx, '/') || strchr(tx, '\\') || strstr(tx, ".."))
        return;
    Q_strlcpy(staged_id, id, sizeof(staged_id));
    OTX_RootPath(src, sizeof(src), va("staging/%s/package", tx));
    OTX_RootPath(dst, sizeof(dst), va("runtime/versions/%s", staged_id));
    if (GetFileAttributesA(src) == INVALID_FILE_ATTRIBUTES && GetFileAttributesA(dst) == INVALID_FILE_ATTRIBUTES) {
        // the prepared files are gone: forget them, the next check offers the update again
        up_forget_staged();
        return;
    }
    // the last generation known to start stays the fallback: an untested
    // active generation never replaces it
    Q_strlcpy(fallback, c.verified && *c.active ? c.active : c.fallback, sizeof(fallback));
    if (!strcmp(fallback, staged_id) || !up_version_exists(fallback))
        fallback[0] = 0;
    OTX_RootPath(journal, sizeof(journal), "journal.json");
    up.state = U_ACTIVATING;
    {
        oj_writer_t w = { 0 };
        OJW_Open(&w, '{');
        OJW_KeyStr(&w, "format", "q2prox-otx-journal");
        OJW_KeyStr(&w, "state", "moving");
        OJW_KeyStr(&w, "tx", tx);
        OJW_KeyStr(&w, "to", staged_id);
        OJW_KeyStr(&w, "from", c.active);
        OJW_Close(&w, '}');
        bool saved = !w.bad && OTX_WriteAtomic(journal, w.buf, w.len, why, sizeof(why));
        OJW_Free(&w);
        if (!saved) {
            up.state = U_ERROR;
            Q_strlcpy(up.message, "cannot save activation journal", sizeof(up.message));
            return;
        }
    }
    char versions[MAX_OSPATH];
    OTX_RootPath(versions, sizeof(versions), "runtime");
    CreateDirectoryA(versions, NULL);
    OTX_RootPath(versions, sizeof(versions), "runtime/versions");
    CreateDirectoryA(versions, NULL);
    if (GetFileAttributesA(dst) == INVALID_FILE_ATTRIBUTES) {
        if (!MoveFileExA(src, dst, 0)) {
            Q_snprintf(up.message, sizeof(up.message), "activation deferred: files are locked (%lu)", GetLastError());
            up.state = U_STAGED;
            remove(journal);
            Com_Printf("OpenTDM-X: %s; the update is installed at a later start.\n", up.message);
            return;
        }
        created = true;
    }
    // everything beyond hashes (catalog, menu, presets, runtime references)
    // is checked before current.json changes; nothing is registered meanwhile.
    // (The move above comes first: files in use defer, they never reject.)
    if (!OTX_HostValidateDir(dst, why, sizeof(why))) {
        char stage_dir[MAX_OSPATH], dl[MAX_OSPATH];
        if (!up_add_failed(staged_id) || ((created || strcmp(staged_id, c.active)) &&
            strcmp(staged_id, c.fallback) && !up_retire_generation(dst))) {
            up.state = U_ERROR;
            Q_strlcpy(up.message, "package rejection deferred", sizeof(up.message));
            return;
        }
        OTX_RootPath(stage_dir, sizeof(stage_dir), va("staging/%s", tx));
        up_rmtree(stage_dir);
        OTX_RootPath(dl, sizeof(dl), "downloads");
        up_rmtree(dl);
        remove(journal);
        up_forget_staged();
        up.state = U_ERROR;
        Q_snprintf(up.message, sizeof(up.message), "package %s rejected, the installed version is kept: %s", staged_id, why);
        Com_Printf("OpenTDM-X: %s.\n", up.message);
        return;
    }
    Q_snprintf(src, sizeof(src), "%s/manifest.json", dst);
    manifest = OJ_LoadFile(src, 8 << 20, err, sizeof(err));
    if (!manifest || strcmp(staged_id, OJ_GetStr(manifest, "package_id", "")) ||
        !up_verify_tree(dst, manifest, NULL, why, sizeof(why)) ||
        !up_write_current(staged_id, fallback, false, why, sizeof(why))) {
        bool retired = !created || up_retire_generation(dst);
        OJ_Free(manifest);
        if (retired)
            remove(journal);
        Q_snprintf(up.message, sizeof(up.message), "activation failed, previous version kept: %s", manifest ? why : err);
        Com_Printf("OpenTDM-X: %s.\n", up.message);
        up.state = U_ERROR;
        up_forget_staged();
        return;
    }
    Q_strlcpy(installed_version, OJ_GetStr(manifest, "version", staged_id), sizeof(installed_version));
    OJ_Free(manifest);
    remove(journal);
    {
        char stage_dir[MAX_OSPATH];
        OTX_RootPath(stage_dir, sizeof(stage_dir), va("staging/%s", tx));
        up_rmtree(stage_dir);
    }
    up_prune_versions(staged_id, fallback);
    {
        char dl[MAX_OSPATH];
        OTX_RootPath(dl, sizeof(dl), "downloads");
        up_rmtree(dl);
    }
    up_forget_staged();
    up_set("activated", staged_id, false);
    up.state = U_READY;
    Q_strlcpy(up.message, installed_version, sizeof(up.message));
    Com_Printf(OTX_RussianUI() ? "OpenTDM-X обновлён до %s. Можно запускать игру с ботами.\n" :
               "OpenTDM-X updated to %s. You can start a bot game.\n", installed_version);
#else
    char journal[MAX_OSPATH], why[256];
    char id[65], tx[sizeof("txn-XXXXXX")], version[128];
    const char *saved_id = up_get("staged_package", ""), *saved_tx = up_get("staged_tx", "");
    if (!up_id_ok(saved_id) || !up_tx_ok(saved_tx) || !OTX_RootPath(journal, sizeof(journal), "journal.json")) {
        up_report("cannot activate the prepared update", "invalid package, transaction or path");
        up_forget_staged();
        up_save(0);
        return true;
    }
    Q_strlcpy(id, saved_id, sizeof(id));
    Q_strlcpy(tx, saved_tx, sizeof(tx));
    Q_strlcpy(version, up_get("staged_version", id), sizeof(version));
    int staging = OTX_OpenRootDir("staging", 0);
    int lease = staging < 0 ? -1 : OTX_OpenDir(staging, tx, 0);
    if (lease < 0) {
        if (staging >= 0)
            up_close_preserving_errno(staging);
        if (errno == ENOENT) {
            up_forget_staged();
            up_save(0);
        } else {
            up_report("cannot open the activation transaction", strerror(errno));
        }
        return true;
    }
    int rc;
    do {
        rc = flock(lease, LOCK_EX | LOCK_NB);
    } while (rc < 0 && errno == EINTR);
    if (rc < 0) {
        int err = errno;
        close(lease);
        close(staging);
        if (err == EWOULDBLOCK)
            return false;
        up_report("cannot lock the activation transaction", strerror(err));
        return true;
    }
    close(*root_fd);
    int versions = -1;
    int package = OTX_OpenDir(lease, "package", 0);
    int stat_error = package < 0 ? errno : 0;
    int staged_seq = 0;
    if (package >= 0)
        staged_seq = up_verify_activation(package, id, why, sizeof(why));
    else if (stat_error == ENOTDIR || stat_error == ELOOP) {
        Q_strlcpy(why, "not a package directory", sizeof(why));
        stat_error = 0;
    }
    *root_fd = up_root_lock_startup(wait);
    if (*root_fd < 0)
        goto release;
    if (!up_recover_journal() || strcmp(tx, up_get("staged_tx", "")) ||
        strcmp(id, up_get("staged_package", "")))
        goto release;
    if (!up_same_dir(staging, tx, lease)) {
        up_report("activation deferred; the transaction changed", strerror(errno));
        goto release;
    }
    up_current_t c = up_read_current();
    int active_seq = up_current_seq(&c);
    if (active_seq < 0 || up_version_exists(c.fallback) < 0)
        goto release;
    if (stat_error && stat_error != ENOENT) {
        up_report("cannot inspect the prepared package", strerror(stat_error));
        goto release;
    }
    bool active = active_seq > 0 && !strcmp(c.active, id);
    bool rejected = up_blocked(up.saved, id);
    bool superseded = staged_seq > 0 && staged_seq <= active_seq;
    if (!up_activation_allowed(lease)) {
        Q_strlcpy(why, "update source or channel changed, check again", sizeof(why));
        staged_seq = 0;
    }
    if (active || rejected || !staged_seq || superseded) {
        if (!up_move_to_cleanup(staging, tx, "stage")) {
            up_report("cannot discard the prepared update", strerror(errno));
            goto release;
        }
        up_forget_staged();
        if (active)
            up_set("activated", id, false);
        else if (superseded)
            up_report("prepared package skipped", "an equal or newer release is already active");
        else if (rejected || !stat_error)
            up_report("prepared package rejected", rejected ? "package has already failed" : why);
        up_save(0);
        goto release;
    }
    bool keep_active = c.verified && active_seq > 0;
    const char *fallback = keep_active ? c.active : c.fallback;
    int fallback_seq = keep_active ? active_seq : up_version_seq(fallback);
    if (fallback_seq < 0)
        goto release;
    if (!strcmp(fallback, id) || !fallback_seq)
        fallback = NULL;
    versions = up_open_runtime_dir("versions", true);
    if (versions < 0) {
        up_report("cannot open the activation destination", strerror(errno));
        goto release;
    }
    struct stat st;
    if (!fstatat(versions, id, &st, AT_SYMLINK_NOFOLLOW) || errno != ENOENT) {
        up_report("activation deferred", "destination generation already exists or is inaccessible");
        goto release;
    }
    if (!up_same_dir(lease, "package", package)) {
        up_report("activation deferred; the prepared package changed", strerror(errno));
        goto release;
    }
    // Recovery can see the same active ID before and after the move.
    if (!active_seq && c.verified && !strcmp(c.active, id) &&
        !up_write_current(c.active, c.fallback, false, why, sizeof(why))) {
        up_report("activation deferred; cannot reset generation verification", why);
        goto release;
    }
    up.state = U_ACTIVATING;
    if (!up_journal(journal, "moving", tx, id, c.active))
        goto release;
    OTX_UpdateTestPause();
    if (!up_activation_allowed(lease))
        goto revoked;
    if (!up_same_dir(lease, "package", package) || up_rename_noreplace(lease, "package", versions, id)) {
        up_report("cannot move the prepared package", strerror(errno));
        if (unlink(journal))
            up_report("cannot remove activation journal", strerror(errno));
        goto release;
    }
    OTX_UpdateTestPause();
    int commit_lock = up_commit_lock(lease, true);
    if (commit_lock < 0) {
        up_report("cannot lock the activation commit", strerror(errno));
        up_recover_journal();
        goto release;
    }
    if (!up_activation_allowed(lease)) {
        close(commit_lock);
        goto revoked;
    }
    bool committed = up_write_current(id, fallback, false, why, sizeof(why));
    close(commit_lock);
    if (!committed) {
        up_report("activation failed, previous generation kept", why);
        up_recover_journal();
        goto release;
    }
    OTX_UpdateTestPause();
    if (!up_recover_journal())
        goto release;
    up.state = U_READY;
    Q_strlcpy(up.message, version, sizeof(up.message));
    Com_Printf("OpenTDM-X updated to %s.\n", version);
    goto release;
revoked:
    up_report("update source or channel changed", "check again");
    up_recover_journal();
release:
    if (versions >= 0)
        close(versions);
    if (package >= 0)
        close(package);
    close(lease);
    close(staging);
    return true;
#endif
}

// An interrupted activation never leaves a half-installed generation current.
#ifdef _WIN32
static bool up_recover_journal(void)
{
    char journal[MAX_OSPATH], err[64];
    oj_node_t *j;
    up_current_t c;
    OTX_RootPath(journal, sizeof(journal), "journal.json");
    if (!OTX_ReadRecord(journal, 65536, &j, err, sizeof(err)))
        return false;
    if (!j)
        return true;
    c = up_read_current();
    const char *to = OJ_GetStr(j, "to", "");
    if (c.unreadable || !up_id_ok(to)) {
        OJ_Free(j);
        return false;
    }
    if (strcmp(c.active, to) && strcmp(c.fallback, to)) {
        char dst[MAX_OSPATH];
        OTX_RootPath(dst, sizeof(dst), va("runtime/versions/%s", to));
        if (!up_retire_generation(dst)) {
            OJ_Free(j);
            return false;
        }
        // the moved files were the prepared update: prepare it again from
        // the kept download on the next check
        up_forget_staged();
        Com_Printf("OpenTDM-X: an interrupted update was rolled back.\n");
    }
    OJ_Free(j);
    return remove(journal) == 0;
}
#else
static bool up_recover_journal(void)
{
    char journal[MAX_OSPATH], err[128];
    struct stat st;
    if (!OTX_RootPath(journal, sizeof(journal), "journal.json"))
        return false;
    if (lstat(journal, &st)) {
        if (errno == ENOENT)
            return true;
        up_report("cannot read activation journal", strerror(errno));
        return false;
    }
    oj_node_t *j = OJ_LoadFile(journal, 65536, err, sizeof(err));
    const char *to = OJ_GetStr(j, "to", ""), *tx = OJ_GetStr(j, "tx", ""), *from = OJ_GetStr(j, "from", "");
    const char *state = OJ_GetStr(j, "state", "");
    bool rollback = !strcmp(state, "rollback");
    bool ok = false;
    int staging = -1;
    if (!j || !up_id_ok(to) || (rollback ? !up_id_ok(from) || !strcmp(to, from) :
        strcmp(state, "moving") || !up_tx_ok(tx) || (*from && !up_id_ok(from)))) {
        up_report("cannot read activation journal", j ? "invalid generation or transaction" : err);
        goto done;
    }
    up_current_t c = up_read_current();
    int active_seq = up_current_seq(&c);
    if (active_seq < 0)
        goto done;
    if (up_version_exists(c.fallback) < 0)
        goto done;
    bool committed = !strcmp(c.active, to);
    if (!committed && strcmp(c.active, from)) {
        up_report("cannot recover the update journal", "current.json does not match the recorded generations");
        goto done;
    }
    bool missing_activation = !rollback && committed && !active_seq;
    if (missing_activation) {
        up_report("cannot recover the activation", "published generation is unavailable");
        int fallback_seq = up_version_seq(c.fallback);
        if (fallback_seq < 0)
            goto done;
        if (fallback_seq > 0) {
            up_return_to_fallback(&c, "is unavailable");
            goto done; // Activation failed even if the fallback was restored.
        }
    }
    if (rollback) {
        int seq = committed ? active_seq : up_version_seq(to);
        if (seq < 0)
            goto done;
        if (!seq || (committed ? !c.verified : strcmp(c.fallback, to))) {
            up_report("cannot recover the rollback", "working generation is unavailable");
            goto done;
        }
        if (!committed && !up_restore_fallback(to, from, NULL))
            goto done;
        if (!up_add_failed(from))
            goto done;
    } else {
        staging = OTX_OpenRootDir("staging", 0);
        int staging_error = staging < 0 ? errno : 0;
        if (staging_error && staging_error != ENOENT) {
            up_report("cannot open the activation transaction", strerror(staging_error));
            goto done;
        }
        if (!committed && strcmp(c.fallback, to)) {
            int exists = up_version_exists(to);
            if (exists < 0)
                goto done;
            if (exists) {
                int source_error = staging_error;
                if (staging >= 0) {
                    int stage = OTX_OpenDir(staging, tx, 0);
                    if (stage < 0) {
                        source_error = errno;
                    } else {
                        if (fstatat(stage, "package", &st, AT_SYMLINK_NOFOLLOW))
                            source_error = errno;
                        close(stage);
                    }
                }
                // A source still in staging means the move never installed the destination.
                if (source_error == ENOENT)
                    source_error = up_retire_generation(to) ? 0 : errno;
                if (source_error) {
                    up_report("cannot recover the interrupted generation", strerror(source_error));
                    goto done;
                }
            }
        }
        if (staging >= 0 && !up_move_to_cleanup(staging, tx, "stage")) {
            up_report("cannot clean the activation transaction", strerror(errno));
            goto done;
        }
        if (!strcmp(up_get("staged_tx", ""), tx))
            up_forget_staged();
        if (committed && !missing_activation)
            up_set("activated", to, false);
        if (!up_save(0))
            goto done;
    }
    if (unlink(journal)) {
        up_report("cannot remove activation journal", strerror(errno));
        goto done;
    }
    if (!rollback && !committed)
        Com_Printf("OpenTDM-X: an interrupted update was rolled back.\n");
    ok = !missing_activation;
done:
    if (staging >= 0)
        close(staging);
    OJ_Free(j);
    return ok;
}
#endif

#ifdef _WIN32
static bool up_handshake(const char *id, bool ok, const char *reason)
{
    up_current_t c = up_read_current();
    char why[128];
    if (c.unreadable)
        return false;
    if (!c.present || c.verified || strcmp(c.active, id))
        return true;
    if (ok)
        return up_write_current(c.active, c.fallback, true, why, sizeof(why));
    if (up_return_to_fallback(&c, reason)) {
        OTX_SessionStop();
        OTX_HostReload();
        up_prune_versions(c.fallback, NULL);
    } else {
        up.state = U_ERROR;
        Q_snprintf(up.message, sizeof(up.message), "%s did not start; no earlier working version to return to", c.active);
        Com_Printf("OpenTDM-X: %s (%s).\n", up.message, reason);
        return !*c.fallback && up_add_failed(id);
    }
    return true;
}

bool OTX_UpdateHandshakeResult(const char *id, bool ok, const char *reason)
{
    if (!up_acquire())
        return false;
    bool saved = up_handshake(id, ok, reason);
    up_release();
    return saved;
}
#else
otx_handshake_result_t OTX_UpdateHandshakeResult(const char *generation, bool ok)
{
    int fd = up_root_lock();
    if (fd < 0) {
        if (errno == EWOULDBLOCK) {
            Q_strlcpy(up.pending_generation, generation, sizeof(up.pending_generation));
            up.pending_handshake_ok = ok;
            return OTX_HANDSHAKE_BUSY;
        }
        up_report("cannot lock the bot directory", strerror(errno));
        return OTX_HANDSHAKE_STORAGE_ERROR;
    }
    if (!strcmp(up.pending_generation, generation))
        up.pending_generation[0] = 0;
    up_current_t c = up_read_current();
    char why[128];
    bool reload = false;
    otx_handshake_result_t result = OTX_HANDSHAKE_STORAGE_ERROR;
    if (c.unreadable)
        goto done;
    result = OTX_HANDSHAKE_STALE;
    if (!c.present || strcmp(c.active, generation))
        goto done;
    if (c.verified) {
        result = OTX_HANDSHAKE_CONFIRMED;
        goto done;
    }

    result = OTX_HANDSHAKE_STORAGE_ERROR;
    if (!up_recover_journal())
        goto done;
    c = up_read_current();
    if (c.unreadable)
        goto done;
    if (!c.present || strcmp(c.active, generation)) {
        result = OTX_HANDSHAKE_STALE;
    } else if (c.verified) {
        result = OTX_HANDSHAKE_CONFIRMED;
    } else if (ok) {
        if (up_write_current(c.active, c.fallback, true, why, sizeof(why)))
            result = OTX_HANDSHAKE_SAVED;
        else
            up_report("cannot confirm the generation", why);
    } else {
        if (otx.loaded && !strcmp(otx.package_id, generation)) {
            OTX_HostUnload();
            reload = true;
        }
        if (up_return_to_fallback(&c, "did not start")) {
            result = OTX_HANDSHAKE_SAVED;
            reload = true;
        }
    }
done:
    close(fd);
    if (reload) {
        if (result == OTX_HANDSHAKE_SAVED)
            OTX_SessionStop();
        OTX_HostReload();
    }
    return result;
}

static otx_handshake_result_t up_retry_handshake(void)
{
    char generation[sizeof(up.pending_generation)];
    Q_strlcpy(generation, up.pending_generation, sizeof(generation));
    up.pending_generation[0] = 0;
    return OTX_UpdateHandshakeResult(generation, up.pending_handshake_ok);
}
#endif

// The active generation cannot be loaded (damaged after its activation):
// the last working one is made active again; the host then reloads.
bool OTX_UpdateRecoverLoadFailure(const char *why)
{
#ifndef _WIN32
    char generation[65];
    const char *path = strrchr(otx.dir, '/');
    if (!path || Q_strlcpy(generation, path + 1, sizeof(generation)) >= sizeof(generation) ||
        !OTX_StateWritable())
        return false;
    int fd = up_root_lock();
    if (fd < 0)
        return false;
    if (up_active_seq() < 0 || !up_recover_journal()) {
        close(fd);
        return false;
    }
#endif
    up_current_t c = up_read_current();
    char what[256];
#ifdef _WIN32
    if (!c.present || !OTX_StateWritable())
        return false;
    Q_snprintf(what, sizeof(what), "could not be loaded (%s)", why);
    if (!up_acquire())
        return false;
    c = up_read_current();
    bool ok = c.present && up_return_to_fallback(&c, what);
    if (ok)
        up_prune_versions(c.fallback, NULL);
    up_release();
    return ok;
#else
    bool rolled_back = false;
    if (c.present && !strcmp(c.active, generation)) {
        Q_snprintf(what, sizeof(what), "could not be loaded (%s)", why);
        rolled_back = up_return_to_fallback(&c, what);
        if (rolled_back)
            up_prune_versions(c.fallback, NULL);
    }
    close(fd);
    if (rolled_back)
        up_sweep_cleanup();
    return rolled_back;
#endif
}

// ---------------------------------------------------------------- restart

static void up_relaunch(void)
{
#ifdef _WIN32
    WCHAR exe[MAX_PATH], *line = GetCommandLineW(), *args = line, cmd[8192];
    STARTUPINFOW si = { sizeof(si) };
    PROCESS_INFORMATION pi;
    if (!GetModuleFileNameW(NULL, exe, MAX_PATH))
        return;
    // skip the program token of the original command line, keep its arguments
    if (*args == L'"') {
        args = wcschr(args + 1, L'"');
        args = args ? args + 1 : line + wcslen(line);
    } else {
        while (*args && *args != L' ' && *args != L'\t')
            args++;
    }
    _snwprintf(cmd, q_countof(cmd) - 1, L"\"%ls\" -q2prox-wait-pid %lu%ls", exe, GetCurrentProcessId(), args);
    cmd[q_countof(cmd) - 1] = 0;
    WCHAR cwd[MAX_PATH];
    GetCurrentDirectoryW(MAX_PATH, cwd);
    if (CreateProcessW(exe, cmd, NULL, NULL, FALSE, 0, NULL, cwd, &si, &pi)) {
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        Cbuf_AddText(&cmd_buffer, "quit\n");
    } else {
        Q_snprintf(up.message, sizeof(up.message), "cannot restart Q2PRO-X (%lu)", GetLastError());
    }
#elif defined(__linux__) && USE_OTX_LOCAL
    Sys_SetUpdateRestart(true);
    Com_Quit(NULL, ERR_DISCONNECT);
    Sys_SetUpdateRestart(false);
#endif
}

#ifndef _WIN32
static bool up_restart_source_changed(void)
{
    return OTX_UpdateStaged() &&
        (up.initial_source_truncated || strcmp(up.initial_source, up_source()));
}

static void up_restart_source_warning(void)
{
    Com_Printf("OpenTDM-X: %s.\n", otx_ustr(OTX_RussianUI(),
               "start with the same source to install the prepared update",
               "для установки подготовленного обновления запусти игру с тем же источником"));
    UI_OTXInvalidate();
}
#endif

void OTX_UpdateRestart(void)
{
#ifndef _WIN32
    int fd = up_root_lock();
    if (fd < 0) {
        up_report("cannot check the prepared update before restarting", strerror(errno));
        UI_OTXInvalidate();
        return;
    }
    close(fd);
#endif
    if (!OTX_UpdateCanRestart()) {
        UI_OTXInvalidate();
        return;
    }
#ifndef _WIN32
    if (up_restart_source_changed()) {
        up_restart_source_warning();
        return;
    }
#endif
    up.restart_requested = true;
    if (OTX_SessionOwnedProcessRunning())
        OTX_SessionStop();
}

// ---------------------------------------------------------------- schedule

// The interval a check belongs to, or false when no check is due now.
static bool up_interval(time_t now, char *key, size_t size, int *minutes_left)
{
    struct tm lt = *localtime(&now);
    otx_schedule_t s = {
        .start = OTX_ScheduleMinutes(cl_otx_update_window_start->string, 600),
        .end = OTX_ScheduleMinutes(cl_otx_update_window_end->string, 1080),
        .frequency = cl_otx_update_frequency->integer,
        .weekdays = cl_otx_update_weekdays->integer,
        .every_days = cl_otx_update_every_days->integer,
    };
    return OTX_ScheduleInterval(&s, &lt, key, size, minutes_left);
}

static bool up_checked_or_deferred(const char *key, time_t now)
{
#ifndef _WIN32
    if (!up_selected(up_get("last_selection", "")))
        return false;
#endif
    return now < (time_t)atoll(up_get("backoff_until", "0")) || !strcmp(up_get("last_due_key", ""), key);
}

static void up_schedule(void)
{
    static unsigned last;
    unsigned now_ms = Sys_Milliseconds();
    char key[24];
    int left;
    time_t now = time(NULL);
    if (now_ms - last < 15000 || !otx.root[0] || up_busy() || cl_otx_update_mode->integer != 1)
        return;
    last = now_ms;
    if (!up_interval(now, key, sizeof(key), &left) || up_checked_or_deferred(key, now))
        return;
    if (strcmp(up.due_key, key)) {
        // first time eligible in this interval: bounded jitter, never a burst
        int span = OTX_ScheduleJitterSpan(left);
        Q_strlcpy(up.due_key, key, sizeof(up.due_key));
        up.due_at = now_ms + 1000u * (unsigned)(30 + (rand() % span));
        return;
    }
    if ((int)(now_ms - up.due_at) < 0)
        return;
    up.check_flags = 0;
    up_start(JOB_CHECK);
}

// ---------------------------------------------------------------- frame / public

static void up_finish(void)
{
#ifdef _WIN32
    char path[MAX_OSPATH], why[128], err[64];
#else
    char err[64];
#endif
    job_t job = up.job;
#ifdef _WIN32
    WaitForSingleObject(up.thread, INFINITE);
    CloseHandle(up.thread);
    up.thread = NULL;
#else
    int fd = -1, lock_error = 0;
    if (!up_selected(up.selection))
        up_selection_changed(NULL);
    if (!InterlockedCompareExchange(&up.cancel, 0, 0) &&
        (job == JOB_CHECK || up.result_state == U_STAGED)) {
        fd = up_root_lock();
        if (fd < 0 && errno == EWOULDBLOCK)
            return; // finished worker; publish on a later frame
        if (fd < 0)
            lock_error = errno;
    }
    int slow_ms = up.input.slow_ms;
    int checked_seq = up.input.release_seq;
    pthread_join(up.thread, NULL);
    up_free_input();
    if (!up.selection[0]) {
        up.job = JOB_NONE;
        up_release_stage(false);
        up_report("update source or channel changed", "check again");
        UI_OTXInvalidate();
        return;
    }
    if (InterlockedCompareExchange(&up.cancel, 0, 0))
        up_result(U_CANCELLED, "cancelled");
#endif
    up.job = JOB_NONE;
    up.state = up.result_state;
    Q_strlcpy(up.message, up.result_message, sizeof(up.message));
    if (job == JOB_CHECK) {
        time_t now = time(NULL);
#ifdef _WIN32
        if (up.result_list && OTX_RootPath(path, sizeof(path), "cache")) {
            FILE *f;
            CreateDirectoryA(path, NULL);
            OTX_RootPath(path, sizeof(path), "cache/releases.json");
            if ((f = fopen(path, "wb"))) {
                fwrite(up.result_list, 1, strlen(up.result_list), f);
                fclose(f);
                if (up.result_etag)
                    up_set("etag", up.result_etag, false);
            }
        }
        free(up.result_list);
        free(up.result_etag);
        up.result_list = up.result_etag = NULL;
#else
        if (up.result_rejections[0])
            Com_Printf("%s", up.result_rejections);
        if (lock_error)
            up_report("cannot lock the bot directory", strerror(lock_error));
        if (fd >= 0) {
            if (strcmp(up.selection, up_get("last_selection", ""))) {
                up_set("last_selection", up.selection, false);
                up_set("last_due_key", NULL, false);
                up_set("fail_count", "0", true);
            }
#endif
        if (up.state == U_CHECK_FAILED) {
            int fails = atoi(up_get("fail_count", "0")) + 1;
            int delay = up.result_retry_after > 0 ? up.result_retry_after : Q_clip(300 << Q_clip(fails, 0, 5), 300, 7200);
            up_set("fail_count", va("%d", fails), true);
            up_set("backoff_until", va("%lld", (long long)now + delay), true);
        } else if (up.state != U_CANCELLED) {
            up_set("fail_count", "0", true);
            up_set("backoff_until", "0", true);
            up_set("last_success", va("%lld", (long long)now), true);
            if (!(up.check_flags & CHECK_MANUAL) && up.due_key[0])
                up_set("last_due_key", up.due_key, false);
        }
#ifndef _WIN32
            if (up.state != U_CANCELLED)
                up_save(0);
            if (up.state == U_AVAILABLE && up_active_seq() != checked_seq)
                up_report("installed generation changed", "check again");
            close(fd);
        }
#endif
        OJ_Free(up.candidate);
        up.candidate = NULL;
        if (up.state == U_AVAILABLE && up.result_descriptor) {
            up.candidate = OJ_Parse(up.result_descriptor, strlen(up.result_descriptor), err, sizeof(err));
            if (!up.candidate || up_blocked(up.saved, OJ_GetStr(up.candidate, "package_id", ""))) {
                OJ_Free(up.candidate);
                up.candidate = NULL;
                up.state = U_NO_RELEASE;
#ifdef _WIN32
                up_release();
#endif
                UI_OTXInvalidate();
                return;
            }
            Q_strlcpy(up.archive_url, up.result_archive_url, sizeof(up.archive_url));
            Q_strlcpy(up.tag, up.result_tag, sizeof(up.tag));
            if (!(up.check_flags & CHECK_INSTALL))
                Com_Printf(OTX_RussianUI() ? "OpenTDM-X: доступна версия %s. Загрузка — в меню обновлений ботов.\n" :
                           "OpenTDM-X: version %s is available. Download it in the bot updates menu.\n",
                           OJ_GetStr(up.candidate, "version", "?"));
            if (((up.check_flags & CHECK_INSTALL) || cl_otx_update_auto_download->integer) && !OTX_UpdateStaged())
                OTX_UpdateDownload();
        }
#ifndef _WIN32
        else {
            char status[512];
            OTX_UpdateStateText(status, sizeof(status));
            Com_Printf("OpenTDM-X: %s.\n", status);
        }
#endif
    } else if (job == JOB_DOWNLOAD) {
#ifdef _WIN32
        if (up.state == U_STAGED && !up_blocked(up.saved, OJ_GetStr(up.candidate, "package_id", ""))) {
            up_set("staged_package", OJ_GetStr(up.candidate, "package_id", ""), false);
            up_set("staged_tx", up.staged_tx, false);
            up_set("staged_version", OJ_GetStr(up.candidate, "version", ""), false);
            Com_Printf(OTX_RussianUI() ? "OpenTDM-X: обновление %s скачано и проверено. Перезапусти Q2PRO-X для установки.\n" :
                       "OpenTDM-X: update %s downloaded and verified. Restart Q2PRO-X to install it.\n",
                       OJ_GetStr(up.candidate, "version", "?"));
        } else {
#else
        bool keep = false;
        if (up.state == U_STAGED) {
            const char *id = OJ_GetStr(up.candidate, "package_id", "");
            if (lock_error)
                up_report("cannot lock the bot directory", strerror(lock_error));
            else if (up_recover_journal()) {
                int seq = up_active_seq();
                if (seq < 0) {
                    // The reader reported the error.
                } else if (up_blocked(up.saved, id)) {
                    up_report("cannot publish the download", "package has already failed");
                } else if (OTX_UpdateStaged()) {
                    Com_Printf("OpenTDM-X: update %s was already prepared.\n", up_get("staged_version", "?"));
                } else if (*up_get("staged_package", "") && strcmp(up.replacing_tx, up_get("staged_tx", ""))) {
                    up_report("cannot prepare the update", "another update was prepared; check again");
                } else if (seq >= OJ_GetInt(up.candidate, "release_seq", 0)) {
                    up.state = U_UP_TO_DATE;
                } else {
                    int staging = OTX_OpenRootDir("staging", 0);
                    if (staging < 0 || !up_same_dir(staging, up.staged_tx, up.stage_fd) ||
                        up_rename_noreplace(up.stage_fd, "archive.zip.part", up.stage_fd, "archive.zip")) {
                        up_report("cannot publish the download", strerror(errno));
                        if (staging >= 0)
                            close(staging);
                        goto release_download;
                    }
                    close(staging);
                    up_set("staged_package", id, false);
                    up_set("staged_tx", up.staged_tx, false);
                    up_set("staged_version", OJ_GetStr(up.candidate, "version", ""), false);
                    up_set("staged_selection", up.selection, false);
                    up_set("staged_channel", OJ_GetStr(up.candidate, "channel", ""), false);
                    up_set("staged_seq", va("%d", OJ_GetInt(up.candidate, "release_seq", 0)), true);
                    keep = up_save(slow_ms);
                    if (!keep) {
                        OJ_Free(up.saved);
                        up.saved = up_load_saved();
                    } else {
                        Com_Printf("OpenTDM-X: update %s downloaded and verified. Restart Q2PRO-X to install it.\n",
                                   up_get("staged_version", "?"));
                    }
                }
            }
        }
release_download:
        if (fd >= 0)
            close(fd);
        up_release_stage(keep);
        if (up.state != U_STAGED) {
#endif
            char status[512];
            OTX_UpdateStateText(status, sizeof(status));
            Com_Printf("OpenTDM-X: %s.\n", status);
        }
    }
#ifdef _WIN32
    (void)why;
    up_release();
#endif
    UI_OTXInvalidate();
}

void OTX_UpdateFrame(void)
{
#ifdef _WIN32
    if (up_busy() && InterlockedCompareExchange(&up.done, 0, 0))
#else
    if (up.revoke_pending)
        up_record_revocation(false);
    if (up.pending_generation[0])
        up_retry_handshake();
    if (up.job != JOB_NONE && up_worker_done())
#endif
        up_finish();
#ifndef _WIN32
    if (up.pending_job != JOB_NONE && up.job == JOB_NONE)
        up_start(up.pending_job);
#endif
    if (up.auto_download_requested && !up_busy()) {
        up.auto_download_requested = false;
        if (cl_otx_update_auto_download->integer && OTX_UpdateAvailable())
            OTX_UpdateDownload();
    }
    if (up.restart_requested && !OTX_SessionOwnedProcessRunning() && !up_busy()) {
        up.restart_requested = false;
#ifndef _WIN32
        int fd = up_root_lock();
        if (fd < 0) {
            up_report("cannot check the prepared update before restarting", strerror(errno));
            UI_OTXInvalidate();
            return;
        }
        close(fd);
        if (!OTX_UpdateCanRestart()) {
            UI_OTXInvalidate();
            return;
        }
        if (up_restart_source_changed()) {
            up_restart_source_warning();
            return;
        }
#endif
        up_relaunch();
    }
    up_schedule();
}

void OTX_UpdateCheckNow(bool manual)
{
    if (up_busy() || !otx.root[0] || !OTX_StateWritable())
        return;
    up.check_flags = manual ? CHECK_MANUAL : 0;
    up_start(JOB_CHECK);
}

#if defined(__linux__) && USE_OTX_LOCAL
void OTX_InstallBots(void)
{
    if (otx.loaded || !otx.root[0] || !OTX_StateWritable() || OTX_UpdateStaged())
        return;
    if (OTX_UpdateAvailable()) {
        OTX_UpdateDownload();
        return;
    }
    if (!up_busy())
        OTX_UpdateCheckNow(true);
    // Join an existing check without changing whether it counts for the schedule.
    if (up.pending_job == JOB_CHECK || (up.job == JOB_CHECK && !InterlockedCompareExchange(&up.cancel, 0, 0)))
        up.check_flags |= CHECK_INSTALL;
}
#endif

void OTX_UpdateDownload(void)
{
    // the worker reads the descriptor text kept from the last check
    if (up_busy())
        return;
    if (OTX_UpdateStaged()) {
        char status[512];
        OTX_UpdateStateText(status, sizeof(status));
        Com_Printf("OpenTDM-X: %s.\n", status);
        return;
    }
    const char *why = !OTX_StateWritable() ?
        otx_ustr(OTX_RussianUI(), "this read-only launch cannot update bots", "в этом запуске запрещено изменение файлов ботов") :
        (!up.candidate || !up.result_descriptor) ?
        otx_ustr(OTX_RussianUI(), "check for an update first", "сначала проверь наличие обновления") : NULL;
    if (why) {
        up.state = U_ERROR;
        Q_strlcpy(up.message, why, sizeof(up.message));
        Com_Printf("OpenTDM-X: %s.\n", why);
        UI_OTXInvalidate();
        return;
    }
    up.auto_download_requested = false;
    up_start(JOB_DOWNLOAD);
#ifndef _WIN32
    if (up.pending_job != JOB_NONE) {
        Com_Printf("OpenTDM-X: waiting for the bot directory lock before downloading.\n");
        return;
    }
#endif
    if (up_busy())
        Com_Printf(OTX_RussianUI() ? "OpenTDM-X: начата загрузка %s. Игру можно продолжать.\n" :
               "OpenTDM-X: downloading %s. You can continue playing.\n", OJ_GetStr(up.candidate, "version", "?"));
    else
        Com_Printf("OpenTDM-X: %s.\n", up.message);
}

void OTX_UpdateCancel(void)
{
#ifndef _WIN32
    if (up.pending_job != JOB_NONE) {
        up.pending_job = JOB_NONE;
        up.state = U_CANCELLED;
        UI_OTXInvalidate();
    }
#endif
    if (up_busy())
        InterlockedExchange(&up.cancel, 1);
}

bool OTX_UpdateAvailable(void)
{
    return !up_busy() && up.candidate && up.result_descriptor && !OTX_UpdateStaged() && OTX_StateWritable() &&
        (up.state == U_AVAILABLE || up.state == U_CANCELLED || up.state == U_ERROR);
}

float OTX_UpdateProgress(void)
{
    return up.job == JOB_DOWNLOAD && up.total > 0 && up.progress >= 0 ?
        Q_clipf((float)((double)up.progress / (double)up.total), 0, 1) : -1;
}

bool OTX_UpdateCanRestart(void)
{
#ifndef _WIN32
    const char *selection = up_get("staged_selection", "");
    bool own_revoked = *up.staged_tx && !strcmp(up.staged_tx, up_get("staged_tx", "")) &&
        (up.revoke_pending || !*selection);
    return *up_get("staged_package", "") && (own_revoked || up_selected(selection));
#else
    return *up_get("staged_package", "") != 0;
#endif
}

bool OTX_UpdateStaged(void)
{
#ifndef _WIN32
    if (up.revoke_pending || !up_selected(up_get("staged_selection", "")))
        return false;
#endif
    return OTX_UpdateCanRestart();
}

bool OTX_UpdateBusy(void)
{
    return up_busy();
}

void OTX_UpdateStateText(char *out, size_t size)
{
    bool ru = OTX_RussianUI();
    const char *cand = OJ_GetStr(up.candidate, "version", "?");
#ifndef _WIN32
    if (up.pending_job != JOB_NONE) {
        Q_strlcpy(out, otx_ustr(ru, "waiting for the bot directory lock...", "ожидание блокировки каталога ботов..."), size);
        return;
    }
#endif
    if (OTX_UpdateStaged() && !up_busy() && up.state != U_ACTIVATING) {
#ifndef _WIN32
        if (up_restart_source_changed()) {
            Q_strlcpy(out, otx_ustr(ru, "start with the same source to install the prepared update",
                                   "для установки обновления запусти игру с тем же источником"), size);
            return;
        }
#endif
        Q_snprintf(out, size, ru ? "обновление %s подготовлено; нужен перезапуск Q2PRO-X" :
                   "update %s is ready; restart Q2PRO-X to install", up_get("staged_version", "?"));
        return;
    }
    switch (up.state) {
    case U_CHECKING:
        Q_strlcpy(out, otx_ustr(ru, "checking...", "проверка..."), size);
        return;
    case U_DOWNLOADING:
        if (up.progress == -2)
            Q_strlcpy(out, otx_ustr(ru, "unpacking...", "распаковка..."), size);
        else if (up.progress < 0)
            Q_strlcpy(out, otx_ustr(ru, "checking the package...", "проверка пакета..."), size);
        else if (up.total > 0)
            Q_snprintf(out, size, ru ? "загрузка %d%%" : "downloading %d%%", (int)(up.progress * 100 / up.total));
        else
            Q_strlcpy(out, otx_ustr(ru, "downloading...", "загрузка..."), size);
        return;
    case U_VALIDATING:
        Q_strlcpy(out, otx_ustr(ru, "checking the package...", "проверка пакета..."), size);
        return;
    case U_AVAILABLE:
        Q_snprintf(out, size, ru ? "доступна версия %s" : "version %s is available", cand);
        return;
    case U_UP_TO_DATE:
        Q_strlcpy(out, otx_ustr(ru, "up to date", "установлена последняя версия"), size);
        return;
    case U_NEWER_LOCAL:
        Q_strlcpy(out, otx_ustr(ru, "installed version is newer than the published one",
                                "установлена более новая версия, чем опубликованная"), size);
        return;
    case U_NO_RELEASE:
        Q_strlcpy(out, otx_ustr(ru, "no compatible release published yet", "совместимых выпусков пока нет"), size);
        return;
    case U_CHECK_FAILED:
        Q_snprintf(out, size, ru ? "не удалось проверить: %s" : "could not check: %s", up.message);
        return;
    case U_CANCELLED:
        Q_strlcpy(out, otx_ustr(ru, "cancelled", "отменено"), size);
        return;
    case U_ERROR:
        Q_snprintf(out, size, ru ? "ошибка: %s" : "error: %s", up.message);
        return;
    case U_ROLLED_BACK:
        Q_snprintf(out, size, ru ? "%s не запустилась, возвращена прежняя версия" :
                   "%s did not start; the previous version is back", up.message);
        return;
    case U_READY:
        Q_snprintf(out, size, ru ? "обновлено до %s" : "updated to %s", otx.version ? otx.version : up.message);
        return;
    case U_ACTIVATING:
        Q_strlcpy(out, otx_ustr(ru, "installing...", "установка..."), size);
        return;
    default:
        break;
    }
    if (OTX_UpdateStaged()) {
        Q_snprintf(out, size, ru ? "версия %s готова: установится после перезапуска" :
                   "version %s is ready: installs on restart", up_get("staged_version", "?"));
        return;
    }
    Q_strlcpy(out, otx_ustr(ru, "not checked yet", "ещё не проверялось"), size);
}

void OTX_UpdateNextCheckText(char *out, size_t size)
{
    bool ru = OTX_RussianUI();
    char key[24];
    int left;
    time_t now = time(NULL), t;
    if (cl_otx_update_mode->integer != 1) {
        Q_strlcpy(out, otx_ustr(ru, "manual only", "только вручную"), size);
        return;
    }
    // first eligible minute in the next 8 days that is not already checked
    for (t = (now / 900 + 1) * 900; t < now + 8 * 86400; t += 900) {
        if (up_interval(t, key, sizeof(key), &left) && !up_checked_or_deferred(key, t)) {
            struct tm lt = *localtime(&t);
            if (t <= now + 60)
                Q_strlcpy(out, otx_ustr(ru, "soon", "скоро"), size);
            else
                strftime(out, size, ru ? "%d.%m %H:%M" : "%Y-%m-%d %H:%M", &lt);
            return;
        }
    }
    Q_strlcpy(out, otx_ustr(ru, "no day selected", "не выбран ни один день"), size);
}

static void OTX_UpdateCheck_f(void)
{
    if (Cmd_From() == FROM_STUFFTEXT)
        return;
    OTX_UpdateCheckNow(true);
}

static void OTX_UpdateDownload_f(void)
{
    if (Cmd_From() == FROM_STUFFTEXT)
        return;
    OTX_UpdateDownload();
}

// $otx_update_busy: 1 while a check or download is waiting or running
static size_t OTX_UpdateBusy_m(char *buffer, size_t size)
{
    return Q_scnprintf(buffer, size, "%d", up_busy() ? 1 : 0);
}

// $otx_update_phase: idle, waiting, checking, downloading, unpacking or verifying
static size_t OTX_UpdatePhase_m(char *buffer, size_t size)
{
#ifndef _WIN32
    if (up.pending_job != JOB_NONE)
        return Q_strlcpy(buffer, "waiting", size);
#endif
    return Q_strlcpy(buffer, up.job == JOB_CHECK ? "checking" : up.job != JOB_DOWNLOAD ? "idle" :
                     up.progress == -2 ? "unpacking" : up.progress < 0 ? "verifying" : "downloading", size);
}

static void OTX_UpdateCancel_f(void)
{
    if (Cmd_From() == FROM_STUFFTEXT)
        return;
    OTX_UpdateCancel();
}

#if defined(__linux__) && USE_OTX_LOCAL
// Exercise the menu action in a no-window test with a loopback source.
static void OTX_UpdateTestRestart_f(void)
{
    if (Cmd_From() != FROM_STUFFTEXT && up_loopback_source(up_source()))
        OTX_UpdateRestart();
}
#endif

// A distribution carries immutable input, never current.json or user state.
// First install uses the same validation/transaction as downloaded updates.
#ifdef _WIN32
static void up_install_bundle(void)
{
    char current[MAX_OSPATH], path[MAX_OSPATH], archive[MAX_OSPATH], stage[MAX_OSPATH];
    char tx[96], parent[MAX_OSPATH] = "", why[256] = "", hex[65];
    oj_node_t *desc = NULL, *manifest = NULL;
    int64_t bytes;
    DWORD error;

    if (OTX_UpdateStaged() || !OTX_RootPath(current, sizeof(current), "current.json"))
        return;
    if (GetFileAttributesA(current) != INVALID_FILE_ATTRIBUTES)
        return; // including an invalid existing file: do not replace user state
    error = GetLastError();
    if (error != ERROR_FILE_NOT_FOUND && error != ERROR_PATH_NOT_FOUND)
        return;
    // Resolve only from the installed client's base, never a server/mod VFS.
    if (Q_snprintf(path, sizeof(path), "%s/" BASEGAME "/q2pro-x/otx_bundle/package.json",
                   sys_basedir->string) >= sizeof(path) ||
        Q_snprintf(archive, sizeof(archive), "%s/" BASEGAME "/q2pro-x/otx_bundle/package.zip",
                   sys_basedir->string) >= sizeof(archive))
        return;
    if (GetFileAttributesA(path) == INVALID_FILE_ATTRIBUTES)
        return; // earlier distributions contain no bundle
    desc = OJ_LoadFile(path, 8 << 20, why, sizeof(why));
    if (!desc || !up_descriptor_ok(desc, why, sizeof(why)))
        goto fail;
    const char *id = OJ_GetStr(desc, "package_id", "");
    const oj_node_t *failed = OJ_Get(up.saved, "failed_packages");
    for (int i = 0; i < OJ_Len(failed); i++)
        if (!strcmp(id, OJ_Str(OJ_At(failed, i), "")))
            goto done;
    const oj_node_t *arc = OJ_Get(desc, "archive");
    if (!OTX_Sha256File(archive, hex, &bytes) ||
        bytes != OJ_GetInt(arc, "size", -1) || Q_stricmp(hex, OJ_GetStr(arc, "sha256", ""))) {
        Q_strlcpy(why, "bundled archive size/SHA-256 mismatch", sizeof(why));
        goto fail;
    }
    Q_snprintf(tx, sizeof(tx), "bundle-%08lx-%08x", GetCurrentProcessId(), (unsigned)Sys_Milliseconds());
    if (!OTX_RootPath(path, sizeof(path), va("staging/%s", tx)) || FS_CreatePath(path) < 0 ||
        !CreateDirectoryA(path, NULL)) {
        Q_strlcpy(why, "cannot create bundled package staging directory", sizeof(why));
        goto fail;
    }
    Q_strlcpy(parent, path, sizeof(parent));
    if (Q_snprintf(stage, sizeof(stage), "%s/package", parent) >= sizeof(stage)) {
        Q_strlcpy(why, "bundled staging path is too long", sizeof(why));
        goto fail;
    }
    otx_zip_limits_t limits = { .max_entry_size = (int64_t)512 << 20,
                               .max_total_size = (int64_t)2 << 30, .max_entries = 8192 };
    if (!OTX_ZipExtract(archive, stage, &limits, NULL, NULL, why, sizeof(why)))
        goto fail;
    Q_snprintf(path, sizeof(path), "%s/manifest.json", stage);
    manifest = OJ_LoadFile(path, 8 << 20, why, sizeof(why));
    if (!manifest || !up_package_ok(manifest, false, why, sizeof(why)))
        goto fail;
    if (strcmp(id, OJ_GetStr(manifest, "package_id", "")) ||
        OJ_GetInt(desc, "release_seq", 0) != OJ_GetInt(manifest, "release_seq", -1)) {
        Q_strlcpy(why, "bundled manifest does not match its descriptor", sizeof(why));
        goto fail;
    }
    if (!up_verify_tree(stage, manifest, NULL, why, sizeof(why)))
        goto fail;
    // Another installation completed while we unpacked: keep it unchanged.
    if (GetFileAttributesA(current) != INVALID_FILE_ATTRIBUTES)
        goto done;
    error = GetLastError();
    if (error != ERROR_FILE_NOT_FOUND && error != ERROR_PATH_NOT_FOUND)
        goto done;
    up_set("staged_package", id, false);
    up_set("staged_tx", tx, false);
    up_set("staged_version", OJ_GetStr(desc, "version", ""), false);
    up_activate_staged();
    parent[0] = 0; // the normal activation owns completion/deferred cleanup
    goto done;
fail:
    up.state = U_ERROR;
    Q_snprintf(up.message, sizeof(up.message), "bundled package rejected: %s", why);
    Com_Printf("OpenTDM-X: %s.\n", up.message);
done:
    if (*parent)
        up_rmtree(parent);
    OJ_Free(manifest);
    OJ_Free(desc);
}
#endif

static void up_auto_download_changed(cvar_t *self)
{
    // Turning this on after discovery must handle the already-found update.
    // The frame loop starts it once, avoiding retries every frame after failure.
    up.auto_download_requested = self->integer != 0;
}

#ifdef _WIN32
void OTX_UpdateInit(void)
{
    char path[MAX_OSPATH], err[64];
    memset(&up, 0, sizeof(up));
#else
void OTX_UpdateRegisterCvars(void)
{
#endif
    cl_otx_update_mode = Cvar_Get("cl_otx_update_mode", "1", CVAR_ARCHIVE | CVAR_Q2PROXCFG_GLOBAL);
    cl_otx_update_auto_download = Cvar_Get("cl_otx_update_auto_download", "0", CVAR_ARCHIVE | CVAR_Q2PROXCFG_GLOBAL);
#ifdef _WIN32
    cl_otx_update_auto_download->changed = up_auto_download_changed;
#endif
    cl_otx_update_frequency = Cvar_Get("cl_otx_update_frequency", "0", CVAR_ARCHIVE | CVAR_Q2PROXCFG_GLOBAL);
    cl_otx_update_weekdays = Cvar_Get("cl_otx_update_weekdays", "127", CVAR_ARCHIVE | CVAR_Q2PROXCFG_GLOBAL);
    cl_otx_update_every_days = Cvar_Get("cl_otx_update_every_days", "1", CVAR_ARCHIVE | CVAR_Q2PROXCFG_GLOBAL);
    cl_otx_update_window_start = Cvar_Get("cl_otx_update_window_start", "10:00", CVAR_ARCHIVE | CVAR_Q2PROXCFG_GLOBAL);
    cl_otx_update_window_end = Cvar_Get("cl_otx_update_window_end", "18:00", CVAR_ARCHIVE | CVAR_Q2PROXCFG_GLOBAL);
    cl_otx_update_channel = Cvar_Get("cl_otx_update_channel", "0", CVAR_ARCHIVE | CVAR_Q2PROXCFG_GLOBAL);
    cl_otx_update_source = Cvar_Get("cl_otx_update_source", "", CVAR_SESSION_ONLY);
    cl_otx_update_test_slow_ms = Cvar_Get("cl_otx_update_test_slow_ms", "0", CVAR_SESSION_ONLY);
#ifndef _WIN32
}

void OTX_UpdateInit(void)
{
    memset(&up, 0, sizeof(up));
    up.initial_source_truncated = Q_strlcpy(up.initial_source, up_source(),
                                            sizeof(up.initial_source)) >= sizeof(up.initial_source);
    cl_otx_update_auto_download->changed = up_auto_download_changed;
    cl_otx_update_source->changed = cl_otx_update_channel->changed = up_selection_changed;
#endif
    Cmd_AddCommand("otx_update_check", OTX_UpdateCheck_f);
    Cmd_AddCommand("otx_update_download", OTX_UpdateDownload_f);
    Cmd_AddCommand("otx_update_cancel", OTX_UpdateCancel_f);
    Cmd_AddMacro("otx_update_busy", OTX_UpdateBusy_m);
    Cmd_AddMacro("otx_update_phase", OTX_UpdatePhase_m);
#ifdef _WIN32
    InitializeCriticalSection(&up.lock);
    if (OTX_RootPath(path, sizeof(path), "updater.json"))
        up.saved = OJ_LoadFile(path, 4 << 20, err, sizeof(err));
    if (!OTX_StateWritable())
        return;   // a read-only launch never finishes another process's activation
    if (up_acquire()) {
        if (up_recover_journal()) {
            if (OTX_UpdateStaged())
                up_activate_staged();
            up_install_bundle();
        }
        up_release();
    }
#else
    up.staging_fd = up.stage_fd = up.prepared_fd = -1;
#if defined(__linux__) && USE_OTX_LOCAL
    Cmd_AddCommand("otx_update_test_restart", OTX_UpdateTestRestart_f);
#endif
    if (!OTX_StateWritable()) {
        up.saved = up_load_saved();
        return;
    }
    up_startup_wait_t wait = { .start = Sys_Milliseconds() };
    int fd = up_root_lock_startup(&wait);
    if (fd < 0) {
        int err = errno;
        up.saved = up_load_saved();
        up_report("startup activation deferred; previous generation kept", strerror(err));
        return;
    }
    up_current_t c = up_read_current();
    if (up_current_seq(&c) < 0 || up_version_exists(c.fallback) < 0 || !up_recover_journal()) {
        close(fd);
        return;
    }
    static const char *const temps[] = { "updater.json.tmp", "current.json.tmp", "journal.json.tmp" };
    for (int i = 0; i < q_countof(temps); i++) {
        char path[MAX_OSPATH];
        if (OTX_RootPath(path, sizeof(path), temps[i]) && unlink(path) && errno != ENOENT)
            up_report("cannot remove a temporary state file", strerror(errno));
    }
    while (*up_get("staged_package", "") && !up_activate_staged(&fd, &wait)) {
        close(fd);
        fd = -1;
        if (!up_startup_wait(&wait, "the activation transaction lock"))
            break;
        fd = up_root_lock_startup(&wait);
        if (fd < 0)
            break;
        if (!up_recover_journal()) {
            close(fd);
            return;
        }
    }
    if (fd < 0) {
        up_report("startup activation deferred; previous generation kept", strerror(errno));
        return;
    }
    c = up_read_current();
    bool cleanup = up_current_seq(&c) >= 0 && up_version_exists(c.fallback) >= 0 && up_recover_journal();
    if (cleanup && c.present)
        up_prune_versions(c.active, c.fallback);
    if (cleanup)
        up_cleanup_stages();
    close(fd);
    if (cleanup)
        up_sweep_cleanup();
#endif
}

void OTX_UpdateShutdown(void)
{
#ifdef _WIN32
    if (up_busy()) {
#else
    if (up.job != JOB_NONE) {
#endif
        // every phase of the worker polls the flag (HTTP progress, archive
        // chunks, file hashing), so the join is short; its state and lock
        // are released only after it has really stopped
        InterlockedExchange(&up.cancel, 1);
#ifdef _WIN32
        WaitForSingleObject(up.thread, INFINITE);
        CloseHandle(up.thread);
#else
        pthread_join(up.thread, NULL);
        up_release_stage(false);
        up_free_input();
#endif
    }
#ifndef _WIN32
    cl_otx_update_source->changed = cl_otx_update_channel->changed = NULL;
    if (up.revoke_pending)
        up_record_revocation(true);
    if (up.prepared_fd >= 0)
        close(up.prepared_fd);
    unsigned start = Sys_Milliseconds();
    while (up.pending_generation[0] && up_retry_handshake() == OTX_HANDSHAKE_BUSY) {
        unsigned elapsed = Sys_Milliseconds() - start;
        if (elapsed >= 2000) {
            up_report("cannot save the bot server handshake result before exit", "the bot directory is busy");
            break;
        }
        Sys_Sleep(min(50u, 2000 - elapsed));
    }
#endif
    Cmd_RemoveCommand("otx_update_check");
    Cmd_RemoveCommand("otx_update_download");
    Cmd_RemoveCommand("otx_update_cancel");
#ifdef _WIN32
    if (up.writer_depth)
        up_release();
    OJ_Free(up.check_saved);
#elif defined(__linux__) && USE_OTX_LOCAL
    Cmd_RemoveCommand("otx_update_test_restart");
#endif
    OJ_Free(up.saved);
    OJ_Free(up.candidate);
    free(up.result_descriptor);
    free(up.result_list);
    free(up.result_etag);
#ifdef _WIN32
    DeleteCriticalSection(&up.lock);
#endif
    memset(&up, 0, sizeof(up));
}
