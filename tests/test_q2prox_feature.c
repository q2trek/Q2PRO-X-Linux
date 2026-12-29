#include "client/q2prox_feature.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

#ifdef _WIN32
#define PLATFORM_FEATURES true
#else
#define PLATFORM_FEATURES false
#endif

/* Independent inventory, including the quick spellings in ru_input.c. */
#define CMD(f, n)  { n, QNAME_COMMAND, QFEAT_##f }
#define CVAR(f, n) { n, QNAME_CVAR, QFEAT_##f }
#define MENU(f, n) { n, QNAME_MENU, QFEAT_##f }
#define FONT_TARGETS(X) \
    X(menu) X(console) X(browser) X(hud) X(loadout) X(draw) X(timers) X(suggestions) \
    X(modui_opentdm_score) X(modui_opentdm_hud) \
    X(modui_opentdm_x_score) X(modui_opentdm_x_hud) \
    X(modui_openffa_score) X(modui_openffa_hud) \
    X(esports_baseq2) X(esports_opentdm) X(esports_openffa) X(esports_opentdm_x)

#define FONT_NAMES(target) \
    CVAR(NATIVE_FONTS, "cl_" #target "_font_family"), \
    CVAR(NATIVE_FONTS, "cl_" #target "_font_file"), \
    CVAR(NATIVE_FONTS, "cl_" #target "_font_bold"), \
    MENU(NATIVE_FONTS, "q2prox_" #target "_font_windows_pick"), \
    MENU(NATIVE_FONTS, "q2prox_" #target "_font_file_pick"),

static const struct {
    const char *name;
    q2prox_name_kind_t kind;
    q2prox_feature_t feature;
} expected_names[] = {
    CMD(VOICE, "voice_join"),
    CMD(VOICE, "voice_leave"),
    CMD(VOICE, "voice_toggle"),
    CMD(VOICE, "voice_reconnect"),
    CMD(VOICE, "+voiceptt"),
    CMD(VOICE, "-voiceptt"),
    CMD(VOICE, "voice_deafen_toggle"),
    CMD(VOICE, "voice_mic_toggle"),
    CMD(VOICE, "voice_defaults"),
    CMD(VOICE, "/voice"),
    CMD(VOICE, "/голос"),
    CVAR(VOICE, "vc_enable"),
    CVAR(VOICE, "vc_autojoin"),
    CVAR(VOICE, "vc_server"),
    CVAR(VOICE, "vc_relay"),
    CVAR(VOICE, "vc_room_mode"),
    CVAR(VOICE, "vc_room_name"),
    CVAR(VOICE, "vc_mic_enable"),
    CVAR(VOICE, "vc_ptt_mode"),
    CVAR(VOICE, "vc_vad_threshold"),
    CVAR(VOICE, "vc_input_gain"),
    CVAR(VOICE, "vc_receive_volume"),
    CVAR(VOICE, "vc_deafen"),
    CVAR(VOICE, "vc_display_name"),
    MENU(VOICE, "q2prox_voice"),

    CMD(OTX_LOCAL, "otx_menu"),
    CMD(OTX_LOCAL, "otx_page"),
    CMD(OTX_LOCAL, "otx_start_local"),
    CMD(OTX_LOCAL, "otx_play"),
    CMD(OTX_LOCAL, "otx_stop"),
    CMD(OTX_LOCAL, "otx_apply_now"),
    CMD(OTX_LOCAL, "otx_preset"),
    CMD(OTX_LOCAL, "otx_preset_apply"),
    CMD(OTX_LOCAL, "otx_update_check"),
    CMD(OTX_LOCAL, "otx_update_download"),
    CMD(OTX_LOCAL, "otx_update_cancel"),
    CMD(OTX_LOCAL, "/duelbots"),
    CMD(OTX_LOCAL, "/дуэльботы"),
    CVAR(OTX_LOCAL, "cl_otx_preset_last"),
    CVAR(OTX_LOCAL, "cl_otx_update_mode"),
    CVAR(OTX_LOCAL, "cl_otx_update_auto_download"),
    CVAR(OTX_LOCAL, "cl_otx_update_frequency"),
    CVAR(OTX_LOCAL, "cl_otx_update_weekdays"),
    CVAR(OTX_LOCAL, "cl_otx_update_every_days"),
    CVAR(OTX_LOCAL, "cl_otx_update_window_start"),
    CVAR(OTX_LOCAL, "cl_otx_update_window_end"),
    CVAR(OTX_LOCAL, "cl_otx_update_channel"),
    MENU(OTX_LOCAL, "opentdm_x"),
    MENU(OTX_LOCAL, "q2prox_otx_update_progress"),

    CMD(MUSIC_PLAYBACK, "music_online_play"),
    CMD(MUSIC_PLAYBACK, "music_online_pause"),
    CMD(MUSIC_PLAYBACK, "music_online_stop"),
    CMD(MUSIC_PLAYBACK, "music_online_seek"),
    CMD(MUSIC_PLAYBACK, "music_online_next"),
    CMD(MUSIC_PLAYBACK, "music_online_prev"),
    CMD(MUSIC_PLAYBACK, "music_online_lucky"),
    CMD(MUSIC_PLAYBACK, "music_online_play_results"),
    CMD(MUSIC_PLAYBACK, "music_online_volume"),
    CMD(MUSIC_PLAYBACK, "music_online_queue_mode"),
    CMD(MUSIC_PLAYBACK, "music_online_end_mode"),
    CMD(MUSIC_PLAYBACK, "music_online_open_track_page"),
    CMD(MUSIC_PLAYBACK, "/musiclucky"),
    CMD(MUSIC_PLAYBACK, "/lucky"),
    CMD(MUSIC_PLAYBACK, "/повезёт"),
    CMD(MUSIC_PLAYBACK, "/повезет"),
    CVAR(MUSIC_PLAYBACK, "cl_music_online_autoplay"),
    CVAR(MUSIC_PLAYBACK, "cl_demoplayer_music_online_autoplay"),
    CVAR(MUSIC_PLAYBACK, "cl_music_online_autoplay_results"),
    CVAR(MUSIC_PLAYBACK, "cl_demoplayer_music_online_autoplay_results"),
    CVAR(MUSIC_PLAYBACK, "cl_music_online_volume"),
    CVAR(MUSIC_PLAYBACK, "cl_music_online_queue_mode"),
    CVAR(MUSIC_PLAYBACK, "cl_music_online_end_mode"),
    CVAR(MUSIC_PLAYBACK, "cl_demoplayer_music_online_volume"),
    CVAR(MUSIC_PLAYBACK, "cl_demoplayer_music_online_queue_mode"),
    CVAR(MUSIC_PLAYBACK, "cl_demoplayer_music_online_end_mode"),

    CMD(NG_HOST_TRAFFIC, "network_god_traffic_check"),
    CVAR(NG_HOST_TRAFFIC, "cl_network_god_traffic_monitor"),
    CVAR(NG_HOST_TRAFFIC, "cl_network_god_traffic_rx_kbps"),
    CVAR(NG_HOST_TRAFFIC, "cl_network_god_traffic_tx_kbps"),
    CVAR(NG_HOST_TRAFFIC, "cl_network_god_traffic_sustain_sec"),
    MENU(NG_HOST_TRAFFIC, "q2prox_network_god_traffic"),
    CVAR(NG_APP_SCAN, "cl_network_god_traffic_app_scan"),
    CVAR(AVFX_CPU_AFFINITY, "cl_avfx_cpu_affinity"),
    CVAR(AVFX_CPU_AFFINITY, "cl_avfx_cpu_ecores"),

    FONT_TARGETS(FONT_NAMES)

    CMD(HDR_OUTPUT, "screenshothdr"),
    CMD(HDR_OUTPUT, "screenshotjxl"),
    CMD(HDR_OUTPUT, "screenshotjxr"),
    CMD(HDR_OUTPUT, "screenshotjxr_raw"),
    CMD(HDR_OUTPUT, "screenshotjxr_atswap"),
    CMD(HDR_OUTPUT, "/hdrshots"),
    CMD(HDR_OUTPUT, "/хдрснимки"),
    CVAR(HDR_OUTPUT, "gl_hdr_output"),
    CVAR(HDR_OUTPUT, "gl_hdr_output_mode"),
    CVAR(HDR_OUTPUT, "gl_hdr_output_debug"),
    CVAR(HDR_OUTPUT, "gl_hdr_egl_app_white_max"),
    CVAR(HDR_OUTPUT, "gl_hdr_screenshot_format"),
    MENU(HDR_OUTPUT, "q2prox_hdr_screenshots"),

    CMD(WINDOWS_ONLY, "client_update"),
    CVAR(WINDOWS_ONLY, "cl_client_autoupdate"),
    MENU(WINDOWS_ONLY, "q2prox_client_updates"),
    CMD(WINDOWS_ONLY, "/clientupdates"),
    CMD(WINDOWS_ONLY, "/обновления"),
    CMD(WINDOWS_ONLY, "al_bridge_retry"),
    CMD(WINDOWS_ONLY, "al_bridge_refresh_devices"),
    CMD(WINDOWS_ONLY, "al_bridge_defaults"),
    CMD(WINDOWS_ONLY, "al_bridge_info"),
    CMD(WINDOWS_ONLY, "snd_report"),
    CMD(WINDOWS_ONLY, "mouse_info"),
    CMD(WINDOWS_ONLY, "/soundbridge"),
    CMD(WINDOWS_ONLY, "/звуковоймост"),
    CVAR(WINDOWS_ONLY, "al_provider"),
    CVAR(WINDOWS_ONLY, "al_bridge_on"),
    CVAR(WINDOWS_ONLY, "al_bridge_device"),
    CVAR(WINDOWS_ONLY, "al_bridge_fallback"),
    CVAR(WINDOWS_ONLY, "al_bridge_update_ms"),
    CVAR(WINDOWS_ONLY, "al_bridge_start_timeout_ms"),
    CVAR(WINDOWS_ONLY, "al_bridge_timeout_ms"),
    CVAR(WINDOWS_ONLY, "al_bridge_debug"),
    CVAR(WINDOWS_ONLY, "s_auto_device"),
    CVAR(WINDOWS_ONLY, "cl_mouse_debug"),
    CVAR(WINDOWS_ONLY, "gl_allow_software"),
    CVAR(WINDOWS_ONLY, "win_block_windows_key"),
    CVAR(WINDOWS_ONLY, "win_block_alt_tab"),
    CVAR(WINDOWS_ONLY, "win_block_alt_esc"),
    CVAR(WINDOWS_ONLY, "win_block_alt_f4"),
    CVAR(WINDOWS_ONLY, "win_block_alt_enter"),
    CVAR(WINDOWS_ONLY, "win_block_alt_space"),
    CVAR(WINDOWS_ONLY, "win_block_ctrl_esc"),
    CVAR(WINDOWS_ONLY, "win_block_ctrl_shift_esc"),
    CVAR(WINDOWS_ONLY, "win_block_printscreen"),
    CVAR(WINDOWS_ONLY, "vid_windowed"),
    CVAR(WINDOWS_ONLY, "vid_fullscreen_type"),
    CVAR(WINDOWS_ONLY, "vid_resolution"),
    CVAR(WINDOWS_ONLY, "vid_refresh"),
    MENU(WINDOWS_ONLY, "q2prox_sound_bridge"),
};

#define FONT_MODES(target) \
    { "cl_" #target "_font_mode", "2", QFEAT_NATIVE_FONTS }, \
    { "cl_" #target "_font_mode", "3", QFEAT_NATIVE_FONTS },

static const struct {
    const char *cvar;
    const char *value;
    q2prox_feature_t feature;
} expected_values[] = {
    FONT_TARGETS(FONT_MODES)
    { "cl_avfx_stars_sync_debug", "4", QFEAT_WINDOWS_ONLY },
    { "vid_driver", "win32egl", QFEAT_WINDOWS_ONLY },
    { "vid_driver", "win32wgl", QFEAT_WINDOWS_ONLY },
};

static void check_name(const char *name, q2prox_feature_t feature, q2prox_name_kind_t kind)
{
    q2prox_feature_t actual_feature;
    q2prox_name_kind_t actual_kind;

    assert(Q2PROX_NameInfo(name, &actual_feature, &actual_kind));
    assert(actual_feature == feature && actual_kind == kind);
    assert(Q2PROX_NameHidden(name) == !Q2PROX_FeatureAvailable(feature));
}

static void check_registry_names(void)
{
    bool seen[sizeof(expected_names) / sizeof(expected_names[0])] = { false };
    const size_t count = sizeof(seen) / sizeof(seen[0]);
    q2prox_feature_t feature;
    q2prox_name_kind_t kind;
    const char *name;
    size_t i = 0;

    while ((name = Q2PROX_TestNameAt(i, &feature, &kind))) {
        size_t j = 0;
        while (j < count && strcmp(name, expected_names[j].name))
            j++;
        if (j == count)
            fprintf(stderr, "Unexpected registry name: %s\n", name);
        assert(j < count);
        assert(!seen[j]);
        assert(kind == expected_names[j].kind && feature == expected_names[j].feature);
        check_name(name, expected_names[j].feature, expected_names[j].kind);
        seen[j] = true;
        i++;
    }

    for (size_t j = 0; j < count; j++) {
        if (!seen[j])
            fprintf(stderr, "Missing registry name: %s\n", expected_names[j].name);
        assert(seen[j]);
    }
}

static void check_registry_values(void)
{
    bool seen[sizeof(expected_values) / sizeof(expected_values[0])] = { false };
    const size_t count = sizeof(seen) / sizeof(seen[0]);
    q2prox_feature_t feature;
    const char *cvar, *value;
    size_t i = 0;

    while ((cvar = Q2PROX_TestValueAt(i, &value, &feature))) {
        size_t j = 0;
        while (j < count &&
               (strcmp(cvar, expected_values[j].cvar) || strcmp(value, expected_values[j].value)))
            j++;
        assert(j < count);
        assert(!seen[j]);
        assert(feature == expected_values[j].feature);
        assert(Q2PROX_ValueHidden(cvar, value) == !Q2PROX_FeatureAvailable(feature));
        seen[j] = true;
        i++;
    }

    for (size_t j = 0; j < count; j++)
        assert(seen[j]);
}

static void check_quick_names(void)
{
    const struct {
        const char *name;
        q2prox_feature_t feature;
    } cases[] = {
        { "/VoIcE", QFEAT_VOICE },
        { "/голос", QFEAT_VOICE },
        { "/ГОЛОС", QFEAT_VOICE },
        { "/гОлОс", QFEAT_VOICE },
        { "/\xe3\xee\xeb\xee\xf1", QFEAT_VOICE },
        { "/\xc3\xce\xcb\xce\xd1", QFEAT_VOICE },
        { "/\xe3\xce\xeb\xce\xf1", QFEAT_VOICE },
        { "/duelbots", QFEAT_OTX_LOCAL },
        { "/дуэльботы", QFEAT_OTX_LOCAL },
        { "/ДУЭЛЬБОТЫ", QFEAT_OTX_LOCAL },
        { "/дУэЛЬбОтЫ", QFEAT_OTX_LOCAL },
        { "/\xe4\xf3\xfd\xeb\xfc\xe1\xee\xf2\xfb", QFEAT_OTX_LOCAL },
        { "/\xc4\xd3\xdd\xcb\xdc\xc1\xce\xd2\xdb", QFEAT_OTX_LOCAL },
        { "/\xe4\xd3\xfd\xcb\xdc\xe1\xce\xf2\xdb", QFEAT_OTX_LOCAL },
        { "/musiclucky", QFEAT_MUSIC_PLAYBACK },
        { "/LuCkY", QFEAT_MUSIC_PLAYBACK },
        { "/повезёт", QFEAT_MUSIC_PLAYBACK },
        { "/ПОВЕЗЁТ", QFEAT_MUSIC_PLAYBACK },
        { "/ПоВеЗёТ", QFEAT_MUSIC_PLAYBACK },
        { "/повезет", QFEAT_MUSIC_PLAYBACK },
        { "/\xef\xee\xe2\xe5\xe7\xb8\xf2", QFEAT_MUSIC_PLAYBACK },
        { "/\xcf\xce\xc2\xc5\xc7\xa8\xd2", QFEAT_MUSIC_PLAYBACK },
        { "/\xcf\xee\xc2\xe5\xc7\xb8\xd2", QFEAT_MUSIC_PLAYBACK },
        { "/\xef\xee\xe2\xe5\xe7\xe5\xf2", QFEAT_MUSIC_PLAYBACK },
        { "/hdrshots", QFEAT_HDR_OUTPUT },
        { "/хдрснимки", QFEAT_HDR_OUTPUT },
        { "/ХдРсНиМкИ", QFEAT_HDR_OUTPUT },
        { "/\xf5\xe4\xf0\xf1\xed\xe8\xec\xea\xe8", QFEAT_HDR_OUTPUT },
        { "/\xd5\xe4\xd0\xf1\xcd\xe8\xcc\xea\xc8", QFEAT_HDR_OUTPUT },
        { "/ClientUpdates", QFEAT_WINDOWS_ONLY },
        { "/ОбНоВлЕнИя", QFEAT_WINDOWS_ONLY },
        { "/\xee\xe1\xed\xee\xe2\xeb\xe5\xed\xe8\xff", QFEAT_WINDOWS_ONLY },
        { "/\xce\xe1\xcd\xee\xc2\xeb\xc5\xed\xc8\xff", QFEAT_WINDOWS_ONLY },
        { "/soundbridge", QFEAT_WINDOWS_ONLY },
        { "/звуковоймост", QFEAT_WINDOWS_ONLY },
        { "/ЗвУкОвОйМоСт", QFEAT_WINDOWS_ONLY },
        { "/\xe7\xe2\xf3\xea\xee\xe2\xee\xe9\xec\xee\xf1\xf2", QFEAT_WINDOWS_ONLY },
        { "/\xc7\xe2\xd3\xea\xce\xe2\xce\xe9\xcc\xee\xd1\xf2", QFEAT_WINDOWS_ONLY },
    };

    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); i++)
        check_name(cases[i].name, cases[i].feature, QNAME_COMMAND);
}

int main(void)
{
    const bool expected[] = {
        [QFEAT_VOICE] = USE_VOICECHAT,
        [QFEAT_OTX_LOCAL] = USE_OTX_LOCAL,
        [QFEAT_MUSIC_PLAYBACK] = USE_AVCODEC,
#if defined(__linux__)
        [QFEAT_NG_HOST_TRAFFIC] = true,
#else
        [QFEAT_NG_HOST_TRAFFIC] = PLATFORM_FEATURES,
#endif
        [QFEAT_NG_APP_SCAN] = PLATFORM_FEATURES,
        [QFEAT_AVFX_CPU_AFFINITY] = PLATFORM_FEATURES,
        [QFEAT_NATIVE_FONTS] = PLATFORM_FEATURES,
        [QFEAT_HDR_OUTPUT] = PLATFORM_FEATURES,
        [QFEAT_WINDOWS_ONLY] = PLATFORM_FEATURES,
    };
    const char *const always_visible[] = {
        "quit", "voice_status", "voice_mic_list", "voice_mic_pick", "vc_mic_device",
        "q2prox_voice_mic_pick", "otx_apply", "otx_save", "otx_load", "otx_status",
        "cl_avfx_cpu_workers", "al_device", "vid_fullscreen", "cl_menu_font_mode",
        "cl_loadout_font_mode", "cl_draw_font_mode", "cl_draw_font_size", "cl_timers_font_mode",
        "cl_demo_index_autoscan", "/zoomblur", "cl_zoom_blur",
        "music_online_info", "gl_hdr_info", "screenshotpng",
        "/mic", "/microphone", "/микрофон", "/\xec\xe8\xea\xf0\xee\xf4\xee\xed",
        "/голосок", "/голос arg", "/\xd0",
    };

    assert(sizeof(expected) / sizeof(expected[0]) == QFEAT_COUNT);
    for (q2prox_feature_t f = 0; f < QFEAT_COUNT; f++) {
        assert(Q2PROX_FeatureName(f));
        assert(Q2PROX_FeatureAvailable(f) == expected[f]);
    }

    check_name("voice_join", QFEAT_VOICE, QNAME_COMMAND);
    check_name("VOICE_JOIN", QFEAT_VOICE, QNAME_COMMAND);
    check_name("VC_Enable", QFEAT_VOICE, QNAME_CVAR);
    check_name("q2prox_voice", QFEAT_VOICE, QNAME_MENU);
    check_quick_names();
    check_name("otx_play", QFEAT_OTX_LOCAL, QNAME_COMMAND);
    check_name("otx_start_local", QFEAT_OTX_LOCAL, QNAME_COMMAND);
    check_name("music_online_play", QFEAT_MUSIC_PLAYBACK, QNAME_COMMAND);
    check_name("Client_Update", QFEAT_WINDOWS_ONLY, QNAME_COMMAND);
    check_name("CL_Client_AutoUpdate", QFEAT_WINDOWS_ONLY, QNAME_CVAR);
    check_name("s_auto_device", QFEAT_WINDOWS_ONLY, QNAME_CVAR);
    assert(Q2PROX_NameInfo("vc_enable", NULL, NULL));

    for (size_t i = 0; i < sizeof(always_visible) / sizeof(always_visible[0]); i++) {
        assert(!Q2PROX_NameInfo(always_visible[i], NULL, NULL));
        assert(!Q2PROX_NameHidden(always_visible[i]));
    }
    assert(Q2PROX_ValueHidden("cl_menu_font_mode", "2") == !PLATFORM_FEATURES);
    assert(Q2PROX_ValueHidden("CL_MODUI_OPENFFA_HUD_FONT_MODE", "2") == !PLATFORM_FEATURES);
    assert(Q2PROX_ValueHidden("cl_modui_openffa_hud_font_mode", "3") == !PLATFORM_FEATURES);
    assert(Q2PROX_ValueHidden("cl_avfx_stars_sync_debug", "4") == !PLATFORM_FEATURES);
    assert(Q2PROX_ValueHidden("vid_driver", "WIN32EGL") == !PLATFORM_FEATURES);
    assert(!Q2PROX_ValueHidden("cl_avfx_stars_sync_debug", "3"));
    assert(!Q2PROX_ValueHidden("cl_menu_font_mode", "1"));
    assert(!Q2PROX_ValueHidden("cl_loadout_font_mode", "4"));
    assert(!Q2PROX_ValueHidden("vid_driver", "sdl"));

    check_registry_names();
    check_registry_values();
    puts("feature registry: OK");
    return 0;
}
