// Private stdin/stdout worker for Qwen3-TTS 0.6B CustomVoice on Linux.
// One request is a UTF-8 byte count, vector byte count, float rate, text and
// optional speaker vector. Each response is one length-prefixed RIFF/WAVE file.
#include "qwen_tts.h"
#include "qwen_tts_audio.h"
#include <stdlib.h>

static int speak(qwen_tts_ctx_t *ctx, const char *text, float rate) {
    float *audio = NULL;
    int samples = 0;
    ctx->seed++;
    if (qwen_tts_generate(ctx, text, &audio, &samples) || !audio || samples <= 0) {
        free(audio);
        return -1;
    }
    if (rate != 1.0f) {
        float *stretched = NULL;
        int length = 0;
        if (!qwen_audio_time_stretch(audio, samples, rate, QWEN_TTS_SAMPLE_RATE, &stretched, &length)) {
            free(audio);
            audio = stretched;
            samples = length;
        }
    }
    int result = qwen_tts_write_wav("/dev/stdout", audio, samples, QWEN_TTS_SAMPLE_RATE);
    free(audio);
    return result;
}

static int serve(qwen_tts_ctx_t *ctx) {
    char text[4801];  // 1200 Unicode characters
    uint32_t size, vector_size;
    float rate;
    if (ctx->config.hidden_size != 1024) return 1;
    ctx->speaker_embedding = malloc(1024 * sizeof(float));
    if (!ctx->speaker_embedding) return 1;
    qwen_tts_set_language(ctx, "Japanese");
    ctx->speaker_id = qwen_tts_resolve_speaker(ctx, "ono_anna");
    ctx->max_tokens = 120 * QWEN_TTS_FRAME_RATE;
    ctx->xvector_only = 1;
    puts("ready");
    fflush(stdout);
    while (fread(&size, sizeof(size), 1, stdin) == 1) {
        if (!size || size >= sizeof(text) ||
            fread(&vector_size, sizeof(vector_size), 1, stdin) != 1 ||
            (vector_size && vector_size != 1024 * sizeof(float)) ||
            fread(&rate, sizeof(rate), 1, stdin) != 1 || !(rate >= 0.5f && rate <= 2.0f) ||
            fread(text, 1, size, stdin) != size ||
            fread(ctx->speaker_embedding, 1, vector_size, stdin) != vector_size) return 1;
        ctx->voice_clone = vector_size != 0;
        text[size] = 0;
        if (speak(ctx, text, rate)) return 1;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 2) return 1;
    qwen_set_threads(4);
    qwen_tts_ctx_t *ctx = qwen_tts_load_ex(argv[1], 1, 1, 0);
    if (!ctx) return 1;
    int result = serve(ctx);
    qwen_tts_unload(ctx);
    return result;
}
