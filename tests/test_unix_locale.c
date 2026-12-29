#include "shared/shared.h"
#include "system/system.h"

#include <assert.h>

static void set_env(const char *name, const char *value)
{
    int result = value ? setenv(name, value, 1) : unsetenv(name);
    assert(result == 0);
}

int main(void)
{
    static const struct {
        const char *lc_all;
        const char *lc_messages;
        const char *lang;
        bool russian;
    } cases[] = {
        { NULL, NULL, "ru", true },
        { NULL, NULL, "ru_RU", true },
        { NULL, NULL, "ru_RU.utf8", true },
        { NULL, NULL, "ru_UA.UTF-8", true },
        { NULL, NULL, "ru@latin", true },
        { NULL, NULL, "ru.UTF-8", true },
        { NULL, NULL, "rue_RU", false },
        { NULL, NULL, "en_US.UTF-8", false },
        { NULL, NULL, "C", false },
        { NULL, NULL, "POSIX", false },
        { NULL, NULL, "C.UTF-8", false },
        { NULL, NULL, "", false },
        { NULL, NULL, NULL, false },
        { "C", "ru_RU.UTF-8", "ru_RU.UTF-8", false },
        { "ru_RU.UTF-8", "C", "C", true },
        { "", "ru_RU.UTF-8", "en_US.UTF-8", true },
        { NULL, "C", "ru_RU.UTF-8", false },
        { "", "", "ru_RU.UTF-8", true },
    };

    for (size_t i = 0; i < q_countof(cases); i++) {
        set_env("LC_ALL", cases[i].lc_all);
        set_env("LC_MESSAGES", cases[i].lc_messages);
        set_env("LANG", cases[i].lang);
        if (Sys_IsUILocaleRussian() != cases[i].russian) {
            fprintf(stderr, "Incorrect locale selection in case %zu\n", i + 1);
            return 1;
        }
    }

    printf("Unix UI locale: PASS (%zu cases)\n", q_countof(cases));
    return 0;
}
