/* sonatina_codec: C ABI over the Sonatina SBC / LDAC encoders for the
 * user-mode host (SonatinaHost, phase U). Same encoder code as the kernel
 * driver (codec_sbc.c + libsbc, codec_ldac.c + libldac fixed point). */
#include "codec_sbc.h"
#include "codec_ldac.h"
#include "aacenc_lib.h"   /* Fraunhofer FDK AAC (third_party/fdk-aac) */
#include "aacdecoder_lib.h"  /* the decoder half: AAC-ELD microphone of the AirPods (1.4.0) */
#include "freeaptx.h"     /* aptX / aptX HD (third_party/libfreeaptx, LGPL-2.1+) */
#include "sbc.h"          /* libsbc (Google, Apache-2.0): mSBC for HFP wide-band speech */
#include "rnnoise.h"      /* RNNoise v0.1.1 (Xiph/Mozilla, BSD-3-Clause): microphone noise reduction */
#define _USE_MATH_DEFINES
#include <math.h>
#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define SONT_API __declspec(dllexport)
#else
#define SONT_API __attribute__((visibility("default")))
#endif

SONT_API int sont_codec_version(void) { return 9; }

/* ------------------------------------------------------------------ LDAC */

SONT_API void *sont_ldac_create(unsigned sampling, unsigned channel_mode,
                                unsigned eqmid, unsigned mtu)
{
    SONT_LDAC_PARAMS p;
    p.sampling = sampling;
    p.channel_mode = (uint8_t)channel_mode;   /* 0 mono, 1 dual, 2 stereo */
    p.eqmid = (uint8_t)eqmid;                 /* 0 HQ, 1 SQ, 2 MQ */
    return SontLdacEncoderCreate(&p, (uint16_t)mtu);
}

SONT_API void sont_ldac_destroy(void *h) { SontLdacEncoderDestroy((SONT_LDAC_ENCODER *)h); }

SONT_API int sont_ldac_set_eqmid(void *h, unsigned eqmid)
{
    return SontLdacSetEqmid((SONT_LDAC_ENCODER *)h, (uint8_t)eqmid);
}

/* pcm: 128 frames of interleaved int16. Returns <0 on error, otherwise the
 * number of LDAC frames written to out (0 while libldac buffers). */
SONT_API int sont_ldac_encode(void *h, const int16_t *pcm, uint8_t *out,
                              unsigned capacity, unsigned *written)
{
    size_t w = 0;
    uint8_t frames = 0;
    if (written) {
        *written = 0;
    }
    if (SontLdacEncode((SONT_LDAC_ENCODER *)h, pcm, SONT_LDAC_PCM_SAMPLES_PER_PUSH,
                       out, capacity, &w, &frames) != 0) {
        return -1;
    }
    if (written) {
        *written = (unsigned)w;
    }
    return frames;
}

/* ------------------------------------------------------------------ SBC */

SONT_API void *sont_sbc_create(unsigned sampling, unsigned channel_mode, unsigned blocks,
                               unsigned subbands, unsigned allocation, unsigned bitpool)
{
    SONT_SBC_PARAMS p;
    p.sampling = sampling;
    p.channel_mode = (uint8_t)channel_mode;   /* 0 mono, 1 dual, 2 stereo, 3 joint */
    p.blocks = (uint8_t)blocks;
    p.subbands = (uint8_t)subbands;
    p.allocation = (uint8_t)allocation;       /* 0 SNR, 1 loudness */
    p.min_bitpool = 2;
    p.max_bitpool = (uint8_t)bitpool;
    return SontSbcEncoderCreate(&p, (uint8_t)bitpool);
}

SONT_API void sont_sbc_destroy(void *h) { SontSbcEncoderDestroy((SONT_SBC_ENCODER *)h); }

SONT_API unsigned sont_sbc_frame_bytes(unsigned sampling, unsigned channel_mode, unsigned blocks,
                                       unsigned subbands, unsigned allocation, unsigned bitpool)
{
    SONT_SBC_PARAMS p;
    p.sampling = sampling;
    p.channel_mode = (uint8_t)channel_mode;
    p.blocks = (uint8_t)blocks;
    p.subbands = (uint8_t)subbands;
    p.allocation = (uint8_t)allocation;
    p.min_bitpool = 2;
    p.max_bitpool = (uint8_t)bitpool;
    return SontSbcEncodedFrameBytes(&p, (uint8_t)bitpool);
}

/* pcm: blocks*subbands frames of interleaved int16 (128 for 16x8).
 * Returns bytes written, <0 on error. */
SONT_API int sont_sbc_encode(void *h, const int16_t *pcm, unsigned samples_per_ch,
                             uint8_t *out, unsigned capacity)
{
    size_t w = 0;
    if (SontSbcEncode((SONT_SBC_ENCODER *)h, pcm, samples_per_ch, out, capacity, &w) != 0) {
        return -1;
    }
    return (int)w;
}

/* Adaptive quality (1.3.0): a new bitpool from the next frame on, the filter bank keeps
 * its history (no click). Returns the new frame size in bytes, <0 when refused. */
SONT_API int sont_sbc_set_bitpool(void *h, unsigned bitpool)
{
    SONT_SBC_PARAMS p;
    memset(&p, 0, sizeof(p));
    p.min_bitpool = 2;
    p.max_bitpool = 250;
    if (SontSbcSetBitpool((SONT_SBC_ENCODER *)h, &p, (uint8_t)bitpool) != 0) {
        return -1;
    }
    p.sampling = 48000;
    p.channel_mode = 3;
    p.blocks = 16;
    p.subbands = 8;
    p.allocation = 1;
    return (int)SontSbcEncodedFrameBytes(&p, (uint8_t)bitpool);
}

/* ------------------------------------------------------------------ AAC */

/* FDK cuts at 17 kHz at every bitrate above 96 kbit/s a channel. With room to spare the
 * treble goes on to 19 kHz; with less, the default (1.4.3). */
static UINT sont_aac_bandwidth(unsigned bitrate, unsigned channels)
{
    unsigned each = bitrate / (channels ? channels : 1);
    return each >= 112000 ? 19000 : 0;
}

