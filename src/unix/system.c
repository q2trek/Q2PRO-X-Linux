/*
Copyright (C) 1997-2001 Id Software, Inc.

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

#include "shared/shared.h"
#include "common/cmd.h"
#include "common/common.h"
#include "common/cvar.h"
#include "common/files.h"
#if USE_REF
#include "client/video.h"
#endif
#if defined(__linux__) && USE_CLIENT && USE_VOICECHAT
#include "../client/voicechat_lk.h"
#endif
#if defined(__linux__) && USE_CLIENT && USE_OTX_LOCAL
#include "client/q2prox_modcfg.h"
#endif
#include "system/system.h"
#include "tty.h"

#include <sys/types.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/mman.h>
#include <unistd.h>
#include <fcntl.h>
#include <signal.h>
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#ifdef __linux__
#include <elf.h>
#include <sys/wait.h>
#endif

#if USE_SDL
#include <SDL.h>
#endif

#if USE_CLIENT
#include <pthread.h>
static pthread_t main_thread;
#endif

cvar_t  *sys_basedir;
cvar_t  *sys_libdir;
cvar_t  *sys_homedir;

#ifdef __linux__
static cvar_t   *sys_exitonerror;
#endif

#if USE_SYSCON
extern cvar_t   *console_prefix;
#endif

static int terminate;
static bool flush_logs;

/*
===============================================================================

GENERAL ROUTINES

===============================================================================
*/

void Sys_DebugBreak(void)
{
    raise(SIGTRAP);
}

#if USE_CLIENT
bool Sys_IsMainThread(void)
{
    return pthread_equal(main_thread, pthread_self());
}
#endif

#ifdef __linux__
static bool is_russian_locale(const char *locale)
{
    return strcspn(locale, "_.@") == 2 && !strncmp(locale, "ru", 2);
}
#endif

bool Sys_IsUILocaleRussian(void)
{
#ifdef __linux__
    static const char *const locale_vars[] = { "LC_ALL", "LC_MESSAGES", "LANG" };

    for (size_t i = 0; i < q_countof(locale_vars); i++) {
        const char *locale = getenv(locale_vars[i]);
        if (locale && *locale)
            return is_russian_locale(locale);
    }
#endif
    return false;
}

// Native game modules here are ELF; a PE header is only ever read to decide on
// the Win64 game32 bridge, which does not exist on this platform.
unsigned Sys_GetPEMachine(const char *path)
{
    return 0;
}

#ifdef __linux__
#if defined(__x86_64__)
#define GAME_ELF_MACHINE EM_X86_64
#elif defined(__i386__)
#define GAME_ELF_MACHINE EM_386
#elif defined(__aarch64__)
#define GAME_ELF_MACHINE EM_AARCH64
#elif defined(__arm__)
#define GAME_ELF_MACHINE EM_ARM
#elif defined(__riscv)
#define GAME_ELF_MACHINE EM_RISCV
#else
#define GAME_ELF_MACHINE EM_NONE
#endif

#if UINTPTR_MAX == UINT64_MAX
typedef Elf64_Ehdr game_elf_header_t;
#define GAME_ELF_CLASS ELFCLASS64
#else
typedef Elf32_Ehdr game_elf_header_t;
#define GAME_ELF_CLASS ELFCLASS32
#endif

#if USE_LITTLE_ENDIAN
#define GAME_ELF_DATA ELFDATA2LSB
#else
#define GAME_ELF_DATA ELFDATA2MSB
#endif
#endif

bool Sys_IsGameELF(int fd)
{
#ifdef __linux__
    game_elf_header_t hdr;
    return pread(fd, &hdr, sizeof(hdr), 0) == (ssize_t)sizeof(hdr) &&
           !memcmp(hdr.e_ident, ELFMAG, SELFMAG) &&
           hdr.e_ident[EI_CLASS] == GAME_ELF_CLASS &&
           hdr.e_ident[EI_DATA] == GAME_ELF_DATA &&
           hdr.e_ident[EI_VERSION] == EV_CURRENT && hdr.e_version == EV_CURRENT &&
           hdr.e_ehsize == sizeof(hdr) && hdr.e_type == ET_DYN &&
           GAME_ELF_MACHINE != EM_NONE && hdr.e_machine == GAME_ELF_MACHINE;
#else
    return false;
#endif
}

