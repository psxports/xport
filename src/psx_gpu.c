#include <stdlib.h>
#include <string.h>
#include <stdio.h>

/* Software GPU raster core */
#include "psx.h"
#include "psx_gpu.h"
#include "xport.h"
#include "xport_trace.h"
#define VRAM_W GPU_VRAM_WIDTH
#define VRAM_H GPU_VRAM_HEIGHT

// PsyQ DMA terminator followed by four NOP commands
const uint32 gpu_dma_nop_terminator[5] = {0x04FFFFFFu, 0u, 0u, 0u, 0u};

enum
{
    GPU_DISPLAY_MAX_WIDTH = 640,
    GPU_DISPLAY_MAX_HEIGHT = 512
};

uint16 VRAM[GPU_VRAM_WIDTH * GPU_VRAM_HEIGHT];

enum
{
    GPU_NATIVE_DMA_RANGE_COUNT = 32
};

typedef struct GpuNativeDmaRange
{
    uintptr_t begin;
    uintptr_t end;
} GpuNativeDmaRange;

static GpuNativeDmaRange native_dma_ranges[GPU_NATIVE_DMA_RANGE_COUNT];
static sint32 native_dma_range_count;

typedef struct
{
    uintptr begin, end;
    uint32 link;
    uint32 owned;
} GpuPacketRange;

static GpuPacketRange *packet_ranges;
static sint32 packet_range_count;
static sint32 packet_range_capacity;

static sint32 gpu_guest_address(const void *pointer, uint32 *address);

static sint32 gpu_insert_packet_range(uintptr begin, uintptr end, uint32 link, uint32 owned)
{
    sint32 index;
    if (packet_range_count == packet_range_capacity)
    {
        sint32 capacity;
        GpuPacketRange *ranges;
        if (packet_range_capacity > 0x3FFFFFFF)
            return 0;
        capacity = packet_range_capacity ? packet_range_capacity * 2 : GPU_NATIVE_DMA_RANGE_COUNT;
        if ((size_t)capacity > (size_t)-1 / sizeof(*ranges))
            return 0;
        ranges = realloc(packet_ranges, (size_t)capacity * sizeof(*ranges));
        if (ranges == NULL)
            return 0;
        packet_ranges = ranges;
        packet_range_capacity = capacity;
    }
    for (index = packet_range_count; index > 0 && packet_ranges[index - 1].link > link; --index)
        packet_ranges[index] = packet_ranges[index - 1];
    packet_ranges[index].begin = begin;
    packet_ranges[index].end = end;
    packet_ranges[index].link = link;
    packet_ranges[index].owned = owned;
    ++packet_range_count;
    return 1;
}

// stable native links occupy the unused gap between RAM and scratchpad tags
static sint32 gpu_register_packet_storage(void *begin, uint32 size, uint32 owned)
{
    uintptr first = (uintptr)begin, end = first + size;
    uint32 ignored, link = 0x00200000u;
    sint32 index;
    if (!begin || !size || ((first | size) & 3u) || end < first || size > 0x00600000u || gpu_guest_address(begin, &ignored))
        return 0;
    for (index = 0; index < packet_range_count; ++index)
    {
        if (first == packet_ranges[index].begin && end == packet_ranges[index].end)
            return !owned;
        if (first < packet_ranges[index].end && end > packet_ranges[index].begin)
            return 0;
    }
    for (index = 0; index < packet_range_count; ++index)
    {
        uint32 range_end = packet_ranges[index].link + (uint32)(packet_ranges[index].end - packet_ranges[index].begin);
        if (range_end <= link)
            continue;
        if (packet_ranges[index].link >= link && size <= packet_ranges[index].link - link)
            break;
        link = range_end;
    }
    if (link > 0x00800000u - size)
        return 0;
    return gpu_insert_packet_range(first, end, link, owned);
}

sint32 gpu_register_packet_range(void *begin, uint32 size)
{
    return gpu_register_packet_storage(begin, size, 0u);
}

sint32 gpu_register_packet_range_at(void *begin, uint32 size, uint32 link)
{
    uintptr first = (uintptr)begin, end = first + size;
    uint32 ignored;
    sint32 index;
    if (!begin || !size || ((first | size | link) & 3u) || end < first || size > PSX_DRAM_SIZE || link > PSX_DRAM_SIZE - size || gpu_guest_address(begin, &ignored))
        return 0;
    for (index = 0; index < packet_range_count; ++index)
    {
        uint32 existing_size = (uint32)(packet_ranges[index].end - packet_ranges[index].begin);
        if (first == packet_ranges[index].begin && end == packet_ranges[index].end)
            return link == packet_ranges[index].link;
        if ((first < packet_ranges[index].end && end > packet_ranges[index].begin) || (link < packet_ranges[index].link + existing_size && link + size > packet_ranges[index].link))
            return 0;
    }
    return gpu_insert_packet_range(first, end, link, 0u);
}

void *gpu_packet_alloc(uint32 bytes)
{
    void *allocation;
    uint32 size;
    if (bytes == 0u || bytes > 0x00600000u)
        return NULL;
    size = (bytes + 3u) & ~3u;
    allocation = malloc(size);
    if (allocation == NULL)
        return NULL;
    if (!gpu_register_packet_storage(allocation, size, 1u))
    {
        free(allocation);
        return NULL;
    }
    return allocation;
}

void gpu_packet_free(void *allocation)
{
    sint32 index;
    if (allocation == NULL)
        return;
    for (index = 0; index < packet_range_count; ++index)
    {
        if (packet_ranges[index].begin == (uintptr)allocation)
        {
            if (!packet_ranges[index].owned)
                abort();
            --packet_range_count;
            if (index < packet_range_count)
                memmove(&packet_ranges[index], &packet_ranges[index + 1], (size_t)(packet_range_count - index) * sizeof(*packet_ranges));
            free(allocation);
            return;
        }
    }
    abort();
}

static sint32 gpu_packet_range_address(const void *pointer, uint32 *link)
{
    uintptr_t address = (uintptr_t)pointer;
    sint32 index;
    for (index = 0; index < packet_range_count; ++index)
        if (address >= packet_ranges[index].begin && address < packet_ranges[index].end)
        {
            *link = packet_ranges[index].link + (uint32)(address - packet_ranges[index].begin);
            return 1;
        }
    return 0;
}

static uint32 gpu_packet_range_pointer(uint32 link, uint32 **pointer)
{
    sint32 index;
    for (index = 0; index < packet_range_count; ++index)
    {
        uint32 size = (uint32)(packet_ranges[index].end - packet_ranges[index].begin);
        if (link >= packet_ranges[index].link && link - packet_ranges[index].link < size)
        {
            uint32 offset = link - packet_ranges[index].link;
            *pointer = (uint32 *)(packet_ranges[index].begin + offset);
            return size - offset;
        }
    }
    return 0;
}

static GpuTransferObserver transfer_observer;
static void *transfer_observer_context;
static sint32 transfer_observation_failed;
static GpuPsyqStateBinding psyq_binding;
static sint32 psyq_bound;
static GpuPsyqQueueBinding psyq_queue_binding;
static sint32 psyq_queue_bound;
static GpuLinkedSubmit linked_submit;
static GpuLinkedPause linked_pause;
static void *linked_submit_context;
static sint32 linked_submit_failed;

typedef struct GpuNativeLinkedCursor
{
    struct GpuNativeLinkedCursor *previous;
    uint32 address;
    uint32 *packet;
    sint32 ready, drawing, paused;
} GpuNativeLinkedCursor;

static GpuNativeLinkedCursor *native_linked_cursor;
static uint32 native_paused_address;
static uint32 *native_paused_packet;
static sint32 gpu_draw_linked_dma(uint32 *ot);
static void gpu_draw_linked_dma_body(uint32 *ot, GpuNativeLinkedCursor *cursor);
static XportDeviceOperation *linked_trace_operation;
static GpuSyncSample sync_sample;

static sint32 frame_raster = 1;
static uint32 frame_present_depth;
static uint32 vram_version = 1;
static uint32 vram_row_versions[GPU_VRAM_HEIGHT];
static void gpu_render_list_invalidate(void);
static void gpu_render_list_flush_suspended(void);
static GpuVramBarrier vram_barrier;
static sint32 render_list_replaying;

void gpu_set_vram_barrier(GpuVramBarrier barrier)
{
    vram_barrier = barrier;
}

static void gpu_vram_access(const PSX_RECT *read, const PSX_RECT *write)
{
    if (vram_barrier && !render_list_replaying)
        vram_barrier(read, write);
}

static void gpu_vram_invalidate_rows(sint32 y, sint32 height)
{
    if (!++vram_version)
    {
        vram_version = 1;
        for (uint32 row = 0; row < GPU_VRAM_HEIGHT; ++row)
            vram_row_versions[row] = 1;
    }
    if (height > GPU_VRAM_HEIGHT)
        height = GPU_VRAM_HEIGHT;
    for (sint32 row = 0; row < height; ++row)
        vram_row_versions[((uint32)y + row) & (GPU_VRAM_HEIGHT - 1)] = vram_version;
}

static void gpu_vram_invalidate(void)
{
    gpu_vram_invalidate_rows(0, GPU_VRAM_HEIGHT);
}

uint32 gpu_vram_row_version(uint32 row)
{
    return row < GPU_VRAM_HEIGHT ? vram_row_versions[row] : 0;
}

uint32 gpu_vram_version(void)
{
    return vram_version;
}

void gpu_set_raster(sint32 enabled)
{
    enabled = enabled != 0;
    gpu_render_list_flush_suspended();
    if (!enabled && frame_raster)
        gpu_vram_invalidate();
    frame_raster = enabled;
}

sint32 gpu_get_raster(void)
{
    return frame_raster;
}

void gpu_bind_linked_submit(GpuLinkedSubmit submit, void *context)
{
    linked_submit = submit;
    linked_pause = NULL;
    native_paused_packet = NULL;
    linked_submit_context = context;
    linked_submit_failed = 0;
}

void gpu_bind_linked_pause(GpuLinkedPause pause)
{
    linked_pause = pause;
}

static void gpu_cancel_native_linked(void)
{
    GpuNativeLinkedCursor *cursor;
    for (cursor = native_linked_cursor; cursor; cursor = cursor->previous)
        cursor->paused = 1;
    native_paused_packet = NULL;
}

uint32 BreakDraw(void)
{
    if (linked_submit)
    {
        uint32 continuation = 0;
        sint32 result;
        if (!linked_pause)
        {
            linked_submit_failed = 1;
            return 0xFFFFFFFFu;
        }
        result = linked_pause(linked_submit_context, &continuation);
        if (result == 0)
            return 0;
        if (result != 1)
        {
            if (result != -1)
                linked_submit_failed = 1;
            return 0xFFFFFFFFu;
        }
        if (native_linked_cursor)
            native_linked_cursor->paused = 1;
        if ((continuation & 0xFFFFFFu) == 0xFFFFFFu)
            return 0;
        if ((continuation & 3u) || continuation > 0xFFFFFFu)
        {
            linked_submit_failed = 1;
            return 0xFFFFFFFFu;
        }
        return continuation;
    }
    if (!native_linked_cursor || native_linked_cursor->paused)
        return 0;
    /* Rasterization cannot be interrupted inside a primitive */
    if (native_linked_cursor->drawing)
        return 0xFFFFFFFFu;
    if (!native_linked_cursor->ready)
        return 0;
    native_linked_cursor->paused = 1;
    native_paused_address = native_linked_cursor->address;
    native_paused_packet = native_linked_cursor->packet;
    return native_paused_address;
}

sint32 gpu_linked_submit_failed(void)
{
    return linked_submit_failed;
}

static void gpu_psyq_gp1(uint32 command);
static uint32 sync_head, sync_tail, sync_budget;
static GpuSyncStep sync_pump, sync_wait;
static void *sync_context;
static sint32 sync_failed, sync_running;
static GpuPsyqTimeout sync_timeout;
static sint32 sync_timeout_bound;

static GpuScanoutState native_scanout = {0, 0, 16, 256, 0, 0, 0, 0};
static uint64 scanout_last_us;
static uint32 scanout_fraction, scanout_clock_started;
static DISPENV native_disp_cache;
static uint32 native_disp_cached;
static DRAWENV native_draw_cache;
static uint32 native_draw_cached;

void gpu_scanout_reset(GpuScanoutState *state)
{
    memset(state, 0, sizeof(*state));
    state->start_y = 16u;
    state->end_y = 256u;
}

sint32 gpu_scanout_validate(const GpuScanoutState *state)
{
    uint32 pal;
    if (!state)
        return 0;
    pal = (state->mode >> 3) & 1u;
    return state->mode <= 255u && state->disp_y <= 1023u && state->start_y <= 1023u && state->end_y <= 1023u && state->line < (pal ? 314u : 263u) && state->tick < (pal ? 3406u : 3413u) && state->field <= 1u && state->disp_field <= 1u;
}

void gpu_scanout_command(GpuScanoutState *state, uint32 command)
{
    switch (command >> 24)
    {
        case 0u:
            gpu_scanout_reset(state);
            break;
        case 5u:
            state->disp_y = (command >> 10) & 1023u;
            break;
        case 7u:
            state->start_y = command & 1023u;
            state->end_y = (command >> 10) & 1023u;
            break;
        case 8u:
            state->mode = command & 255u;
            state->line %= (state->mode & 8u) ? 314u : 263u;
            state->tick %= (state->mode & 8u) ? 3406u : 3413u;
            break;
        default:
            break;
    }
}

sint32 gpu_scanout_advance(GpuScanoutState *state, uint64 ticks)
{
    uint32 total_lines, line_ticks, end_y, start_y, count, edge;
    uint64 lines;
    if (!gpu_scanout_validate(state))
        return 0;
    total_lines = (state->mode & 8u) ? 314u : 263u;
    line_ticks = (state->mode & 8u) ? 3406u : 3413u;
    // Visit two fields before skipping complete parity cycles
    if (ticks >= (uint64)2u * total_lines * line_ticks)
        ticks = ticks % ((uint64)2u * total_lines * line_ticks) + (uint64)2u * total_lines * line_ticks;
    ticks += state->tick;
    lines = ticks / line_ticks;
    state->tick = (uint32)(ticks % line_ticks);
    start_y = state->start_y < total_lines ? state->start_y : total_lines;
    end_y = state->end_y < total_lines ? state->end_y : total_lines;
    while (lines)
    {
        edge = total_lines;
        if (start_y < end_y && state->line < end_y)
            edge = end_y;
        count = edge - state->line;
        if (lines < count)
            count = (uint32)lines;
        state->line += count;
        lines -= count;
        if (state->line == end_y && start_y < end_y)
            state->disp_field = (state->mode & 0x24u) == 0x24u ? state->field ^ 1u : 0u;
        if (state->line == total_lines)
        {
            state->line = 0u;
            state->field = (state->mode & 32u) ? state->field ^ 1u : 0u;
        }
    }
    return 1;
}

sint32 gpu_scanout_ode(const GpuScanoutState *state)
{
    uint32 active;
    if (!gpu_scanout_validate(state))
        return -1;
    if ((state->mode & 0x24u) != 0x24u)
        return (sint32)((state->disp_y + state->line) & 1u);
    active = state->line >= state->start_y && state->line < state->end_y;
    return (sint32)((state->disp_y + (active ? state->disp_field : 0u)) & 1u);
}

static void gpu_scanout_poll(void)
{
    uint64 now = xport_timer_get(), elapsed, ticks, scaled;
    uint32 freq = (native_scanout.mode & 8u) ? 53203425u : 53693175u;
    uint32 period = (native_scanout.mode & 8u) ? 2u * 314u * 3406u : 2u * 263u * 3413u;
    if (!scanout_clock_started)
    {
        scanout_last_us = now;
        scanout_clock_started = 1u;
        return;
    }
    elapsed = now >= scanout_last_us ? now - scanout_last_us : 0u;
    scanout_last_us = now;
    scaled = elapsed % 1000000u * freq + scanout_fraction;
    ticks = (elapsed / 1000000u % period) * freq + scaled / 1000000u;
    if (elapsed / 1000000u >= period)
        ticks += period;
    scanout_fraction = (uint32)(scaled % 1000000u);
    if (!gpu_scanout_advance(&native_scanout, ticks))
        abort();
}

sint32 GetODE(void)
{
    uint32 dma, status;
    if (sync_sample)
    {
        if (sync_sample(sync_context, &dma, &status) != 1)
            abort();
        return (sint32)(status >> 31);
    }
    gpu_scanout_poll();
    return gpu_scanout_ode(&native_scanout);
}

sint32 gpu_bind_sync(uint32 queue_head, uint32 queue_tail, GpuSyncSample sample, GpuSyncStep pump, GpuSyncStep wait, void *context, uint32 budget)
{
    uint32 addresses[2] = {queue_head, queue_tail}, i;
    if (sync_running)
    {
        sync_failed = 1;
        return 0;
    }
    if (sample)
    {
        if (!pump || !wait || !budget)
            return 0;
        for (i = 0; i < 2u; ++i)
        {
            uint32 physical = addresses[i] & 0x1fffffffu;
            uint32 segment = addresses[i] & 0xe0000000u;
            if ((segment != 0u && segment != 0x80000000u && segment != 0xa0000000u) || physical > PSX_DRAM_SIZE - 4u || (physical & 3u))
                return 0;
        }
        if ((queue_head & 0x1fffffffu) == (queue_tail & 0x1fffffffu))
            return 0;
    }
    else if (queue_head || queue_tail || pump || wait || context || budget)
        return 0;
    sync_head = queue_head;
    sync_tail = queue_tail;
    sync_sample = sample;
    sync_pump = pump;
    sync_wait = wait;
    sync_context = context;
    sync_budget = budget;
    sync_timeout_bound = 0;
    sync_failed = 0;
    return 1;
}

sint32 gpu_sync_failed(void)
{
    return sync_failed;
}

sint32 gpu_bind_psyq_state(const GpuPsyqStateBinding *binding)
{
    const uint32 sizes[6] = {20u, 92u, 1u, 1u, 4u, 256u};
    uint32 addresses[6];
    uint32 index;
    if (!binding)
    {
        psyq_bound = 0;
        memset(&psyq_binding, 0, sizeof(psyq_binding));
        return 1;
    }
    addresses[0] = binding->display_cache;
    addresses[1] = binding->draw_cache;
    addresses[2] = binding->graph_type;
    addresses[3] = binding->reverse_flag;
    addresses[4] = binding->video_mode;
    addresses[5] = binding->gp1_shadow;
    for (index = 0; index < 6u; ++index)
    {
        uint32 physical = addresses[index] & 0x1fffffffu;
        uint32 segment = addresses[index] & 0xe0000000u;
        if ((binding->native_state && index < 5u) || (index == 5u && addresses[index] == 0u))
            continue;
        if ((segment != 0u && segment != 0x80000000u && segment != 0xa0000000u) || physical > PSX_DRAM_SIZE - sizes[index] || ((index == 0u || index == 1u || index == 4u) && (physical & 3u)))
            return 0;
    }
    psyq_binding = *binding;
    psyq_bound = 1;
    return 1;
}

void gpu_set_transfer_observer(GpuTransferObserver observer, void *context)
{
    transfer_observer = observer;
    transfer_observer_context = context;
    transfer_observation_failed = 0;
}

sint32 gpu_transfer_observation_failed(void)
{
    return transfer_observation_failed;
}

static void gpu_unobserved_transfer(void)
{
    if (transfer_observer)
        transfer_observation_failed = 1;
}

static void gpu_observe_ot(uint32 address, const uint32 *packet, sint32 native)
{
    uint32 words = packet[0] >> 24;
    GpuNativeLinkedCursor *cursor = native_linked_cursor;
    sint32 current = cursor && cursor->ready && cursor->packet == packet;
    if (!transfer_observer)
        return;
    if (native || address >= PSX_DRAM_SIZE || words > (PSX_DRAM_SIZE - address - 4u) / 4u)
    {
        transfer_observation_failed = 1;
        return;
    }
    transfer_observer(transfer_observer_context, 3u, address, packet, 1u);
    if (current && cursor->paused)
        return;
    if (words)
    {
        /* Payload delivery is atomic with respect to native packet pause */
        if (current)
            cursor->drawing = 1;
        transfer_observer(transfer_observer_context, 2u, address + 4u, packet + 1, words);
        if (current)
            cursor->drawing = 0;
    }
}

static void gpu_observe_dma_direction(void)
{
    uint32 command = 0x04000002u;
    if (transfer_observer)
        transfer_observer(transfer_observer_context, 1u, 4u, &command, 1u);
}

void gpu_register_dma_range(void *begin, uint32 size)
{
    uintptr_t first = (uintptr_t)begin;
    uintptr_t end = first + size;
    sint32 index;
    if (!begin || !size || end < first)
        return;
    for (index = 0; index < native_dma_range_count; ++index)
        if (native_dma_ranges[index].begin == first && native_dma_ranges[index].end == end)
            return;
    if (native_dma_range_count >= GPU_NATIVE_DMA_RANGE_COUNT)
        return;
    native_dma_ranges[native_dma_range_count].begin = first;
    native_dma_ranges[native_dma_range_count].end = end;
    ++native_dma_range_count;
}

static sint32 gpu_native_dma_pointer(uint32 link, uint32 **packet)
{
    sint32 index;
    for (index = 0; index < native_dma_range_count; ++index)
    {
        uintptr_t segment = native_dma_ranges[index].begin & ~(uintptr_t)0x00ffffffu;
        sint32 adjustment;
        for (adjustment = -1; adjustment <= 1; ++adjustment)
        {
            uintptr_t candidate = segment + (intptr_t)adjustment * 0x01000000 + (link & 0x00fffffcu);
            if (candidate >= native_dma_ranges[index].begin && candidate + sizeof(**packet) <= native_dma_ranges[index].end)
            {
                *packet = (uint32 *)candidate;
                return 1;
            }
        }
    }
    return 0;
}

static sint32 gpu_wrap_x(sint32 x)
{
    return x & (GPU_VRAM_WIDTH - 1);
}

static sint32 gpu_wrap_y(sint32 y)
{
    return y & (GPU_VRAM_HEIGHT - 1);
}

static XportDeviceRegion gpu_trace_pointer(const void *pointer, size_t bytes, uint32 *offset)
{
    XportMemoryRegion region = XPORT_MEMORY_NONE;
    if (xport_memory_pointer_identity(pointer, bytes, &region, offset))
    {
        if (region == XPORT_MEMORY_DRAM)
            return XPORT_DEVICE_REGION_RAM;
        if (region == XPORT_MEMORY_SCRATCHPAD)
            return XPORT_DEVICE_REGION_SCRATCHPAD;
    }
    *offset = 0u;
    return XPORT_DEVICE_REGION_NONE;
}

static void gpu_trace_vram_row(XportDeviceOperation *operation, XportDeviceRegion source_region, uint32 source_offset, sint32 x, sint32 y, sint32 width)
{
    sint32 column;
    if (!operation->active || width <= 0)
        return;
    if (x >= 0 && x + width <= GPU_VRAM_WIDTH)
    {
        uint32 destination = (uint32)(gpu_wrap_y(y) * GPU_VRAM_WIDTH + x) * 2u;
        xport_device_trace_stage(operation, XPORT_DEVICE_WRITE, XPORT_DEVICE_EVIDENCE_EXACT, source_region, source_offset, XPORT_DEVICE_REGION_VRAM, destination, (uint32)width * 2u, 0xffffffffu);
        return;
    }
    for (column = 0; column < width; ++column)
    {
        uint32 destination = (uint32)(gpu_wrap_y(y) * GPU_VRAM_WIDTH + gpu_wrap_x(x + column)) * 2u;
        xport_device_trace_stage(operation, XPORT_DEVICE_WRITE, XPORT_DEVICE_EVIDENCE_EXACT, source_region, source_offset + (uint32)column * 2u, XPORT_DEVICE_REGION_VRAM, destination, 2u, 3u);
    }
}

sint32 gpu_load_rect(uint32 source, sint32 x, sint32 y, sint32 width, sint32 height)
{
    gpu_render_list_invalidate();
    XportDeviceOperation operation = {0};
    XportDeviceRegion source_region = XPORT_DEVICE_REGION_NONE;
    uint32 source_offset = 0u;
    gpu_unobserved_transfer();
    sint32 row;
    sint32 column;
    if (!source || width < 0 || height < 0)
        return 0;
    if (xport_device_trace_enabled())
    {
        uint32 physical = source & 0x1fffffffu;
        source_region = physical < PSX_DRAM_SIZE ? XPORT_DEVICE_REGION_RAM : physical >= 0x1f800000u && physical < 0x1f800400u ? XPORT_DEVICE_REGION_SCRATCHPAD : XPORT_DEVICE_REGION_NONE;
        source_offset = source_region == XPORT_DEVICE_REGION_RAM ? physical : source_region == XPORT_DEVICE_REGION_SCRATCHPAD ? physical - 0x1f800000u : 0u;
        xport_device_trace_begin(&operation, 0u, XPORT_DEVICE_GPU, XPORT_DEVICE_VRAM_UPLOAD, XPORT_DEVICE_DIRECTION_TO_DEVICE, 2u, 0xa0u);
        xport_device_trace_stage(&operation, XPORT_DEVICE_SUBMIT, XPORT_DEVICE_EVIDENCE_EXACT, source_region, source_offset, XPORT_DEVICE_REGION_VRAM, (uint32)(gpu_wrap_y(y) * GPU_VRAM_WIDTH + gpu_wrap_x(x)) * 2u, (uint32)(width * height) * 2u, 0xffffffffu);
    }
    if (vram_barrier)
    {
        if (x < -32768 || x > 32767 || y < -32768 || y > 32767 || width > 32767 || height > 32767)
            gpu_vram_access(NULL, NULL);
        else
        {
            PSX_RECT write = {(sint16)x, (sint16)y, (sint16)width, (sint16)height};
            gpu_vram_access(NULL, &write);
        }
    }
    gpu_vram_invalidate_rows(y, height);
    for (row = 0; row < height; ++row)
    {
        const uint16 *pixels = (const uint16 *)psx_addr(source + (uint32)(row * width * 2), (size_t)width * 2);
        for (column = 0; column < width; ++column)
            VRAM[gpu_wrap_y(y + row) * GPU_VRAM_WIDTH + gpu_wrap_x(x + column)] = pixels[column];
        gpu_trace_vram_row(&operation, source_region, source_offset + (uint32)(row * width * 2), x, y + row, width);
    }
    if (operation.active)
    {
        xport_device_trace_stage(&operation, XPORT_DEVICE_RASTER_COMPLETE, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_NONE, 0u, XPORT_DEVICE_REGION_VRAM, 0u, 0u, 0u);
        xport_device_trace_complete(&operation, 1);
    }
    return 1;
}

static sint32 gpu_guest_address(const void *pointer, uint32 *address);

static void gpu_publish_psyq_queue(uint32 callback, uint32 argument, uint32 aux)
{
    if (!psyq_queue_bound || callback == 0u)
        return;
    if (argument < PSX_DRAM_SIZE)
        argument |= psyq_queue_binding.pointer_segment;
    if (aux < PSX_DRAM_SIZE && aux != 0u)
        aux |= psyq_queue_binding.pointer_segment;
    w_u32(psyq_queue_binding.last_callback, callback);
    w_u32(psyq_queue_binding.last_argument, argument);
    w_u32(psyq_queue_binding.last_aux, aux);
    if (psyq_queue_binding.alarm_deadline != 0u)
    {
        w_u32(psyq_queue_binding.alarm_deadline, r_u32(psyq_queue_binding.frame_counter) + psyq_queue_binding.alarm_delay);
        w_u32(psyq_queue_binding.alarm_active, 0u);
    }
}

sint32 gpu_bind_psyq_queue(const GpuPsyqQueueBinding *binding)
{
    uint32 addresses[6];
    uint32 index;

    if (!binding)
        return 0;
    if (binding->pointer_segment != 0u && binding->pointer_segment != 0x80000000u && binding->pointer_segment != 0xA0000000u)
        return 0;
    addresses[0] = binding->last_callback;
    addresses[1] = binding->last_argument;
    addresses[2] = binding->last_aux;
    addresses[3] = binding->alarm_deadline;
    addresses[4] = binding->alarm_active;
    addresses[5] = binding->frame_counter;
    for (index = 0u; index < 6u; ++index)
    {
        uint32 physical = addresses[index] & 0x1FFFFFFFu;

        if (addresses[index] == 0u && index >= 3u)
            continue;
        if ((addresses[index] >> 29 != 0u && addresses[index] >> 29 != 4u && addresses[index] >> 29 != 5u) || (physical & 3u) != 0u || physical > PSX_DRAM_SIZE - 4u)
            return 0;
    }
    if ((binding->alarm_deadline == 0u) != (binding->alarm_active == 0u) || (binding->alarm_deadline == 0u) != (binding->frame_counter == 0u))
        return 0;
    psyq_queue_binding = *binding;
    psyq_queue_bound = 1;
    return 1;
}