/* AAC-LC in LATM (audioMuxVersion 0, StreamMuxConfig in every frame), the A2DP
 * packetization: one AudioMuxElement = one RTP payload. Settings follow Android's
 * a2dp_aac_encoder: afterburner on, peak bitrate bounded by the media MTU so that
 * no frame exceeds a packet. vbr_mode 0 = CBR (bitrate), 1..5 = FDK VBR modes. */
SONT_API void *sont_aac_create(unsigned sampling, unsigned channels, unsigned bitrate,
                               unsigned peak_bitrate, unsigned vbr_mode)
{
    HANDLE_AACENCODER h = NULL;
    AACENC_InfoStruct info;
    if (aacEncOpen(&h, 0x01 /* AAC only */, channels) != AACENC_OK) {
        return NULL;
    }
    if (aacEncoder_SetParam(h, AACENC_AOT, AOT_AAC_LC) != AACENC_OK ||
        aacEncoder_SetParam(h, AACENC_SAMPLERATE, sampling) != AACENC_OK ||
        aacEncoder_SetParam(h, AACENC_CHANNELMODE, channels == 1 ? MODE_1 : MODE_2) != AACENC_OK ||
        aacEncoder_SetParam(h, AACENC_CHANNELORDER, 1) != AACENC_OK ||
        aacEncoder_SetParam(h, AACENC_TRANSMUX, TT_MP4_LATM_MCP1) != AACENC_OK ||
        aacEncoder_SetParam(h, AACENC_HEADER_PERIOD, 1) != AACENC_OK ||
        aacEncoder_SetParam(h, AACENC_AUDIOMUXVER, 0) != AACENC_OK ||
        aacEncoder_SetParam(h, AACENC_GRANULE_LENGTH, 1024) != AACENC_OK ||
        aacEncoder_SetParam(h, AACENC_AFTERBURNER, 1) != AACENC_OK ||
        aacEncoder_SetParam(h, AACENC_BITRATEMODE, vbr_mode) != AACENC_OK) {
        aacEncClose(&h);
        return NULL;
    }
    if (vbr_mode == 0 && aacEncoder_SetParam(h, AACENC_BITRATE, bitrate) != AACENC_OK) {
        aacEncClose(&h);
        return NULL;
    }
    if (vbr_mode == 0 &&
        aacEncoder_SetParam(h, AACENC_BANDWIDTH, sont_aac_bandwidth(bitrate, channels)) != AACENC_OK) {
        aacEncClose(&h);
        return NULL;
    }
    if (peak_bitrate && aacEncoder_SetParam(h, AACENC_PEAK_BITRATE, peak_bitrate) != AACENC_OK) {
        aacEncClose(&h);
        return NULL;
    }
    if (aacEncEncode(h, NULL, NULL, NULL, NULL) != AACENC_OK ||
        aacEncInfo(h, &info) != AACENC_OK || info.frameLength != 1024) {
        aacEncClose(&h);
        return NULL;
    }
    return h;
}

SONT_API void sont_aac_destroy(void *h)
{
    HANDLE_AACENCODER e = (HANDLE_AACENCODER)h;
    if (e) {
        aacEncClose(&e);
    }
}

/* Effective encoder settings, for logs: bitrate, peak bitrate, delay in samples. */
SONT_API int sont_aac_get(void *h, unsigned what)
{
    HANDLE_AACENCODER e = (HANDLE_AACENCODER)h;
    AACENC_InfoStruct info;
    switch (what) {
    case 0: return (int)aacEncoder_GetParam(e, AACENC_BITRATE);
    case 1: return (int)aacEncoder_GetParam(e, AACENC_PEAK_BITRATE);
    case 2: return aacEncInfo(e, &info) == AACENC_OK ? (int)info.nDelay : -1;
    default: return -1;
    }
}

/* Adaptive quality (1.3.0): FDK takes a new bitrate at the next frame (configuration
 * re-init only, the encoder states and the bit reservoir carry on). 0 ok, <0 refused. */
SONT_API int sont_aac_set_bitrate(void *h, unsigned bitrate)
{
    HANDLE_AACENCODER e = (HANDLE_AACENCODER)h;
    if (aacEncoder_SetParam(e, AACENC_BITRATE, bitrate) != AACENC_OK) {
        return -1;
    }
    /* A2DP here is always stereo */
    return aacEncoder_SetParam(e, AACENC_BANDWIDTH, sont_aac_bandwidth(bitrate, 2)) == AACENC_OK ? 0 : -1;
}

/* pcm: `frames` frames of interleaved int16 (1024 per call keeps one AU out per call).
 * Returns the bytes of one AudioMuxElement written to out, 0 while the encoder fills
 * its look-ahead, <0 on error. */
SONT_API int sont_aac_encode(void *h, const int16_t *pcm, unsigned frames, unsigned channels,
                             uint8_t *out, unsigned capacity)
{
    HANDLE_AACENCODER e = (HANDLE_AACENCODER)h;
    AACENC_BufDesc in_desc = {0}, out_desc = {0};
    AACENC_InArgs in_args = {0};
    AACENC_OutArgs out_args = {0};
    void *in_ptr = (void *)pcm, *out_ptr = out;
    INT in_id = IN_AUDIO_DATA, in_size = (INT)(frames * channels * 2), in_el = 2;
    INT out_id = OUT_BITSTREAM_DATA, out_size = (INT)capacity, out_el = 1;

    in_desc.numBufs = 1;
    in_desc.bufs = &in_ptr;
    in_desc.bufferIdentifiers = &in_id;
    in_desc.bufSizes = &in_size;
    in_desc.bufElSizes = &in_el;
    out_desc.numBufs = 1;
    out_desc.bufs = &out_ptr;
    out_desc.bufferIdentifiers = &out_id;
    out_desc.bufSizes = &out_size;
    out_desc.bufElSizes = &out_el;
    in_args.numInSamples = (INT)(frames * channels);

    if (aacEncEncode(e, &in_desc, &out_desc, &in_args, &out_args) != AACENC_OK) {
        return -1;
    }
    return out_args.numOutBytes;
}