unsigned Sys_Milliseconds(void)
{
    struct timespec ts;
    (void)clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000UL + ts.tv_nsec / 1000000UL;
}

uint64_t Sys_Microseconds(void)
{
    struct timespec ts;
    (void)clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000ULL + (uint64_t)ts.tv_nsec / 1000ULL;
}

/* Q2PRO-X 2026-06-07 P2.1 — logical CPU count for async shader-compile auto
 * sizing.  0 if it cannot be determined. */
int Sys_GetLogicalProcessorCount(void)
{
    long n = sysconf(_SC_NPROCESSORS_ONLN);
    return n > 0 ? (int)n : 0;
}

#if defined(__linux__) && USE_CLIENT && USE_OTX_LOCAL
static char **restart_argv;
static bool restart_for_update;

#define RESTART_DENY "Q2PROX_RESTART_DENY"
static const char *const restart_names[] = {
    "vc_enable", "vc_autojoin", "vc_mic_enable", "vc_ptt_mode", "cl_otx_update_channel"
};
static char restart_deny[q_countof(restart_names) + 1];
// A preset can deny a permission temporarily. Keep the value read from the
// global profile for saves only. It must never open the mic before the preset.
static char restart_baseline[q_countof(restart_names)][MAX_STRING_CHARS];
static bool startup_complete;

bool Sys_StartupComplete(void)
{
    return startup_complete;
}

static bool Sys_TemporaryLimit(size_t i)
{
    return restart_deny[i] == 't' || restart_deny[i] == 'X';
}

// Never pass settings or command text through the environment, only denials.
static bool Sys_SaveRestartLimits(void)
{
    const char *mode = Cvar_VariableString("vc_ptt_mode");
    char limits[] = {
        Cvar_VariableInteger("vc_enable") ? '0' : '1',
        Cvar_VariableInteger("vc_autojoin") ? '0' : '1',
        Cvar_VariableInteger("vc_mic_enable") ? '0' : '1',
        !strcmp(mode, "0") ? '0' : !strcmp(mode, "1") ? '1' : 'x',
        !strcmp(Cvar_VariableString("cl_otx_update_channel"), "1") ? '0' : '1',
        0
    };
    // t and X enforce the same restrictions as 1 and x respectively,
    // but belong to a preset. Never weaken a player's own restriction.
    for (size_t i = 0; i < q_countof(restart_names); i++) {
        if (limits[i] != '0' && (Sys_TemporaryLimit(i) ||
            (restart_deny[i] == '0' && Q2PROX_ModCfg_CvarWriteValue(restart_names[i], NULL))))
            limits[i] = limits[i] == 'x' ? 'X' : 't';
    }
    return setenv(RESTART_DENY, limits, 1) == 0;
}

// An accepted player edit can lift only its own restriction.
void Sys_AllowRestartCvar(const char *name, const char *value)
{
    for (size_t i = 0; i < q_countof(restart_names); i++) {
        if (Q_stricmp(name, restart_names[i]))
            continue;
        if (!strcmp(restart_names[i], "vc_ptt_mode"))
            restart_deny[i] = !strcmp(value, "0") ? '0' : !strcmp(value, "1") ? '1' : 'x';
        else
            restart_deny[i] = !strcmp(value, "1") ? '0' : '1';
        return;
    }
}

