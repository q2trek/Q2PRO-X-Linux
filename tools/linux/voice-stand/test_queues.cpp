// Compile only through test_queues.py, which extracts the production callbacks.
#include "voicechat_lk.h"
#include <AL/al.h>
#include <cassert>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <functional>
#include <string>
#include <unistd.h>
#include <vector>

namespace livekit {
enum class TrackKind { KIND_AUDIO };
enum class TrackSource { SOURCE_MICROPHONE };
struct AudioFrame {
    int16_t marker;
    std::vector<int16_t> data() const { return std::vector<int16_t>(960, marker); }
    int samples_per_channel() const { return 960; }
    int sample_rate() const { return 48000; }
    int num_channels() const { return 1; }
};
struct Room {
    std::function<void(const AudioFrame &)> send;
    void setOnAudioFrameCallback(std::string, TrackSource, decltype(send) cb) { send = cb; }
};
struct Track {
    TrackKind kind() const { return TrackKind::KIND_AUDIO; }
    std::string identity() const { return "A"; }
    std::string name() const { return "Alice"; }
};
struct TrackSubscribedEvent { Track *participant, *track; };
struct RoomDelegate {
    virtual void onTrackSubscribed(Room &, const TrackSubscribedEvent &) = 0;
};
}

static vc_lk_callbacks_t s_cb;
static int s_num_participants;
static struct { int integer; float value; } off{}, unity{1, 1}, *vc_receive_volume = &unity,
    *vc_deafen = &off, *sys_exitonerror = &unity, *vc_enable = &unity, *vc_autojoin = &unity;
static int s_state, deleted, retries;
static char s_room_name[] = "old";
static void vc_close_capture() {}
static void vc_set_state(int next, const char *) { s_state = next; }
static void vc_start_join() {
    assert(!s_num_participants && !s_room_name[0]);
    ++retries;
}
#define USE_CLIENT 1
#define USE_VOICECHAT 1
#define USE_SDL 1
#define q_noreturn __attribute__((noreturn))
#define MAXERRORMSG 1024
#define Q_vsnprintf vsnprintf
#define tty_shutdown_input() ((void)0)
#define Sys_IsMainThread() true
#define SDL_ShowSimpleMessageBox(...) abort()
#define Q_strlcpy(dst, src, n) snprintf(dst, n, "%s", src)
#define Com_SubsystemPrintf(...) ((void)0)
#define Com_DPrintf(...) ((void)0)
#define Com_Printf(...) ((void)0)
enum { SS_OAL = 1, s_started = SS_OAL };

// The device never advances until explicitly stopped.
static std::vector<int> queued;
static int processed, marker;
static int qalGetError() { return AL_NO_ERROR; }
static void qalGenSources(int, ALuint *p) { *p = 1; }
static void qalGenBuffers(int, ALuint *p) { *p = 1; }
static void qalSourcei(...) {}
static void qalSource3f(...) {}
static void qalSourcef(...) {}
static void qalSourcePlay(...) {}
static void qalDeleteBuffers(...) {}
static void qalDeleteSources(...) { assert(queued.empty()); ++deleted; }
static void qalSourceStop(...) { processed = queued.size(); }
static void qalGetSourcei(ALuint, int key, int *out) {
    *out = key == AL_BUFFERS_PROCESSED ? processed :
           key == AL_BUFFERS_QUEUED ? int(queued.size()) : AL_PLAYING;
}
static void qalBufferData(ALuint, int format, int16_t *pcm, size_t bytes, int rate) {
    assert(format == AL_FORMAT_MONO16 && bytes == 960 * sizeof(int16_t) && rate == 48000);
    marker = *pcm;
}
static void qalSourceQueueBuffers(...) {
    queued.push_back(marker);
    assert(queued.size() <= 10);
}
static void qalSourceUnqueueBuffers(ALuint, int, ALuint *old) {
    assert(processed > 0 && !queued.empty());
    queued.erase(queued.begin());
    --processed;
    *old = 1;
}

#include "voice.inc"

int main(int argc, char **) {
    assert(!vc_lk_exit_handlers_unsafe());
    if (argc > 1) {
        std::promise<void> started, blocked;
        lk_attempt_spawn([&started, f = blocked.get_future().share()] {
            started.set_value();
            f.wait();
        });
        started.get_future().wait();
        assert(s_jobs.load() == 1 && !skip_exit_handlers);
        puts("active jobs=1, shutdown not called, sys_exitonerror=1");
        std::atexit([] { abort(); });
        Sys_Error("LiveKit job active");
    }

    livekit::Room room;
    livekit::Track track;
    Delegate delegate;
    s_active_room = &room;
    s_cb.on_participant_join = lk_on_participant_join;
    s_cb.on_participant_leave = lk_on_participant_leave;
    s_cb.on_audio_frame = lk_on_audio_frame;
    delegate.onTrackSubscribed(room, {&track, &track});
    auto old = room.send;
    for (int16_t i = 1; i <= 12; ++i) {
        old({i});
        vc_lk_frame();
        assert(int(queued.size()) == (i - 1) % 10 + 1);
    }
    assert((queued == std::vector<int>{10, 11})); // PCM scale is 32767 / 32768
    puts("12 x 20ms, peak=10, after overrun: markers 11,12");

    old({100});
    lk_event(s_generation, EventType::Leave, "A");
    assert(s_audio_events.empty());
    vc_lk_frame();
    float pcm[961] = {0.5f};
    lk_on_audio_frame("A", pcm, 961);
    assert(!s_num_participants && queued.empty());
    old({200});
    delegate.onTrackSubscribed(room, {&track, &track});
    old({300});
    room.send({400});
    vc_lk_frame();
    assert(s_num_participants == 1 && (queued == std::vector<int>{399}));
    lk_on_audio_frame("A", pcm, 961);
    assert(queued.back() == 16383);
    puts("Leave/rejoin: dropped 100,200,300, accepted 400, clamped 961 samples");

    const int before = deleted;
    s_state = VC_CONNECTING;
    s_cb.on_disconnected = lk_on_disconnected;
    // A worker can report success after EOS, even after the game thread
    // has already removed Disconnected from its queue.
    lk_event(s_generation, EventType::Disconnected, "early close");
    lk_event(s_generation, EventType::Connected, "late worker");
    assert(s_events.size() == 1 && s_events.front().type == EventType::Disconnected);
    vc_lk_frame();
    assert(s_state == VC_ERROR && !s_num_participants && !s_room_name[0]);
    assert(deleted == before + 1 && queued.empty());
    lk_event(s_generation, EventType::Connected, "after drain");
    lk_event(s_generation, EventType::Disconnected, "duplicate EOS");
    assert(s_events.empty());
    ++s_generation;
    lk_event(s_generation, EventType::Connected, "new room");
    assert(s_events.size() == 1 && s_events.front().type == EventType::Connected);
    lk_event(s_generation, EventType::Join, "B", "Bob");
    vc_lk_frame();
    assert(s_num_participants == 1 && vc_find_participant("B") && !vc_find_participant("A"));
    s_state = VC_CONNECTED;
    lk_event(s_generation, EventType::Disconnected, "relay drop");
    vc_lk_frame();
    assert(retries == 1 && deleted == before + 2 && !s_num_participants);
}
