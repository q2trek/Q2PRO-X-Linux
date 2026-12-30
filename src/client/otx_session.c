/*
Copyright (C) 2026 Q2PRO-X

OpenTDM-X local session controller (integration contract v1, §5.4, §7).

Starts only its own dedicated from the active package generation (a job
object ends it with the client), waits for the module's IPC handshake, verifies
that the snapshot of the user's desired settings was applied and reads it back,
and only then connects. Requests travel on a worker thread; the render thread
never waits for the pipe.
*/

#include "client.h"
#include "otx_host.h"

#if defined(__linux__) && USE_OTX_LOCAL
#define OTX_LINUX_SESSION 1
#else
#define OTX_LINUX_SESSION 0
#endif

#ifdef _WIN32
#include <winsock2.h>
#include <windows.h>
#elif OTX_LINUX_SESSION
#include "otx_archive.h"
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <spawn.h>
#include <stdatomic.h>
#include <sys/file.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

void UI_ForceMenuOff(void);

#define OTX_SESSIONS_KEPT   5
#define OTX_READY_TIMEOUT   90000
#define OTX_POLL_MS         2000
#define OTX_APPLY_DELAY_MS  600

typedef enum { REQ_IDLE, REQ_QUEUED, REQ_DONE, REQ_FAILED } req_state_t;

static struct {
    otx_session_state_t state;
    char id[40];
    char home[MAX_OSPATH];
#ifdef _WIN32
    char package[96];
#endif
    unsigned request_at;
    char reason[256];
    int port;
    unsigned started, last_poll, desired_dirty_at;
    bool desired_dirty, verified, connect_sent, apply_now;
    bool apply_inflight, apply_sent_now;  // an apply awaits its answer (and was "now")
    int step;                          // readiness handshake step
    oj_node_t *status;                 // last get_status response ({..., "result"})
    oj_node_t *base;                   // last get_settings response (active server base)
    int overrides;
#ifdef _WIN32
    HANDLE process, job, thread, pipe;
    DWORD pid;
    CRITICAL_SECTION lock;
    HANDLE wake;
    volatile LONG stop;
    volatile LONG connected;
    char *request;                     // queued JSON request
    char *response;                    // filled by the worker
    _Atomic(req_state_t) req;
    char pending_op[32];
#elif OTX_LINUX_SESSION
    pid_t pid;
    int channel, wake[2];
    pthread_t thread;
    pthread_mutex_t lock;
    bool worker_started, stop_failed, protocol_error, reject_generation;
    int channel_error, stop_signal;
    atomic_bool stopping;
    char *request, *response;
    size_t response_len;
    _Atomic(req_state_t) req;
    char pending_op[32];
    char generation[65];
    char snapshot[MAX_OSPATH];
    oj_writer_t stop_request;
#endif
    int next_id;
} ss;

static void otx_session_text(char *out, size_t size, const char *en, const char *ru)
{
    Q_strlcpy(out, OTX_RussianUI() ? ru : en, size);
}

#ifdef _WIN32

// ---------------------------------------------------------------- worker

static bool pipe_call(HANDLE pipe, const char *req, char **out)
{
    DWORD n = 0;
    size_t len = 0, cap = 65536;
    char *buf;
    if (!WriteFile(pipe, req, (DWORD)strlen(req), &n, NULL))
        return false;
    buf = malloc(cap + 1);
    for (;;) {
        DWORD got = 0;
        BOOL ok;
        if (!buf)
            return false;
        if (cap - len < 65536) {
            char *p = realloc(buf, cap * 2 + 1);
            if (!p || cap * 2 > (1 << 22)) {
                free(p ? p : buf);
                return false;
            }
            buf = p;
            cap *= 2;
        }
        ok = ReadFile(pipe, buf + len, (DWORD)(cap - len), &got, NULL);
        len += got;
        if (ok)
            break;
        if (GetLastError() != ERROR_MORE_DATA) {
            free(buf);
            return false;
        }
    }
    buf[len] = 0;
    *out = buf;
    return true;
}

static DWORD WINAPI session_worker(LPVOID unused)
{
    char name[96];
    WCHAR wname[96];
    unsigned start = Sys_Milliseconds();
    (void)unused;
    Q_snprintf(name, sizeof(name), "\\\\.\\pipe\\q2prox-otx-%s", ss.id);
    MultiByteToWideChar(CP_ACP, 0, name, -1, wname, q_countof(wname));
    // connect: the module creates the pipe once the map and module are up
    while (!ss.stop) {
        HANDLE h = CreateFileW(wname, GENERIC_READ | GENERIC_WRITE, 0, NULL, OPEN_EXISTING, 0, NULL);
        if (h != INVALID_HANDLE_VALUE) {
            DWORD mode = PIPE_READMODE_MESSAGE;
            ULONG server = 0;
            if (SetNamedPipeHandleState(h, &mode, NULL, NULL) && GetNamedPipeServerProcessId(h, &server) &&
                server == ss.pid) {
                ss.pipe = h;
                InterlockedExchange(&ss.connected, 1);
                break;
            }
            CloseHandle(h);   // not our process: never talk to it
            break;
        }
        if (WaitForSingleObject(ss.process, 0) == WAIT_OBJECT_0 || Sys_Milliseconds() - start > OTX_READY_TIMEOUT)
            break;
        Sleep(200);
    }
    while (!ss.stop && ss.pipe) {
        char *req = NULL, *resp = NULL;
        WaitForSingleObject(ss.wake, 500);
        EnterCriticalSection(&ss.lock);
        if (ss.req == REQ_QUEUED) {
            req = ss.request;
            ss.request = NULL;
        }
        LeaveCriticalSection(&ss.lock);
        if (!req)
            continue;
        bool ok = pipe_call(ss.pipe, req, &resp);
        free(req);
        EnterCriticalSection(&ss.lock);
        ss.response = resp;
        ss.req = ok ? REQ_DONE : REQ_FAILED;
        LeaveCriticalSection(&ss.lock);
        if (!ok)
            break;
    }
    return 0;
}

// Queues one request; returns false while another is in flight.
static bool session_send(const char *op, const char *args_json)
{
    oj_writer_t w = { 0 };
    if (!ss.connected || ss.req == REQ_QUEUED)
        return false;
    OJW_Open(&w, '{');
    OJW_KeyInt(&w, "v", OTX_HOST_IPC);
    OJW_KeyInt(&w, "id", ++ss.next_id);
    OJW_KeyStr(&w, "session", ss.id);
    OJW_KeyStr(&w, "op", op);
    if (args_json) {
        OJW_Key(&w, "args");
        OJW_Raw(&w, args_json);
    }
    OJW_Close(&w, '}');
    if (w.bad) {
        OJW_Free(&w);
        return false;
    }
    EnterCriticalSection(&ss.lock);
    free(ss.response);
    ss.response = NULL;
    ss.request = w.buf;
    ss.request_at = Sys_Milliseconds();
    ss.req = REQ_QUEUED;
    Q_strlcpy(ss.pending_op, op, sizeof(ss.pending_op));
    LeaveCriticalSection(&ss.lock);
    SetEvent(ss.wake);
    return true;
}

// Takes a finished response (caller frees); NULL while none.
static oj_node_t *session_take(char *op, size_t size, bool *failed)
{
    char *resp = NULL, err[64];
    req_state_t st;
    oj_node_t *root;
    EnterCriticalSection(&ss.lock);
    st = ss.req;
    if (st == REQ_DONE || st == REQ_FAILED) {
        resp = ss.response;
        ss.response = NULL;
        ss.req = REQ_IDLE;
        Q_strlcpy(op, ss.pending_op, size);
    }
    LeaveCriticalSection(&ss.lock);
    *failed = st == REQ_FAILED;
    if (!resp)
        return NULL;
    root = OJ_Parse(resp, strlen(resp), err, sizeof(err));
    free(resp);
    if (!root || !OJ_GetBool(root, "ok", false)) {
        *failed = true;
        if (root)
            Q_snprintf(ss.reason, sizeof(ss.reason), "%s: %s", op,
                       OJ_GetStr(OJ_Get(root, "error"), "code", "error"));
        OJ_Free(root);
        return NULL;
    }
    return root;
}

// ---------------------------------------------------------------- process