/* ------------------------------------------------------------------ aptX / aptX HD */

/* hd = 0: aptX (4 bytes per 4 stereo samples), 1: aptX HD (6 bytes). */
SONT_API void *sont_aptx_create(unsigned hd) { return aptx_init(hd ? 1 : 0); }

SONT_API void sont_aptx_destroy(void *h)
{
    if (h) {
        aptx_finish((struct aptx_context *)h);
    }
}

/* pcm: `frames` stereo frames of interleaved int16, frames a multiple of 4. The
 * codec takes 24-bit samples: int16 is widened (<< 8). Returns bytes written. */
SONT_API int sont_aptx_encode(void *h, const int16_t *pcm, unsigned frames,
                              uint8_t *out, unsigned capacity)
{
    unsigned char in[4 * 2 * 3 * 32];   /* 128 stereo frames of 24 bit per pass */
    unsigned done = 0, total = 0;
    if (h == NULL || (frames & 3) != 0) {
        return -1;
    }
    while (done < frames) {
        unsigned n = frames - done, i;
        size_t written = 0, used;
        if (n > 128) {
            n = 128;
        }
        for (i = 0; i < n * 2; i++) {
            int32_t v = (int32_t)pcm[done * 2 + i] * 256;
            in[i * 3 + 0] = (unsigned char)(v & 0xFF);
            in[i * 3 + 1] = (unsigned char)((v >> 8) & 0xFF);
            in[i * 3 + 2] = (unsigned char)((v >> 16) & 0xFF);
        }
        used = aptx_encode((struct aptx_context *)h, in, n * 6, out + total, capacity - total,
                           &written);
        if (used != n * 6) {
            return -1;   /* output buffer too small */
        }
        total += (unsigned)written;
        done += n;
    }
    return (int)total;
}

/* ------------------------------------------------------------------ volume */

/* Software volume for interleaved int16 PCM, gain in Q16 (65536 = 0 dB), ramped
 * linearly from g0 to g1 over the block to avoid zipper noise. Saturating. */
SONT_API void sont_pcm_gain(int16_t *pcm, unsigned frames, unsigned channels,
                            int g0_q16, int g1_q16)
{
    unsigned i, c;
    if (pcm == NULL || frames == 0 || channels == 0) {
        return;
    }
    for (i = 0; i < frames; i++) {
        int64_t g = (int64_t)g0_q16 + ((int64_t)(g1_q16 - g0_q16) * (int64_t)i) / (int64_t)frames;
        for (c = 0; c < channels; c++) {
            int64_t v = ((int64_t)pcm[i * channels + c] * g) >> 16;
            if (v > 32767) {
                v = 32767;
            } else if (v < -32768) {
                v = -32768;
            }
            pcm[i * channels + c] = (int16_t)v;
        }
    }
}

/* ------------------------------------------------------------------ mSBC (HFP) */

/* HFP 1.7+ wide-band speech: 16 kHz mono, 120 samples per frame. On the SCO link
 * each frame is sent as 60 bytes: H2 synchronisation header (0x01, then 0x08,
 * 0x38, 0xC8, 0xF8 in turn), the 57-byte mSBC frame, one padding byte. */
typedef struct {
    sbc_t enc;
    sbc_t dec;
    unsigned seq;
} SONT_MSBC;

static const uint8_t sont_h2[4] = {0x08, 0x38, 0xC8, 0xF8};

SONT_API void *sont_msbc_create(void)
{
    SONT_MSBC *m = (SONT_MSBC *)calloc(1, sizeof(SONT_MSBC));
    if (m) {
        sbc_reset(&m->enc);
        sbc_reset(&m->dec);
    }
    return m;
}

SONT_API void sont_msbc_destroy(void *h) { free(h); }

static void sont_msbc_frame(struct sbc_frame *f)
{
    memset(f, 0, sizeof(*f));
    f->msbc = true;
    f->freq = SBC_FREQ_16K;
    f->mode = SBC_MODE_MONO;
    f->bam = SBC_BAM_LOUDNESS;
    f->nblocks = 15;
    f->nsubbands = 8;
    f->bitpool = 26;
}

/* pcm: 120 samples. out: 60 bytes. Returns 60, <0 on error. */
SONT_API int sont_msbc_encode(void *h, const int16_t *pcm, uint8_t *out)
{
    SONT_MSBC *m = (SONT_MSBC *)h;
    struct sbc_frame f;
    if (m == NULL || pcm == NULL || out == NULL) {
        return -1;
    }
    sont_msbc_frame(&f);
    out[0] = 0x01;
    out[1] = sont_h2[m->seq & 3];
    m->seq++;
    if (sbc_encode(&m->enc, pcm, 1, NULL, 0, &f, out + 2, SBC_MSBC_SIZE) != 0) {
        return -1;
    }
    out[59] = 0x00;
    return 60;
}

/* frame: the 57 mSBC bytes (starting with 0xAD), or NULL for a lost frame (packet loss
 * concealment). pcm: 120 samples out. Returns 0, <0 if the frame is not valid mSBC
 * (pcm then holds concealment). */
SONT_API int sont_msbc_decode(void *h, const uint8_t *frame, int16_t *pcm)
{
    SONT_MSBC *m = (SONT_MSBC *)h;
    struct sbc_frame f;
    if (m == NULL || pcm == NULL) {
        return -1;
    }
    sont_msbc_frame(&f);
    if (frame != NULL && sbc_decode(&m->dec, frame, SBC_MSBC_SIZE, &f, pcm, 1, NULL, 0) == 0) {
        return 0;
    }
    sbc_decode(&m->dec, NULL, 0, &f, pcm, 1, NULL, 0);
    return frame == NULL ? 0 : -1;
}

/* ------------------------------------------------------------------ resampler */

/* Rational polyphase resampler (L/M), windowed-sinc low-pass, int16 in and out.
 * Used between Windows (48 kHz stereo) and the SCO link (8 or 16 kHz mono).
 * in_ch 2 is mixed to mono, out_ch 2 duplicates the mono result. */
