#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>

#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/avutil.h>
#include <libavutil/tx.h>
#include <libswresample/swresample.h>
#include <libswscale/swscale.h>

static bool print_library(const char *name, const char *ident,
                          unsigned (*version)(void), const char *configuration,
                          const char *license)
{
    Dl_info loaded;
    bool found = dladdr((const void *)version, &loaded) != 0 && loaded.dli_fname;
    unsigned number = version();
    printf("%s %u.%u.%u (%s, %s)\n%s path: %s\n%s configuration: %s\n", name,
           AV_VERSION_MAJOR(number), AV_VERSION_MINOR(number),
           AV_VERSION_MICRO(number), ident, license, name,
           found ? loaded.dli_fname : "unknown", name, configuration);
    return found;
}

int main(void)
{
    static const char *const formats[] = {
        "flac", "ogg", "mp3", "wav", "matroska", "mp4", "idcin",
    };
    static const enum AVCodecID codecs[] = {
        AV_CODEC_ID_FLAC, AV_CODEC_ID_OPUS, AV_CODEC_ID_VORBIS, AV_CODEC_ID_MP3,
        AV_CODEC_ID_THEORA, AV_CODEC_ID_H264, AV_CODEC_ID_IDCIN,
        AV_CODEC_ID_PCM_U8, AV_CODEC_ID_PCM_S16LE,
    };
    bool ok = true;

    ok &= print_library("libavcodec", LIBAVCODEC_IDENT, avcodec_version,
                        avcodec_configuration(), avcodec_license());
    ok &= print_library("libavformat", LIBAVFORMAT_IDENT, avformat_version,
                        avformat_configuration(), avformat_license());
    ok &= print_library("libavutil", LIBAVUTIL_IDENT, avutil_version,
                        avutil_configuration(), avutil_license());
    ok &= print_library("libswresample", LIBSWRESAMPLE_IDENT, swresample_version,
                        swresample_configuration(), swresample_license());
    ok &= print_library("libswscale", LIBSWSCALE_IDENT, swscale_version,
                        swscale_configuration(), swscale_license());

    for (size_t i = 0; i < sizeof(formats) / sizeof(formats[0]); ++i) {
        bool found = av_find_input_format(formats[i]) != NULL;
        printf("format %s: %s\n", formats[i], found ? "found" : "missing");
        ok &= found;
    }

    for (size_t i = 0; i < sizeof(codecs) / sizeof(codecs[0]); ++i) {
        bool found = avcodec_find_decoder(codecs[i]) != NULL;
        printf("decoder %s: %s\n", avcodec_get_name(codecs[i]), found ? "found" : "missing");
        ok &= found;
    }

    AVTXContext *context = NULL;
    av_tx_fn transform = NULL;
    float scale = 1.0f;
    bool found = av_tx_init(&context, &transform, AV_TX_FLOAT_RDFT, 0, 2048,
                            &scale, AV_TX_UNALIGNED) >= 0;
    printf("AV_TX_FLOAT_RDFT: %s\n", found ? "found" : "missing");
    av_tx_uninit(&context);
    return ok && found ? 0 : 1;
}