static void gpu_observe_image(const PSX_RECT *rectangle, const uint32 *pixels, sint32 load)
{
    uint32 command, index, count, words, remainder, address = 0u;
    if (!transfer_observer)
        return;
    if (!psyq_bound || !rectangle || !pixels || rectangle->w <= 0 || rectangle->h <= 0)
        goto unsupported;
    count = (uint32)rectangle->w * (uint32)rectangle->h;
    words = (count + 1u) / 2u;
    remainder = words & 15u;
    if (rectangle->w > GPU_VRAM_WIDTH || rectangle->h > GPU_VRAM_HEIGHT || (!load && ((count & 1u) || count >= 32u)))
        goto unsupported;
    // Audit the payload boundary before exposing any part of a block upload
    if (load && words >= 16u && (!gpu_guest_address(pixels, &address) || (address & 3u) || words > PSX_DRAM_SIZE / 4u || address > PSX_DRAM_SIZE - words * 4u))
        goto unsupported;
    command = 0x04000000u;
    transfer_observer(transfer_observer_context, 1u, 4u, &command, 1u);
    command = 0x01000000u;
    transfer_observer(transfer_observer_context, 0u, 0u, &command, 1u);
    command = load ? 0xa0000000u : 0xc0000000u;
    transfer_observer(transfer_observer_context, 0u, 0u, &command, 1u);
    command = (uint16)rectangle->x | ((uint32)(uint16)rectangle->y << 16);
    transfer_observer(transfer_observer_context, 0u, 0u, &command, 1u);
    command = (uint16)rectangle->w | ((uint32)(uint16)rectangle->h << 16);
    transfer_observer(transfer_observer_context, 0u, 0u, &command, 1u);
    if (load)
    {
        for (index = 0u; index < remainder; ++index)
            transfer_observer(transfer_observer_context, 0u, 0u, pixels + index, 1u);
        if (words >= 16u)
        {
            command = 0x04000002u;
            transfer_observer(transfer_observer_context, 1u, 4u, &command, 1u);
            for (index = remainder; index < words; index += 16u)
                transfer_observer(transfer_observer_context, 2u, address + index * 4u, pixels + index, 16u);
        }
    }
    return;
unsupported:
    gpu_unobserved_transfer();
}

sint32 gpu_read_tim_block_header(const uint8 *src, size_t size, PSX_RECT *rect, size_t *block_size)
{
    uint32 length;
    PSX_RECT decoded;
    if (!src || !rect || !block_size || size < 12u)
        return 0;
    memcpy(&length, src, sizeof(length));
    memcpy(&decoded.x, src + 4u, sizeof(decoded.x));
    memcpy(&decoded.y, src + 6u, sizeof(decoded.y));
    memcpy(&decoded.w, src + 8u, sizeof(decoded.w));
    memcpy(&decoded.h, src + 10u, sizeof(decoded.h));
    *rect = decoded;
    *block_size = length;
    return 1;
}

static sint32 gpu_decode_tim_block(const uint8 *src, size_t size, PSX_RECT *rect, const uint8 **pixels, size_t *block_size)
{
    size_t payload_size;
    if (!gpu_read_tim_block_header(src, size, rect, block_size))
        return 0;
    if (rect->w < 0 || rect->h < 0)
        return 0;
    payload_size = (size_t)rect->w * (size_t)rect->h * 2u;
    if (payload_size > size - 12u)
        return 0;
    *pixels = src + 12u;
    return 1;
}

sint32 gpu_decode_tim_body(const void *src, size_t size, GpuTimImage *image)
{
    uint32 wire_word_2;
    const uint8 *bytes = (const uint8 *)src;
    GpuTimImage decoded = {0};
    size_t off = 4u;
    size_t block_size;

    if (!bytes || !image || size < 4u)
        return 0;
    decoded.mode = (memcpy(&wire_word_2, bytes, sizeof(wire_word_2)), wire_word_2);
    if (decoded.mode & ~0x0Bu)
        return 0;
    if (decoded.mode & 8u)
    {
        size_t clut_size;

        if (!gpu_decode_tim_block(bytes + off, size - off, &decoded.clut, &decoded.clut_data, &block_size))
            return 0;
        clut_size = (size_t)decoded.clut.w * (size_t)decoded.clut.h * 2u;
        if (block_size < 12u || block_size > size - off || clut_size > block_size - 12u || (block_size & 3u))
            return 0;
        off += block_size;
    }
    if (!gpu_decode_tim_block(bytes + off, size - off, &decoded.pixels, &decoded.pixel_data, &block_size))
        return 0;
    *image = decoded;
    return 1;
}

sint32 gpu_read_tim_body(const void *src, size_t size, GpuTimImage *image)
{
    uint32 mode;
    const uint8 *bytes = (const uint8 *)src;
    GpuTimImage decoded = {0};
    size_t off = 4u;
    size_t block_size;
    if (!bytes || !image || size < 4u)
        return 0;
    memcpy(&mode, bytes, sizeof(mode));
    decoded.mode = mode;
    if (mode & 8u)
    {
        if (!gpu_read_tim_block_header(bytes + off, size - off, &decoded.clut, &block_size))
            return 0;
        decoded.clut_data = bytes + off + 12u;
        block_size &= ~(size_t)3u;
        if (block_size > size - off)
            return 0;
        off += block_size;
    }
    if (!gpu_read_tim_block_header(bytes + off, size - off, &decoded.pixels, &block_size))
        return 0;
    decoded.pixel_data = bytes + off + 12u;
    *image = decoded;
    return 1;
}

static sint32 gpu_load_image_data(const PSX_RECT *rectangle, const uint32 *pixels)
{
    gpu_render_list_invalidate();
    XportDeviceOperation operation = {0};
    XportDeviceRegion source_region = XPORT_DEVICE_REGION_NONE;
    uint32 source_offset = 0u;
    gpu_observe_image(rectangle, pixels, 1);
    const uint16 *source = (const uint16 *)pixels;
    sint32 row;
    sint32 column;
    if (!rectangle || !source || rectangle->w < 0 || rectangle->h < 0)
        return -1;
    gpu_vram_access(NULL, rectangle);
    if (psyq_queue_bound)
    {
        uint32 rectangle_address;
        uint32 pixel_address;

        if (gpu_guest_address(rectangle, &rectangle_address) && gpu_guest_address(pixels, &pixel_address))
            gpu_publish_psyq_queue(psyq_queue_binding.load_image_callback, rectangle_address, pixel_address);
    }
    if (xport_device_trace_enabled())
    {
        source_region = gpu_trace_pointer(source, (size_t)rectangle->w * (size_t)rectangle->h * 2u, &source_offset);
        xport_device_trace_begin(&operation, 0u, XPORT_DEVICE_GPU, XPORT_DEVICE_VRAM_UPLOAD, XPORT_DEVICE_DIRECTION_TO_DEVICE, 2u, 0xa0u);
        xport_device_trace_stage(&operation, XPORT_DEVICE_SUBMIT, XPORT_DEVICE_EVIDENCE_EXACT, source_region, source_offset, XPORT_DEVICE_REGION_VRAM, (uint32)(gpu_wrap_y(rectangle->y) * GPU_VRAM_WIDTH + gpu_wrap_x(rectangle->x)) * 2u, (uint32)rectangle->w * (uint32)rectangle->h * 2u, 0xffffffffu);
    }
    gpu_vram_invalidate_rows(rectangle->y, rectangle->h);
    for (row = 0; row < rectangle->h; ++row)
    {
        for (column = 0; column < rectangle->w; ++column)
            VRAM[gpu_wrap_y(rectangle->y + row) * GPU_VRAM_WIDTH + gpu_wrap_x(rectangle->x + column)] = source[row * rectangle->w + column];
        gpu_trace_vram_row(&operation, source_region, source_offset + (uint32)(row * rectangle->w * 2), rectangle->x, rectangle->y + row, rectangle->w);
    }
    if (operation.active)
    {
        xport_device_trace_stage(&operation, XPORT_DEVICE_RASTER_COMPLETE, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_NONE, 0u, XPORT_DEVICE_REGION_VRAM, 0u, 0u, 0u);
        xport_device_trace_complete(&operation, 1);
    }
    return 0;
}

sint32 LoadImagePSX(PSX_RECT *rectangle, uint32 *pixels)
{
    return gpu_load_image_data(rectangle, pixels);
}

sint32 gpu_load_image_span(const PSX_RECT *rectangle, const void *pixels, size_t bytes)
{
    size_t required, aligned_bytes;
    uint32 *aligned;
    sint32 result;
    if (!rectangle || !pixels || rectangle->w < 0 || rectangle->h < 0)
        return -1;
    required = (size_t)rectangle->w * (size_t)rectangle->h * 2u;
    if (required > bytes)
        return -1;
    aligned_bytes = (required + 3u) & ~(size_t)3u;
    if (((uintptr)pixels & 3u) == 0u && aligned_bytes <= bytes)
        return gpu_load_image_data(rectangle, (const uint32 *)pixels);
    aligned = (uint32 *)calloc(1u, aligned_bytes != 0u ? aligned_bytes : 4u);
    if (!aligned)
        return -1;
    memcpy(aligned, pixels, required);
    result = gpu_load_image_data(rectangle, aligned);
    free(aligned);
    return result;
}

sint32 StoreImage(PSX_RECT *rectangle, uint32 *pixels)
{
    gpu_render_list_flush_suspended();
    gpu_observe_image(rectangle, pixels, 0);
    sint32 row;
    sint32 column;
    uint16 *destination = (uint16 *)pixels;
    if (!rectangle || !destination || rectangle->w < 0 || rectangle->h < 0)
        return -1;
    gpu_vram_access(rectangle, NULL);
    gpu_vram_invalidate();
    for (row = 0; row < rectangle->h; ++row)
        for (column = 0; column < rectangle->w; ++column)
            destination[row * rectangle->w + column] = VRAM[gpu_wrap_y(rectangle->y + row) * GPU_VRAM_WIDTH + gpu_wrap_x(rectangle->x + column)];
    return 0;
}

static uint32 move_image_packet;

static void gpu_vram_copy(PSX_RECT *rectangle, sint32 x, sint32 y, XportDeviceOperation *trace)
{
    uint16 row_pixels[GPU_VRAM_WIDTH];
    sint32 first, last, step, row, column;
    PSX_RECT write = {(sint16)gpu_wrap_x(x), (sint16)gpu_wrap_y(y), rectangle->w, rectangle->h};
    gpu_vram_access(rectangle, &write);
    gpu_vram_invalidate_rows(y, rectangle->h);
    first = y > rectangle->y ? rectangle->h - 1 : 0;
    last = y > rectangle->y ? -1 : rectangle->h;
    step = y > rectangle->y ? -1 : 1;
    for (row = first; row != last; row += step)
    {
        for (column = 0; column < rectangle->w; ++column)
            row_pixels[column] = VRAM[gpu_wrap_y(rectangle->y + row) * GPU_VRAM_WIDTH + gpu_wrap_x(rectangle->x + column)];
        for (column = 0; column < rectangle->w; ++column)
            VRAM[gpu_wrap_y(y + row) * GPU_VRAM_WIDTH + gpu_wrap_x(x + column)] = row_pixels[column];
        gpu_trace_vram_row(trace, XPORT_DEVICE_REGION_VRAM, (uint32)(gpu_wrap_y(rectangle->y + row) * GPU_VRAM_WIDTH + gpu_wrap_x(rectangle->x)) * 2u, x, y + row, rectangle->w);
    }
    if (trace->active)
    {
        xport_device_trace_stage(trace, XPORT_DEVICE_RASTER_COMPLETE, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_NONE, 0u, XPORT_DEVICE_REGION_VRAM, 0u, 0u, 0u);
        xport_device_trace_complete(trace, 1);
    }
}

sint32 MoveImage(PSX_RECT *rectangle, sint32 x, sint32 y)
{
    gpu_render_list_invalidate();
    XportDeviceOperation operation = {0};
    if (!rectangle || rectangle->w < 0 || rectangle->w > GPU_VRAM_WIDTH || rectangle->h < 0)
        return -1;
    gpu_publish_psyq_queue(psyq_queue_binding.move_image_callback, move_image_packet, 0u);
    if (move_image_packet)
    {
        uint32 *packet = (uint32 *)psx_addr(move_image_packet, 20u);

        packet[0] = 0x04FFFFFFu;
        packet[1] = 0x80000000u;
        packet[2] = (uint16)rectangle->x | ((uint32)(uint16)rectangle->y << 16);
        packet[3] = (uint16)x | ((uint32)(uint16)y << 16);
        packet[4] = (uint16)rectangle->w | ((uint32)(uint16)rectangle->h << 16);
        if (transfer_observer)
        {
            gpu_observe_dma_direction();
            gpu_observe_ot(move_image_packet, packet, 0);
        }
        else
            gpu_unobserved_transfer();
    }
    else
        gpu_unobserved_transfer();
    if (xport_device_trace_enabled())
    {
        xport_device_trace_begin(&operation, 0u, XPORT_DEVICE_GPU, XPORT_DEVICE_VRAM_COPY, XPORT_DEVICE_DIRECTION_INTERNAL, 2u, 0x80u);
        xport_device_trace_stage(&operation, XPORT_DEVICE_SUBMIT, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_VRAM, (uint32)(gpu_wrap_y(rectangle->y) * GPU_VRAM_WIDTH + gpu_wrap_x(rectangle->x)) * 2u, XPORT_DEVICE_REGION_VRAM, (uint32)(gpu_wrap_y(y) * GPU_VRAM_WIDTH + gpu_wrap_x(x)) * 2u, (uint32)rectangle->w * (uint32)rectangle->h * 2u, 0xffffffffu);
    }
    gpu_vram_copy(rectangle, x, y, &operation);
    return 0;
}

sint32 gpu_bind_move_image(uint32 packet)
{
    uint32 physical = packet & 0x1FFFFFFFu;

    if ((packet >> 29 != 0u && packet >> 29 != 4u && packet >> 29 != 5u) || (physical & 3u) || physical > PSX_DRAM_SIZE - 20u)
        return 0;
    move_image_packet = physical;
    return 1;
}

static uint32 clear_image_packet;
static uint32 clear_image_dimensions;
static uint16 active_draw_flags;

sint32 gpu_bind_clear_image(uint32 packet, uint32 dimensions)
{
    uint32 physical = packet & 0x1fffffffu;
    uint32 limits = dimensions & 0x1fffffffu;
    if ((packet >> 29 != 0u && packet >> 29 != 4u && packet >> 29 != 5u) || (dimensions >> 29 != 0u && dimensions >> 29 != 4u && dimensions >> 29 != 5u) || (physical & 3u) || physical > PSX_DRAM_SIZE - 52u || (limits & 1u) || limits > PSX_DRAM_SIZE - 4u)
        return 0;
    clear_image_packet = physical;
    clear_image_dimensions = limits;
    return 1;
}

sint32 ClearImage(PSX_RECT *rectangle, uint8 red, uint8 green, uint8 blue)
{
    gpu_render_list_invalidate();
    XportDeviceOperation operation = {0};
    sint32 row;
    sint32 column;
    uint16 color = (uint16)((red >> 3) | ((green >> 3) << 5) | ((blue >> 3) << 10));
    if (clear_image_packet && rectangle)
    {
        GpuRasterState state;
        uint32 *packet = (uint32 *)psx_addr(clear_image_packet, 52u);
        const sint16 *limits = (const sint16 *)psx_addr(clear_image_dimensions, 4u);
        uint32 rgb = red | ((uint32)green << 8) | ((uint32)blue << 16);
        uint32 xy, size, mode;
        if (limits[0] <= 0 || limits[1] <= 0)
        {
            gpu_unobserved_transfer();
            return -1;
        }
        rectangle->w = rectangle->w < 0 ? 0 : rectangle->w >= limits[0] ? limits[0] - 1 : rectangle->w;
        rectangle->h = rectangle->h < 0 ? 0 : rectangle->h >= limits[1] ? limits[1] - 1 : rectangle->h;
        xy = (uint16)rectangle->x | ((uint32)(uint16)rectangle->y << 16);
        size = (uint16)rectangle->w | ((uint32)(uint16)rectangle->h << 16);
        gpu_export_raster(&state);
        mode = 0xe1000000u | ((state.draw_mode | active_draw_flags) & (GPU_TEXTURE_PAGE_MASK | 0x600u));
        if (((rectangle->x | rectangle->w) & 63) == 0)
        {
            packet[0] = 0x05ffffffu;
            packet[1] = 0xe6000000u;
            packet[2] = mode;
            packet[3] = 0x02000000u | rgb;
            packet[4] = xy;
            packet[5] = size;
        }
        else
        {
            uint32 command;
            packet[0] = 0x08000000u | (clear_image_packet + 36u);
            packet[1] = 0xe3000000u;
            packet[2] = 0xe4ffffffu;
            packet[3] = 0xe5000000u;
            packet[4] = 0xe6000000u;
            packet[5] = mode;
            packet[6] = 0x60000000u | rgb;
            packet[7] = xy;
            packet[8] = size;
            packet[9] = 0x03ffffffu;
            packet[10] = 0xe3000000u | state.area[0] | (state.area[1] << 10);
            packet[11] = 0xe4000000u | state.area[2] | (state.area[3] << 10);
            packet[12] = 0xe5000000u | ((uint32)state.offset[0] & 0x7ffu) | (((uint32)state.offset[1] & 0x7ffu) << 11);
            if (transfer_observer)
                for (command = 0x10000003u; command <= 0x10000005u; ++command)
                    transfer_observer(transfer_observer_context, 1u, 4u, &command, 1u);
        }
        gpu_observe_dma_direction();
        gpu_observe_ot(clear_image_packet, packet, 0);
        if (packet[0] >> 24 == 8u)
            gpu_observe_ot(clear_image_packet + 36u, packet + 9, 0);
    }
    else
        gpu_unobserved_transfer();
    if (!rectangle || rectangle->w < 0 || rectangle->h < 0)
        return -1;
    gpu_vram_access(NULL, rectangle);
    if (xport_device_trace_enabled())
    {
        xport_device_trace_begin(&operation, 0u, XPORT_DEVICE_GPU, XPORT_DEVICE_VRAM_FILL, XPORT_DEVICE_DIRECTION_INTERNAL, 2u, 0x02u);
        xport_device_trace_stage(&operation, XPORT_DEVICE_SUBMIT, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_NONE, 0u, XPORT_DEVICE_REGION_VRAM, (uint32)(gpu_wrap_y(rectangle->y) * GPU_VRAM_WIDTH + gpu_wrap_x(rectangle->x)) * 2u, (uint32)rectangle->w * (uint32)rectangle->h * 2u, 0xffffffffu);
    }
    gpu_vram_invalidate_rows(rectangle->y, rectangle->h);
    for (row = 0; row < rectangle->h; ++row)
    {
        for (column = 0; column < rectangle->w; ++column)
            VRAM[gpu_wrap_y(rectangle->y + row) * GPU_VRAM_WIDTH + gpu_wrap_x(rectangle->x + column)] = color;
        gpu_trace_vram_row(&operation, XPORT_DEVICE_REGION_NONE, 0u, rectangle->x, rectangle->y + row, rectangle->w);
    }
    if (operation.active)
    {
        xport_device_trace_stage(&operation, XPORT_DEVICE_RASTER_COMPLETE, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_NONE, 0u, XPORT_DEVICE_REGION_VRAM, 0u, 0u, 0u);
        xport_device_trace_complete(&operation, 1);
    }
    return 0;
}

static sint32 gpu_guest_address(const void *pointer, uint32 *address);

static sint32 gpu_native_low24_to_guest(uint32 link, uint32 *address)
{
    uintptr_t bases[2] = {(uintptr_t)DRAM, (uintptr_t)SCRATCHPAD};
    size_t sizes[2] = {sizeof(DRAM), sizeof(SCRATCHPAD)};
    uint32 guest_bases[2] = {0, 0x1f800000u};
    sint32 i;
    for (i = 0; i < 2; ++i)
    {
        uintptr_t segment = bases[i] & ~(uintptr_t)0x00ffffffu;
        sint32 adjustment;
        for (adjustment = -1; adjustment <= 1; ++adjustment)
        {
            uintptr_t candidate = segment + (intptr_t)adjustment * 0x01000000 + (link & 0x00fffffcu);
            if (candidate >= bases[i] && candidate - bases[i] < sizes[i])
            {
                *address = guest_bases[i] + (uint32)(candidate - bases[i]);
                return 1;
            }
        }
    }
    return 0;
}

void GsClearOt(uint32 offset, uint32 point, void *ordering_table)
{
    uint32 wire_word_3, wire_word_4, wire_word_6, wire_word_7, wire_word_8;
    uint8 *descriptor = (uint8 *)ordering_table;
    uint32 rank = (memcpy(&wire_word_3, descriptor, sizeof(wire_word_3)), wire_word_3);
    uint32 address, count, bytes;
    (wire_word_4 = (uint32)(offset & 0xFFFF), memcpy(descriptor + 8, &wire_word_4, sizeof(wire_word_4)));
    memcpy(&address, descriptor + 4, sizeof(address));
    (wire_word_6 = (uint32)(point & 0xFFFF), memcpy(descriptor + 12, &wire_word_6, sizeof(wire_word_6)));
    bytes = 4u << (rank & 31);
    count = 1u << ((memcpy(&wire_word_7, descriptor, sizeof(wire_word_7)), wire_word_7) & 31);
    (wire_word_8 = (uint32)(address + bytes - 4), memcpy(descriptor + 16, &wire_word_8, sizeof(wire_word_8)));
    memcpy(&address, descriptor + 4, sizeof(address));
    if (count > PSX_DRAM_SIZE / 4)
        abort();
    ClearOTagR((uint32 *)psx_addr(address, count * 4), (sint32)count);
}

static void gs_native_ot_require_span(const GsNativeOT *ot)
{
    uint32 link, *resolved;
    if (!ot || !ot->org || !ot->count || ot->count > PSX_DRAM_SIZE / 4u || ((uintptr)ot->org & 3u) || !gpu_packet_range_address(ot->org, &link) || gpu_packet_range_pointer(link, &resolved) < ot->count * 4u || resolved != ot->org)
        abort();
}

void GsClearOtNative(uint32 offset, uint32 point, GsNativeOT *ot)
{
    gs_native_ot_require_span(ot);
    if (!gpu_register_packet_range((void *)gpu_dma_nop_terminator, sizeof(gpu_dma_nop_terminator)))
        abort();
    ot->offset = offset & 0xFFFFu;
    ot->point = point & 0xFFFFu;
    ot->tag = ot->org + ot->count - 1u;
    ClearOTagR(ot->org, (sint32)ot->count);
    ot->org[0] = gpu_packet_link((uintptr)gpu_dma_nop_terminator);
}

GsNativeOT *GsSortOtNative(const GsNativeOT *source, GsNativeOT *destination)
{
    uint32 depth, terminal, visited = 0u;
    uint32 *last, *slot;
    gs_native_ot_require_span(source);
    gs_native_ot_require_span(destination);
    if (source->tag != source->org + source->count - 1u || !gpu_register_packet_range((void *)gpu_dma_nop_terminator, sizeof(gpu_dma_nop_terminator)))
        abort();
    depth = source->point - destination->offset;
    if (depth >= destination->count)
        abort();
    slot = destination->org + depth;
    terminal = gpu_packet_link((uintptr)gpu_dma_nop_terminator);
    last = source->org;
    for (;;)
    {
        uint32 link = *last & 0xFFFFFFu;
        uint32 available;
        if (link == terminal || link == 0xFFFFFFu)
            break;
        if ((link & 3u) || visited++ >= 65536u)
            abort();
        available = gpu_packet_range_pointer(link, &last);
        if (available)
        {
            if (available < sizeof(*last))
                abort();
        }
        else
        {
            if (link > PSX_DRAM_SIZE - sizeof(*last))
                abort();
            last = (uint32 *)psx_addr(link, sizeof(*last));
        }
    }
    // use the existing splice primitive and retain the destination length byte
    {
        uint32 length = *slot & 0xFF000000u;
        AddPrims(slot, source->tag, last);
        *slot = (*slot & 0xFFFFFFu) | length;
    }
    return destination;
}

uint32 *ClearOTagR(uint32 *ot, sint32 count)
{
    sint32 index;
    uint32 address;
    if (!gpu_packet_range_address(ot, &address) && !gpu_guest_address(ot, &address))
#if defined(AP_X64)
        abort();
#else
        address = (uint32)(intptr)ot;
#endif
    if (count <= 0)
        return ot;
    (*(ot) = 0x00ffffffu);
    for (index = 1; index < count; ++index)
        (*(ot + index) = (address + (uint32)(index - 1) * 4u) & 0x00ffffffu);
    return ot;
}

uint32 *ClearOTag(uint32 *ot, sint32 count)
{
    sint32 index;
    uint32 address;
    if (!gpu_packet_range_address(ot, &address) && !gpu_guest_address(ot, &address))
#if defined(AP_X64)
        abort();
#else
        address = (uint32)(intptr)ot;
#endif
    if (count <= 0)
        return ot;
    for (index = 0; index + 1 < count; ++index)
        (*(ot + index) = (address + (uint32)(index + 1) * 4u) & 0x00ffffffu);
    (*(ot + count - 1) = 0x00ffffffu);
    return ot;
}

void AddPrim(void *ot, void *prim)
{
    uint32 *ot_tag = (uint32 *)ot;
    uint32 *prim_tag = (uint32 *)prim;
    uint32 address;
    uint32 prim_value;
    uint32 ot_value;

    if (!gpu_packet_range_address(prim, &address) && !gpu_guest_address(prim, &address))
#if defined(AP_X64)
        abort();
#else
        address = (uint32)(intptr)prim;
#endif
    prim_value = *prim_tag;
    ot_value = *ot_tag;
    *prim_tag = (prim_value & 0xff000000u) | (ot_value & 0x00ffffffu);
    ot_value = *ot_tag;
    *ot_tag = (ot_value & 0xff000000u) | (address & 0x00ffffffu);
}

void AddPrims(void *ot, void *first, void *last)
{
    uint32 *ot_tag = (uint32 *)ot;
    uint32 *last_tag = (uint32 *)last;
    uint32 address;
    if (!gpu_packet_range_address(first, &address) && !gpu_guest_address(first, &address))
#if defined(AP_X64)
        abort();
#else
        address = (uint32)(intptr)first;
#endif
    *last_tag = (*last_tag & 0xff000000u) | (*ot_tag & 0x00ffffffu);
    *ot_tag = address & 0x00ffffffu;
}

uint16 GetTPage(sint32 depth, sint32 abr, sint32 x, sint32 y)
{
    return (uint16)(((depth & 3) << 7) | ((abr & 3) << 5) | ((y & 0x100) >> 4) | ((x & 0x3ff) >> 6) | ((y & 0x200) << 2));
}

uint16 GetClut(sint32 x, sint32 y)
{
    return (uint16)(((uint32)y << 6u) | (((uint32)x >> 4u) & 0x3Fu));
}

uint16 LoadTPage(uint32 *pixels, sint32 depth, sint32 abr, sint32 x, sint32 y, sint32 width, sint32 height)
{
    PSX_RECT rectangle;
    rectangle.x = (sint16)x;
    rectangle.y = (sint16)y;
    rectangle.w = (sint16)(depth == 0 ? width / 4 : depth == 1 ? width / 2 : width);
    rectangle.h = (sint16)height;
    LoadImagePSX(&rectangle, pixels);
    return GetTPage(depth, abr, x, y);
}

uint16 LoadClut(uint32 *pixels, sint32 x, sint32 y)
{
    PSX_RECT rectangle;
    rectangle.x = (sint16)x;
    rectangle.y = (sint16)y;
    rectangle.w = 16;
    rectangle.h = 1;
    if (LoadImagePSX(&rectangle, pixels) < 0)
        return 0;
    return GetClut(x, y);
}

sint32 gpu_load_clut(uint32 source, sint32 x, sint32 y)
{
    return gpu_load_rect(source, (sint16)x, (sint16)y, 256, 1);
}

typedef struct
{
    sint32 x, y, u, v;
} RV;

typedef struct
{
    sint32 x, y, u, v, r, g, b;
} ScanVertex;

static uint32 present_pixels[GPU_DISPLAY_MAX_WIDTH * GPU_DISPLAY_MAX_HEIGHT];

typedef struct GpuPortState
{
    uint32 packet[256], count, needed, polyline;
    uint32 direction, disabled, irq, mask, latch;
    uint32 x, y, width, height, cursor, transfer;
    uint32 horizontal_range;
    XportDeviceOperation upload;
} GpuPortState;

static GpuPortState gpu_port = {{0}, 0, 0, 0, 0, 1};

static uint16 active_tpage;

void gpu_set_polygon_tpage(uint16 page)
{
    active_tpage = (uint16)((active_tpage & ~0x09ffu) | (page & 0x09ffu));
}

static uint32 texture_window;
static uint32 display_state;
sint32 graph_debug_level;
GpuGraphControl gpu_graph_control;
static sint32 display_x;
static sint32 display_y;
static sint32 display_width = 320;
static sint32 display_height = 240;
static sint32 display_offset_x;
static sint32 display_offset_y;
static uint32 gpu_raster_pixel(sint32 x, sint32 y);
#if !defined(NDEBUG)
static uint32 gpu_debug_packet_address;
static uint32 gpu_debug_packet_tag;
#endif

static sint32 gpu_guest_address(const void *pointer, uint32 *address)
{
    uintptr_t value = (uintptr_t)pointer;
    uintptr_t base = (uintptr_t)DRAM;
    if (value >= base && value - base < sizeof(DRAM))
    {
        *address = (uint32)(value - base);
        return 1;
    }
    base = (uintptr_t)SCRATCHPAD;
    if (value >= base && value - base < sizeof(SCRATCHPAD))
    {
        *address = 0x1f800000u + (uint32)(value - base);
        return 1;
    }
    return 0;
}

