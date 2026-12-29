#include "common/q2prox_cpu_topology.h"

#include <assert.h>
#include <limits.h>
#include <stdio.h>
#include <string.h>

#define FIXTURES "tests/fixtures/unix-cpu-topology/"

static bool use_capacity_fixture;

FILE *__real_fopen(const char *path, const char *mode);
FILE *__wrap_fopen(const char *path, const char *mode)
{
    if (use_capacity_fixture && !strncmp(path, "/sys/", 5)) {
        char fixture[PATH_MAX];
        int len = snprintf(fixture, sizeof(fixture), FIXTURES "capacity-classes/%s", path + 5);
        assert(len >= 0 && (size_t)len < sizeof(fixture));
        return __real_fopen(fixture, mode);
    }
    return __real_fopen(path, mode);
}

int __real_sched_getaffinity(pid_t pid, size_t setsize, cpu_set_t *set);
int __wrap_sched_getaffinity(pid_t pid, size_t setsize, cpu_set_t *set)
{
    if (!use_capacity_fixture)
        return __real_sched_getaffinity(pid, setsize, set);

    CPU_ZERO_S(setsize, set);
    for (int cpu = 0; cpu < 80; cpu++)
        CPU_SET_S(cpu, setsize, set);
    return 0;
}

static void check(const char *root, const cpu_set_t *allowed, int logical, int physical,
                  const q2prox_cpu_t *expected)
{
    q2prox_cpu_t entries[Q2PROX_CPU_MAX + 1];
    for (int i = 0; i <= Q2PROX_CPU_MAX; i++)
        entries[i].cpu_index = -1;

    q2prox_cpu_counts_t counts = Q2PROX_Cpu_ReadLinux(root, sizeof(*allowed), allowed, entries);

    assert(counts.logical == logical);
    assert(counts.physical == physical);
    int written = logical < Q2PROX_CPU_MAX ? logical : Q2PROX_CPU_MAX;
    for (int i = 0; i < written; i++) {
        assert(entries[i].cpu_index == (expected ? expected[i].cpu_index : i));
        assert(entries[i].efficiency_class == (expected ? expected[i].efficiency_class : 0));
        assert(entries[i].smt_sibling_group == (expected ? expected[i].smt_sibling_group : i));
    }
    assert(entries[written].cpu_index == -1);
    printf("%s: %d logical, %d physical, %d entries\n", root + sizeof(FIXTURES) - 1,
           counts.logical, counts.physical, written);
}

