#ifndef HD_FLARES_H
#define HD_FLARES_H

#include "vid.h"

typedef struct HD_FLARES HD_FLARES;

enum
{
    HD_FLARES_GPU,
    HD_FLARES_PASSTHROUGH
};

typedef struct HD_FLARES_CONFIG
{
    uint32 mode;
    uint32 width, height, format;
    VID_SHADER *shader;
    uint32 history_aux;
} HD_FLARES_CONFIG;

typedef struct HD_FLARES_FRAME
{
    uint64 stamp;
    sint32 hold;
    VID_TEXTURE *texture;
    VID_TEXTURE *aux[VID_AUX_TEXTURES];
    float params[8];
    const float *uniforms;
    uint32 uniform_vectors;
} HD_FLARES_FRAME;

typedef struct HD_FLARES_RESULT
{
    uint32 mode;
    VID_TEXTURE *current, *previous;
    sint32 ready, previous_ready, updated;
    float constant_visibility;
} HD_FLARES_RESULT;

#ifdef __cplusplus
extern "C"
{
#endif

    // compile the caller's predicate with this vertex source before gameplay
    const char *hd_flares_vertex_shader(void);
    HD_FLARES *hd_flares_create(const HD_FLARES_CONFIG *config);
    void hd_flares_free(HD_FLARES *flares);
    void hd_flares_reset(HD_FLARES *flares);
    // read committed history only; textures are borrowed until the next mutation
    sint32 hd_flares_read(const HD_FLARES *flares, HD_FLARES_RESULT *result);
    // outside a VID frame; one pending resolve, with no presentation or readback
    sint32 hd_flares_resolve(HD_FLARES *flares, const HD_FLARES_FRAME *frame, HD_FLARES_RESULT *result);
    // after the consuming frame ends or is cancelled; rejected history is retained
    void hd_flares_finish(HD_FLARES *flares, sint32 accepted);

#ifdef __cplusplus
}
#endif

#endif