uint32 gpu_packet_link(uintptr_t value)
{
    uint32 address;
    if (gpu_packet_range_address((const void *)value, &address) || gpu_guest_address((const void *)value, &address))
        return address & 0x00ffffffu;
#if defined(AP_X64)
    // Numeric guest links and the chain terminator do not contain host pointers
    if (value > UINT32_MAX || (value > 0x00ffffffu && value != UINT32_MAX && (value & 0xff000000u) != 0x80000000u && (value & 0xff000000u) != 0xa0000000u && (value & 0xfffffc00u) != 0x1f800000u))
        abort();
#endif
    return (uint32)value & 0x00ffffffu;
}

static uint32 gpu_u32(uint32 address)
{
    return *(uint32 *)psx_addr(address, 4);
}

static sint32 gpu_queue_range(uint32 address, uint32 bytes)
{
    uint32 segment = address & 0xe0000000u;
    uint32 physical = address & 0x1fffffffu;
    return (segment == 0 || segment == 0x80000000u || segment == 0xa0000000u) && !(physical & 3u) && bytes <= PSX_DRAM_SIZE && physical <= PSX_DRAM_SIZE - bytes;
}

static sint32 gpu_timeout_valid(const GpuPsyqTimeout *binding)
{
    if (!binding || !gpu_queue_range(binding->vblank_counter, 4u) || !gpu_queue_range(binding->deadline, 4u) || !gpu_queue_range(binding->polls, 4u))
        return 0;
    return ((binding->vblank_counter ^ binding->deadline) & 0x1fffffffu) && ((binding->vblank_counter ^ binding->polls) & 0x1fffffffu) && ((binding->deadline ^ binding->polls) & 0x1fffffffu);
}

sint32 gpu_psyq_timeout_begin(const GpuPsyqTimeout *binding)
{
    if (!gpu_timeout_valid(binding))
        return -1;
    *(uint32 *)psx_addr(binding->deadline, 4) = gpu_u32(binding->vblank_counter) + 240u;
    *(uint32 *)psx_addr(binding->polls, 4) = 0;
    return 1;
}

sint32 gpu_psyq_timeout_check(const GpuPsyqTimeout *binding)
{
    uint32 polls;
    if (!gpu_timeout_valid(binding))
        return -1;
    if ((gpu_u32(binding->deadline) ^ 0x80000000u) < (gpu_u32(binding->vblank_counter) ^ 0x80000000u))
        return 0;
    polls = gpu_u32(binding->polls);
    *(uint32 *)psx_addr(binding->polls, 4) = polls + 1u;
    return (polls ^ 0x80000000u) <= (0xf0000u ^ 0x80000000u);
}

sint32 gpu_bind_sync_timeout(const GpuPsyqTimeout *binding)
{
    uint32 addresses[3], index;
    if (sync_running)
    {
        sync_failed = 1;
        return 0;
    }
    if (binding && (!sync_sample || !gpu_timeout_valid(binding)))
        return 0;
    if (binding)
    {
        addresses[0] = binding->vblank_counter;
        addresses[1] = binding->deadline;
        addresses[2] = binding->polls;
        for (index = 0; index < 3u; ++index)
            if (!((addresses[index] ^ sync_head) & 0x1fffffffu) || !((addresses[index] ^ sync_tail) & 0x1fffffffu))
                return 0;
        sync_timeout = *binding;
    }
    sync_timeout_bound = binding != NULL;
    return 1;
}

static sint32 gpu_queue_valid(const GpuPsyqQueue *queue)
{
    uint32 addresses[4], lengths[4] = {64u * 96u, 4u, 4u, 12u}, i, j;
    if (!queue)
        return 0;
    addresses[0] = queue->entries;
    addresses[1] = queue->head;
    addresses[2] = queue->tail;
    addresses[3] = queue->last_command;
    for (i = 0; i < 4; ++i)
    {
        if (!gpu_queue_range(addresses[i], lengths[i]))
            return 0;
        addresses[i] &= 0x1fffffffu;
        for (j = 0; j < i; ++j)
            if (addresses[i] < addresses[j] + lengths[j] && addresses[j] < addresses[i] + lengths[i])
                return 0;
    }
    return gpu_u32(queue->head) < 64u && gpu_u32(queue->tail) < 64u;
}

sint32 gpu_psyq_queue_store(const GpuPsyqQueue *queue, const GpuPsyqCommand *command, sint32 copy_bytes)
{
    GpuPsyqCommand saved;
    uint32 head, entry, argument, index;
    if (!command || !gpu_queue_valid(queue) || copy_bytes < 0 || copy_bytes > 84)
        return -1;
    saved = *command;
    command = &saved;
    if (copy_bytes && !gpu_queue_range(command->argument, (uint32)copy_bytes & ~3u))
        return -1;
    head = gpu_u32(queue->head);
    if (((head + 1u) & 63u) == gpu_u32(queue->tail))
        return 0;
    entry = queue->entries + head * 96u;
    argument = command->argument;
    if (copy_bytes)
    {
        argument = entry + 12u;
        for (index = 0; index < (uint32)copy_bytes / 4u; ++index)
            *(uint32 *)psx_addr(argument + index * 4u, 4) = gpu_u32(command->argument + index * 4u);
    }
    *(uint32 *)psx_addr(entry + 4u, 4) = argument;
    *(uint32 *)psx_addr(entry + 8u, 4) = command->extra;
    *(uint32 *)psx_addr(entry, 4) = command->function;
    *(uint32 *)psx_addr(queue->head, 4) = (head + 1u) & 63u;
    return 1;
}

sint32 gpu_psyq_queue_peek(const GpuPsyqQueue *queue, GpuPsyqCommand *command)
{
    uint32 entry;
    if (!command || !gpu_queue_valid(queue))
        return -1;
    if (gpu_u32(queue->head) == gpu_u32(queue->tail))
        return 0;
    entry = queue->entries + gpu_u32(queue->tail) * 96u;
    command->function = gpu_u32(entry);
    command->argument = gpu_u32(entry + 4u);
    command->extra = gpu_u32(entry + 8u);
    return 1;
}

sint32 gpu_psyq_queue_retire(const GpuPsyqQueue *queue)
{
    GpuPsyqCommand command;
    sint32 result = gpu_psyq_queue_peek(queue, &command);
    if (result != 1)
        return result;
    *(uint32 *)psx_addr(queue->last_command, 4) = command.function;
    *(uint32 *)psx_addr(queue->last_command + 4u, 4) = command.argument;
    *(uint32 *)psx_addr(queue->last_command + 8u, 4) = command.extra;
    *(uint32 *)psx_addr(queue->tail, 4) = (gpu_u32(queue->tail) + 1u) & 63u;
    return 1;
}

static sint32 gpu_queue_driver_valid(const GpuPsyqQueueDriver *driver)
{
    uint32 addresses[7], sizes[7] = {6144u, 4u, 4u, 12u, 4u, 4u, 4u}, i, j;
    if (!driver || !gpu_queue_valid(&driver->queue) || !driver->sample || !driver->wait || !driver->critical || !driver->dma_callback || !driver->dispatch || !driver->complete || !driver->budget || !gpu_queue_range(driver->active, 4u) || !gpu_queue_range(driver->completion, 4u) || !gpu_queue_range(driver->saved_interrupt_mask, 4u))
        return 0;
    addresses[0] = driver->queue.entries & 0x1fffffffu;
    addresses[1] = driver->queue.head & 0x1fffffffu;
    addresses[2] = driver->queue.tail & 0x1fffffffu;
    addresses[3] = driver->queue.last_command & 0x1fffffffu;
    addresses[4] = driver->active & 0x1fffffffu;
    addresses[5] = driver->completion & 0x1fffffffu;
    addresses[6] = driver->saved_interrupt_mask & 0x1fffffffu;
    for (i = 4; i < 7; ++i)
        for (j = 0; j < i; ++j)
            if (addresses[i] < addresses[j] + sizes[j] && addresses[j] < addresses[i] + sizes[i])
                return 0;
    return 1;
}

sint32 gpu_psyq_queue_pump(const GpuPsyqQueueDriver *driver)
{
    static sint32 running, failed;
    uint32 dma, status, previous, ignored, remaining;
    sint32 locked = 0, result = -1;
    GpuPsyqCommand command;
    if (running)
    {
        failed = 1;
        return -1;
    }
    if (!gpu_queue_driver_valid(driver))
        return -1;
    running = 1;
    failed = 0;
    remaining = driver->budget;
    if (driver->sample(driver->context, &dma, &status) != 1 || failed)
        goto queue_done;
    if (dma & 0x01000000u)
    {
        result = 1;
        goto queue_done;
    }
    if (driver->critical(driver->context, 0, &previous) != 1)
        goto queue_done;
    locked = 1;
    *(uint32 *)psx_addr(driver->saved_interrupt_mask, 4) = previous;
    if (failed)
        goto queue_done;
    while (gpu_u32(driver->queue.head) != gpu_u32(driver->queue.tail))
    {
        if (!remaining-- || !gpu_queue_valid(&driver->queue) || driver->sample(driver->context, &dma, &status) != 1 || failed)
            goto queue_done;
        if (dma & 0x01000000u)
            break;
        if (((gpu_u32(driver->queue.tail) + 1u) & 63u) == gpu_u32(driver->queue.head) && !gpu_u32(driver->completion) && (driver->dma_callback(driver->context, 0) != 1 || failed))
            goto queue_done;
        for (;;)
        {
            if (driver->sample(driver->context, &dma, &status) != 1 || failed)
                goto queue_done;
            if (status & 0x04000000u)
                break;
            if (!remaining-- || driver->wait(driver->context) != 1 || failed)
                goto queue_done;
        }
        if (gpu_psyq_queue_peek(&driver->queue, &command) != 1 || driver->dispatch(driver->context, &command) != 1 || failed || gpu_psyq_queue_retire(&driver->queue) != 1)
            goto queue_done;
    }
    if (driver->critical(driver->context, gpu_u32(driver->saved_interrupt_mask), &ignored) != 1 || failed)
        goto queue_done;
    locked = 0;
    if (gpu_u32(driver->queue.head) == gpu_u32(driver->queue.tail))
    {
        if (driver->sample(driver->context, &dma, &status) != 1 || failed)
            goto queue_done;
        if (!(dma & 0x01000000u) && gpu_u32(driver->active) && gpu_u32(driver->completion))
        {
            uint32 callback = gpu_u32(driver->completion);
            *(uint32 *)psx_addr(driver->active, 4) = 0;
            if (driver->complete(driver->context, callback) != 1 || failed)
                goto queue_done;
        }
    }
    if (gpu_queue_valid(&driver->queue))
        result = (sint32)((gpu_u32(driver->queue.head) - gpu_u32(driver->queue.tail)) & 63u);
queue_done:
    if (locked && driver->critical(driver->context, gpu_u32(driver->saved_interrupt_mask), &ignored) != 1)
        failed = 1;
    running = 0;
    return failed ? -1 : result;
}

sint32 gpu_psyq_queue_submit(const GpuPsyqSubmit *submit, const GpuPsyqCommand *command, sint32 copy_bytes)
{
    static sint32 running, failed;
    const GpuPsyqQueueDriver *driver;
    GpuPsyqCommand saved;
    uint32 dma, status, previous, ignored, remaining;
    uint32 addresses[9], sizes[9] = {6144u, 4u, 4u, 12u, 4u, 4u, 4u, 1u, 4u}, i, j;
    sint32 locked = 0, result = -1, direct;
    if (running)
    {
        failed = 1;
        return -1;
    }
    if (!submit || !command || !gpu_queue_driver_valid(submit->driver) || !submit->timeout_begin || !submit->timeout_check || !submit->pump_function || !gpu_queue_range(submit->enabled & ~3u, 4u) || !gpu_queue_range(submit->saved_interrupt_mask, 4u) || copy_bytes < 0 || copy_bytes > 84 || (copy_bytes && !gpu_queue_range(command->argument, (uint32)copy_bytes & ~3u)))
        return -1;
    driver = submit->driver;
    addresses[0] = driver->queue.entries & 0x1fffffffu;
    addresses[1] = driver->queue.head & 0x1fffffffu;
    addresses[2] = driver->queue.tail & 0x1fffffffu;
    addresses[3] = driver->queue.last_command & 0x1fffffffu;
    addresses[4] = driver->active & 0x1fffffffu;
    addresses[5] = driver->completion & 0x1fffffffu;
    addresses[6] = driver->saved_interrupt_mask & 0x1fffffffu;
    addresses[7] = submit->enabled & 0x1fffffffu;
    addresses[8] = submit->saved_interrupt_mask & 0x1fffffffu;
    for (i = 7; i < 9; ++i)
        for (j = 0; j < i; ++j)
            if (addresses[i] < addresses[j] + sizes[j] && addresses[j] < addresses[i] + sizes[i])
                return -1;
    saved = *command;
    running = 1;
    failed = 0;
    remaining = driver->budget;
    if (submit->timeout_begin(driver->context) != 1 || failed)
        goto submit_done;
    while (((gpu_u32(driver->queue.head) + 1u) & 63u) == gpu_u32(driver->queue.tail))
    {
        if (!remaining-- || submit->timeout_check(driver->context) != 1 || failed || gpu_psyq_queue_pump(driver) < 0)
            goto submit_done;
        if (((gpu_u32(driver->queue.head) + 1u) & 63u) == gpu_u32(driver->queue.tail) && (driver->wait(driver->context) != 1 || failed))
            goto submit_done;
    }
    if (driver->critical(driver->context, 0, &previous) != 1)
        goto submit_done;
    locked = 1;
    *(uint32 *)psx_addr(driver->active, 4) = 1;
    *(uint32 *)psx_addr(submit->saved_interrupt_mask, 4) = previous;
    if (failed)
        goto submit_done;
    direct = !*(uint8 *)psx_addr(submit->enabled, 1);
    if (!direct && gpu_u32(driver->queue.head) == gpu_u32(driver->queue.tail))
    {
        if (driver->sample(driver->context, &dma, &status) != 1 || failed)
            goto submit_done;
        direct = !(dma & 0x01000000u) && !gpu_u32(driver->completion);
    }
    if (direct)
    {
        for (;;)
        {
            if (driver->sample(driver->context, &dma, &status) != 1 || failed)
                goto submit_done;
            if (status & 0x04000000u)
                break;
            if (!remaining-- || driver->wait(driver->context) != 1 || failed)
                goto submit_done;
        }
        if (driver->dispatch(driver->context, &saved) != 1 || failed)
            goto submit_done;
        memcpy(psx_addr(driver->queue.last_command, 12), &saved, 12);
        result = 0;
    }
    else
    {
        if (driver->dma_callback(driver->context, submit->pump_function) != 1 || failed || gpu_psyq_queue_store(&driver->queue, &saved, copy_bytes) != 1)
            goto submit_done;
        result = 1;
    }
    if (driver->critical(driver->context, gpu_u32(submit->saved_interrupt_mask), &ignored) != 1 || failed)
    {
        result = -1;
        goto submit_done;
    }
    locked = 0;
    if (!direct)
    {
        result = gpu_psyq_queue_pump(driver);
        if (result >= 0 && gpu_queue_valid(&driver->queue))
            result = (sint32)((gpu_u32(driver->queue.head) - gpu_u32(driver->queue.tail)) & 63u);
        else
            result = -1;
    }
submit_done:
    if (locked && driver->critical(driver->context, gpu_u32(submit->saved_interrupt_mask), &ignored) != 1)
        failed = 1;
    running = 0;
    return failed ? -1 : result;
}

static sint16 gpu_s16(uint32 address)
{
    return *(sint16 *)psx_addr(address, 2);
}

static void gpu_w32(uint32 address, uint32 value)
{
    *(uint32 *)psx_addr(address, 4) = value;
}

static void gpu_w16(uint32 address, uint16 value)
{
    *(uint16 *)psx_addr(address, 2) = value;
}

static void gpu_w8(uint32 address, uint8 value)
{
    *(uint8 *)psx_addr(address, 1) = value;
}

/* Diagnostic policy only: keep GPU commands and VRAM transfers, omit host pixels.
 * VRAM/pixel verification must explicitly set the game-provided environment variables */
static sint32 raster_enabled(void)
{
    if (!frame_raster)
        return 0;
#if defined(_DEBUG)
    static sint32 force = -1;
    if (!xport_is_headless())
        return 1;
    if (force < 0)
    {
        const char *r = getenv("XPORT_RASTERIZE"), *v = getenv("XPORT_VERIFY_VRAM");
        force = (r && !strcmp(r, "1")) || (v && !strcmp(v, "1"));
    #ifndef NDEBUG
        printf("headless_rasterization %s\n", force ? "enabled" : "disabled");
    #endif
    }
    return force;
#else
    return !xport_is_headless();
#endif
}

static sint32 raster_clip_x0, raster_clip_y0, raster_clip_x1 = VRAM_W, raster_clip_y1 = VRAM_H, raster_offset_x, raster_offset_y;
static sint32 raster_surface_x, raster_surface_y;

static sint32 gpu_valid_raster(const GpuRasterState *state)
{
    return state && !(state->draw_mode & ~GPU_TEXTURE_PAGE_MASK) && !(state->draw_flags & ~0x1e00u) && state->texture_window <= 0xfffffu && state->area[0] < VRAM_W && state->area[2] < VRAM_W && state->area[1] < VRAM_H && state->area[3] < VRAM_H && state->offset[0] >= -1024 && state->offset[0] <= 1023 && state->offset[1] >= -1024 && state->offset[1] <= 1023;
}

static void gpu_apply_raster(const GpuRasterState *state)
{
    active_tpage = (uint16)state->draw_mode;
    active_draw_flags = (uint16)(state->draw_flags & 0x600u);
    gpu_port.mask = (state->draw_flags >> 11) & 3u;
    texture_window = state->texture_window;
    raster_surface_x = raster_surface_y = 0;
    raster_clip_x0 = (sint32)state->area[0];
    raster_clip_y0 = (sint32)state->area[1];
    raster_clip_x1 = (sint32)state->area[2] + 1;
    raster_clip_y1 = (sint32)state->area[3] + 1;
    raster_offset_x = state->offset[0];
    raster_offset_y = state->offset[1];
}

sint32 gpu_restore_raster(const GpuRasterState *state)
{
    if (!gpu_valid_raster(state))
        return 0;
    gpu_render_list_flush_suspended();
    gpu_apply_raster(state);
    return 1;
}

sint32 gpu_import_raster(const GpuRasterState *state, const void *vram, size_t bytes)
{
    if (!gpu_valid_raster(state) || !vram || bytes != sizeof(VRAM))
        return 0;
    gpu_render_list_flush_suspended();
    gpu_vram_access(NULL, NULL);
    gpu_vram_invalidate();
    memmove(VRAM, vram, sizeof(VRAM));
    gpu_apply_raster(state);
    return 1;
}

void gpu_export_raster(GpuRasterState *state)
{
    if (!state)
        return;
    state->draw_mode = active_tpage & GPU_TEXTURE_PAGE_MASK;
    state->draw_flags = active_draw_flags | (gpu_port.mask << 11);
    state->texture_window = texture_window;
    state->area[0] = (uint32)(raster_clip_x0 + raster_surface_x);
    state->area[1] = (uint32)(raster_clip_y0 + raster_surface_y);
    state->area[2] = (uint32)(raster_clip_x1 + raster_surface_x - 1);
    state->area[3] = (uint32)(raster_clip_y1 + raster_surface_y - 1);
    state->offset[0] = raster_offset_x + raster_surface_x;
    state->offset[1] = raster_offset_y + raster_surface_y;
}

static sint16 read_s16_le_at(const uint8 *p, sint32 o)
{
    return (sint16)((uint16)p[o] | (uint16)p[o + 1] << 8);
}

static void pxc(sint32 x, sint32 y, uint32 color)
{
    sint32 vram_x = x + raster_surface_x;
    sint32 vram_y = y + raster_surface_y;
    if (x >= raster_clip_x0 && x < raster_clip_x1 && y >= raster_clip_y0 && y < raster_clip_y1 && (uint32)vram_x < VRAM_W && (uint32)vram_y < VRAM_H && (!(gpu_port.mask & 2u) || !(VRAM[vram_y * VRAM_W + vram_x] & 0x8000u)))
        VRAM[vram_y * VRAM_W + vram_x] = (uint16)(((color >> 19) & 31u) | ((color >> 6) & 0x3e0u) | ((color << 7) & 0x7c00u) | ((color >> 16) & 0x8000u) | ((gpu_port.mask & 1u) << 15));
}

static uint32 rgb555(uint16 c)
{
    uint32 r = (c & 31) << 3, g = ((c >> 5) & 31) << 3, b = ((c >> 10) & 31) << 3;
    return (r | (r >> 5)) << 16 | (g | (g >> 5)) << 8 | (b | (b >> 5));
}

typedef struct GpuRenderTextures
{
    uint16 *indices, *words;
    uint32 count, capacity;
} GpuRenderTextures;

enum
{
    RENDER_TEXTURE_COLUMNS = GPU_VRAM_WIDTH / GPU_RENDER_TEXTURE_BLOCK,
    RENDER_TEXTURE_ROWS = GPU_VRAM_HEIGHT / GPU_RENDER_TEXTURE_BLOCK,
    RENDER_TEXTURE_WORDS = GPU_RENDER_TEXTURE_BLOCK * GPU_RENDER_TEXTURE_BLOCK
};

static const GpuRenderTextures *render_texture_source;

static uint16 gpu_render_texture_word(const GpuRenderTextures *textures, uint32 x, uint32 y)
{
    uint32 block = (y / GPU_RENDER_TEXTURE_BLOCK) * RENDER_TEXTURE_COLUMNS + x / GPU_RENDER_TEXTURE_BLOCK;
    uint32 index = textures->indices[block];
    if (index)
    {
        uint32 word = (y % GPU_RENDER_TEXTURE_BLOCK) * GPU_RENDER_TEXTURE_BLOCK + x % GPU_RENDER_TEXTURE_BLOCK;
        return textures->words[(index - 1) * RENDER_TEXTURE_WORDS + word];
    }
    return VRAM[y * VRAM_W + x];
}

static uint16 texel_indexed(sint32 u, sint32 v, uint16 tpage, uint16 clut, sint32 *transparent)
{
    uint32 mode = (tpage >> 7) & 3u;
    uint32 tx = (tpage & 15u) * 64u, ty = gpu_texture_page_y(tpage);
    uint32 cx = (clut & 63u) * 16u, cy = (clut >> 6) & 511u;
    uint32 mask_x = (texture_window & 31u) * 8u, mask_y = ((texture_window >> 5) & 31u) * 8u;
    uint32 offset_x = ((texture_window >> 10) & 31u) * 8u, offset_y = ((texture_window >> 15) & 31u) * 8u;
    uint32 x = (((uint32)u & ~mask_x) | (offset_x & mask_x)) & 255u;
    uint32 y = (((uint32)v & ~mask_y) | (offset_y & mask_y)) & 255u;
    uint32 shift = mode < 2u ? 2u - mode : 0u;
    uint32 word_x = (tx + (x >> shift)) & 1023u, word_y = (ty + y) & (GPU_VRAM_HEIGHT - 1u);
    const GpuRenderTextures *textures = render_texture_source;
    uint16 color = textures ? gpu_render_texture_word(textures, word_x, word_y) : VRAM[word_y * VRAM_W + word_x];
    if (mode < 2u)
    {
        uint32 bits = mode ? 8u : 4u;
        uint32 index = (color >> ((x & ((1u << shift) - 1u)) * bits)) & ((1u << bits) - 1u);
        uint32 palette_x = (cx + index) & 1023u;
        color = textures ? gpu_render_texture_word(textures, palette_x, cy) : VRAM[cy * VRAM_W + palette_x];
    }
    *transparent = color == 0u;
    return color;
}

static uint16 texel(sint32 u, sint32 v, uint16 tpage, uint16 clut)
{
    sint32 transparent;
    return texel_indexed(u, v, tpage, clut, &transparent);
}

static uint32 modulate(uint16 c, sint32 r, sint32 g, sint32 b, sint32 raw)
{
    uint32 tr = c & 31u, tg = (c >> 5) & 31u, tb = (c >> 10) & 31u;
    uint32 mask = (uint32)(c & 0x8000u) << 16;
    if (raw)
        return rgb555(c) | mask;
    tr = (tr * (uint32)r) >> 4;
    tg = (tg * (uint32)g) >> 4;
    tb = (tb * (uint32)b) >> 4;
    if (tr > 255u)
        tr = 255u;
    if (tg > 255u)
        tg = 255u;
    if (tb > 255u)
        tb = 255u;
    /* Carry the texture STP bit beside the RGB channels */
    return tr << 16 | tg << 8 | tb | mask;
}

static uint32 semi_blend(uint32 back, uint32 front, sint32 abr)
{
    sint32 br = (back >> 19) & 31, bg = (back >> 11) & 31, bb = (back >> 3) & 31, fr = (front >> 19) & 31, fg = (front >> 11) & 31, fbv = (front >> 3) & 31, r, g, b;
    if (abr == 0)
    {
        r = (br + fr) >> 1;
        g = (bg + fg) >> 1;
        b = (bb + fbv) >> 1;
    }
    else if (abr == 1)
    {
        r = br + fr;
        g = bg + fg;
        b = bb + fbv;
    }
    else if (abr == 2)
    {
        r = br - fr;
        g = bg - fg;
        b = bb - fbv;
    }
    else
    {
        r = br + (fr >> 2);
        g = bg + (fg >> 2);
        b = bb + (fbv >> 2);
    }
    if (r < 0)
        r = 0;
    if (g < 0)
        g = 0;
    if (b < 0)
        b = 0;
    if (r > 31)
        r = 31;
    if (g > 31)
        g = 31;
    if (b > 31)
        b = 31;
    r = (r << 3) | (r >> 2);
    g = (g << 3) | (g >> 2);
    b = (b << 3) | (b >> 2);
    return (uint32)(r << 16 | g << 8 | b) | (front & 0x80000000u);
}

static uint32 packet_rgb(uint8 *p, sint32 o)
{
    return (uint32)p[o] << 16 | (uint32)p[o + 1] << 8 | p[o + 2];
}

static GpuDrawObserver draw_observer;
static void *draw_observer_context;
static const uint32 *draw_observer_first, *draw_observer_end;

static struct
{
    uintptr_t base;
    size_t bytes;
} draw_observer_ranges[12];

static uint32 draw_observer_range_count;
static sint32 draw_observer_active;
static const void *draw_observer_packet;
static uint32 draw_observer_part;
static uint32 draw_observer_command_word;
static sint32 draw_observer_only;
static sint32 draw_observer_fills;
static GpuDrawCopyObserver draw_observer_copy;
static GpuDrawOnlyFilter draw_only_filter;
static void *draw_only_context;
static GpuLinkedTagObserver linked_tag_observer;
static void *linked_tag_context;

void gpu_set_linked_tag_observer(GpuLinkedTagObserver observer, void *context)
{
    linked_tag_observer = observer;
    linked_tag_context = context;
}

void gpu_set_draw_observer(GpuDrawObserver observer, void *context)
{
    draw_observer = observer;
    draw_observer_context = context;
    draw_observer_first = draw_observer_end = NULL;
    draw_observer_range_count = 0;
    draw_observer_active = observer != NULL;
    draw_observer_fills = 0;
    draw_observer_copy = NULL;
}

void gpu_observe_vram_fills(sint32 enabled)
{
    draw_observer_fills = enabled != 0;
}

void gpu_observe_vram_copies(GpuDrawCopyObserver observer)
{
    draw_observer_copy = observer;
}

void gpu_set_draw_only_filter(GpuDrawOnlyFilter filter, void *context)
{
    draw_only_filter = filter;
    draw_only_context = context;
}

void gpu_set_draw_observer_packet_range(const void *base, size_t bytes)
{
    draw_observer_range_count = 0;
    gpu_add_draw_observer_packet_range(base, bytes);
}

void gpu_add_draw_observer_packet_range(const void *base, size_t bytes)
{
    if (base && bytes && draw_observer_range_count < sizeof(draw_observer_ranges) / sizeof(*draw_observer_ranges))
    {
        uint32 index = draw_observer_range_count++;
        draw_observer_ranges[index].base = (uintptr_t)base;
        draw_observer_ranges[index].bytes = bytes;
    }
}

void gpu_set_draw_observer_section(const uint32 *first, const uint32 *end)
{
    draw_observer_first = first;
    draw_observer_end = end;
    draw_observer_active = draw_observer && !first;
}

const void *gpu_draw_observer_source(uint32 *part)
{
    if (part)
        *part = draw_observer_part;
    return draw_observer_packet;
}

uint32 gpu_draw_observer_command_word(void)
{
    return draw_observer_command_word;
}

static void gpu_observe_draw(const RV *vertices, const uint32 *colors, uint32 count, uint16 page, uint16 clut, uint32 flags)
{
    GpuDrawPrimitive draw = {0};
    draw.count = count;
    draw.flags = flags | (draw_observer_only ? GPU_DRAW_OBSERVE_ONLY : 0);
    draw.clip[0] = raster_clip_x0 + raster_surface_x;
    draw.clip[1] = raster_clip_y0 + raster_surface_y;
    draw.clip[2] = raster_clip_x1 + raster_surface_x;
    draw.clip[3] = raster_clip_y1 + raster_surface_y;
    draw.page = page;
    draw.clut = clut;
    draw.texture_window = texture_window;
    draw.mask = (uint8)gpu_port.mask;
    for (uint32 i = 0; i < count; ++i)
    {
        const RV *v = &vertices[i];
        draw.vertex[i] = (GpuDrawVertex){v->x + raster_surface_x, v->y + raster_surface_y, v->u, v->v, colors[i]};
    }
    draw_observer(draw_observer_context, &draw);
}

