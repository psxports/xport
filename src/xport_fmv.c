#include <stdlib.h>
#include <string.h>

#include "psx_gpu.h"
#include "psx_press.h"
#include "psx_mdec.h"
#include "psx_spu.h"
#include "psx_stream.h"

#if defined(AP_WEB)
extern sint32 xport_web_fmv_open(const char *path);
extern sint32 xport_web_fmv_next(uint8 *rgb, uint32 capacity, XportFmvFrame *frame);
extern void xport_web_fmv_pause(sint32 paused);
extern void xport_web_fmv_close(void);
#endif

static XportFmvBackend source_backend;
static XportFmvDecode source_decode;
static void *source_context;
static sint32 source_active;
static sint32 source_audio_active;
static sint32 player_active;
static char native_source_logical[260];
static char native_source_prepared[260];
static uint8 *source_upload_rgb;
static uint32 source_upload_capacity;

#if !defined(AP_WEB)
static sint32 fmv_native_open(const char *path);
static sint32 fmv_native_next(uint8 *rgb, uint32 capacity, XportFmvFrame *frame);
static void fmv_native_pause(sint32 paused);
static void fmv_native_close(void);
#endif

static sint32 fmv_uses_source(void)
{
#if defined(AP_WEB)
    return 1;
#else
    return source_backend.open != NULL;
#endif
}

sint32 xport_fmv_set_native_source(const char *logical_path, const char *prepared_path)
{
    size_t logical_length, prepared_length;
    if (source_active || player_active)
        return 0;
    if (!logical_path && !prepared_path)
    {
        native_source_logical[0] = 0;
        native_source_prepared[0] = 0;
        return 1;
    }
    if (!logical_path || !prepared_path)
        return 0;
    logical_length = strlen(logical_path);
    prepared_length = strlen(prepared_path);
    if (!logical_length || !prepared_length || logical_length >= sizeof(native_source_logical) || prepared_length >= sizeof(native_source_prepared))
        return 0;
    memcpy(native_source_logical, logical_path, logical_length + 1);
    memcpy(native_source_prepared, prepared_path, prepared_length + 1);
    return 1;
}

#if !defined(AP_WEB)
static const char *fmv_native_source_path(const char *logical_path)
{
    if (native_source_logical[0] && !strcmp(native_source_logical, logical_path))
        return native_source_prepared;
    return logical_path;
}
#endif

sint32 xport_fmv_set_backend(const XportFmvBackend *backend, void *context)
{
    if (source_active || player_active || (backend && (!backend->open || !backend->next || !backend->pause || !backend->close)))
        return 0;
    if (backend)
        source_backend = *backend;
    else
        memset(&source_backend, 0, sizeof(source_backend));
    source_context = context;
    return 1;
}

sint32 xport_fmv_open_decoded(const char *path, XportFmvDecode decode)
{
    sint32 result;
    if (!path || source_active)
        return -1;
    if (source_backend.open)
    {
        result = source_backend.open(source_context, path);
        if (result > 0 && source_backend.audio && (!source_backend.has_audio || source_backend.has_audio(source_context)))
        {
            spu_set_cd_pcm_source(source_backend.audio, source_context);
            source_audio_active = 1;
        }
    }
    else
    {
#if defined(AP_WEB)
        result = xport_web_fmv_open(path);
#else
        result = fmv_native_open(fmv_native_source_path(path));
#endif
    }
    source_active = result > 0;
    source_decode = source_active && !source_backend.open ? decode : NULL;
    return result;
}

sint32 xport_fmv_open(const char *path)
{
    return xport_fmv_open_decoded(path, NULL);
}

sint32 xport_fmv_next(uint8 *rgb, uint32 capacity, XportFmvFrame *frame)
{
    if (!source_active || !rgb || !frame)
        return -1;
    if (source_backend.next)
        return source_backend.next(source_context, rgb, capacity, frame);
#if defined(AP_WEB)
    return xport_web_fmv_next(rgb, capacity, frame);
#else
    return fmv_native_next(rgb, capacity, frame);
#endif
}

