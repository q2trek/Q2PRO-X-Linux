#include "client/q2prox_feature.h"

#ifndef Q2PROX_FEATURE_TEST
#include "config.h"
#endif

#ifndef USE_VOICECHAT
#error "config.h must define USE_VOICECHAT"
#endif
#ifndef USE_OTX_LOCAL
#error "config.h must define USE_OTX_LOCAL"
#endif
#ifndef USE_AVCODEC
#error "config.h must define USE_AVCODEC"
#endif

#include <string.h>

#if defined(_WIN32) && !defined(Q2PROX_FEATURE_TEST)
#define name_cmp _stricmp
#else
#include <strings.h>
#define name_cmp strcasecmp
#endif

#ifdef _WIN32
#define WINDOWS_FEATURE true
#else
#define WINDOWS_FEATURE false
#endif

#if defined(_WIN32) || defined(__linux__)
#define NG_HOST_TRAFFIC_FEATURE true
#else
#define NG_HOST_TRAFFIC_FEATURE false
#endif

static const struct {
    const char *name;
    bool available;
} features[QFEAT_COUNT] = {
    [QFEAT_VOICE]             = { "voice",             USE_VOICECHAT },
    [QFEAT_OTX_LOCAL]         = { "otx_local",         USE_OTX_LOCAL },
    [QFEAT_MUSIC_PLAYBACK]    = { "music_playback",    USE_AVCODEC },
    [QFEAT_NG_HOST_TRAFFIC]   = { "ng_host_traffic",   NG_HOST_TRAFFIC_FEATURE },
    [QFEAT_NG_APP_SCAN]       = { "ng_app_scan",       WINDOWS_FEATURE },
    [QFEAT_AVFX_CPU_AFFINITY] = { "avfx_cpu_affinity", WINDOWS_FEATURE },
    [QFEAT_NATIVE_FONTS]      = { "native_fonts",      WINDOWS_FEATURE },
    [QFEAT_HDR_OUTPUT]        = { "hdr_output",        WINDOWS_FEATURE },
    [QFEAT_WINDOWS_ONLY]      = { "windows_only",      WINDOWS_FEATURE },
};

#define FONT_TARGETS(X) \
    X(menu) \
    X(console) \
    X(browser) \
    X(hud) \
    X(loadout) \
    X(draw) \
    X(timers) \
    X(suggestions) \
    X(modui_opentdm_score) \
    X(modui_opentdm_hud) \
    X(modui_opentdm_x_score) \
    X(modui_opentdm_x_hud) \
    X(modui_openffa_score) \
    X(modui_openffa_hud) \
    X(esports_baseq2) \
    X(esports_opentdm) \
    X(esports_openffa) \
    X(esports_opentdm_x)