static void gpu_observe_line(RV a, RV b, uint32 ca, uint32 cb, uint32 flags)
{
    const RV vertices[2] = {a, b};
    const uint32 colors[2] = {ca, cb};
    gpu_observe_draw(vertices, colors, 2, active_tpage, 0, flags);
}

static void gpu_observe_rectangle(sint32 x, sint32 y, sint32 width, sint32 height, sint32 u, sint32 v, uint32 color, uint16 clut, uint32 flags)
{
    if (!width || !height)
        return;
    const RV vertices[4] = {
        {x,         y,          u,         v         },
        {x + width, y,          u + width, v         },
        {x,         y + height, u,         v + height},
        {x + width, y + height, u + width, v + height},
    };
    const uint32 colors[4] = {color, color, color, color};
    gpu_observe_draw(vertices, colors, 4, active_tpage, clut, flags);
}

static void gpu_observe_fill_rectangle(sint32 x, sint32 y, sint32 width, sint32 height, uint32 rgb)
{
    GpuDrawPrimitive draw = {
        .vertex = {{x, y, 0, 0, rgb}, {x + width, y, 0, 0, rgb}, {x, y + height, 0, 0, rgb}, {x + width, y + height, 0, 0, rgb}},
        .clip = {x,                 y,                         x + width,                  y + height                        },
        .count = 4,
    };

    draw_observer(draw_observer_context, &draw);
}

static void gpu_observe_fill(uint32 x, uint32 y, uint32 width, uint32 height, uint16 color, uint32 interlaced, uint32 active_field)
{
    uint32 rgb = rgb555(color);
    uint32 first_width = width < GPU_VRAM_WIDTH - x ? width : GPU_VRAM_WIDTH - x;

    while (height)
    {
        uint32 rows = height < GPU_VRAM_HEIGHT - y ? height : GPU_VRAM_HEIGHT - y;
        if (interlaced)
            rows = 1;
        if (!interlaced || (y & 1u) != active_field)
        {
            gpu_observe_fill_rectangle(x, y, first_width, rows, rgb);
            if (width > first_width)
                gpu_observe_fill_rectangle(0, y, width - first_width, rows, rgb);
        }
        height -= rows;
        y = (y + rows) & (GPU_VRAM_HEIGHT - 1);
    }
}

static void scan_swap(ScanVertex *a, ScanVertex *b)
{
    ScanVertex value = *a;
    *a = *b;
    *b = value;
}

static sint32 scan_edge_x(const ScanVertex *a, const ScanVertex *b, sint32 y)
{
    sint64 sample_y = ((sint64)y << 16) + 0x8000;
    if (a->y == b->y)
        return a->x << 16;
    return (sint32)(((sint64)a->x << 16) + (sample_y - ((sint64)a->y << 16)) * (b->x - a->x) / (b->y - a->y));
}

static sint32 scan_ceil_center(sint32 value)
{
    return (value - 0x8000 + 0xffff) >> 16;
}

static sint32 scan_gradient(sint32 av, sint32 bv, sint32 cv, const ScanVertex *a, const ScanVertex *b, const ScanVertex *c, sint64 denominator, sint32 horizontal)
{
    sint64 value;
    if (horizontal)
        value = (sint64)(bv - av) * (c->y - a->y) - (sint64)(cv - av) * (b->y - a->y);
    else
        value = (sint64)(b->x - a->x) * (cv - av) - (sint64)(c->x - a->x) * (bv - av);
    return (sint32)(value * 65536 / denominator);
}

static sint32 scan_clamp_channel(sint32 value)
{
    value >>= 16;
    if (value < 0)
        return 0;
    return value > 255 ? 255 : value;
}

static void scan_triangle(RV va, RV vb, RV vc, uint16 tp, uint16 cl, uint32 ca, uint32 cb, uint32 cc, sint32 textured, sint32 raw, sint32 semi, sint32 shaded)
{
    static const sint32 dither[4][4] = {
        {-4, 0,  -3, 1 },
        {2,  -2, 3,  -1},
        {-3, 1,  -4, 0 },
        {3,  -1, 2,  -2},
    };
    RV vertex[3] = {va, vb, vc}, sorted[3] = {va, vb, vc};
    uint32 colors[3] = {ca, cb, cc};
    uint32 start[5], step_x[5], step_y[5];
    sint32 attribute[3][5];
    sint32 anchor, i, j, y, min_x, max_x, min_y, max_y;
    sint64 determinant, long_step;
    min_x = max_x = va.x;
    min_y = max_y = va.y;
    for (i = 0; i < 3; ++i)
    {
        if (vertex[i].x < min_x)
            min_x = vertex[i].x;
        if (vertex[i].x > max_x)
            max_x = vertex[i].x;
        if (vertex[i].y < min_y)
            min_y = vertex[i].y;
        if (vertex[i].y > max_y)
            max_y = vertex[i].y;
        attribute[i][0] = vertex[i].u;
        attribute[i][1] = vertex[i].v;
        attribute[i][2] = (colors[i] >> 16) & 255u;
        attribute[i][3] = (colors[i] >> 8) & 255u;
        attribute[i][4] = colors[i] & 255u;
    }
    if (max_x - min_x > 1023 || max_y - min_y > 511)
        return;
    determinant = (sint64)(vb.x - va.x) * (vc.y - va.y) - (sint64)(vc.x - va.x) * (vb.y - va.y);
    if (!determinant || min_y == max_y)
        return;
    if (draw_observer_active)
        gpu_observe_draw(vertex, colors, 3, tp, cl, (textured ? GPU_DRAW_TEXTURE : 0) | (raw ? GPU_DRAW_RAW : 0) | (semi ? GPU_DRAW_BLEND : 0));
    if (!raster_enabled())
        return;
    anchor = vb.x <= va.x ? (vc.x <= vb.x ? 2 : 1) : (vc.x < va.x ? 2 : 0);
    for (i = 0; i < 5; ++i)
    {
        sint64 numerator_x = (sint64)(attribute[1][i] - attribute[0][i]) * (vc.y - va.y) - (sint64)(attribute[2][i] - attribute[0][i]) * (vb.y - va.y);
        sint64 numerator_y = (sint64)(vb.x - va.x) * (attribute[2][i] - attribute[0][i]) - (sint64)(vc.x - va.x) * (attribute[1][i] - attribute[0][i]);
        /* Quantize gradients before placing them in the wrapping accumulator */
        step_x[i] = (uint32)(numerator_x * 4096 / determinant) * 4096u;
        step_y[i] = (uint32)(numerator_y * 4096 / determinant) * 4096u;
        start[i] = (uint32)attribute[anchor][i] * 0x1000000u + 0x800000u - step_x[i] * (uint32)vertex[anchor].x - step_y[i] * (uint32)vertex[anchor].y;
    }
    for (i = 1; i < 3; ++i)
        for (j = i; j > 0 && sorted[j].y < sorted[j - 1].y; --j)
        {
            RV temporary = sorted[j];
            sorted[j] = sorted[j - 1];
            sorted[j - 1] = temporary;
        }
    {
        sint64 dx = sorted[2].x - sorted[0].x;
        sint64 dy = sorted[2].y - sorted[0].y;
        long_step = (dx * 0x100000000LL + (dx < 0 ? -(dy - 1) : dx > 0 ? dy - 1 : 0)) / dy;
    }
    if (min_y < raster_clip_y0)
        min_y = raster_clip_y0;
    if (min_y < -raster_surface_y)
        min_y = -raster_surface_y;
    if (max_y > raster_clip_y1)
        max_y = raster_clip_y1;
    if (max_y > VRAM_H - raster_surface_y)
        max_y = VRAM_H - raster_surface_y;
    for (y = min_y; y < max_y; ++y)
    {
        sint32 lower = y < sorted[1].y ? 0 : 1;
        sint64 dx = sorted[lower + 1].x - sorted[lower].x;
        sint64 dy = sorted[lower + 1].y - sorted[lower].y;
        sint64 short_step = (dx * 0x100000000LL + (dx < 0 ? -(dy - 1) : dx > 0 ? dy - 1 : 0)) / dy;
        sint64 edge0 = (sint64)sorted[0].x * 0x100000000LL + 0xfffff800LL + long_step * (y - sorted[0].y);
        sint64 edge1 = (sint64)sorted[lower].x * 0x100000000LL + 0xfffff800LL + short_step * (y - sorted[lower].y);
        sint32 left = (sint32)(edge0 >> 32), right = (sint32)(edge1 >> 32), x;
        uint32 value[5];
        if (left > right)
        {
            sint32 temporary = left;
            left = right;
            right = temporary;
        }
        if (left < raster_clip_x0)
            left = raster_clip_x0;
        if (left < -raster_surface_x)
            left = -raster_surface_x;
        if (right > raster_clip_x1)
            right = raster_clip_x1;
        if (right > VRAM_W - raster_surface_x)
            right = VRAM_W - raster_surface_x;
        for (i = 0; i < 5; ++i)
            value[i] = start[i] + step_x[i] * (uint32)left + step_y[i] * (uint32)y;
        for (x = left; x < right; ++x)
        {
            sint32 channel[3], shade, transparent = 0;
            sint32 physical_x = x + raster_surface_x, physical_y = y + raster_surface_y;
            uint16 texture = 0, foreground = 0, background = VRAM[physical_y * VRAM_W + physical_x];
            uint16 mask = 0;
            shade = ((active_draw_flags & 0x200u) && (shaded || (textured && !raw))) ? dither[physical_y & 3][physical_x & 3] : 0;
            if (textured)
            {
                texture = texel_indexed((uint8)(value[0] >> 24), (uint8)(value[1] >> 24), tp, cl, &transparent);
                mask = texture & 0x8000u;
            }
            if (!transparent && (!(gpu_port.mask & 2u) || !(background & 0x8000u)))
            {
                for (i = 0; i < 3; ++i)
                {
                    sint32 color = (uint8)(value[i + 2] >> 24);
                    if (textured)
                    {
                        sint32 sample = (texture >> (i * 5)) & 31u;
                        color = raw ? sample * 8 : ((sample * color) >> 4) + shade;
                    }
                    else
                        color += shade;
                    color >>= 3;
                    channel[i] = color < 0 ? 0 : color > 31 ? 31 : color;
                }
                if (semi && (!textured || mask))
                {
                    sint32 mode = ((textured ? tp : active_tpage) >> 5) & 3;
                    for (i = 0; i < 3; ++i)
                    {
                        sint32 back = (background >> (i * 5)) & 31u, color;
                        if (!mode)
                            color = (back + channel[i]) >> 1;
                        else if (mode == 1)
                            color = back + channel[i];
                        else if (mode == 2)
                            color = back - channel[i];
                        else
                            color = back + (channel[i] >> 2);
                        channel[i] = color < 0 ? 0 : color > 31 ? 31 : color;
                    }
                }
                foreground = mask | (uint16)((gpu_port.mask & 1u) << 15) | (uint16)(channel[0] | channel[1] << 5 | channel[2] << 10);
                VRAM[physical_y * VRAM_W + physical_x] = foreground;
            }
            for (i = 0; i < 5; ++i)
                value[i] += step_x[i];
        }
    }
}

static void textured_triangle(RV a, RV b, RV c, uint16 tp, uint16 cl, uint32 ca, uint32 cb, uint32 cc, sint32 raw, sint32 semi)
{
    scan_triangle(a, b, c, tp, cl, ca, cb, cc, 1, raw, semi, 1);
}

static void colored_triangle(RV a, RV b, RV c, uint32 ca, uint32 cb, uint32 cc, sint32 semi, sint32 shaded)
{
    scan_triangle(a, b, c, active_tpage, 0, ca, cb, cc, 0, 0, semi, shaded);
}

static sint32 gpu_sign_extend_11(uint32 value)
{
    value &= 0x7ffu;
    return (value & 0x400u) ? (sint32)(value | ~0x7ffu) : (sint32)value;
}

static sint32 gpu_rectangle_coordinate(uint16 value, sint32 offset, sint32 surface)
{
    return gpu_sign_extend_11((uint32)((sint32)value + offset + surface)) - surface;
}

static RV rv(uint8 *p, sint32 xy, sint32 uv)
{
    RV v;
    v.x = gpu_sign_extend_11((uint16)read_s16_le_at(p, xy)) + raster_offset_x;
    v.y = gpu_sign_extend_11((uint16)read_s16_le_at(p, xy + 2)) + raster_offset_y;
    v.u = p[uv];
    v.v = p[uv + 1];
    return v;
}

static void magenta_bbox(uint8 *p, sint32 n, const sint32 *ofs)
{
    sint32 i, minx = 32767, miny = 32767, maxx = -32768, maxy = -32768, x, y;
    for (i = 0; i < n; i++)
    {
        x = read_s16_le_at(p, ofs[i]);
        y = read_s16_le_at(p, ofs[i] + 2);
        if (x < minx)
            minx = x;
        if (x > maxx)
            maxx = x;
        if (y < miny)
            miny = y;
        if (y > maxy)
            maxy = y;
    }
    if (minx < 0)
        minx = 0;
    if (miny < 0)
        miny = 0;
    if (maxx >= VRAM_W)
        maxx = VRAM_W - 1;
    if (maxy >= VRAM_H)
        maxy = VRAM_H - 1;
    for (y = miny; y <= maxy; y++)
        for (x = minx; x <= maxx; x++)
            pxc(x, y, 0xff00ff);
}

static sint32 gpu_draw_state_word(uint32 word)
{
    switch (word >> 24)
    {
        case 0xe1:
            active_tpage = (uint16)(word & 0x3fffu);
            active_draw_flags = (uint16)(word & 0x600u);
            return 1;
        case 0xe2:
            texture_window = word & 0xfffffu;
            return 1;
        case 0xe3:
            raster_clip_x0 = (sint32)(word & 0x3ffu) - raster_surface_x;
            raster_clip_y0 = (sint32)((word >> 10) & 0x1ffu) - raster_surface_y;
            return 1;
        case 0xe4:
            raster_clip_x1 = (sint32)(word & 0x3ffu) + 1 - raster_surface_x;
            raster_clip_y1 = (sint32)((word >> 10) & 0x1ffu) + 1 - raster_surface_y;
            return 1;
        case 0xe5:
            raster_offset_x = gpu_sign_extend_11(word) - raster_surface_x;
            raster_offset_y = gpu_sign_extend_11(word >> 11) - raster_surface_y;
            return 1;
        case 0xe6:
            gpu_port.mask = word & 3u;
            return 1;
        default:
            return 0;
    }
}

static void gpu_draw_command(void *raw);

typedef struct GpuDeferredPolygon
{
    const void *marker;
    void *source, *packet;
    size_t source_bytes, source_capacity, packet_capacity, packet_words, offset;
    GpuRenderPreparePackets prepare;
    GpuRenderReleaseSource release;
    uint16 page;
    sint32 seen, resolved, page_effect;
} GpuDeferredPolygon;

struct GpuRenderList
{
    DRAWENV environment;
    GpuRasterState initial;
    uint32 *words;
    size_t count, capacity;
    uint32 generation;
    sint32 failed, valid, live_state;
    sint32 bounded, require_clear;
    PSX_RECT draw, protected_source;
    GpuDeferredPolygon *slots;
    uint32 slot_count, slot_capacity;
    uintptr_t marker_min, marker_max;
    GpuRenderTextures textures;
};

static GpuRenderList *render_list_capture;
static uint32 render_list_generation = 1;
static sint32 render_list_preparing;

static void gpu_render_list_invalidate(void)
{
    GpuRenderList *list = render_list_capture;
    if (!list)
        return;
    if (list->live_state)
    {
        // finish the skipped prefix before the operation that needs software VRAM
        render_list_capture = NULL;
        frame_raster = 1;
        gpu_vram_access(NULL, NULL);
        list->valid = 1;
        if (!gpu_render_list_replay(list))
            abort();
        list->valid = 0;
    }
    list->failed = 1;
}

static void gpu_render_list_flush_suspended(void)
{
    if (render_list_capture && render_list_capture->live_state)
        gpu_render_list_invalidate();
}

GpuRenderList *gpu_render_list_create(void)
{
    return calloc(1, sizeof(GpuRenderList));
}

void gpu_render_list_free(GpuRenderList *list)
{
    uint32 i;
    if (!list)
        return;
    if (render_list_capture == list)
    {
        gpu_render_list_invalidate();
        render_list_capture = NULL;
    }
    free(list->words);
    for (i = 0; i < list->slot_capacity; ++i)
    {
        if (list->slots[i].release)
            list->slots[i].release(list->slots[i].source, list->slots[i].source_bytes);
        free(list->slots[i].source);
        free(list->slots[i].packet);
    }
    free(list->slots);
    free(list->textures.indices);
    free(list->textures.words);
    free(list);
}

static sint32 gpu_render_list_start(GpuRenderList *list, const DRAWENV *environment)
{
    if (!list || render_list_capture || render_list_preparing || linked_submit || raster_surface_x || raster_surface_y)
        return 0;
    list->live_state = environment == NULL;
    list->bounded = 0;
    list->require_clear = 0;
    if (environment)
        list->environment = *environment;
    gpu_export_raster(&list->initial);
    list->count = 0;
    if (list->textures.count)
        memset(list->textures.indices, 0, RENDER_TEXTURE_COLUMNS * RENDER_TEXTURE_ROWS * sizeof(uint16));
    list->textures.count = 0;
    for (uint32 i = 0; i < list->slot_count; ++i)
    {
        GpuDeferredPolygon *slot = &list->slots[i];

        if (slot->release)
            slot->release(slot->source, slot->source_bytes);
        slot->prepare = NULL;
        slot->release = NULL;
        slot->packet_words = 0;
    }
    list->slot_count = 0;
    list->marker_min = list->marker_max = 0;
    list->generation = render_list_generation;
    list->failed = list->valid = 0;
    render_list_capture = list;
    return 1;
}

sint32 gpu_render_list_begin(GpuRenderList *list, const DRAWENV *environment)
{
    return environment && gpu_render_list_start(list, environment);
}

sint32 gpu_render_list_suspend(GpuRenderList *list)
{
    if (!frame_raster || transfer_observer || !gpu_render_list_start(list, NULL))
        return 0;
    frame_raster = 0;
    return 1;
}

sint32 gpu_render_list_suspend_bounded(GpuRenderList *list, const PSX_RECT *draw, const PSX_RECT *protected_source, sint32 require_clear)
{
    if (!draw || !protected_source || !gpu_render_list_suspend(list))
        return 0;
    list->bounded = 1;
    list->require_clear = require_clear;
    list->draw = *draw;
    list->protected_source = *protected_source;
    return 1;
}

sint32 gpu_render_list_end(GpuRenderList *list)
{
    if (!list || render_list_capture != list)
        return 0;
    render_list_capture = NULL;
    if (list->live_state)
        frame_raster = 1;
    list->valid = !list->failed && !list->require_clear;
    return list->valid;
}

sint32 gpu_render_list_preserve_texture(GpuRenderList *list, uint32 x, uint32 y)
{
    uint32 block;
    GpuRenderTextures *textures;
    if (!list || !list->valid || list->generation != render_list_generation || x >= GPU_VRAM_WIDTH || y >= GPU_VRAM_HEIGHT || x % GPU_RENDER_TEXTURE_BLOCK || y % GPU_RENDER_TEXTURE_BLOCK)
        return 0;
    textures = &list->textures;
    if (!textures->indices)
    {
        textures->indices = calloc(RENDER_TEXTURE_COLUMNS * RENDER_TEXTURE_ROWS, sizeof(uint16));
        if (!textures->indices)
            return 0;
    }
    block = (y / GPU_RENDER_TEXTURE_BLOCK) * RENDER_TEXTURE_COLUMNS + x / GPU_RENDER_TEXTURE_BLOCK;
    if (textures->indices[block])
        return 1;
    if (textures->count == textures->capacity)
    {
        uint32 capacity = textures->capacity ? textures->capacity * 2 : 4;
        uint16 *words = realloc(textures->words, capacity * RENDER_TEXTURE_WORDS * sizeof(uint16));
        if (!words)
            return 0;
        textures->words = words;
        textures->capacity = capacity;
    }
    for (uint32 row = 0; row < GPU_RENDER_TEXTURE_BLOCK; ++row)
        memcpy(textures->words + textures->count * RENDER_TEXTURE_WORDS + row * GPU_RENDER_TEXTURE_BLOCK, VRAM + (y + row) * GPU_VRAM_WIDTH + x, GPU_RENDER_TEXTURE_BLOCK * sizeof(uint16));
    textures->indices[block] = (uint16)++textures->count;
    return 1;
}

static sint32 gpu_render_list_defer(GpuRenderList *list, const void *marker, uint16 page, sint32 page_effect, const void *source, size_t bytes, GpuRenderPreparePackets prepare, GpuRenderReleaseSource release)
{
    uint32 wire_word_14;
    uint32 i, link;
    GpuDeferredPolygon *slot;
    void *grown;
    if (!list || render_list_capture != list || frame_raster || (list->live_state && !prepare) || list->bounded || list->slot_count >= 0x1000000u || !marker || !source || !bytes || !gpu_packet_range_address(marker, &link) || (link & 3u) || ((memcpy(&wire_word_14, marker, sizeof(wire_word_14)), wire_word_14) >> 24))
        return 0;
    for (i = 0; i < list->slot_count; ++i)
        if (list->slots[i].marker == marker)
            return 0;
    if (list->slot_count == list->slot_capacity)
    {
        uint32 capacity = list->slot_capacity ? list->slot_capacity * 2 : 64;
        GpuDeferredPolygon *slots = realloc(list->slots, capacity * sizeof(*slots));
        if (!slots)
            return 0;
        memset(slots + list->slot_capacity, 0, (capacity - list->slot_capacity) * sizeof(*slots));
        list->slots = slots;
        list->slot_capacity = capacity;
    }
    slot = &list->slots[list->slot_count];
    if (bytes > slot->source_capacity)
    {
        grown = realloc(slot->source, bytes);
        if (!grown)
            return 0;
        slot->source = grown;
        slot->source_capacity = bytes;
    }
    memcpy(slot->source, source, bytes);
    slot->source_bytes = bytes;
    slot->marker = marker;
    slot->page = page;
    slot->page_effect = page_effect;
    slot->seen = slot->resolved = 0;
    slot->prepare = prepare;
    slot->release = release;
    slot->packet_words = 0;
    if (!list->slot_count || (uintptr_t)marker < list->marker_min)
        list->marker_min = (uintptr_t)marker;
    if (!list->slot_count || (uintptr_t)marker > list->marker_max)
        list->marker_max = (uintptr_t)marker;
    ++list->slot_count;
    return 1;
}

sint32 gpu_render_list_defer_polygon(GpuRenderList *list, const void *marker, uint16 page, const void *source, size_t bytes)
{
    return gpu_render_list_defer(list, marker, page, 1, source, bytes, NULL, NULL);
}

sint32 gpu_render_list_defer_draw(GpuRenderList *list, const void *marker, const void *source, size_t bytes)
{
    return gpu_render_list_defer(list, marker, 0, 0, source, bytes, NULL, NULL);
}

sint32 gpu_render_list_defer_packets(GpuRenderList *list, const void *marker, uint16 page, sint32 page_effect, const void *source, size_t bytes, GpuRenderPreparePackets prepare, GpuRenderReleaseSource release)
{
    if (!prepare || !release || (page_effect != 0 && page_effect != 1))
        return 0;
    return gpu_render_list_defer(list, marker, page, page_effect, source, bytes, prepare, release);
}

static sint32 gpu_render_list_prepare_packets(GpuDeferredPolygon *slot)
{
    const uint32 *packets = NULL;
    size_t words = 0;

    if (!slot->prepare)
        return 0;
    render_list_preparing = 1;
    sint32 prepared = slot->prepare(slot->source, slot->source_bytes, &packets, &words);
    render_list_preparing = 0;
    if (!prepared || (words && !packets) || words > SIZE_MAX / sizeof(uint32))
        return 0;
    for (size_t cursor = 0; cursor < words;)
    {
        uint32 length = packets[cursor] >> 24;
        uint32 code, expected;

        if (!length || (size_t)length >= words - cursor)
            return 0;
        code = packets[cursor + 1] >> 24;
        if (code <= 1 || (code >= 0xe1 && code <= 0xe6))
            expected = 1;
        else if ((code & 0xe0) == 0x20)
        {
            uint32 vertices = code & 8 ? 4 : 3;

            expected = 1 + vertices * ((code & 4) ? 2 : 1) + ((code & 16) ? vertices - 1 : 0);
        }
        else if ((code & 0xe0) == 0x60)
            expected = 2 + ((code & 4) ? 1 : 0) + ((code & 0x18) ? 0 : 1);
        else if ((code & 0xec) == 0x40)
            expected = code & 16 ? 4 : 3;
        else
            return 0;
        if (length != expected)
            return 0;
        cursor += (size_t)length + 1;
    }
    size_t bytes = words * sizeof(uint32);

    if (bytes > slot->packet_capacity)
    {
        void *grown = realloc(slot->packet, bytes);

        if (!grown)
            return 0;
        slot->packet = grown;
        slot->packet_capacity = bytes;
    }
    if (bytes)
        memcpy(slot->packet, packets, bytes);
    slot->packet_words = words;
    slot->resolved = 1;
    return 1;
}

uint32 gpu_render_list_deferred_count(const GpuRenderList *list)
{
    return list && list->valid && list->generation == render_list_generation ? list->slot_count : 0;
}

const void *gpu_render_list_deferred_source(const GpuRenderList *list, uint32 index, size_t *bytes)
{
    if (!bytes || index >= gpu_render_list_deferred_count(list) || !list->slots[index].seen || list->slots[index].resolved)
        return NULL;
    *bytes = list->slots[index].source_bytes;
    return list->slots[index].source;
}

static sint32 gpu_render_list_resolve(GpuRenderList *list, uint32 index, const void *raw, size_t bytes, sint32 page_effect)
{
    const uint32 *packet = raw;
    uint32 code, vertices, length, page_word;
    GpuDeferredPolygon *slot;
    void *grown;
    if (!raw || render_list_capture || index >= gpu_render_list_deferred_count(list) || bytes < 8)
        return 0;
    slot = &list->slots[index];
    code = packet[1] >> 24;
    if (!slot->seen || slot->resolved || slot->prepare || slot->page_effect != page_effect)
        return 0;
    if (page_effect)
    {
        if ((code & 0xe4) != 0x24)
            return 0;
        vertices = code & 8 ? 4 : 3;
        length = 1 + vertices * 2 + ((code & 16) ? vertices - 1 : 0);
    }
    else if ((code & 0xe4) == 0x20)
    {
        vertices = code & 8 ? 4 : 3;
        length = 1 + vertices + ((code & 16) ? vertices - 1 : 0);
    }
    else if ((code & 0xe0) == 0x60)
        length = 2 + ((code & 4) ? 1 : 0) + ((code & 0x18) ? 0 : 1);
    else if ((code & 0xec) == 0x40)
        length = (code & 16) ? 4 : 3;
    else
        return 0;
    if (bytes != (length + 1) * 4 || (packet[0] >> 24) != length)
        return 0;
    if (page_effect)
    {
        page_word = (code & 16) ? 6 : 5;
        if (((packet[page_word] >> 16) & 0x09ff) != (slot->page & 0x09ff))
            return 0;
    }
    if (bytes > slot->packet_capacity)
    {
        grown = realloc(slot->packet, bytes);
        if (!grown)
            return 0;
        slot->packet = grown;
        slot->packet_capacity = bytes;
    }
    memcpy(slot->packet, packet, bytes);
    slot->packet_words = bytes / sizeof(uint32);
    slot->resolved = 1;
    return 1;
}

sint32 gpu_render_list_resolve_polygon(GpuRenderList *list, uint32 index, const void *packet, size_t bytes)
{
    return gpu_render_list_resolve(list, index, packet, bytes, 1);
}

sint32 gpu_render_list_resolve_draw(GpuRenderList *list, uint32 index, const void *packet, size_t bytes)
{
    return gpu_render_list_resolve(list, index, packet, bytes, 0);
}

static sint32 gpu_render_source_overlaps(const PSX_RECT *area, sint32 x, sint32 y, sint32 w, sint32 h)
{
    return y < area->y + area->h && y + h > area->y && ((x < area->x + area->w && x + w > area->x) || (x + w > VRAM_W && x + w - VRAM_W > area->x));
}

static sint32 gpu_render_list_in_bounds(const GpuRenderList *list, const uint32 *packet, uint32 command)
{
    if (command < 0x20 || command >= 0x80)
        return 1;
    const PSX_RECT *draw = &list->draw;
    if (raster_clip_x0 < draw->x || raster_clip_y0 < draw->y || raster_clip_x1 > draw->x + draw->w || raster_clip_y1 > draw->y + draw->h)
        return 0;
    if (!(command & 4u) || (command >= 0x40 && command < 0x60))
        return 1;
    const uint8 *bytes = (const uint8 *)packet;
    uint16 page = command < 0x40 ? (uint16)read_s16_le_at(bytes, command & 16u ? 26 : 22) : active_tpage;
    uint16 clut = (uint16)read_s16_le_at(bytes, 14);
    uint32 depth = (page >> 7) & 3u;
    const PSX_RECT *source = &list->protected_source;
    if (gpu_render_source_overlaps(source, (page & 15u) * 64, gpu_texture_page_y(page), 64 << (depth > 2 ? 2 : depth), 256))
        return 0;
    return depth >= 2 || !gpu_render_source_overlaps(source, (clut & 63u) * 16, (clut >> 6) & 511u, depth ? 256 : 16, 1);
}