void xport_fmv_pause(sint32 paused)
{
    if (!source_active)
        return;
    if (source_backend.pause)
        source_backend.pause(source_context, paused);
#if defined(AP_WEB)
    else
        xport_web_fmv_pause(paused);
#else
    else
        fmv_native_pause(paused);
#endif
}

void xport_fmv_close(void)
{
    if (!source_active)
        return;
    if (source_backend.close)
    {
        if (source_audio_active)
            spu_set_cd_pcm_source(NULL, NULL);
        source_backend.close(source_context);
    }
#if defined(AP_WEB)
    else
        xport_web_fmv_close();
#else
    else
        fmv_native_close();
#endif
    source_active = 0;
    source_audio_active = 0;
    source_decode = NULL;
    free(source_upload_rgb);
    source_upload_rgb = NULL;
    source_upload_capacity = 0;
}

enum
{
    FMV_RING_SECTORS = 64,
    FMV_MAX_WIDTH = 640,
    FMV_MAX_HEIGHT = 256,
    FMV_VLC_WORDS = FMV_MAX_WIDTH * FMV_MAX_HEIGHT
};

typedef struct FmvBuffers
{
    uint8 rgb[FMV_MAX_WIDTH * FMV_MAX_HEIGHT * 3];
#if !defined(AP_WEB)
    uint32 ring[FMV_RING_SECTORS * 2048 / 4];
    uint32 vlc[FMV_VLC_WORDS];
#endif
    uint32 slice[24 * FMV_MAX_HEIGHT / 2];
} FmvBuffers;

#if !defined(AP_WEB)
typedef struct
{
    FmvBuffers *buffers;
    CdlCB sync, read, ready;
    DecDCTCallback input, output;
    XportCleanup cleanup;
    uint64 last_frame;
    uint32 vlc_limit;
    sint32 paused, ended, failed;
} FMV_NATIVE_SOURCE;

static FMV_NATIVE_SOURCE native_source;
#endif

static struct
{
    FmvBuffers *buffers;
    DISPENV display;
    SpuCommonAttr sound;
    PsxVsyncCallbacks vsync;
    CdlCB sync, read, ready;
    DecDCTCallback input, output;
    XportCleanup cleanup;
    sint32 active, display_valid, displayed, raster, decoded;
} fmv;

static sint32 fmv_audio_ready;

void xport_fmv_discard_audio(void)
{
    fmv_audio_ready = 0;
    spu_discard_xa_pcm();
}

sint32 xport_fmv_take_audio(XportFmvAudioRemainder *audio)
{
    if (!audio || fmv.active || !fmv_audio_ready)
        return 0;
    fmv_audio_ready = 0;
    return spu_take_xa_pcm(audio);
}

sint32 xport_fmv_ready(void)
{
    return fmv.active && fmv.decoded;
}

static void fmv_close(void)
{
    if (!fmv.active)
        return;
    if (fmv_uses_source())
        xport_fmv_close();
#if !defined(AP_WEB)
    else
    {
        CdControlB(CdlStop, NULL, NULL);
        StUnSetRing();
        StSetRing(NULL, 0);
        cd_unmount_image();
        DecDCTReset(1);
    }
#endif
    DecDCTinCallback(fmv.input);
    DecDCToutCallback(fmv.output);
    CdReadyCallback(fmv.ready);
    CdReadCallback(fmv.read);
    CdSyncCallback(fmv.sync);
    SpuSetCommonAttr(&fmv.sound);
    if (fmv.display_valid)
        PutDispEnv(&fmv.display);
    SetDispMask(fmv.displayed);
    (void)psx_bios_vsync_exchange(fmv.vsync);
    gpu_set_raster(fmv.raster);
    free(fmv.buffers);
    fmv.buffers = NULL;
    fmv.active = 0;
    player_active = 0;
}

static void fmv_shutdown(void)
{
    XportCleanup cleanup = fmv.cleanup;
    xport_fmv_discard_audio();
    fmv_close();
    if (cleanup != NULL)
        cleanup();
}