static bool session_random_id(char *out, size_t size)
{
    BOOLEAN (WINAPI *gen)(PVOID, ULONG);
    unsigned char b[16];
    HMODULE adv = GetModuleHandleA("advapi32.dll");
    if (!adv)
        adv = LoadLibraryA("advapi32.dll");
    gen = adv ? (void *)GetProcAddress(adv, "SystemFunction036") : NULL;
    if (!gen || !gen(b, sizeof(b)))
        return false;
    for (int k = 0; k < 16; k++)
        Q_snprintf(out + k * 2, size - k * 2, "%02x", b[k]);
    return true;
}

static int session_free_port(void)
{
    char seed[40];
    unsigned r = Sys_Milliseconds();
    if (session_random_id(seed, sizeof(seed)))
        r ^= (unsigned)strtoul(seed + 24, NULL, 16);
    for (int k = 0; k < 64; k++) {
        int port = 27950 + (int)((r + k * 7919u) % 2000);
        SOCKET s = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        struct sockaddr_in a = { 0 };
        bool ok;
        if (s == INVALID_SOCKET)
            return 0;
        a.sin_family = AF_INET;
        a.sin_port = htons((u_short)port);
        a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        ok = !bind(s, (struct sockaddr *)&a, sizeof(a));
        closesocket(s);
        if (ok)
            return port;
    }
    return 0;
}

