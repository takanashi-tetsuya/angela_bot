#pragma once

#include <cstddef>
#include <cstdint>

// One desktop microphone, 20 ms of 16 kHz little-endian mono PCM16 per call.
// Returns 1 for speech, 0 for noise, or -1 when the detector cannot classify.
int classify_speech(const uint8_t *pcm, size_t bytes);
void reset_speech_vad();