static sint32 fmv_rectangle(uint32 width, uint32 height, sint32 page, const XportFmvPresentation *presentation, uint32 page_stride, PSX_RECT *rect)
{
    uint32 canvas_width = presentation && presentation->width ? presentation->width : width;
    uint32 canvas_height = presentation && presentation->height ? presentation->height : height;
    uint32 page_height = (canvas_height + 15) & ~15;
    uint32 decoded_height = (height + 15) & ~15;
    sint32 x = presentation ? presentation->video_x : 0;
    sint32 y = presentation ? presentation->video_y : 0;
    uint32 available;
    uint32 rows;
    if (!width || width > FMV_MAX_WIDTH || (width & 15) || !height || height > FMV_MAX_HEIGHT || !canvas_width || canvas_width > FMV_MAX_WIDTH || (canvas_width & 15) || !canvas_height || canvas_height > FMV_MAX_HEIGHT || x < 0 || y < 0 || (uint32)x > canvas_width || width > canvas_width - (uint32)x || (uint32)y >= page_height || (presentation && presentation->height && (uint32)y >= canvas_height))
        return 0;
    available = presentation && presentation->height ? canvas_height - (uint32)y : page_height - (uint32)y;
    if (decoded_height > available || (presentation && presentation->bottom_rows > FMV_MAX_HEIGHT))
        return 0;
    rows = decoded_height + (presentation ? presentation->bottom_rows : 0);
    if (rows > available)
        rows = available;
    if (page_stride && (page_stride < page_height || page_stride > FMV_MAX_HEIGHT || (page_stride & 15)))
        return 0;
    rect->x = (sint16)(x * 3 / 2);
    rect->y = (sint16)(page * (page_stride ? page_stride : page_height) + y);
    rect->w = 24;
    rect->h = (sint16)rows;
    return 1;
}

static void fmv_clear_pages(uint32 width, uint32 height, uint32 page_stride)
{
    PSX_RECT clear = {0, 0, width * 3 / 2, (height + 15) & ~15};
    if (page_stride)
    {
        ClearImage(&clear, 0, 0, 0);
        clear.y = (sint16)page_stride;
    }
    else
        clear.h *= 2;
    ClearImage(&clear, 0, 0, 0);
}

#if !defined(AP_WEB)
static sint32 xport_fmv_decode(uint32 *src, uint32 *vlc, uint32 *slice, const StHEADER *header, sint32 page, const XportFmvPresentation *presentation, uint32 page_stride, uint8 *rgb, XportFmvDecode decode)
{
    PSX_RECT rect;
    sint32 height;
    uint32 x, y;
    if (!fmv_rectangle(header->width, header->height, page, presentation, page_stride, &rect) || (src[0] & 0xFFFF) + 1 > FMV_VLC_WORDS)
        return 0;
    if ((decode ? decode(src, header->frameSize, vlc, FMV_VLC_WORDS) : mdec_vlc_decode_span(src, header->frameSize, vlc, FMV_VLC_WORDS, NULL)) != 0)
        return 0;
    height = (header->height + 15) & ~15;
    DecDCTin(vlc, 3);
    for (x = 0; x < header->width; x += 16)
    {
        DecDCTout(slice, 12 * height);
        if (DecDCToutSync(1) != 0)
            return 0;
        if (rect.h > height)
            memset(slice + 12 * height, 0, (rect.h - height) * 48);
        if (presentation && presentation->strip && presentation->strip(presentation->context, (uint32)rect.x, (uint8 *)slice, (uint32)rect.h) <= 0)
            return 0;
        if (rgb)
        {
            for (y = 0; y < header->height; ++y)
                memcpy(rgb + (y * header->width + x) * 3, (uint8 *)slice + y * 48, 48);
        }
        else
            LoadImagePSX(&rect, slice);
        rect.x += rect.w;
    }
    return 1;
}

static void fmv_native_shutdown(void)
{
    XportCleanup cleanup = native_source.cleanup;
    fmv_native_close();
    source_active = 0;
    if (cleanup)
        cleanup();
}

