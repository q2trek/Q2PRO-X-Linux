/* Compile with the SDL client flags and -ffunction-sections -fdata-sections -Wl,--gc-sections. */
#include "../src/unix/video/sdl.c"
#include <assert.h>

static unsigned physical, logical, events;

void Key_SdlKeyEvent(unsigned key, unsigned ui_key, bool down, bool repeat, unsigned time)
{
    assert(key == physical && ui_key == logical);
    assert(down == (events != 2) && repeat == (events == 1) && time == 10 + events);
    events++;
}

static void check(SDL_Scancode scan, SDL_Keymod mod, unsigned key, unsigned ui_key)
{
    SDL_KeyboardEvent event = { .keysym = { .scancode = scan, .mod = mod } };
    physical = key;
    logical = ui_key;
    events = 0;
    for (unsigned i = 0; i < 3; i++) {
        event.state = i < 2 ? SDL_PRESSED : SDL_RELEASED;
        event.repeat = i == 1;
        event.timestamp = 10 + i;
        key_event(&event);
    }
    assert(events == 3);
}

int main(void)
{
    check(SDL_SCANCODE_KP_8, KMOD_NUM, K_KP_UPARROW, '8');
    check(SDL_SCANCODE_KP_8, KMOD_NONE, K_KP_UPARROW, K_UPARROW);
    check(SDL_SCANCODE_KP_8, KMOD_NUM | KMOD_LSHIFT, K_KP_UPARROW, K_UPARROW);
    check(SDL_SCANCODE_KP_7, KMOD_NONE, K_KP_HOME, K_HOME);
    check(SDL_SCANCODE_KP_1, KMOD_NONE, K_KP_END, K_END);
    check(SDL_SCANCODE_KP_PERIOD, KMOD_NONE, K_KP_DEL, K_DEL);
    check(SDL_SCANCODE_KP_PLUS, KMOD_NONE, K_KP_PLUS, '+');
    check(SDL_SCANCODE_KP_ENTER, KMOD_NUM, K_KP_ENTER, K_KP_ENTER);
    check(SDL_SCANCODE_8, KMOD_NONE, '8', '8');
    check(SDL_SCANCODE_LSHIFT, KMOD_NUM, K_LSHIFT, K_LSHIFT);
    return 0;
}
