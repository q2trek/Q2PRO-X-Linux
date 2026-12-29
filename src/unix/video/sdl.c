/*
Copyright (C) 2013 Andrey Nazarov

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

//
// video.c
//

#include "shared/shared.h"
#include "common/cvar.h"
#include "common/common.h"
#include "common/files.h"
#include "common/zone.h"
#include "client/client.h"
#include "client/input.h"
#include "client/keys.h"
#include "client/ui.h"
#include "client/video.h"
#include "refresh/refresh.h"
#include "system/system.h"
#ifndef _WIN32
#include "../../client/scr_oled.h"
#endif
#include "../res/q2pro.xbm"
#include <SDL.h>

static struct {
    SDL_Window      *window;
    SDL_GLContext   *context;
    vidFlags_t      flags;

    int             width;
    int             height;
    int             win_width;
    int             win_height;

    bool            mouse_initialized;
#ifndef _WIN32
    bool            activity_ref_valid;
    int             activity_x;
    int             activity_y;
    bool            warp_pending;
    int             warp_x;
    int             warp_y;
#endif
    bool            wayland;
    int             focus_hack;
} sdl;

/*
===============================================================================

OPENGL STUFF

===============================================================================
*/

static void set_gl_attributes(void)
{
    r_opengl_config_t cfg = R_GetGLConfig();

    int colorbits = cfg.colorbits > 16 ? 8 : 5;
    SDL_GL_SetAttribute(SDL_GL_RED_SIZE, colorbits);
    SDL_GL_SetAttribute(SDL_GL_GREEN_SIZE, colorbits);
    SDL_GL_SetAttribute(SDL_GL_BLUE_SIZE, colorbits);

    SDL_GL_SetAttribute(SDL_GL_DEPTH_SIZE, cfg.depthbits);
    SDL_GL_SetAttribute(SDL_GL_STENCIL_SIZE, cfg.stencilbits);
    SDL_GL_SetAttribute(SDL_GL_DOUBLEBUFFER, 1);

    if (cfg.multisamples) {
        SDL_GL_SetAttribute(SDL_GL_MULTISAMPLEBUFFERS, 1);
        SDL_GL_SetAttribute(SDL_GL_MULTISAMPLESAMPLES, cfg.multisamples);
    }

    if (cfg.debug)
        SDL_GL_SetAttribute(SDL_GL_CONTEXT_FLAGS, SDL_GL_CONTEXT_DEBUG_FLAG);

    if (cfg.profile) {
        if (cfg.profile == QGL_PROFILE_ES)
            SDL_GL_SetAttribute(SDL_GL_CONTEXT_PROFILE_MASK, SDL_GL_CONTEXT_PROFILE_ES);
        else
            SDL_GL_SetAttribute(SDL_GL_CONTEXT_PROFILE_MASK, SDL_GL_CONTEXT_PROFILE_CORE);
        SDL_GL_SetAttribute(SDL_GL_CONTEXT_MAJOR_VERSION, cfg.major_ver);
        SDL_GL_SetAttribute(SDL_GL_CONTEXT_MINOR_VERSION, cfg.minor_ver);
    }
}

static void *get_proc_addr(const char *sym)
{
    return SDL_GL_GetProcAddress(sym);
}

static vid_present_result_t swap_buffers(void)
{
    SDL_GL_SwapWindow(sdl.window);
    return (vid_present_result_t){ true, 0 };
}

static void swap_interval(int val)
{
    if (SDL_GL_SetSwapInterval(val) < 0)
        Com_EPrintf("Couldn't set swap interval %d: %s\n", val, SDL_GetError());
}

/*
===============================================================================

VIDEO

===============================================================================
*/

static void mode_changed(void)
{
    SDL_GetWindowSize(sdl.window, &sdl.win_width, &sdl.win_height);

    SDL_GL_GetDrawableSize(sdl.window, &sdl.width, &sdl.height);

    Uint32 flags = SDL_GetWindowFlags(sdl.window);
    if (flags & SDL_WINDOW_FULLSCREEN)
        sdl.flags |= QVF_FULLSCREEN;
    else
        sdl.flags &= ~QVF_FULLSCREEN;

#ifndef _WIN32
    if (!sdl.width || !sdl.height || !sdl.win_width || !sdl.win_height)
        return;
#endif
    R_ModeChanged(sdl.width, sdl.height, sdl.flags);
    SCR_ModeChanged();
}