static void fmv_native_close(void)
{
    sint32 vlc_size;
    if (!native_source.buffers)
        return;
    CdControlB(CdlStop, NULL, NULL);
    StUnSetRing();
    StSetRing(NULL, 0);
    cd_unmount_image();
    DecDCTReset(1);
    /* The setter accepts half the internal word limit returned by its previous call */
    vlc_size = native_source.vlc_limit >> 1;
    if (native_source.vlc_limit == 0xFFFFFFFF)
        vlc_size = 0;
    DecDCTvlcSize(vlc_size);
    DecDCTinCallback(native_source.input);
    DecDCToutCallback(native_source.output);
    CdReadyCallback(native_source.ready);
    CdReadCallback(native_source.read);
    CdSyncCallback(native_source.sync);
    if (xport_get_cleanup() == fmv_native_shutdown)
        xport_set_cleanup(native_source.cleanup);
    free(native_source.buffers);
    memset(&native_source, 0, sizeof(native_source));
}

static sint32 fmv_native_open(const char *path)
{
    FmvBuffers *buffers;
    CdlLOC location;
    if (player_active || native_source.buffers)
        return -1;
    buffers = malloc(sizeof(*buffers));
    if (!buffers)
        return -1;
    if (!cd_mount_stream_file(path))
    {
        free(buffers);
        return -1;
    }
    memset(&native_source, 0, sizeof(native_source));
    native_source.buffers = buffers;
    native_source.sync = CdSyncCallback(NULL);
    native_source.read = CdReadCallback(NULL);
    native_source.ready = CdReadyCallback(NULL);
    native_source.input = DecDCTinCallback(NULL);
    native_source.output = DecDCToutCallback(NULL);
    native_source.cleanup = xport_get_cleanup();
    xport_set_cleanup(fmv_native_shutdown);
    xport_fmv_discard_audio();
    DecDCTReset(0);
    native_source.vlc_limit = DecDCTvlcSize(0);
    StSetRing(buffers->ring, FMV_RING_SECTORS);
    StSetChannel(0);
    StSetStream(1, 0, 0xFFFFFFFF, NULL, NULL);
    stream_set_read_mode(0xC0);
    native_source.last_frame = xport_timer_get();
    CdIntToPos(0, &location);
    if (!CdControlB(CdlSeekL, (uint8 *)&location, NULL) || !CdRead2(0xC0))
    {
        fmv_native_close();
        return -1;
    }
    return 1;
}

static void fmv_native_pause(sint32 paused)
{
    if (!native_source.buffers || native_source.paused == (paused != 0))
        return;
    native_source.paused = paused != 0;
    cd_set_reading_native(!native_source.paused);
    if (!native_source.paused)
        native_source.last_frame = xport_timer_get();
}

static sint32 fmv_native_next(uint8 *rgb, uint32 capacity, XportFmvFrame *frame)
{
    uint32 *src = NULL, *record = NULL;
    StHEADER header;
    uint32 encoded_capacity;
    sint32 progress;
    uint16 status;
    if (!native_source.buffers || native_source.failed)
        return -1;
    if (native_source.paused)
        return 0;
    if (native_source.ended)
        return 2;
    for (;;)
    {
        status = StNextStatus(&src, &record);
        if (status == StCOMPLETE)
            break;
        progress = stream_pump();
        if (progress == 0)
        {
            if (xport_timer_get() - native_source.last_frame <= 5000000)
                return 0;
            native_source.failed = 1;
            return -1;
        }
        if (progress < 0)
        {
            if (progress == -3 && status != StBUSY && status != StLOCK)
            {
                native_source.ended = 1;
                return 2;
            }
            native_source.failed = 1;
            return -1;
        }
    }
    header = *(const StHEADER *)record;
    encoded_capacity = header.nSectors * 2016;
    if (!header.width || header.width > FMV_MAX_WIDTH || (header.width & 15) || !header.height || header.height > FMV_MAX_HEIGHT || !header.nSectors || header.nSectors >= FMV_RING_SECTORS || !header.frameSize || header.frameSize > encoded_capacity)
    {
        native_source.failed = 1;
        return -1;
    }
    if (capacity < (uint32)header.width * header.height * 3)
        return -1;
    if (StGetNext(&src, &record) != 0)
        return 0;
    progress = xport_fmv_decode(src, native_source.buffers->vlc, native_source.buffers->slice, &header, 0, NULL, 0, rgb, source_decode);
    StFreeRing(src);
    if (!progress)
    {
        native_source.failed = 1;
        return -1;
    }
    frame->width = header.width;
    frame->height = header.height;
    frame->number = header.frameCount;
    native_source.last_frame = xport_timer_get();
    return 1;
}
#endif

