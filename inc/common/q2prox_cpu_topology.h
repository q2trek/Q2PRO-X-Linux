/*
===========================================================================
Q2PRO-X — which logical CPUs are the fast ones.

AVFX has read the processor topology since 1.5: `GetLogicalProcessorInformationEx`
gives an EfficiencyClass per physical core, the highest class is what Intel and
Snapdragon call a P-core, and its job pool prefers those and one thread per SMT
sibling group before it doubles up.

The map generator wants the same answer for a different reason - how many
threads to give the compiler, and how many oracle workers to run - so the
detection is here rather than copied. It is the ANSWER that is shared; who acts
on it, and how, stays where it belongs. Nothing in this file knows about jobs,
cvars, the renderer or the client.

Best effort by design: a machine whose topology cannot be read is reported as
one class of equal CPUs, which is what every non-hybrid machine is anyway.
===========================================================================
*/

#pragma once

#include <stdbool.h>

/* Maximum number of entries returned by the topology table. */
#define Q2PROX_CPU_MAX      64

typedef struct {
    int  cpu_index;             /* logical CPU number (group 0 on Windows)  */
    int  efficiency_class;      /* higher is faster; hybrids report 2+      */
    int  smt_sibling_group;     /* logical CPUs of one physical core share  */
} q2prox_cpu_t;

/*
 * The machine's logical CPUs, in the order the OS reported them.
 *
 * Returns how many were written. Zero means the topology could not be read,
 * and a caller that gets zero should fall back to treating every CPU as equal
 * rather than refusing to run.
 */
int Q2PROX_Cpu_Topology(q2prox_cpu_t *out, int max);

#ifdef __linux__
#include <sched.h>

typedef struct {
    int logical;
    int physical;              /* 0 if the core count is unknown */
} q2prox_cpu_counts_t;

/* Read an explicit sysfs root and affinity mask without using the cache.
 * Writes up to Q2PROX_CPU_MAX entries. Counts cover the whole mask. */
q2prox_cpu_counts_t Q2PROX_Cpu_ReadLinux(const char *sysfs, size_t setsize,
                                       const cpu_set_t *allowed,
                                       q2prox_cpu_t out[Q2PROX_CPU_MAX]);

/* Counts for the calling thread's affinity on the first topology query. */
q2prox_cpu_counts_t Q2PROX_Cpu_LinuxCounts(void);
#endif

/* The highest efficiency class present: anything below it is an E-core. */
int Q2PROX_Cpu_PerformanceClass(void);

/*
 * How many logical CPUs are performance cores.
 *
 * The number to size a thread pool or a compiler's `-threads` by. At least 1
 * always, and the count of every logical CPU when the topology is unknown.
 */
int Q2PROX_Cpu_PerformanceCount(void);

/*
 * Preferred CPUs in the order a pool should take them: one per physical
 * P-core first, then their SMT siblings, then E-cores when `with_ecores`.
 *
 * CPU 0 is left out - it is where the main thread lives.
 */
int Q2PROX_Cpu_PreferredOrder(int *out, int max, bool with_ecores);