static void set_mode(void)
{
    Uint32 flags;
    vrect_t rc;
    int freq;

    if (vid_fullscreen->integer) {
        if (VID_GetFullscreen(&rc, &freq, NULL)) {
            SDL_DisplayMode mode = {
                .format         = SDL_PIXELFORMAT_UNKNOWN,
                .w              = rc.width,
                .h              = rc.height,
                .refresh_rate   = freq,
                .driverdata     = NULL
            };
            SDL_SetWindowDisplayMode(sdl.window, &mode);
            flags = SDL_WINDOW_FULLSCREEN;
        } else {
            flags = SDL_WINDOW_FULLSCREEN_DESKTOP;
        }
    } else {
        if (VID_GetGeometry(&rc)) {
            SDL_SetWindowSize(sdl.window, rc.width, rc.height);
            SDL_SetWindowPosition(sdl.window, rc.x, rc.y);
        }
        flags = 0;
    }

    SDL_SetWindowFullscreen(sdl.window, flags);
    mode_changed();
}

static void fatal_shutdown(void)
{
#ifndef _WIN32
    SDL_StopTextInput();
#endif
    SDL_SetWindowGrab(sdl.window, SDL_FALSE);
    SDL_SetRelativeMouseMode(SDL_FALSE);
    SDL_ShowCursor(SDL_ENABLE);
    SDL_Quit();
}

static char *get_clipboard_data(void)
{
    /* Q2PRO-X 2026-04-29: return raw UTF-8.  See Win_GetClipboardData
     * for the rationale — console paste / browser paste-search need
     * the original Cyrillic, and the consumers all walk UTF-8 via
     * `IF_TextEvent` / `cb_paste_search` etc. */
    char *text = SDL_GetClipboardText();
    if (!text)
        return NULL;
    char *copy = *text ? Z_CopyString(text) : NULL;
    SDL_free(text);
    return copy;
}

static void set_clipboard_data(const char *data)
{
    // An empty copy must not wipe the owner's clipboard (as on Windows).
    if (data && *data)
        SDL_SetClipboardText(data);
}

static void update_gamma(const byte *table)
{
    Uint16 ramp[256];
    int i;

    if (sdl.flags & QVF_GAMMARAMP) {
        for (i = 0; i < 256; i++) {
            ramp[i] = table[i] << 8;
        }
        SDL_SetWindowGammaRamp(sdl.window, ramp, ramp, ramp);
    }
}

static int my_event_filter(void *userdata, SDL_Event *event)
{
    // SDL uses relative time, we need absolute
    event->common.timestamp = Sys_Milliseconds();
    return 1;
}

static char *get_mode_list(void)
{
    SDL_DisplayMode mode;
    size_t size, len;
    char *buf;
    int i, num_modes;

    num_modes = SDL_GetNumDisplayModes(0);
    if (num_modes < 1)
        return Z_CopyString(VID_MODELIST);

    size = 8 + num_modes * 32 + 1;
    buf = Z_Malloc(size);

    len = Q_strlcpy(buf, "desktop ", size);
    for (i = 0; i < num_modes; i++) {
        if (SDL_GetDisplayMode(0, i, &mode) < 0)
            break;
        if (mode.refresh_rate == 0)
            continue;
        len += Q_scnprintf(buf + len, size - len, "%dx%d@%d ",
                           mode.w, mode.h, mode.refresh_rate);
    }
    buf[len - 1] = 0;

    return buf;
}

static int get_dpi_scale(void)
{
    if (sdl.win_width && sdl.win_height) {
        int scale_x = (sdl.width + sdl.win_width / 2) / sdl.win_width;
        int scale_y = (sdl.height + sdl.win_height / 2) / sdl.win_height;
        if (scale_x == scale_y)
            return Q_clip(scale_x, 1, 10);
    }

    return 1;
}

static void shutdown(void)
{
#ifndef _WIN32
    Key_SetTextEventsActive(false);
    SDL_StopTextInput();
#endif

    if (sdl.context)
        SDL_GL_DeleteContext(sdl.context);

    if (sdl.window)
        SDL_DestroyWindow(sdl.window);

    SDL_QuitSubSystem(SDL_INIT_VIDEO);
    memset(&sdl, 0, sizeof(sdl));
}