static uint8 *fmv_source_upload_buffer(uint32 bytes)
{
#if !defined(AP_WEB)
    if (!source_backend.open)
        return native_source.buffers ? native_source.buffers->rgb : NULL;
#endif
    if (source_upload_capacity < bytes)
    {
        uint8 *buffer = realloc(source_upload_rgb, bytes);
        if (!buffer)
            return NULL;
        source_upload_rgb = buffer;
        source_upload_capacity = bytes;
    }
    return source_upload_rgb;
}

sint32 xport_fmv_next_vram(sint32 x, sint32 y, uint32 width, uint32 height, XportFmvFrame *frame)
{
    uint8 *rgb;
    uint32 index, color, next, packed;
    XportFmvFrame decoded;
    PSX_RECT rect;
    sint32 status;
    if (!source_active || player_active || !frame || x < 0 || y < 0 || x >= 1024 || y >= 512 || !width || width > FMV_MAX_WIDTH || (width & 15u) || !height || height > FMV_MAX_HEIGHT || width > 1024u - (uint32)x || height > 512u - (uint32)y)
        return -1;
    rgb = fmv_source_upload_buffer(width * height * 3u);
    if (!rgb)
        return -1;
    status = xport_fmv_next(rgb, width * height * 3u, &decoded);
    if (status != 1)
        return status;
    if (decoded.width != width || decoded.height != height)
        return -1;
    for (index = 0; index < width * height; index += 2)
    {
        color = rgb[index * 3] | ((uint32)rgb[index * 3 + 1] << 8) | ((uint32)rgb[index * 3 + 2] << 16);
        next = rgb[index * 3 + 3] | ((uint32)rgb[index * 3 + 4] << 8) | ((uint32)rgb[index * 3 + 5] << 16);
        packed = mdec_rgb_fifteen(color, 0) | (mdec_rgb_fifteen(next, 0) << 16);
        memcpy(rgb + index * 2, &packed, sizeof(packed));
    }
    rect.x = (sint16)x;
    rect.y = (sint16)y;
    rect.w = (sint16)width;
    rect.h = (sint16)height;
    if (LoadImagePSX(&rect, (uint32 *)rgb) < 0 || DrawSync(0) < 0)
        return -1;
    *frame = decoded;
    return 1;
}

static sint32 fmv_upload_rgb(const XportFmvFrame *frame, sint32 page, const XportFmvPresentation *presentation, uint32 page_stride)
{
    uint32 x, y;
    PSX_RECT rect;
    if (!fmv_rectangle(frame->width, frame->height, page, presentation, page_stride, &rect))
        return 0;
    for (x = 0; x < frame->width; x += 16)
    {
        memset(fmv.buffers->slice, 0, rect.w * rect.h * 2);
        for (y = 0; y < frame->height; ++y)
            memcpy((uint8 *)fmv.buffers->slice + y * 48, fmv.buffers->rgb + (y * frame->width + x) * 3, 48);
        if (presentation && presentation->strip && presentation->strip(presentation->context, (uint32)rect.x, (uint8 *)fmv.buffers->slice, (uint32)rect.h) <= 0)
            return 0;
        LoadImagePSX(&rect, fmv.buffers->slice);
        rect.x += rect.w;
    }
    return 1;
}

static uint32 fmv_read_buttons(const XportFmvPresentation *presentation, sint32 controller)
{
    if (presentation && presentation->read_buttons)
        return presentation->read_buttons(presentation->context, controller);
    return xport_input_read(controller);
}