static sint32 gpu_render_list_starts_with_clear(GpuRenderList *list, const uint32 *packet, uint32 command)
{
    if (!list->require_clear || command < 0x20 || command >= 0x80)
        return 1;
    if (command != 0x60 || (gpu_port.mask & 2u))
        return 0;
    const PSX_RECT *draw = &list->draw;
    sint32 x = gpu_rectangle_coordinate((uint16)packet[2], raster_offset_x, raster_surface_x);
    sint32 y = gpu_rectangle_coordinate((uint16)(packet[2] >> 16), raster_offset_y, raster_surface_y);
    sint32 width = packet[3] & 0x3ffu, height = (packet[3] >> 16) & 0x1ffu;
    if (raster_clip_x0 != draw->x || raster_clip_y0 != draw->y || raster_clip_x1 != draw->x + draw->w || raster_clip_y1 != draw->y + draw->h || x > draw->x || y > draw->y || x + width < draw->x + draw->w || y + height < draw->y + draw->h)
        return 0;
    list->require_clear = 0;
    return 1;
}

static void gpu_render_list_record(const uint32 *packet)
{
    GpuRenderList *list = render_list_capture;
    size_t words, required, capacity;
    uint32 command;
    uint32 *grown;
    if (!list || list->failed)
        return;
    command = packet[1] >> 24;
    /* Pixel transfers and framebuffer feedback require their original owner */
    if (!(command <= 1 || (command >= 0x20 && command < 0x80) || (command >= 0xe1 && command <= 0xe6)) || (list->bounded && (!gpu_render_list_in_bounds(list, packet, command) || !gpu_render_list_starts_with_clear(list, packet, command))))
    {
        gpu_render_list_invalidate();
        return;
    }
    words = (packet[0] >> 24) + 1;
    if (list->count > SIZE_MAX / sizeof(*grown) - words)
    {
        gpu_render_list_invalidate();
        return;
    }
    required = list->count + words;
    if (required > list->capacity)
    {
        capacity = list->capacity ? list->capacity : 1024;
        while (capacity < required && capacity <= SIZE_MAX / sizeof(*grown) / 2)
            capacity *= 2;
        if (capacity < required || !(grown = realloc(list->words, capacity * sizeof(*grown))))
        {
            gpu_render_list_invalidate();
            return;
        }
        list->words = grown;
        list->capacity = capacity;
    }
    memcpy(list->words + list->count, packet, words * sizeof(*packet));
    list->count = required;
}

static sint32 gpu_render_list_record_deferred(const void *marker)
{
    GpuRenderList *list = render_list_capture;
    uint32 i;
    if (!list || !list->slot_count || (uintptr_t)marker < list->marker_min || (uintptr_t)marker > list->marker_max)
        return 0;
    for (i = 0; i < list->slot_count; ++i)
        if (list->slots[i].marker == marker)
        {
            GpuDeferredPolygon *slot = &list->slots[i];
            uint32 nop[2] = {0x01000000u, 0};
            if (slot->seen || list->failed)
            {
                list->failed = 1;
                return 1;
            }
            slot->offset = list->count;
            gpu_render_list_record(nop);
            if (list->failed)
                return 1;
            list->words[slot->offset] = i;
            list->count = slot->offset + 1;
            slot->seen = 1;
            if (slot->page_effect)
                gpu_set_polygon_tpage(slot->page);
            return 1;
        }
    return 0;
}

static void draw_prim(void *raw)
{
    const uint32 *words = (const uint32 *)raw;
    uint32 remaining = words[0] >> 24;
    uint32 cursor = 1u;
    while (remaining)
    {
        uint32 command = words[cursor] >> 24;
        uint32 length = 1u;
        uint32 packet[256];
        if ((command & 0xE0u) == 0x20u)
        {
            uint32 vertices = command & 8u ? 4u : 3u;
            length = 1u + vertices * (1u + ((command & 4u) != 0u)) + (command & 16u ? vertices - 1u : 0u);
        }
        else if ((command & 0xE0u) == 0x40u)
        {
            length = command & 16u ? 4u : 3u;
            if (command & 8u)
            {
                uint32 stride = command & 16u ? 2u : 1u;
                length = command & 16u ? 4u : 3u;
                while (length < remaining && (words[cursor + length] & 0xF000F000u) != 0x50005000u)
                    length += stride;
                if (length < remaining)
                    ++length;
                else
                    length = remaining;
            }
        }
        else if ((command & 0xE0u) == 0x60u)
            length = 2u + ((command & 4u) != 0u) + ((command & 0x18u) == 0u);
        else if ((command & 0xE0u) == 0x80u)
            length = 4u;
        else if (command == 2u)
            length = 3u;
        else if ((command & 0xE0u) == 0xA0u)
        {
            if (remaining < 3u)
                return;
            uint32 dimensions = words[cursor + 2u];
            uint32 width = ((dimensions - 1u) & 0x3FFu) + 1u;
            uint32 height = (((dimensions >> 16) - 1u) & 0x1FFu) + 1u;
            length = 3u + (width * height + 1u) / 2u;
        }
        else if ((command & 0xE0u) == 0xC0u)
            length = 3u;
        if (length > remaining)
        {
#ifndef NDEBUG
            fprintf(stderr, "Truncated GPU command %02X: %u of %u words\n", command, remaining, length);
#endif
            abort();
        }
        packet[0] = length << 24;
        memcpy(packet + 1u, words + cursor, length * sizeof(uint32));
        draw_observer_command_word = cursor;
        gpu_draw_command(packet);
        cursor += length;
        remaining -= length;
    }
}

static void gpu_draw_command(void *raw)
{
    uint8 *p = (uint8 *)raw;
    sint32 code = p[7] & 0xfc;
    uint32 *w = (uint32 *)p;
    uint32 ca, cb, cc, cd;
    draw_observer_part = 0;
    gpu_render_list_record(w);
    /* Direct VRAM sampling has no texture cache to invalidate */
    if (p[7] == 0x01u)
    {
        uint32 count = w[0] >> 24;
        if (count > 1u)
        {
            uint32 remainder[256];
            remainder[0] = ((count - 1u) << 24) | (w[0] & 0x00ffffffu);
            memcpy(remainder + 1u, w + 2u, (count - 1u) * sizeof(uint32));
            draw_prim(remainder);
        }
        return;
    }
    /* GP0 NOP has no drawing or state effect */
    if (p[7] == 0x00)
        return;
    if (p[7] == 2)
    {
        if (draw_observer_active && !draw_observer_fills)
            draw_observer(draw_observer_context, NULL);
        XportDeviceOperation operation = {0};
        uint32 x = w[2] & 0x3f0;
        uint32 y = (w[2] >> 16) & 511;
        uint32 width = ((w[3] & 1023) + 15) & ~15;
        uint32 height = (w[3] >> 16) & 511;
        uint16 color = (uint16)(((w[1] >> 3) & 31) | ((w[1] >> 6) & 0x3e0) | ((w[1] >> 9) & 0x7c00));
        uint32 row, column, interlaced, active_field;
        if (!width || !height)
            return;
        PSX_RECT write = {(sint16)x, (sint16)y, (sint16)width, (sint16)height};
        gpu_vram_access(NULL, &write);
        gpu_scanout_poll();
        interlaced = (native_scanout.mode & 0x24) == 0x24 && !(active_draw_flags & 0x400);
        active_field = (native_scanout.disp_y + native_scanout.disp_field) & 1;
        if (draw_observer_active && draw_observer_fills)
            gpu_observe_fill(x, y, width, height, color, interlaced, active_field);
        if (xport_device_trace_enabled())
        {
            xport_device_trace_begin(&operation, 0, XPORT_DEVICE_GPU, XPORT_DEVICE_VRAM_FILL, XPORT_DEVICE_DIRECTION_INTERNAL, 2, 2);
            xport_device_trace_stage(&operation, XPORT_DEVICE_SUBMIT, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_NONE, 0, XPORT_DEVICE_REGION_VRAM, (y * GPU_VRAM_WIDTH + x) * 2, width * height * 2, 0xffffffff);
        }
        gpu_vram_invalidate_rows((sint32)y, (sint32)height);
        for (row = 0; row < height; ++row)
        {
            uint32 destination_y = (y + row) & 511;
            if (interlaced && (destination_y & 1) == active_field)
                continue;
            for (column = 0; column < width; ++column)
                VRAM[destination_y * GPU_VRAM_WIDTH + ((x + column) & 1023)] = color;
            gpu_trace_vram_row(&operation, XPORT_DEVICE_REGION_NONE, 0, (sint32)x, (sint32)destination_y, (sint32)width);
        }
        if (operation.active)
        {
            xport_device_trace_stage(&operation, XPORT_DEVICE_RASTER_COMPLETE, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_NONE, 0, XPORT_DEVICE_REGION_VRAM, 0, 0, 0);
            xport_device_trace_complete(&operation, 1);
        }
        return;
    }
    if ((p[7] & 0xe0) == 0xa0)
    {
        if (draw_observer_active)
            draw_observer(draw_observer_context, NULL);
        PSX_RECT rectangle;
        rectangle.x = (sint16)(w[2] & 1023);
        rectangle.y = (sint16)((w[2] >> 16) & 511);
        rectangle.w = (sint16)(((w[3] - 1) & 1023) + 1);
        rectangle.h = (sint16)((((w[3] >> 16) - 1) & 511) + 1);
        LoadImagePSX(&rectangle, w + 4);
        return;
    }
    if ((p[7] & 0xe0u) == 0x80u)
    {
        PSX_RECT source;
        XportDeviceOperation operation = {0};
        sint32 destination_x = (sint32)(w[3] & 0x3ffu);
        sint32 destination_y = (sint32)((w[3] >> 16) & 0x1ffu);
        if ((w[0] >> 24) != 4u)
            abort();
        source.x = (sint16)(w[2] & 0x3ffu);
        source.y = (sint16)((w[2] >> 16) & 0x1ffu);
        source.w = (sint16)(((w[4] - 1u) & 0x3ffu) + 1u);
        source.h = (sint16)((((w[4] >> 16) - 1u) & 0x1ffu) + 1u);
        if (draw_observer_active)
        {
            if (draw_observer_copy)
                draw_observer_copy(draw_observer_context, &source, destination_x, destination_y);
            else
                draw_observer(draw_observer_context, NULL);
        }
        gpu_vram_copy(&source, destination_x, destination_y, &operation);
        return;
    }
    if (gpu_draw_state_word(w[1]))
    {
        uint32 count = w[0] >> 24;
        uint32 index = 2u;
        uint32 remainder[256];
        // Consume state commands and GP0 NOPs before the following primitive
        while (index <= count)
        {
            if ((w[index] >> 24u) == 0u || (w[index] >> 24u) == 1u)
                ++index;
            else if (gpu_draw_state_word(w[index]))
                ++index;
            else
                break;
        }
        if (index <= count)
        {
            uint32 remaining = count - index + 1u;
            remainder[0] = (remaining << 24u) | (w[0] & 0x00ffffffu);
            memcpy(remainder + 1u, w + index, remaining * sizeof(uint32));
            draw_prim(remainder);
        }
        return;
    }
    if (code >= 0x20 && code <= 0x3c && (code & 4))
    {
        uint16 mode = (uint16)read_s16_le_at(p, (code & 0x10) ? 26 : 22);
        /* Polygon texture attributes also select the page for following sprites */
        gpu_set_polygon_tpage(mode);
    }
    if (frame_raster)
        gpu_vram_access(NULL, NULL);
    if (!raster_enabled() && !draw_observer_active)
        return;
    ca = packet_rgb(p, 4);
    // Flat lines and polylines share clipping, draw offset and blending
    if ((code & 0xf8) == 0x40 || (code & 0xf8) == 0x48)
    {
        uint32 count = code & 8 ? w[0] >> 24 : 3u;
        uint32 index;
        for (index = 3u; index <= count; ++index)
        {
            // A terminator ends the polyline without becoming a vertex
            if ((code & 8) && (w[index] & 0xf000f000u) == 0x50005000u)
                break;
            RV a = rv(p, (sint32)(4u * (index - 1u)), 0), b = rv(p, (sint32)(4u * index), 0);
            sint32 dx = abs(b.x - a.x), dy = -abs(b.y - a.y);
            sint32 sx = a.x < b.x ? 1 : -1, sy = a.y < b.y ? 1 : -1;
            sint32 err = dx + dy, e;
            if (dx >= 1024 || dy <= -512)
                continue;
            if (draw_observer_active)
                gpu_observe_line(a, b, ca, ca, p[7] & GPU_DRAW_BLEND);
            if (!raster_enabled())
                continue;
            for (;;)
            {
                if ((uint32)(a.x + raster_surface_x) < VRAM_W && (uint32)(a.y + raster_surface_y) < VRAM_H)
                {
                    uint32 color = ca;
                    if (p[7] & 2)
                        color = semi_blend(gpu_raster_pixel(a.x, a.y), color, (active_tpage >> 5) & 3);
                    pxc(a.x, a.y, color);
                }
                if (a.x == b.x && a.y == b.y)
                    break;
                e = 2 * err;
                if (e >= dy)
                {
                    err += dy;
                    a.x += sx;
                }
                if (e <= dx)
                {
                    err += dx;
                    a.y += sy;
                }
            }
        }
        return;
    }
    if (code == 0x50 || code == 0x58 || code == 0x5c)
    {
        uint32 count = code == 0x50 ? 4u : w[0] >> 24;
        uint32 index, joined = 0u;
        for (index = 2u; index + 2u <= count; index += 2u)
        {
            // a terminator occupies a color slot and never becomes a vertex
            if (code != 0x50 && (w[index + 1u] & 0xf000f000u) == 0x50005000u)
                break;
            RV a = rv(p, (sint32)(4u * index), 0), b = rv(p, (sint32)(4u * (index + 2u)), 0);
            sint32 dx = abs(b.x - a.x), dy = -abs(b.y - a.y);
            sint32 sx = a.x < b.x ? 1 : -1, sy = a.y < b.y ? 1 : -1;
            sint32 steps = dx > -dy ? dx : -dy, step = 0;
            sint32 err = dx + dy, e;
            ca = packet_rgb(p, (sint32)(4u * (index - 1u)));
            cb = packet_rgb(p, (sint32)(4u * (index + 1u)));
            if (dx >= 1024 || dy <= -512)
            {
                joined = 0u;
                continue;
            }
            if (draw_observer_active)
            {
                draw_observer_part = (index - 2u) / 2u;
                gpu_observe_line(a, b, ca, cb, (p[7] & GPU_DRAW_BLEND) | (joined ? GPU_DRAW_JOINED : 0));
            }
            if (!raster_enabled())
            {
                joined = 1;
                continue;
            }
            for (;;)
            {
                uint32 color = 0u, channel;
                for (channel = 0u; channel < 3u; ++channel)
                {
                    uint32 shift = channel * 8u;
                    sint32 first = (sint32)((ca >> shift) & 255u);
                    sint32 last = (sint32)((cb >> shift) & 255u);
                    sint32 value = steps ? (first * (steps - step) + last * step) / steps : first;
                    color |= (uint32)value << shift;
                }
                if ((!joined || step) && (uint32)(a.x + raster_surface_x) < VRAM_W && (uint32)(a.y + raster_surface_y) < VRAM_H)
                {
                    if (p[7] & 2u)
                        color = semi_blend(gpu_raster_pixel(a.x, a.y), color, (active_tpage >> 5) & 3);
                    pxc(a.x, a.y, color);
                }
                if (a.x == b.x && a.y == b.y)
                    break;
                e = 2 * err;
                if (e >= dy)
                {
                    err += dy;
                    a.x += sx;
                }
                if (e <= dx)
                {
                    err += dx;
                    a.y += sy;
                }
                ++step;
            }
            // keep the shared endpoint from blending twice
            joined = 1u;
        }
        return;
    }
    if (code == 0x20)
    {
        RV a = rv(p, 8, 0), b = rv(p, 12, 0), c = rv(p, 16, 0);
        colored_triangle(a, b, c, ca, ca, ca, (p[7] & 2) != 0, 0);
        return;
    }
    if (code == 0x28)
    {
        RV a = rv(p, 8, 0), b = rv(p, 12, 0), c = rv(p, 16, 0), d = rv(p, 20, 0);
        colored_triangle(a, b, c, ca, ca, ca, (p[7] & 2) != 0, 0);
        draw_observer_part = 1;
        colored_triangle(b, c, d, ca, ca, ca, (p[7] & 2) != 0, 0);
        return;
    }
    if (code == 0x30)
    {
        RV a = rv(p, 8, 0), b = rv(p, 16, 0), c = rv(p, 24, 0);
        cb = packet_rgb(p, 12);
        cc = packet_rgb(p, 20);
        colored_triangle(a, b, c, ca, cb, cc, (p[7] & 2) != 0, 1);
        return;
    }
    if (code == 0x38)
    {
        RV a = rv(p, 8, 0), b = rv(p, 16, 0), c = rv(p, 24, 0), d = rv(p, 32, 0);
        cb = packet_rgb(p, 12);
        cc = packet_rgb(p, 20);
        cd = packet_rgb(p, 28);
        colored_triangle(a, b, c, ca, cb, cc, (p[7] & 2) != 0, 1);
        draw_observer_part = 1;
        colored_triangle(b, c, d, cb, cc, cd, (p[7] & 2) != 0, 1);
        return;
    }
    if (code == 0x24)
    {
        RV a = rv(p, 8, 12), b = rv(p, 16, 20), c = rv(p, 24, 28);
        textured_triangle(a, b, c, *(uint16 *)(p + 22), *(uint16 *)(p + 14), ca, ca, ca, p[7] & 1, (p[7] & 2) != 0);
        return;
    }
    if (code == 0x2c)
    {
        RV a = rv(p, 8, 12), b = rv(p, 16, 20), c = rv(p, 24, 28), d = rv(p, 32, 36);
        uint16 tp = *(uint16 *)(p + 22), cl = *(uint16 *)(p + 14);
        textured_triangle(a, b, c, tp, cl, ca, ca, ca, p[7] & 1, (p[7] & 2) != 0);
        draw_observer_part = 1;
        textured_triangle(b, c, d, tp, cl, ca, ca, ca, p[7] & 1, (p[7] & 2) != 0);
        return;
    }
    if (code == 0x34)
    {
        RV a = rv(p, 8, 12), b = rv(p, 20, 24), c = rv(p, 32, 36);
        uint16 tp = *(uint16 *)(p + 26), cl = *(uint16 *)(p + 14);
        cb = packet_rgb(p, 16);
        cc = packet_rgb(p, 28);
        textured_triangle(a, b, c, tp, cl, ca, cb, cc, p[7] & 1, (p[7] & 2) != 0);
        return;
    }
    if (code == 0x3c)
    {
        RV a = rv(p, 8, 12), b = rv(p, 20, 24), c = rv(p, 32, 36), d = rv(p, 44, 48);
        uint16 tp = *(uint16 *)(p + 26), cl = *(uint16 *)(p + 14);
        cb = packet_rgb(p, 16);
        cc = packet_rgb(p, 28);
        cd = packet_rgb(p, 40);
        textured_triangle(a, b, c, tp, cl, ca, cb, cc, p[7] & 1, (p[7] & 2) != 0);
        draw_observer_part = 1;
        textured_triangle(b, c, d, tp, cl, cb, cc, cd, p[7] & 1, (p[7] & 2) != 0);
        return;
    }
    if (code == 0x64 || code == 0x6c || code == 0x74 || code == 0x7c)
    {
        sint32 x, y, x0 = gpu_rectangle_coordinate((uint16)read_s16_le_at(p, 8), raster_offset_x, raster_surface_x), y0 = gpu_rectangle_coordinate((uint16)read_s16_le_at(p, 10), raster_offset_y, raster_surface_y), ww = code == 0x64 ? (sint32)((uint16)read_s16_le_at(p, 16) & 0x3ffu) : (code == 0x6c ? 1 : code == 0x74 ? 8 : 16), hh = code == 0x64 ? (sint32)((uint16)read_s16_le_at(p, 18) & 0x1ffu) : (code == 0x6c ? 1 : code == 0x74 ? 8 : 16);
        if (draw_observer_active)
            gpu_observe_rectangle(x0, y0, ww, hh, p[12], p[13], ca, (uint16)read_s16_le_at(p, 14), GPU_DRAW_TEXTURE | (p[7] & (GPU_DRAW_RAW | GPU_DRAW_BLEND)));
        if (!raster_enabled())
            return;
        for (y = 0; y < hh; y++)
            for (x = 0; x < ww; x++)
            {
                sint32 transparent;
                uint16 t = texel_indexed(p[12] + x, p[13] + y, active_tpage, *(uint16 *)(p + 14), &transparent);
                if (!transparent && x0 + x >= raster_clip_x0 && x0 + x < raster_clip_x1 && y0 + y >= raster_clip_y0 && y0 + y < raster_clip_y1 && (uint32)(x0 + x + raster_surface_x) < VRAM_W && (uint32)(y0 + y + raster_surface_y) < VRAM_H)
                {
                    uint32 color = modulate(t, p[4], p[5], p[6], p[7] & 1);
                    if ((p[7] & 2) && (t & 0x8000))
                        color = semi_blend(gpu_raster_pixel(x0 + x, y0 + y), color, (active_tpage >> 5) & 3);
                    pxc(x0 + x, y0 + y, color);
                }
            }
        return;
    }
    if (code == 0x60 || code == 0x68 || code == 0x70 || code == 0x78)
    {
        sint32 x, y, x0 = gpu_rectangle_coordinate((uint16)read_s16_le_at(p, 8), raster_offset_x, raster_surface_x), y0 = gpu_rectangle_coordinate((uint16)read_s16_le_at(p, 10), raster_offset_y, raster_surface_y), ww = code == 0x60 ? (sint32)((uint16)read_s16_le_at(p, 12) & 0x3ffu) : (code == 0x68 ? 1 : code == 0x70 ? 8 : 16), hh = code == 0x60 ? (sint32)((uint16)read_s16_le_at(p, 14) & 0x1ffu) : (code == 0x68 ? 1 : code == 0x70 ? 8 : 16);
        if (draw_observer_active)
            gpu_observe_rectangle(x0, y0, ww, hh, 0, 0, ca, 0, p[7] & GPU_DRAW_BLEND);
        if (!raster_enabled())
            return;
        for (y = 0; y < hh; y++)
            for (x = 0; x < ww; x++)
            {
                uint32 color = ca;
                if ((uint32)(x0 + x + raster_surface_x) >= VRAM_W || (uint32)(y0 + y + raster_surface_y) >= VRAM_H)
                    continue;
                if (p[7] & 2)
                    color = semi_blend(gpu_raster_pixel(x0 + x, y0 + y), color, (active_tpage >> 5) & 3);
                pxc(x0 + x, y0 + y, color);
            }
        return;
    }
    if (draw_observer_active)
        draw_observer(draw_observer_context, NULL);
#if !defined(NDEBUG)
    {
        static uint8 reported[256];
        if (!reported[p[7]])
        {
            reported[p[7]] = 1u;
    #ifndef NDEBUG
            fprintf(stderr, "gpu_unsupported_primitive address=%08x tag=%08x code=%02x words=%u\n", gpu_debug_packet_address, gpu_debug_packet_tag, p[7], gpu_debug_packet_tag >> 24);
    #endif
        }
    }
#endif
}

static void gpu_port_clear_fifo(void)
{
    if (gpu_port.upload.active)
        xport_device_trace_complete(&gpu_port.upload, 0);
    gpu_port.count = gpu_port.needed = gpu_port.polyline = 0;
    gpu_port.cursor = gpu_port.transfer = 0;
}

static uint32 gpu_port_pixel_address(void)
{
    uint32 x = (gpu_port.x + gpu_port.cursor % gpu_port.width) & 1023;
    uint32 y = (gpu_port.y + gpu_port.cursor / gpu_port.width) & 511;
    return y * 1024 + x;
}

static sint32 gpu_port_gp0(uint32 value)
{
    uint32 command, vertices, index;
    if (gpu_port.transfer == 2)
        return 0;
    if (gpu_port.transfer == 1)
    {
        uint32 first_row = gpu_port.y + gpu_port.cursor / gpu_port.width;
        for (index = 0; index < 2; ++index)
        {
            uint32 address = gpu_port_pixel_address();
            uint16 pixel = (uint16)(value >> (index * 16));
            if (!(gpu_port.mask & 2) || !(VRAM[address] & 0x8000))
            {
                VRAM[address] = pixel | ((gpu_port.mask & 1) << 15);
                if (gpu_port.upload.active)
                    xport_device_trace_stage(&gpu_port.upload, XPORT_DEVICE_WRITE, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_NONE, 0, XPORT_DEVICE_REGION_VRAM, address * 2, 2, 3);
            }
            if (++gpu_port.cursor == gpu_port.width * gpu_port.height)
            {
                gpu_port.transfer = 0;
                if (gpu_port.upload.active)
                    xport_device_trace_complete(&gpu_port.upload, 1);
                break;
            }
        }
        gpu_vram_invalidate_rows((sint32)first_row, 2);
        return 1;
    }
    if (!gpu_port.count)
    {
        command = value >> 24;
        /* Gouraud polylines and this line alias are not implemented by the raster core */
        if ((command & 0xF8) == 0x58 || (command & 0xFC) == 0x54)
            return 0;
        gpu_port.needed = 1;
        if ((command & 0xE0) == 0x20)
        {
            vertices = command & 8 ? 4 : 3;
            gpu_port.needed = 1 + vertices * (1 + ((command & 4) != 0)) + (command & 16 ? vertices - 1 : 0);
        }
        else if ((command & 0xE0) == 0x40)
        {
            gpu_port.needed = command & 16 ? 4 : 3;
            gpu_port.polyline = (command & 8) != 0;
        }
        else if ((command & 0xE0) == 0x60)
            gpu_port.needed = 2 + ((command & 4) != 0) + ((command & 0x18) == 0);
        else if ((command & 0xE0) == 0x80)
            gpu_port.needed = 4;
        else if ((command & 0xE0) == 0xA0 || (command & 0xE0) == 0xC0 || command == 2)
            gpu_port.needed = 3;
        else if (command > 0x1F && (command < 0xE0 || command > 0xEF))
            return 0;
    }
    if (gpu_port.count == 255)
        return 0;
    gpu_port.packet[++gpu_port.count] = value;
    command = gpu_port.packet[1] >> 24;
    if (gpu_port.count < gpu_port.needed)
        return 1;
    if (gpu_port.polyline)
    {
        uint32 stride = command & 16 ? 2 : 1;
        if (gpu_port.count == gpu_port.needed || ((gpu_port.count - gpu_port.needed - 1) % stride) || (value & 0xF000F000) != 0x50005000)
            return 1;
    }
    if ((command & 0xE0) == 0xA0 || (command & 0xE0) == 0xC0)
    {
        gpu_port.x = gpu_port.packet[2] & 1023;
        gpu_port.y = (gpu_port.packet[2] >> 16) & 511;
        gpu_port.width = ((gpu_port.packet[3] - 1) & 1023) + 1;
        gpu_port.height = (((gpu_port.packet[3] >> 16) - 1) & 511) + 1;
        gpu_port.cursor = 0;
        gpu_port.transfer = (command & 0xE0) == 0xA0 ? 1 : 2;
        if (gpu_port.transfer == 1 && xport_device_trace_enabled())
        {
            xport_device_trace_begin(&gpu_port.upload, 0, XPORT_DEVICE_GPU, XPORT_DEVICE_VRAM_UPLOAD, XPORT_DEVICE_DIRECTION_TO_DEVICE, 2, command);
            xport_device_trace_stage(&gpu_port.upload, XPORT_DEVICE_SUBMIT, XPORT_DEVICE_EVIDENCE_CANDIDATE, XPORT_DEVICE_REGION_NONE, 0, XPORT_DEVICE_REGION_VRAM, (gpu_port.y * 1024 + gpu_port.x) * 2, gpu_port.width * gpu_port.height * 2, 3);
        }
    }
    else if (command == 0x1F)
    {
        gpu_port.irq = 1;
    }
    else if (command == 0xE6)
        gpu_port.mask = value & 3;
    else if (command == 0 || command == 1 || (command >= 3 && command <= 0x1E) || command == 0xE0 || (command >= 0xE7 && command <= 0xEF))
    {
        /* NOP mirrors and texture-cache invalidation need no raster work */
    }
    else
    {
        /* Masked VRAM copies remain outside the supported port contract */
        if (gpu_port.mask && (command & 0xe0u) == 0x80u)
            return 0;
        gpu_port.packet[0] = gpu_port.count << 24;
        gpu_draw_command(gpu_port.packet);
    }
    gpu_port.count = gpu_port.needed = gpu_port.polyline = 0;
    return 1;
}

