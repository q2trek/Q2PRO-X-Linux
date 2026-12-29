/* SPDX-License-Identifier: GPL-2.0-or-later */

#include "shared/shared.h"
#include "system/system.h"

#include <signal.h>
#include <stdint.h>
#include <ucontext.h>
#include <unistd.h>

// Linux can send these codes even when building against older libc headers.
#ifdef SEGV_CPERR
#define SEGV_LAST_ADDRESS_CODE (SEGV_CPERR - 1)
#else
#define SEGV_LAST_ADDRESS_CODE 9
#endif
#ifdef SEGV_MTEAERR
#define SEGV_ASYNC_MTE_CODE SEGV_MTEAERR
#else
#define SEGV_ASYNC_MTE_CODE 8
#endif

static const struct {
    int number;
    const char *name;
    int last_fault_code;
} crash_signals[] = {
    { SIGSEGV, "SIGSEGV", SEGV_LAST_ADDRESS_CODE },
    { SIGBUS,  "SIGBUS",  BUS_MCEERR_AO },
    { SIGILL,  "SIGILL",  ILL_BADIADDR },
    { SIGFPE,  "SIGFPE",  FPE_FLTSUB },
    { SIGABRT, "SIGABRT", 0 },
};

static char *append_text(char *out, const char *text)
{
    while (*text)
        *out++ = *text++;
    return out;
}

static char *append_address(char *out, uintptr_t address)
{
    static const char digits[] = "0123456789abcdef";
    char reversed[2 * sizeof(address)];
    size_t n = 0;

    do {
        reversed[n++] = digits[address & 15];
        address >>= 4;
    } while (address);

    out = append_text(out, "0x");
    while (n)
        *out++ = reversed[--n];
    return out;
}

static char *append_pc(char *out, const ucontext_t *context)
{
#if defined(__x86_64__)
    return append_address(out, context->uc_mcontext.gregs[REG_RIP]);
#elif defined(__aarch64__)
    return append_address(out, context->uc_mcontext.pc);
#else
    return append_text(out, "n/a");
#endif
}

static void crash_handler(int sig, siginfo_t *info, void *context)
{
    for (size_t i = 0; i < q_countof(crash_signals); i++) {
        if (crash_signals[i].number != sig)
            continue;

        // The Linux fault-code ranges start at 1. SIGFPE has two additional codes.
        int code = info->si_code;
        bool has_address = (code >= 1 && code <= crash_signals[i].last_fault_code) ||
                           (sig == SIGFPE && (code == FPE_FLTUNK || code == FPE_CONDTRAP));
        if (sig == SIGSEGV && code == SEGV_ASYNC_MTE_CODE)
            has_address = false;

        char line[128];
        char *out = append_text(line, "Crash: ");
        out = append_text(out, crash_signals[i].name);
        out = append_text(out, " address=");
        out = has_address ? append_address(out, (uintptr_t)info->si_addr) : append_text(out, "n/a");
        out = append_text(out, " pc=");
        out = append_pc(out, context);
        out = append_text(out, "; see CRASH section in README\n");

        ssize_t written = write(STDERR_FILENO, line, out - line);
        (void)written;
        break;
    }

    // SA_RESETHAND has restored the default action. Delivery follows sigreturn.
    raise(sig);
}

void Sys_InitCrashHandler(void)
{
    static char signal_stack[64 * 1024];
    stack_t stack = { .ss_sp = signal_stack, .ss_size = sizeof(signal_stack) };
    struct sigaction action = {
        .sa_sigaction = crash_handler,
        .sa_flags = SA_SIGINFO | SA_ONSTACK | SA_RESETHAND,
    };

    if (sigaltstack(&stack, NULL) < 0)
        return;

    sigfillset(&action.sa_mask);
    for (size_t i = 0; i < q_countof(crash_signals); i++)
        sigaction(crash_signals[i].number, &action, NULL);
}