sint32 xport_fmv_play_decoded(const char *path, uint32 final_frame, sint32 repeat, const XportFmvPlayback *playback, XportFmvDecode decode)
{
    const XportFmvPresentation *presentation = playback ? playback->presentation : NULL;
    uint32 page_stride = playback ? playback->page_stride : 0;
    uint32 *interrupted_buttons = playback ? playback->interrupted_buttons : NULL;
    uint32 interruption = 0;
    sint32 skip_after_present = playback && playback->skip_after_present;
    sint32 composed = presentation && presentation->compose;
    XportFmvPresentation options;
    FmvBuffers *buffers;
    SpuCommonAttr sound = {0};
    DISPENV display;
#if !defined(AP_WEB)
    CdlLOC location;
#endif
    uint32 held = 0, width = 0, height = 0;
    uint32 controller;
    uint32 controllers = presentation ? presentation->controllers : 1;
    uint32 skip_buttons = presentation ? presentation->skip_buttons : PADstart | PADRdown;
    sint32 page = 0, failed = 0, skipped = 0, ended = 0;
    sint32 finishing = 0;
    uint32 finish_step = 1;
    uint64 last_frame;
    if (path == NULL || fmv.active || source_active || (controllers & ~3) || !xport_window_init())
        return -1;
    if (page_stride > FMV_MAX_HEIGHT || (page_stride & 15) || (skip_after_present && (!presentation || !presentation->skip_held)) || (composed && presentation->strip))
        return -1;
    if (interrupted_buttons)
        *interrupted_buttons = 0;
    xport_fmv_discard_audio();
    /* start this timing owner without the preceding game loop's elapsed time */
    psx_native_vblank_rebase();
    if (presentation)
    {
        options = *presentation;
        presentation = &options;
    }
    buffers = (FmvBuffers *)malloc(sizeof(*buffers));
    if (buffers == NULL)
        return -1;
    if (fmv_uses_source() ? xport_fmv_open_decoded(path, decode) <= 0 :
#if !defined(AP_WEB)
                          !cd_mount_stream_file(fmv_native_source_path(path))
#else
                          1
#endif
    )
    {
        free(buffers);
        return -1;
    }
    memset(&fmv, 0, sizeof(fmv));
    fmv.buffers = buffers;
    DrawSync(0);
    fmv.display_valid = gpu_get_display_env(&fmv.display);
    fmv.displayed = gpu_get_display_enabled();
    fmv.raster = gpu_get_raster();
    {
        PsxVsyncCallbacks disabled = {NULL, 0};
        fmv.vsync = psx_bios_vsync_exchange(disabled);
        if (playback && playback->preserve_vsync)
            (void)psx_bios_vsync_exchange(fmv.vsync);
    }
    fmv.sync = CdSyncCallback(NULL);
    fmv.read = CdReadCallback(NULL);
    fmv.ready = CdReadyCallback(NULL);
    fmv.input = DecDCTinCallback(NULL);
    fmv.output = DecDCToutCallback(NULL);
    fmv.sound.mask = SPU_COMMON_MVOLL | SPU_COMMON_MVOLR | SPU_COMMON_CDVOLL | SPU_COMMON_CDVOLR | SPU_COMMON_CDMIX | SPU_COMMON_CDREV;
    SpuGetCommonAttr(&fmv.sound);
    sound.mask = playback && playback->preserve_volume ? SPU_COMMON_CDMIX : fmv.sound.mask;
    sound.mvol.left = sound.mvol.right = 0x3FFF;
    sound.cd.volume.left = sound.cd.volume.right = 0x3FFF;
    sound.cd.mix = SPU_ON;
    SpuSetCommonAttr(&sound);
    fmv.cleanup = xport_get_cleanup();
    fmv.active = 1;
    player_active = 1;
    xport_set_cleanup(fmv_shutdown);
#if !defined(AP_WEB)
    if (!fmv_uses_source())
    {
        DecDCTReset(0);
        DecDCTvlcSize(0);
        StSetRing(buffers->ring, FMV_RING_SECTORS);
        StSetStream(1, 1, 0xFFFFFFF, NULL, NULL);
        stream_set_read_mode(0xC0);
    }
#endif
    if (!composed)
        gpu_set_raster(1);
    SetDispMask(0);
    for (controller = 0; controller < 2; ++controller)
        if (controllers & (1 << controller))
            held |= fmv_read_buttons(presentation, controller) & skip_buttons;
    last_frame = xport_timer_get();
#if !defined(AP_WEB)
    CdIntToPos(0, &location);
    if (!fmv_uses_source() && (!CdControlB(CdlSeekL, (uint8 *)&location, NULL) || !CdRead2(0xC0)))
        failed = 1;
#endif
    while (!failed && !skipped && !ended)
    {
        uint32 buttons;
        sint32 presented = 0;
        XportFmvFrame decoded_frame;
        StHEADER video_header = {0};
        const StHEADER *header = &video_header;
#if !defined(AP_WEB)
        uint32 *src = NULL, *record = NULL;
#endif
        sint32 progress = 0;
        gpu_frame_begin();
        psx_native_poll_events();
        xport_poll();
        if (presentation && presentation->tick && presentation->tick(presentation->context) <= 0)
            failed = 1;
        buttons = 0;
        for (controller = 0; controller < 2; ++controller)
            if (controllers & (1 << controller))
                buttons |= fmv_read_buttons(presentation, controller) & skip_buttons;
        if (!skip_after_present && (!held || (presentation && presentation->skip_held)))
        {
            skipped |= buttons != 0;
            if (skipped)
                interruption = buttons;
        }
        else if (!buttons)
            held = 0;
        if (finishing)
        {
            if (!failed && !skipped)
            {
                progress = presentation->finish(presentation->context, finish_step++);
                failed = progress < 0;
                ended = progress == 0;
                presented = 1;
                last_frame = xport_timer_get();
            }
        }
        else
        {
            if (!failed && !skipped)
            {
                if (fmv_uses_source())
                {
                    progress = xport_fmv_next(buffers->rgb, sizeof(buffers->rgb), &decoded_frame);
                    if (progress == 1)
                    {
                        video_header.width = decoded_frame.width;
                        video_header.height = decoded_frame.height;
                        video_header.frameCount = decoded_frame.number;
                    }
                    failed = progress < 0;
                }
#if !defined(AP_WEB)
                else
                {
                    progress = 1;
                    while (progress > 0 && StNextStatus(NULL, NULL) != StCOMPLETE)
                        progress = stream_pump();
                    if (StGetNext(&src, &record) == 0)
                    {
                        header = (const StHEADER *)record;
                        progress = 1;
                    }
                    else if (progress < 0)
                        progress = 2;
                }
#endif
            }
            if (!skipped && !failed && progress == 1)
            {
                PSX_RECT rectangle;
                if (!fmv_rectangle(header->width, header->height, page, composed ? NULL : presentation, composed ? 0 : page_stride, &rectangle))
                    failed = 1;
                if (!failed && !width && !composed)
                {
                    uint32 canvas_width = presentation && presentation->width ? presentation->width : header->width;
                    uint32 canvas_height = presentation && presentation->height ? presentation->height : header->height;
                    fmv_clear_pages(canvas_width, canvas_height, page_stride);
                }
                if ((width && width != header->width) || (height && height != header->height))
                    failed = 1;
                if (!failed && presentation && presentation->frame && presentation->frame(presentation->context, header->frameCount) <= 0)
                    failed = 1;
                if (!failed)
                {
                    if (fmv_uses_source())
                    {
                        if (!composed)
                            failed = !fmv_upload_rgb(&decoded_frame, page, presentation, page_stride);
                    }
#if !defined(AP_WEB)
                    else
                        failed = !xport_fmv_decode(src, buffers->vlc, buffers->slice, header, page, composed ? NULL : presentation, composed ? 0 : page_stride, composed ? buffers->rgb : NULL, decode);
#endif
                }
                if (!failed && composed)
                    failed = presentation->compose(presentation->context, buffers->rgb, header->width, header->height, header->frameCount) <= 0;
                if (!failed)
                {
                    if (!width)
                    {
                        width = header->width;
                        height = header->height;
                        if (!composed)
                            SetDefDispEnv(&display, 0, 0, presentation && presentation->width ? presentation->width : width, presentation && presentation->height ? presentation->height : height);
                        display.isrgb24 = 1;
                        if (presentation)
                        {
                            display.isinter = presentation->interlace != 0;
                            display.screen.x = (sint16)presentation->screen_x;
                            display.screen.y = (sint16)presentation->screen_y;
                            display.screen.w = (sint16)presentation->screen_width;
                            display.screen.h = (sint16)presentation->screen_height;
                        }
                    }
                    last_frame = xport_timer_get();
                    if (!composed)
                    {
                        display.disp.y = page * (page_stride ? page_stride : ((presentation && presentation->height ? presentation->height : height) + 15) & ~15);
                        PutDispEnv(&display);
                        SetDispMask(1);
                        page ^= 1;
                    }
                    fmv.decoded = 1;
                    presented = 1;
                    if (final_frame && header->frameCount >= final_frame)
                        ended = 1;
                }
#if !defined(AP_WEB)
                if (!fmv_uses_source())
                    StFreeRing(src);
#endif
            }
            else if (!skipped && progress == 2)
                ended = 1;
        }
        if (xport_timer_get() - last_frame > 5000000)
            failed = 1;
        gpu_frame_end();
        if (!failed && !skipped && (!ended || presented))
        {
            gpu_present();
#if defined(AP_WEB)
            xport_present_complete();
#endif
        }
        if (!failed && !skipped && skip_after_present && presented)
        {
            interruption = 0;
            for (controller = 0; controller < 2; ++controller)
                if (controllers & (1 << controller))
                    interruption |= fmv_read_buttons(presentation, controller) & skip_buttons;
            skipped = interruption != 0;
        }
#if !defined(AP_WEB)
        if (!fmv_uses_source() && !failed && !skipped && ended && !repeat && !finishing)
            fmv_audio_ready = spu_save_xa_pcm();
#endif
        if (!failed && !skipped && ended && repeat)
        {
            if (fmv_uses_source())
            {
                xport_fmv_close();
                if (xport_fmv_open(path) <= 0)
                    failed = 1;
            }
#if !defined(AP_WEB)
            else
            {
                if (!CdControlB(CdlStop, NULL, NULL))
                    failed = 1;
                StClearRing();
                DecDCTReset(0);
                StSetStream(1, 1, 0xFFFFFFF, NULL, NULL);
                stream_set_read_mode(0xC0);
                CdIntToPos(0, &location);
                if (!failed && (!CdControlB(CdlSeekL, (uint8 *)&location, NULL) || !CdRead2(0xC0)))
                    failed = 1;
            }
#endif
            ended = 0;
            last_frame = xport_timer_get();
        }
        else if (!failed && !skipped && ended && !finishing && width && presentation && presentation->finish)
        {
            progress = presentation->finish(presentation->context, 0);
            if (progress < 0)
                failed = 1;
            else if (progress > 0)
            {
                if (fmv_uses_source())
                    xport_fmv_pause(1);
#if !defined(AP_WEB)
                else if (!CdControlB(CdlStop, NULL, NULL))
                    failed = 1;
#endif
                finishing = 1;
                ended = 0;
                last_frame = xport_timer_get();
            }
        }
    }
    if (failed || skipped)
        xport_fmv_discard_audio();
    fmv_close();
    xport_set_cleanup(fmv.cleanup);
    if (interrupted_buttons)
        *interrupted_buttons = failed ? 0 : interruption;
    return failed ? -1 : skipped ? 2 : 1;
}

sint32 xport_fmv_play_configured(const char *path, uint32 final_frame, sint32 repeat, const XportFmvPlayback *playback)
{
    return xport_fmv_play_decoded(path, final_frame, repeat, playback, NULL);
}

sint32 xport_fmv_play_presented(const char *path, uint32 final_frame, sint32 repeat, const XportFmvPresentation *presentation)
{
    XportFmvPlayback playback = {presentation, 0, NULL, 0, 0, 0};
    return xport_fmv_play_configured(path, final_frame, repeat, &playback);
}

sint32 xport_fmv_play_range(const char *path, uint32 final_frame, sint32 repeat)
{
    return xport_fmv_play_presented(path, final_frame, repeat, NULL);
}

sint32 xport_fmv_play(const char *path)
{
    return xport_fmv_play_range(path, 0, 0);
}
