/*
 * From the source root, replacing BUILD with the voice-enabled release build directory:
 * cc -fms-extensions -O2 -ffunction-sections -fdata-sections -Wl,--gc-sections -std=c11 \
 *    -D_GNU_SOURCE -DHAVE_CONFIG_H -DUSE_CLIENT=1 -DUSE_REF=1 -IBUILD -Iinc \
 *    $(pkg-config --cflags sdl2) tools/linux/test_voice_capture.c -lm -o BUILD/check-capture
 * BUILD/check-capture
 */
#include <assert.h>
#include "../../src/client/voicechat.c"
#include "../../src/client/ui/voicemic.c"

static int samples, reads, sent, opens, closes;
static int failures, pending, leaked;
static bool lost;
static bool missing;
static const char *opened;
static int popped;
static from_t selection;
#define CHECK(test) do { if (!(test)) { fprintf(stderr, "%d FAIL %s\n", __LINE__, #test); failures++; } } while (0)

sndstarted_t s_started = SS_OAL;
bool qal_capture_available = true;
unsigned com_localTime;

static ALCdevice *open_mic(const char *name, ALCuint rate, ALCenum format, ALCsizei count)
{
    if (missing && name)
        return NULL;
    opens++;
    opened = name;
    return (ALCdevice *)&samples;
}
static ALCboolean close_mic(ALCdevice *dev) { closes++; return ALC_TRUE; }
static void noop(ALCdevice *dev) {}
static void read_mic(ALCdevice *dev, void *pcm, ALCsizei n)
{
    reads++;
    for (int i = 0; i < n; i++)
        ((int16_t *)pcm)[i] = i < pending ? -1234 : samples;
    pending = pending > n ? pending - n : 0;
}

LPALCCAPTUREOPENDEVICE qalcCaptureOpenDevice = open_mic;
LPALCCAPTURECLOSEDEVICE qalcCaptureCloseDevice = close_mic;
LPALCCAPTURESTART qalcCaptureStart = noop;
LPALCCAPTURESTOP qalcCaptureStop = noop;
LPALCCAPTURESAMPLES qalcCaptureSamples = read_mic;
ALCint QAL_GetCaptureSamples(ALCdevice *dev) { return lost ? -1 : pending ? pending : VC_FRAME_SAMPLES; }
const char *QAL_EnumerateCaptureDevices(void) { return "console mic\0"; }
const char *QAL_GetDefaultCaptureDevice(void) { return "default mic"; }
bool vc_lk_init(const vc_lk_callbacks_t *cb) { return true; }
void vc_lk_set_mic_muted(bool muted) {}
void vc_lk_publish_audio(const int16_t *pcm, int frames, int rate)
{
    for (int i = 0; i < frames; i++)
        if (pcm[i] == -1234)
            leaked++;
    sent++;
}
bool Q2PROX_FeatureAvailable(q2prox_feature_t f) { return true; }
bool S_ServerControlCommandRefused(void) { return false; }
bool S_QualificationFixtures(void) { return false; }
void Cmd_Register(const cmdreg_t *reg) {}
void Cmd_AddCommand(const char *name, xcommand_t func) {}
int Cmd_Argc(void) { return 2; }
char *Cmd_Argv(int arg) { return "1"; }
void UI_PopMenu(void) { popped++; }
void Com_SubsystemPrintf(print_type_t type, print_subsystem_t sub, const char *fmt, ...) {}
size_t Q_scnprintf(char *dst, size_t size, const char *fmt, ...) { return 0; }

void Cvar_SetByVar(cvar_t *v, const char *s, from_t from)
{
    v->string = (char *)s;
    v->integer = atoi(s);
    v->value = atof(s);
    if (v->changed && from != FROM_CODE)
        v->changed(v);
}
void Cvar_SetInteger(cvar_t *v, int value, from_t from)
{
    Cvar_SetByVar(v, value ? "1" : "0", from);
}
cvar_t *Cvar_Get(const char *name, const char *s, int flags)
{
    static cvar_t vars[32];
    static int i;
    cvar_t *v = &vars[i++];
    Cvar_SetByVar(v, s, FROM_CODE);
    return v;
}

cvar_t *Cvar_SetEx(const char *name, const char *s, from_t from)
{
    assert(!strcmp(name, "vc_mic_device"));
    selection = from;
    if (strcmp(s, vc_mic_device->string))
        Cvar_SetByVar(vc_mic_device, s, from);
    return vc_mic_device;
}

cvar_t *Cvar_Set(const char *name, const char *s)
{
    return Cvar_SetEx(name, s, FROM_CODE);
}

static int frame(int amplitude)
{
    samples = amplitude;
    int before = sent;
    vc_tick_capture();
    return sent - before;
}