static void session_trim_old(void)
{
    char dir[MAX_OSPATH], pattern[MAX_OSPATH];
    WIN32_FIND_DATAA fd;
    struct { char name[64]; FILETIME t; } list[64];
    int n = 0;
    if (!OTX_RootPath(dir, sizeof(dir), "sessions"))
        return;
    Q_snprintf(pattern, sizeof(pattern), "%s/*", dir);
    HANDLE h = FindFirstFileA(pattern, &fd);
    if (h == INVALID_HANDLE_VALUE)
        return;
    do {
        if ((fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) && fd.cFileName[0] != '.' &&
            !(fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) && strlen(fd.cFileName) == 32 &&
            strspn(fd.cFileName, "0123456789abcdefABCDEF") == 32 && n < 64) {
            Q_strlcpy(list[n].name, fd.cFileName, sizeof(list[n].name));
            list[n++].t = fd.ftLastWriteTime;
        }
    } while (FindNextFileA(h, &fd));
    FindClose(h);
    // newest first; remove the old ones (only 32-hex directories created here)
    for (int a = 0; a < n; a++)
        for (int b = a + 1; b < n; b++)
            if (CompareFileTime(&list[b].t, &list[a].t) > 0) {
                char tmp[sizeof(list[0])];
                memcpy(tmp, &list[a], sizeof(tmp));
                memcpy(&list[a], &list[b], sizeof(tmp));
                memcpy(&list[b], tmp, sizeof(tmp));
            }
    for (int k = OTX_SESSIONS_KEPT; k < n; k++) {
        char path[MAX_OSPATH + 2];
        SHFILEOPSTRUCTA op = { 0 };
        if (!strcmp(list[k].name, ss.id))
            continue;
        char log[MAX_OSPATH];
        if (Q_snprintf(log, sizeof(log), "%s/%s/console.txt", dir, list[k].name) >= sizeof(log))
            continue;
        // A running dedicated holds console.txt without FILE_SHARE_DELETE.
        HANDLE probe = CreateFileA(log, DELETE, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                   NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
        if (probe == INVALID_HANDLE_VALUE)
            continue;
        CloseHandle(probe);
        if (Q_snprintf(path, sizeof(path) - 1, "%s/%s", dir, list[k].name) >= sizeof(path) - 1)
            continue;
        for (char *c = path; *c; c++)
            if (*c == '/')
                *c = '\\';
        path[strlen(path) + 1] = 0;
        op.wFunc = FO_DELETE;
        op.pFrom = path;
        op.fFlags = FOF_NO_UI;
        SHFileOperationA(&op);
    }
}

static void session_close_handles(void)
{
    InterlockedExchange(&ss.stop, 1);
    if (ss.pipe)
        CancelIoEx(ss.pipe, NULL);
    if (ss.wake)
        SetEvent(ss.wake);
    if (ss.thread) {
        // the worker uses the pipe and the request buffers: it is joined
        // before they are released; a call blocked on our own server ends
        // when that process ends
        CancelSynchronousIo(ss.thread);
        if (WaitForSingleObject(ss.thread, 3000) == WAIT_TIMEOUT) {
            if (ss.job)
                TerminateJobObject(ss.job, 1);
            else if (ss.process)
                TerminateProcess(ss.process, 1);
            CancelSynchronousIo(ss.thread);
            WaitForSingleObject(ss.thread, INFINITE);
        }
        CloseHandle(ss.thread);
        ss.thread = NULL;
    }
    if (ss.pipe) {
        CloseHandle(ss.pipe);
        ss.pipe = NULL;
    }
    if (ss.process) {
        CloseHandle(ss.process);
        ss.process = NULL;
    }
    if (ss.job) {
        CloseHandle(ss.job);   // KILL_ON_JOB_CLOSE ends a dedicated still running
        ss.job = NULL;
    }
    free(ss.request);
    free(ss.response);
    ss.request = ss.response = NULL;
    ss.req = REQ_IDLE;
    InterlockedExchange(&ss.connected, 0);
    ss.pid = 0;
}

static struct {
    char package[96], reason[256];
    bool ok;
    unsigned retry_at;
} pending_result;

static void session_report(bool ok)
{
    if (!OTX_UpdateHandshakeResult(ss.package, ok, ok ? "" : ss.reason)) {
        Q_strlcpy(pending_result.package, ss.package, sizeof(pending_result.package));
        Q_strlcpy(pending_result.reason, ss.reason, sizeof(pending_result.reason));
        pending_result.ok = ok;
        pending_result.retry_at = Sys_Milliseconds() + 2000;
        Com_WPrintf("OpenTDM-X: saving session result for %s deferred\n", ss.package);
    }
}

static void session_fail(const char *reason)
{
    if (reason != ss.reason)
        Q_strlcpy(ss.reason, reason, sizeof(ss.reason));
    if (ss.job)
        TerminateJobObject(ss.job, 1);
    session_close_handles();
    ss.state = OTXS_FAILED;
    if (!ss.verified)
        session_report(false);
    Com_Printf("OpenTDM-X local game: %s\n", ss.reason);
    UI_OTXInvalidate();
}

static bool session_launch(const char *map, int maxclients, const char *snapshot, char *why, size_t size)
{
    const oj_node_t *rt = OJ_Get(otx.manifest, "runtime");
    char exe[MAX_OSPATH], cwd[MAX_OSPATH], cmd[4096], log[MAX_OSPATH];
    WCHAR wexe[MAX_OSPATH], wcmd[4096], wcwd[MAX_OSPATH];
    STARTUPINFOW si = { sizeof(si) };
    PROCESS_INFORMATION pi;
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION lim = { 0 };
    SECURITY_ATTRIBUTES sa = { sizeof(sa), NULL, TRUE };
    HANDLE out;
    const char *game = OJ_GetStr(rt, "game", "");

    Q_snprintf(exe, sizeof(exe), "%s/%s", otx.dir, OJ_GetStr(rt, "dedicated", ""));
    Q_snprintf(cwd, sizeof(cwd), "%s/server", otx.dir);
    for (const char *c = game; *c; c++)
        if (!Q_isalnum(*c) && *c != '-' && *c != '_') {
            Q_snprintf(why, size, "invalid runtime game folder");
            return false;
        }
    Q_snprintf(cmd, sizeof(cmd),
               "\"%s\" +set dedicated 1 +set basedir \"%s\" +set libdir \"%s\" +set homedir \"%s\""
               " +set game %s +set net_ip 127.0.0.1 +set net_port %d +set maxclients %d"
               " +set q2prox_config_readonly 1 +set otx_ipc_session %s +set otx_ipc_snapshot \"%s\""
               " +exec %s +map %s",
               exe, cwd, cwd, ss.home, game, ss.port, maxclients, ss.id, snapshot,
               OJ_GetStr(rt, "local_cfg", "otx-local-session.cfg"), map);
    MultiByteToWideChar(CP_UTF8, 0, exe, -1, wexe, q_countof(wexe));
    MultiByteToWideChar(CP_UTF8, 0, cmd, -1, wcmd, q_countof(wcmd));
    MultiByteToWideChar(CP_UTF8, 0, cwd, -1, wcwd, q_countof(wcwd));
    Q_snprintf(log, sizeof(log), "%s/console.txt", ss.home);
    out = CreateFileA(log, GENERIC_WRITE, FILE_SHARE_READ, &sa, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = NULL;
    si.hStdOutput = si.hStdError = out;
    ss.job = CreateJobObjectW(NULL, NULL);
    lim.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if (ss.job)
        SetInformationJobObject(ss.job, JobObjectExtendedLimitInformation, &lim, sizeof(lim));
    if (!CreateProcessW(wexe, wcmd, NULL, NULL, TRUE, CREATE_NO_WINDOW | CREATE_SUSPENDED, NULL, wcwd, &si, &pi)) {
        Q_snprintf(why, size, "cannot start the bot server (%lu)", GetLastError());
        if (out != INVALID_HANDLE_VALUE)
            CloseHandle(out);
        return false;
    }
    if (out != INVALID_HANDLE_VALUE)
        CloseHandle(out);
    if (ss.job && !AssignProcessToJobObject(ss.job, pi.hProcess))
        Com_DPrintf("OpenTDM-X: job assignment failed (%lu)\n", GetLastError());
    ResumeThread(pi.hThread);
    CloseHandle(pi.hThread);
    ss.process = pi.hProcess;
    ss.pid = pi.dwProcessId;
    {
        // owned-process record, for anyone inspecting the session folder
        char rec[MAX_OSPATH];
        FILE *f;
        Q_snprintf(rec, sizeof(rec), "%s/process.json", ss.home);
        if ((f = fopen(rec, "wb"))) {
            fprintf(f, "{\"pid\":%lu,\"port\":%d,\"exe\":\"", (unsigned long)ss.pid, ss.port);
            for (const char *c = exe; *c; c++)
                fprintf(f, *c == '\\' || *c == '"' ? "\\%c" : "%c", *c);
            fprintf(f, "\",\"package\":\"%s\"}\n", otx.package_id);
            fclose(f);
        }
    }
    ss.stop = 0;
    ss.connected = 0;
    ss.req = REQ_IDLE;
    ss.wake = ss.wake ? ss.wake : CreateEventA(NULL, FALSE, FALSE, NULL);
    ss.thread = CreateThread(NULL, 0, session_worker, NULL, 0, NULL);
    return true;
}
#elif OTX_LINUX_SESSION

#define OTX_FRAME_MAX (4u << 20)
#define OTX_TERM_MS   3000
#define OTX_KILL_MS   5000

static oj_writer_t session_request(const char *op, const char *args)
{
    oj_writer_t w = { 0 };
    OJW_Open(&w, '{');
    OJW_KeyInt(&w, "v", OTX_HOST_IPC);
    OJW_KeyInt(&w, "id", ++ss.next_id);
    OJW_KeyStr(&w, "session", ss.id);
    OJW_KeyStr(&w, "op", op);
    if (args) {
        OJW_Key(&w, "args");
        OJW_Raw(&w, args);
    }
    OJW_Close(&w, '}');
    return w;
}

static void session_wake(void)
{
    ssize_t n;
    do {
        n = write(ss.wake[1], "", 1);
    } while (n < 0 && errno == EINTR);
}

static void session_drain_wake(void)
{
    char bytes[16];
    while (read(ss.wake[0], bytes, sizeof(bytes)) > 0) {}
}

// Only the worker touches the data socket. A stop interrupts even a
// partially read reply, while preserving the boundary of the outgoing frame.
static int session_transfer(void *buf, size_t len, size_t *done, bool writing)
{
    struct pollfd fds[] = {
        { ss.channel, writing ? POLLOUT : POLLIN, 0 },
        { ss.wake[0], POLLIN, 0 },
    };
    while (*done < len) {
        int n = poll(fds, q_countof(fds), -1);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return errno;
        }
        if (fds[1].revents) {
            session_drain_wake();
            if (atomic_load(&ss.stopping))
                return ECANCELED;
        }
        if (!fds[0].revents)
            continue;
        char *p = (char *)buf + *done;
        ssize_t got = writing ? send(ss.channel, p, len - *done, MSG_NOSIGNAL) :
                                recv(ss.channel, p, len - *done, 0);
        if (got < 0) {
            if (errno == EINTR || errno == EAGAIN)
                continue;
            return errno;
        }
        if (!got)
            return ECONNRESET;
        *done += got;
    }
    return 0;
}

static int session_receive(char **out, size_t *length)
{
    unsigned char header[4];
    size_t done = 0;
    int err = session_transfer(header, sizeof(header), &done, false);
    if (err)
        return err == ECONNRESET && done ? EBADMSG : err;
    uint32_t len = MakeLittleLong(header[0], header[1], header[2], header[3]);
    if (!len || len > OTX_FRAME_MAX)
        return EMSGSIZE;
    char *buf = malloc(len);
    if (!buf)
        return ENOMEM;
    done = 0;
    err = session_transfer(buf, len, &done, false);
    if (err) {
        free(buf);
        return err == ECONNRESET ? EBADMSG : err;
    }
    *out = buf;
    *length = len;
    return 0;
}

// A cancelled write can have left a partial frame. Finish it if the socket
// still accepts data before attempting stop. Signal escalation is independent.
static bool session_stop_write(const void *buf, size_t len)
{
    const char *p = buf;
    while (len) {
        ssize_t n = send(ss.channel, p, len, MSG_NOSIGNAL);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            return false;
        p += n;
        len -= n;
    }
    return true;
}

static void session_worker_stop(void)
{
    const oj_writer_t *stop = &ss.stop_request;
    if (!stop->bad && stop->buf) {
        uint32_t header = LittleLong(stop->len);
        if (session_stop_write(&header, sizeof(header)))
            session_stop_write(stop->buf, stop->len);
    }
    shutdown(ss.channel, SHUT_WR);
}

static void *session_worker(void *unused)
{
    struct pollfd wake = { ss.wake[0], POLLIN, 0 };
    (void)unused;

    for (;;) {
        int n = poll(&wake, 1, -1);
        if (n < 0 && errno == EINTR)
            continue;
        if (n < 0)
            return NULL;
        session_drain_wake();

        if (atomic_load(&ss.stopping)) {
            session_worker_stop();
            return NULL;
        }
        pthread_mutex_lock(&ss.lock);
        char *req = ss.request;
        ss.request = NULL;
        pthread_mutex_unlock(&ss.lock);
        if (!req)
            continue;

        size_t len = strlen(req), sent_header = 0, sent = 0, received = 0;
        uint32_t header = LittleLong(len);
        unsigned char *header_bytes = (unsigned char *)&header;
        char *resp = NULL;
        int err = session_transfer(header_bytes, sizeof(header), &sent_header, true);
        if (!err)
            err = session_transfer(req, len, &sent, true);
        if (!err)
            err = session_receive(&resp, &received);
        if (err == ECANCELED) {
            if ((!sent_header || session_stop_write(header_bytes + sent_header, sizeof(header) - sent_header)) &&
                (!sent_header || session_stop_write(req + sent, len - sent)))
                session_worker_stop();
            else
                shutdown(ss.channel, SHUT_WR);
            free(req);
            return NULL;
        }
        free(req);
        pthread_mutex_lock(&ss.lock);
        ss.response = resp;
        ss.response_len = received;
        ss.channel_error = err;
        ss.req = err ? REQ_FAILED : REQ_DONE;
        pthread_mutex_unlock(&ss.lock);
        // Keep accepting a wake for stop even when the previous call failed.
    }
}

static bool session_send(const char *op, const char *args)
{
    pthread_mutex_lock(&ss.lock);
    if (ss.req != REQ_IDLE) {
        pthread_mutex_unlock(&ss.lock);
        return false;
    }
    oj_writer_t w = session_request(op, args);
    if (w.bad || w.len > OTX_FRAME_MAX) {
        OJW_Free(&w);
        pthread_mutex_unlock(&ss.lock);
        return false;
    }
    ss.request = w.buf;
    ss.request_at = Sys_Milliseconds();
    ss.req = REQ_QUEUED;
    Q_strlcpy(ss.pending_op, op, sizeof(ss.pending_op));
    pthread_mutex_unlock(&ss.lock);
    session_wake();
    return true;
}

// The main thread alone changes session state and consumes one reply at a time.
static oj_node_t *session_take(char *op, size_t size, bool *failed)
{
    pthread_mutex_lock(&ss.lock);
    req_state_t state = ss.req;
    if (state != REQ_DONE && state != REQ_FAILED) {
        pthread_mutex_unlock(&ss.lock);
        return NULL;
    }
    char *resp = ss.response;
    size_t len = ss.response_len;
    int channel_error = ss.channel_error;
    ss.response = NULL;
    ss.req = REQ_IDLE;
    Q_strlcpy(op, ss.pending_op, size);
    pthread_mutex_unlock(&ss.lock);

    if (state == REQ_FAILED) {
        *failed = true;
        ss.protocol_error = true;
        if (channel_error == EMSGSIZE || channel_error == EBADMSG)
            ss.reject_generation = true;
        Q_snprintf(ss.reason, sizeof(ss.reason), "%s: %s", op,
                   channel_error == EMSGSIZE ? "invalid bot server frame length (limit 4 MiB)" :
                   (channel_error == ECONNRESET || channel_error == EBADMSG) ?
                       "bot server closed the control channel" : strerror(channel_error));
        return NULL;
    }

    ss.reject_generation = true;
    char err[128], id[32];
    oj_node_t *root = OJ_Parse(resp, len, err, sizeof(err));
    free(resp);
    Q_snprintf(id, sizeof(id), "%d", ss.next_id);
    const oj_node_t *v = OJ_Get(root, "v"), *rid = OJ_Get(root, "id");
    if (!v || v->type != OJ_NUMBER || strcmp(v->str, STRINGIFY(OTX_HOST_IPC)) ||
        !rid || rid->type != OJ_NUMBER || strcmp(rid->str, id)) {
        *failed = true;
        ss.protocol_error = true;
        Q_snprintf(ss.reason, sizeof(ss.reason), "%s: invalid bot server reply", op);
    } else if (!OJ_GetBool(root, "ok", false)) {
        *failed = true;
        Q_snprintf(ss.reason, sizeof(ss.reason), "%s: %s", op,
                   OJ_GetStr(OJ_Get(root, "error"), "code", "error"));
    }
    if (!*failed)
        return root;
    OJ_Free(root);
    return NULL;
}

static bool session_random_id(char *out, size_t size)
{
    unsigned char b[16];
    if (getrandom(b, sizeof(b), 0) != sizeof(b))
        return false;
    for (size_t i = 0; i < sizeof(b); i++)
        Q_snprintf(out + i * 2, size - i * 2, "%02x", b[i]);
    return true;
}

static int session_bind_port(int fd, int port)
{
    struct sockaddr_in addr = {
        .sin_family = AF_INET,
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
        .sin_port = htons(port),
    };
    return bind(fd, (struct sockaddr *)&addr, sizeof(addr));
}

static int session_free_port(void)
{
    unsigned seed = (unsigned)strtoul(ss.id + 24, NULL, 16);
    int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, IPPROTO_UDP);
    if (fd < 0)
        return 0;
    int port = 0;
    for (unsigned i = 0; i < 64; i++) {
        int candidate = 27950 + (seed + i * 7919u) % 2000;
        if (!session_bind_port(fd, candidate)) {
            port = candidate;
            break;
        }
    }
    close(fd);
    return port;
}