typedef struct {
    unsigned L, M, taps, in_ch, out_ch;
    long t;           /* high-rate time of the next output, from the first new input */
    float *h;         /* L phases x taps */
    float *buf;       /* taps-1 history + current block */
    unsigned buf_cap;
} SONT_RS;

static unsigned sont_gcd(unsigned a, unsigned b)
{
    while (b) {
        unsigned t = a % b;
        a = b;
        b = t;
    }
    return a;
}

SONT_API void *sont_rs_create(unsigned in_rate, unsigned out_rate, unsigned in_ch, unsigned out_ch)
{
    SONT_RS *r;
    unsigned g, n, i, big;
    double fc, sum = 0.0;
    double *proto;
    if (in_rate == 0 || out_rate == 0 || in_ch < 1 || in_ch > 2 || out_ch < 1 || out_ch > 2) {
        return NULL;
    }
    r = (SONT_RS *)calloc(1, sizeof(SONT_RS));
    if (r == NULL) {
        return NULL;
    }
    g = sont_gcd(in_rate, out_rate);
    r->L = out_rate / g;
    r->M = in_rate / g;
    r->in_ch = in_ch;
    r->out_ch = out_ch;
    big = r->L > r->M ? r->L : r->M;
    r->taps = 24 * (big / r->L + 1);          /* taps per phase */
    n = r->taps * r->L;
    /* cutoff 0.45 x the lower of the two rates, as a fraction of the high rate */
    fc = 0.45 * (double)(in_rate < out_rate ? in_rate : out_rate) / ((double)in_rate * r->L);
    proto = (double *)malloc(sizeof(double) * n);
    r->h = (float *)malloc(sizeof(float) * n);
    if (proto == NULL || r->h == NULL) {
        free(proto);
        free(r->h);
        free(r);
        return NULL;
    }
    for (i = 0; i < n; i++) {
        double x = (double)i - (double)(n - 1) / 2.0;
        double s = x == 0.0 ? 2.0 * fc : sin(2.0 * M_PI * fc * x) / (M_PI * x);
        double w = 0.42 - 0.5 * cos(2.0 * M_PI * i / (n - 1)) + 0.08 * cos(4.0 * M_PI * i / (n - 1));
        proto[i] = s * w;
        sum += proto[i];
    }
    /* unity DC gain per phase: each output sees taps coefficients summing to ~sum/L */
    for (i = 0; i < n; i++) {
        unsigned p = i % r->L, j = i / r->L;
        r->h[p * r->taps + j] = (float)(proto[i] * r->L / sum);
    }
    free(proto);
    r->buf_cap = r->taps - 1;
    r->buf = (float *)calloc(r->buf_cap, sizeof(float));
    if (r->buf == NULL) {
        free(r->h);
        free(r);
        return NULL;
    }
    return r;
}

SONT_API void sont_rs_destroy(void *h)
{
    SONT_RS *r = (SONT_RS *)h;
    if (r) {
        free(r->h);
        free(r->buf);
        free(r);
    }
}

/* Upper bound of the output frames for in_frames input frames. */
SONT_API unsigned sont_rs_max_out(void *h, unsigned in_frames)
{
    SONT_RS *r = (SONT_RS *)h;
    return r ? (unsigned)(((unsigned long long)in_frames * r->L) / r->M + 2) : 0;
}

/* Returns the frames written to out (out_ch channels), <0 on error. */
SONT_API int sont_rs_process(void *h, const int16_t *in, unsigned in_frames,
                             int16_t *out, unsigned out_cap)
{
    SONT_RS *r = (SONT_RS *)h;
    unsigned hist, need, i, written = 0;
    float *x;
    if (r == NULL || (in == NULL && in_frames)) {
        return -1;
    }
    hist = r->taps - 1;
    need = hist + in_frames;
    if (need > r->buf_cap) {
        float *nb = (float *)realloc(r->buf, sizeof(float) * need);
        if (nb == NULL) {
            return -1;
        }
        r->buf = nb;
        r->buf_cap = need;
    }
    x = r->buf;
    for (i = 0; i < in_frames; i++) {
        x[hist + i] = r->in_ch == 2 ? ((float)in[2 * i] + (float)in[2 * i + 1]) * 0.5f : (float)in[i];
    }
    while (r->t >= 0 && (unsigned long)(r->t / r->L) < in_frames) {
        unsigned n = (unsigned)(r->t / r->L), p = (unsigned)(r->t % r->L), j;
        const float *c = r->h + p * r->taps;
        const float *s = x + hist + n;      /* s[-j] = input n - j */
        float acc = 0.0f;
        long v;
        if (written >= out_cap) {
            return -1;
        }
        for (j = 0; j < r->taps; j++) {
            acc += c[j] * s[-(long)j];
        }
        v = lrintf(acc);
        if (v > 32767) {
            v = 32767;
        } else if (v < -32768) {
            v = -32768;
        }
        if (r->out_ch == 2) {
            out[2 * written] = (int16_t)v;
            out[2 * written + 1] = (int16_t)v;
        } else {
            out[written] = (int16_t)v;
        }
        written++;
        r->t += r->M;
    }
    r->t -= (long)in_frames * r->L;
    memmove(x, x + in_frames, sizeof(float) * hist);
    return (int)written;
}

/* ------------------------------------------------------------------ voice (1.2.0) */

/* Cleaning of the headset microphone, 48 kHz mono, 480 samples (10 ms) per call:
 *   noise reduction  RNNoise; `strength` < 1 mixes some of the original back in (a natural
 *                    residue instead of a "underwater" sound). RNNoise output is one frame
 *                    late, so the original is delayed by one frame before mixing.
 *   AGC              the speech level (frames RNNoise calls voice) is brought towards
 *                    -20 dBFS: +3 dB/s up, 30 dB/s down, between -6 and +24 dB. Without AGC
 *                    the fixed gain is used.
 *   gate             200 ms without voice: down to -26 dB (in ~50 ms), open at once on voice.
 *   limiter          peaks above 29000 lower the gain at once, released over ~1 s.
 * flags: 1 = noise reduction, 2 = AGC, 4 = gate. With no flag only the fixed gain and the
 * limiter apply (no extra delay). */