static bool create_window_and_context(const vrect_t *rc)
{
    sdl.window = SDL_CreateWindow(PRODUCT, rc->x, rc->y, rc->width, rc->height,
                                  SDL_WINDOW_RESIZABLE | SDL_WINDOW_OPENGL | SDL_WINDOW_ALLOW_HIGHDPI);
    if (!sdl.window) {
        Com_EPrintf("Couldn't create SDL window: %s\n", SDL_GetError());
        return false;
    }

    sdl.context = SDL_GL_CreateContext(sdl.window);
    if (!sdl.context) {
        Com_EPrintf("Couldn't create OpenGL context: %s\n", SDL_GetError());
        SDL_DestroyWindow(sdl.window);
        sdl.window = NULL;
        return false;
    }

    return true;
}

static bool init(void)
{
    vrect_t rc;

    if (SDL_InitSubSystem(SDL_INIT_VIDEO) == -1) {
        Com_EPrintf("Couldn't initialize SDL video: %s\n", SDL_GetError());
        return false;
    }

    set_gl_attributes();

    SDL_SetEventFilter(my_event_filter, NULL);

    if (!VID_GetGeometry(&rc)) {
        rc.x = SDL_WINDOWPOS_UNDEFINED;
        rc.y = SDL_WINDOWPOS_UNDEFINED;
    }

    if (!create_window_and_context(&rc)) {
        Com_Printf("Falling back to failsafe config\n");
        SDL_GL_ResetAttributes();
        if (!create_window_and_context(&rc)) {
            shutdown();
            return false;
        }
    }

#ifndef _WIN32
    SDL_StartTextInput();
    Key_SetTextEventsActive(true);
#endif

    SDL_SetWindowMinimumSize(sdl.window, 320, 240);

    SDL_Surface *icon = SDL_CreateRGBSurfaceWithFormatFrom(q2icon_bits, q2icon_width, q2icon_height,
                                                           1, q2icon_width / 8, SDL_PIXELFORMAT_INDEX1LSB);
    if (icon) {
        SDL_Color colors[2] = {
            { 255, 255, 255 },
            {   0, 128, 128 }
        };
        SDL_SetPaletteColors(icon->format->palette, colors, 0, 2);
        SDL_SetColorKey(icon, SDL_TRUE, 0);
        SDL_SetWindowIcon(sdl.window, icon);
        SDL_FreeSurface(icon);
    }

    cvar_t *vid_hwgamma = Cvar_Get("vid_hwgamma", "0", CVAR_REFRESH);
    if (vid_hwgamma->integer) {
        Uint16  gamma[3][256];

        if (SDL_GetWindowGammaRamp(sdl.window, gamma[0], gamma[1], gamma[2]) == 0 &&
            SDL_SetWindowGammaRamp(sdl.window, gamma[0], gamma[1], gamma[2]) == 0) {
            Com_Printf("...enabling hardware gamma\n");
            sdl.flags |= QVF_GAMMARAMP;
        } else {
            Com_Printf("...hardware gamma not supported\n");
            Cvar_Reset(vid_hwgamma);
        }
    }

    Com_Printf("Using SDL video driver: %s\n", SDL_GetCurrentVideoDriver());

    // activate disgusting wayland hacks
    sdl.wayland = !strcmp(SDL_GetCurrentVideoDriver(), "wayland");

    return true;
}

/*
==========================================================================

EVENTS

==========================================================================
*/

