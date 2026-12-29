#include "shared/shared.h"
#include "system/system.h"

#include <elf.h>

#if UINTPTR_MAX == UINT64_MAX
typedef Elf64_Ehdr elf_header_t;
#else
typedef Elf32_Ehdr elf_header_t;
#endif

static void check(bool passed, const char *name)
{
    if (!passed) {
        fprintf(stderr, "FAIL: %s\n", name);
        exit(EXIT_FAILURE);
    }
}

static void reject_fixture(const char *dir, const char *name, const void *data, size_t size)
{
    char path[4096];
    int len = snprintf(path, sizeof(path), "%s/%s", dir, name);
    check(len >= 0 && (size_t)len < sizeof(path), name);

    FILE *f = fopen(path, "w+b");
    check(f != NULL, name);
    check(fwrite(data, 1, size, f) == size, name);
    check(fflush(f) == 0, name);
    check(!Sys_IsGameELF(fileno(f)), name);
    check(fclose(f) == 0, name);
}

int main(int argc, char **argv)
{
    if (argc != 3) {
        fprintf(stderr, "Usage: %s <native game module> <fixture directory>\n", argv[0]);
        return EXIT_FAILURE;
    }

    const char *module = argv[1];
    const char *dir = argv[2];
    elf_header_t native, changed;

    FILE *f = fopen(module, "rb");
    check(f != NULL, "open native game module");
    check(fread(&native, sizeof(native), 1, f) == 1, "read native ELF header");
    check(Sys_IsGameELF(fileno(f)), "native game module");
    check(fclose(f) == 0, "close native game module");

    unsigned char pe[128] = { 'M', 'Z', [0x3c] = 0x40, [0x40] = 'P', 'E',
                              [0x44] = 0x64, [0x45] = 0x86 };
    reject_fixture(dir, "pe", pe, sizeof(pe));
    reject_fixture(dir, "short", &native, 10);
    reject_fixture(dir, "truncated-header", &native, sizeof(native) - 1);

    changed = native;
    changed.e_ident[EI_MAG0] ^= 1;
    reject_fixture(dir, "wrong-magic", &changed, sizeof(changed));

    changed = native;
    changed.e_machine = native.e_machine == EM_ARM ? EM_X86_64 : EM_ARM;
    reject_fixture(dir, "wrong-machine", &changed, sizeof(changed));

    changed = native;
    changed.e_ident[EI_CLASS] = native.e_ident[EI_CLASS] == ELFCLASS64 ? ELFCLASS32 : ELFCLASS64;
    reject_fixture(dir, "wrong-class", &changed, sizeof(changed));

    changed = native;
    changed.e_type = ET_EXEC;
    reject_fixture(dir, "executable", &changed, sizeof(changed));

    changed = native;
    changed.e_ident[EI_DATA] = native.e_ident[EI_DATA] == ELFDATA2LSB ? ELFDATA2MSB : ELFDATA2LSB;
    reject_fixture(dir, "wrong-endian", &changed, sizeof(changed));

    changed = native;
    changed.e_ident[EI_VERSION] = EV_NONE;
    reject_fixture(dir, "wrong-ident-version", &changed, sizeof(changed));

    changed = native;
    changed.e_version = EV_NONE;
    reject_fixture(dir, "wrong-header-version", &changed, sizeof(changed));

    changed = native;
    changed.e_ehsize--;
    reject_fixture(dir, "wrong-header-size", &changed, sizeof(changed));

    puts("Unix game ELF probe: PASS (1 native module, 11 rejected fixtures)");
    return EXIT_SUCCESS;
}