#define SONT_VOICE_FRAME 480
#define SONT_VOICE_DENOISE 1
#define SONT_VOICE_AGC 2
#define SONT_VOICE_GATE 4

typedef struct {
    DenoiseState *rn;
    float dry[SONT_VOICE_FRAME];   /* previous input frame (aligned with RNNoise's output) */
    float gain;                    /* linear gain applied at the end of the last frame */
    float agc_db;
    float speech_db;
    float gate, gate_target;
    float limit;
    int quiet;
    float vad, in_peak, out_peak;
} SONT_VOICE;

SONT_API void *sont_voice_create(float start_gain_db)
{
    SONT_VOICE *v = (SONT_VOICE *)calloc(1, sizeof(SONT_VOICE));
    if (v == NULL) {
        return NULL;
    }
    v->rn = rnnoise_create(NULL);
    if (v->rn == NULL) {
        free(v);
        return NULL;
    }
    v->agc_db = start_gain_db;
    v->speech_db = -20.0f - start_gain_db;
    v->gain = powf(10.0f, start_gain_db / 20.0f);
    v->gate = v->gate_target = 1.0f;
    v->limit = 1.0f;
    return v;
}

SONT_API void sont_voice_destroy(void *h)
{
    SONT_VOICE *v = (SONT_VOICE *)h;
    if (v) {
        rnnoise_destroy(v->rn);
        free(v);
    }
}

/* Processes one frame in place; returns RNNoise's voice probability (0 without RNNoise). */
SONT_API float sont_voice_process(void *h, int16_t *pcm, unsigned flags, float strength,
                                  float fixed_gain_db)
{
    SONT_VOICE *v = (SONT_VOICE *)h;
    float x[SONT_VOICE_FRAME], d[SONT_VOICE_FRAME], y[SONT_VOICE_FRAME];
    float peak = 0.0f, sum = 0.0f, g0, g1, target_db, lim_peak;
    int i;
    if (v == NULL || pcm == NULL) {
        return 0.0f;
    }
    for (i = 0; i < SONT_VOICE_FRAME; i++) {
        x[i] = (float)pcm[i];
        if (fabsf(x[i]) > peak) {
            peak = fabsf(x[i]);
        }
    }
    v->in_peak = peak / 32768.0f;
    if (flags & (SONT_VOICE_DENOISE | SONT_VOICE_AGC | SONT_VOICE_GATE)) {
        v->vad = rnnoise_process_frame(v->rn, d, x);
        if (strength < 0.0f) {
            strength = 0.0f;
        } else if (strength > 1.0f) {
            strength = 1.0f;
        }
        for (i = 0; i < SONT_VOICE_FRAME; i++) {
            y[i] = (flags & SONT_VOICE_DENOISE) ? d[i] + (1.0f - strength) * (v->dry[i] - d[i]) : v->dry[i];
        }
        memcpy(v->dry, x, sizeof(x));
    } else {
        v->vad = 0.0f;
        memcpy(y, x, sizeof(x));
    }

    /* level of this frame, for the AGC */
    for (i = 0; i < SONT_VOICE_FRAME; i++) {
        sum += y[i] * y[i];
    }
    if (flags & SONT_VOICE_AGC) {
        float rms_db = 10.0f * log10f(sum / SONT_VOICE_FRAME / (32768.0f * 32768.0f) + 1e-12f);
        if (v->vad > 0.6f && rms_db > -65.0f) {
            v->speech_db += 0.05f * (rms_db - v->speech_db);
        }
        target_db = -20.0f - v->speech_db;
        if (target_db > 24.0f) {
            target_db = 24.0f;
        } else if (target_db < -6.0f) {
            target_db = -6.0f;
        }
        if (target_db > v->agc_db) {
            v->agc_db += fminf(0.03f, target_db - v->agc_db);
        } else {
            v->agc_db -= fminf(0.3f, v->agc_db - target_db);
        }
    } else {
        v->agc_db = fixed_gain_db;
    }

    /* gate */
    if (flags & SONT_VOICE_GATE) {
        if (v->vad > 0.5f) {
            v->quiet = 0;
            v->gate_target = 1.0f;
        } else if (++v->quiet > 20) {
            v->gate_target = 0.05f;
        }
    } else {
        v->gate_target = 1.0f;
    }
    if (v->gate_target > v->gate) {
        v->gate = v->gate_target;                       /* open at once */
    } else {
        v->gate += 0.2f * (v->gate_target - v->gate);   /* close over ~50 ms */
    }

    /* gain + limiter, ramped over the frame */
    g0 = v->gain;
    g1 = powf(10.0f, v->agc_db / 20.0f) * v->gate;
    peak = 0.0f;
    for (i = 0; i < SONT_VOICE_FRAME; i++) {
        if (fabsf(y[i]) > peak) {
            peak = fabsf(y[i]);
        }
    }
    lim_peak = peak * g1 * v->limit;
    if (lim_peak > 29000.0f) {
        v->limit *= 29000.0f / lim_peak;                /* at once */
    } else if (v->limit < 1.0f) {
        v->limit = fminf(1.0f, v->limit * 1.012f);      /* ~1 s back to 0 dB */
    }
    g1 *= v->limit;
    if (peak * g0 > 29000.0f) {                         /* a louder frame: no overshoot */
        g0 = 29000.0f / peak;
    }
    peak = 0.0f;
    for (i = 0; i < SONT_VOICE_FRAME; i++) {
        float g = g0 + (g1 - g0) * (float)i / SONT_VOICE_FRAME;
        float s = y[i] * g;
        long q;
        if (s > 32767.0f) {
            s = 32767.0f;
        } else if (s < -32768.0f) {
            s = -32768.0f;
        }
        q = lrintf(s);
        pcm[i] = (int16_t)q;
        if (fabsf(s) > peak) {
            peak = fabsf(s);
        }
    }
    v->gain = g1;
    v->out_peak = peak / 32768.0f;
    return v->vad;
}

/* 0 voice probability, 1 AGC gain dB, 2 gate (0..1), 3 input peak, 4 output peak (0..1),
 * 5 limiter (0..1) */
