/*
===========================================================================
Q2PRO-X — which logical CPUs are the fast ones.

Lifted verbatim in behaviour from AVFX's job pool, which has read this since
1.5. Two callers now want the same answer - the pool, and the map generator
deciding how many threads to give a compiler - and one detection with two
readers is the only arrangement in which they cannot come to disagree about
what a P-core is.

The EfficiencyClass byte is read through an overlay rather than by name: it was
added in Windows 10 and older mingw headers do not declare it, while the field
offset inside PROCESSOR_RELATIONSHIP (Flags, EfficiencyClass, Reserved[20],
GroupCount, GroupMask) has been stable since it appeared.
===========================================================================
*/

#include "common/q2prox_cpu_topology.h"

#include <stdlib.h>
#include <string.h>

#ifdef __linux__
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#endif

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#endif

#ifdef __linux__
static q2prox_cpu_t s_cpu_fallback[Q2PROX_CPU_MAX];
static q2prox_cpu_t *s_cpus = s_cpu_fallback;
#else
static q2prox_cpu_t s_cpus[Q2PROX_CPU_MAX];
#endif
static int          s_count;
static bool         s_queried;

#ifdef __linux__
typedef struct {
    q2prox_cpu_counts_t counts;
    int performance_class;
    int performance_count;
} linux_topology_t;

static linux_topology_t s_linux;

static char *read_sysfs_line(const char *sysfs, const char *relative, bool allow_trailing_nul)
{
    char path[PATH_MAX];
    int len = snprintf(path, sizeof(path), "%s/%s", sysfs, relative);
    FILE *file = len >= 0 && (size_t)len < sizeof(path) ? fopen(path, "r") : NULL;
    if (!file)
        return NULL;

    char *line = NULL;
    size_t capacity = 0;
    ssize_t length = getline(&line, &capacity, file);
    int next = fgetc(file);
    /* Accept LF+NUL for core_cpus_list compatibility. A full v6.12 read ends at LF. */
    if (allow_trailing_nul && next == '\0' && length > 0 && line[length - 1] == '\n')
        next = fgetc(file);
    if (length < 0 || memchr(line, '\0', length) || next != EOF || ferror(file)) {
        free(line);
        line = NULL;
    }
    fclose(file);
    return line;
}

static int cpu_number(char *text, char **end)
{
    if (*text < '0' || *text > '9') {
        *end = text;
        return -1;
    }

    errno = 0;
    long number = strtol(text, end, 10);
    return !errno && number <= INT_MAX ? number : -1;
}

static bool value_end(const char *text)
{
    return !*text || (*text == '\n' && !text[1]);
}

static bool parse_cpu_list(char *text, size_t setsize, cpu_set_t *set)
{
    CPU_ZERO_S(setsize, set);

    do {
        char *end;
        int first = cpu_number(text, &end);
        int last = first;
        if (*end == '-')
            last = cpu_number(end + 1, &end);
        if (first < 0 || last < first)
            return false;

        for (size_t cpu = first; cpu <= (size_t)last && cpu < setsize * CHAR_BIT; cpu++)
            CPU_SET_S(cpu, setsize, set);

        if (*end != ',')
            return value_end(end);
        text = end + 1;
    } while (true);
}

static bool read_cpu_list(const char *sysfs, const char *relative,
                          size_t setsize, cpu_set_t *set, bool allow_trailing_nul)
{
    char *line = read_sysfs_line(sysfs, relative, allow_trailing_nul);
    bool ok = line && parse_cpu_list(line, setsize, set);
    free(line);
    return ok;
}

static int read_topology_id(const char *sysfs, int cpu, const char *name)
{
    char relative[128];
    snprintf(relative, sizeof(relative), "devices/system/cpu/cpu%d/topology/%s", cpu, name);
    char *line = read_sysfs_line(sysfs, relative, false);
    if (!line)
        return -1;

    char *end;
    int id = cpu_number(line, &end);
    if (!value_end(end))
        id = -1;
    free(line);
    return id;
}