#define FONT_NAMES(target) \
    { "cl_" #target "_font_family", QNAME_CVAR, QFEAT_NATIVE_FONTS }, \
    { "cl_" #target "_font_file", QNAME_CVAR, QFEAT_NATIVE_FONTS }, \
    { "cl_" #target "_font_bold", QNAME_CVAR, QFEAT_NATIVE_FONTS }, \
    { "q2prox_" #target "_font_windows_pick", QNAME_MENU, QFEAT_NATIVE_FONTS }, \
    { "q2prox_" #target "_font_file_pick", QNAME_MENU, QFEAT_NATIVE_FONTS },

static const struct {
    const char *name;
    q2prox_name_kind_t kind;
    q2prox_feature_t feature;
} names[] = {
    { "voice_join", QNAME_COMMAND, QFEAT_VOICE },
    { "voice_leave", QNAME_COMMAND, QFEAT_VOICE },
    { "voice_toggle", QNAME_COMMAND, QFEAT_VOICE },
    { "voice_reconnect", QNAME_COMMAND, QFEAT_VOICE },
    { "+voiceptt", QNAME_COMMAND, QFEAT_VOICE },
    { "-voiceptt", QNAME_COMMAND, QFEAT_VOICE },
    { "voice_deafen_toggle", QNAME_COMMAND, QFEAT_VOICE },
    { "voice_mic_toggle", QNAME_COMMAND, QFEAT_VOICE },
    { "voice_defaults", QNAME_COMMAND, QFEAT_VOICE },
    { "/voice", QNAME_COMMAND, QFEAT_VOICE },
    { "/голос", QNAME_COMMAND, QFEAT_VOICE },
    { "vc_enable", QNAME_CVAR, QFEAT_VOICE },
    { "vc_autojoin", QNAME_CVAR, QFEAT_VOICE },
    { "vc_server", QNAME_CVAR, QFEAT_VOICE },
    { "vc_relay", QNAME_CVAR, QFEAT_VOICE },
    { "vc_room_mode", QNAME_CVAR, QFEAT_VOICE },
    { "vc_room_name", QNAME_CVAR, QFEAT_VOICE },
    { "vc_mic_enable", QNAME_CVAR, QFEAT_VOICE },
    { "vc_ptt_mode", QNAME_CVAR, QFEAT_VOICE },
    { "vc_vad_threshold", QNAME_CVAR, QFEAT_VOICE },
    { "vc_input_gain", QNAME_CVAR, QFEAT_VOICE },
    { "vc_receive_volume", QNAME_CVAR, QFEAT_VOICE },
    { "vc_deafen", QNAME_CVAR, QFEAT_VOICE },
    { "vc_display_name", QNAME_CVAR, QFEAT_VOICE },
    { "q2prox_voice", QNAME_MENU, QFEAT_VOICE },

    { "otx_menu", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_page", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_start_local", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_play", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_stop", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_apply_now", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_preset", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_preset_apply", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_update_check", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_update_download", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "otx_update_cancel", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "/duelbots", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "/дуэльботы", QNAME_COMMAND, QFEAT_OTX_LOCAL },
    { "cl_otx_preset_last", QNAME_CVAR, QFEAT_OTX_LOCAL },
    { "cl_otx_update_mode", QNAME_CVAR, QFEAT_OTX_LOCAL },
    { "cl_otx_update_auto_download", QNAME_CVAR, QFEAT_OTX_LOCAL },
    { "cl_otx_update_frequency", QNAME_CVAR, QFEAT_OTX_LOCAL },
    { "cl_otx_update_weekdays", QNAME_CVAR, QFEAT_OTX_LOCAL },
    { "cl_otx_update_every_days", QNAME_CVAR, QFEAT_OTX_LOCAL },
    { "cl_otx_update_window_start", QNAME_CVAR, QFEAT_OTX_LOCAL },
    { "cl_otx_update_window_end", QNAME_CVAR, QFEAT_OTX_LOCAL },
    { "cl_otx_update_channel", QNAME_CVAR, QFEAT_OTX_LOCAL },
    { "opentdm_x", QNAME_MENU, QFEAT_OTX_LOCAL },
    { "q2prox_otx_update_progress", QNAME_MENU, QFEAT_OTX_LOCAL },

    { "music_online_play", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_pause", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_stop", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_seek", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_next", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_prev", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_lucky", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_play_results", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_volume", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_queue_mode", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_end_mode", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "music_online_open_track_page", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "/musiclucky", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "/lucky", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "/повезёт", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "/повезет", QNAME_COMMAND, QFEAT_MUSIC_PLAYBACK },
    { "cl_music_online_autoplay", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },
    { "cl_demoplayer_music_online_autoplay", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },
    { "cl_music_online_autoplay_results", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },
    { "cl_demoplayer_music_online_autoplay_results", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },
    { "cl_music_online_volume", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },
    { "cl_music_online_queue_mode", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },
    { "cl_music_online_end_mode", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },
    { "cl_demoplayer_music_online_volume", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },
    { "cl_demoplayer_music_online_queue_mode", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },
    { "cl_demoplayer_music_online_end_mode", QNAME_CVAR, QFEAT_MUSIC_PLAYBACK },

    { "network_god_traffic_check", QNAME_COMMAND, QFEAT_NG_HOST_TRAFFIC },
    { "cl_network_god_traffic_monitor", QNAME_CVAR, QFEAT_NG_HOST_TRAFFIC },
    { "cl_network_god_traffic_rx_kbps", QNAME_CVAR, QFEAT_NG_HOST_TRAFFIC },
    { "cl_network_god_traffic_tx_kbps", QNAME_CVAR, QFEAT_NG_HOST_TRAFFIC },
    { "cl_network_god_traffic_sustain_sec", QNAME_CVAR, QFEAT_NG_HOST_TRAFFIC },
    { "q2prox_network_god_traffic", QNAME_MENU, QFEAT_NG_HOST_TRAFFIC },

    { "cl_network_god_traffic_app_scan", QNAME_CVAR, QFEAT_NG_APP_SCAN },

    { "cl_avfx_cpu_affinity", QNAME_CVAR, QFEAT_AVFX_CPU_AFFINITY },
    { "cl_avfx_cpu_ecores", QNAME_CVAR, QFEAT_AVFX_CPU_AFFINITY },

    FONT_TARGETS(FONT_NAMES)

    { "screenshothdr", QNAME_COMMAND, QFEAT_HDR_OUTPUT },
    { "screenshotjxl", QNAME_COMMAND, QFEAT_HDR_OUTPUT },
    { "screenshotjxr", QNAME_COMMAND, QFEAT_HDR_OUTPUT },
    { "screenshotjxr_raw", QNAME_COMMAND, QFEAT_HDR_OUTPUT },
    { "screenshotjxr_atswap", QNAME_COMMAND, QFEAT_HDR_OUTPUT },
    { "/hdrshots", QNAME_COMMAND, QFEAT_HDR_OUTPUT },
    { "/хдрснимки", QNAME_COMMAND, QFEAT_HDR_OUTPUT },
    { "gl_hdr_output", QNAME_CVAR, QFEAT_HDR_OUTPUT },
    { "gl_hdr_output_mode", QNAME_CVAR, QFEAT_HDR_OUTPUT },
    { "gl_hdr_output_debug", QNAME_CVAR, QFEAT_HDR_OUTPUT },
    { "gl_hdr_egl_app_white_max", QNAME_CVAR, QFEAT_HDR_OUTPUT },
    { "gl_hdr_screenshot_format", QNAME_CVAR, QFEAT_HDR_OUTPUT },
    { "q2prox_hdr_screenshots", QNAME_MENU, QFEAT_HDR_OUTPUT },

    { "client_update", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "cl_client_autoupdate", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "q2prox_client_updates", QNAME_MENU, QFEAT_WINDOWS_ONLY },
    { "/clientupdates", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "/обновления", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },

    { "al_bridge_retry", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "al_bridge_refresh_devices", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "al_bridge_defaults", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "al_bridge_info", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "snd_report", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "mouse_info", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "/soundbridge", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "/звуковоймост", QNAME_COMMAND, QFEAT_WINDOWS_ONLY },
    { "al_provider", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "al_bridge_on", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "al_bridge_device", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "al_bridge_fallback", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "al_bridge_update_ms", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "al_bridge_start_timeout_ms", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "al_bridge_timeout_ms", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "al_bridge_debug", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "s_auto_device", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "cl_mouse_debug", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "gl_allow_software", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "win_block_windows_key", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "win_block_alt_tab", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "win_block_alt_esc", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "win_block_alt_f4", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "win_block_alt_enter", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "win_block_alt_space", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "win_block_ctrl_esc", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "win_block_ctrl_shift_esc", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "win_block_printscreen", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "vid_windowed", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "vid_fullscreen_type", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "vid_resolution", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "vid_refresh", QNAME_CVAR, QFEAT_WINDOWS_ONLY },
    { "q2prox_sound_bridge", QNAME_MENU, QFEAT_WINDOWS_ONLY },
};

#define FONT_VALUES(target) \
    { "cl_" #target "_font_mode", "2", QFEAT_NATIVE_FONTS }, \
    { "cl_" #target "_font_mode", "3", QFEAT_NATIVE_FONTS },

static const struct {
    const char *cvar;
    const char *value;
    q2prox_feature_t feature;
} values[] = {
    FONT_TARGETS(FONT_VALUES)
    { "cl_avfx_stars_sync_debug", "4", QFEAT_WINDOWS_ONLY },
    { "vid_driver", "win32egl", QFEAT_WINDOWS_ONLY },
    { "vid_driver", "win32wgl", QFEAT_WINDOWS_ONLY },
};

const char *Q2PROX_FeatureName(q2prox_feature_t f)
{
    return (unsigned)f < QFEAT_COUNT ? features[f].name : NULL;
}

bool Q2PROX_FeatureAvailable(q2prox_feature_t f)
{
    return (unsigned)f < QFEAT_COUNT && features[f].available;
}

/* Quick names are stored in UTF-8. Console input can also use CP1251. */
static int quick_fold_letter(const char **name, bool utf8)
{
    unsigned c = (unsigned char)*(*name)++;

    if (utf8 && c >= 0x80) {
        unsigned next = (unsigned char)**name;
        if ((c != 0xd0 && c != 0xd1) || next < 0x80 || next > 0xbf)
            return -1;
        unsigned codepoint = ((c & 0x1f) << 6) | (next & 0x3f);
        if (codepoint == 0x0401 || codepoint == 0x0451)  /* Ё, ё */
            c = 0xb8;
        else if (codepoint >= 0x0410 && codepoint <= 0x044f)  /* А..я */
            c = 0xc0 + (codepoint - 0x0410);
        else
            return -1;
        ++*name;
    }

    if ((c >= 'A' && c <= 'Z') || (c >= 0xc0 && c <= 0xdf))
        c += 0x20;
    else if (c == 0xa8)  /* CP1251 Ё */
        c = 0xb8;
    return c;
}

static bool quick_name_equal(const char *name, const char *canonical, bool utf8)
{
    while (true) {
        int c = quick_fold_letter(&name, utf8);
        if (c < 0 || c != quick_fold_letter(&canonical, true))
            return false;
        if (!c)
            return true;
    }
}

bool Q2PROX_NameInfo(const char *name, q2prox_feature_t *f, q2prox_name_kind_t *kind)
{
    if (!name)
        return false;

    for (size_t i = 0; i < sizeof(names) / sizeof(names[0]); i++) {
        const char *canonical = names[i].name;
        if (name_cmp(name, canonical) &&
            !(name[0] == '/' && canonical[0] == '/' &&
              (quick_name_equal(name, canonical, true) ||
               quick_name_equal(name, canonical, false))))
            continue;
        if (f)
            *f = names[i].feature;
        if (kind)
            *kind = names[i].kind;
        return true;
    }

    return false;
}

bool Q2PROX_NameHidden(const char *name)
{
    q2prox_feature_t feature;

    return Q2PROX_NameInfo(name, &feature, NULL) && !Q2PROX_FeatureAvailable(feature);
}

bool Q2PROX_ValueHidden(const char *cvar, const char *value)
{
    if (!cvar || !value)
        return false;

    for (size_t i = 0; i < sizeof(values) / sizeof(values[0]); i++) {
        if (!name_cmp(cvar, values[i].cvar) && !name_cmp(value, values[i].value))
            return !Q2PROX_FeatureAvailable(values[i].feature);
    }

    return false;
}

#ifdef Q2PROX_FEATURE_TEST
const char *Q2PROX_TestNameAt(size_t i, q2prox_feature_t *feature, q2prox_name_kind_t *kind)
{
    if (i >= sizeof(names) / sizeof(names[0]))
        return NULL;

    *feature = names[i].feature;
    *kind = names[i].kind;
    return names[i].name;
}

const char *Q2PROX_TestValueAt(size_t i, const char **value, q2prox_feature_t *feature)
{
    if (i >= sizeof(values) / sizeof(values[0]))
        return NULL;

    *value = values[i].value;
    *feature = values[i].feature;
    return values[i].cvar;
}
#endif