SONT_API float sont_voice_get(void *h, unsigned what)
{
    SONT_VOICE *v = (SONT_VOICE *)h;
    if (v == NULL) {
        return 0.0f;
    }
    switch (what) {
    case 0: return v->vad;
    case 1: return v->agc_db;
    case 2: return v->gate;
    case 3: return v->in_peak;
    case 4: return v->out_peak;
    case 5: return v->limit;
    default: return 0.0f;
    }
}

/* ------------------------------------------------------------------ equalizer (1.3.0) */

/* 10 bands, 31 Hz .. 16 kHz, octave apart: low shelf, 8 peaking, high shelf (RBJ cookbook),
 * float, stereo interleaved int16 in place. A preamp keeps boosts from clipping; whatever
 * still goes over is soft-limited instead of wrapping. */
#define SONT_EQ_BANDS 10
static const float SONT_EQ_FREQ[SONT_EQ_BANDS] = {31.f, 62.f, 125.f, 250.f, 500.f,
                                                   1000.f, 2000.f, 4000.f, 8000.f, 16000.f};
typedef struct {
    float b0, b1, b2, a1, a2;
} SontBiquad;
typedef struct {
    float rate;
    float gain_db[SONT_EQ_BANDS];
    float preamp;              /* linear */
    int active;                /* any band != 0 */
    SontBiquad bq[SONT_EQ_BANDS];
    float z[SONT_EQ_BANDS][2][2];   /* [band][channel][state] (transposed direct form II) */
} SontEq;

static void sont_eq_design(SontBiquad *f, int type, float rate, float freq, float gain_db)
{
    double A = pow(10.0, gain_db / 40.0);
    double w0 = 2.0 * M_PI * (freq < rate * 0.45 ? freq : rate * 0.45) / rate;
    double cw = cos(w0), sw = sin(w0);
    double b0, b1, b2, a0, a1, a2;
    if (type == 0 || type == 2) {          /* shelves, S = 1 */
        double alpha = sw / 2.0 * sqrt(2.0);
        double sA = 2.0 * sqrt(A) * alpha;
        if (type == 0) {
            b0 = A * ((A + 1) - (A - 1) * cw + sA);
            b1 = 2 * A * ((A - 1) - (A + 1) * cw);
            b2 = A * ((A + 1) - (A - 1) * cw - sA);
            a0 = (A + 1) + (A - 1) * cw + sA;
            a1 = -2 * ((A - 1) + (A + 1) * cw);
            a2 = (A + 1) + (A - 1) * cw - sA;
        } else {
            b0 = A * ((A + 1) + (A - 1) * cw + sA);
            b1 = -2 * A * ((A - 1) + (A + 1) * cw);
            b2 = A * ((A + 1) + (A - 1) * cw - sA);
            a0 = (A + 1) - (A - 1) * cw + sA;
            a1 = 2 * ((A - 1) - (A + 1) * cw);
            a2 = (A + 1) - (A - 1) * cw - sA;
        }
    } else {                               /* peaking, one octave (Q 1.41) */
        double alpha = sw / (2.0 * 1.41);
        b0 = 1 + alpha * A;
        b1 = -2 * cw;
        b2 = 1 - alpha * A;
        a0 = 1 + alpha / A;
        a1 = -2 * cw;
        a2 = 1 - alpha / A;
    }
    f->b0 = (float)(b0 / a0);
    f->b1 = (float)(b1 / a0);
    f->b2 = (float)(b2 / a0);
    f->a1 = (float)(a1 / a0);
    f->a2 = (float)(a2 / a0);
}

SONT_API void *sont_eq_create(unsigned rate)
{
    SontEq *e = (SontEq *)calloc(1, sizeof(SontEq));
    int i;
    if (!e) {
        return NULL;
    }
    e->rate = (float)rate;
    e->preamp = 1.0f;
    for (i = 0; i < SONT_EQ_BANDS; i++) {
        sont_eq_design(&e->bq[i], i == 0 ? 0 : (i == SONT_EQ_BANDS - 1 ? 2 : 1), e->rate,
                       SONT_EQ_FREQ[i], 0.0f);
    }
    return e;
}

SONT_API void sont_eq_destroy(void *h) { free(h); }

/* gains: SONT_EQ_BANDS values in dB (clamped to +-12); preamp_db: added to the automatic
 * preamp (minus the biggest boost). Filter states are kept: no click on a change. */
SONT_API void sont_eq_set(void *h, const float *gains, float preamp_db)
{
    SontEq *e = (SontEq *)h;
    float top = 0.0f;
    int i;
    e->active = 0;
    for (i = 0; i < SONT_EQ_BANDS; i++) {
        float g = gains[i];
        if (g > 12.0f) g = 12.0f;
        if (g < -12.0f) g = -12.0f;
        e->gain_db[i] = g;
        if (g != 0.0f) e->active = 1;
        if (g > top) top = g;
        sont_eq_design(&e->bq[i], i == 0 ? 0 : (i == SONT_EQ_BANDS - 1 ? 2 : 1), e->rate,
                       SONT_EQ_FREQ[i], g);
    }
    e->preamp = (float)pow(10.0, (preamp_db - top) / 20.0);
    if (preamp_db != 0.0f) e->active = 1;
}

static inline int16_t sont_eq_out(float x)
{
    /* soft knee above 0.9 FS: tanh-like, never wraps */
    float a = fabsf(x);
    if (a > 29491.0f) {
        float over = (a - 29491.0f) / 3276.0f;
        a = 29491.0f + 3276.0f * over / (1.0f + over);
        x = x < 0 ? -a : a;
    }
    return (int16_t)lrintf(x);
}

SONT_API void sont_eq_process(void *h, int16_t *pcm, unsigned frames)
{
    SontEq *e = (SontEq *)h;
    unsigned n;
    int c, i;
    if (!e || !e->active) {
        return;
    }
    for (n = 0; n < frames; n++) {
        for (c = 0; c < 2; c++) {
            float x = (float)pcm[2 * n + c] * e->preamp;
            for (i = 0; i < SONT_EQ_BANDS; i++) {
                SontBiquad *f = &e->bq[i];
                float *z = e->z[i][c];
                float y;
                if (e->gain_db[i] == 0.0f) continue;
                y = f->b0 * x + z[0];
                z[0] = f->b1 * x - f->a1 * y + z[1];
                z[1] = f->b2 * x - f->a2 * y;
                x = y;
            }
            pcm[2 * n + c] = sont_eq_out(x);
        }
    }
}

