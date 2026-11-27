#include "speech_vad.h"
#include <array>
#include <dlfcn.h>
#include <mutex>

namespace {
struct VadInst;
struct Detector {
    void *library = nullptr;
    VadInst *instance = nullptr;
    void (*free_instance)(VadInst *) = nullptr;
    int (*process)(VadInst *, int, const int16_t *, size_t) = nullptr;
    bool attempted = false;

    void open() {
        attempted = true;
        // Only this installed ABI is supported. The desktop also runs without it.
        library = dlopen("libwebrtc-audio-processing-1.so.3", RTLD_NOW | RTLD_LOCAL);
        if (!library) return;
        const auto create = reinterpret_cast<VadInst *(*)()>(dlsym(library, "WebRtcVad_Create"));
        const auto init = reinterpret_cast<int (*)(VadInst *)>(dlsym(library, "WebRtcVad_Init"));
        const auto set_mode = reinterpret_cast<int (*)(VadInst *, int)>(dlsym(library, "WebRtcVad_set_mode"));
        free_instance = reinterpret_cast<decltype(free_instance)>(dlsym(library, "WebRtcVad_Free"));
        process = reinterpret_cast<decltype(process)>(dlsym(library, "WebRtcVad_Process"));
        if (!create || !init || !set_mode || !free_instance || !process) return;
        instance = create();
        if (instance && (init(instance) != 0 || set_mode(instance, 2) != 0)) {
            free_instance(instance);
            instance = nullptr;
        }
    }

    void close() {
        if (instance) free_instance(instance);
        if (library) dlclose(library);
        *this = {};
    }
};

Detector detector;
std::mutex detector_mutex;
}

int classify_speech(const uint8_t *pcm, size_t bytes) {
    constexpr size_t samples = 320;
    if (!pcm || bytes != samples * 2) return -1;
    std::lock_guard<std::mutex> lock(detector_mutex);
    if (!detector.attempted) detector.open();
    if (!detector.instance) return -1;
    // PackedByteArray storage need not be int16_t-aligned or in host byte order.
    std::array<int16_t, samples> frame;
    for (size_t i = 0; i < samples; ++i) {
        const int value = pcm[2 * i] | (pcm[2 * i + 1] << 8);
        // Desktop microphone gain can make steady fan noise exceed WebRTC's
        // speech thresholds indefinitely. Give its classifier headroom; the
        // original PCM still goes to the recognizer and the level meter.
        const int sample = value < 32768 ? value : value - 65536;
        frame[i] = static_cast<int16_t>(sample / 6);
    }
    return detector.process(detector.instance, 16000, frame.data(), samples);
}

void reset_speech_vad() {
    std::lock_guard<std::mutex> lock(detector_mutex);
    detector.close();
}
