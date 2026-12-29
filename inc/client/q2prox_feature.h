#ifndef Q2PROX_FEATURE_H
#define Q2PROX_FEATURE_H

#include <stdbool.h>

typedef enum {
    QFEAT_VOICE, QFEAT_OTX_LOCAL, QFEAT_MUSIC_PLAYBACK,
    QFEAT_NG_HOST_TRAFFIC, QFEAT_NG_APP_SCAN, QFEAT_AVFX_CPU_AFFINITY,
    QFEAT_NATIVE_FONTS, QFEAT_HDR_OUTPUT, QFEAT_WINDOWS_ONLY,
    QFEAT_COUNT
} q2prox_feature_t;

typedef enum { QNAME_COMMAND, QNAME_CVAR, QNAME_MENU } q2prox_name_kind_t;

const char *Q2PROX_FeatureName(q2prox_feature_t f);
bool Q2PROX_FeatureAvailable(q2prox_feature_t f);
/* Recognizes a registered name independently of availability. Outputs are optional. */
bool Q2PROX_NameInfo(const char *name, q2prox_feature_t *f, q2prox_name_kind_t *kind);
bool Q2PROX_NameHidden(const char *name);
bool Q2PROX_ValueHidden(const char *cvar, const char *value);

#ifdef Q2PROX_FEATURE_TEST
#include <stddef.h>

#ifndef USE_VOICECHAT
#define USE_VOICECHAT 0
#endif
#ifndef USE_OTX_LOCAL
#define USE_OTX_LOCAL 0
#endif
#ifndef USE_AVCODEC
#define USE_AVCODEC 0
#endif
const char *Q2PROX_TestNameAt(size_t i, q2prox_feature_t *feature, q2prox_name_kind_t *kind);
const char *Q2PROX_TestValueAt(size_t i, const char **value, q2prox_feature_t *feature);
#endif

#endif /* Q2PROX_FEATURE_H */