static bool session_generation_is_active(void)
{
    char path[MAX_OSPATH], err[128];
    if (!otx.loaded || !OTX_RootPath(path, sizeof(path), "current.json"))
        return false;
    oj_node_t *current = OJ_LoadFile(path, 65536, err, sizeof(err));
    bool active = !strcmp(OJ_GetStr(current, "active", ""), otx.package_id);
    OJ_Free(current);
    return active;
}

typedef struct {
    char name[33];
    struct timespec modified;
} session_log_t;

static int session_dir_name(const struct dirent *entry)
{
    return strspn(entry->d_name, "0123456789abcdefABCDEF") == 32 && !entry->d_name[32];
}

static int session_log_age(const void *left, const void *right)
{
    const session_log_t *a = left, *b = right;
    if (a->modified.tv_sec != b->modified.tv_sec)
        return a->modified.tv_sec < b->modified.tv_sec ? -1 : 1;
    if (a->modified.tv_nsec != b->modified.tv_nsec)
        return a->modified.tv_nsec < b->modified.tv_nsec ? -1 : 1;
    return strcmp(a->name, b->name);
}

static void session_trim_old(int parent)
{
    struct dirent **entries;
    int count = scandirat(parent, ".", &entries, session_dir_name, NULL);
    if (count < 0)
        return;
    session_log_t *logs = count ? malloc(count * sizeof(*logs)) : NULL;
    int n = 0;
    for (int i = 0; i < count; i++) {
        struct stat st;
        if (logs && !fstatat(parent, entries[i]->d_name, &st, AT_SYMLINK_NOFOLLOW) && S_ISDIR(st.st_mode)) {
            Q_strlcpy(logs[n].name, entries[i]->d_name, sizeof(logs[n].name));
            logs[n++].modified = st.st_mtim;
        }
        free(entries[i]);
    }
    free(entries);
    if (n > OTX_SESSIONS_KEPT)
        qsort(logs, n, sizeof(*logs), session_log_age);
    int remaining = n;
    for (int i = 0; remaining > OTX_SESSIONS_KEPT && i < n; i++) {
        if (!strcmp(logs[i].name, ss.id))
            continue;
        int dir = OTX_OpenDir(parent, logs[i].name, 0);
        if (dir < 0)
            continue;
        int fd = openat(dir, "console.txt", O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
        if (fd >= 0 ? !flock(fd, LOCK_EX | LOCK_NB) : errno == ENOENT) {
            if (OTX_RemoveTreeAt(parent, logs[i].name, dir))
                remaining--;
        } else {
            close(dir);
        }
        if (fd >= 0)
            close(fd);
    }
    free(logs);
}

static int session_open_log(const char *sessions, const char *game, int map_index, char *why, size_t size)
{
    int parent = OTX_OpenRootDir("sessions", 0700);
    int session = -1, fd = -1, result = -1;
    if (parent < 0 || flock(parent, LOCK_EX | LOCK_NB) || mkdirat(parent, ss.id, 0700) ||
        (session = OTX_OpenDir(parent, ss.id, 0)) < 0)
        goto failed;
    fd = openat(session, "console.txt", O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
    int err = fd < 0 || flock(fd, LOCK_EX | LOCK_NB) ? errno : 0;
    session_trim_old(parent);
    if (err) {
        errno = err;
        goto failed;
    }
    struct stat opened, named;
    if (fstat(parent, &opened) || lstat(sessions, &named) ||
        opened.st_dev != named.st_dev || opened.st_ino != named.st_ino) {
        Q_strlcpy(why, "bot sessions directory changed", size);
        goto done;
    }
    // The console lock now protects this session while installed maps are copied.
    close(parent);
    parent = -1;
    int config = OTX_OpenDir(session, game, 0700);
    if (config < 0) {
        Q_snprintf(why, size, "cannot create bot session directory: %s", strerror(errno));
        goto done;
    }
    char path[64];
    Q_snprintf(path, sizeof(path), "/proc/self/fd/%d/otx_session.json", config);
    bool saved = OTX_PrepareSessionMaps(session, map_index, why, size) &&
                 OTX_WriteSnapshot(path, ss.id, why, size);
    close(config);
    if (!saved)
        goto done;
    if (fd <= 3) {
        result = fcntl(fd, F_DUPFD_CLOEXEC, 4);
        if (result < 0)
            goto failed;
    } else {
        result = fd;
        fd = -1;
    }
    goto done;
failed:
    Q_snprintf(why, size, "cannot create bot session log: %s", strerror(errno));
done:
    if (fd >= 0)
        close(fd);
    if (session >= 0)
        close(session);
    if (parent >= 0)
        close(parent);
    return result;
}

typedef enum {
    OTX_LAUNCH_STARTED,
    OTX_LAUNCH_PREPARATION_ERROR,
    OTX_LAUNCH_SERVER_ERROR,
} session_launch_result_t;

static int session_spawn(const char *map, int maxclients, const char *snapshot, int fd, int log,
                         session_launch_result_t *result)
{
    const oj_node_t *rt = OJ_Get(otx.manifest, "runtime");
    char exe[MAX_OSPATH], module[MAX_OSPATH], cwd[MAX_OSPATH], port[16], clients[16];
    if (Q_snprintf(exe, sizeof(exe), "%s/%s", otx.dir, OJ_GetStr(rt, "dedicated", "")) >= sizeof(exe) ||
        Q_snprintf(module, sizeof(module), "%s/%s", otx.dir, OJ_GetStr(rt, "module", "")) >= sizeof(module) ||
        Q_snprintf(cwd, sizeof(cwd), "%s/server", otx.dir) >= sizeof(cwd))
        return ENAMETOOLONG;
    Q_snprintf(port, sizeof(port), "%d", ss.port);
    Q_snprintf(clients, sizeof(clients), "%d", maxclients);
    const char *argv[] = {
        // addchdir_np starts the server in this generation's server directory.
        // Keep its data lookups short even for a deeply nested user profile.
        exe, "+set", "dedicated", "1", "+set", "basedir", ".", "+set", "libdir", ".",
        "+set", "homedir", ss.home, "+set", "game", OJ_GetStr(rt, "game", ""),
        "+set", "sys_forcegamelib", module,  // the normal search requires X_OK on the module
        "+set", "net_ip", "127.0.0.1", "+set", "net_enable_ipv6", "0",
        "+set", "net_port", port, "+set", "maxclients", clients,
        "+set", "q2prox_config_readonly", "1", "+set", "s_enable", "0",
        "+set", "otx_ipc_session", ss.id, "+set", "otx_ipc_snapshot", snapshot,
        "+set", "otx_ipc_fd", "3", "+exec", OJ_GetStr(rt, "local_cfg", "otx-local-session.cfg"),
        "+map", map, NULL,
    };
    posix_spawn_file_actions_t actions;
    int err = posix_spawn_file_actions_init(&actions);
    if (err)
        return err;
    if (!(err = posix_spawn_file_actions_adddup2(&actions, fd, 3)) &&
        !(err = posix_spawn_file_actions_adddup2(&actions, log, 1)) &&
        !(err = posix_spawn_file_actions_addclosefrom_np(&actions, 4)) &&
        !(err = posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0)) &&
        !(err = posix_spawn_file_actions_adddup2(&actions, 1, 2)) &&
        !(err = posix_spawn_file_actions_addchdir_np(&actions, cwd))) {
        err = posix_spawn(&ss.pid, exe, &actions, NULL, (char *const *)argv, environ);
        if (!err)
            *result = OTX_LAUNCH_STARTED;
        else if (err == ENOEXEC)
            *result = OTX_LAUNCH_SERVER_ERROR;
    }
    posix_spawn_file_actions_destroy(&actions);
    return err;
}

// The main thread has exclusive ownership of the child PID until waitpid.
static bool session_reap(int *status)
{
    pid_t pid;
    do {
        pid = waitpid(ss.pid, status, WNOHANG);
    } while (pid < 0 && errno == EINTR);
    if (pid != ss.pid) {
        if (pid >= 0 || errno != ECHILD)
            return false;
        *status = -1;
    }
    ss.pid = 0;
    return true;
}

static void session_join_worker(void)
{
    if (ss.worker_started) {
        atomic_store(&ss.stopping, true);
        session_wake();
        pthread_join(ss.thread, NULL);
        ss.worker_started = false;
    }
}

static void session_close_handles(void)
{
    session_join_worker();
    if (ss.channel >= 0)
        close(ss.channel);
    if (ss.wake[0] >= 0) {
        close(ss.wake[0]);
        close(ss.wake[1]);
    }
    ss.channel = ss.wake[0] = ss.wake[1] = -1;
    free(ss.request);
    free(ss.response);
    OJW_Free(&ss.stop_request);
    ss.request = ss.response = NULL;
    ss.req = REQ_IDLE;
    ss.channel_error = 0;
    ss.protocol_error = false;
}

static session_launch_result_t session_launch(const char *map, int maxclients, const char *snapshot,
                                              int log, char *why, size_t size)
{
    session_launch_result_t result = OTX_LAUNCH_PREPARATION_ERROR;
    int pair[2], err;
    OTX_UpdateTestPause();
    int probe = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, IPPROTO_UDP);
    err = probe < 0 || session_bind_port(probe, ss.port) ? errno : 0;
    if (probe >= 0)
        close(probe);
    if (err) {
        Q_snprintf(why, size, "Couldn't open dedicated server UDP port %d: %s", ss.port, strerror(err));
        return result;
    }
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, pair))
        goto fail;
    ss.channel = pair[0];
    err = 0;
    if (fcntl(ss.channel, F_SETFL, O_NONBLOCK) || pipe2(ss.wake, O_CLOEXEC | O_NONBLOCK))
        err = errno;
    if (!err) {
        atomic_store(&ss.stopping, false);
        err = pthread_create(&ss.thread, NULL, session_worker, NULL);
        ss.worker_started = !err;
    }
    if (!err) {
        int lock = OTX_LockRoot();
        if (lock < 0) {
            err = errno;
        } else {
            err = session_generation_is_active() ? session_spawn(map, maxclients, snapshot, pair[1], log, &result) : ESTALE;
            close(lock);
        }
    }
    close(pair[1]);
    if (!err)
        return result;
    errno = err;