/* Links store CPU numbers plus one, leaving zero for CPUs with no sibling list. */
static size_t core_leader(const size_t *links, size_t cpu)
{
    while (links[cpu] && links[cpu] != cpu + 1)
        cpu = links[cpu] - 1;
    return cpu;
}

static void read_core_links(const char *sysfs, size_t setsize,
                            const cpu_set_t *allowed, size_t *links)
{
    cpu_set_t *siblings = malloc(setsize);
    if (!siblings)
        return;

    size_t ncpus = setsize * CHAR_BIT;
    for (size_t cpu = 0; cpu < ncpus; cpu++) {
        if (!CPU_ISSET_S(cpu, setsize, allowed))
            continue;

        char relative[128];
        snprintf(relative, sizeof(relative), "devices/system/cpu/cpu%zu/topology/core_cpus_list", cpu);
        if (!read_cpu_list(sysfs, relative, setsize, siblings, true) || !CPU_ISSET_S(cpu, setsize, siblings))
            continue;

        size_t leader = core_leader(links, cpu);
        for (size_t sibling = 0; sibling < ncpus; sibling++)
            if (CPU_ISSET_S(sibling, setsize, siblings) && CPU_ISSET_S(sibling, setsize, allowed))
                links[core_leader(links, sibling)] = leader + 1;
    }
    free(siblings);
}

typedef struct {
    size_t leader;
    int package;
    int core;
} linux_core_t;

static bool same_core(linux_core_t a, linux_core_t b)
{
    if (a.leader || b.leader)
        return a.leader == b.leader;
    return a.package >= 0 && a.core >= 0 && a.package == b.package && a.core == b.core;
}

static linux_topology_t read_linux(const char *sysfs, size_t setsize,
                                   const cpu_set_t *allowed, q2prox_cpu_t *out, int max)
{
    cpu_set_t *online = malloc(setsize);
    cpu_set_t *fast = malloc(setsize);
    cpu_set_t *efficient = malloc(setsize);
    if (online && read_cpu_list(sysfs, "devices/system/cpu/online", setsize, online, false)) {
        CPU_AND_S(setsize, online, online, allowed);
        allowed = online;
    }
    bool have_fast = fast && read_cpu_list(sysfs, "devices/cpu_core/cpus", setsize, fast, false);
    bool have_efficient = efficient && read_cpu_list(sysfs, "devices/cpu_atom/cpus", setsize, efficient, false);

    int logical = CPU_COUNT_S(setsize, allowed);
    linux_core_t *cores = calloc(logical, sizeof(*cores));
    size_t *links = cores && logical ? calloc(setsize * CHAR_BIT, sizeof(*links)) : NULL;
    if (links)
        read_core_links(sysfs, setsize, allowed, links);

    bool complete = cores != NULL;
    int groups = 0, entries = 0;
    int class_counts[3] = { 0 };
    for (size_t cpu = 0; cpu < setsize * CHAR_BIT; cpu++) {
        if (!CPU_ISSET_S(cpu, setsize, allowed))
            continue;

        int group = groups;
        if (cores) {
            linux_core_t key = { .leader = links && links[cpu] ? core_leader(links, cpu) + 1 : 0 };
            if (!key.leader) {
                key.package = read_topology_id(sysfs, cpu, "physical_package_id");
                key.core = read_topology_id(sysfs, cpu, "core_id");
                if (key.package < 0 || key.core < 0)
                    complete = false;
            }
            for (group = 0; group < groups; group++)
                if (same_core(cores[group], key))
                    break;
            if (group == groups)
                cores[group] = key;
        }
        if (group == groups)
            groups++;

        int efficiency_class = 0;
        if (have_fast && CPU_ISSET_S(cpu, setsize, fast))
            efficiency_class = 2;
        else if (have_efficient && CPU_ISSET_S(cpu, setsize, efficient))
            efficiency_class = 1;
        class_counts[efficiency_class]++;
        if (entries < max)
            out[entries++] = (q2prox_cpu_t){ cpu, efficiency_class, group };
    }

    free(links);
    free(cores);
    free(efficient);
    free(fast);
    free(online);
    int highest = class_counts[2] ? 2 : class_counts[1] ? 1 : 0;
    return (linux_topology_t){ { logical, complete ? groups : 0 }, highest, class_counts[highest] };
}