static void window_event(SDL_WindowEvent *event)
{
    Uint32 flags = SDL_GetWindowFlags(sdl.window);
    active_t active;
    vrect_t rc;

    // wayland doesn't set SDL_WINDOW_*_FOCUS flags
    if (sdl.wayland) {
        switch (event->event) {
        case SDL_WINDOWEVENT_FOCUS_GAINED:
            sdl.focus_hack = SDL_WINDOW_INPUT_FOCUS;
            break;
        case SDL_WINDOWEVENT_FOCUS_LOST:
            sdl.focus_hack = 0;
            break;
        }
        flags |= sdl.focus_hack;
    }

    switch (event->event) {
    case SDL_WINDOWEVENT_MINIMIZED:
    case SDL_WINDOWEVENT_RESTORED:
    case SDL_WINDOWEVENT_ENTER:
    case SDL_WINDOWEVENT_LEAVE:
    case SDL_WINDOWEVENT_FOCUS_GAINED:
    case SDL_WINDOWEVENT_FOCUS_LOST:
    case SDL_WINDOWEVENT_SHOWN:
    case SDL_WINDOWEVENT_HIDDEN:
#ifndef _WIN32
        // Flags are newer than the queued event: a quick return must not hide the loss.
        if (event->event == SDL_WINDOWEVENT_FOCUS_LOST)
            flags &= ~SDL_WINDOW_INPUT_FOCUS;
        // Focus wins: a window manager may leave SDL_WINDOW_MINIMIZED set after Alt+Tab.
        if (flags & SDL_WINDOW_INPUT_FOCUS) {
            active = ACT_ACTIVATED;
        } else if (flags & (SDL_WINDOW_MINIMIZED | SDL_WINDOW_HIDDEN)) {
            active = ACT_MINIMIZED;
        } else {
            active = ACT_RESTORED;
        }
#else
        if (flags & (SDL_WINDOW_INPUT_FOCUS | SDL_WINDOW_MOUSE_FOCUS)) {
            active = ACT_ACTIVATED;
        } else if (flags & (SDL_WINDOW_MINIMIZED | SDL_WINDOW_HIDDEN)) {
            active = ACT_MINIMIZED;
        } else {
            active = ACT_RESTORED;
        }
#endif
        CL_Activate(active);
#ifndef _WIN32
        if (event->event == SDL_WINDOWEVENT_MINIMIZED || event->event == SDL_WINDOWEVENT_RESTORED)
            mode_changed();
#endif
        break;

    case SDL_WINDOWEVENT_MOVED:
        if (!(flags & SDL_WINDOW_FULLSCREEN)) {
            SDL_GetWindowSize(sdl.window, &rc.width, &rc.height);
            rc.x = event->data1;
            rc.y = event->data2;
            VID_SetGeometry(&rc);
        }
        break;

    case SDL_WINDOWEVENT_RESIZED:
        if (!(flags & SDL_WINDOW_FULLSCREEN)) {
            SDL_GetWindowPosition(sdl.window, &rc.x, &rc.y);
            rc.width = event->data1;
            rc.height = event->data2;
            VID_SetGeometry(&rc);
        }
#ifndef _WIN32
        break;

    case SDL_WINDOWEVENT_SIZE_CHANGED:
#if SDL_VERSION_ATLEAST(2, 0, 18)
    case SDL_WINDOWEVENT_DISPLAY_CHANGED:
#endif
#endif
        mode_changed();
        break;
    }
}

static const byte scantokey[] = {
    #include "keytables/sdl.h"
};

static const byte scantokey2[] = {
    K_LCTRL, K_LSHIFT, K_LALT, K_LWINKEY, K_RCTRL, K_RSHIFT, K_RALT, K_RWINKEY
};

#ifndef _WIN32
// Legacy overlay editors read printable keys directly. SDL_TEXTINPUT owns text fields.
static unsigned keypad_ui_key(unsigned key, bool numeric)
{
    switch (key) {
    case K_KP_HOME:       return numeric ? '7' : K_HOME;
    case K_KP_UPARROW:    return numeric ? '8' : K_UPARROW;
    case K_KP_PGUP:       return numeric ? '9' : K_PGUP;
    case K_KP_LEFTARROW:  return numeric ? '4' : K_LEFTARROW;
    case K_KP_5:          return numeric ? '5' : 0;
    case K_KP_RIGHTARROW: return numeric ? '6' : K_RIGHTARROW;
    case K_KP_END:        return numeric ? '1' : K_END;
    case K_KP_DOWNARROW:  return numeric ? '2' : K_DOWNARROW;
    case K_KP_PGDN:       return numeric ? '3' : K_PGDN;
    case K_KP_INS:        return numeric ? '0' : K_INS;
    case K_KP_DEL:        return numeric ? '.' : K_DEL;
    case K_KP_SLASH:      return '/';
    case K_KP_MULTIPLY:   return '*';
    case K_KP_MINUS:      return '-';
    case K_KP_PLUS:       return '+';
    default:              return key;
    }
}
#endif