fail:
    if (errno == ESTALE)
        Q_strlcpy(why, "the bot package changed during launch; try again", size);
    else if (errno == EWOULDBLOCK)
        Q_strlcpy(why, "cannot start the bot server: the bot directory is busy; try again", size);
    else
        Q_snprintf(why, size, "cannot start the bot server: %s", strerror(errno));
    session_close_handles();
    return result;
}

static void session_begin_stop(void)
{
    ss.stop_request = session_request("session_action", "{\"action\":\"stop\"}");
    atomic_store(&ss.stopping, true);
    session_wake();
    ss.state = OTXS_STOPPING;
    ss.started = Sys_Milliseconds();
    ss.stop_signal = 0;
    UI_OTXInvalidate();
}

static void session_read_exit_log(void)
{
    char log[MAX_OSPATH], line[256];
    if (Q_snprintf(log, sizeof(log), "%s/console.txt", ss.home) >= sizeof(log))
        return;
    FILE *f = fopen(log, "r");
    if (!f)
        return;
    while (fgets(line, sizeof(line), f)) {
        if (strncmp(line, "FATAL: ", 7))
            continue;
        line[strcspn(line, "\r\n")] = 0;
        Q_snprintf(ss.reason, sizeof(ss.reason), "the bot server exited: %s", line + 7);
    }
    fclose(f);
}

static bool session_stopped(void)
{
    int status = 0;
    if (session_reap(&status)) {
        if (ss.stop_failed && !ss.reject_generation)
            session_read_exit_log();
        if (status == -1)
            Com_Printf("OpenTDM-X: the bot server exit status is unavailable (ECHILD).\n");
        else if (WIFEXITED(status))
            Com_Printf("OpenTDM-X: the bot server exited (code %d).\n", WEXITSTATUS(status));
        else if (WIFSIGNALED(status))
            Com_Printf("OpenTDM-X: the bot server exited (signal %d).\n", WTERMSIG(status));
        return true;
    }
    unsigned elapsed = Sys_Milliseconds() - ss.started;
    int sig = elapsed >= OTX_KILL_MS ? SIGKILL : elapsed >= OTX_TERM_MS ? SIGTERM : 0;
    if (sig && sig != ss.stop_signal) {
        kill(ss.pid, sig);
        ss.stop_signal = sig;
    }
    return false;
}

static void session_fail(const char *reason)
{
    if (reason != ss.reason)
        Q_strlcpy(ss.reason, reason, sizeof(ss.reason));
    ss.stop_failed = true;
    session_begin_stop();
}

static void session_finish(bool failed)
{
    session_close_handles();
    if (OTX_SessionOwnsAddress(cls.servername) && cls.state > ca_disconnected)
        CL_Disconnect(ERR_DISCONNECT);
    ss.port = 0;
    ss.state = failed ? OTXS_FAILED : OTXS_NONE;
    if (failed) {
        if (ss.reject_generation && !ss.verified && ss.step < 3)
            OTX_UpdateHandshakeResult(ss.generation, false);
        Com_Printf("OpenTDM-X local game: %s\n", ss.reason);
    } else {
        Com_Printf("OpenTDM-X local game stopped.\n");
    }
    UI_OTXInvalidate();
}

static void session_exit_reason(int status)
{
    if (status == -1) {
        Q_strlcpy(ss.reason, "the bot server exit status is unavailable (ECHILD)", sizeof(ss.reason));
        return;
    }
    if (WIFSIGNALED(status)) {
        Q_snprintf(ss.reason, sizeof(ss.reason), "the bot server exited (signal %d)", WTERMSIG(status));
        return;
    }
    Q_snprintf(ss.reason, sizeof(ss.reason), "the bot server exited (code %d), see console.txt", WEXITSTATUS(status));
    session_read_exit_log();
}