q2prox_cpu_counts_t Q2PROX_Cpu_ReadLinux(const char *sysfs, size_t setsize,
                                       const cpu_set_t *allowed,
                                       q2prox_cpu_t out[Q2PROX_CPU_MAX])
{
    return read_linux(sysfs, setsize, allowed, out, Q2PROX_CPU_MAX).counts;
}

static void query_linux(void)
{
    for (int ncpus = CPU_SETSIZE; ; ncpus *= 2) {
        size_t size = CPU_ALLOC_SIZE(ncpus);
        cpu_set_t *allowed = CPU_ALLOC(ncpus);
        if (!allowed)
            return;

        int rc = sched_getaffinity(0, size, allowed);
        int error = errno;
        if (!rc) {
            int capacity = Q2PROX_CPU_MAX;
            int available = CPU_COUNT_S(size, allowed);
            if (available > capacity) {
                q2prox_cpu_t *cpus = calloc(available, sizeof(*cpus));
                if (cpus) {
                    s_cpus = cpus;
                    capacity = available;
                }
            }
            s_linux = read_linux("/sys", size, allowed, s_cpus, capacity);
            s_count = s_linux.counts.logical < capacity ? s_linux.counts.logical : capacity;
        }
        CPU_FREE(allowed);
        if (!rc || error != EINVAL || ncpus > INT_MAX / 2)
            return;
    }
}
#endif

static void query(void)
{
    if (s_queried)
        return;
    s_queried = true;
    s_count = 0;

#ifdef _WIN32
    DWORD len = 0;
    GetLogicalProcessorInformationEx(RelationProcessorCore, NULL, &len);
    if (!len)
        return;

    SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX *buf = malloc(len);
    if (!buf)
        return;
    if (!GetLogicalProcessorInformationEx(RelationProcessorCore, buf, &len)) {
        free(buf);
        return;
    }

    int next_smt_group = 0;
    BYTE *p = (BYTE *)buf;
    BYTE *end = p + len;
    while (p < end) {
        SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX *info =
            (SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX *)p;
        if (info->Relationship == RelationProcessorCore) {
            const int eff = ((const BYTE *)&info->Processor)[1];
            for (DWORD g = 0; g < info->Processor.GroupCount; g++) {
                const KAFFINITY mask = info->Processor.GroupMask[g].Mask;
                for (int b = 0; b < 64; b++) {
                    if (!(mask & (((KAFFINITY)1) << b)))
                        continue;
                    if (s_count >= Q2PROX_CPU_MAX)
                        continue;
                    q2prox_cpu_t *c = &s_cpus[s_count++];
                    c->cpu_index = b;
                    c->efficiency_class = eff;
                    c->smt_sibling_group = next_smt_group;
                }
            }
            next_smt_group++;
        }
        p += info->Size;
    }
    free(buf);
#elif defined(__linux__)
    query_linux();
#endif
}

#ifdef __linux__
q2prox_cpu_counts_t Q2PROX_Cpu_LinuxCounts(void)
{
    query();
    return s_linux.counts;
}
#endif

int Q2PROX_Cpu_Topology(q2prox_cpu_t *out, int max)
{
    query();
#ifdef __linux__
    if (s_count > Q2PROX_CPU_MAX && (!out || max <= 0))
        return Q2PROX_CPU_MAX;
    if (max > Q2PROX_CPU_MAX)
        max = Q2PROX_CPU_MAX;
#endif
    if (!out || max <= 0)
        return s_count;
    const int n = s_count < max ? s_count : max;
    memcpy(out, s_cpus, (size_t)n * sizeof(*out));
    return n;
}

