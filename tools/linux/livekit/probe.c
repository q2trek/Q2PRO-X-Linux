#include "voicechat_lk.h"

#include <stdio.h>
#include <string.h>

static bool print_sdk_mappings(void)
{
    FILE *maps = fopen("/proc/self/maps", "r");
    if (!maps) {
        perror("/proc/self/maps");
        return false;
    }

    char line[4096];
    bool livekit = false, ffi = false;
    while (fgets(line, sizeof(line), maps)) {
        if (!livekit && strstr(line, "/liblivekit.so\n")) {
            fputs(line, stdout);
            livekit = true;
        }
        if (!ffi && strstr(line, "/liblivekit_ffi.so\n")) {
            fputs(line, stdout);
            ffi = true;
        }
    }
    fclose(maps);
    return livekit && ffi;
}

int main(void)
{
    const vc_lk_callbacks_t callbacks = {0};
    char log[4096];

    setvbuf(stdout, NULL, _IONBF, 0);
    if (!vc_lk_init(&callbacks)) {
        puts("FAIL");
        return 1;
    }

    bool mapped = print_sdk_mappings();
    bool lifecycle = vc_lk_lifecycle_selftest(log, sizeof(log));
    fputs(log, stdout);
    vc_lk_shutdown();

    bool pass = mapped && lifecycle;
    puts(pass ? "PASS" : "FAIL");
    return pass ? 0 : 1;
}