static bool session_process_frame(void)
{
    if (ss.state == OTXS_STOPPING) {
        if (session_stopped())
            session_finish(ss.stop_failed);
        return false;
    }
    int status = 0;
    if (!session_reap(&status))
        return true;

    bool failed = false;
    if (ss.state == OTXS_STARTING) {
        char op[32];
        // The worker can publish a reply between the last frame and waitpid.
        session_join_worker();
        OJ_Free(session_take(op, sizeof(op), &failed));
    }
    if (!failed || !ss.reject_generation)
        session_exit_reason(status);
    session_finish(true);
    return false;
}

static void session_confirm(void)
{
    otx_handshake_result_t result = OTX_UpdateHandshakeResult(ss.generation, true);
    ss.verified = result == OTX_HANDSHAKE_SAVED || result == OTX_HANDSHAKE_CONFIRMED;
}
#endif // _WIN32

// ---------------------------------------------------------------- public

bool OTX_SessionStart(char *why, size_t size)
{
#if OTX_LINUX_SESSION
    if (!ss.pid && !session_generation_is_active())
        OTX_HostReload();
#endif
    const oj_node_t *ls = OJ_Get(otx.catalog, "local_session");
#if defined(_WIN32) || OTX_LINUX_SESSION
    const oj_node_t *mc = OJ_Get(ls, "maxclients");
    char map[64], snapshot[MAX_OSPATH], first[160];
    int map_index, maxclients, param;
#else
    char map[64], first[160];
    int map_index, param;
#endif
    bool ru = OTX_RussianUI();

    if (!otx.loaded) {
        Q_strlcpy(why, otx.error, size);
        return false;
    }
    if (!OTX_StateWritable()) {
        Q_strlcpy(why, "read-only test launch without its own homedir", size);
        return false;
    }
    if (ss.state == OTXS_STARTING || ss.state == OTXS_RUNNING || ss.state == OTXS_STOPPING) {
        otx_session_text(why, size, "a local game is already running", "своя игра уже запущена");
        return false;
    }
    if (OTX_InvalidParams(first, sizeof(first))) {
        Q_snprintf(why, size, ru ? "исправьте настройку: %s" : "fix this setting first: %s", first);
        return false;
    }
    param = OTX_ParamIndex(OJ_GetStr(ls, "start_map_param", ""));
    Q_strlcpy(map, param >= 0 ? OTX_ParamValue(param) : "", sizeof(map));
    map_index = OTX_MapIndex(map);
    if (map_index < 0) {
        Q_snprintf(why, size, ru ? "карта %s не поддерживается установленной версией ботов" :
                   "map %s is not supported by the installed bots", map);
        return false;
    }
    if (!OTX_MapEnsureClient(map_index, why, size))
        return false;
#if defined(_WIN32) || OTX_LINUX_SESSION
    param = OTX_ParamIndex(OJ_GetStr(mc, "param", ""));
    maxclients = (param >= 0 ? atoi(OTX_ParamValue(param)) : 0) + OJ_GetInt(mc, "plus", 2);
    maxclients = Q_clip(maxclients, OJ_GetInt(mc, "min", 4), OJ_GetInt(mc, "max", 32));
#ifdef _WIN32
    char sessions[MAX_OSPATH];
    if (!session_random_id(ss.id, sizeof(ss.id)) || !(ss.port = session_free_port())) {
        otx_session_text(why, size, "no free local port or randomness", "нет свободного локального порта");
        return false;
    }
    if (!OTX_RootPath(sessions, sizeof(sessions), "sessions"))
        return false;
    CreateDirectoryA(otx.root, NULL);
    CreateDirectoryA(sessions, NULL);
    Q_snprintf(ss.home, sizeof(ss.home), "%s/%s", sessions, ss.id);
    CreateDirectoryA(ss.home, NULL);
    Q_snprintf(snapshot, sizeof(snapshot), "%s/%s", ss.home, OJ_GetStr(OJ_Get(otx.manifest, "runtime"), "game", ""));
    CreateDirectoryA(snapshot, NULL);
    Q_strlcat(snapshot, "/otx_session.json", sizeof(snapshot));
    if (!OTX_PrepareSessionMaps(ss.home, map_index, why, size) ||
        !OTX_WriteSnapshot(snapshot, ss.id, why, size))
        return false;
    if (!session_launch(map, maxclients, snapshot, why, size)) {
        session_close_handles();
        return false;
    }
    Q_strlcpy(ss.package, otx.package_id, sizeof(ss.package));
#elif OTX_LINUX_SESSION
    char sessions[MAX_OSPATH];
    const char *game = OJ_GetStr(OJ_Get(otx.manifest, "runtime"), "game", "");
    if (!session_random_id(ss.id, sizeof(ss.id)) || !(ss.port = session_free_port())) {
        otx_session_text(why, size, "no free local port or randomness", "нет свободного локального порта");
        return false;
    }
    if (!OTX_RootPath(sessions, sizeof(sessions), "sessions") ||
        Q_snprintf(ss.home, sizeof(ss.home), "%s/%s", sessions, ss.id) >= sizeof(ss.home) ||
        Q_snprintf(snapshot, sizeof(snapshot), "%s/%s/otx_session.json", ss.home, game) >= sizeof(snapshot)) {
        Q_strlcpy(why, "bot session path is too long", size);
        return false;
    }
    int log = session_open_log(sessions, game, map_index, why, size);
    if (log < 0)
        return false;
    Q_strlcpy(ss.generation, otx.package_id, sizeof(ss.generation));
    Q_strlcpy(ss.snapshot, snapshot, sizeof(ss.snapshot));
    session_launch_result_t launch = session_launch(map, maxclients, snapshot, log, why, size);
    // The server inherits this file lock through stdout/stderr.
    close(log);
    if (launch != OTX_LAUNCH_STARTED) {
        ss.port = 0;
        ss.state = OTXS_FAILED;
        Q_strlcpy(ss.reason, why, sizeof(ss.reason));
        if (launch == OTX_LAUNCH_SERVER_ERROR)
            OTX_UpdateHandshakeResult(ss.generation, false);
        return false;
    }
    ss.stop_failed = false;
    ss.reject_generation = false;
#endif
    ss.state = OTXS_STARTING;
    ss.started = Sys_Milliseconds();
    ss.step = 0;
    ss.verified = false;
    ss.connect_sent = false;
    ss.desired_dirty = false;
    ss.apply_now = ss.apply_inflight = ss.apply_sent_now = false;
    ss.reason[0] = 0;
    OJ_Free(ss.status);
    OJ_Free(ss.base);
    ss.status = ss.base = NULL;
#ifdef _WIN32
    session_trim_old();
#endif
    Com_Printf("OpenTDM-X local game: starting %s on 127.0.0.1:%d (%s)\n", map, ss.port, otx.version);
    UI_OTXInvalidate();
    return true;
#else
    otx_session_text(why, size, "local games need Windows", "своя игра доступна только в Windows");
    return false;
#endif
}

void OTX_SessionStop(void)
{
#ifdef _WIN32
    if (ss.state == OTXS_NONE || ss.state == OTXS_FAILED)
        return;
    if (OTX_SessionOwnsAddress(cls.servername) && cls.state > ca_disconnected)
        CL_Disconnect(ERR_DISCONNECT);
    if (ss.connected && ss.req != REQ_QUEUED)
        session_send("session_action", "{\"action\":\"stop\"}");
    ss.state = OTXS_STOPPING;
    ss.started = Sys_Milliseconds();
    UI_OTXInvalidate();
#elif OTX_LINUX_SESSION
    if (!ss.pid || ss.state == OTXS_STOPPING)
        return;
    if (OTX_SessionOwnsAddress(cls.servername) && cls.state > ca_disconnected)
        CL_Disconnect(ERR_DISCONNECT);
    session_begin_stop();
#endif
}

bool OTX_SessionRunning(void)
{
    return ss.state == OTXS_STARTING || ss.state == OTXS_RUNNING;
}

bool OTX_SessionOwnedProcessRunning(void)
{
#ifdef _WIN32
    return ss.process && WaitForSingleObject(ss.process, 0) == WAIT_TIMEOUT;
#elif OTX_LINUX_SESSION
    return ss.pid > 0;
#else
    return false;
#endif
}

otx_session_state_t OTX_SessionState(void)
{
    return ss.state;
}