const char *Sys_RestartCvarValue(const char *name, const char *value)
{
    for (size_t i = 0; i < q_countof(restart_names); i++) {
        if (restart_deny[i] == '0' || Q_stricmp(name, restart_names[i]))
            continue;
        if (Sys_TemporaryLimit(i) && q2prox_load_scope == Q2PROX_LOAD_BASE)
            Q_strlcpy(restart_baseline[i], value, sizeof(restart_baseline[i]));
        if (strcmp(restart_names[i], "vc_ptt_mode"))
            return "0";
        if (strcmp(value, "0") && strcmp(value, "1"))
            return value;  // never turn an invalid mode into permission
        return restart_deny[i] == 'x' || restart_deny[i] == 'X' ? "invalid" : "1";
    }
    return value;
}

const char *Sys_RestartCvarBaseline(const char *name, const char *value)
{
    for (size_t i = 0; i < q_countof(restart_names); i++)
        if (Sys_TemporaryLimit(i) && restart_baseline[i][0] && !Q_stricmp(name, restart_names[i]))
            return restart_baseline[i];
    return value;
}

void Sys_SetUpdateRestart(bool restart)
{
    restart_for_update = restart;
}

static void Sys_SaveRestartArgs(int argc, char **argv)
{
    const char *limits = getenv(RESTART_DENY);
    memset(restart_deny, '0', sizeof(restart_deny) - 1);
    if (limits) {
        if (strlen(limits) != sizeof(restart_deny) - 1 || strspn(limits, "01xtX") != strlen(limits))
            Sys_Error("Invalid update restart restrictions");
        memcpy(restart_deny, limits, sizeof(restart_deny));
        if (unsetenv(RESTART_DENY))
            Sys_Error("Cannot clear update restart restrictions: %s", strerror(errno));
    }
    restart_argv = calloc((size_t)argc + 1, sizeof(*restart_argv));
    if (!restart_argv)
        Sys_Error("Could not save restart arguments: out of memory");
    for (int i = 0; i < argc; i++) {
        restart_argv[i] = strdup(argv[i]);
        if (!restart_argv[i])
            Sys_Error("Could not save restart arguments: out of memory");
    }
}
#endif

static q_noreturn void Sys_Exit(int status)
{
#if defined(__linux__) && USE_CLIENT && USE_VOICECHAT
    if (vc_lk_exit_handlers_unsafe()) {
        fflush(NULL);
        _exit(status);
    }
#endif
    exit(status);
}

/*
=================
Sys_Quit

This function never returns.
=================
*/
void Sys_Quit(void)
{
    tty_shutdown_input();
#if USE_SDL
    SDL_Quit();
#endif
#if defined(__linux__) && USE_CLIENT && USE_OTX_LOCAL
    if (restart_for_update) {
        if (!Sys_SaveRestartLimits()) {
            fprintf(stderr, "Cannot restart Q2PRO-X: cannot preserve player restrictions: %s\n", strerror(errno));
            Sys_Exit(EXIT_FAILURE);
        }
        fflush(NULL);
        execv("/proc/self/exe", restart_argv);
        fprintf(stderr, "Cannot restart Q2PRO-X: %s\n", strerror(errno));
        Sys_Exit(EXIT_FAILURE);
    }
#endif
    Sys_Exit(EXIT_SUCCESS);
}

// Open an http/https URL in the OS default browser via xdg-open (fork+exec,
// no shell, so the URL is never interpreted by a shell).  Caller validates
// the URL scheme/host before calling.
void Sys_OpenURL(const char *url)
{
    if (!url || (strncmp(url, "http://", 7) && strncmp(url, "https://", 8)))
        return;
    pid_t pid = fork();
    if (pid == 0) {
#ifdef __linux__
        // Let init or a subreaper collect xdg-open independently of the client.
        pid_t detached = fork();
        if (detached < 0)
            _exit(1);
        if (detached > 0)
            _exit(0);
#endif
        execlp("xdg-open", "xdg-open", url, (char *)NULL);
        _exit(127);
    }
#ifdef __linux__
    if (pid < 0) {
        Com_WPrintf("Cannot open URL: fork failed: %s.\n", strerror(errno));
        return;
    }
    int status;
    pid_t waited;
    do {
        waited = waitpid(pid, &status, 0);
    } while (waited < 0 && errno == EINTR);
    if (waited < 0)
        Com_WPrintf("Cannot open URL: waiting for the xdg-open launcher failed: %s.\n", strerror(errno));
    else if (WIFEXITED(status) && WEXITSTATUS(status))
        Com_WPrintf("Cannot open URL: the xdg-open launcher could not fork.\n");
    else if (WIFSIGNALED(status))
        Com_WPrintf("Cannot open URL: the xdg-open launcher was killed by signal %d.\n", WTERMSIG(status));
#endif
}