static sint32 gpu_port_gp1(uint32 value)
{
    uint32 command = (value >> 24) & 63;
    uint32 index = value & 15;
    if (command == 0)
    {
        gpu_port_clear_fifo();
        gpu_reset_graph_state();
        memset(&gpu_port, 0, sizeof(gpu_port));
        gpu_port.disabled = 1;
        gpu_port.horizontal_range = 0xC60260;
        raster_clip_x1 = raster_clip_y1 = 1;
        display_state = 2;
    }
    else if (command == 1)
        gpu_port_clear_fifo();
    else if (command == 2)
        gpu_port.irq = 0;
    else if (command == 3)
    {
        gpu_port.disabled = value & 1;
        display_state = (display_state & ~2) | (gpu_port.disabled << 1);
    }
    else if (command == 4)
        gpu_port.direction = value & 3;
    else if (command >= 5 && command <= 8)
    {
        gpu_scanout_poll();
        gpu_scanout_command(&native_scanout, (command << 24) | (value & 0xFFFFFF));
        if (command == 5)
        {
            display_x = value & 1023;
            display_y = (value >> 10) & 511;
        }
        else if (command == 6)
            gpu_port.horizontal_range = value & 0xFFFFFF;
        else if (command == 8)
        {
            static const uint32 widths[4] = {256, 320, 512, 640};
            display_width = value & 64 ? 368 : widths[value & 3];
            display_height = (value & 0x24) == 0x24 ? 480 : 240;
            display_state = (display_state & ~4) | ((value & 16) >> 2);
        }
    }
    else if (command >= 0x10 && command <= 0x1F)
    {
        if (index == 2)
            gpu_port.latch = texture_window;
        else if (index == 3)
            gpu_port.latch = (raster_clip_x0 + raster_surface_x) | ((raster_clip_y0 + raster_surface_y) << 10);
        else if (index == 4)
            gpu_port.latch = (raster_clip_x1 - 1 + raster_surface_x) | ((raster_clip_y1 - 1 + raster_surface_y) << 10);
        else if (index == 5)
            gpu_port.latch = ((raster_offset_x + raster_surface_x) & 2047) | (((raster_offset_y + raster_surface_y) & 2047) << 11);
        else if (index == 7)
            gpu_port.latch = 2;
        else if (index == 8)
            gpu_port.latch = 0;
    }
    return 1;
}

sint32 gpu_port_read(uint32 offset, uint32 *value)
{
    uint32 index, status, ready, mode;
    if (!value || (offset != 0 && offset != 4))
        return 0;
    if (!offset)
    {
        if (gpu_port.transfer == 2)
        {
            gpu_render_list_flush_suspended();
            gpu_vram_access(NULL, NULL);
            gpu_port.latch = 0;
            for (index = 0; index < 2; ++index)
            {
                gpu_port.latch |= (uint32)VRAM[gpu_port_pixel_address()] << (index * 16);
                if (++gpu_port.cursor == gpu_port.width * gpu_port.height)
                {
                    gpu_port.transfer = 0;
                    break;
                }
            }
        }
        *value = gpu_port.latch;
        return 1;
    }
    gpu_scanout_poll();
    mode = native_scanout.mode;
    ready = gpu_port.transfer != 2 && gpu_port.count < 255;
    status = (active_tpage & 0x7FF) | (gpu_port.mask << 11) | ((mode & 32 ? native_scanout.field : 1) << 13) | ((mode & 128) << 7) | ((mode & 64) << 10) | ((mode & 63) << 17) | (gpu_port.disabled << 23) | (gpu_port.irq << 24) | (gpu_port.direction << 29);
    status |= (gpu_port.transfer == 2 ? 0x08000000 : 0) | (ready << 28);
    if (!gpu_port.count && !gpu_port.transfer)
        status |= 0x04000000;
    if ((gpu_port.direction == 3 && gpu_port.transfer == 2) || ((gpu_port.direction == 1 || gpu_port.direction == 2) && ready))
        status |= 0x02000000;
    if (native_scanout.line >= native_scanout.start_y && native_scanout.line < native_scanout.end_y)
        status |= (uint32)gpu_scanout_ode(&native_scanout) << 31;
    *value = status;
    return 1;
}

sint32 gpu_port_write(uint32 offset, uint32 value)
{
    gpu_render_list_invalidate();
    gpu_vram_access(NULL, NULL);
    if (offset == 0)
        return gpu_port_gp0(value);
    if (offset == 4)
        return gpu_port_gp1(value);
    return 0;
}

void gpu_begin(void)
{
}

static uint32 soft_reset_head, soft_reset_tail;

sint32 gpu_bind_soft_reset(uint32 queue_head, uint32 queue_tail)
{
    uint32 addresses[2] = {queue_head, queue_tail}, index;
    for (index = 0u; index < 2u; ++index)
    {
        uint32 segment = addresses[index] >> 29;
        uint32 physical = addresses[index] & 0x1fffffffu;
        if ((segment != 0u && segment != 4u && segment != 5u) || (physical & 3u) || physical > PSX_DRAM_SIZE - 4u)
            return 0;
    }
    if ((queue_head & 0x1fffffffu) == (queue_tail & 0x1fffffffu))
        return 0;
    soft_reset_head = queue_head;
    soft_reset_tail = queue_tail;
    return 1;
}

sint32 ResetGraph(sint32 mode)
{
#if defined(XPORT_GPU_RESET_PSYQ43) && XPORT_GPU_RESET_PSYQ43
    if (!psyq_bound && !transfer_observer && !linked_submit && !sync_sample && !soft_reset_head && !soft_reset_tail)
    {
        sint32 reset_mode = mode & 7;
        sint32 full_environment = reset_mode == 0 || reset_mode == 3 || reset_mode == 5;
        sint32 hard_reset = reset_mode == 0 || reset_mode == 5;
        if (full_environment)
            ResetCallback();
        gpu_cancel_native_linked();
        if (hard_reset)
            gpu_port_gp1(0);
        else
        {
            gpu_port_gp1(0x02000000);
            gpu_port_gp1(0x01000000);
        }
        if (full_environment)
        {
            graph_debug_level = 0;
            gpu_graph_control.type = 0;
            gpu_graph_control.queue_enabled = 1;
            gpu_graph_control.reverse = 0;
            native_disp_cached = native_draw_cached = 0;
        }
        if (hard_reset)
        {
            memset(gpu_graph_control.command_cache, 0, sizeof(gpu_graph_control.command_cache));
            if (!xport_is_headless())
                return xport_window_init() ? 0 : -1;
        }
        return 0;
    }
#endif
    if (mode == 1 && transfer_observer && soft_reset_head && soft_reset_tail && !linked_submit)
    {
        uint32 command = 0x02000000u;
        gpu_cancel_native_linked();
        // Synchronous observation has no active DMA transfer to cancel
        *(uint32 *)psx_addr(soft_reset_tail, 4u) = 0u;
        *(uint32 *)psx_addr(soft_reset_head, 4u) = 0u;
        transfer_observer(transfer_observer_context, 1u, 4u, &command, 1u);
        command = 0x01000000u;
        transfer_observer(transfer_observer_context, 1u, 4u, &command, 1u);
        return 0;
    }
    if (mode == 1 && !transfer_observer && !linked_submit && !sync_sample && soft_reset_head && soft_reset_tail)
    {
        gpu_cancel_native_linked();
        /* Native packets complete synchronously, with no active DMA or partial FIFO */
        *(uint32 *)psx_addr(soft_reset_tail, 4u) = 0u;
        *(uint32 *)psx_addr(soft_reset_head, 4u) = 0u;
        if (!psx_irq_native_acknowledge(1u << 3))
            return -1;
        gpu_psyq_gp1(0x02000000u);
        gpu_psyq_gp1(0x01000000u);
        return 0;
    }
    if ((mode & 7) == 3 && !linked_submit && !sync_sample)
    {
        static const uint32 commands[] = {0x02000000u, 0x01000000u};
        uint32 i;
        gpu_cancel_native_linked();
        if (soft_reset_head && soft_reset_tail)
        {
            *(uint32 *)psx_addr(soft_reset_tail, 4u) = 0u;
            *(uint32 *)psx_addr(soft_reset_head, 4u) = 0u;
        }
        // native submissions have no outstanding hardware DMA
        for (i = 0; i < sizeof(commands) / sizeof(commands[0]); ++i)
        {
            gpu_port_gp1(commands[i]);
            if (transfer_observer)
                transfer_observer(transfer_observer_context, 1u, 4u, commands + i, 1u);
        }
        gpu_graph_control.type = 0;
        gpu_graph_control.queue_enabled = 1;
        gpu_graph_control.reverse = 0;
        native_disp_cached = native_draw_cached = 0;
        return 0;
    }
    gpu_unobserved_transfer();
    if (mode != 0)
        return -1;
    gpu_cancel_native_linked();
    gpu_reset_graph_state();
    if (xport_is_headless())
        return 0;
    return xport_window_init() ? 0 : -1;
}

sint32 SetGraphDebug(sint32 level)
{
    sint32 previous = graph_debug_level;
    graph_debug_level = level;
    return previous;
}

sint32 SetGraphReverse(sint32 reverse)
{
    uint8 previous = gpu_graph_control.reverse;
    uint32 mode;
    gpu_graph_control.reverse = (uint8)reverse;
    mode = _getctl(8);
    _ctl(mode | (gpu_graph_control.reverse != 0 ? 0x08000080 : 0x08000000));
    if (GetGraphType() == 2)
        _ctl(gpu_graph_control.reverse != 0 ? 0x20000501 : 0x20000504);
    return previous;
}

sint32 SetGraphQue(sint32 enabled)
{
    uint8 previous = gpu_graph_control.queue_enabled;
    if (enabled != gpu_graph_control.queue_enabled)
    {
        ResetGraph(1);
        gpu_graph_control.queue_enabled = (uint8)enabled;
        DMACallback(2, NULL);
    }
    return previous;
}

uint32 _status(void)
{
    return r_u32(0x1F801814u);
}

uint32 gpu_psyq_display_origin_x(uint32 environment, uint32 graph_type_address, uint32 reverse_address)
{
    uint32 type = r_u8(graph_type_address);
    sint32 width;
    sint32 x;

    if (type == 1)
    {
        if (r_u8(reverse_address) != 0)
        {
            width = r_s16(environment + 4);
            x = r_s16(environment);
            return (uint32)(1024 - width - x);
        }
    }
    else if (type == 2)
    {
        if (r_u8(reverse_address) != 0)
        {
            width = (sint16)r_u16(environment + 4);
            x = r_s16(environment);
            return (uint32)(1024 - width / 2 - x);
        }
        x = (sint16)r_u16(environment);
        return (uint32)(x / 2);
    }
    return (uint32)(sint32)r_s16(environment);
}

void _ctl(uint32 command)
{
    w_u32(0x1F801814u, command);
    gpu_graph_control.command_cache[command >> 24] = (uint8)command;
}

uint32 _getctl(uint32 command)
{
    if (command >= sizeof(gpu_graph_control.command_cache))
    {
#ifndef NDEBUG
        fprintf(stderr, "xport: Invalid GPU control cache index %u\n", command);
#else
        (void)0;
#endif
        abort();
    }
    return gpu_graph_control.command_cache[command];
}

sint32 GetGraphType(void)
{
    if (psyq_bound && psyq_binding.native_graph_type)
        return (sint32)(uint8)*psyq_binding.native_graph_type;
    // Native rasterizer models the standard PS1 GPU
    if (xport_gpu_graph_type_address == 0u)
        return 0;
    return (sint32)r_u8(xport_gpu_graph_type_address);
}

sint32 DrawSync(sint32 mode)
{
    if (sync_sample)
    {
        uint32 dma, status, pending, remaining = sync_budget;
        sint32 result = -1;
        if (sync_failed || sync_running)
        {
            sync_failed = 1;
            return -1;
        }
        sync_running = 1;
        if (mode)
        {
            pending = (gpu_u32(sync_head) - gpu_u32(sync_tail)) & 63u;
            if (pending && (sync_pump(sync_context) != 1 || sync_failed))
                goto sync_done;
            if (sync_sample(sync_context, &dma, &status) != 1 || sync_failed)
                goto sync_done;
            result = (sint32)pending;
            if (!pending && ((dma & 0x01000000u) || !(status & 0x04000000u)))
                result = 1;
        }
        else
        {
            if (sync_timeout_bound && gpu_psyq_timeout_begin(&sync_timeout) != 1)
                goto sync_done;
            while (gpu_u32(sync_head) != gpu_u32(sync_tail))
            {
                if (!remaining-- || sync_pump(sync_context) != 1 || sync_failed)
                    goto sync_done;
                if (sync_timeout_bound && gpu_psyq_timeout_check(&sync_timeout) != 1)
                    goto sync_done;
                if (gpu_u32(sync_head) != gpu_u32(sync_tail) && (sync_wait(sync_context) != 1 || sync_failed))
                    goto sync_done;
            }
            for (;;)
            {
                if (sync_sample(sync_context, &dma, &status) != 1 || sync_failed)
                    goto sync_done;
                if (!(dma & 0x01000000u) && (status & 0x04000000u))
                    break;
                if (sync_timeout_bound && gpu_psyq_timeout_check(&sync_timeout) != 1)
                    goto sync_done;
                if (!remaining-- || sync_wait(sync_context) != 1 || sync_failed)
                    goto sync_done;
            }
            result = 0;
        }
    sync_done:
        sync_running = 0;
        if (result < 0)
            sync_failed = 1;
        return result;
    }
    return mode == 0 || mode == 1 ? 0 : -1;
}

void SetDispMask(sint32 enabled)
{
    if (psyq_bound)
    {
        if (!enabled)
            memset(psyq_binding.native_state ? (void *)&psyq_binding.native_state->display_cache : psx_addr(psyq_binding.display_cache, 20u), 0xff, 20u);
        gpu_psyq_gp1(enabled ? 0x03000000u : 0x03000001u);
    }
    else
        gpu_unobserved_transfer();
    display_state = (display_state & ~2u) | (enabled ? 0u : 2u);
}

static uint32 gpu_raster_pixel(sint32 x, sint32 y)
{
    sint32 vram_x = x + raster_surface_x;
    sint32 vram_y = y + raster_surface_y;
    if ((uint32)vram_x >= VRAM_W || (uint32)vram_y >= VRAM_H)
        return 0;
    return rgb555(VRAM[vram_y * VRAM_W + vram_x]);
}

/* Host PsyQ DrawOTagEnv adaptation, not a replacement decompilation of the SDK.
 * The caller supplies the VRAM origin of the draw surface (not the displayed
 * surface). This preserves relative clip/offset changes in the 320x240 window.
 * Dithering, draw-to-display inhibition and GPU mask bits remain WIP. */
static void gpu_draw_env_native(const DRAWENV *environment, sint32 surface_x, sint32 surface_y)
{
    const uint8 *e = (const uint8 *)environment;
    sint32 x, y;
    gpu_render_list_invalidate();
    raster_surface_x = surface_x;
    raster_surface_y = surface_y;
    raster_clip_x0 = read_s16_le_at(e, 0) - surface_x;
    raster_clip_y0 = read_s16_le_at(e, 2) - surface_y;
    raster_clip_x1 = raster_clip_x0 + read_s16_le_at(e, 4);
    raster_clip_y1 = raster_clip_y0 + read_s16_le_at(e, 6);
    raster_offset_x = read_s16_le_at(e, 8) - surface_x;
    raster_offset_y = read_s16_le_at(e, 10) - surface_y;
    active_tpage = (uint16)read_s16_le_at(e, 20);
    active_draw_flags = (e[22] ? 0x200u : 0u) | (e[23] ? 0x400u : 0u);
    /* Pack the PsyQ texture-window fields into a GP0 command */
    texture_window = (((uint32)(-read_s16_le_at(e, 16)) & 255u) >> 3) | ((((uint32)(-read_s16_le_at(e, 18)) & 255u) >> 3) << 5) | ((uint32)(e[12] >> 3) << 10) | ((uint32)(e[14] >> 3) << 15);
    if (e[24] && raster_enabled())
    {
        const PSX_RECT write = environment->clip;
        gpu_vram_access(gpu_port.mask & 2u ? &write : NULL, &write);
        uint32 color = (uint32)e[25] << 16 | (uint32)e[26] << 8 | e[27];
        for (y = raster_clip_y0; y < raster_clip_y1; y++)
            for (x = raster_clip_x0; x < raster_clip_x1; x++)
                pxc(x, y, color);
    }
}

sint32 gpu_render_list_replay(const GpuRenderList *list)
{
    uint16 page = active_tpage, flags = active_draw_flags;
    uint32 window = texture_window, mask = gpu_port.mask;
    sint32 raster = frame_raster, observer_active = draw_observer_active;
    uint32 observer_part = draw_observer_part;
    sint32 saved[8] = {raster_clip_x0, raster_clip_y0, raster_clip_x1, raster_clip_y1, raster_offset_x, raster_offset_y, raster_surface_x, raster_surface_y};
    size_t cursor;
    uint32 i;
    if (!list || !list->valid || list->generation != render_list_generation || render_list_capture || render_list_replaying || render_list_preparing)
        return 0;
    for (i = 0; i < list->slot_count; ++i)
        if (list->slots[i].seen && !list->slots[i].resolved && !gpu_render_list_prepare_packets(&list->slots[i]))
            return 0;
    render_list_replaying = 1;
    render_texture_source = list->textures.count ? &list->textures : NULL;
    frame_raster = 1;
    if (list->live_state)
        draw_observer_active = 0;
    gpu_vram_invalidate();
    if (list->live_state)
        gpu_apply_raster(&list->initial);
    else
    {
        gpu_port.mask = (list->initial.draw_flags >> 11) & 3;
        gpu_draw_env_native(&list->environment, 0, 0);
    }
    for (cursor = 0; cursor < list->count; cursor += (list->words[cursor] >> 24) + 1)
    {
        if (list->words[cursor] >> 24)
            gpu_draw_command(list->words + cursor);
        else
        {
            uint32 slot = list->words[cursor];
            if (slot >= list->slot_count || list->slots[slot].offset != cursor)
                abort();
            const GpuDeferredPolygon *deferred = &list->slots[slot];
            uint32 *packets = deferred->packet;

            for (size_t packet = 0; packet < deferred->packet_words; packet += (packets[packet] >> 24) + 1)
                gpu_draw_command(packets + packet);
            if (deferred->prepare && deferred->page_effect)
                gpu_set_polygon_tpage(deferred->page);
        }
    }
    active_tpage = page;
    active_draw_flags = flags;
    texture_window = window;
    gpu_port.mask = mask;
    raster_clip_x0 = saved[0];
    raster_clip_y0 = saved[1];
    raster_clip_x1 = saved[2];
    raster_clip_y1 = saved[3];
    raster_offset_x = saved[4];
    raster_offset_y = saved[5];
    raster_surface_x = saved[6];
    raster_surface_y = saved[7];
    draw_observer_active = observer_active;
    draw_observer_part = observer_part;
    frame_raster = raster;
    render_texture_source = NULL;
    render_list_replaying = 0;
    return 1;
}

void gpu_draw_env(uint32 env, sint32 surface_x, sint32 surface_y)
{
    gpu_draw_env_native((DRAWENV *)psx_addr(env, sizeof(DRAWENV)), surface_x, surface_y);
}

static sint32 gpu_env_clamp(sint32 value, sint32 limit)
{
    if (value < 0)
        return 0;
    return value > limit - 1 ? limit - 1 : value;
}

static uint32 gpu_env_clip(uint32 command, sint32 x, sint32 y, uint32 wide)
{
    uint32 mask = wide ? 4095u : 1023u, shift = wide ? 12u : 10u;
    x = gpu_env_clamp((sint16)x, VRAM_W);
    y = gpu_env_clamp((sint16)y, VRAM_H);
    return command | ((uint32)x & mask) | (((uint32)y & mask) << shift);
}

static void gpu_observe_prim_port(const uint32 *words, uint32 count)
{
    uint32 index, command = 0x04000000;
    if (!transfer_observer)
        return;
    transfer_observer(transfer_observer_context, 1, 4, &command, 1);
    for (index = 1; index <= count; ++index)
        transfer_observer(transfer_observer_context, 0, 0, words + index, 1);
}

/* 700A0 packet writes and 6F828 cache copy, audited from actual MIPS.
 * DMA/interrupt queue bookkeeping remains a separate host SDK adaptation. */
static void gpu_put_draw_env_native(DRAWENV *environment, sint32 surface_x, sint32 surface_y, sint32 native_observation)
{
    uint8 *e = (uint8 *)environment;
    uint8 *packet = e + 28;
    uint32 wide = 0;
    uint32 mask = wide ? 4095u : 2047u, shift = wide ? 12u : 11u, mode, count = 6;
    sint32 x, y, w, h;
    (environment->dr_env.code[0] = gpu_env_clip(0xe3000000u, read_s16_le_at(e, 0), read_s16_le_at(e, 2), wide));
    (environment->dr_env.code[1] = gpu_env_clip(0xe4000000u, (sint16)((uint16)read_s16_le_at(e, 0) + (uint16)read_s16_le_at(e, 4) - 1), (sint16)((uint16)read_s16_le_at(e, 2) + (uint16)read_s16_le_at(e, 6) - 1), wide));
    (environment->dr_env.code[2] = 0xe5000000u | ((uint32)read_s16_le_at(e, 8) & mask) | (((uint32)read_s16_le_at(e, 10) & mask) << shift));
    mode = 0xe1000000u | ((uint16)read_s16_le_at(e, 20) & (wide ? 0x27ffu : 0x9ffu));
    if (e[22])
        mode |= wide ? 0x800u : 0x200u;
    if (e[23])
        mode |= wide ? 0x1000u : 0x400u;
    (environment->dr_env.code[3] = mode);
    (environment->dr_env.code[4] = 0xe2000000u | (((uint32)-read_s16_le_at(e, 16) & 255u) >> 3) | ((((uint32)-read_s16_le_at(e, 18) & 255u) >> 3) << 5) | ((uint32)(e[12] >> 3) << 10) | ((uint32)(e[14] >> 3) << 15));
    (environment->dr_env.code[5] = 0xe6000000u);
    if (e[24])
    {
        x = read_s16_le_at(e, 0);
        y = read_s16_le_at(e, 2);
        w = (sint16)gpu_env_clamp(read_s16_le_at(e, 4), VRAM_W);
        h = (sint16)gpu_env_clamp(read_s16_le_at(e, 6), VRAM_H);
        mode = 0x02000000u;
        if (((uint32)x & 63u) || ((uint32)w & 63u))
        {
            mode = 0x60000000u;
            x = (sint16)(x - read_s16_le_at(e, 8));
            y = (sint16)(y - read_s16_le_at(e, 10));
        }
        (environment->dr_env.code[6] = mode | e[25] | ((uint32)e[26] << 8) | ((uint32)e[27] << 16));
        (environment->dr_env.code[7] = (uint16)x | ((uint32)(uint16)y << 16));
        (environment->dr_env.code[8] = (uint16)w | ((uint32)(uint16)h << 16));
        count = 9;
    }
    xport_store_u8(packet + 3, (uint8)count);
    environment->dr_env.tag |= 0x00ffffffu;
    if (linked_submit)
    {
        uint32 address;
        const void *words = packet;
        if (!gpu_guest_address(words, &address) || address > PSX_DRAM_SIZE - 64u || (address & 3u) || linked_submit(linked_submit_context, address, 64u) != 1)
            linked_submit_failed = 1;
    }
    else if (transfer_observer)
    {
        if (native_observation)
            gpu_observe_prim_port((const uint32 *)packet, count);
        else
        {
            uint32 address = 0;
            const uint32 *words = (const uint32 *)packet;
            sint32 native = !gpu_guest_address(words, &address);
            gpu_observe_dma_direction();
            gpu_observe_ot(address, words, native);
        }
    }
    if (!linked_submit)
        gpu_draw_env_native(environment, surface_x, surface_y);
    if (psyq_bound)
        memcpy(psyq_binding.native_state ? (void *)&psyq_binding.native_state->draw_cache : psx_addr(psyq_binding.draw_cache, 92u), environment, 92u);
    else
    {
        memcpy(&native_draw_cache, environment, sizeof(native_draw_cache));
        native_draw_cached = 1u;
    }
}

void gpu_put_draw_env(uint32 env, sint32 surface_x, sint32 surface_y)
{
    gpu_put_draw_env_native((DRAWENV *)psx_addr(env, sizeof(DRAWENV)), surface_x, surface_y, 0);
}

void gpu_packet(void *packet)
{
    XportDeviceOperation operation = {0};
    uint32 source_offset = 0u;
    XportDeviceRegion source_region = XPORT_DEVICE_REGION_NONE;
    uint32 command = packet ? ((const uint32 *)packet)[0] >> 24 : 0u;
    gpu_unobserved_transfer();
    if (xport_device_trace_enabled() && packet)
    {
        source_region = gpu_trace_pointer(packet, 4u, &source_offset);
        xport_device_trace_begin(&operation, 0u, XPORT_DEVICE_GPU, XPORT_DEVICE_GPU_PACKET, XPORT_DEVICE_DIRECTION_TO_DEVICE, 2u, command);
        xport_device_trace_stage(&operation, XPORT_DEVICE_SUBMIT, XPORT_DEVICE_EVIDENCE_EXACT, source_region, source_offset, XPORT_DEVICE_REGION_NONE, 0u, 0u, 0u);
        xport_device_trace_stage(&operation, XPORT_DEVICE_FETCH, XPORT_DEVICE_EVIDENCE_EXACT, source_region, source_offset, XPORT_DEVICE_REGION_NONE, 0u, 4u, 0xffffffffu);
    }
    draw_prim(packet);
    if (operation.active)
    {
        xport_device_trace_stage(&operation, XPORT_DEVICE_RASTER_COMPLETE, XPORT_DEVICE_EVIDENCE_CANDIDATE, source_region, source_offset, XPORT_DEVICE_REGION_VRAM, 0u, 0u, 0u);
        xport_device_trace_complete(&operation, 1);
    }
}

void DrawPrim(void *primitive)
{
    uint32 count = 0;
    if (transfer_observer)
    {
        uint32 address;
        const uint32 *words = (const uint32 *)primitive;
        if (!gpu_guest_address(primitive, &address) || (address & 3u) || address > PSX_DRAM_SIZE - 4u)
        {
            gpu_unobserved_transfer();
            return;
        }
        count = words[0] >> 24;
        if (count > (PSX_DRAM_SIZE - address - 4u) / 4u)
        {
            gpu_unobserved_transfer();
            return;
        }
        DrawSync(0);
        gpu_observe_prim_port(words, count);
        if (!count)
            return;
    }
    else
        DrawSync(0);
    draw_prim(primitive);
}

void DrawPrimNative(void *primitive, size_t bytes)
{
    const uint32 *words = (const uint32 *)primitive;
    uint32 count;
    if (!primitive || ((uintptr)primitive & 3) || bytes < sizeof(uint32))
        abort();
    count = words[0] >> 24;
    if (count > (bytes - sizeof(uint32)) / sizeof(uint32))
        abort();
    DrawSync(0);
    gpu_observe_prim_port(words, count);
    if (count)
        draw_prim(primitive);
}

/* Host DMA adapter: consume PSX address tags, never native pointer tags. */
static sint32 gpu_draw_linked_dma(uint32 *ot)
{
    GpuNativeLinkedCursor cursor = {0};
    cursor.previous = native_linked_cursor;
    native_linked_cursor = &cursor;
    gpu_draw_linked_dma_body(ot, &cursor);
    native_linked_cursor = cursor.previous;
    return !cursor.paused;
}

static void gpu_draw_linked_packet(uint32 *packet, sint32 native)
{
    if (native && draw_only_filter && (packet[1] >> 29) == 1 && draw_only_filter(draw_only_context, packet))
    {
        if (draw_observer_active)
        {
            GpuRenderList *capture = render_list_capture;
            sint32 raster = frame_raster;
            uint16 page = active_tpage;

            render_list_capture = NULL;
            frame_raster = 0;
            draw_observer_only = 1;
            draw_prim(packet);
            draw_observer_only = 0;
            active_tpage = page;
            frame_raster = raster;
            render_list_capture = capture;
        }
        return;
    }
    draw_prim(packet);
}

