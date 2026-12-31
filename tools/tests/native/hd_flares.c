// actual backend contract and pixels; readbacks belong only to this fixture
#define GAPI_OGL
#define WND_TITLE "HD flares contract"
#define WND_WIDTH 32
#define WND_HEIGHT 32
#define FIELD_RATE 60
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
// clang-format off
#if defined(AP_WEB)
#include <GLES3/gl3.h>
#include <emscripten.h>
#else
#include <windows.h>
#include <GL/gl.h>
#endif
// clang-format on

static unsigned reads;

static void fixture_read(GLint x, GLint y, GLsizei w, GLsizei h, GLenum format, GLenum type, void *data)
{
    ++reads;
    glReadPixels(x, y, w, h, format, type, data);
}

#define glReadPixels fixture_read
#include "vid_ogl.c"
#undef glReadPixels

sint32 xport_is_headless(void)
{
    return 0;
}

void xport_message_error(const char *title, const char *message)
{
    fprintf(stderr, "%s: %s\n", title, message);
}
#if defined(AP_WEB)
void xport_present_complete(void)
{
    assert(0);
}
#endif

static void pixel(VID_TEXTURE *texture, int r, int g, int b)
{
    VID_TARGET *target = targets;
    while (target && target->texture != texture)
    {
        target = target->next;
    }
    assert(target && target->ready);
    uint8 rgba[4];
    GLint old;
    glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &old);
    glBindFramebuffer(GL_READ_FRAMEBUFFER, target->framebuffer);
    if (texture->format == VID_RGBA16F)
    {
        float value[4];
        glReadPixels(0, 0, 1, 1, GL_RGBA, GL_FLOAT, value);
        for (uint32 index = 0; index < 4; ++index)
        {
            rgba[index] = (uint8)(value[index] * 255 + 0.5f);
        }
    }
    else
        glReadPixels(0, 0, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, rgba);
    glBindFramebuffer(GL_READ_FRAMEBUFFER, old);
    assert(abs(rgba[0] - r) <= 1 && abs(rgba[1] - g) <= 1 && abs(rgba[2] - b) <= 1);
}

static void exercise(uint32 format)
{
    static const char fragment[] = "uniform sampler2D uAux7;uniform vec4 uDraw[1];void main(){"
                                   "float "
                                   "old=uParams[0].y>0.5?texelFetch(uAux7,ivec2(0),0).r:0.0;outColor=vec4("
                                   "uParams[0].x,old,uDraw[0].x,1.0);}";
    VID_SHADER *shader = vid_shader_create(hd_flares_vertex_shader(), fragment);
    assert(shader);
    HD_FLARES_CONFIG config = {HD_FLARES_GPU, 1, 1, format, shader, VID_AUX_TEXTURES - 1};
    HD_FLARES *owner = hd_flares_create(&config);
    HD_FLARES *other = hd_flares_create(&config);
    assert(owner && other);
    // the owner retains the supplied shader until it is freed
    vid_shader_free(shader);
    HD_FLARES_RESULT result, before, isolated;
    HD_FLARES_FRAME frame = {0};
    float uniforms[4] = {0.125f, 0, 0, 0};
    frame.uniforms = uniforms;
    frame.uniform_vectors = 1;
    assert(hd_flares_read(owner, &result) && !result.ready && !result.current && !result.previous);
    frame.hold = 1;
    assert(hd_flares_resolve(owner, &frame, &result) && !result.updated && !result.ready);
    hd_flares_finish(owner, 1);
    frame.hold = 0;
    frame.params[0] = 0.25f;
    assert(hd_flares_resolve(owner, &frame, &result) && result.updated && result.ready && !result.previous_ready);
    pixel(result.current, 64, 0, 32);
    assert(hd_flares_read(owner, &before) && !before.ready);
    assert(!hd_flares_resolve(owner, &frame, &before));
    hd_flares_finish(owner, 1);
    assert(hd_flares_read(owner, &before) && before.current == result.current && !before.previous_ready);
    frame.params[0] = 0.5f;
    assert(hd_flares_resolve(owner, &frame, &result) && !result.updated && result.current == before.current);
    hd_flares_finish(owner, 1);
    assert(hd_flares_read(owner, &result) && !result.previous_ready);
    ++frame.stamp;
    frame.params[1] = 1;
    assert(hd_flares_resolve(owner, &frame, &result));
    pixel(result.current, 128, 64, 32);
    pixel(result.previous, 64, 0, 32);
    hd_flares_finish(owner, 1);
    assert(hd_flares_read(owner, &before) && before.previous_ready);
    ++frame.stamp;
    frame.params[0] = 0.75f;
    assert(hd_flares_resolve(owner, &frame, &result));
    pixel(result.current, 191, 128, 32);
    hd_flares_finish(owner, 0);
    assert(hd_flares_read(owner, &result) && result.current == before.current && result.previous == before.previous);
    pixel(result.current, 128, 64, 32);
    pixel(result.previous, 64, 0, 32);
    // retrying the rejected stamp must update instead of returning the old result
    assert(hd_flares_resolve(owner, &frame, &result) && result.updated);
    hd_flares_finish(owner, 1);
    assert(hd_flares_read(owner, &before));
    pixel(before.current, 191, 128, 32);
    pixel(before.previous, 128, 64, 32);
    frame.hold = 1;
    ++frame.stamp;
    assert(hd_flares_resolve(owner, &frame, &result) && !result.updated && result.current == before.current && result.previous == before.previous);
    frame.hold = 0;
    // validation and nested use must not cancel the caller's active frame
    assert(vid_begin(0, 0, 0));
    assert(!hd_flares_resolve(owner, &frame, &result) && frame_active);
    vid_cancel();
    frame.uniform_vectors = VID_UNIFORM_VECTORS + 1;
    assert(!hd_flares_resolve(owner, &frame, &result) && !frame_active);
    frame.uniform_vectors = 1;
    frame.texture = vid_target_texture(owner->target[owner->spare]);
    assert(!hd_flares_resolve(owner, &frame, &result));
    frame.texture = NULL;
    frame.aux[0] = vid_target_texture(owner->target[owner->spare]);
    assert(!hd_flares_resolve(owner, &frame, &result));
    frame.aux[0] = NULL;
    // force target selection and submission failures after begin
    owner->target[owner->spare]->texture->draw_refs++;
    assert(!hd_flares_resolve(owner, &frame, &result) && !frame_active);
    owner->target[owner->spare]->texture->draw_refs--;
    owner->triangle->count = 0;
    assert(!hd_flares_resolve(owner, &frame, &result) && !frame_active);
    owner->triangle->count = 3;
    assert(hd_flares_read(owner, &result) && result.current == before.current && result.previous == before.previous);
    frame.params[0] = 1;
    frame.params[1] = 0;
    assert(hd_flares_resolve(other, &frame, &isolated));
    hd_flares_finish(other, 1);
    pixel(isolated.current, 255, 0, 32);
    pixel(before.current, 191, 128, 32);
    hd_flares_reset(owner);
    assert(hd_flares_read(owner, &result) && !result.ready && !result.previous_ready && !result.current);
    frame.stamp = 0;
    assert(hd_flares_resolve(owner, &frame, &result) && result.updated && !result.previous_ready);
    hd_flares_reset(owner);
    hd_flares_finish(owner, 1);
    assert(hd_flares_read(owner, &result) && !result.ready);
    hd_flares_free(owner);
    hd_flares_free(other);
    assert(!flare_owners);
    assert(!reads);
}