/* ------------------------------------------------------------------ AAC-ELD decoder (1.4.0) */

/* Raw access units (no transport) described by an AudioSpecificConfig. Mono or stereo out,
 * int16 interleaved. */
SONT_API void *sont_eld_create(const uint8_t *asc, unsigned asc_len)
{
    UCHAR *conf[1];
    UINT len[1];
    HANDLE_AACDECODER d = aacDecoder_Open(TT_MP4_RAW, 1);
    if (d == NULL) {
        return NULL;
    }
    conf[0] = (UCHAR *)asc;
    len[0] = asc_len;
    if (aacDecoder_ConfigRaw(d, conf, len) != AAC_DEC_OK) {
        aacDecoder_Close(d);
        return NULL;
    }
    /* the voice cleaning has its own limiter; FDK's would only add delay */
    aacDecoder_SetParam(d, AAC_PCM_LIMITER_ENABLE, 0);
    return d;
}

SONT_API void sont_eld_destroy(void *h)
{
    if (h) {
        aacDecoder_Close((HANDLE_AACDECODER)h);
    }
}

/* One access unit (au NULL or len 0: a lost frame, concealed). Returns the frames written
 * to pcm, 0 when the decoder has nothing yet, <0 on error. */
SONT_API int sont_eld_decode(void *h, const uint8_t *au, unsigned len, int16_t *pcm,
                             unsigned cap_samples)
{
    HANDLE_AACDECODER d = (HANDLE_AACDECODER)h;
    CStreamInfo *info;
    UINT flags = 0;
    if (au != NULL && len > 0) {
        UCHAR *in[1];
        UINT size[1], valid = len;
        in[0] = (UCHAR *)au;
        size[0] = len;
        if (aacDecoder_Fill(d, in, size, &valid) != AAC_DEC_OK) {
            return -1;
        }
    } else {
        flags = AACDEC_CONCEAL;
    }
    if (aacDecoder_DecodeFrame(d, (INT_PCM *)pcm, (INT)cap_samples, flags) != AAC_DEC_OK) {
        return -2;
    }
    info = aacDecoder_GetStreamInfo(d);
    return info ? info->frameSize : -3;
}

/* ------------------------------------------------------------------ spatial audio (1.4.0) */

/* Rebuilt in 1.4.3 for the sound: with two plain speakers a voice in the middle reaches
 * each ear twice, a quarter of a millisecond apart, and loses 10 dB around 1.4 kHz. Now
 * what the channels share (M) is one source straight ahead, with the tone corrected to be
 * exactly the original, and only the difference (S) comes from the two speakers, each heard
 * mostly by the ear on its side and at the same time as M: with delays of their own the two
 * parts cancel here and there (an instrument on the left came out louder on the right).
 *
 * Two virtual loudspeakers in a small room, heard through a spherical head (Woodworth
 * delay between the ears, Brown-Duda head shadow) and turned against the head when its yaw
 * is known. A model, not a measured HRTF: nothing to license, a few parameters. In place,
 * int16 stereo.
 *
 * azimuth: 0 = ahead, positive = right. yaw: of the head, positive = turned left. */
#define SP_LINE 4096                  /* 85 ms at 48 kHz, power of two */
#define SP_TAPS 16
#define SP_PHASES 128
#define SP_SOURCES 8
#define SP_HEAD_M 0.0875
#define SP_SOUND 343.0

typedef struct {
    float delay, gain, alpha;          /* smoothed */
    float t_delay, t_gain, t_alpha;    /* targets */
    float x1, y1;                      /* shadow filter */
} SontSpPath;

typedef struct {
    float rate, yaw, room, smooth;
    float b_k, b_b, b_a1;              /* shadow filter constants */
    unsigned pos;
    float line[4][SP_LINE];          /* left, right, middle, side */
    float sinc[SP_PHASES + 1][SP_TAPS];
    SontSpPath path[SP_SOURCES][2];
    float sh_b0, sh_b1, sh_a1, sh_x[2], sh_y[2];   /* tone correction (first-order shelf) */
} SontSp;

/* line, azimuth, extra delay (ms), gain (room sources are scaled by `room`) */
#define SP_DIRECT 3
static const struct { int ch; float az, ms, gain; } SP_SRC[SP_SOURCES] = {
    {2, 0.f, 0.f, 1.f}, {3, -40.f, 0.f, 0.95f}, {3, 40.f, 0.f, -0.95f},
    {0, -72.f, 11.3f, 0.20f}, {1, 72.f, 12.7f, 0.20f},
    {0, 64.f, 17.9f, 0.15f}, {1, -64.f, 19.7f, 0.15f},
    {2, 180.f, 26.3f, 0.10f}};

static double sont_sp_alpha(double inc)
{
    return 1.05 + 0.95 * cos(inc * 180.0 / 150.0);
}