static void gpu_draw_linked_dma_body(uint32 *ot, GpuNativeLinkedCursor *cursor)
{
    uint32 head;
    uint32 count = 0;
    sint32 native = !gpu_guest_address(ot, &head);
    uint32 native_segment = 0;
    gpu_observe_dma_direction();
    if (native)
    {
        if (gpu_packet_range_address(ot, &head))
            native = 0;
        else
        {
#if defined(AP_X64)
            // Native chains must use explicit registered ranges on x64
            abort();
#else
            head = (uint32)(intptr)ot;
#endif
            native_segment = head & 0xff000000u;
        }
    }
    while (!cursor->paused && (head & 0xffffffu) != 0xffffffu)
    {
        uint32 link = head & 0xffffffu;
        uint32 address = native ? native_segment | link : link;
        uint32 *packet = 0;
        uint32 tag;
        sint32 packet_native = native;
        uint32 registered_bytes = 0;
#if !defined(NDEBUG)
        size_t packet_size;
#endif
        if ((address & 3u) || count++ >= 65536)
        {
#if !defined(NDEBUG)
    #ifndef NDEBUG
            fprintf(stderr, "gpu_link_failure reason=head address=%08x head=%08x count=%u native=%d\n", address, head, count, native);
    #endif
#endif
            if (transfer_observer)
                transfer_observation_failed = 1;
            return;
        }
        if (!native || count > 1u)
            registered_bytes = gpu_packet_range_pointer(link, &packet);
        if (registered_bytes)
        {
            native = 0;
            packet_native = 1;
        }
        if (!registered_bytes && native && !xport_memory_readable((const void *)(intptr)address, sizeof(*packet)))
        {
            /* Translated callers pass a native OT pointer whose links remain guest addresses */
            native = 0;
            packet_native = 0;
            address = link;
        }
        if (!registered_bytes && !native && address >= PSX_DRAM_SIZE && (address < 0x1f800000u || address >= 0x1f800400u))
        {
            if (!gpu_native_low24_to_guest(link, &address))
            {
                if (!gpu_native_dma_pointer(link, &packet))
                {
#if !defined(NDEBUG)
    #ifndef NDEBUG
                    fprintf(stderr, "gpu_link_failure reason=resolve address=%08x head=%08x link=%08x count=%u native=%d\n", address, head, link, count, native);
    #endif
#endif
                    if (transfer_observer)
                        transfer_observation_failed = 1;
                    return;
                }
                packet_native = 1;
            }
        }
        if (!packet_native)
            packet = (uint32 *)psx_addr(address, sizeof(*packet));
        else if (native)
            packet = (uint32 *)(intptr)address;
#if !defined(NDEBUG)
        if (packet_native && !xport_memory_readable(packet, sizeof(*packet)))
        {
            if (transfer_observer)
                transfer_observation_failed = 1;
            return;
        }
#endif
        if (registered_bytes && registered_bytes < sizeof(*packet))
            return;
        tag = *packet;
        if (draw_observer_first && draw_observer)
        {
            if (packet == draw_observer_first)
                draw_observer_active = 1;
            if (packet == draw_observer_end)
                draw_observer_active = 0;
        }
        if (registered_bytes && registered_bytes < 4u + 4u * (tag >> 24))
            return;
        if (packet_native && linked_tag_observer)
            linked_tag_observer(linked_tag_context, packet);
#if !defined(NDEBUG)
    #ifndef NDEBUG
        if ((tag & 0x00ffffffu) == 0u)
            fprintf(stderr, "gpu_link_failure zero_link predecessor=%08x tag=%08x words=%u count=%u\n", address, tag, tag >> 24, count);
    #endif
    #ifndef NDEBUG
        if ((tag & 0x00ffffffu) != 0x00ffffffu && (tag & 3u))
            fprintf(stderr, "gpu_link_failure predecessor=%08x tag=%08x words=%u count=%u\n", address, tag, tag >> 24, count);
    #endif
#endif
        if (linked_trace_operation && linked_trace_operation->active)
            xport_device_trace_stage(linked_trace_operation, XPORT_DEVICE_FETCH, XPORT_DEVICE_EVIDENCE_EXACT, packet_native ? XPORT_DEVICE_REGION_NONE : address < PSX_DRAM_SIZE ? XPORT_DEVICE_REGION_RAM : XPORT_DEVICE_REGION_SCRATCHPAD, packet_native ? 0u : address < PSX_DRAM_SIZE ? address : address - 0x1f800000u, XPORT_DEVICE_REGION_NONE, 0u, 4u + 4u * (tag >> 24), 0xffffffffu);
        cursor->address = native ? address : link;
        cursor->packet = packet;
        cursor->ready = 1;
        gpu_observe_ot(address, packet, packet_native);
        cursor->ready = 0;
        if (cursor->paused)
            return;
        if (transfer_observer && transfer_observation_failed)
            return;
        /* Preserve the original terminal packet in RAM. The host still omits this
   * exact degenerate black-line sentinel, as it did before original OT setup
   * was translated. Other flat line packets use the host rasterizer. */
        if (link == 0x10018u && tag == 0x03ffffffu && packet[1] == 0x40000000u && !packet[2] && !packet[3])
        {
            head = tag;
            continue;
        }
        if (!(tag >> 24) && gpu_render_list_record_deferred(packet))
        {
            head = tag;
            continue;
        }
        if (tag >> 24)
        {
#if !defined(NDEBUG)
            packet_size = 4u + 4u * (tag >> 24);
            if (packet_native && !xport_memory_readable(packet, packet_size))
            {
                if (transfer_observer)
                    transfer_observation_failed = 1;
                return;
            }
#endif
#if !defined(NDEBUG)
            gpu_debug_packet_address = address;
            gpu_debug_packet_tag = tag;
#endif
            cursor->drawing = 1;
            if (draw_observer)
            {
                const void *previous = draw_observer_packet;
                sint32 active = draw_observer_active;

                draw_observer_packet = packet_native ? packet : NULL;
                if (packet_native && !draw_observer_active)
                    for (uint32 range = 0; range < draw_observer_range_count; ++range)
                        if ((uintptr_t)packet - draw_observer_ranges[range].base < draw_observer_ranges[range].bytes)
                        {
                            draw_observer_active = 1;
                            break;
                        }
                gpu_draw_linked_packet(packet_native ? packet : psx_addr(address, 4u + 4u * (tag >> 24)), packet_native);
                draw_observer_packet = previous;
                draw_observer_active = active;
            }
            else
                gpu_draw_linked_packet(packet_native ? packet : psx_addr(address, 4u + 4u * (tag >> 24)), packet_native);
            cursor->drawing = 0;
        }
        head = tag;
    }
}

static PsxInterruptCallback native_draw_sync_callback;
static uint32 native_draw_sync_pending;

static void gpu_wait_service(void)
{
    while (native_draw_sync_pending && psx_callbacks_allowed())
    {
        --native_draw_sync_pending;
        if (native_draw_sync_callback)
            native_draw_sync_callback();
    }
}

PsxInterruptCallback DrawSyncCallback(PsxInterruptCallback callback)
{
    PsxInterruptCallback previous = native_draw_sync_callback;
    native_draw_sync_callback = callback;
    psx_wait_bind_service(2, gpu_wait_service);
    if (native_draw_sync_pending)
        psx_wait_signal_service(2);
    return previous;
}

void DrawOTag(uint32 *ot)
{
    XportDeviceOperation operation = {0};
    XportDeviceOperation *previous_operation = linked_trace_operation;
    sint32 completed;
    uint32 source_offset = 0u;
    XportDeviceRegion source_region = gpu_trace_pointer(ot, 4u, &source_offset);
    if (xport_device_trace_enabled())
    {
        xport_device_trace_begin(&operation, 0u, XPORT_DEVICE_GPU, XPORT_DEVICE_GPU_PACKET, XPORT_DEVICE_DIRECTION_TO_DEVICE, 2u, 0u);
        xport_device_trace_stage(&operation, XPORT_DEVICE_SUBMIT, XPORT_DEVICE_EVIDENCE_EXACT, source_region, source_offset, XPORT_DEVICE_REGION_NONE, 0u, 0u, 0u);
    }
    if (linked_submit)
    {
        uint32 address;
        if (!gpu_guest_address(ot, &address) || address > PSX_DRAM_SIZE - 4u || (address & 3u) || linked_submit(linked_submit_context, address, 0u) != 1)
            linked_submit_failed = 1;
        if (operation.active)
        {
            xport_device_trace_gap(&operation, 2u);
            xport_device_trace_complete(&operation, linked_submit_failed ? 0 : 1);
        }
        return;
    }
    linked_trace_operation = operation.active ? &operation : NULL;
    completed = gpu_draw_linked_dma(ot);
    linked_trace_operation = previous_operation;
    if (completed && !transfer_observation_failed && !linked_submit_failed && native_draw_sync_callback)
    {
        ++native_draw_sync_pending;
        psx_wait_signal_service(2);
        if (psx_callbacks_allowed())
            gpu_wait_service();
    }
    if (operation.active)
    {
        if (completed)
            xport_device_trace_stage(&operation, XPORT_DEVICE_RASTER_COMPLETE, XPORT_DEVICE_EVIDENCE_CANDIDATE, source_region, source_offset, XPORT_DEVICE_REGION_VRAM, 0u, 0u, 0u);
        else
            xport_device_trace_gap(&operation, 2u);
        xport_device_trace_complete(&operation, transfer_observation_failed ? 0 : 1);
    }
    psx_sync_callbacks();
}

sint32 gpu_execute_linked_dma(uint32 physical_address)
{
    XportDeviceOperation operation = {0};
    XportDeviceOperation *previous_operation = linked_trace_operation;
    sint32 completed;
    if (!transfer_observer || transfer_observation_failed || physical_address > PSX_DRAM_SIZE - 4u || (physical_address & 3u))
    {
        linked_submit_failed = 1;
        return 0;
    }
    if (xport_device_trace_enabled())
    {
        xport_device_trace_begin(&operation, 0u, XPORT_DEVICE_GPU, XPORT_DEVICE_GPU_PACKET, XPORT_DEVICE_DIRECTION_TO_DEVICE, 2u, 0u);
        xport_device_trace_stage(&operation, XPORT_DEVICE_SUBMIT, XPORT_DEVICE_EVIDENCE_EXACT, XPORT_DEVICE_REGION_RAM, physical_address, XPORT_DEVICE_REGION_NONE, 0u, 0u, 0u);
    }
    linked_trace_operation = operation.active ? &operation : NULL;
    completed = gpu_draw_linked_dma((uint32 *)psx_addr(physical_address, 4u));
    linked_trace_operation = previous_operation;
    if (transfer_observation_failed)
        linked_submit_failed = 1;
    if (operation.active)
    {
        if (completed)
            xport_device_trace_stage(&operation, XPORT_DEVICE_RASTER_COMPLETE, XPORT_DEVICE_EVIDENCE_CANDIDATE, XPORT_DEVICE_REGION_RAM, physical_address, XPORT_DEVICE_REGION_VRAM, 0u, 0u, 0u);
        else
            xport_device_trace_gap(&operation, 2u);
        xport_device_trace_complete(&operation, linked_submit_failed ? 0 : 1);
    }
    return !linked_submit_failed;
}

sint32 gpu_dma_linked_slice(GpuLinkedDmaState *state, uint32 budget, GpuDmaRequest request, GpuDmaWrite write, GpuDmaTicks add_ticks, void *context)
{
    sint32 remaining, requested;
    if (!state || state->busy != 1u || state->address > 0xffffffu || !budget || budget > 0x7fffffffu || !request || !write || !add_ticks || !transfer_observer || transfer_observation_failed)
        return -1;
    remaining = (sint32)budget;
    for (;;)
    {
        uint32 address, header, words, setup, cost;
        const uint32 *packet;
        requested = request(context);
        if (requested != 0 && requested != 1)
            return -1;
        if (!requested)
            return 0;
        if (remaining <= 0)
            return 2;
        address = state->address & 0xfffffcu;
        if (address >= PSX_DRAM_SIZE - 4u)
            return -1;
        packet = (const uint32 *)psx_addr(address, 4u);
        header = packet[0];
        words = header >> 24;
        if (words > (PSX_DRAM_SIZE - address - 4u) / 4u)
            return -1;
        transfer_observer(transfer_observer_context, 3u, address, &header, 1u);
        setup = words ? 13u : 8u;
        if (add_ticks(context, setup) != 1)
            return -1;
        remaining -= (sint32)setup;
        if (words)
        {
            transfer_observer(transfer_observer_context, 2u, address + 4u, packet + 1, words);
            if (write(context, address + 4u, packet + 1, words) != 1)
                return -1;
            cost = words + (words + 15u) / 16u;
            if (add_ticks(context, cost) != 1)
                return -1;
            remaining -= (sint32)cost;
        }
        state->address = header & 0xffffffu;
        if (state->address == 0xffffffu)
        {
            state->busy = 0;
            return 1;
        }
    }
}

static void gpu_convert_display(uint32 *pixels)
{
    sint32 x;
    sint32 y;
    for (y = 0; y < display_height; ++y)
        for (x = 0; x < display_width; ++x)
        {
            sint32 source_x = x - display_offset_x;
            sint32 source_y = y - display_offset_y;
            uint32 pixel = 0u;
            if ((uint32)source_x < (uint32)display_width && (uint32)source_y < (uint32)display_height)
            {
                if (display_state & 4u)
                {
                    sint32 byte_x = display_x * 2 + source_x * 3;
                    if (byte_x >= 0 && byte_x + 2 < VRAM_W * 2)
                    {
                        const uint8 *rgb = (const uint8 *)(VRAM + (display_y + source_y) * VRAM_W) + byte_x;
                        pixel = ((uint32)rgb[0] << 16) | ((uint32)rgb[1] << 8) | rgb[2];
                    }
                }
                else
                    pixel = rgb555(VRAM[(display_y + source_y) * VRAM_W + display_x + source_x]);
            }
            pixels[y * display_width + x] = pixel;
        }
}

sint32 gpu_read_display(uint32 *pixels, size_t capacity, sint32 *width, sint32 *height)
{
    if (!raster_enabled() || (display_state & 2u) || capacity < (size_t)display_width * display_height)
        return 0;
    gpu_vram_access(NULL, NULL);
    gpu_convert_display(pixels);
    *width = display_width;
    *height = display_height;
    return 1;
}

void gpu_frame_begin(void)
{
    ++frame_present_depth;
}

void gpu_frame_end(void)
{
    if (frame_present_depth)
        --frame_present_depth;
}

sint32 gpu_get_display_timing(GpuDisplayTiming *timing)
{
    if (!timing)
        return 0;
    timing->mode = native_scanout.mode;
    timing->horizontal_start = gpu_port.horizontal_range & 0xFFFu;
    timing->horizontal_end = (gpu_port.horizontal_range >> 12) & 0xFFFu;
    timing->vertical_start = native_scanout.start_y;
    timing->vertical_end = native_scanout.end_y;
    return 1;
}

sint32 gpu_get_scanout_rect(PSX_RECT *visible)
{
    if (!visible || (display_state & 6u))
        return 0;
    *visible = (PSX_RECT){(sint16)(display_x - display_offset_x), (sint16)(display_y - display_offset_y), (sint16)display_width, (sint16)display_height};
    return 1;
}

sint32 gpu_present(void)
{
    if (frame_present_depth || (display_state & 2u))
        return 1;
    if (!raster_enabled())
        return 1;
    gpu_vram_access(NULL, NULL);
    gpu_convert_display(present_pixels);
    return xport_present(present_pixels, display_width, display_height, 0, 0, display_width, display_height, WND_TITLE);
}

void gpu_display_offset(sint32 x, sint32 y)
{
    display_offset_x = x;
    display_offset_y = y;
}

void gpu_set_display(sint32 x, sint32 y, sint32 width, sint32 height)
{
    if (x < 0)
        x = 0;
    if (y < 0)
        y = 0;
    if (x >= VRAM_W)
        x = VRAM_W - 1;
    if (y >= VRAM_H)
        y = VRAM_H - 1;
    if (width < 1)
        width = 1;
    if (height < 1)
        height = 1;
    if (width > GPU_DISPLAY_MAX_WIDTH)
        width = GPU_DISPLAY_MAX_WIDTH;
    if (height > GPU_DISPLAY_MAX_HEIGHT)
        height = GPU_DISPLAY_MAX_HEIGHT;
    if (x + width > VRAM_W)
        width = VRAM_W - x;
    if (y + height > VRAM_H)
        height = VRAM_H - y;
    display_x = x;
    display_y = y;
    display_width = width;
    display_height = height;
}

void gpu_init_empty(void)
{
    frame_present_depth = 0;
    gpu_scanout_reset(&native_scanout);
    scanout_last_us = xport_timer_get();
    scanout_clock_started = 1u;
    scanout_fraction = native_disp_cached = native_draw_cached = 0u;
    display_state = 0;
    gpu_vram_access(NULL, NULL);
    gpu_vram_invalidate();
    memset(VRAM, 0, sizeof(VRAM));
    active_tpage = 0;
    active_draw_flags = 0;
    texture_window = 0;
    gpu_port.mask = 0;
    raster_clip_x0 = raster_clip_y0 = raster_offset_x = raster_offset_y = 0;
    raster_clip_x1 = VRAM_W;
    raster_clip_y1 = VRAM_H;
    raster_surface_x = raster_surface_y = 0;
    display_offset_x = display_offset_y = 0;
    gpu_set_display(0, 0, 320, 240);
}

sint32 gpu_load_vram(const char *path)
{
    size_t n;
    gpu_render_list_flush_suspended();
    gpu_vram_access(NULL, NULL);
    gpu_vram_invalidate();
    return xport_file_read(path, VRAM, sizeof(VRAM), &n) && n == sizeof(VRAM);
}

sint32 gpu_save_frame(const char *path)
{
    FILE *f;
    size_t n;
    if (!raster_enabled())
        return 0; /* No valid pixels to export in fast mode. */
    gpu_vram_access(NULL, NULL);
    gpu_convert_display(present_pixels);
    f = xport_fopen(path, "wb");
    if (!f)
        return 0;
    n = fwrite(present_pixels, sizeof(*present_pixels), (size_t)display_width * display_height, f);
    fclose(f);
    return n == (size_t)display_width * display_height;
}

/* Reset only host GPU state; PsyQ environment calls provide game dimensions */
void gpu_reset_graph_state(void)
{
    gpu_render_list_invalidate();
    gpu_vram_access(NULL, NULL);
    if (!++render_list_generation)
        render_list_generation = 1;
    if (render_list_capture)
    {
        render_list_capture->failed = 1;
        render_list_capture = NULL;
    }
    gpu_cancel_native_linked();
    frame_present_depth = 0;
    gpu_scanout_reset(&native_scanout);
    scanout_last_us = xport_timer_get();
    scanout_clock_started = 1u;
    scanout_fraction = native_disp_cached = native_draw_cached = 0u;
    display_state = 0;
    active_tpage = 0;
    active_draw_flags = 0;
    texture_window = 0;
    gpu_port.mask = 0;
    raster_clip_x0 = 0;
    raster_clip_y0 = 0;
    raster_clip_x1 = VRAM_W;
    raster_clip_y1 = VRAM_H;
    raster_offset_x = 0;
    raster_offset_y = 0;
    raster_surface_x = 0;
    raster_surface_y = 0;
    display_offset_x = 0;
    display_offset_y = 0;
}

/* DRAWENV packet storage at +28 is deliberately untouched */
uint32 gpu_set_def_draw_env(uint32 env, sint32 x, sint32 y, sint32 w, sint32 h)
{
    uint32 i;
    gpu_w16(env, (uint16)x);
    gpu_w16(env + 2, (uint16)y);
    gpu_w16(env + 4, (uint16)w);
    gpu_w16(env + 6, (uint16)h);
    for (i = 12; i <= 18; i += 2)
        gpu_w16(env + i, 0);
    gpu_w8(env + 25, 0);
    gpu_w8(env + 26, 0);
    gpu_w8(env + 27, 0);
    gpu_w8(env + 22, 1);
    gpu_w8(env + 23, (uint8)(h < 289));
    gpu_w16(env + 8, (uint16)x);
    gpu_w16(env + 10, (uint16)y);
    gpu_w16(env + 20, 10);
    gpu_w8(env + 24, 0);
    return env;
}

uint32 gpu_set_def_disp_env(uint32 env, sint32 x, sint32 y, sint32 w, sint32 h)
{
    gpu_w16(env, (uint16)x);
    gpu_w16(env + 2, (uint16)y);
    gpu_w16(env + 4, (uint16)w);
    memset(psx_addr(env + 8, 12), 0, 12);
    gpu_w16(env + 6, (uint16)h);
    return env;
}

DRAWENV *SetDefDrawEnv(DRAWENV *environment, sint32 x, sint32 y, sint32 width, sint32 height)
{
    sint32 video_mode;

    if (!environment)
        return 0;
    video_mode = GetVideoMode();
    environment->clip.x = (sint16)x;
    environment->clip.y = (sint16)y;
    environment->clip.w = (sint16)width;
    environment->tw.x = 0;
    environment->tw.y = 0;
    environment->tw.w = 0;
    environment->tw.h = 0;
    xport_store_u8(&environment->r0, 0u);
    xport_store_u8(&environment->g0, 0u);
    xport_store_u8(&environment->b0, 0u);
    xport_store_u8(&environment->dtd, 1u);
    environment->clip.h = (sint16)height;
    xport_store_u8(&environment->dfe, (uint8)(height < (video_mode ? 289 : 257)));
    environment->ofs[0] = (sint16)x;
    environment->ofs[1] = (sint16)y;
    environment->tpage = 10;
    xport_store_u8(&environment->isbg, 0u);
    return environment;
}

DISPENV *SetDefDispEnv(DISPENV *environment, sint32 x, sint32 y, sint32 width, sint32 height)
{
    if (!environment)
        return 0;
    environment->disp.x = (sint16)x;
    environment->disp.y = (sint16)y;
    environment->disp.w = (sint16)width;
    environment->screen.x = 0;
    environment->screen.y = 0;
    environment->screen.w = 0;
    environment->screen.h = 0;
    xport_store_u8(&environment->isrgb24, 0u);
    xport_store_u8(&environment->isinter, 0u);
    xport_store_u8(&environment->pad1, 0u);
    xport_store_u8(&environment->pad0, 0u);
    environment->disp.h = (sint16)height;
    return environment;
}

static uint32 draw_area_width_address, draw_area_height_address;

void gpu_bind_draw_area_bounds(uint32 width_address, uint32 height_address)
{
    draw_area_width_address = width_address;
    draw_area_height_address = height_address;
}

static uint32 gpu_draw_area_coordinate(sint16 coordinate, uint32 address, sint32 extent)
{
    sint32 maximum;
    uint32 result;
    if (coordinate < 0)
        return 0;
    maximum = (address ? r_s16(address) : extent) - 1;
    result = (address ? r_u16(address) : (uint32)extent) - 1;
    return coordinate > maximum ? result : (uint32)coordinate;
}

static uint32 gpu_draw_area_word(uint32 command, sint16 x, sint16 y)
{
    uint32 column = gpu_draw_area_coordinate(x, draw_area_width_address, VRAM_W);
    uint32 row = gpu_draw_area_coordinate(y, draw_area_height_address, VRAM_H);
    return command | (column & 1023) | ((row & 1023) << 10);
}

void SetDrawLoad(DR_LOAD *packet, const PSX_RECT *rectangle)
{
    uint32 wire_word_29, wire_word_31, wire_word_33, wire_word_34;
    uint8 *bytes = (uint8 *)packet;
    uint32 words, length, value;
    sint32 width, height;
    if (!packet || !rectangle)
        return;
    width = rectangle->w;
    height = rectangle->h;
    words = (uint32)((width * height + 1) / 2);
    length = words < 13 ? words + 4 : 0;
    bytes[3] = (uint8)length;
    (wire_word_29 = (uint32)(0xA0000000), memcpy(bytes + 4, &wire_word_29, sizeof(wire_word_29)));
    memcpy(&value, rectangle, sizeof(value));
    (wire_word_31 = (uint32)(value), memcpy(bytes + 8, &wire_word_31, sizeof(wire_word_31)));
    memcpy(&value, (const uint8 *)rectangle + 4, sizeof(value));
    (wire_word_33 = (uint32)(value), memcpy(bytes + 12, &wire_word_33, sizeof(wire_word_33)));
    (wire_word_34 = (uint32)(0x01000000), memcpy(bytes + length * 4, &wire_word_34, sizeof(wire_word_34)));
}

uint32 SetDrawArea(DR_AREA *packet, const PSX_RECT *rectangle)
{
    uint32 wire_word_35, wire_word_36;
    uint32 x, y, width, height, word;
    const uint8 *input = (const uint8 *)rectangle;
    uint8 *output = (uint8 *)packet;
    if (!packet || !rectangle)
        return 0;
    xport_store_u8(output + 3, 2);
    x = (*(const uint16 *)(input));
    y = (*(const uint16 *)(input + 2));
    word = gpu_draw_area_word(0xE3000000, (sint16)x, (sint16)y);
    (wire_word_35 = (uint32)(word), memcpy(output + 4, &wire_word_35, sizeof(wire_word_35)));
    x = (*(const uint16 *)(input));
    width = (*(const uint16 *)(input + 4));
    y = (*(const uint16 *)(input + 2));
    height = (*(const uint16 *)(input + 6));
    word = gpu_draw_area_word(0xE4000000, (sint16)(x + width - 1), (sint16)(y + height - 1));
    (wire_word_36 = (uint32)(word), memcpy(output + 8, &wire_word_36, sizeof(wire_word_36)));
    return word;
}

void SetDrawOffset(void *packet, const sint16 *offset)
{
    uint32 *words = (uint32 *)packet;

    if (!words || !offset)
        return;
    words[0] = (words[0] & 0x00ffffffu) | 0x02000000u;
    words[1] = 0xe5000000u | ((uint32)offset[0] & 0x7ffu) | (((uint32)offset[1] & 0x7ffu) << 11);
    words[2] = 0u;
}

void SetDrawEnv(DR_ENV *packet, DRAWENV *environment)
{
    uint32 *words = (uint32 *)packet;
    sint32 x;
    sint32 y;
    sint32 count = 6;
    if (!words || !environment)
        return;
    words[1] = gpu_env_clip(0xe3000000u, environment->clip.x, environment->clip.y, 0);
    words[2] = gpu_env_clip(0xe4000000u, environment->clip.x + environment->clip.w - 1, environment->clip.y + environment->clip.h - 1, 0);
    words[3] = 0xe5000000u | ((uint32)environment->ofs[0] & 0x7ffu) | (((uint32)environment->ofs[1] & 0x7ffu) << 11);
    words[4] = 0xe1000000u | (environment->tpage & 0x9ffu) | (environment->dtd ? 0x200u : 0u) | (environment->dfe ? 0x400u : 0u);
    words[5] = psx_texture_window(&environment->tw);
    words[6] = 0xe6000000u;
    if (environment->isbg)
    {
        x = environment->clip.x - environment->ofs[0];
        y = environment->clip.y - environment->ofs[1];
        words[7] = 0x60000000u | (uint32)environment->r0 | ((uint32)environment->g0 << 8) | ((uint32)environment->b0 << 16);
        words[8] = (uint16)x | ((uint32)(uint16)y << 16);
        words[9] = (uint32)gpu_env_clamp((sint16)environment->clip.w, VRAM_W) | ((uint32)gpu_env_clamp((sint16)environment->clip.h, VRAM_H) << 16);
        count = 9;
    }
    words[0] = (words[0] & 0x00ffffffu) | ((uint32)count << 24);
}

void SetDrawStp(DR_STP *packet, sint32 enabled)
{
    uint32 *words = (uint32 *)packet;
    if (!words)
        return;
    words[0] = (words[0] & 0x00ffffffu) | 0x02000000u;
    words[1] = 0xe6000000u | (enabled ? 1u : 0u);
    words[2] = 0;
}

DRAWENV *GetDrawEnv(DRAWENV *environment)
{
    if (!environment || (!psyq_bound && !native_draw_cached))
        return NULL;
    memcpy(environment, psyq_bound ? (psyq_binding.native_state ? (void *)&psyq_binding.native_state->draw_cache : psx_addr(psyq_binding.draw_cache, sizeof(DRAWENV))) : &native_draw_cache, sizeof(DRAWENV));
    return environment;
}

DRAWENV *PutDrawEnv(DRAWENV *environment)
{
    if (!environment)
        return 0;
    gpu_put_draw_env_native(environment, 0, 0, 0);
    return environment;
}

DRAWENV *PutDrawEnvNative(DRAWENV *environment)
{
    if (!environment)
        return 0;
    if (linked_submit)
        abort();
    gpu_put_draw_env_native(environment, 0, 0, 1);
    return environment;
}

static void gpu_psyq_gp1(uint32 command)
{
    gpu_scanout_poll();
    gpu_scanout_command(&native_scanout, command);
    if (!(command >> 24))
    {
        scanout_fraction = 0u;
        gpu_port.horizontal_range = 0xC60260u;
    }
    else if ((command >> 24) == 6u)
        gpu_port.horizontal_range = command & 0xFFFFFFu;
    if (transfer_observer)
        transfer_observer(transfer_observer_context, 1u, 4u, &command, 1u);
    if (psyq_binding.gp1_shadow)
        ((uint8 *)psx_addr(psyq_binding.gp1_shadow, 256u))[command >> 24] = (uint8)command;
}

#if defined(XPORT_GPU_DISP_ENV_PSYQ43) && XPORT_GPU_DISP_ENV_PSYQ43
static void gpu_psyq_display_gp1(uint32 command)
{
    gpu_psyq_gp1(command);
    if (!psyq_bound)
        gpu_graph_control.command_cache[command >> 24] = (uint8)command;
}
#endif

static sint32 gpu_psyq_clamp(sint32 value, sint32 low, sint32 high)
{
    return value < low ? low : (value > high ? high : value);
}