int main(void)
{
    VC_Init();
    CHECK(!vc_enable->integer && !vc_mic_enable->integer && !vc_autojoin->integer);
    CHECK(!strcmp(vc_ptt_mode->string, "1"));
    Cvar_SetByVar(vc_enable, "1", FROM_CONSOLE);
    Cvar_SetByVar(vc_mic_enable, "1", FROM_CONSOLE);
    s_state = VC_CONNECTED;
    vc_open_capture();
    CHECK(opens == 1 && !frame(10000));
    vc_ptt_down_f();
    CHECK(frame(10000));
    int before = reads;
    Cvar_SetByVar(vc_mic_enable, "0", FROM_MENU);
    CHECK(closes == 1 && !s_mic_open);
    CHECK(!frame(10000) && reads == before);
    vc_ptt_down_f();
    Cvar_SetByVar(vc_mic_enable, "1", FROM_CONSOLE);
    CHECK(opens == 2 && !frame(10000));
    vc_ptt_down_f();
    CHECK(frame(10000));
    vc_close_capture();
    vc_open_capture();
    CHECK(!frame(10000));
    vc_ptt_up_f();

    const char *invalid[] = {"2", "0x0g", "-1", "0.5", "", "1bad"};
    for (int i = 0; i < q_countof(invalid); i++) {
        Cvar_SetByVar(vc_ptt_mode, invalid[i], FROM_CONSOLE);
        vc_ptt_down_f();
        CHECK(!frame(10000));
        CHECK(strstr(VC_GetStatusString(), "invalid vc_ptt_mode"));
    }
    Cvar_SetByVar(vc_ptt_mode, "0", FROM_MENU);
    vc_vad_threshold->value = 0.125f;
    CHECK(!frame(4095));
    CHECK(frame(4096));
    CHECK(strstr(VC_GetStatusString(), " | TX"));
    for (int i = 0; i < 30; i++)
        CHECK(frame(0));
    CHECK(!frame(0) && !strstr(VC_GetStatusString(), " | TX"));
    CHECK(frame(4097));
    Cvar_SetByVar(vc_ptt_mode, "1", FROM_MENU);
    CHECK(!frame(4097));
    Cvar_SetByVar(vc_ptt_mode, "0", FROM_MENU);
    CHECK(!frame(0));
    CHECK(frame(4097));
    vc_close_capture();
    vc_open_capture();
    CHECK(!frame(0));
    CHECK(frame(4097));
    Cvar_SetByVar(vc_mic_enable, "0", FROM_CONSOLE);
    CHECK(!s_mic_open && !frame(4097));
    Cvar_SetByVar(vc_mic_enable, "1", FROM_MENU);
    CHECK(s_mic_open && !frame(0));
    CHECK(frame(4097));
    menuAction_t row = { .cmd = "replacement" };
    CHECK(VoiceMic_Activate(&row.generic) == QMS_OUT && popped == 1);
    CHECK(s_mic_open && !frame(0));
    CHECK(frame(4097));
    int closed = closes;
    row.cmd = "second microphone";
    CHECK(VoiceMic_Activate(&row.generic) == QMS_OUT && popped == 2);
    CHECK(closes == closed + 1 && opened && !strcmp(opened, row.cmd) && selection == FROM_MENU);
    CHECK(!frame(0));
    CHECK(frame(4097));
    lost = true;
    before = reads;
    for (int i = 0; i < 3; i++)
        CHECK(!frame(4097));
    CHECK(!s_mic_open && reads == before);
    CHECK(strstr(VC_GetStatusString(), "mic unavailable"));
    lost = false;
    CHECK(VoiceMic_Activate(&row.generic) == QMS_OUT && popped == 3);
    CHECK(s_mic_open && !frame(0));
    CHECK(frame(4097));
    vc_mic_pick_f();
    CHECK(opened && !strcmp(opened, "console mic") && selection == FROM_CONSOLE);
    CHECK(!frame(0) && frame(4097));
    vc_mic_toggle_f();
    CHECK(!s_mic_open && !frame(4097));
    CHECK(VoiceMic_Activate(&row.generic) == QMS_OUT && !s_mic_open);
    vc_mic_toggle_f();
    CHECK(s_mic_open && opened && !strcmp(opened, row.cmd) && !frame(0));
    vc_close_capture();
    missing = true;
    vc_rebuild_mic_list();
    CHECK(!strcmp(vc_mic_device->string, row.cmd));
    vc_open_capture();
    CHECK(!s_mic_open && !frame(4097));
    CHECK(strstr(VC_GetStatusString(), "mic unavailable: second microphone"));
    row.cmd = "(default)";
    CHECK(VoiceMic_Activate(&row.generic) == QMS_OUT && s_mic_open && !opened);
    CHECK(frame(4097));
    Cvar_SetByVar(vc_ptt_mode, "1", FROM_CONSOLE);
    const int buffered[] = {17, VC_FRAME_SAMPLES, 2 * VC_FRAME_SAMPLES + 41, VC_CAPTURE_BUF_FRAMES};
    for (int i = 0; i < q_countof(buffered); i++) {
        pending = buffered[i];
        vc_ptt_down_f();
        CHECK(!pending && s_ptt_active);
        CHECK(frame(10000) && !leaked);
        before = reads;
        vc_ptt_down_f(); // key repeat must not discard live speech
        CHECK(reads == before);
        vc_ptt_up_f();
        pending = 0;
    }
    lost = true;
    vc_ptt_down_f();
    CHECK(!s_mic_open && !s_ptt_active);
    vc_close_capture();
    CHECK(opens == closes);
    printf("voice capture: %d failures\n", failures);
    return failures != 0;
}