int Q2PROX_Cpu_PerformanceClass(void)
{
    query();
#ifdef __linux__
    return s_linux.performance_class;
#else
    int highest = 0;
    for (int i = 0; i < s_count; i++)
        if (s_cpus[i].efficiency_class > highest)
            highest = s_cpus[i].efficiency_class;
    return highest;
#endif
}

int Q2PROX_Cpu_PerformanceCount(void)
{
    query();

#ifdef __linux__
    return s_linux.performance_count > 0 ? s_linux.performance_count : 1;
#else
    if (!s_count) {
        /* The topology could not be read. Every CPU is then as good as every
           other, which is exactly true of a non-hybrid machine. */
#ifdef _WIN32
        SYSTEM_INFO si;
        GetSystemInfo(&si);
        const int all = (int)si.dwNumberOfProcessors;
        return all > 0 ? all : 1;
#else
        return 1;
#endif
    }

    const int threshold = Q2PROX_Cpu_PerformanceClass();
    int fast = 0;
    for (int i = 0; i < s_count; i++)
        if (s_cpus[i].efficiency_class >= threshold)
            fast++;
    return fast > 0 ? fast : 1;
#endif
}

int Q2PROX_Cpu_PreferredOrder(int *out, int max, bool with_ecores)
{
    query();
    if (!out || max <= 0 || !s_count)
        return 0;

    const int threshold = Q2PROX_Cpu_PerformanceClass();
#ifdef __linux__
    if (s_count != s_linux.counts.logical)
        return 0;
    bool *used_smt = calloc(s_count, sizeof(*used_smt));
    if (!used_smt)
        return 0;
#else
    bool used_smt[Q2PROX_CPU_MAX] = { false };
#endif
    int n = 0;

    /* One per physical P-core: a pool that filled SMT siblings first would be
       two threads on one core while another core sat idle. */
    for (int i = 0; i < s_count && n < max; i++) {
        const q2prox_cpu_t *c = &s_cpus[i];
        if (!c->cpu_index || c->efficiency_class < threshold)
            continue;
#ifdef __linux__
        if (used_smt[c->smt_sibling_group])
            continue;
        used_smt[c->smt_sibling_group] = true;
        out[n++] = c->cpu_index;
#else
        if (c->smt_sibling_group < Q2PROX_CPU_MAX
            && used_smt[c->smt_sibling_group])
            continue;
        out[n++] = c->cpu_index;
        if (c->smt_sibling_group < Q2PROX_CPU_MAX)
            used_smt[c->smt_sibling_group] = true;
#endif
    }
    /* then their siblings */
    for (int i = 0; i < s_count && n < max; i++) {
        const q2prox_cpu_t *c = &s_cpus[i];
        if (!c->cpu_index || c->efficiency_class < threshold)
            continue;
#ifdef __linux__
        /* The first eligible CPU in each group was emitted on the first pass. */
        if (used_smt[c->smt_sibling_group]) {
            used_smt[c->smt_sibling_group] = false;
            continue;
        }
        out[n++] = c->cpu_index;
#else
        bool already = false;
        for (int j = 0; j < n && !already; j++)
            already = out[j] == c->cpu_index;
        if (!already)
            out[n++] = c->cpu_index;
#endif
    }
#ifdef __linux__
    free(used_smt);
#endif
    /* and the efficiency cores last, when the caller wants them at all */
    if (with_ecores) {
        for (int i = 0; i < s_count && n < max; i++) {
            const q2prox_cpu_t *c = &s_cpus[i];
            if (!c->cpu_index || c->efficiency_class >= threshold)
                continue;
            out[n++] = c->cpu_index;
        }
    }
    return n;
}