bool OTX_SessionOwnsAddress(const char *address)
{
    char mine[32];
    if (!ss.port)
        return false;
    Q_snprintf(mine, sizeof(mine), "127.0.0.1:%d", ss.port);
    return !strcmp(address, mine);
}

void OTX_SessionReturn(void)
{
    char addr[32];
    if (ss.state != OTXS_RUNNING)
        return;
    if (OTX_SessionOwnsAddress(cls.servername) && cls.state == ca_active) {
        UI_ForceMenuOff();
        return;
    }
    Q_snprintf(addr, sizeof(addr), "127.0.0.1:%d", ss.port);
    Cbuf_AddText(&cmd_buffer, va("forcemenuoff; connect %s\n", addr));
}

static int session_bot_count(void)
{
    return OJ_Len(OJ_Get(OJ_Get(ss.status, "result"), "bots"));
}

void OTX_SessionStatusText(char *out, size_t size)
{
    bool ru = OTX_RussianUI();
    switch (ss.state) {
    case OTXS_NONE:
        otx_session_text(out, size, "not running", "не запущена");
        break;
    case OTXS_STARTING:
        otx_session_text(out, size, "starting...", "запускается...");
        break;
    case OTXS_STOPPING:
        otx_session_text(out, size, "stopping...", "останавливается...");
        break;
    case OTXS_FAILED:
        Q_snprintf(out, size, ru ? "не удалась: %s" : "failed: %s", ss.reason);
        break;
    case OTXS_RUNNING: {
        const char *phase = OJ_GetStr(OJ_Get(ss.status, "result"), "phase", "");
        static const char *const ph[][3] = {
            { "warmup", "warmup", "разминка" }, { "countdown", "countdown", "отсчёт" },
            { "playing", "match", "матч" }, { "overtime", "overtime", "овертайм" },
            { "sudden_death", "sudden death", "до первого фрага" }, { "timeout", "timeout", "пауза" },
            { "scoreboard", "results", "итоги" },
        };
        const char *shown = phase;
        for (int k = 0; k < q_countof(ph); k++)
            if (!strcmp(ph[k][0], phase))
                shown = ph[k][ru ? 2 : 1];
        Q_snprintf(out, size, ru ? "%s, %s, ботов: %d" : "%s, %s, %d bots",
                   OJ_GetStr(OJ_Get(ss.status, "result"), "map", "?"), shown, session_bot_count());
        break;
    }
    }
}

// Ids the server holds for the next warmup, comma separated.
void OTX_SessionPendingIds(char *out, size_t size)
{
    const oj_node_t *ids = OJ_Get(OJ_Get(OJ_Get(ss.status, "result"), "pending"), "ids");
    *out = 0;
    for (int k = 0; ss.state == OTXS_RUNNING && k < OJ_Len(ids); k++)
        Q_strlcat(out, va("%s%s", k ? ", " : "", OJ_Str(OJ_At(ids, k), "")), size);
}

// Phase of the owned local game ("none" without one), for scripts.
const char *OTX_SessionPhase(void)
{
    return ss.state == OTXS_RUNNING ? OJ_GetStr(OJ_Get(ss.status, "result"), "phase", "starting") :
           ss.state == OTXS_STARTING ? "starting" : "none";
}

bool OTX_SessionPending(void)
{
    return ss.state == OTXS_RUNNING && OJ_GetInt(OJ_Get(OJ_Get(ss.status, "result"), "pending"), "count", 0) > 0;
}

void OTX_SessionPendingText(char *out, size_t size)
{
    int n = OJ_GetInt(OJ_Get(OJ_Get(ss.status, "result"), "pending"), "count", 0);
    Q_snprintf(out, size, OTX_RussianUI() ? "изменений до следующей разминки: %d" : "%d changes wait for the next warmup", n);
}

void OTX_SessionDesiredChanged(void)
{
    if (ss.state == OTXS_RUNNING) {
        ss.desired_dirty = true;
        ss.desired_dirty_at = Sys_Milliseconds();
    }
}

void OTX_SessionApplyNow(void)
{
    if (ss.state == OTXS_RUNNING) {
        ss.apply_now = true;
        ss.desired_dirty = true;
        ss.desired_dirty_at = 0;
    }
}

#if defined(_WIN32) || OTX_LINUX_SESSION
// Desired values differing from the acknowledged server base.
static char *session_changes(int *count)
{
    oj_writer_t w = { 0 };
    char rotation[OTX_VALUE_MAX];
    const oj_node_t *values = OJ_Get(OJ_Get(ss.base, "result"), "values");
    *count = 0;
    OJW_Open(&w, '{');
    for (int i = 0; i < otx.num_params; i++) {
        const char *base;
        if (!otx.params[i].server_cvar)
            continue;
        base = OJ_GetStr(values, otx.params[i].id, NULL);
        const char *value = OTX_SessionParamValue(i, rotation);
        if (base && !strcmp(base, value))
            continue;
        OJW_KeyStr(&w, otx.params[i].id, value);
        (*count)++;
    }
    OJW_Close(&w, '}');
    if (w.bad) {
        OJW_Free(&w);
        return NULL;
    }
    return w.buf;
}

// The complete desired difference with the generation of the base it was
// taken against, also when it is empty: it replaces whatever the server
// still holds pending, and a server whose values moved since refuses it.
static char *session_apply_args(void)
{
    int count;
    char *values = session_changes(&count), *args = NULL;
    if (values && (args = malloc(strlen(values) + 80)))
        sprintf(args, "{\"when\":\"%s\",\"base_generation\":%d,\"values\":%s}", ss.apply_now ? "now" : "safe",
                OJ_GetInt(OJ_Get(ss.base, "result"), "settings_generation", -1), values);
    free(values);
    return args;
}

// After an apply: a stale base (status "stale") or a failed request (NULL)
// keeps the desire dirty, so the latest desired values go again against a
// fresh base, still "now" if they were; the base is read again in any case.
static void session_apply_done(const char *status)
{
    if (!status || !strcmp(status, "stale")) {
        ss.desired_dirty = true;
        ss.desired_dirty_at = 0;
        ss.apply_now |= ss.apply_sent_now;
    }
    ss.apply_inflight = ss.apply_sent_now = false;
    ss.last_poll = 0;
    OJ_Free(ss.base);
    ss.base = NULL;
}

#if OTX_LINUX_SESSION
static bool session_ipc_compatible(const oj_node_t *range)
{
    const oj_node_t *min = OJ_At(range, 0), *max = OJ_At(range, 1);
    if (!range || range->type != OJ_ARRAY || OJ_Len(range) != 2 ||
        min->type != OJ_NUMBER || max->type != OJ_NUMBER)
        return false;
    char *end_min, *end_max;
    errno = 0;
    long low = strtol(min->str, &end_min, 10), high = strtol(max->str, &end_max, 10);
    return !errno && !*end_min && !*end_max && low >= 0 && low <= OTX_HOST_IPC && high >= OTX_HOST_IPC;
}
#endif