static void key_event(SDL_KeyboardEvent *event)
{
    unsigned key = event->keysym.scancode;

    if (key < q_countof(scantokey))
        key = scantokey[key];
    else if (key >= SDL_SCANCODE_LCTRL && key < SDL_SCANCODE_LCTRL + q_countof(scantokey2))
        key = scantokey2[key - SDL_SCANCODE_LCTRL];
    else
        key = 0;

    if (!key) {
        Com_DPrintf("%s: unknown scancode %d\n", __func__, event->keysym.scancode);
#ifdef _WIN32
        return;
#endif
    }
#ifndef _WIN32
    bool numeric = (event->keysym.mod & (KMOD_NUM | KMOD_SHIFT)) == KMOD_NUM;
    Key_SdlKeyEvent(key, keypad_ui_key(key, numeric), event->state, event->repeat, event->timestamp);
#else
    Key_Event2(key, event->state, event->timestamp);
#endif
}

#ifndef _WIN32
static void text_input_event(const SDL_TextInputEvent *event)
{
    const char *text = event->text;
    while (*text) {
        const char *start = text;
        if (UTF8_ReadCodePoint(&text) == UNICODE_UNKNOWN) {
            Key_TextEvent("\xef\xbf\xbd");
            continue;
        }

        char utf8[5] = { 0 };
        memcpy(utf8, start, text - start);
        Key_TextEvent(utf8);
    }
}
#endif

static void mouse_position(int x, int y)
{
#ifndef _WIN32
    if (!sdl.width || !sdl.height)
        return;
#endif
    if (sdl.win_width && sdl.win_height)
        CL_MouseEvent((int)((int64_t)x * sdl.width / sdl.win_width),
                      (int)((int64_t)y * sdl.height / sdl.win_height));
}

static void mouse_button_event(SDL_MouseButtonEvent *event)
{
    unsigned key;

    switch (event->button) {
    case SDL_BUTTON_LEFT:
        key = K_MOUSE1;
        break;
    case SDL_BUTTON_RIGHT:
        key = K_MOUSE2;
        break;
    case SDL_BUTTON_MIDDLE:
        key = K_MOUSE3;
        break;
    case SDL_BUTTON_X1:
        key = K_MOUSE4;
        break;
    case SDL_BUTTON_X2:
        key = K_MOUSE5;
        break;
    default:
        Com_DPrintf("%s: unknown button %d\n", __func__, event->button);
        return;
    }

#ifndef _WIN32
    if (event->state == SDL_PRESSED)
        mouse_position(event->x, event->y);
#endif
    Key_Event(key, event->state, event->timestamp);
}

static void mouse_wheel_event(SDL_MouseWheelEvent *event)
{
    if (event->x > 0) {
        Key_Event(K_MWHEELRIGHT, true, event->timestamp);
        Key_Event(K_MWHEELRIGHT, false, event->timestamp);
    } else if (event->x < 0) {
        Key_Event(K_MWHEELLEFT, true, event->timestamp);
        Key_Event(K_MWHEELLEFT, false, event->timestamp);
    }

    if (event->y > 0) {
        Key_Event(K_MWHEELUP, true, event->timestamp);
        Key_Event(K_MWHEELUP, false, event->timestamp);
    } else if (event->y < 0) {
        Key_Event(K_MWHEELDOWN, true, event->timestamp);
        Key_Event(K_MWHEELDOWN, false, event->timestamp);
    }
}

static bool mouse_enabled(void)
{
#ifdef _WIN32
    return true;
#else
    return sdl.mouse_initialized;
#endif
}

#ifndef _WIN32
static void mouse_activity(const SDL_MouseMotionEvent *event)
{
    bool warp_echo = sdl.warp_pending && event->x == sdl.warp_x && event->y == sdl.warp_y;
    if (warp_echo)
        sdl.warp_pending = false;

    if (!warp_echo && SDL_GetRelativeMouseMode()) {
        if (event->xrel || event->yrel)
            SCR_NotifyUserActivity();
        return;
    }

    const int threshold = 3;  // WM_MOUSEMOVE uses a three-pixel dead zone.
    if (!warp_echo && sdl.activity_ref_valid) {
        if (abs(event->x - sdl.activity_x) < threshold &&
            abs(event->y - sdl.activity_y) < threshold)
            return;
        SCR_NotifyUserActivity();
    }

    sdl.activity_x = event->x;
    sdl.activity_y = event->y;
    sdl.activity_ref_valid = true;
}
#endif