static void gpu_psyq_disp_env(DISPENV *environment)
{
    DISPENV *cache;
    uint32 mode, video;
    sint32 x0, x1, y0, y1, width, height;
    if (!psyq_bound)
    {
        if (transfer_observer)
        {
            transfer_observation_failed = 1;
            return;
        }
        video = (uint32)GetVideoMode();
        cache = &native_disp_cache;
    }
    else
    {
        video = psyq_binding.native_state ? psyq_binding.native_state->video_mode : *(uint32 *)psx_addr(psyq_binding.video_mode, 4u);
        cache = psyq_binding.native_state ? &psyq_binding.native_state->display_cache : (DISPENV *)psx_addr(psyq_binding.display_cache, 20u);
    }
    if ((psyq_bound && (psyq_binding.native_state ? psyq_binding.native_state->graph_type : *(uint8 *)psx_addr(psyq_binding.graph_type, 1u)) != 0u) || video > 1u)
    {
        transfer_observation_failed = 1;
        return;
    }
#if defined(XPORT_GPU_DISP_ENV_PSYQ43) && XPORT_GPU_DISP_ENV_PSYQ43
    gpu_psyq_display_gp1(0x05000000u | ((uint32)environment->disp.x & 0x3ffu) | (((uint32)environment->disp.y & 0x3ffu) << 10));
#else
    gpu_psyq_gp1(0x05000000u | ((uint32)environment->disp.x & 0x3ffu) | (((uint32)environment->disp.y & 0x3ffu) << 10));
#endif
#if defined(XPORT_GPU_DISP_ENV_PSYQ43) && XPORT_GPU_DISP_ENV_PSYQ43
    static const uint16 ranges[2][5][2] = {
        {{590, 3150}, {600, 3160}, {539, 3227}, {615, 3175}, {620, 3180}},
        {{610, 3170}, {624, 3184}, {560, 3248}, {635, 3195}, {640, 3200}},
    };
    static const uint8 scale[5] = {10, 8, 7, 5, 4};
    uint32 index;
    if ((!psyq_bound && !native_disp_cached) || memcmp(&cache->disp, &environment->disp, 8) || memcmp(&cache->isinter, &environment->isinter, 4))
    {
        environment->pad0 = (uint8)video;
        mode = 0x08000000 | (video ? 8 : 0) | (environment->isrgb24 ? 16 : 0) | (environment->isinter ? 32 : 0);
        if (psyq_bound ? (psyq_binding.native_state ? psyq_binding.native_state->reverse_flag : *(uint8 *)psx_addr(psyq_binding.reverse_flag, 1)) : gpu_graph_control.reverse)
            mode |= 128;
        width = environment->disp.w;
        height = environment->disp.h;
        mode |= width < 281 ? 0 : width < 353 ? 1 : width < 401 ? 64 : width < 561 ? 2 : 3;
        if (height >= (video ? 289 : 257))
            mode |= 0x24;
        gpu_psyq_display_gp1(mode);
        environment->pad0 = 8;
    }
    if ((!psyq_bound && !native_disp_cached) || memcmp(&cache->screen, &environment->screen, 8) || environment->pad0 == 8)
    {
        environment->pad0 = (uint8)video;
        width = environment->disp.w;
        index = width < 281 ? 0 : width < 353 ? 1 : width < 401 ? 2 : width < 561 ? 3 : 4;
        x0 = ranges[video][index][0] + scale[index] * environment->screen.x;
        width = ranges[video][index][1] - ranges[video][index][0];
        x1 = x0 + (environment->screen.w ? (width * environment->screen.w) >> 8 : width);
        y0 = environment->screen.y + (video ? 19 : 16);
        y1 = y0 + (environment->screen.h ? environment->screen.h : 240);
        x0 = gpu_psyq_clamp(x0, video ? 540 : 500, video ? 3220 : 3250);
        x1 = gpu_psyq_clamp(x1, x0 + 4 * scale[index], video ? 3260 : 3290);
        y0 = gpu_psyq_clamp(y0, video ? 19 : 16, video ? 303 : 257);
        y1 = gpu_psyq_clamp(y1, y0 + 2, video ? 305 : 258);
        gpu_psyq_display_gp1(0x06000000 | ((uint32)x0 & 0xFFF) | (((uint32)x1 & 0xFFF) << 12));
        gpu_psyq_display_gp1(0x07000000 | ((uint32)y0 & 0x3FF) | (((uint32)y1 & 0x3FF) << 10));
    }
#else
    if ((!psyq_bound && !native_disp_cached) || memcmp(&cache->screen, &environment->screen, 8u))
    {
        environment->pad0 = (uint8)video;
        x0 = 10 * environment->screen.x + 608;
        x1 = x0 + (environment->screen.w ? 10 * environment->screen.w : 2560);
        y0 = environment->screen.y + (video ? 19 : 16);
        y1 = y0 + (environment->screen.h ? environment->screen.h : 240);
        x0 = gpu_psyq_clamp(x0, 500, 3290);
        x1 = gpu_psyq_clamp(x1, x0 + 80, 3290);
        y0 = gpu_psyq_clamp(y0, 16, video ? 310 : 256);
        y1 = gpu_psyq_clamp(y1, y0 + 2, video ? 312 : 258);
        gpu_psyq_gp1(0x06000000u | ((uint32)x0 & 0xfffu) | (((uint32)x1 & 0xfffu) << 12));
        gpu_psyq_gp1(0x07000000u | ((uint32)y0 & 0x3ffu) | (((uint32)y1 & 0x3ffu) << 10));
    }
    if ((!psyq_bound && !native_disp_cached) || memcmp(&cache->disp, &environment->disp, 8u) || memcmp(&cache->isinter, &environment->isinter, 4u))
    {
        environment->pad0 = (uint8)video;
        mode = 0x08000000u | (video ? 8u : 0u) | (environment->isrgb24 ? 16u : 0u) | (environment->isinter ? 32u : 0u);
        if (psyq_bound && (psyq_binding.native_state ? psyq_binding.native_state->reverse_flag : *(uint8 *)psx_addr(psyq_binding.reverse_flag, 1u)))
            mode |= 128u;
        width = environment->disp.w;
        height = environment->disp.h;
        mode |= width < 281 ? 0u : width < 353 ? 1u : width < 401 ? 64u : width < 561 ? 2u : 3u;
        if (height >= (video ? 289 : 257))
            mode |= 0x24u;
        gpu_psyq_gp1(mode);
    }
#endif
    memcpy(cache, environment, 20u);
    if (!psyq_bound)
        native_disp_cached = 1u;
}

DISPENV *PutDispEnv(DISPENV *environment)
{
    static const sint32 widths[4] = {256, 320, 512, 640};
    if (!environment)
        return 0;
    gpu_psyq_disp_env(environment);
    /* Keep the scanout width selected by the existing GP1 mode handler */
    gpu_set_display(environment->disp.x, environment->disp.y, native_scanout.mode & 64u ? 368 : widths[native_scanout.mode & 3u], environment->disp.h);
    display_state = (display_state & ~4u) | (environment->isrgb24 ? 4u : 0u);
    return environment;
}

sint32 gpu_get_display_enabled(void)
{
    return (display_state & 2u) == 0u;
}

sint32 gpu_get_display_env(DISPENV *environment)
{
    if (!environment || (!psyq_bound && !native_disp_cached))
        return 0;
    memcpy(environment, psyq_bound ? (psyq_binding.native_state ? (void *)&psyq_binding.native_state->display_cache : psx_addr(psyq_binding.display_cache, sizeof(DISPENV))) : &native_disp_cache, sizeof(DISPENV));
    return 1;
}

void gpu_clear_menu_surfaces(void)
{
    uint32 y;
    gpu_vram_access(NULL, NULL);
    gpu_vram_invalidate_rows(0, 256);
    for (y = 0; y < 256; y++)
        memset(VRAM + y * VRAM_W, 0, 640 * sizeof(uint16));
}

static sint32 gpu_marge_length(uint32 first_length, uint32 second_length)
{
    uint32 length = first_length + second_length + 1u;
    return length >= 17u ? -1 : (sint32)length;
}

sint32 MargePrim(uint32 first, uint32 second)
{
    uint32 first_length, second_length;
    sint32 length;
    first_length = r_u8(first + 3u);
    second_length = r_u8(second + 3u);
    length = gpu_marge_length(first_length, second_length);
    if (length < 0)
        return -1;
    w_u8(first + 3u, length);
    w_u32(second, 0u);
    return 0;
}

sint32 MargePrimNative(uint32 *first, uint32 *second)
{
    uint32 first_length, second_length, zero = 0;
    sint32 length;
    if (first == NULL || second == NULL || ((uintptr)first & 3u) || ((uintptr)second & 3u))
        abort();
    first_length = ((uint8 *)first)[3];
    second_length = ((uint8 *)second)[3];
    length = gpu_marge_length(first_length, second_length);
    if (length < 0)
        return -1;
    xport_store_u8((uint8 *)first + 3u, length);
    memcpy(second, &zero, sizeof(zero));
    return 0;
}

uint32 *ClearOTagRPSX(uint32 *ot, sint32 count, uint32 header_address, uint32 header_target, uint32 guest_ot)
{
    (void)ClearOTagR(ot, count);
    xport_gpu_clear_otag_r_guest_driver(guest_ot, (uint32)count);
    w_u32(header_address, (header_target & 0xFFFFFFu) | 0x04000000u);
    (*(ot) = header_address & 0xFFFFFFu);
    return ot;
}

uint32 *ClearOTagRNativePSX(uint32 *ot, sint32 count, uint32 header_address, uint32 header_target)
{
    (void)ClearOTagR(ot, count);
    w_u32(header_address, (header_target & 0xFFFFFFu) | 0x04000000u);
    (*(ot) = header_address & 0xFFFFFFu);
    return ot;
}

uint32 DrawOTagPSX(uint32 guest_ot)
{
    DrawOTag((uint32 *)psx_addr(guest_ot, 4u));
    return xport_gpu_draw_otag_guest_result(guest_ot);
}

void gpu_resume_linked_draw(uint32 continuation)
{
    uint32 *packet = NULL;
    if (continuation == 0xFFFFFFFFu || (continuation & 3u))
        abort();
    if (native_paused_packet && continuation == native_paused_address)
    {
        packet = native_paused_packet;
        native_paused_packet = NULL;
    }
    else if (!gpu_packet_range_pointer(continuation, &packet))
        packet = (uint32 *)psx_addr(continuation, 4u);
    if (!packet)
        abort();
    DrawOTag(packet);
}

void SetDrawMove(DR_MOVE *packet, PSX_RECT *rectangle, sint32 x, sint32 y)
{
    uint32 wire_word_39, wire_word_40, wire_word_41, wire_word_42, wire_word_43, wire_word_44, wire_word_45;
    uint8 *bytes = (uint8 *)packet;
    uint32 source = (memcpy(&wire_word_39, rectangle, sizeof(wire_word_39)), wire_word_39);
    uint32 dimensions = (memcpy(&wire_word_40, (uint8 *)rectangle + 4u, sizeof(wire_word_40)), wire_word_40);
    bytes[3] = rectangle->w && rectangle->h ? 5u : 0u;
    (wire_word_41 = (uint32)(0x01000000u), memcpy(bytes + 4u, &wire_word_41, sizeof(wire_word_41)));
    (wire_word_42 = (uint32)(0x80000000u), memcpy(bytes + 8u, &wire_word_42, sizeof(wire_word_42)));
    (wire_word_43 = (uint32)(source), memcpy(bytes + 12u, &wire_word_43, sizeof(wire_word_43)));
    (wire_word_44 = (uint32)(((uint32)y << 16u) | ((uint32)x & 0xFFFFu)), memcpy(bytes + 16u, &wire_word_44, sizeof(wire_word_44)));
    (wire_word_45 = (uint32)(dimensions), memcpy(bytes + 20u, &wire_word_45, sizeof(wire_word_45)));
}

uint32 SetDrawMovePSX(uint32 destination, uint32 rectangle, uint32 x, uint32 y)
{
    uint32 wire_word_46;
    DR_MOVE *packet = (DR_MOVE *)psx_addr(destination, sizeof(DR_MOVE));
    PSX_RECT *source = (PSX_RECT *)psx_addr(rectangle, sizeof(PSX_RECT));
    SetDrawMove(packet, source, (sint32)x, (sint32)y);
    return (memcpy(&wire_word_46, (uint8 *)source + 4u, sizeof(wire_word_46)), wire_word_46);
}

uint32 ClearOTagPSX(uint32 ot, uint32 count, uint32 header_address, uint32 header_target, uint32 debug_flag_address, uint32 debug_callback_slot, uint32 debug_format_address)
{
    uint32 cursor = ot, remaining = count, value, callback;
    value = r_u8(debug_flag_address);
    if (value >= 2u)
    {
        callback = r_u32(debug_callback_slot);
        (void)xport_guest_call3(callback, debug_format_address, ot, count);
    }
    remaining -= 1u;
    while (remaining != 0u)
    {
        remaining -= 1u;
        w_u8(cursor + 3u, 0u);
        value = r_u32(cursor);
        w_u32(cursor, (value & 0xFF000000u) | ((cursor + 4u) & 0xFFFFFFu));
        cursor += 4u;
        if (remaining == 0u)
            break;
    }
    w_u32(header_address, (header_target & 0xFFFFFFu) | 0x04000000u);
    w_u32(cursor, header_address & 0xFFFFFFu);
    return cursor;
}

uint32 xport_gpu_draw_otag_guest_result(uint32 guest_ot)
{
    (void)guest_ot;
    abort();
}

uint32 xport_gpu_status_read_missing(uint32 address)
{
    (void)address;
    abort();
}

uint32 DrawPrimPSX(uint32 primitive, uint32 driver_slot, uint32 guest_gp, uint32 guest_entry)
{
    uint32 driver, target, count, registers[32];
    driver = r_u32(driver_slot);
    target = r_u32(driver + 60u);
    count = r_u8(primitive + 3u);
    registers[0] = 0u;
    registers[2] = target;
    registers[4] = 0u;
    registers[16] = primitive;
    registers[17] = count;
    registers[28] = guest_gp;
    registers[31] = guest_entry + 0x2Cu;
    (void)xport_gpu_guest_dispatch(target, registers, 0x90030015u);
    driver = r_u32(driver_slot);
    target = r_u32(driver + 20u);
    registers[2] = target;
    registers[4] = primitive + 4u;
    registers[5] = count;
    registers[31] = guest_entry + 0x48u;
    return xport_gpu_guest_dispatch(target, registers, 0x90030035u);
}

uint32 SYS_OBJ_172CPSX(uint32 x, uint32 y, uint32 extent)
{
    uint32 value, maximum;
    if ((sint16)x < 0)
        x = 0u;
    else
    {
        value = (uint32)(sint32)r_s16(extent) - 1u;
        maximum = r_u16(extent) - 1u;
        if ((sint32)value < (sint16)x)
            x = maximum;
    }
    if ((sint16)y < 0)
        y = 0u;
    else
    {
        value = (uint32)(sint32)r_s16(extent + 2u) - 1u;
        maximum = r_u16(extent + 2u) - 1u;
        if ((sint32)value < (sint16)y)
            y = maximum;
    }
    return 0xE3000000u | (x & 1023u) | ((y & 1023u) << 10u);
}

uint32 SYS_OBJ_17C4PSX(uint32 x, uint32 y, uint32 extent)
{
    uint32 value, maximum;
    if ((sint16)x < 0)
        x = 0u;
    else
    {
        value = (uint32)(sint32)r_s16(extent) - 1u;
        maximum = r_u16(extent) - 1u;
        if ((sint32)value < (sint16)x)
            x = maximum;
    }
    if ((sint16)y < 0)
        y = 0u;
    else
    {
        value = (uint32)(sint32)r_s16(extent + 2u) - 1u;
        maximum = r_u16(extent + 2u) - 1u;
        if ((sint32)value < (sint16)y)
            y = maximum;
    }
    return 0xE4000000u | (x & 1023u) | ((y & 1023u) << 10u);
}

uint32 SYS_OBJ_185CPSX(uint32 x, uint32 y)
{
    return 0xE5000000u | (x & 2047u) | ((y & 2047u) << 11u);
}

uint32 SYS_OBJ_170CPSX(uint32 dfe, uint32 dtd, uint32 tpage)
{
    uint32 command = 0xE1000000u;
    if (dtd != 0u)
        command |= 0x200u;
    tpage &= 0x9FFu;
    if (dfe != 0u)
        tpage |= 0x400u;
    return command | tpage;
}

uint32 SYS_OBJ_1878PSX(uint32 rectangle)
{
    uint32 frame = xport_sdk_texture_frame_acquire(16u);
    uint32 width, offset_x, height, offset_y, result = 0u;
    if (rectangle != 0u)
    {
        width = r_u8(rectangle) >> 3u;
        w_u32(frame, width);
        offset_x = ((0u - (uint32)(sint32)r_s16(rectangle + 4u)) & 255u) >> 3u;
        w_u32(frame + 8u, offset_x);
        height = r_u8(rectangle + 2u) >> 3u;
        w_u32(frame + 4u, height);
        offset_y = ((0u - (uint32)(sint32)r_s16(rectangle + 6u)) & 255u) >> 3u;
        result = 0xE2000000u | (width << 10u) | (height << 15u) | offset_x | (offset_y << 5u);
        w_u32(frame + 12u, offset_y);
    }
    xport_sdk_texture_frame_release(frame, 16u);
    return result;
}

uint32 SYS_OBJ_149CPSX(uint32 packet, uint32 environment, uint32 extent)
{
    uint32 frame = xport_sdk_draw_env_frame_acquire(40u);
    uint32 x, y, width, height, value, count = 7u;
    sint32 height_signed;
    x = (uint32)(sint32)r_s16(environment);
    y = (uint32)(sint32)r_s16(environment + 2u);
    w_u32(packet + 4u, SYS_OBJ_172CPSX(x, y, extent));
    width = r_u16(environment + 4u);
    x = r_u16(environment);
    y = r_u16(environment + 2u);
    x = (uint32)(sint32)(sint16)(width + x - 1u);
    height = r_u16(environment + 6u);
    y = (uint32)(sint32)(sint16)(y + height - 1u);
    w_u32(packet + 8u, SYS_OBJ_17C4PSX(x, y, extent));
    x = (uint32)(sint32)r_s16(environment + 8u);
    y = (uint32)(sint32)r_s16(environment + 10u);
    w_u32(packet + 12u, SYS_OBJ_185CPSX(x, y));
    x = r_u8(environment + 23u);
    y = r_u8(environment + 22u);
    value = r_u16(environment + 20u);
    w_u32(packet + 16u, SYS_OBJ_170CPSX(x, y, value));
    value = SYS_OBJ_1878PSX(environment + 12u);
    w_u32(packet + 20u, value);
    w_u32(packet + 24u, 0xE6000000u);
    if (r_u8(environment + 24u) != 0u)
    {
        x = r_u16(environment);
        w_u16(frame + 16u, x);
        y = r_u16(environment + 2u);
        w_u16(frame + 18u, y);
        width = r_u16(environment + 4u);
        w_u16(frame + 20u, width);
        height = r_u16(environment + 6u);
        w_u16(frame + 22u, height);
        if ((sint16)width < 0)
            width = 0u;
        else
        {
            value = (uint32)(sint32)r_s16(extent) - 1u;
            if ((sint32)value < (sint16)width)
                width = r_u16(extent) - 1u;
            else
            {
                (void)r_u16(extent);
            }
        }
        height_signed = r_s16(frame + 22u);
        height = r_u16(frame + 22u);
        w_u16(frame + 20u, width);
        if (height_signed < 0)
            height = 0u;
        else
        {
            value = (uint32)(sint32)r_s16(extent + 2u) - 1u;
            if ((sint32)value < height_signed)
                height = r_u16(extent + 2u) - 1u;
            else
            {
                (void)r_u16(extent + 2u);
            }
        }
        x = r_u16(frame + 16u);
        w_u16(frame + 22u, height);
        if ((x & 63u) != 0u || (r_u16(frame + 20u) & 63u) != 0u)
        {
            value = r_u16(environment + 8u);
            w_u16(frame + 16u, x - value);
            y = r_u16(frame + 18u);
            value = r_u16(environment + 10u);
            w_u16(frame + 18u, y - value);
            value = r_u8(environment + 27u) << 16u;
            value |= r_u8(environment + 26u) << 8u;
            value |= 0x60000000u | r_u8(environment + 25u);
        }
        else
        {
            value = r_u8(environment + 27u) << 16u;
            value |= r_u8(environment + 26u) << 8u;
            value |= 0x02000000u | r_u8(environment + 25u);
        }
        w_u32(packet + 28u, value);
        w_u32(packet + 32u, r_u32(frame + 16u));
        w_u32(packet + 36u, r_u32(frame + 20u));
        count = 10u;
    }
    w_u8(packet + 3u, (uint8)(count - 1u));
    xport_sdk_draw_env_frame_release(frame, 40u);
    return count - 1u;
}

uint32 PutDrawEnvPSX(uint32 environment, uint32 state, uint32 debug_format, uint32 guest_gp, uint32 guest_entry, uint32 (*copy_guest)(uint32 destination, uint32 source, uint32 bytes))
{
    uint32 driver, target, value, registers[32];
    if (r_u8(state) >= 2u)
    {
        target = r_u32(state - 6u);
        registers[0] = 0u;
        registers[2] = target;
        registers[4] = debug_format;
        registers[5] = environment;
        registers[17] = environment;
        registers[18] = state;
        registers[28] = guest_gp;
        registers[31] = guest_entry + 0x4Cu;
        (void)xport_gpu_guest_dispatch(target, registers, 0x90060035u);
    }
    (void)SYS_OBJ_149CPSX(environment + 28u, environment, state + 2u);
    value = r_u32(environment + 28u);
    driver = r_u32(state - 10u);
    w_u32(environment + 28u, value | 0xFFFFFFu);
    registers[0] = 0u;
    registers[4] = r_u32(driver + 24u);
    target = r_u32(driver + 8u);
    registers[2] = target;
    registers[3] = driver;
    registers[5] = environment + 28u;
    registers[6] = 64u;
    registers[7] = 0u;
    registers[16] = environment + 28u;
    registers[17] = environment;
    registers[18] = state;
    registers[28] = guest_gp;
    registers[31] = guest_entry + 0x94u;
    (void)xport_gpu_guest_dispatch(target, registers, 0x900700FDu);
    (void)copy_guest(state + 14u, environment, 92u);
    return environment;
}

uint32 PutDispEnvPSX(uint32 environment, uint32 debug_level_address, uint32 debug_callback_address, uint32 debug_format_address, uint32 driver_table_address, uint32 cache_address, uint32 reverse_flag_address, uint32 divisors_address, uint32 ranges_address, uint32 guest_gp, uint32 guest_entry, sint32 (*get_video_mode)(void), uint32 (*copy_bytes)(uint32 destination, uint32 source, uint32 bytes))
{
    uint32 mode = 0x08000000u, registers[32], target, driver, packed, command, value, cached, current, index, video, divisor, selector, start, end, delta, x0, x1, y0, y1, minimum;
    sint32 width, height, screen_x, screen_y, screen_w;
    sint32 changed;
    value = r_u8(debug_level_address);
    if (value >= 2u)
    {
        target = r_u32(debug_callback_address);
        registers[0] = 0u;
        registers[2] = target;
        registers[4] = debug_format_address;
        registers[5] = environment;
        registers[16] = mode;
        registers[17] = environment;
        registers[18] = debug_level_address;
        registers[28] = guest_gp;
        registers[31] = guest_entry + 0x50u;
        xport_gpu_guest_dispatch(target, registers, 0x90070035u);
    }
    packed = (r_u16(environment + 2u) & 0x3FFu) << 10;
    command = r_u16(environment) & 0x3FFu;
    driver = r_u32(driver_table_address);
    command |= 0x05000000u;
    target = r_u32(driver + 16u);
    command |= packed;
    registers[0] = 0u;
    registers[2] = target;
    registers[3] = packed;
    registers[4] = command;
    registers[5] = driver;
    registers[16] = mode;
    registers[17] = environment;
    registers[18] = debug_level_address;
    registers[28] = guest_gp;
    registers[31] = guest_entry + 0x84u;
    xport_gpu_guest_dispatch(target, registers, 0x9007003Du);
    cached = r_u32(cache_address + 16u);
    current = r_u32(environment + 16u);
    changed = cached != current;
    if (!changed)
    {
        cached = (uint32)(sint32)(sint16)r_u16(cache_address + 0u);
        current = (uint32)(sint32)r_s16(environment + 0u);
        changed = cached != current;
    }
    if (!changed)
    {
        cached = (uint32)(sint32)(sint16)r_u16(cache_address + 2u);
        current = (uint32)(sint32)r_s16(environment + 2u);
        changed = cached != current;
    }
    if (!changed)
    {
        cached = (uint32)(sint32)(sint16)r_u16(cache_address + 4u);
        current = (uint32)(sint32)r_s16(environment + 4u);
        changed = cached != current;
    }
    if (!changed)
    {
        cached = (uint32)(sint32)(sint16)r_u16(cache_address + 6u);
        current = (uint32)(sint32)r_s16(environment + 6u);
        changed = cached != current;
    }
    if (changed)
    {
        value = (uint32)get_video_mode();
        w_u8(environment + 18u, (uint8)value);
        if ((value & 0xFFu) == 1u)
            mode |= 8u;
        if (r_u8(environment + 17u))
            mode |= 16u;
        if (r_u8(environment + 16u))
            mode |= 32u;
        if (r_u8(reverse_flag_address))
            mode |= 128u;
        width = r_s16(environment + 4u);
        if (width >= 281 && width < 353)
            mode |= 1u;
        else if (width >= 353 && width < 401)
            mode |= 64u;
        else if (width >= 401 && width < 561)
            mode |= 2u;
        else if (width >= 561)
            mode |= 3u;
        video = r_u8(environment + 18u);
        height = r_s16(environment + 6u);
        if (height >= (video ? 289 : 257))
            mode |= 36u;
        driver = r_u32(driver_table_address);
        target = r_u32(driver + 16u);
        registers[0] = 0u;
        registers[2] = target;
        registers[3] = (uint32)height;
        registers[4] = mode;
        registers[16] = mode;
        registers[17] = environment;
        registers[18] = debug_level_address;
        registers[28] = guest_gp;
        registers[31] = guest_entry + 0x1DCu;
        xport_gpu_guest_dispatch(target, registers, 0x9007001Du);
        w_u8(environment + 18u, 8u);
    }
    changed = 0;
    if (!changed)
    {
        cached = (uint32)(sint32)(sint16)r_u16(cache_address + 8u);
        current = (uint32)(sint32)r_s16(environment + 8u);
        changed = cached != current;
    }
    if (!changed)
    {
        cached = (uint32)(sint32)(sint16)r_u16(cache_address + 10u);
        current = (uint32)(sint32)r_s16(environment + 10u);
        changed = cached != current;
    }
    if (!changed)
    {
        cached = (uint32)(sint32)(sint16)r_u16(cache_address + 12u);
        current = (uint32)(sint32)r_s16(environment + 12u);
        changed = cached != current;
    }
    if (!changed)
    {
        cached = (uint32)(sint32)(sint16)r_u16(cache_address + 14u);
        current = (uint32)(sint32)r_s16(environment + 14u);
        changed = cached != current;
    }
    if (!changed)
        changed = r_u8(environment + 18u) == 8u;
    if (changed)
    {
        value = (uint32)get_video_mode();
        w_u8(environment + 18u, (uint8)value);
        screen_y = r_s16(environment + 10u);
        y0 = (uint32)screen_y + ((value & 0xFFu) ? 19u : 16u);
        height = r_s16(environment + 14u);
        y1 = y0 + (height ? (uint32)height : 240u);
        width = r_s16(environment + 4u);
        index = width < 281 ? 0u : width < 353 ? 1u : width < 401 ? 2u : width < 561 ? 3u : 4u;
        screen_x = r_s16(environment + 8u);
        divisor = r_u8(divisors_address + index);
        video = r_u8(environment + 18u);
        selector = (5u * video + index) * 4u;
        start = r_u16(ranges_address + selector);
        end = r_u16(ranges_address + selector + 2u);
        screen_w = r_s16(environment + 12u);
        delta = end - start;
        x0 = start + (uint32)((sint64)screen_x * (sint64)divisor);
        if (screen_w)
        {
            delta = (uint32)((sint32)(uint32)((sint64)(sint32)delta * (sint64)screen_w) >> 8);
        }
        x1 = x0 + delta;
        video = r_u8(environment + 18u);
        if (video)
        {
            x0 = (sint32)x0 < 540 ? 540u : (sint32)x0 < 3221 ? x0 : 3220u;
            divisor = r_u8(divisors_address + index);
            minimum = x0 + 4u * divisor;
            x1 = (sint32)x1 < (sint32)minimum ? minimum : (sint32)x1 < 3261 ? x1 : 3260u;
            y0 = (sint32)y0 < 19 ? 19u : (sint32)y0 < 304 ? y0 : 303u;
            minimum = y0 + 2u;
            value = 305u;
        }
        else
        {
            x0 = (sint32)x0 < 500 ? 500u : (sint32)x0 < 3251 ? x0 : 3250u;
            divisor = r_u8(divisors_address + index);
            minimum = x0 + 4u * divisor;
            x1 = (sint32)x1 < (sint32)minimum ? minimum : (sint32)x1 < 3291 ? x1 : 3290u;
            y0 = (sint32)y0 < 16 ? 16u : (sint32)y0 < 258 ? y0 : 257u;
            minimum = y0 + 2u;
            value = 258u;
        }
        y1 = (sint32)y1 < (sint32)minimum ? minimum : (sint32)y1 < (sint32)(value + 1u) ? y1 : value;
        packed = (x1 & 0xFFFu) << 12;
        command = 0x06000000u | (x0 & 0xFFFu);
        driver = r_u32(driver_table_address);
        target = r_u32(driver + 16u);
        command |= packed;
        registers[0] = 0u;
        registers[2] = target;
        registers[3] = packed;
        registers[4] = command;
        registers[5] = driver;
        registers[16] = y0;
        registers[17] = environment;
        registers[18] = y1;
        registers[28] = guest_gp;
        registers[31] = guest_entry + 0x49Cu;
        xport_gpu_guest_dispatch(target, registers, 0x9007003Du);
        packed = (y1 & 0x3FFu) << 10;
        command = 0x07000000u | (y0 & 0x3FFu);
        driver = r_u32(driver_table_address);
        target = r_u32(driver + 16u);
        command |= packed;
        registers[0] = 0u;
        registers[2] = target;
        registers[3] = packed;
        registers[4] = command;
        registers[5] = driver;
        registers[16] = y0;
        registers[17] = environment;
        registers[18] = y1;
        registers[28] = guest_gp;
        registers[31] = guest_entry + 0x4C8u;
        xport_gpu_guest_dispatch(target, registers, 0x9007003Du);
    }
    copy_bytes(cache_address, environment, 20u);
    return environment;
}

#if !defined(XPORT_GAME_GPU_GUEST_DISPATCH) || !XPORT_GAME_GPU_GUEST_DISPATCH
uint32 xport_gpu_guest_dispatch(uint32 target, uint32 *registers, uint32 known_register_mask)
{
    (void)target;
    (void)registers;
    (void)known_register_mask;
    abort();
}
#endif