static void session_handshake(const char *op, oj_node_t *root)
{
    const oj_node_t *res = OJ_Get(root, "result");
#ifdef _WIN32
    char path[MAX_OSPATH], err[128];
#else
    char err[128];
#endif
    if (!strcmp(op, "capabilities")) {
        const oj_node_t *ipc = OJ_Get(res, "ipc");
#ifdef _WIN32
        if (atoi(OJ_Str(OJ_At(ipc, 0), "99")) > OTX_HOST_IPC || atoi(OJ_Str(OJ_At(ipc, 1), "0")) < OTX_HOST_IPC) {
#else
        if (!session_ipc_compatible(ipc)) {
#endif
            session_fail("incompatible bot server protocol");
            return;
        }
        ss.step = 1;
        session_send("get_status", NULL);
    } else if (!strcmp(op, "get_status")) {
        OJ_Free(ss.status);
        ss.status = NULL;
        if (strcmp(OJ_GetStr(OJ_Get(res, "snapshot"), "status", ""), "applied")) {
            session_fail(va("the bot server refused the settings (%s)", OJ_GetStr(OJ_Get(res, "snapshot"), "status", "?")));
            return;
        }
        ss.step = 2;
        session_send("get_settings", NULL);
    } else if (!strcmp(op, "get_settings")) {
        // read-back must equal the snapshot that was written
        oj_node_t *snap;
        const oj_node_t *got = OJ_Get(res, "values"), *want;
#ifdef _WIN32
        Q_snprintf(path, sizeof(path), "%s/%s/otx_session.json", ss.home,
                   OJ_GetStr(OJ_Get(otx.manifest, "runtime"), "game", ""));
        snap = OJ_LoadFile(path, 4 << 20, err, sizeof(err));
        want = OJ_Get(snap, "values");
#else
        snap = OJ_LoadFile(ss.snapshot, 4 << 20, err, sizeof(err));
        want = OJ_Get(snap, "values");
        if (!want || want->type != OJ_OBJECT || !got || got->type != OJ_OBJECT) {
            OJ_Free(snap);
            session_fail("missing bot server settings or session snapshot");
            return;
        }
#endif
        for (int k = 0; k < OJ_Len(want); k++) {
            const oj_node_t *v = OJ_At(want, k);
#ifdef _WIN32
            if (strcmp(OJ_GetStr(got, v->key, ""), OJ_Str(v, ""))) {
#else
            const oj_node_t *observed = OJ_Get(got, v->key);
            if (!observed || observed->type != OJ_STRING || strcmp(observed->str, OJ_Str(v, ""))) {
#endif
                session_fail(va("setting %s did not reach the bot server", v->key));
                OJ_Free(snap);
                return;
            }
        }
        OJ_Free(snap);
        ss.step = 3;
    }
}

#endif

void OTX_SessionFrame(void)
{
#if defined(_WIN32) || OTX_LINUX_SESSION
    char op[32];
    bool failed = false;
    oj_node_t *root;
    unsigned now = Sys_Milliseconds();

#ifdef _WIN32
    if (pending_result.package[0] && (int)(now - pending_result.retry_at) >= 0) {
        if (OTX_UpdateHandshakeResult(pending_result.package, pending_result.ok, pending_result.reason))
            pending_result.package[0] = 0;
        pending_result.retry_at = now + 2000;
    }
#endif

    if (ss.state == OTXS_NONE || ss.state == OTXS_FAILED)
        return;
#ifdef _WIN32
    if (ss.process && WaitForSingleObject(ss.process, 0) == WAIT_OBJECT_0) {
        bool expected = ss.state == OTXS_STOPPING;
        DWORD code = 0;
        GetExitCodeProcess(ss.process, &code);
        session_close_handles();
        if (expected) {
            ss.state = OTXS_NONE;
            Com_Printf("OpenTDM-X local game stopped.\n");
        } else {
            Q_snprintf(ss.reason, sizeof(ss.reason), "the bot server exited (code %lu)", code);
            ss.state = OTXS_FAILED;
            if (!ss.verified)
                session_report(false);
            Com_Printf("OpenTDM-X local game: %s\n", ss.reason);
        }
        UI_OTXInvalidate();
        return;
    }
#else
    if (!session_process_frame())
        return;
#endif
    root = session_take(op, sizeof(op), &failed);
#ifndef _WIN32
    if (failed && (ss.state == OTXS_STARTING || ss.protocol_error)) {
        session_fail(ss.reason);
        return;
    }
#endif
    if (failed && ss.apply_inflight && !strcmp(op, "apply_settings"))
        session_apply_done(NULL);
    if (failed && ss.state == OTXS_STARTING) {
        session_fail(ss.reason[0] ? ss.reason : "the bot server stopped answering");
        return;
    }
    switch (ss.state) {
    case OTXS_STARTING:
#if OTX_LINUX_SESSION
        if (now - ss.started >= OTX_READY_TIMEOUT) {
            ss.reject_generation = true;
            Com_Printf("OpenTDM-X: stopping after %u ms waiting for server readiness.\n", now - ss.started);
            session_fail("the bot server did not become ready in time");
            break;
        }
#endif
        if (root) {
            session_handshake(op, root);
            if (ss.step == 3 && ss.state == OTXS_STARTING) {
                ss.state = OTXS_RUNNING;
#ifdef _WIN32
                ss.verified = true;
                session_report(true);
#else
                session_confirm();
#endif
                ss.last_poll = 0;
                Cbuf_AddText(&cmd_buffer, va("forcemenuoff; connect 127.0.0.1:%d\n", ss.port));
                ss.connect_sent = true;
                UI_OTXInvalidate();
            }
#ifdef _WIN32
        } else if (ss.connected && ss.step == 0 && ss.req == REQ_IDLE) {
#else
        } else if (ss.step == 0 && ss.req == REQ_IDLE) {
#endif
            session_send("capabilities", NULL);
#ifdef _WIN32
        } else if (now - ss.started > OTX_READY_TIMEOUT) {
            session_fail("the bot server did not become ready in time");
#endif
        }
        break;
    case OTXS_RUNNING:
        if (!root && ss.req == REQ_QUEUED && now - ss.request_at >= 30000) {
#if OTX_LINUX_SESSION
            Com_Printf("OpenTDM-X: stopping after %u ms waiting for %s.\n", now - ss.request_at, ss.pending_op);
#endif
            session_fail("the bot server did not answer the request within 30 seconds");
            return;
        }
        if (root) {
            const oj_node_t *res = OJ_Get(root, "result");
            if (!strcmp(op, "get_status")) {
                // an effective value changed on the server (e.g. the pending
                // set applied at warmup): the base must be read again
                if (ss.base && OJ_GetInt(res, "settings_generation", -1) !=
                               OJ_GetInt(OJ_Get(ss.base, "result"), "settings_generation", -2)) {
                    OJ_Free(ss.base);
                    ss.base = NULL;
                }
                OJ_Free(ss.status);
                ss.status = root;
                root = NULL;
                UI_OTXInvalidate();
            } else if (!strcmp(op, "get_settings")) {
                OJ_Free(ss.base);
                ss.base = root;
                root = NULL;
            } else if (!strcmp(op, "apply_settings")) {
                const char *st = OJ_GetStr(res, "status", "");
                if (!strcmp(st, "rejected"))
                    Com_Printf("OpenTDM-X: the bot server rejected the changed settings (%s).\n",
                               OJ_GetStr(OJ_At(OJ_Get(res, "rejected"), 0), "id", "?"));
                session_apply_done(st);   // refresh status and base next
            }
        } else if (ss.req == REQ_IDLE) {
            if (!ss.base) {
                session_send("get_settings", NULL);
            } else if (ss.desired_dirty && now - ss.desired_dirty_at > OTX_APPLY_DELAY_MS) {
                char *args = session_apply_args();
                ss.desired_dirty = false;
                ss.apply_sent_now = ss.apply_now;
                ss.apply_now = false;
                ss.apply_inflight = args && session_send("apply_settings", args);
                if (!ss.apply_inflight) {
                    // nothing went out: keep the desire for the next try
                    session_apply_done(NULL);
                    ss.desired_dirty_at = now;
                }
                free(args);
            } else if (now - ss.last_poll > OTX_POLL_MS) {
                ss.last_poll = now;
                session_send("get_status", NULL);
            }
        }
        break;
#ifdef _WIN32
    case OTXS_STOPPING:
        if (now - ss.started > 8000) {
            // the module did not stop itself: end only our own process tree
            if (ss.job)
                TerminateJobObject(ss.job, 0);
            else if (ss.process)
                TerminateProcess(ss.process, 0);
        }
        break;
#endif
    default:
        break;
    }
    OJ_Free(root);
#endif
}

void OTX_SessionInit(void)
{
    memset(&ss, 0, sizeof(ss));
#ifdef _WIN32
    InitializeCriticalSection(&ss.lock);
#elif OTX_LINUX_SESSION
    ss.channel = ss.wake[0] = ss.wake[1] = -1;
    atomic_init(&ss.stopping, false);
    pthread_mutex_init(&ss.lock, NULL);
#endif
}

void OTX_SessionShutdown(void)
{
#ifdef _WIN32
    if (ss.process && ss.connected && ss.req != REQ_QUEUED) {
        session_send("session_action", "{\"action\":\"stop\"}");
        WaitForSingleObject(ss.process, 3000);
    }
    session_close_handles();
    if (ss.wake)
        CloseHandle(ss.wake);
    DeleteCriticalSection(&ss.lock);
#elif OTX_LINUX_SESSION
    if (ss.pid > 0) {
        if (ss.state != OTXS_STOPPING)
            session_begin_stop();
        while (!session_stopped())
            Sys_Sleep(10);
    }
    if (ss.state == OTXS_STOPPING && ss.stop_failed)
        session_finish(true);
    else
        session_close_handles();
    pthread_mutex_destroy(&ss.lock);
#endif
    OJ_Free(ss.status);
    OJ_Free(ss.base);
    memset(&ss, 0, sizeof(ss));
}