static void pump_events(void)
{
    SDL_Event    event;

    while (SDL_PollEvent(&event)) {
        switch (event.type) {
        case SDL_QUIT:
            Com_Quit(NULL, ERR_DISCONNECT);
            break;
        case SDL_WINDOWEVENT:
            window_event(&event.window);
            break;
        case SDL_KEYDOWN:
        case SDL_KEYUP:
            key_event(&event.key);
            break;
#ifndef _WIN32
        case SDL_TEXTINPUT:
            text_input_event(&event.text);
            break;
#endif
        case SDL_MOUSEMOTION:
            if (!mouse_enabled())
                break;
#ifndef _WIN32
            mouse_activity(&event.motion);
#endif
            mouse_position(event.motion.x, event.motion.y);
            break;
        case SDL_MOUSEBUTTONDOWN:
        case SDL_MOUSEBUTTONUP:
            if (mouse_enabled())
                mouse_button_event(&event.button);
            break;
        case SDL_MOUSEWHEEL:
            if (mouse_enabled())
                mouse_wheel_event(&event.wheel);
            break;
        }
    }
#ifndef _WIN32
    // polled: OLED dimming hides the pointer without a new grab decision
    if (mouse_enabled())
        SDL_ShowCursor(!(sdl.flags & QVF_FULLSCREEN) || IN_NeedSystemPointer());
#endif
}

/*
===============================================================================

MOUSE

===============================================================================
*/

static bool get_mouse_motion(int *dx, int *dy)
{
    if (!SDL_GetRelativeMouseMode()) {
        return false;
    }
    SDL_GetRelativeMouseState(dx, dy);
    return true;
}

static void warp_mouse(int x, int y)
{
#ifndef _WIN32
    if (!sdl.width || !sdl.height || !sdl.win_width || !sdl.win_height)
        return;

    x = lround((double)x * sdl.win_width / sdl.width);
    y = lround((double)y * sdl.win_height / sdl.height);
    sdl.warp_x = x;
    sdl.warp_y = y;
    sdl.warp_pending = sdl.mouse_initialized;
#endif
    SDL_WarpMouseInWindow(sdl.window, x, y);
    SDL_GetRelativeMouseState(NULL, NULL);
}

static void shutdown_mouse(void)
{
    sdl.mouse_initialized = false;
#ifndef _WIN32
    sdl.activity_ref_valid = false;
    sdl.warp_pending = false;
    unsigned time = SDL_GetTicks();
    for (unsigned key = K_MOUSE1; key <= K_MOUSE5; key++) {
        if (Key_IsDown(key))
            Key_Event(key, false, time);
    }
#endif
    SDL_SetWindowGrab(sdl.window, SDL_FALSE);
    SDL_SetRelativeMouseMode(SDL_FALSE);
    SDL_ShowCursor(SDL_ENABLE);
}

static bool init_mouse(void)
{
    if (!SDL_WasInit(SDL_INIT_VIDEO)) {
        return false;
    }

    sdl.mouse_initialized = true;
    Com_Printf("SDL mouse initialized.\n");
    return true;
}

static void grab_mouse(bool grab)
{
    if (!mouse_enabled())
        return;

    SDL_SetWindowGrab(sdl.window, grab);
#ifndef _WIN32
    bool was_relative = SDL_GetRelativeMouseMode();
#endif
    SDL_SetRelativeMouseMode(grab && !(Key_GetDest() & KEY_MENU));
#ifndef _WIN32
    if (was_relative != SDL_GetRelativeMouseMode()) {
        sdl.activity_ref_valid = false;
        sdl.warp_pending = false;
    }
#endif
    SDL_GetRelativeMouseState(NULL, NULL);
#ifdef _WIN32
    SDL_ShowCursor(!(sdl.flags & QVF_FULLSCREEN));
#endif
}

static bool probe(void)
{
    return true;
}

const vid_driver_t vid_sdl = {
    .name = "sdl",

    .probe = probe,
    .init = init,
    .shutdown = shutdown,
    .fatal_shutdown = fatal_shutdown,
    .pump_events = pump_events,

    .get_mode_list = get_mode_list,
    .get_dpi_scale = get_dpi_scale,
    .set_mode = set_mode,
    .update_gamma = update_gamma,

    .get_proc_addr = get_proc_addr,
    .swap_buffers = swap_buffers,
    .swap_interval = swap_interval,

    .get_clipboard_data = get_clipboard_data,
    .set_clipboard_data = set_clipboard_data,

    .init_mouse = init_mouse,
    .shutdown_mouse = shutdown_mouse,
    .grab_mouse = grab_mouse,
    .warp_mouse = warp_mouse,
    .get_mouse_motion = get_mouse_motion,
};