#define SYS_SITE_CFG    "/etc/default/q2pro"

void Sys_AddDefaultConfig(void)
{
    FILE *fp;
    size_t len;

    fp = fopen(SYS_SITE_CFG, "r");
    if (!fp) {
        return;
    }

    len = fread(cmd_buffer.text, 1, cmd_buffer.maxsize - 1, fp);
    fclose(fp);

    cmd_buffer.text[len] = 0;
    cmd_buffer.cursize = COM_Compress(cmd_buffer.text);
    if (cmd_buffer.cursize) {
        Com_Printf("Execing %s\n", SYS_SITE_CFG);
        Cbuf_Execute(&cmd_buffer);
    }
}

void Sys_Sleep(int msec)
{
    struct timespec req = {
        .tv_sec = msec / 1000,
        .tv_nsec = (msec % 1000) * 1000000
    };
    nanosleep(&req, NULL);
}

const char *Sys_ErrorString(int err)
{
    return strerror(err);
}

#if USE_AC_CLIENT
bool Sys_GetAntiCheatAPI(void)
{
    Sys_Sleep(1500);
    return false;
}
#endif

bool Sys_SetNonBlock(int fd, bool nb)
{
    int ret = fcntl(fd, F_GETFL, 0);
    if (ret == -1)
        return false;
    if ((bool)(ret & O_NONBLOCK) == nb)
        return true;
    return fcntl(fd, F_SETFL, ret ^ O_NONBLOCK) == 0;
}

static void usr1_handler(int signum)
{
    flush_logs = true;
}

static void term_handler(int signum)
{
    terminate = signum;
}

/*
=================
Sys_Init
=================
*/
void Sys_Init(void)
{
    const char *homedir;

    signal(SIGTERM, term_handler);
    signal(SIGINT, term_handler);
    signal(SIGTTIN, SIG_IGN);
    signal(SIGTTOU, SIG_IGN);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGHUP, term_handler);
    signal(SIGUSR1, usr1_handler);
#if defined(__linux__) && USE_CLIENT
    struct sigaction child = { .sa_handler = SIG_DFL };
    sigemptyset(&child.sa_mask);
    if (sigaction(SIGCHLD, &child, NULL) < 0)
        Sys_Error("Cannot reset SIGCHLD: %s", strerror(errno));
#endif
#ifdef __linux__
    Sys_InitCrashHandler();
#endif

    // basedir <path>
    // allows the game to run from outside the data tree
    sys_basedir = Cvar_Get("basedir", DATADIR, CVAR_NOSET);

    // homedir <path>
    // specifies per-user writable directory for demos, screenshots, etc
    if (HOMEDIR[0] == '~') {
        char *s = getenv("HOME");
        if (s && strlen(s) >= MAX_OSPATH - MAX_QPATH)
            Sys_Error("HOME path too long");
        if (s && *s) {
            homedir = va("%s%s", s, &HOMEDIR[1]);
        } else {
            homedir = "";
        }
    } else {
        homedir = HOMEDIR;
    }

    sys_homedir = Cvar_Get("homedir", homedir, CVAR_NOSET);
    sys_libdir = Cvar_Get("libdir", LIBDIR, CVAR_NOSET);
#ifdef __linux__
    sys_exitonerror = Cvar_Get("sys_exitonerror", "0", 0);
#endif

    tty_init_input();
}