static void sont_sp_targets(SontSp *s)
{
    int i, e;
    for (i = 0; i < SP_SOURCES; i++) {
        double az = SP_SRC[i].az * M_PI / 180.0 + s->yaw;
        double rear;
        double front = sont_sp_alpha(M_PI / 2);
        az = atan2(sin(az), cos(az));
        rear = fabs(az) > M_PI / 2 ? (fabs(az) - M_PI / 2) / (M_PI / 2) : 0.0;
        for (e = 0; e < 2; e++) {
            SontSpPath *p = &s->path[i][e];
            /* angle between the source and the axis of this ear (0 = straight at it) */
            double side = e == 0 ? -1.0 : 1.0;
            double inc = acos(fmax(-1.0, fmin(1.0, side * sin(az))));
            /* the side signal travels with the middle one (same delay, whatever the yaw) */
            double way = SP_SRC[i].ch == 3 ? acos(fmax(-1.0, fmin(1.0, side * sin(s->yaw)))) : inc;
            double d = way < M_PI / 2 ? -cos(way) : way - M_PI / 2;       /* Woodworth, in head radii */
            /* a gentler shadow than the sphere's: the direction stays, the tone changes less */
            double alpha = front * pow(sont_sp_alpha(inc) / front, 0.8);
            /* pinna: sounds from behind lose some treble (the front/back cue) */
            alpha *= 1.0 - 0.45 * rear;
            p->t_delay = (float)((SP_TAPS / 2) + SP_SRC[i].ms * 0.001 * s->rate
                                 + (1.0 + d) * SP_HEAD_M / SP_SOUND * s->rate);
            p->t_alpha = (float)alpha;
            p->t_gain = SP_SRC[i].gain * (i < SP_DIRECT ? 1.0f : s->room);
            if (SP_SRC[i].ch == 3) {              /* 1 for the ear on its side, a third for the other */
                p->t_gain *= (float)fmax(0.2, fmin(1.0, 0.675 + 0.5 * cos(inc)));
            }
        }
    }
}

SONT_API void *sont_sp_create(unsigned rate)
{
    SontSp *s = (SontSp *)calloc(1, sizeof(SontSp));
    double beta, K;
    int i, j, e;
    if (!s) {
        return NULL;
    }
    s->rate = (float)rate;
    s->room = 0.6f;
    s->smooth = (float)(1.0 - exp(-1.0 / (0.015 * rate)));      /* 15 ms */
    beta = 2.0 * SP_SOUND / SP_HEAD_M;
    K = 2.0 * rate;
    s->b_k = (float)(K / (K + beta));
    s->b_b = (float)(beta / (K + beta));
    s->b_a1 = (float)((beta - K) / (K + beta));
    for (i = 0; i <= SP_PHASES; i++) {
        double frac = (double)i / SP_PHASES, sum = 0.0;
        for (j = 0; j < SP_TAPS; j++) {
            double x = j - (SP_TAPS / 2 - 1) - frac;
            double w = 0.5 + 0.5 * cos(M_PI * x / (SP_TAPS / 2));
            double v = fabs(x) >= SP_TAPS / 2 ? 0.0
                       : (fabs(x) < 1e-9 ? 1.0 : sin(M_PI * x) / (M_PI * x)) * w;
            s->sinc[i][j] = (float)v;
            sum += v;
        }
        for (j = 0; j < SP_TAPS; j++) {
            s->sinc[i][j] = (float)(s->sinc[i][j] / sum);
        }
    }
    /* the exact inverse of the head shadow straight ahead: the middle keeps its tone */
    {
        double a = sont_sp_alpha(M_PI / 2), n = a * K + beta;
        s->sh_b0 = (float)((K + beta) / n);
        s->sh_b1 = (float)((beta - K) / n);
        s->sh_a1 = (float)((beta - a * K) / n);
    }
    sont_sp_targets(s);
    for (i = 0; i < SP_SOURCES; i++) {
        for (e = 0; e < 2; e++) {
            SontSpPath *p = &s->path[i][e];
            p->delay = p->t_delay;
            p->alpha = p->t_alpha;
            p->gain = p->t_gain;
        }
    }
    return s;
}

SONT_API void sont_sp_destroy(void *h) { free(h); }

/* yaw of the head in radians (0 = facing the speakers, positive = turned left), room 0..1 */
SONT_API void sont_sp_set(void *h, float yaw, float room)
{
    SontSp *s = (SontSp *)h;
    if (!(yaw > -100.0f && yaw < 100.0f)) {      /* NaN too */
        yaw = 0.0f;
    }
    s->yaw = yaw;
    s->room = room < 0.0f ? 0.0f : (room > 1.0f ? 1.0f : room);
    sont_sp_targets(s);
}

SONT_API void sont_sp_process(void *h, int16_t *pcm, unsigned frames)
{
    SontSp *s = (SontSp *)h;
    unsigned n;
    int i, e, j;
    for (n = 0; n < frames; n++) {
        float ear[2] = {0.0f, 0.0f};
        float l = pcm[2 * n], r = pcm[2 * n + 1];
        s->line[0][s->pos] = l;
        s->line[1][s->pos] = r;
        s->line[2][s->pos] = 0.5f * (l + r);
        s->line[3][s->pos] = 0.5f * (l - r);
        for (i = 0; i < SP_SOURCES; i++) {
            const float *line = s->line[SP_SRC[i].ch];
            for (e = 0; e < 2; e++) {
                SontSpPath *p = &s->path[i][e];
                float ph, mix, x = 0.0f, y;
                int whole, k;
                const float *c0, *c1;
                unsigned at;
                p->delay += (p->t_delay - p->delay) * s->smooth;
                p->alpha += (p->t_alpha - p->alpha) * s->smooth;
                p->gain += (p->t_gain - p->gain) * s->smooth;
                whole = (int)p->delay;
                ph = (p->delay - whole) * SP_PHASES;
                k = (int)ph;
                mix = ph - k;
                c0 = s->sinc[k];
                c1 = s->sinc[k + 1];
                at = s->pos - (unsigned)whole + (SP_TAPS / 2 - 1);
                for (j = 0; j < SP_TAPS; j++) {
                    x += line[(at - (unsigned)j) & (SP_LINE - 1)] * (c0[j] + (c1[j] - c0[j]) * mix);
                }
                y = (p->alpha * s->b_k + s->b_b) * x + (s->b_b - p->alpha * s->b_k) * p->x1
                    - s->b_a1 * p->y1;
                p->x1 = x;
                p->y1 = y;
                ear[e] += y * p->gain;
            }
        }
        for (e = 0; e < 2; e++) {
            float x = ear[e] * 0.89f;     /* -1 dB: headroom */
            float y = s->sh_b0 * x + s->sh_b1 * s->sh_x[e] - s->sh_a1 * s->sh_y[e];
            s->sh_x[e] = x;
            s->sh_y[e] = y;
            pcm[2 * n + e] = sont_eq_out(y);
        }
        s->pos = (s->pos + 1) & (SP_LINE - 1);
    }
}