static int regressions(const char *name)
{
    cpu_set_t allowed;
    CPU_ZERO(&allowed);
    CPU_SET(0, &allowed);
    CPU_SET(1, &allowed);

    const q2prox_cpu_t siblings[] = { { 0, 0, 0 }, { 1, 0, 0 } };
    const struct {
        const char *name;
        int physical;
        const q2prox_cpu_t *entries;
    } cases[] = {
        { "empty-online", 0, NULL },
        { "space-online", 0, NULL },
        { "bad-online", 0, NULL },
        { "nul-online", 0, NULL },
        { "bad-core-list", 2, NULL },
        { "bad-core-id", 0, NULL },
        { "nul-core-id", 0, NULL },
        { "partial-core-list", 1, siblings },
        { "late-core-list", 1, siblings },
        { "nul-core-list", 1, siblings },
        { "embedded-nul-core-list", 0, NULL },
        { "extra-nul-core-list", 0, NULL },
        { "trailing-byte-core-list", 0, NULL },
    };
    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
        if (name && strcmp(name, cases[i].name))
            continue;
        char root[128];
        snprintf(root, sizeof(root), FIXTURES "%s", cases[i].name);
        check(root, &allowed, 2, cases[i].physical, cases[i].entries);
        if (name)
            return 0;
    }
    if (!name || !strcmp(name, "capacity-classes")) {
        use_capacity_fixture = true;
        q2prox_cpu_t entries[Q2PROX_CPU_MAX + 1];
        entries[Q2PROX_CPU_MAX].cpu_index = -1;
        assert(Q2PROX_Cpu_Topology(NULL, 0) == Q2PROX_CPU_MAX);
        assert(Q2PROX_Cpu_Topology(entries, Q2PROX_CPU_MAX + 1) == Q2PROX_CPU_MAX);
        assert(Q2PROX_Cpu_LinuxCounts().logical == 80);
        for (int cpu = 0; cpu < Q2PROX_CPU_MAX; cpu++) {
            assert(entries[cpu].cpu_index == cpu);
            assert(entries[cpu].efficiency_class == 1);
        }
        assert(entries[Q2PROX_CPU_MAX].cpu_index == -1);
        int performance_class = Q2PROX_Cpu_PerformanceClass();
        int performance_count = Q2PROX_Cpu_PerformanceCount();
        printf("capacity-classes: 80 logical, 64 entries, performance class %d, count %d\n",
               performance_class, performance_count);
        fflush(stdout);
        assert(performance_class == 2);
        assert(performance_count == 16);

        int fast[16], with_ecores[16];
        int fast_count = Q2PROX_Cpu_PreferredOrder(fast, 16, false);
        int with_ecores_count = Q2PROX_Cpu_PreferredOrder(with_ecores, 16, true);
        printf("preferred order: %d P-only, %d with E-cores (first CPU %d)\n",
               fast_count, with_ecores_count, with_ecores_count ? with_ecores[0] : -1);
        fflush(stdout);
        assert(fast_count == 16);
        assert(with_ecores_count == 16);
        for (int i = 0; i < 16; i++) {
            assert(fast[i] == 64 + i);
            assert(with_ecores[i] == 64 + i);
        }

        int full_order[80];
        assert(Q2PROX_Cpu_PreferredOrder(full_order, 80, true) == 79);
        for (int i = 0; i < 16; i++)
            assert(full_order[i] == 64 + i);
        for (int cpu = 1; cpu < 64; cpu++)
            assert(full_order[15 + cpu] == cpu);
        return 0;
    }
    return 2;
}

int main(int argc, char **argv)
{
    if (argc == 2 && !strcmp(argv[1], "--live")) {
        q2prox_cpu_counts_t counts = Q2PROX_Cpu_LinuxCounts();
        printf("%d %d\n", counts.logical, counts.physical);
        return 0;
    }
    if (argc == 3 && !strcmp(argv[1], "--case"))
        return regressions(argv[2]);
    if (argc != 1)
        return 2;

    cpu_set_t allowed;
    q2prox_cpu_t smt[16];
    CPU_ZERO(&allowed);
    for (int i = 0; i < 16; i++) {
        CPU_SET(i, &allowed);
        smt[i] = (q2prox_cpu_t){ i, 0, i % 8 };
    }
    check(FIXTURES "smt", &allowed, 16, 8, smt);

    CPU_ZERO(&allowed);
    for (int i = 0; i < 4; i++)
        CPU_SET(i, &allowed);
    CPU_SET(5, &allowed);   /* Offline. CPU 4 is online but outside this mask. */
    const q2prox_cpu_t hybrid[] = { { 0, 2, 0 }, { 1, 2, 0 }, { 2, 1, 1 }, { 3, 1, 2 } };
    check(FIXTURES "hybrid", &allowed, 4, 3, hybrid);

    CPU_CLR(5, &allowed);
    check(FIXTURES "no-core-data", &allowed, 4, 0, NULL);
    check(FIXTURES "no-sysfs", &allowed, 4, 0, NULL);

    CPU_ZERO(&allowed);
    for (int i = 0; i < 8; i += 2)
        CPU_SET(i, &allowed);
    const q2prox_cpu_t sparse[] = { { 0, 0, 0 }, { 2, 0, 1 }, { 4, 0, 2 }, { 6, 0, 3 } };
    check(FIXTURES "sparse", &allowed, 4, 0, sparse);

    CPU_ZERO(&allowed);
    for (int i = 64; i < 68; i++)
        CPU_SET(i, &allowed);
    const q2prox_cpu_t high[] = { { 64, 0, 0 }, { 65, 0, 1 }, { 66, 0, 2 }, { 67, 0, 3 } };
    check(FIXTURES "high", &allowed, 4, 0, high);

    CPU_ZERO(&allowed);
    for (int i = 0; i < 80; i++)
        CPU_SET(i, &allowed);
    check(FIXTURES "over-capacity", &allowed, 80, 0, NULL);
    return regressions(NULL);
}