int main(void)
{
#if !defined(AP_WEB)
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);
    WNDCLASSA cls = {0};
    cls.style = CS_OWNDC;
    cls.hInstance = GetModuleHandleA(NULL);
    cls.lpfnWndProc = DefWindowProcA;
    cls.lpszClassName = "HDFlareTest";
    assert(RegisterClassA(&cls));
    HWND window = CreateWindowA(cls.lpszClassName, WND_TITLE, WS_POPUP, 0, 0, 32, 32, NULL, NULL, cls.hInstance, NULL);
    assert(window && vid_init(window));
#else
    assert(vid_init(NULL));
#endif
    HD_FLARES_CONFIG config = {HD_FLARES_PASSTHROUGH};
    HD_FLARES *constant = hd_flares_create(&config);
    HD_FLARES_RESULT result;
    assert(constant && !constant->material && !constant->target[0]);
    assert(vid_begin(0, 0, 0));
    assert(hd_flares_resolve(constant, NULL, &result) && result.ready && result.constant_visibility == 1 && !result.current && !result.previous && !result.updated && !result.previous_ready);
    assert(frame_active);
    vid_cancel();
    hd_flares_reset(constant);
    hd_flares_finish(constant, 1);
    hd_flares_free(constant);
    config.mode = HD_FLARES_GPU;
    assert(!hd_flares_create(&config));
    assert(!hd_flares_create(NULL));
    exercise(VID_RGBA8);
    exercise(VID_RGBA16F);
    config.mode = HD_FLARES_PASSTHROUGH;
    assert(hd_flares_create(&config));
    vid_free();
    assert(!flare_owners && !targets && !materials && !geometries);
#if !defined(AP_WEB)
    DestroyWindow(window);
#else
    EM_ASM({ window.result = ({result : 'PASS', backend : 'actual VID WASM/WebGL2', gpuReadbacks : 0}); });
#endif
    puts("PASS actual GPU flare transactions, pixels, rollback/retry, "
         "hold/stamp, reset, view isolation, passthrough, formats, failure "
         "cleanup, shader lifetime, zero runtime readback");
    return 0;
}