/*
=================
Sys_Error
=================
*/
void Sys_Error(const char *error, ...)
{
    va_list     argptr;
    char        text[MAXERRORMSG];
    const char  *pre = "";

    tty_shutdown_input();

#if USE_REF
    if (vid && vid->fatal_shutdown)
        vid->fatal_shutdown();
#endif

    va_start(argptr, error);
    Q_vsnprintf(text, sizeof(text), error, argptr);
    va_end(argptr);

#if USE_SYSCON
    if (console_prefix && !strncmp(console_prefix->string, "<?>", 3))
        pre = "<3>";
#endif

    fprintf(stderr,
            "%s********************\n"
            "%sFATAL: %s\n"
            "%s********************\n", pre, pre, text, pre);

#if USE_SDL && defined(__linux__)
    if (Sys_IsMainThread() && !isatty(STDERR_FILENO) &&
        (!sys_exitonerror || !sys_exitonerror->integer))
        SDL_ShowSimpleMessageBox(SDL_MESSAGEBOX_ERROR, PRODUCT " Fatal Error", text, NULL);
#endif

    Sys_Exit(EXIT_FAILURE);
}

/*
========================================================================

DLL LOADING

========================================================================
*/

/*
=================
Sys_FreeLibrary
=================
*/
void Sys_FreeLibrary(void *handle)
{
    if (handle && dlclose(handle)) {
        Com_Error(ERR_FATAL, "dlclose failed on %p: %s", handle, dlerror());
    }
}

/*
=================
Sys_LoadLibrary
=================
*/
void *Sys_LoadLibrary(const char *path, const char *sym, void **handle)
{
    void    *module, *entry;

    *handle = NULL;

    dlerror();
    module = dlopen(path, RTLD_LAZY);
    if (!module) {
        Com_SetLastError(dlerror());
        return NULL;
    }

    if (sym) {
        dlerror();
        entry = dlsym(module, sym);
        if (!entry) {
            Com_SetLastError(dlerror());
            dlclose(module);
            return NULL;
        }
    } else {
        entry = NULL;
    }

    *handle = module;
    return entry;
}

void *Sys_GetProcAddress(void *handle, const char *sym)
{
    void    *entry;

    dlerror();
    entry = dlsym(handle, sym);
    if (!entry)
        Com_SetLastError(dlerror());

    return entry;
}

/*
===============================================================================

MISC

===============================================================================
*/

/*
=================
Sys_ListFiles_r
=================
*/
void Sys_ListFiles_r(listfiles_t *list, const char *path, int depth)
{
    struct dirent *ent;
    DIR *dir;
    struct stat st;
    char fullpath[MAX_OSPATH];
    char *name;
    void *info;

    if (list->count >= MAX_LISTED_FILES) {
        return;
    }

    if ((dir = opendir(path)) == NULL) {
        return;
    }

    while ((ent = readdir(dir)) != NULL) {
        if (ent->d_name[0] == '.') {
            continue; // ignore dotfiles
        }

        if (Q_concat(fullpath, sizeof(fullpath), path, "/",
                     ent->d_name) >= sizeof(fullpath)) {
            continue;
        }

        st.st_mode = 0;

#ifdef _DIRENT_HAVE_D_TYPE
        // try to avoid stat() if possible
        if (!(list->flags & FS_SEARCH_EXTRAINFO)
            && ent->d_type != DT_UNKNOWN
            && ent->d_type != DT_LNK) {
            st.st_mode = DTTOIF(ent->d_type);
        }
#endif

        if (list->flags & FS_SEARCH_DEEP) {
            // Unbounded discovery must not loop through symlinks or leave its root.
            if (lstat(fullpath, &st) == -1 || S_ISLNK(st.st_mode))
                continue;
        } else if (st.st_mode == 0 && stat(fullpath, &st) == -1) {
            continue;
        }

        // pattern search implies recursive search
        if ((list->flags & (FS_SEARCH_BYFILTER | FS_SEARCH_RECURSIVE))
            && S_ISDIR(st.st_mode) && (depth < MAX_LISTED_DEPTH || (list->flags & FS_SEARCH_DEEP))) {
            Sys_ListFiles_r(list, fullpath, depth + 1);

            // re-check count
            if (list->count >= MAX_LISTED_FILES) {
                break;
            }
        }

        // check type
        if (list->flags & FS_SEARCH_DIRSONLY) {
            if (!S_ISDIR(st.st_mode)) {
                continue;
            }
        } else {
            if (!S_ISREG(st.st_mode)) {
                continue;
            }
        }

        // check filter
        if (list->filter) {
            if (list->flags & FS_SEARCH_BYFILTER) {
                if (!FS_WildCmp(list->filter, fullpath + list->baselen)) {
                    continue;
                }
            } else {
                if (!FS_ExtCmp(list->filter, ent->d_name)) {
                    continue;
                }
            }
        }

        // skip path
        name = fullpath + list->baselen;

        // strip extension
        if (list->flags & FS_SEARCH_STRIPEXT) {
            *COM_FileExtension(name) = 0;

            if (!*name) {
                continue;
            }
        }

        if (list->flags & FS_SEARCH_CALLBACK) {
            list->visit(name, list->visit_arg);
            list->count++;
            continue;
        }

        // copy info off
        if (list->flags & FS_SEARCH_EXTRAINFO) {
            info = FS_CopyInfo(name, st.st_size, st.st_ctime, st.st_mtime);
        } else {
            info = FS_CopyString(name);
        }

        list->files = FS_ReallocList(list->files, list->count + 1);
        list->files[list->count++] = info;

        if (list->count >= MAX_LISTED_FILES) {
            break;
        }
    }

    closedir(dir);
}

#ifdef __linux__
static void Sys_UseExecutableDirectory(void)
{
    char path[PATH_MAX];
    ssize_t len = readlink("/proc/self/exe", path, sizeof(path));

    if (len < 0) {
        fprintf(stderr, "Warning: readlink /proc/self/exe: %s\n", strerror(errno));
        return;
    }
    if (len == (ssize_t)sizeof(path)) {
        fprintf(stderr, "Warning: /proc/self/exe path is too long\n");
        return;
    }

    path[len] = '\0';
    if (path[0] != '/') {
        fprintf(stderr, "Warning: /proc/self/exe did not resolve to an absolute path\n");
        return;
    }
    strrchr(path, '/')[1] = '\0';
    if (chdir(path) == -1)
        fprintf(stderr, "Warning: chdir to executable directory: %s\n", strerror(errno));
}
#endif

/*
=================
main
=================
*/
int main(int argc, char **argv)
{
    if (argc > 1) {
        if (!strcmp(argv[1], "-v") || !strcmp(argv[1], "--version")) {
            fprintf(stderr, "%s\n", com_version_string);
            return EXIT_SUCCESS;
        }
        if (!strcmp(argv[1], "-h") || !strcmp(argv[1], "--help")) {
            fprintf(stderr, "Usage: %s [+command arguments] [...]\n", argv[0]);
            return EXIT_SUCCESS;
        }
    }

    if (!getuid() || !geteuid()) {
        fprintf(stderr, "You can not run " PRODUCT " as superuser "
                "for security reasons!\n");
        return EXIT_FAILURE;
    }

#if USE_CLIENT
    main_thread = pthread_self();
#endif

#ifdef __linux__
    if (!strcmp(DATADIR, "."))
        Sys_UseExecutableDirectory();
#endif

#if defined(__linux__) && USE_CLIENT && USE_OTX_LOCAL
    Sys_SaveRestartArgs(argc, argv);
#endif
    Qcommon_Init(argc, argv);
#if defined(__linux__) && USE_CLIENT && USE_OTX_LOCAL
    startup_complete = true;
#endif

    while (!terminate) {
        if (flush_logs) {
            Com_FlushLogs();
            flush_logs = false;
        }
        Qcommon_Frame();
    }

    Com_Printf("%s\n", strsignal(terminate));
    Com_Quit(NULL, ERR_DISCONNECT);

    return EXIT_FAILURE; // never gets here
}
