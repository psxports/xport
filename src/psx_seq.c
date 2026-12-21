#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "psx_spu.h"
#include "xport_trace.h"

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
    #if !defined(XPORT_NATIVE_VAB) || !XPORT_NATIVE_VAB || !defined(XPORT_NATIVE_SEQUENCE) || !XPORT_NATIVE_SEQUENCE
        #error Native VM requires native VAB and SEQ owners
    #endif
#endif

static SpuSequenceTrack *sequence_tracks;
static SpuSequenceManager sequence_manager;
static uint32 sequence_stream_count;
static uint32 sequence_stream_tracks;

static void sequence_fail(const char *reason)
{
#ifndef NDEBUG
    fprintf(stderr, "PsyQ native SEQ: %s\n", reason);
#else
    (void)reason;
#endif
    abort();
}

uint32 spu_sequence_dispatch_note(uint32 sequence, uint32 track, uint32 note, uint32 velocity)
{
    SpuSequenceNoteCallback callback = spu_sequence_callbacks()->note;
    if (!callback)
        sequence_fail("Unbound note callback");
    return callback(sequence, track, note, velocity);
}

uint32 spu_sequence_dispatch_program(uint32 sequence, uint32 track, uint32 program)
{
    SpuSequenceEventCallback callback = spu_sequence_callbacks()->program;
    if (!callback)
        sequence_fail("Unbound program callback");
    return callback(sequence, track, program);
}

uint32 spu_sequence_dispatch_pitch(uint32 sequence, uint32 track)
{
    SpuSequencePairCallback callback = spu_sequence_callbacks()->pitch;
    if (!callback)
        sequence_fail("Unbound pitch callback");
    return callback(sequence, track);
}

uint32 spu_sequence_dispatch_meta(uint32 sequence, uint32 track, uint32 event)
{
    SpuSequenceEventCallback callback = spu_sequence_callbacks()->meta;
    if (!callback)
        sequence_fail("Unbound meta-event callback");
    return callback(sequence, track, event);
}

uint32 spu_sequence_dispatch_control(uint32 sequence, uint32 track, uint32 control)
{
    SpuSequenceEventCallback callback = spu_sequence_callbacks()->control;
    if (!callback)
        sequence_fail("Unbound control callback");
    return callback(sequence, track, control);
}

uint32 spu_sequence_dispatch_controller(uint32 sequence, uint32 track, uint8 control, uint8 value)
{
    SpuSequenceEventCallback callback;
    if (control == 121)
    {
        SpuSequencePairCallback reset = spu_sequence_callbacks()->reset_all;
        if (!reset)
            sequence_fail("Unbound reset-all callback");
        return reset(sequence, track);
    }
    switch (control)
    {
        case 6:
            callback = spu_sequence_callbacks()->data_entry;
            break;
        case 7:
            callback = spu_sequence_callbacks()->volume;
            break;
        case 10:
            callback = spu_sequence_callbacks()->pan;
            break;
        case 11:
            callback = spu_sequence_callbacks()->expression;
            break;
        case 64:
            callback = spu_sequence_callbacks()->damper;
            break;
        case 98:
            callback = spu_sequence_callbacks()->nrpn_lsb;
            break;
        case 99:
            callback = spu_sequence_callbacks()->nrpn_msb;
            break;
        case 100:
            callback = spu_sequence_callbacks()->rpn_lsb;
            break;
        case 101:
            callback = spu_sequence_callbacks()->rpn_msb;
            break;
        case 91:
            callback = spu_sequence_callbacks()->reverb;
            break;
        default:
            sequence_fail("Unsupported controller callback");
            return 0;
    }
    if (!callback)
        sequence_fail("Unbound controller callback");
    return callback(sequence, track, value);
}

// Registration tokens borrow platform callbacks and are never serialized
static struct
{
    PsxInterruptCallback irq_previous[11];
    PsxInterruptCallback irq_installed[11];
    PsxInterruptCallback vblank_previous;
    PsxInterruptCallback vblank_installed;
    uint32 vblank_owned;
} sequence_timer_bindings;

static PsxInterruptCallback sequence_timer_vblank(PsxInterruptCallback callback)
{
    // VSyncCallback returns a native intptr, not a PS1 address
    PsxInterruptCallback previous = (PsxInterruptCallback)VSyncCallback(callback);
    if (!sequence_timer_bindings.vblank_owned || previous != sequence_timer_bindings.vblank_installed)
        sequence_timer_bindings.vblank_previous = previous;
    sequence_timer_bindings.vblank_installed = callback;
    sequence_timer_bindings.vblank_owned = 1;
    return previous;
}

static void sequence_timer_interrupt(uint8 interrupt, PsxInterruptCallback callback)
{
    PsxInterruptCallback previous;
    if (interrupt >= 11 || !callback)
        sequence_fail("Invalid timer interrupt callback");
    previous = InterruptCallback(interrupt, callback);
    if (previous != sequence_timer_bindings.irq_installed[interrupt])
        sequence_timer_bindings.irq_previous[interrupt] = previous;
    sequence_timer_bindings.irq_installed[interrupt] = callback;
}

void spu_sequence_stop_timer(void)
{
    uint32 index, owned = sequence_timer_bindings.vblank_owned;
    sint32 critical;
    for (index = 0; index < 11; ++index)
        owned |= sequence_timer_bindings.irq_installed[index] != 0;
    if (!owned)
        return;
    critical = xport_bios_enter_critical();
    for (index = 0; index < 11; ++index)
    {
        PsxInterruptCallback installed = sequence_timer_bindings.irq_installed[index];
        if (installed)
        {
            PsxInterruptCallback current = InterruptCallback((sint32)index, 0);
            InterruptCallback((sint32)index, current == installed ? sequence_timer_bindings.irq_previous[index] : current);
        }
    }
    if (sequence_timer_bindings.vblank_owned)
    {
        PsxInterruptCallback current = (PsxInterruptCallback)VSyncCallback(0);
        VSyncCallback(current == sequence_timer_bindings.vblank_installed ? sequence_timer_bindings.vblank_previous : current);
    }
    memset(&sequence_timer_bindings, 0, sizeof(sequence_timer_bindings));
    if (critical)
        xport_bios_exit_critical();
}

static void sequence_timer_chain(void)
{
    PsxInterruptCallback previous = spu_sequence_clock()->previous_vblank;
    PsxInterruptCallback tick;
    if (previous)
        previous();
    tick = spu_sequence_clock()->tick;
    if (!tick)
        sequence_fail("Unbound sequence tick callback");
    tick();
}

static void sequence_timer_half(void)
{
    if (spu_sequence_clock()->phase)
    {
        PsxInterruptCallback tick = spu_sequence_clock()->tick;
        spu_sequence_clock()->phase = 0;
        if (!tick)
            sequence_fail("Unbound sequence tick callback");
        tick();
    }
    else
        spu_sequence_clock()->phase = 1;
}

uint32 spu_sequence_select_tick_mode(uint32 mode, uint32 video)
{
    return spu_sequence_clock_tick_mode(spu_sequence_clock(), &sequence_manager.tick_rate, mode, video);
}

void spu_sequence_set_tick_mode(sint32 mode)
{
    (void)spu_sequence_select_tick_mode((uint32)mode, (uint32)GetVideoMode());
}

void spu_sequence_start_timer(uint32 vblank_counter)
{
    uint32 source = 0xF2000002, rate = 0x44E8;
    sint32 setting;
    PsxInterruptCallback callback;
    spu_sequence_clock()->interrupt = 6;
    spu_sequence_clock()->direct_vblank = 0;
    spu_sequence_clock()->half_rate = 0;
    spu_sequence_clock()->previous_vblank = 0;
    setting = spu_sequence_clock()->mode;
    if (!setting)
    {
        spu_sequence_clock()->interrupt = 127;
        return;
    }
    if (setting == 3)
        rate = 0x89D0;
    else if (setting == 5)
    {
        spu_sequence_clock()->interrupt = 0;
        if (vblank_counter)
        {
            source = 0xF2000003;
            rate = 1;
        }
        else
            spu_sequence_clock()->direct_vblank = 1;
    }
    else if (setting != 2)
    {
        if (spu_sequence_clock()->manual)
            return;
        setting = spu_sequence_clock()->mode;
        if (!setting)
            sequence_fail("Sequence timer division by zero");
        if (setting < 70)
        {
            rate = (uint32)(0x204CC0 / setting);
            ++spu_sequence_clock()->half_rate;
        }
        else
            rate = (uint32)(0x409980 / setting);
    }
    xport_bios_enter_critical();
    if (spu_sequence_clock()->direct_vblank)
    {
        if (!spu_sequence_clock()->tick)
            sequence_fail("Unbound sequence tick callback");
        sequence_timer_vblank(spu_sequence_clock()->tick);
    }
    else
    {
        ResetRCnt(source);
        SetRCnt(source, (uint16)rate, 4096);
        if (!spu_sequence_clock()->interrupt)
        {
            spu_sequence_clock()->previous_vblank = sequence_timer_vblank(0);
            callback = sequence_timer_chain;
        }
        else
            callback = spu_sequence_clock()->half_rate ? sequence_timer_half : spu_sequence_clock()->tick;
        sequence_timer_interrupt(spu_sequence_clock()->interrupt, callback);
    }
    xport_bios_exit_critical();
}

void spu_sequence_stream_init(uint32 sequences, uint32 tracks)
{
    SpuSequenceTrack *tracks_new = 0;
    if (sequences || tracks)
    {
        if (!sequences || sequences > 32 || !tracks || tracks > 32767)
            sequence_fail("Invalid sequence/track counts");
        tracks_new = (SpuSequenceTrack *)calloc((size_t)sequences * tracks, sizeof(*tracks_new));
        if (!tracks_new)
            sequence_fail("Cannot allocate sequence stream table");
    }
    free(sequence_tracks);
    sequence_tracks = tracks_new;
    sequence_stream_count = sequences;
    sequence_stream_tracks = tracks;
    sequence_manager.sequence_count = (sint16)sequences;
    sequence_manager.track_count = (sint16)tracks;
}

SpuSequenceManager *spu_sequence_manager(void)
{
    return &sequence_manager;
}

void spu_sequence_reset(void)
{
    SpuSequenceManager initial = {0, 0, 60, 0, 0};
    SpuSequenceClock clock_initial = {60, 1, 0, 0, 0, 0, 127, 0};
    spu_sequence_stop_timer();
    spu_sequence_stream_init(0, 0);
    sequence_manager = initial;
    *spu_sequence_clock() = clock_initial;
    memset(spu_sequence_callbacks(), 0, sizeof(SpuSequenceCallbacks));
}

SpuSequenceTrack *spu_sequence_track(sint16 sequence, sint16 track)
{
    if (sequence < 0 || (uint32)sequence >= sequence_stream_count || track < 0 || (uint32)track >= sequence_stream_tracks)
        sequence_fail("Sequence/track outside configured table");
    return sequence_tracks + (uint32)sequence * sequence_stream_tracks + (uint32)track;
}

SpuSequenceStream *spu_sequence_stream(sint16 sequence, sint16 track)
{
    return &spu_sequence_track(sequence, track)->stream;
}

static void sequence_reset_playback(SpuSequenceTrack *track)
{
    track->flags = 0;
    track->next_sequence = -1;
    track->next_track = 0;
    track->volume_step = 0;
    track->volume_prev = 0;
    track->volume_duration = 0;
    track->volume_elapsed = 0;
    track->tempo_step = 0;
    track->tempo_target = 0;
    track->tempo_remaining = 0;
    track->tempo_duration = 0;
    track->tempo_interval = 0;
    track->volume_left = 127;
    track->volume_right = 127;
}

uint32 spu_sequence_set_table(sint16 sequences, sint16 tracks)
{
    if (sequences <= 0 || sequences > 32 || tracks <= 0)
        sequence_fail("Invalid sequence table dimensions");
    if (sequence_manager.sequence_count != sequences || sequence_manager.track_count != tracks)
        spu_sequence_stream_init((uint32)sequences, (uint32)tracks);
    for (uint32 reserved = (uint32)sequences; reserved < 32; ++reserved)
        sequence_manager.opened |= 1u << reserved;
    for (sint16 sequence = 0; sequence < sequences; ++sequence)
        for (sint16 index = 0; index < tracks; ++index)
        {
            SpuSequenceTrack *track = spu_sequence_track(sequence, index);
            sequence_reset_playback(track);
            track->saved_left = 127;
            track->saved_right = 127;
        }
    return 0;
}

uint32 spu_sequence_close(sint16 sequence, SpuSequenceVolumeSet set_volume, SpuSequencePackedHandler key_off)
{
    if (!set_volume || !key_off || sequence < 0 || sequence >= sequence_manager.sequence_count)
        sequence_fail("Invalid sequence close binding");
    set_volume(sequence, 0, 0, 1);
    key_off(sequence);
    uint32 result = sequence_manager.opened & ~(1u << (uint32)sequence);
    sequence_manager.opened = result;
    for (sint16 index = 0; index < sequence_manager.track_count; ++index)
    {
        sequence_reset_playback(spu_sequence_track(sequence, index));
        result = 0;
    }
    return result;
}

static uint32 sequence_header_byte(SpuSequenceStream *stream)
{
    uint32 cursor = stream->cursor;
    uint32 byte = spu_sequence_stream_byte(stream, cursor);
    stream->cursor = cursor + 1u;
    return byte;
}

static uint32 sequence_header_be(SpuSequenceStream *stream, uint32 bytes)
{
    uint32 value = 0;
    while (bytes--)
        value = (value << 8) | sequence_header_byte(stream);
    return value;
}

static void sequence_open_fields(SpuSequenceTrack *track, sint16 bank)
{
    track->bank = (uint8)bank;
    track->resolution = 0;
    memset(track->control_data, 0, sizeof(track->control_data));
    track->channel = 0;
    track->initial_delta = 0;
    track->elapsed_delta = 0;
    track->initial_tempo = 0;
    track->initial_tick_step = 0;
    track->plays_done = 0;
    track->play_limit = 1;
    track->playing = 0;
    track->delta = 0;
    track->loop_active = 0;
    track->running_status = 0;
    track->muted_channels = 0;
    track->time_signature[0] = 0;
    track->time_signature[1] = 0;
    for (uint32 channel = 0; channel < 16; ++channel)
    {
        track->channel_program[channel] = (uint8)channel;
        track->channel_pan[channel] = 64;
        track->channel_volume[channel] = 127;
    }
    track->countdown = 1;
}

static void sequence_open_tempo(SpuSequenceTrack *track)
{
    uint32 tempo = sequence_header_be(&track->stream, 3);
    if (!tempo)
        xport_mips_break(7u);
    track->initial_tempo = 60000000u / tempo + (60000000u % tempo > (tempo >> 1));
    track->tempo = track->initial_tempo;
    track->time_signature[0] = (uint8)sequence_header_byte(&track->stream);
    track->time_signature[1] = (uint8)sequence_header_byte(&track->stream);
}

static void sequence_open_delta(SpuSequenceTrack *track)
{
    uint32 delta = spu_sequence_stream_delta(&track->stream, &track->elapsed_delta);
    uint32 product = (uint32)(sint32)(sint16)track->resolution * track->initial_tempo;
    uint32 rate = sequence_manager.tick_rate;
    uint32 threshold = rate * 60u;
    track->stream.loop_start = track->stream.cursor;
    track->initial_delta = delta;
    track->delta = delta;
    track->stream.loop_end = 0;
    track->stream.loop_end_set = 0;
    track->stream.replay = track->stream.cursor;
    track->stream.start = track->stream.cursor;
    if (product * 10u < threshold)
    {
        if (!product)
            xport_mips_break(7u);
        uint32 quotient = rate * 600u / product;
        track->countdown = (uint16)quotient;
        track->tick_step = (uint16)quotient;
    }
    else
    {
        product = (uint32)(sint32)(sint16)track->resolution * track->initial_tempo * 10u;
        if (!threshold)
            xport_mips_break(7u);
        uint32 quotient = product / threshold;
        uint32 remainder = product % threshold;
        track->countdown = 0xFFFFu;
        track->tick_step = (uint16)quotient;
        if (rate * 30u < remainder)
            track->tick_step = (uint16)(quotient + 1u);
    }
    track->initial_tick_step = track->tick_step;
}

static void sequence_open_callbacks(const SpuSequenceOpenCallbacks *callbacks)
{
    if (!callbacks || !callbacks->publish || !callbacks->error)
        sequence_fail("Missing native sequence open callbacks");
}

static sint32 sequence_open_slot(void)
{
    for (sint16 sequence = 0; sequence < sequence_manager.sequence_count && sequence < 31; ++sequence)
        if (!(sequence_manager.opened & (1u << (uint32)sequence)))
            return sequence;
    return -1;
}

uint32 spu_sequence_open(const uint8 *data, uint32 size, sint16 bank, const SpuSequenceOpenCallbacks *callbacks)
{
    sequence_open_callbacks(callbacks);
    sint32 sequence = sequence_open_slot();
    if (sequence < 0)
    {
        callbacks->error(0);
        return 0xFFFFFFFFu;
    }
    sequence_manager.opened |= 1u << (uint32)sequence;
    SpuSequenceTrack *track = spu_sequence_track((sint16)sequence, 0);
    sequence_open_fields(track, bank);
    spu_sequence_stream_bind(&track->stream, data, size);
    uint32 first = spu_sequence_stream_byte(&track->stream, 0);
    sint32 result = 0;
    if (first != 'S' && first != 'p')
        callbacks->error(2);
    else
    {
        track->stream.cursor = 7;
        if (sequence_header_byte(&track->stream) != 1)
        {
            callbacks->error(1);
            result = -1;
        }
        else
        {
            track->resolution = (uint16)sequence_header_be(&track->stream, 2);
            sequence_open_tempo(track);
            sequence_open_delta(track);
        }
    }
    callbacks->publish();
    if (result == -1)
    {
        spu_sequence_stream_clear(spu_sequence_stream((sint16)sequence, 0));
        return 0xFFFFFFFFu;
    }
    return (uint32)sequence;
}

sint32 spu_sequence_sep_initialize(sint16 sequence, sint16 separation, sint16 bank, const uint8 *data, uint32 size, const SpuSequenceOpenCallbacks *callbacks)
{
    sequence_open_callbacks(callbacks);
    SpuSequenceTrack *track = spu_sequence_track(sequence, separation);
    sequence_open_fields(track, bank);
    spu_sequence_stream_bind(&track->stream, data, size);
    uint32 prefix = 0;
    if (separation == 0)
    {
        uint32 first = spu_sequence_stream_byte(&track->stream, 0);
        if (first == 'S' || first == 'p')
        {
            track->stream.cursor = 5;
            if (sequence_header_byte(&track->stream) != 0)
            {
                callbacks->error(3);
                spu_sequence_stream_clear(&track->stream);
                return -1;
            }
            prefix = 8;
        }
    }
    else
        prefix = 2;
    track->stream.cursor = prefix;
    track->resolution = (uint16)sequence_header_be(&track->stream, 2);
    sequence_open_tempo(track);
    uint32 bytes = sequence_header_be(&track->stream, 4);
    prefix += 11;
    if (prefix > size || bytes > size - prefix)
        sequence_fail("SEP track outside sequence data span");
    track->stream.size = prefix + bytes;
    sequence_open_delta(track);
    return (sint32)(prefix + bytes);
}

uint32 spu_sequence_sep_open(const uint8 *data, uint32 size, sint16 bank, sint16 tracks, const SpuSequenceOpenCallbacks *callbacks)
{
    sequence_open_callbacks(callbacks);
    if (tracks < 0 || tracks > sequence_manager.track_count)
        sequence_fail("SEP track count outside configured table");
    sint32 sequence = -1;
    if (sequence_manager.opened != 0xFFFFFFFFu)
    {
        callbacks->publish();
        sequence = sequence_open_slot();
    }
    if (sequence < 0)
    {
        callbacks->error(0);
        return 0xFFFFFFFFu;
    }
    sequence_manager.opened |= 1u << (uint32)sequence;
    for (sint16 index = 0; index < tracks; ++index)
    {
        sint32 bytes = spu_sequence_sep_initialize((sint16)sequence, index, bank, data, size, callbacks);
        if (bytes == -1)
        {
            for (sint16 initialized = 0; initialized <= index; ++initialized)
                spu_sequence_stream_clear(spu_sequence_stream((sint16)sequence, initialized));
            return 0xFFFFFFFFu;
        }
        data += (uint32)bytes;
        size -= (uint32)bytes;
    }
    return (uint32)sequence;
}

static SpuVmGuestBinding spu_vm_binding(void)
{
    SpuVmGuestBinding binding;
    spu_vm_guest_binding(&binding);
    if (!binding.context)
    {
#ifndef NDEBUG
        fprintf(stderr, "PsyQ voice manager requires the guest VM binding\n");
#endif
        abort();
    }
    return binding;
}

#if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
typedef const uint8 *VM_VAB_REF;

static SpuVabNativeView vm_vab_view(const SpuVmGuestBinding *binding)
{
    SpuVabNativeView view;
    if (!spu_vab_native_view((sint16)r_u8(binding->context + 1), &view))
    {
    #ifndef NDEBUG
        fprintf(stderr, "PsyQ native VAB selection has no open bank\n");
    #endif
        abort();
    }
    return view;
}
#else
typedef uint32 VM_VAB_REF;
#endif

static VM_VAB_REF vm_vab_header(const SpuVmGuestBinding *binding)
{
#if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    return vm_vab_view(binding).header;
#else
    return r_u32(binding->header_pointer);
#endif
}

static VM_VAB_REF vm_vab_programs(const SpuVmGuestBinding *binding)
{
#if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    return vm_vab_view(binding).programs;
#else
    return r_u32(binding->program_pointer);
#endif
}

static VM_VAB_REF vm_vab_tones(const SpuVmGuestBinding *binding)
{
#if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    return vm_vab_view(binding).tones;
#else
    return r_u32(binding->tone_pointer);
#endif
}

static uint8 vm_vab_read8(VM_VAB_REF source, uint32 offset)
{
#if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    return source[offset];
#else
    return r_u8(source + offset);
#endif
}

static uint16 vm_vab_read16(VM_VAB_REF source, uint32 offset)
{
#if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    return (*(const uint16 *)(source + offset));
#else
    return r_u16(source + offset);
#endif
}

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
sint32 _SsVmVSetUp(uint16 bank, sint16 program)
{
    return spu_vab_select_native(bank, program);
}
#else
sint32 _SsVmVSetUp(uint16 bank, sint16 program)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    #if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    SpuVabNativeView view;
    uint32 group;
    if (!spu_vab_native_view((sint16)bank, &view) || program < 0 || program >= view.program_bytes / 16)
        return -1;
    memcpy(&group, view.programs + program * 16 + 8, sizeof(group));
    w_u8(binding.context + 1, bank);
    w_u8(binding.context + 6, program);
    w_u8(binding.context + 7, group);
    return 0;
    #else
    uint32 header, programs, tones, row;
    if (bank >= 16u || r_u8(binding.bank_flags + bank) != 1u)
        return -1;
    if (program >= r_s16(binding.program_limit))
        return -1;
    row = 4u * bank;
    header = r_u32(binding.header_table + row);
    programs = r_u32(binding.program_table + row);
    tones = r_u32(binding.tone_table + row);
    w_u8(binding.context + 1u, (uint8)bank);
    w_u8(binding.context + 6u, (uint8)program);
    w_u32(binding.tone_pointer, tones);
    row = programs + 16u * (uint32)(sint32)program;
    w_u32(binding.header_pointer, header);
    w_u32(binding.program_pointer, programs);
    w_u8(binding.context + 7u, r_u8(row + 8u));
    return 0;
    #endif
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 _SsVmSelectToneAndVag(uint8 *tones, uint8 *vags)
{
    uint32 count = 0u, index = 0u, row, minimum;
    VM_VAB_REF source;
    sint32 note;
    if ((sint8)spu_vm_state()->note.tone_count <= 0)
        return 0u;
    do
    {
        row = ((uint32)(sint32)(sint8)spu_vm_state()->note.program_tone_index * 16u + (uint32)(sint32)(sint8)index) * 32u;
        source = spu_vm_native_bank().tones + row;
        minimum = vm_vab_read8(source, 6u);
        note = (sint8)spu_vm_state()->note.note;
        if (note >= (sint32)minimum && (sint32)vm_vab_read8(source, 7u) >= note)
        {
            vags[count] = vm_vab_read8(source, 22u);
            tones[count] = (uint8)index;
            ++count;
        }
        ++index;
    } while ((sint32)(sint8)index < (sint8)spu_vm_state()->note.tone_count);
    return (uint8)count;
}
#else
uint32 _SsVmSelectToneAndVag(uint8 *tones, uint8 *vags)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 count = 0u, index = 0u, row, minimum;
    VM_VAB_REF source;
    sint32 note;
    if (r_s8(binding.context) <= 0)
        return 0u;
    do
    {
        row = ((uint32)(sint32)r_s8(binding.context + 7u) * 16u + (uint32)(sint32)(sint8)index) * 32u;
        source = vm_vab_tones(&binding) + row;
        minimum = vm_vab_read8(source, 6u);
        note = r_s8(binding.context + 2u);
        if (note >= (sint32)minimum && (sint32)vm_vab_read8(source, 7u) >= note)
        {
            vags[count] = vm_vab_read8(source, 22u);
            tones[count] = (uint8)index;
            ++count;
        }
        ++index;
    } while ((sint32)(sint8)index < r_s8(binding.context));
    return (uint8)count;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 _SsVmAlloc(void)
{
    uint32 selected = 99u, best = 99u, envelope = 0xFFFFu, ties = 0u, age = 0u;
    uint32 threshold, protection, index, raw_priority, current_envelope, current_age, priority_byte;
    SpuVoiceState *row;
    sint32 count, priority, signed_age;
    threshold = (uint32)(sint32)(sint8)spu_vm_state()->note.priority;
    count = (sint8)spu_vm_state()->events.voice_count;
    if (count > 0)
    {
        protection = spu_vm_state()->protection;
        for (index = 0u; (sint32)(uint8)index < count; ++index)
        {
            if (protection & (1u << ((uint8)index & 31u)))
                continue;
            row = spu_vm_voice((uint8)index);
            if ((sint8)row->status == 0 && row->envelope == 0u)
            {
                selected = index;
                break;
            }
            priority = (sint16)row->priority;
            raw_priority = row->priority;
            if (priority < (sint32)(uint16)threshold)
            {
                threshold = raw_priority;
                best = index;
                envelope = row->envelope;
                age = row->age;
                ties = 1u;
            }
            else if (priority == (sint32)(uint16)threshold)
            {
                current_envelope = row->envelope;
                ++ties;
                if (current_envelope < (uint16)envelope)
                {
                    age = row->age;
                    envelope = current_envelope;
                    best = index;
                }
                else if (current_envelope == (uint16)envelope)
                {
                    signed_age = (sint16)row->age;
                    current_age = row->age;
                    if ((sint32)age < signed_age)
                    {
                        age = current_age;
                        best = index;
                    }
                }
            }
        }
    }
    if ((uint8)selected == 99u)
    {
        selected = best;
        if ((uint8)ties == 0u)
            selected = spu_vm_state()->events.voice_count;
    }
    count = (sint8)spu_vm_state()->events.voice_count;
    if ((sint32)(uint8)selected < count)
    {
        if (count > 0)
        {
            protection = spu_vm_state()->protection;
            for (index = 0u; (sint32)(uint8)index < count; ++index)
            {
                if (protection & (1u << ((uint8)index & 31u)))
                    continue;
                row = spu_vm_voice((uint8)index);
                current_age = row->age;
                row->age = (uint16)((uint16)(current_age + 1u));
            }
        }
        row = spu_vm_voice((uint8)selected);
        row->age = (uint16)(0u);
        priority_byte = spu_vm_state()->note.priority;
        row->pitch_modulation[0] = (uint16)(0u);
        row->volume_modulation[0] = (uint16)(0u);
        row->priority = (uint16)((uint16)(sint16)(sint8)priority_byte);
    }
    return (uint8)selected;
}
#else
uint32 _SsVmAlloc(void)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 selected = 99u, best = 99u, envelope = 0xFFFFu, ties = 0u, age = 0u;
    uint32 threshold, protection, index, row, raw_priority, current_envelope, current_age, priority_byte;
    sint32 count, priority, signed_age;
    threshold = (uint32)(sint32)r_s8(binding.context + 15u);
    count = r_s8(binding.voice_count);
    if (count > 0)
    {
        protection = r_u32(binding.protection);
        for (index = 0u; (sint32)(uint8)index < count; ++index)
        {
            if (protection & (1u << ((uint8)index & 31u)))
                continue;
            row = binding.voices + 54u * (uint8)index;
            if (r_s8(row + 29u) == 0 && r_u16(row + 6u) == 0u)
            {
                selected = index;
                break;
            }
            priority = r_s16(row + 26u);
            raw_priority = r_u16(row + 26u);
            if (priority < (sint32)(uint16)threshold)
            {
                threshold = raw_priority;
                best = index;
                envelope = r_u16(row + 6u);
                age = r_u16(row + 2u);
                ties = 1u;
            }
            else if (priority == (sint32)(uint16)threshold)
            {
                current_envelope = r_u16(row + 6u);
                ++ties;
                if (current_envelope < (uint16)envelope)
                {
                    age = r_u16(row + 2u);
                    envelope = current_envelope;
                    best = index;
                }
                else if (current_envelope == (uint16)envelope)
                {
                    signed_age = r_s16(row + 2u);
                    current_age = r_u16(row + 2u);
                    if ((sint32)age < signed_age)
                    {
                        age = current_age;
                        best = index;
                    }
                }
            }
        }
    }
    if ((uint8)selected == 99u)
    {
        selected = best;
        if ((uint8)ties == 0u)
            selected = r_u8(binding.voice_count);
    }
    count = r_s8(binding.voice_count);
    if ((sint32)(uint8)selected < count)
    {
        if (count > 0)
        {
            protection = r_u32(binding.protection);
            for (index = 0u; (sint32)(uint8)index < count; ++index)
            {
                if (protection & (1u << ((uint8)index & 31u)))
                    continue;
                row = binding.voices + 54u * (uint8)index;
                current_age = r_u16(row + 2u);
                w_u16(row + 2u, (uint16)(current_age + 1u));
            }
        }
        row = binding.voices + 54u * (uint8)selected;
        w_u16(row + 2u, 0u);
        priority_byte = r_u8(binding.context + 15u);
        w_u16(row + 42u, 0u);
        w_u16(row + 30u, 0u);
        w_u16(row + 26u, (uint16)(sint16)(sint8)priority_byte);
    }
    return (uint8)selected;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 _SsVmDoAllocate(void)
{
    uint32 voice, offset, index, mask, value, vag, adsr, release, result;
    SpuVoiceState *row;
    sint32 fake_program, tone;
    VM_VAB_REF source;
    voice = spu_vm_state()->note.voice;
    offset = (uint32)((sint32)(sint16)(uint16)(voice * 8u) * 2);
    row = spu_vm_voice((uint32)(sint32)(sint16)voice);
    row->envelope = (uint16)(0x7FFFu);
    for (index = 0u; index < 16u; ++index)
    {
        voice = (uint32)(sint32)(sint16)spu_vm_state()->note.voice;
        mask = spu_vm_state()->events.silence_history[index];
        spu_vm_state()->events.silence_history[index] = (uint32)(mask & ~(1u << (voice & 31u)));
    }
    vag = spu_vm_state()->note.sample;
    source = (uint32)(((sint32)(sint16)vag - 1) / 2) * 16u + spu_vm_native_bank().programs;
    value = vm_vab_read16(source, (vag & 1u) ? 12u : 14u);
    spu_vm_state()->registers[offset / 2 + 3] = (uint16)((uint16)value);
    voice = (uint32)(sint32)(sint16)spu_vm_state()->note.voice;
    value = spu_vm_state()->dirty[voice];
    spu_vm_state()->dirty[voice] = (uint8)((uint8)(value | 8u));
    fake_program = (sint8)spu_vm_state()->note.program_tone_index;
    tone = (sint8)spu_vm_state()->note.tone;
    source = (uint32)(fake_program * 16 + tone) * 32u + spu_vm_native_bank().tones;
    value = vm_vab_read16(source, 16u);
    spu_vm_state()->registers[offset / 2 + 4] = (uint16)((uint16)value);
    adsr = vm_vab_read16(source, 18u);
    release = spu_vm_state()->release_offset + (adsr & 31u);
    if ((sint16)(uint16)release >= 32)
        release = 31u;
    spu_vm_state()->registers[offset / 2 + 5] = (uint16)((uint16)(release | (adsr & 0xFFE0u)));
    voice = (uint32)(sint32)(sint16)spu_vm_state()->note.voice;
    result = spu_vm_state()->dirty[voice] | 0x30u;
    spu_vm_state()->dirty[voice] = (uint8)((uint8)result);
    return result;
}
#else
uint32 _SsVmDoAllocate(void)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 values, flags, voice, offset, row, index, mask, value, vag, adsr, release, result;
    sint32 fake_program, tone;
    VM_VAB_REF source;
    spu_voice_cache_binding(&values, &flags);
    if (!values || !flags)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsVmDoAllocate requires the libsnd voice cache binding\n");
    #endif
        abort();
    }
    voice = r_u16(binding.context + 24u);
    offset = (uint32)((sint32)(sint16)(uint16)(voice * 8u) * 2);
    row = binding.voices + 54u * (uint32)(sint32)(sint16)voice;
    w_u16(row + 6u, 0x7FFFu);
    for (index = 0u; index < 16u; ++index)
    {
        voice = (uint32)(sint32)r_s16(binding.context + 24u);
        mask = r_u32(binding.channel_masks + 4u * index);
        w_u32(binding.channel_masks + 4u * index, mask & ~(1u << (voice & 31u)));
    }
    vag = r_u16(binding.context + 22u);
    source = (uint32)(((sint32)(sint16)vag - 1) / 2) * 16u + vm_vab_programs(&binding);
    value = vm_vab_read16(source, (vag & 1u) ? 12u : 14u);
    w_u16(values + offset + 6u, (uint16)value);
    voice = (uint32)(sint32)r_s16(binding.context + 24u);
    value = r_u8(flags + voice);
    w_u8(flags + voice, (uint8)(value | 8u));
    fake_program = r_s8(binding.context + 7u);
    tone = r_s8(binding.context + 12u);
    source = (uint32)(fake_program * 16 + tone) * 32u + vm_vab_tones(&binding);
    value = vm_vab_read16(source, 16u);
    w_u16(values + offset + 8u, (uint16)value);
    adsr = vm_vab_read16(source, 18u);
    release = r_u16(binding.release_offset) + (adsr & 31u);
    if ((sint16)(uint16)release >= 32)
        release = 31u;
    w_u16(values + offset + 10u, (uint16)(release | (adsr & 0xFFE0u)));
    voice = (uint32)(sint32)r_s16(binding.context + 24u);
    result = r_u8(flags + voice) | 0x30u;
    w_u8(flags + voice, (uint8)result);
    return result;
}
#endif

static void vmNoiseOn(uint8 voice)
{
#ifndef NDEBUG
    fprintf(stderr, "Unimplemented PsyQ vmNoiseOn voice %u\n", voice);
#endif
    abort();
}

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 note2pitch(void)
{
    sint32 note = (sint8)spu_vm_state()->note.note;
    uint8 center = spu_vm_state()->note.center_note;
    uint8 shift = spu_vm_state()->note.fine_tune;
    return SsPitchFromNote(note, 0, center, shift);
}
#else
uint32 note2pitch(void)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    sint32 note = r_s8(binding.context + 2u);
    uint8 center = r_u8(binding.context + 16u);
    uint8 shift = r_u8(binding.context + 17u);
    return SsPitchFromNote(note, 0, center, shift);
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 _SsVmKeyOnNow(uint16 pitch)
{
    uint32 volume, left, right, voice, offset;
    SpuSequenceTrack *row;
    uint32 pan, low_mask, high_mask, low, high, key_high, off_high, key_low, result;
    sint32 velocity, program_volume, tone_volume;
    sint16 identity, initial_voice;
    VM_VAB_REF header;
    header = spu_vm_native_bank().header;
    volume = vm_vab_read8(header, 24u);
    velocity = (sint8)spu_vm_state()->note.velocity;
    volume = (uint32)(velocity * (sint32)(volume * 0x3FFFu));
    program_volume = (sint8)spu_vm_state()->note.program_volume;
    volume = (uint32)((sint32)volume / 16129);
    volume *= (uint32)program_volume;
    tone_volume = (sint8)spu_vm_state()->note.tone_volume;
    volume *= (uint32)tone_volume;
    initial_voice = (sint16)spu_vm_state()->note.voice;
    offset = 2u * (uint16)((uint32)(sint32)initial_voice * 8u);
    volume /= 16129u;
    identity = (sint16)spu_vm_state()->note.sequence;
    row = identity == 33 ? 0 : spu_sequence_track((sint16)((uint16)identity & 255), (sint16)(((uint16)identity & 0xFF00) >> 8));
    left = volume;
    right = volume;
    if (identity != 33)
    {
        low = row->volume_left;
        left *= low;
        high = row->volume_right;
        right *= high;
        left /= 127u;
        right /= 127u;
    }
    pan = spu_vm_state()->note.tone_pan;
    if (pan < 64u)
        right = (right * pan) / 63u;
    else
        left = (left * (127u - pan)) / 63u;
    pan = spu_vm_state()->note.program_pan;
    if (pan < 64u)
        right = (right * pan) / 63u;
    else
        left = (left * (127u - pan)) / 63u;
    pan = spu_vm_state()->note.pan;
    if (pan < 64u)
        right = (right * pan) / 63u;
    else
        left = (left * (127u - pan)) / 63u;
    if ((sint16)spu_vm_state()->mono_mode == 1)
    {
        if (left < right)
            left = right;
        else
            right = left;
    }
    if ((sint16)spu_vm_state()->note.sequence != 33)
    {
        left = (left * left) / 0x3FFFu;
        right = (right * right) / 0x3FFFu;
    }
    spu_vm_state()->registers[offset / 2 + 2] = (uint16)(pitch);
    spu_vm_state()->registers[offset / 2] = (uint16)((uint16)left);
    spu_vm_state()->registers[offset / 2 + 1] = (uint16)((uint16)right);
    voice = (uint32)(sint32)(sint16)spu_vm_state()->note.voice;
    spu_vm_state()->dirty[voice] = (uint8)(spu_vm_state()->dirty[voice] | 7u);
    voice = (uint32)(sint32)(sint16)spu_vm_state()->note.voice;
    spu_vm_voice(voice)->pitch = (uint16)(pitch);
    voice = (uint32)(sint32)(sint16)spu_vm_state()->note.voice;
    if ((sint32)voice < 16)
    {
        low_mask = 1u << (voice & 31u);
        high_mask = 0u;
    }
    else
    {
        low_mask = 0u;
        high_mask = 1u << ((voice - 16u) & 31u);
    }
    if (spu_vm_state()->note.tone_mode & 4u)
    {
        low = spu_vm_state()->events.reverb[0];
        high = spu_vm_state()->events.reverb[1];
        spu_vm_state()->events.reverb[0] = (uint16)((uint16)(low | low_mask));
        spu_vm_state()->events.reverb[1] = (uint16)((uint16)(high | high_mask));
    }
    else
    {
        low = spu_vm_state()->events.reverb[0];
        spu_vm_state()->events.reverb[0] = (uint16)((uint16)(low & ~low_mask));
        high = spu_vm_state()->events.reverb[1];
        spu_vm_state()->events.reverb[1] = (uint16)((uint16)(high & ~high_mask));
    }
    low = spu_vm_state()->events.noise[0];
    key_high = spu_vm_state()->events.key_on[1];
    spu_vm_state()->events.noise[0] = (uint16)((uint16)(low & ~low_mask));
    off_high = spu_vm_state()->events.noise[1] & ~high_mask;
    key_low = spu_vm_state()->events.key_on[0];
    key_high |= high_mask;
    spu_vm_state()->events.key_on[1] = (uint16)((uint16)key_high);
    spu_vm_state()->events.noise[1] = (uint16)((uint16)off_high);
    low = spu_vm_state()->events.key_off[0];
    key_low |= low_mask;
    spu_vm_state()->events.key_on[0] = (uint16)((uint16)key_low);
    spu_vm_state()->events.key_off[0] = (uint16)((uint16)(low & ~key_low));
    result = spu_vm_state()->events.key_off[1] & ~key_high;
    spu_vm_state()->events.key_off[1] = (uint16)((uint16)result);
    return result;
}
    #else
uint32 _SsVmKeyOnNow(uint16 pitch)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 values, flags_address, volume, left, right, voice, offset;
    SpuSequenceTrack *row;
    uint32 pan, low_mask, high_mask, low, high, key_high, off_high, key_low, result;
    sint32 velocity, program_volume, tone_volume;
    sint16 identity, initial_voice;
    VM_VAB_REF header;
    spu_voice_cache_binding(&values, &flags_address);
    if (!values || !flags_address)
    {
        #ifndef NDEBUG
        fprintf(stderr, "_SsVmKeyOnNow requires libsnd cache and sequence bindings\n");
        #endif
        abort();
    }
    header = vm_vab_header(&binding);
    volume = vm_vab_read8(header, 24u);
    velocity = r_s8(binding.context + 4u);
    volume = (uint32)(velocity * (sint32)(volume * 0x3FFFu));
    program_volume = r_s8(binding.context + 10u);
    volume = (uint32)((sint32)volume / 16129);
    volume *= (uint32)program_volume;
    tone_volume = r_s8(binding.context + 13u);
    volume *= (uint32)tone_volume;
    initial_voice = r_s16(binding.context + 24u);
    offset = 2u * (uint16)((uint32)(sint32)initial_voice * 8u);
    volume /= 16129u;
    identity = (sint16)r_u16(binding.context + 20u);
    row = identity == 33 ? 0 : spu_sequence_track((sint16)((uint16)identity & 255), (sint16)(((uint16)identity & 0xFF00) >> 8));
    left = volume;
    right = volume;
    if (identity != 33)
    {
        low = row->volume_left;
        left *= low;
        high = row->volume_right;
        right *= high;
        left /= 127u;
        right /= 127u;
    }
    pan = r_u8(binding.context + 14u);
    if (pan < 64u)
        right = (right * pan) / 63u;
    else
        left = (left * (127u - pan)) / 63u;
    pan = r_u8(binding.context + 11u);
    if (pan < 64u)
        right = (right * pan) / 63u;
    else
        left = (left * (127u - pan)) / 63u;
    pan = r_u8(binding.context + 5u);
    if (pan < 64u)
        right = (right * pan) / 63u;
    else
        left = (left * (127u - pan)) / 63u;
    if (r_s16(binding.mono_mode) == 1)
    {
        if (left < right)
            left = right;
        else
            right = left;
    }
    if (r_s16(binding.context + 20u) != 33)
    {
        left = (left * left) / 0x3FFFu;
        right = (right * right) / 0x3FFFu;
    }
    w_u16(values + offset + 4u, pitch);
    w_u16(values + offset, (uint16)left);
    w_u16(values + offset + 2u, (uint16)right);
    voice = (uint32)(sint32)r_s16(binding.context + 24u);
    w_u8(flags_address + voice, r_u8(flags_address + voice) | 7u);
    voice = (uint32)(sint32)r_s16(binding.context + 24u);
    w_u16(binding.voices + 54u * voice + 4u, pitch);
    voice = (uint32)(sint32)r_s16(binding.context + 24u);
    if ((sint32)voice < 16)
    {
        low_mask = 1u << (voice & 31u);
        high_mask = 0u;
    }
    else
    {
        low_mask = 0u;
        high_mask = 1u << ((voice - 16u) & 31u);
    }
    if (r_u8(binding.context + 18u) & 4u)
    {
        low = r_u16(binding.voice_masks + 4u);
        high = r_u16(binding.voice_masks + 44u);
        w_u16(binding.voice_masks + 4u, (uint16)(low | low_mask));
        w_u16(binding.voice_masks + 44u, (uint16)(high | high_mask));
    }
    else
    {
        low = r_u16(binding.voice_masks + 4u);
        w_u16(binding.voice_masks + 4u, (uint16)(low & ~low_mask));
        high = r_u16(binding.voice_masks + 44u);
        w_u16(binding.voice_masks + 44u, (uint16)(high & ~high_mask));
    }
    low = r_u16(binding.voice_masks + 46u);
    key_high = r_u16(binding.voice_masks + 2u);
    w_u16(binding.voice_masks + 46u, (uint16)(low & ~low_mask));
    off_high = r_u16(binding.voice_masks + 48u) & ~high_mask;
    key_low = r_u16(binding.voice_masks);
    key_high |= high_mask;
    w_u16(binding.voice_masks + 2u, (uint16)key_high);
    w_u16(binding.voice_masks + 48u, (uint16)off_high);
    low = r_u16(binding.pending_keyoff);
    key_low |= low_mask;
    w_u16(binding.voice_masks, (uint16)key_low);
    w_u16(binding.pending_keyoff, (uint16)(low & ~key_low));
    result = r_u16(binding.pending_keyoff + 2u) & ~key_high;
    w_u16(binding.pending_keyoff + 2u, (uint16)result);
    return result;
}
    #endif
#else
uint32 _SsVmKeyOnNow(uint16 pitch)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 values, flags_address, table, volume, left, right, row, voice, offset;
    uint32 pan, low_mask, high_mask, low, high, key_high, off_high, key_low, result;
    sint32 velocity, program_volume, tone_volume;
    sint16 identity, initial_voice;
    VM_VAB_REF header;
    spu_voice_cache_binding(&values, &flags_address);
    spu_sequence_tables(&table, NULL);
    if (!values || !flags_address || !table)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsVmKeyOnNow requires libsnd cache and sequence bindings\n");
    #endif
        abort();
    }
    header = vm_vab_header(&binding);
    volume = vm_vab_read8(header, 24u);
    velocity = r_s8(binding.context + 4u);
    volume = (uint32)(velocity * (sint32)(volume * 0x3FFFu));
    program_volume = r_s8(binding.context + 10u);
    volume = (uint32)((sint32)volume / 16129);
    volume *= (uint32)program_volume;
    tone_volume = r_s8(binding.context + 13u);
    volume *= (uint32)tone_volume;
    initial_voice = r_s16(binding.context + 24u);
    offset = 2u * (uint16)((uint32)(sint32)initial_voice * 8u);
    volume /= 16129u;
    identity = (sint16)r_u16(binding.context + 20u);
    row = r_u32(table + 4u * (uint8)identity) + 176u * (((uint16)identity & 0xFF00u) >> 8);
    left = volume;
    right = volume;
    if (identity != 33)
    {
        low = r_u16(row + 88u);
        left *= low;
        high = r_u16(row + 90u);
        right *= high;
        left /= 127u;
        right /= 127u;
    }
    pan = r_u8(binding.context + 14u);
    if (pan < 64u)
        right = (right * pan) / 63u;
    else
        left = (left * (127u - pan)) / 63u;
    pan = r_u8(binding.context + 11u);
    if (pan < 64u)
        right = (right * pan) / 63u;
    else
        left = (left * (127u - pan)) / 63u;
    pan = r_u8(binding.context + 5u);
    if (pan < 64u)
        right = (right * pan) / 63u;
    else
        left = (left * (127u - pan)) / 63u;
    if (r_s16(binding.mono_mode) == 1)
    {
        if (left < right)
            left = right;
        else
            right = left;
    }
    if (r_s16(binding.context + 20u) != 33)
    {
        left = (left * left) / 0x3FFFu;
        right = (right * right) / 0x3FFFu;
    }
    w_u16(values + offset + 4u, pitch);
    w_u16(values + offset, (uint16)left);
    w_u16(values + offset + 2u, (uint16)right);
    voice = (uint32)(sint32)r_s16(binding.context + 24u);
    w_u8(flags_address + voice, r_u8(flags_address + voice) | 7u);
    voice = (uint32)(sint32)r_s16(binding.context + 24u);
    w_u16(binding.voices + 54u * voice + 4u, pitch);
    voice = (uint32)(sint32)r_s16(binding.context + 24u);
    if ((sint32)voice < 16)
    {
        low_mask = 1u << (voice & 31u);
        high_mask = 0u;
    }
    else
    {
        low_mask = 0u;
        high_mask = 1u << ((voice - 16u) & 31u);
    }
    if (r_u8(binding.context + 18u) & 4u)
    {
        low = r_u16(binding.voice_masks + 4u);
        high = r_u16(binding.voice_masks + 44u);
        w_u16(binding.voice_masks + 4u, (uint16)(low | low_mask));
        w_u16(binding.voice_masks + 44u, (uint16)(high | high_mask));
    }
    else
    {
        low = r_u16(binding.voice_masks + 4u);
        w_u16(binding.voice_masks + 4u, (uint16)(low & ~low_mask));
        high = r_u16(binding.voice_masks + 44u);
        w_u16(binding.voice_masks + 44u, (uint16)(high & ~high_mask));
    }
    low = r_u16(binding.voice_masks + 46u);
    key_high = r_u16(binding.voice_masks + 2u);
    w_u16(binding.voice_masks + 46u, (uint16)(low & ~low_mask));
    off_high = r_u16(binding.voice_masks + 48u) & ~high_mask;
    key_low = r_u16(binding.voice_masks);
    key_high |= high_mask;
    w_u16(binding.voice_masks + 2u, (uint16)key_high);
    w_u16(binding.voice_masks + 48u, (uint16)off_high);
    low = r_u16(binding.pending_keyoff);
    key_low |= low_mask;
    w_u16(binding.voice_masks, (uint16)key_low);
    w_u16(binding.pending_keyoff, (uint16)(low & ~key_low));
    result = r_u16(binding.pending_keyoff + 2u) & ~key_high;
    w_u16(binding.pending_keyoff + 2u, (uint16)result);
    return result;
}
#endif

static uint32 spu_vm_voice_row(const SpuVmGuestBinding *binding)
{
    return binding->voices + 54u * (uint32)(sint32)r_s16(binding->context + 24u);
}

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 _SsVmKeyOn(sint16 identity, sint16 bank, sint16 program, uint16 note, uint16 velocity, uint16 volume)
{
    uint8 tones[128], vags[128], tone_count;
    uint32 row, value, candidate, index, pitch, result = 0u;
    SpuSequenceTrack *record;
    sint32 limit;
    VM_VAB_REF source;
    SpuNoteContext *context = &spu_vm_state()->note;
    SpuVoiceState *voice_row;
    record = identity == 33 ? 0 : spu_sequence_track((sint16)((uint16)identity & 255), (sint16)(((uint16)identity & 0xFF00) >> 8));
    if (_SsVmVSetUp((uint16)bank, program) != 0)
        return 0xFFFFFFFFu;
    context->sequence = (uint16)((uint16)identity);
    context->note = (uint8)((uint8)note);
    context->note_fraction = (uint8)(0u);
    if (identity == 33)
        value = velocity;
    else
        value = (uint32)((sint32)velocity * (sint32)(sint16)record->channel_volume[record->channel] / 127);
    context->velocity = (uint8)((uint8)value);
    context->pan = (uint8)((uint8)volume);
    source = spu_vm_native_bank().programs + 16u * (uint32)(sint32)program;
    context->program_volume = (uint8)(vm_vab_read8(source, 1u));
    context->program_pan = (uint8)(vm_vab_read8(source, 4u));
    context->tone_count = (uint8)(vm_vab_read8(source, 0u));
    source = spu_vm_native_bank().header;
    value = (uint32)(sint32)(sint8)context->program_tone_index;
    if ((sint32)value >= (sint32)vm_vab_read16(source, 18u))
        return 0xFFFFFFFFu;
    if (velocity == 0u)
        return _SsVmKeyOff(identity, bank, program, note);
    tone_count = (uint8)_SsVmSelectToneAndVag(tones, vags);
    for (index = 0u; (uint8)index < tone_count; ++index)
    {
        context->sample = (uint16)(vags[(uint8)index]);
        value = tones[(uint8)index];
        row = (uint16)((sint32)(sint8)value + 16 * (sint32)(sint8)context->program_tone_index);
        context->tone = (uint8)((uint8)value);
        source = row * 32u + spu_vm_native_bank().tones;
        context->priority = (uint8)(vm_vab_read8(source, 0u));
        context->tone_volume = (uint8)(vm_vab_read8(source, 2u));
        context->tone_pan = (uint8)(vm_vab_read8(source, 3u));
        context->center_note = (uint8)(vm_vab_read8(source, 4u));
        context->fine_tune = (uint8)(vm_vab_read8(source, 5u));
        context->tone_mode = (uint8)(vm_vab_read8(source, 1u));
        candidate = (uint8)_SsVmAlloc();
        limit = (sint8)spu_vm_state()->events.voice_count;
        context->voice = (uint16)((uint16)candidate);
        if ((sint32)candidate >= limit)
        {
            result = 0xFFFFFFFFu;
            continue;
        }
        voice_row = spu_vm_voice(spu_vm_state()->note.voice);
        voice_row->status = 1;
        voice_row->age = (uint16)(0u);
        voice_row->sequence = (uint16)((uint16)identity);
        value = (uint32)(sint32)(sint8)context->bank;
        voice_row->bank = (uint16)((uint16)value);
        value = (uint32)(sint32)(sint8)context->program_tone_index;
        voice_row->program_tone_index = (uint16)((uint16)value);
        voice_row->program = (uint16)((uint16)program);
        if (identity != 33)
        {
            voice_row->velocity = (uint16)(velocity);
            value = record->channel;
            voice_row->channel = (uint16)((uint16)value);
        }
        voice_row->pan = (uint8)((uint8)volume);
        value = (uint32)(sint32)(sint8)context->tone;
        voice_row->tone = (uint16)((uint16)value);
        voice_row->note = (uint16)(note);
        value = (uint32)(sint32)(sint8)context->priority;
        voice_row->priority = (uint16)((uint16)value);
        value = context->sample;
        voice_row->sample = (uint16)((uint16)value);
        _SsVmDoAllocate();
        if ((sint16)context->sample == 255)
            vmNoiseOn((uint8)context->voice);
        else
        {
            pitch = note2pitch();
            _SsVmKeyOnNow((uint16)pitch);
        }
        result |= 1u << ((uint32)(sint32)(sint16)context->voice & 31u);
    }
    return result;
}
    #else
uint32 _SsVmKeyOn(sint16 identity, sint16 bank, sint16 program, uint16 note, uint16 velocity, uint16 volume)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint8 tones[128], vags[128], tone_count;
    uint32 context = binding.context, row, value, candidate, index, pitch, result = 0u;
    SpuSequenceTrack *record;
    sint32 limit;
    VM_VAB_REF source;
    record = identity == 33 ? 0 : spu_sequence_track((sint16)((uint16)identity & 255), (sint16)(((uint16)identity & 0xFF00) >> 8));
    if (_SsVmVSetUp((uint16)bank, program) != 0)
        return 0xFFFFFFFFu;
    w_u16(context + 20u, (uint16)identity);
    w_u8(context + 2u, (uint8)note);
    w_u8(context + 3u, 0u);
    if (identity == 33)
        value = velocity;
    else
        value = (uint32)((sint32)velocity * (sint32)(sint16)record->channel_volume[record->channel] / 127);
    w_u8(context + 4u, (uint8)value);
    w_u8(context + 5u, (uint8)volume);
    source = vm_vab_programs(&binding) + 16u * (uint32)(sint32)program;
    w_u8(context + 10u, vm_vab_read8(source, 1u));
    w_u8(context + 11u, vm_vab_read8(source, 4u));
    w_u8(context, vm_vab_read8(source, 0u));
    source = vm_vab_header(&binding);
    value = (uint32)(sint32)r_s8(context + 7u);
    if ((sint32)value >= (sint32)vm_vab_read16(source, 18u))
        return 0xFFFFFFFFu;
    if (velocity == 0u)
        return _SsVmKeyOff(identity, bank, program, note);
    tone_count = (uint8)_SsVmSelectToneAndVag(tones, vags);
    for (index = 0u; (uint8)index < tone_count; ++index)
    {
        w_u16(context + 22u, vags[(uint8)index]);
        value = tones[(uint8)index];
        row = (uint16)((sint32)(sint8)value + 16 * (sint32)r_s8(context + 7u));
        w_u8(context + 12u, (uint8)value);
        source = row * 32u + vm_vab_tones(&binding);
        w_u8(context + 15u, vm_vab_read8(source, 0u));
        w_u8(context + 13u, vm_vab_read8(source, 2u));
        w_u8(context + 14u, vm_vab_read8(source, 3u));
        w_u8(context + 16u, vm_vab_read8(source, 4u));
        w_u8(context + 17u, vm_vab_read8(source, 5u));
        w_u8(context + 18u, vm_vab_read8(source, 1u));
        candidate = (uint8)_SsVmAlloc();
        limit = r_s8(binding.voice_count);
        w_u16(context + 24u, (uint16)candidate);
        if ((sint32)candidate >= limit)
        {
            result = 0xFFFFFFFFu;
            continue;
        }
        w_u8(binding.voices + 54u * candidate + 29u, 1u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 2u, 0u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 16u, (uint16)identity);
        value = (uint32)(sint32)r_s8(context + 1u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 24u, (uint16)value);
        value = (uint32)(sint32)r_s8(context + 7u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 18u, (uint16)value);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 20u, (uint16)program);
        if (identity != 33)
        {
            row = spu_vm_voice_row(&binding);
            w_u16(row + 8u, velocity);
            row = spu_vm_voice_row(&binding);
            value = record->channel;
            w_u16(row + 12u, (uint16)value);
        }
        row = spu_vm_voice_row(&binding);
        w_u8(row + 10u, (uint8)volume);
        value = (uint32)(sint32)r_s8(context + 12u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 22u, (uint16)value);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 14u, note);
        value = (uint32)(sint32)r_s8(context + 15u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 26u, (uint16)value);
        row = spu_vm_voice_row(&binding);
        value = r_u16(context + 22u);
        w_u16(row, (uint16)value);
        _SsVmDoAllocate();
        if (r_s16(context + 22u) == 255)
            vmNoiseOn(r_u8(context + 24u));
        else
        {
            pitch = note2pitch();
            _SsVmKeyOnNow((uint16)pitch);
        }
        result |= 1u << ((uint32)(sint32)r_s16(context + 24u) & 31u);
    }
    return result;
}
    #endif
#else
uint32 _SsVmKeyOn(sint16 identity, sint16 bank, sint16 program, uint16 note, uint16 velocity, uint16 volume)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint8 tones[128], vags[128], tone_count;
    uint32 table, record, context = binding.context, row, value, candidate, index, pitch, result = 0u;
    sint32 limit;
    VM_VAB_REF source;
    spu_sequence_tables(&table, NULL);
    if (!table)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsVmKeyOn requires the libsnd sequence table binding\n");
    #endif
        abort();
    }
    record = r_u32(table + 4u * ((uint16)identity & 0xFFu)) + 176u * (((uint16)identity & 0xFF00u) >> 8);
    if (_SsVmVSetUp((uint16)bank, program) != 0)
        return 0xFFFFFFFFu;
    w_u16(context + 20u, (uint16)identity);
    w_u8(context + 2u, (uint8)note);
    w_u8(context + 3u, 0u);
    if (identity == 33)
        value = velocity;
    else
        value = (uint32)((sint32)velocity * (sint32)r_s16(record + 96u + 2u * r_u8(record + 23u)) / 127);
    w_u8(context + 4u, (uint8)value);
    w_u8(context + 5u, (uint8)volume);
    source = vm_vab_programs(&binding) + 16u * (uint32)(sint32)program;
    w_u8(context + 10u, vm_vab_read8(source, 1u));
    w_u8(context + 11u, vm_vab_read8(source, 4u));
    w_u8(context, vm_vab_read8(source, 0u));
    source = vm_vab_header(&binding);
    value = (uint32)(sint32)r_s8(context + 7u);
    if ((sint32)value >= (sint32)vm_vab_read16(source, 18u))
        return 0xFFFFFFFFu;
    if (velocity == 0u)
        return _SsVmKeyOff(identity, bank, program, note);
    tone_count = (uint8)_SsVmSelectToneAndVag(tones, vags);
    for (index = 0u; (uint8)index < tone_count; ++index)
    {
        w_u16(context + 22u, vags[(uint8)index]);
        value = tones[(uint8)index];
        row = (uint16)((sint32)(sint8)value + 16 * (sint32)r_s8(context + 7u));
        w_u8(context + 12u, (uint8)value);
        source = row * 32u + vm_vab_tones(&binding);
        w_u8(context + 15u, vm_vab_read8(source, 0u));
        w_u8(context + 13u, vm_vab_read8(source, 2u));
        w_u8(context + 14u, vm_vab_read8(source, 3u));
        w_u8(context + 16u, vm_vab_read8(source, 4u));
        w_u8(context + 17u, vm_vab_read8(source, 5u));
        w_u8(context + 18u, vm_vab_read8(source, 1u));
        candidate = (uint8)_SsVmAlloc();
        limit = r_s8(binding.voice_count);
        w_u16(context + 24u, (uint16)candidate);
        if ((sint32)candidate >= limit)
        {
            result = 0xFFFFFFFFu;
            continue;
        }
        w_u8(binding.voices + 54u * candidate + 29u, 1u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 2u, 0u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 16u, (uint16)identity);
        value = (uint32)(sint32)r_s8(context + 1u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 24u, (uint16)value);
        value = (uint32)(sint32)r_s8(context + 7u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 18u, (uint16)value);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 20u, (uint16)program);
        if (identity != 33)
        {
            row = spu_vm_voice_row(&binding);
            w_u16(row + 8u, velocity);
            row = spu_vm_voice_row(&binding);
            value = r_u8(record + 23u);
            w_u16(row + 12u, (uint16)value);
        }
        row = spu_vm_voice_row(&binding);
        w_u8(row + 10u, (uint8)volume);
        value = (uint32)(sint32)r_s8(context + 12u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 22u, (uint16)value);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 14u, note);
        value = (uint32)(sint32)r_s8(context + 15u);
        row = spu_vm_voice_row(&binding);
        w_u16(row + 26u, (uint16)value);
        row = spu_vm_voice_row(&binding);
        value = r_u16(context + 22u);
        w_u16(row, (uint16)value);
        _SsVmDoAllocate();
        if (r_s16(context + 22u) == 255)
            vmNoiseOn(r_u8(context + 24u));
        else
        {
            pitch = note2pitch();
            _SsVmKeyOnNow((uint16)pitch);
        }
        result |= 1u << ((uint32)(sint32)r_s16(context + 24u) & 31u);
    }
    return result;
}
#endif

uint32 SsVoKeyOff(uint32 voice_program, uint32 note_volume)
{
    sint16 bank = (sint16)(voice_program >> 8);
    sint16 program = (uint8)voice_program;
    uint16 note = (uint16)(note_volume >> 8);
    return _SsVmKeyOff(33, bank, program, note);
}

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 _SsVmKeyOff(sint16 identity, sint16 bank, sint16 program, uint16 note)
{
    uint32 index = 0u, matched = 0u;
    SpuVoiceState *row;
    if ((sint8)spu_vm_state()->events.voice_count <= 0)
        return 0u;
    do
    {
        if (!(spu_vm_state()->protection & (1u << ((uint8)index & 31u))))
        {
            row = spu_vm_voice((uint8)index);
            if ((sint16)row->note == (sint32)note && (sint16)row->program == program && (sint16)row->sequence == identity && (sint16)row->bank == bank)
            {
                if ((sint16)row->sample == 255)
                {
                    ++matched;
                    vmNoiseOff((uint8)index);
                }
                else
                {
                    spu_vm_state()->note.voice = (uint16)((uint8)index);
                    _SsVmKeyOffNow();
                    ++matched;
                }
            }
        }
        ++index;
    } while ((sint32)(uint8)index < (sint8)spu_vm_state()->events.voice_count);
    return matched;
}
#else
uint32 _SsVmKeyOff(sint16 identity, sint16 bank, sint16 program, uint16 note)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 index = 0u, matched = 0u, row;
    if (r_s8(binding.voice_count) <= 0)
        return 0u;
    do
    {
        if (!(r_u32(binding.protection) & (1u << ((uint8)index & 31u))))
        {
            row = binding.voices + 54u * (uint8)index;
            if (r_s16(row + 14u) == (sint32)note && r_s16(row + 20u) == program && r_s16(row + 16u) == identity && r_s16(row + 24u) == bank)
            {
                if (r_s16(row) == 255)
                {
                    ++matched;
                    vmNoiseOff((uint8)index);
                }
                else
                {
                    w_u16(binding.context + 24u, (uint8)index);
                    _SsVmKeyOffNow();
                    ++matched;
                }
            }
        }
        ++index;
    } while ((sint32)(uint8)index < r_s8(binding.voice_count));
    return matched;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 vmNoiseOff(uint8 voice)
{
    SpuVoiceState *record = spu_vm_voice(voice);
    record->status = (uint8)(0u);
    record->sample = (uint16)(0u);
    record->pitch = (uint16)(0u);
    return 54 * voice;
}
#else
uint32 vmNoiseOff(uint8 voice)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 offset = 54u * voice;
    w_u8(binding.voices + offset + 29u, 0u);
    w_u16(binding.voices + offset, 0u);
    w_u16(binding.voices + offset + 4u, 0u);
    return offset;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 _SsVmKeyOffNow(void)
{
    uint32 voice = spu_vm_state()->note.voice;
    uint32 low_mask, high_mask, pending_low, pending_high, key_low, key_high, result;
    SpuVoiceState *row;
    if (voice < 16u)
    {
        low_mask = 1u << (voice & 31u);
        high_mask = 0u;
    }
    else
    {
        low_mask = 0u;
        high_mask = 1u << ((voice - 16u) & 31u);
    }
    row = spu_vm_voice(voice);
    row->status = (uint8)(0u);
    pending_low = spu_vm_state()->events.key_off[0];
    pending_high = spu_vm_state()->events.key_off[1];
    row->pitch = (uint16)(0u);
    row->sample = (uint16)(0u);
    key_low = spu_vm_state()->events.key_on[0];
    pending_low |= low_mask;
    spu_vm_state()->events.key_off[0] = (uint16)((uint16)pending_low);
    spu_vm_state()->events.key_on[0] = (uint16)((uint16)(key_low & ~pending_low));
    key_high = spu_vm_state()->events.key_on[1];
    pending_high |= high_mask;
    spu_vm_state()->events.key_off[1] = (uint16)((uint16)pending_high);
    result = key_high & ~pending_high;
    spu_vm_state()->events.key_on[1] = (uint16)((uint16)result);
    return result;
}
#else
uint32 _SsVmKeyOffNow(void)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 voice = r_u16(binding.context + 24u);
    uint32 low_mask, high_mask, row, pending_low, pending_high, key_low, key_high, result;
    if (voice < 16u)
    {
        low_mask = 1u << (voice & 31u);
        high_mask = 0u;
    }
    else
    {
        low_mask = 0u;
        high_mask = 1u << ((voice - 16u) & 31u);
    }
    row = binding.voices + 54u * voice;
    w_u8(row + 29u, 0u);
    pending_low = r_u16(binding.pending_keyoff);
    pending_high = r_u16(binding.pending_keyoff + 2u);
    w_u16(row + 4u, 0u);
    w_u16(row, 0u);
    key_low = r_u16(binding.voice_masks);
    pending_low |= low_mask;
    w_u16(binding.pending_keyoff, (uint16)pending_low);
    w_u16(binding.voice_masks, (uint16)(key_low & ~pending_low));
    key_high = r_u16(binding.voice_masks + 2u);
    pending_high |= high_mask;
    w_u16(binding.pending_keyoff + 2u, (uint16)pending_high);
    result = key_high & ~pending_high;
    w_u16(binding.voice_masks + 2u, (uint16)result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 SsChannelMute(sint16 sequence, sint16 separation, uint16 mask)
{
    uint32 offset;
    SpuSequenceTrack *record;
    offset = 176u * (uint32)(sint32)separation;
    record = spu_sequence_track(sequence, separation);
    record->muted_channels = mask;
    return offset;
}
#else
uint32 SsChannelMute(sint16 sequence, sint16 separation, uint16 mask)
{
    uint32 table, offset, record;
    spu_sequence_tables(&table, NULL);
    if (!table)
    {
    #ifndef NDEBUG
        fprintf(stderr, "SsChannelMute requires the libsnd sequence table binding\n");
    #endif
        abort();
    }
    offset = 176u * (uint32)(sint32)separation;
    record = r_u32(table + 4u * (uint32)(sint32)sequence);
    w_u16(record + offset + 128u, mask);
    return offset;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 _SsNoteOn(sint16 sequence, sint16 separation, uint8 note, uint8 velocity)
{
    uint32 channel, volume, muted;
    SpuSequenceTrack *record;
    sint16 identity, bank;
    uint8 program;
    record = spu_sequence_track(sequence, separation);
    channel = record->channel;
    volume = record->channel_pan[channel];
    if (velocity != 0u)
    {
        muted = ((uint32)(sint32)(sint16)record->muted_channels >> (channel & 31u)) & 1u;
        if (muted != 0u)
            return muted;
    }
    identity = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    bank = (sint8)record->bank;
    program = record->channel_program[channel];
    if (velocity == 0u)
        return _SsVmKeyOff(identity, bank, program, note);
    return _SsVmKeyOn(identity, bank, program, note, velocity, (uint16)volume);
}
#else
uint32 _SsNoteOn(sint16 sequence, sint16 separation, uint8 note, uint8 velocity)
{
    uint32 table, record, channel, volume, muted;
    sint16 identity, bank;
    uint8 program;
    spu_sequence_tables(&table, NULL);
    if (!table)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsNoteOn requires the libsnd sequence table binding\n");
    #endif
        abort();
    }
    record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    channel = r_u8(record + 23u);
    volume = r_u8(record + channel + 39u);
    if (velocity != 0u)
    {
        muted = ((uint32)(sint32)r_s16(record + 128u) >> (channel & 31u)) & 1u;
        if (muted != 0u)
            return muted;
    }
    identity = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    bank = r_s8(record + 38u);
    program = r_u8(record + channel + 55u);
    if (velocity == 0u)
        return _SsVmKeyOff(identity, bank, program, note);
    return _SsVmKeyOn(identity, bank, program, note, velocity, (uint16)volume);
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 _SsSetProgramChange(sint16 sequence, sint16 separation, uint8 program)
{
    uint32 result, channel;
    SpuSequenceTrack *record;
    record = spu_sequence_track(sequence, separation);
    channel = record->channel;
    record->channel_program[channel] = (uint8)(program);
    result = _SsReadDeltaValue(sequence, separation);
    record->delta = (uint32)(result);
    return result;
}
#else
uint32 _SsSetProgramChange(sint16 sequence, sint16 separation, uint8 program)
{
    uint32 table, record, result, channel;
    spu_sequence_tables(&table, NULL);
    if (!table)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsSetProgramChange requires the libsnd sequence table binding\n");
    #endif
        abort();
    }
    record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    channel = r_u8(record + 23u);
    w_u8(record + channel + 55u, program);
    result = _SsReadDeltaValue(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 _SsContNrpn1(sint16 sequence, sint16 separation, uint8 value)
{
    uint32 kind, count, result;
    SpuSequenceTrack *record;
    record = spu_sequence_track(sequence, separation);
    kind = record->control_data[3];
    if (kind == 40u)
    {
        spu_sequence_dispatch_mark(sequence, separation, value);
        kind = record->control_data[3];
    }
    if (kind != 30u && kind != 20u && kind != 40u)
    {
        count = record->control_data[7];
        record->control_data[2] = (uint8)(value);
        record->control_data[4] = (uint8)(0u);
        record->control_data[7] = (uint8)((uint8)(count + 1u));
    }
    result = _SsReadDeltaValue(sequence, separation);
    record->delta = (uint32)(result);
    return result;
}
#else
uint32 _SsContNrpn1(sint16 sequence, sint16 separation, uint8 value)
{
    uint32 table, record, kind, marks, target, count, result;
    uint32 arguments[3];
    spu_sequence_tables(&table, NULL);
    if (!table)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsContNrpn1 requires the libsnd sequence table binding\n");
    #endif
        abort();
    }
    record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    kind = r_u8(record + 27u);
    if (kind == 40u)
    {
        marks = spu_sequence_mark_table();
        if (!marks)
        {
    #ifndef NDEBUG
            fprintf(stderr, "_SsContNrpn1 requires the libsnd mark table binding\n");
    #endif
            abort();
        }
        target = r_u32(marks + 64u * (uint32)(sint32)sequence + 4u * (uint32)(sint32)separation);
        if (target != 0u)
        {
            arguments[0] = (uint32)(sint32)sequence;
            arguments[1] = (uint32)(sint32)separation;
            arguments[2] = value;
            xport_libsnd_sequence_call(target, 3u, arguments);
        }
        kind = r_u8(record + 27u);
    }
    if (kind != 30u && kind != 20u && kind != 40u)
    {
        count = r_u8(record + 31u);
        w_u8(record + 26u, value);
        w_u8(record + 28u, 0u);
        w_u8(record + 31u, (uint8)(count + 1u));
    }
    result = _SsReadDeltaValue(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 _SsContNrpn2(sint16 sequence, sint16 separation, uint8 value)
{
    uint32 result, cursor, count;
    SpuSequenceTrack *record;
    record = spu_sequence_track(sequence, separation);
    if (value == 20u)
    {
        record->control_data[3] = (uint8)(value);
        record->control_data[4] = (uint8)(1u);
        result = _SsReadDeltaValue(sequence, separation);
        cursor = record->stream.cursor;
        record->delta = (uint32)(result);
        record->stream.loop_start = cursor;
        return result;
    }
    if (value == 30u)
    {
        count = record->control_data[5];
        record->control_data[3] = (uint8)(value);
        if (count == 0u)
            record->loop_active = (uint8)(0u);
        else if (count >= 127u)
        {
            _SsReadDeltaValue(sequence, separation);
            result = record->stream.loop_start;
            record->delta = (uint32)(0u);
            record->stream.cursor = result;
            return result;
        }
        else
        {
            record->control_data[5] = (uint8)((uint8)(count - 1u));
            result = _SsReadDeltaValue(sequence, separation);
            count = record->control_data[5];
            record->delta = (uint32)(result);
            if (count != 0u)
            {
                result = record->stream.loop_start;
                record->stream.cursor = result;
            }
            else
                record->loop_active = (uint8)(0u);
            return result;
        }
    }
    else
    {
        count = record->control_data[7];
        record->control_data[3] = (uint8)(value);
        record->control_data[7] = (uint8)((uint8)(count + 1u));
    }
    result = _SsReadDeltaValue(sequence, separation);
    record->delta = (uint32)(result);
    return result;
}
#else
uint32 _SsContNrpn2(sint16 sequence, sint16 separation, uint8 value)
{
    uint32 table, record, result, cursor, count;
    spu_sequence_tables(&table, NULL);
    if (!table)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsContNrpn2 requires the libsnd sequence table binding\n");
    #endif
        abort();
    }
    record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    if (value == 20u)
    {
        w_u8(record + 27u, value);
        w_u8(record + 28u, 1u);
        result = _SsReadDeltaValue(sequence, separation);
        cursor = r_u32(record);
        w_u32(record + 144u, result);
        w_u32(record + 8, cursor);
        return result;
    }
    if (value == 30u)
    {
        count = r_u8(record + 29u);
        w_u8(record + 27u, value);
        if (count == 0u)
            w_u8(record + 21u, 0u);
        else if (count >= 127u)
        {
            _SsReadDeltaValue(sequence, separation);
            result = r_u32(record + 8);
            w_u32(record + 144u, 0u);
            w_u32(record, result);
            return result;
        }
        else
        {
            w_u8(record + 29u, (uint8)(count - 1u));
            result = _SsReadDeltaValue(sequence, separation);
            count = r_u8(record + 29u);
            w_u32(record + 144u, result);
            if (count != 0u)
            {
                result = r_u32(record + 8);
                w_u32(record, result);
            }
            else
                w_u8(record + 21u, 0u);
            return result;
        }
    }
    else
    {
        count = r_u8(record + 31u);
        w_u8(record + 27u, value);
        w_u8(record + 31u, (uint8)(count + 1u));
    }
    result = _SsReadDeltaValue(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 _SsSetControlChange(sint16 sequence, sint16 separation, uint8 control)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 cursor = record->stream.cursor;
    uint8 value = spu_sequence_stream_byte(&record->stream, cursor);
    record->stream.cursor = cursor + 1;
    switch (control)
    {
        case 6:
        case 7:
        case 10:
        case 11:
        case 64:
        case 98:
        case 99:
        case 100:
        case 101:
        case 91:
        case 121:
            return spu_sequence_dispatch_controller((uint32)(sint32)sequence, (uint32)(sint32)separation, control, value);
        default:
            if (control == 0)
                record->bank = value;
            uint32 result = _SsReadDeltaValue(sequence, separation);
            record->delta = result;
            return result;
    }
}
#else
uint32 _SsSetControlChange(sint16 sequence, sint16 separation, uint8 control)
{
    uint32 table, handlers, record, cursor, value, result, offset;
    uint32 arguments[3];
    spu_sequence_tables(&table, &handlers);
    if (!table || !handlers)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsSetControlChange requires sequence and handler table bindings\n");
    #endif
        abort();
    }
    record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    cursor = r_u32(record);
    value = r_u8(cursor);
    w_u32(record, cursor + 1u);
    switch (control)
    {
        case 6:
            offset = 24u;
            break;
        case 7:
            offset = 28u;
            break;
        case 10:
            offset = 32u;
            break;
        case 11:
            offset = 36u;
            break;
        case 64:
            offset = 40u;
            break;
        case 98:
            offset = 44u;
            break;
        case 99:
            offset = 48u;
            break;
        case 100:
            offset = 52u;
            break;
        case 101:
            offset = 56u;
            break;
        case 91:
            offset = 60u;
            break;
        case 121:
            offset = 64u;
            break;
        default:
            if (control == 0u)
                w_u8(record + 38u, value);
            result = _SsReadDeltaValue(sequence, separation);
            w_u32(record + 144u, result);
            return result;
    }
    arguments[0] = (uint32)(sint32)sequence;
    arguments[1] = (uint32)(sint32)separation;
    arguments[2] = control == 121u ? 121u : value;
    return xport_libsnd_sequence_call(r_u32(handlers + offset), 3u, arguments);
}
#endif

uint32 _SsSndNextSep(sint16 sequence, sint16 separation)
{
#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    record->play_limit = 1u;
    record->plays_done = 0u;
    record->flags &= ~0x100u;
    record->flags &= ~8u;
    record->flags &= ~2u;
    record->flags &= ~4u;
    record->flags &= ~0x200u;
    record->playing = 1u;
    record->stream.cursor = record->stream.start;
    record->flags |= 1u;
    return record->flags;
#else
    uint32 table, slot, offset, record, current, result;
    spu_sequence_tables(&table, NULL);
    if (!table)
        sequence_fail("Missing guest sequence table binding");
    slot = table + 4u * (uint32)(sint32)sequence;
    offset = 176u * (uint32)(sint32)separation;
    record = r_u32(slot) + offset;
    w_u8(record + 32u, 1u);
    w_u8(record + 33u, 0u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~0x100u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~8u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~2u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~4u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~0x200u);
    result = r_u32(record + 4u);
    w_u8(record + 20u, 1u);
    w_u32(record, result);
    current = r_u32(slot) + offset;
    result = r_u32(current + 152u) | 1u;
    w_u32(current + 152u, result);
    return result;
#endif
}

uint32 _SsSeqGetEof(sint16 sequence, sint16 separation, uint32 event)
{
    sint32 limit, count;
    sint16 packed;
    uint32 result;
    SpuSequencePackedHandler key_off;
    (void)event;
#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    limit = (sint8)record->play_limit;
    record->plays_done = (uint8)(record->plays_done + 1u);
    count = (sint8)record->plays_done;
    if (!limit || count < limit)
    {
        record->elapsed_delta = 0u;
        record->control_data[4] = 0u;
        record->delta = 0u;
        result = (record->flags & 0x400u) ? record->stream.replay : record->stream.start;
        record->stream.cursor = result;
        if (limit)
            record->stream.loop_start = result;
        return result;
    }
    record->flags &= ~1u;
    record->flags &= ~8u;
    record->flags &= ~2u;
    record->flags |= 0x200u;
    record->flags |= 4u;
    record->playing = 0u;
    record->stream.loop_start = (record->flags & 0x400u) ? record->stream.replay : record->stream.start;
    packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    key_off = spu_sequence_callbacks()->sequence_key_off;
    if (!key_off)
        sequence_fail("Unbound sequence key-off callback");
    if (record->next_sequence != -1)
    {
        record->playing = 0u;
        _SsSndNextSep(record->next_sequence, record->next_track);
        key_off(packed);
    }
    key_off(packed);
    result = (uint32)(sint32)(sint16)record->tick_step;
    record->delta = result;
#else
    uint32 table, slot, offset, record, current;
    spu_sequence_tables(&table, NULL);
    if (!table)
        sequence_fail("Missing guest sequence table binding");
    slot = table + 4u * (uint32)(sint32)sequence;
    offset = 176u * (uint32)(sint32)separation;
    record = r_u32(slot) + offset;
    limit = r_s8(record + 32u);
    count = (sint8)(uint8)(r_u8(record + 33u) + 1u);
    w_u8(record + 33u, (uint8)count);
    if (!limit || count < limit)
    {
        w_u32(record + 136u, 0u);
        w_u8(record + 28u, 0u);
        w_u32(record + 144u, 0u);
        current = r_u32(slot) + offset;
        result = r_u32(record + ((r_u32(current + 152u) & 0x400u) ? 12u : 4u));
        w_u32(record, result);
        if (limit)
            w_u32(record + 8u, result);
        return result;
    }
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~1u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~8u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~2u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) | 0x200u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) | 4u);
    w_u8(record + 20u, 0u);
    current = r_u32(slot) + offset;
    result = r_u32(record + ((r_u32(current + 152u) & 0x400u) ? 12u : 4u));
    w_u32(record + 8u, result);
    packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    key_off = spu_sequence_callbacks()->sequence_key_off;
    if (!key_off)
        sequence_fail("Unbound sequence key-off callback");
    if (r_s8(record + 34u) != -1)
    {
        sint16 next_sequence = r_s8(record + 34u);
        sint16 next_separation = r_s8(record + 35u);
        w_u8(record + 20u, 0u);
        _SsSndNextSep(next_sequence, next_separation);
        key_off(packed);
    }
    key_off(packed);
    result = (uint32)(sint32)r_s16(record + 84u);
    w_u32(record + 144u, result);
#endif
    return result;
}

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 _SsReadDeltaValue(sint16 sequence, sint16 separation)
{
    uint32 cursor, delta, byte, result;
    SpuSequenceTrack *record;
    record = spu_sequence_track(sequence, separation);
    cursor = record->stream.cursor;
    delta = spu_sequence_stream_byte(&record->stream, cursor);
    record->stream.cursor = cursor + 1u;
    if (delta == 0u)
        return 0u;
    if ((delta & 0x80u) != 0u)
    {
        delta &= 0x7Fu;
        do
        {
            cursor = record->stream.cursor;
            delta <<= 7;
            byte = spu_sequence_stream_byte(&record->stream, cursor);
            record->stream.cursor = cursor + 1u;
            delta += byte & 0x7Fu;
        } while ((byte & 0x80u) != 0u);
    }
    result = delta * 10u;
    record->elapsed_delta = (uint32)(record->elapsed_delta + result);
    return result;
}
#else
uint32 _SsReadDeltaValue(sint16 sequence, sint16 separation)
{
    uint32 table, record, cursor, delta, byte, result;
    spu_sequence_tables(&table, NULL);
    if (!table)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsReadDeltaValue requires the libsnd sequence table binding\n");
    #endif
        abort();
    }
    record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    cursor = r_u32(record);
    delta = r_u8(cursor);
    w_u32(record, cursor + 1u);
    if (delta == 0u)
        return 0u;
    if ((delta & 0x80u) != 0u)
    {
        delta &= 0x7Fu;
        do
        {
            cursor = r_u32(record);
            delta <<= 7;
            byte = r_u8(cursor);
            w_u32(record, cursor + 1u);
            delta += byte & 0x7Fu;
        } while ((byte & 0x80u) != 0u);
    }
    result = delta * 10u;
    w_u32(record + 136u, r_u32(record + 136u) + result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 _SsGetSeqData(sint16 sequence, sint16 separation)
{
    uint32 cursor, event, status, note, velocity, marker;
    SpuSequenceTrack *record;
    int explicit_status;
    record = spu_sequence_track(sequence, separation);
    cursor = record->stream.cursor;
    event = spu_sequence_stream_byte(&record->stream, cursor);
    cursor += 1u;
    record->stream.cursor = cursor;
    if ((record->flags & 0x401u) == 0x401u)
    {
        marker = record->stream.loop_end;
        if (record->stream.loop_end_set && cursor == marker + 1u)
        {
            _SsSeqGetEof(sequence, separation, spu_sequence_stream_byte(&record->stream, marker + 1u));
            return 0xFFFFFFFFu;
        }
    }
    explicit_status = (event & 0x80u) != 0u;
    if (explicit_status)
    {
        record->channel = (uint8)((uint8)(event & 15u));
        status = event & 0xF0u;
    }
    else
        status = record->running_status;
    switch (status)
    {
        case 0x90:
            if (explicit_status)
            {
                cursor = record->stream.cursor;
                record->running_status = (uint8)(0x90u);
                note = spu_sequence_stream_byte(&record->stream, cursor);
                record->stream.cursor = cursor + 1u;
                velocity = spu_sequence_stream_byte(&record->stream, cursor + 1u);
                record->stream.cursor = cursor + 2u;
            }
            else
            {
                cursor = record->stream.cursor;
                note = event;
                velocity = spu_sequence_stream_byte(&record->stream, cursor);
                record->stream.cursor = cursor + 1u;
            }
            record->delta = (uint32)(_SsReadDeltaValue(sequence, separation));
            spu_sequence_dispatch_note((uint32)(sint32)sequence, (uint32)(sint32)separation, note, velocity);
            return 0u;
        case 0xB0:
        case 0xC0:
            if (explicit_status)
            {
                cursor = record->stream.cursor;
                record->running_status = (uint8)((uint8)status);
                event = spu_sequence_stream_byte(&record->stream, cursor);
                record->stream.cursor = cursor + 1u;
            }
            if (status == 0xC0u)
                spu_sequence_dispatch_program((uint32)(sint32)sequence, (uint32)(sint32)separation, event);
            else
                spu_sequence_dispatch_control((uint32)(sint32)sequence, (uint32)(sint32)separation, event);
            return 0u;
        case 0xE0:
            if (explicit_status)
            {
                cursor = record->stream.cursor;
                record->running_status = (uint8)(0xE0u);
                record->stream.cursor = cursor + 1u;
            }
            spu_sequence_dispatch_pitch((uint32)(sint32)sequence, (uint32)(sint32)separation);
            return 0u;
        case 0xF0:
            if (!explicit_status)
                return 0u;
            cursor = record->stream.cursor;
            record->running_status = (uint8)(0xFFu);
            event = spu_sequence_stream_byte(&record->stream, cursor);
            record->stream.cursor = cursor + 1u;
            break;
        case 0xFF:
            if (explicit_status)
                return 0u;
            break;
        default:
            return 0u;
    }
    if (event == 0x2Fu)
    {
        _SsSeqGetEof(sequence, separation, 0x2Fu);
        return 1u;
    }
    spu_sequence_dispatch_meta((uint32)(sint32)sequence, (uint32)(sint32)separation, event);
    return 0u;
}
#else
uint32 _SsGetSeqData(sint16 sequence, sint16 separation)
{
    uint32 table, handlers, row, stride, record, cursor, event, status, note, velocity, marker, target;
    uint32 arguments[4];
    int explicit_status;
    spu_sequence_tables(&table, &handlers);
    if (!table || !handlers)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsGetSeqData requires sequence and handler table bindings\n");
    #endif
        abort();
    }
    row = table + 4u * (uint32)(sint32)sequence;
    stride = 176u * (uint32)(sint32)separation;
    record = r_u32(row) + stride;
    cursor = r_u32(record);
    event = r_u8(cursor);
    cursor += 1u;
    w_u32(record, cursor);
    if ((r_u32(r_u32(row) + stride + 152u) & 0x401u) == 0x401u)
    {
        marker = r_u32(record + 16);
        if (cursor == marker + 1u)
        {
            _SsSeqGetEof(sequence, separation, r_u8(marker + 1u));
            return 0xFFFFFFFFu;
        }
    }
    explicit_status = (event & 0x80u) != 0u;
    arguments[0] = (uint32)(sint32)sequence;
    arguments[1] = (uint32)(sint32)separation;
    if (explicit_status)
    {
        w_u8(record + 23u, (uint8)(event & 15u));
        status = event & 0xF0u;
    }
    else
        status = r_u8(record + 22u);
    switch (status)
    {
        case 0x90:
            if (explicit_status)
            {
                cursor = r_u32(record);
                w_u8(record + 22u, 0x90u);
                note = r_u8(cursor);
                w_u32(record, cursor + 1u);
                velocity = r_u8(cursor + 1u);
                w_u32(record, cursor + 2u);
            }
            else
            {
                cursor = r_u32(record);
                note = event;
                velocity = r_u8(cursor);
                w_u32(record, cursor + 1u);
            }
            w_u32(record + 144u, _SsReadDeltaValue(sequence, separation));
            arguments[2] = note;
            arguments[3] = velocity;
            target = r_u32(handlers);
            xport_libsnd_sequence_call(target, 4u, arguments);
            return 0u;
        case 0xB0:
        case 0xC0:
            if (explicit_status)
            {
                cursor = r_u32(record);
                w_u8(record + 22u, (uint8)status);
                event = r_u8(cursor);
                w_u32(record, cursor + 1u);
            }
            arguments[2] = event;
            target = r_u32(handlers + (status == 0xC0u ? 4u : 16u));
            xport_libsnd_sequence_call(target, 3u, arguments);
            return 0u;
        case 0xE0:
            if (explicit_status)
            {
                cursor = r_u32(record);
                w_u8(record + 22u, 0xE0u);
                w_u32(record, cursor + 1u);
            }
            /* Preserve the original carried a2 even though pseudocode omits it */
            arguments[2] = explicit_status ? 0xE0u : row;
            target = r_u32(handlers + 8u);
            xport_libsnd_sequence_call(target, 3u, arguments);
            return 0u;
        case 0xF0:
            if (!explicit_status)
                return 0u;
            cursor = r_u32(record);
            w_u8(record + 22u, 0xFFu);
            event = r_u8(cursor);
            w_u32(record, cursor + 1u);
            break;
        case 0xFF:
            if (explicit_status)
                return 0u;
            break;
        default:
            return 0u;
    }
    if (event == 0x2Fu)
    {
        _SsSeqGetEof(sequence, separation, 0x2Fu);
        return 1u;
    }
    arguments[2] = event;
    target = r_u32(handlers + 12u);
    xport_libsnd_sequence_call(target, 3u, arguments);
    return 0u;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 _SsSeqPlay(sint16 sequence, sint16 separation)
{
    uint32 ticks, duration_word, result, accumulated;
    SpuSequenceTrack *record;
    sint32 duration, countdown, delta;
    record = spu_sequence_track(sequence, separation);
    duration = (sint16)record->tick_step;
    ticks = record->delta;
    duration_word = record->tick_step;
    delta = (sint32)(ticks - (uint32)duration);
    result = duration < (sint32)ticks;
    if (delta > 0)
    {
        countdown = (sint16)record->countdown;
        result = (uint32)record->countdown - 1u;
        if (countdown > 0)
        {
            record->countdown = (uint16)((uint16)result);
            return result;
        }
        if (countdown == 0)
        {
            result = record->delta;
            record->countdown = (uint16)((uint16)duration_word);
            result -= 1u;
            record->delta = (uint32)(result);
        }
        else
            record->delta = (uint32)((uint32)delta);
        return result;
    }
    accumulated = ticks;
    if (result)
        return result;
    do
    {
        do
        {
            _SsGetSeqData(sequence, separation);
            ticks = record->delta;
        } while (ticks == 0u);
        duration = (sint16)record->tick_step;
        accumulated += ticks;
        result = accumulated - (uint32)duration;
    } while ((sint32)accumulated < duration);
    record->delta = (uint32)(result);
    return result;
}
#else
uint32 _SsSeqPlay(sint16 sequence, sint16 separation)
{
    uint32 table, record, ticks, duration_word, result, accumulated;
    sint32 duration, countdown, delta;
    spu_sequence_tables(&table, NULL);
    if (!table)
    {
    #ifndef NDEBUG
        fprintf(stderr, "_SsSeqPlay requires the libsnd sequence table binding\n");
    #endif
        abort();
    }
    record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    duration = r_s16(record + 84u);
    ticks = r_u32(record + 144u);
    duration_word = r_u16(record + 84u);
    delta = (sint32)(ticks - (uint32)duration);
    result = duration < (sint32)ticks;
    if (delta > 0)
    {
        countdown = r_s16(record + 82u);
        result = (uint32)r_u16(record + 82u) - 1u;
        if (countdown > 0)
        {
            w_u16(record + 82u, (uint16)result);
            return result;
        }
        if (countdown == 0)
        {
            result = r_u32(record + 144u);
            w_u16(record + 82u, (uint16)duration_word);
            result -= 1u;
            w_u32(record + 144u, result);
        }
        else
            w_u32(record + 144u, (uint32)delta);
        return result;
    }
    accumulated = ticks;
    if (result)
        return result;
    do
    {
        do
        {
            _SsGetSeqData(sequence, separation);
            ticks = r_u32(record + 144u);
        } while (ticks == 0u);
        duration = r_s16(record + 84u);
        accumulated += ticks;
        result = accumulated - (uint32)duration;
    } while ((sint32)accumulated < duration);
    w_u32(record + 144u, result);
    return result;
}
#endif

static void sequence_vm_voice_domain(void)
{
    XASSERT(spu_vm_state()->events.voice_count <= 24u);
    if (spu_vm_state()->events.voice_count > 24u)
        sequence_fail("VM voice count outside native table");
}

static uint8 sequence_vm_bank_byte(const uint8 *data, uint32 size, uint32 offset)
{
    if (!data || offset >= size)
        sequence_fail("Sequence volume outside native VAB span");
    return data[offset];
}

static uint32 sequence_vm_signed_scale(uint32 value, uint32 factor, uint32 shift, uint32 truncate_negative)
{
    sint64 product = (sint64)(sint32)value * (sint64)(sint32)factor;
    uint32 sum = (uint32)(product >> 32) + value;
    if (truncate_negative)
        return (uint32)((sint32)sum >> shift) - (uint32)((sint32)value >> 31);
    return sum >> shift;
}

uint32 spu_sequence_vm_set_track_volume(sint16 sequence_track, sint16 left_input, sint16 right_input)
{
    SpuSequenceTrack *record;
    uint32 voice = 0u, channel, product, volume;
    const uint8 *header;
    uint32 program, tone, left, right, pan, mono;
    SpuVabNativeView view;
    sint32 bank;
    uint32 left_below_limit;
    sequence_vm_voice_domain();
    record = spu_sequence_track((uint8)sequence_track, (sint16)((uint16)sequence_track >> 8));
    record->volume_left = (uint16)((uint16)left_input);
    left_below_limit = record->volume_left < 127u;
    record->volume_right = (uint16)((uint16)right_input);
    if (!left_below_limit)
        record->volume_left = (uint16)(127u);
    if (record->volume_right >= 127u)
        record->volume_right = (uint16)(127u);
    if ((sint8)spu_vm_state()->events.voice_count <= 0)
        return (uint32)(sint32)sequence_track;
    do
    {
        SpuVoiceState *attributes = spu_vm_voice(voice);
        if ((spu_vm_state()->protection & (1u << (voice & 31u))) == 0u && (sint16)attributes->sequence == sequence_track)
        {
            bank = (sint16)attributes->bank;
            if (bank == (sint8)record->bank)
            {
                spu_vab_select_native((uint16)bank, (sint16)attributes->program_tone_index);
                channel = (uint32)(sint32)(sint16)attributes->channel;
                volume = (uint32)(sint32)(sint16)attributes->velocity;
                XASSERT(channel < 16u);
                if (channel >= 16u)
                    sequence_fail("Sequence volume channel outside track");
                product = volume * (uint32)(sint32)(sint16)record->channel_volume[channel];
                volume = sequence_vm_signed_scale(product, 0x81020409u, 6u, 1u);
                view = spu_vab_native_current();
                header = view.header;
                product = (volume << 14) - volume;
                product *= header[24];
                volume = sequence_vm_signed_scale(product, 0x82061029u, 13u, 1u);
                program = (uint32)(sint32)(sint16)attributes->program;
                volume *= sequence_vm_bank_byte(view.programs, view.program_bytes, 16u * program + 1u);
                program = (uint32)(sint32)(sint16)attributes->program_tone_index;
                tone = (program << 4) + (uint32)(sint32)(sint16)attributes->tone;
                tone <<= 5;
                volume *= sequence_vm_bank_byte(view.tones, view.tone_bytes, tone + 2u);
                volume /= 16129u;
                left = volume * record->volume_left;
                right = volume * record->volume_right;
                left /= 127u;
                right /= 127u;
                pan = sequence_vm_bank_byte(view.tones, view.tone_bytes, tone + 3u);
                if (pan < 64u)
                    right = (right * pan) / 63u;
                else
                    left = (left * (127u - pan)) / 63u;
                program = (uint32)(sint32)(sint16)attributes->program;
                pan = sequence_vm_bank_byte(view.programs, view.program_bytes, 16u * program + 4u);
                if (pan < 64u)
                    right = sequence_vm_signed_scale((uint16)right * pan, 0x82082083u, 5u, 0u);
                else
                    left = sequence_vm_signed_scale((uint16)left * (127u - pan), 0x82082083u, 5u, 1u);
                pan = attributes->pan;
                if (pan < 64u)
                    right = sequence_vm_signed_scale((uint16)right * pan, 0x82082083u, 5u, 0u);
                else
                    left = sequence_vm_signed_scale((uint16)left * (127u - pan), 0x82082083u, 5u, 1u);
                mono = (uint16)left;
                if ((sint16)spu_vm_state()->mono_mode == 1)
                {
                    if ((uint16)left < (uint16)right)
                        left = right;
                    else
                        right = left;
                    mono = (uint16)left;
                }
                product = mono * mono;
                left = sequence_vm_signed_scale(product, 0x80020009u, 13u, 1u);
                product = (uint32)(uint16)right * (uint16)right;
                right = sequence_vm_signed_scale(product, 0x80020009u, 13u, 1u);
                spu_vm_state()->registers[8u * voice] = (uint16)left;
                spu_vm_state()->registers[8u * voice + 1u] = (uint16)right;
                spu_vm_state()->dirty[voice] |= 3u;
            }
        }
        ++voice;
    } while ((sint16)voice < (sint8)spu_vm_state()->events.voice_count);
    return (uint32)(sint32)sequence_track;
}

uint32 spu_sequence_vm_sequence_key_off_protected(sint16 sequence)
{
    sequence_vm_voice_domain();
    uint32 voice = 0;
    if (!spu_vm_state()->events.voice_count)
        return 0;
    do
    {
        if (!(spu_vm_state()->protection & (1u << voice)) && (sint16)spu_vm_voice(voice)->sequence == sequence)
        {
            spu_vm_state()->note.voice = (uint16)voice;
            spu_sequence_vm_key_off_now();
        }
        voice = (uint8)(voice + 1u);
    } while (voice < spu_vm_state()->events.voice_count);
    return 0;
}

sint32 spu_sequence_pump_tracks(const SpuSequencePumpOps *ops)
{
    sint32 result = (sint32)sequence_manager.locked;
    if (result == 1)
        return result;
    if (!ops || !ops->flush || !ops->play || !ops->crescendo || !ops->decrescendo || !ops->tempo || !ops->pause || !ops->resume || !ops->stop)
        sequence_fail("Missing native sequence pump operation");
    sequence_manager.locked = 1;
    ops->flush();
    result = sequence_manager.sequence_count;
    if (result > 0)
    {
        sint32 sequence = 0;
        do
        {
            if (sequence_manager.opened & (1u << ((uint32)sequence & 31u)))
            {
                sint32 track = 0;
                if (sequence_manager.track_count > 0)
                {
                    do
                    {
                        sint16 seq = (sint16)sequence;
                        sint16 index = (sint16)track;
                        if (spu_sequence_track(seq, index)->flags & 1u)
                        {
                            ops->play(seq, index);
                            if (spu_sequence_track(seq, index)->flags & 0x10u)
                                ops->crescendo(seq, index);
                            if (spu_sequence_track(seq, index)->flags & 0x20u)
                                ops->decrescendo(seq, index);
                            if (spu_sequence_track(seq, index)->flags & 0x40u)
                                ops->tempo(seq, index);
                            if (spu_sequence_track(seq, index)->flags & 0x80u)
                                ops->tempo(seq, index);
                        }
                        if (spu_sequence_track(seq, index)->flags & 2u)
                            ops->pause(seq, index);
                        if (spu_sequence_track(seq, index)->flags & 8u)
                            ops->resume(seq, index);
                        if (spu_sequence_track(seq, index)->flags & 4u)
                        {
                            ops->stop(seq, index);
                            spu_sequence_track(seq, index)->flags = 0u;
                        }
                        ++track;
                    } while (track < sequence_manager.track_count);
                }
            }
            ++sequence;
            result = sequence < sequence_manager.sequence_count;
        } while (result);
    }
    sequence_manager.locked = 0u;
    return result;
}

void spu_sequence_track_resume(sint16 sequence, sint16 separation)
{
    SpuSequenceTrack *track = spu_sequence_track(sequence, separation);
    track->playing = 1;
    track = spu_sequence_track(sequence, separation);
    track->flags &= ~8u;
}

static void sequence_track_clear_tempo_flags(sint16 sequence, sint16 separation)
{
    SpuSequenceTrack *track = spu_sequence_track(sequence, separation);
    track->flags &= ~0x40u;
    track = spu_sequence_track(sequence, separation);
    track->flags &= ~0x80u;
}

void spu_sequence_track_tempo_step(sint16 sequence, sint16 separation)
{
    SpuSequenceTrack *track = spu_sequence_track(sequence, separation);
    uint32 remaining = track->tempo_remaining - 1u;
    sint32 interval;
    uint32 current, target, numerator, denominator, quotient;
    track->tempo_remaining = remaining;
    if ((sint32)remaining < 0)
    {
        sequence_track_clear_tempo_flags(sequence, separation);
        return;
    }
    interval = (sint16)track->tempo_interval;
    if (interval > 0)
    {
        if (remaining % (uint32)interval)
            return;
        current = track->tempo;
        target = track->tempo_target;
        if (target < current)
            track->tempo = current - 1u;
        else if (current < target)
            track->tempo = current + 1u;
    }
    else
    {
        current = track->tempo;
        target = track->tempo_target;
        if (target < current)
        {
            current += (uint32)interval;
            track->tempo = current;
            if (current < target)
                track->tempo = target;
        }
        else if (current < target)
        {
            target = track->tempo_target;
            current -= (uint32)interval;
            track->tempo = current;
            if (target < current)
                track->tempo = target;
        }
    }
    numerator = (uint32)(sint32)(sint16)track->resolution * track->tempo * 10u;
    denominator = sequence_manager.tick_rate * 60u;
    if (!denominator)
        sequence_fail("Original sequencer tempo division by zero");
    quotient = numerator / denominator;
    track->tick_step = (uint16)quotient;
    if ((sint16)quotient <= 0)
        track->tick_step = 1u;
    if (!track->tempo_remaining || track->tempo == track->tempo_target)
        sequence_track_clear_tempo_flags(sequence, separation);
}

static uint32 sequence_guest_table(void)
{
    uint32 table;
    spu_sequence_tables(&table, NULL);
    if (!table)
        sequence_fail("Missing guest sequence table binding");
    return table;
}

static sint32 sequence_guest_open_data(const SpuSequenceGuestOpenBinding *binding, sint16 sequence, sint16 bank, uint32 data)
{
    uint32 record = r_u32(sequence_guest_table() + 4u * (uint32)(sint32)sequence);
    uint32 index, cursor, first, second, tempo, quotient, remainder;
    uint32 delta, current, saved, restart, product, rate, threshold;
    w_u8(record + 38u, (uint8)bank);
    w_u16(record + 80u, 0u);
    w_u8(record + 24u, 0u);
    w_u8(record + 25u, 0u);
    w_u8(record + 30u, 0u);
    w_u8(record + 26u, 0u);
    w_u8(record + 27u, 0u);
    w_u8(record + 31u, 0u);
    w_u8(record + 23u, 0u);
    w_u32(record + 132u, 0u);
    w_u32(record + 136u, 0u);
    w_u32(record + 140u, 0u);
    w_u16(record + 86u, 0u);
    w_u8(record + 33u, 0u);
    w_u8(record + 32u, 1u);
    w_u8(record + 20u, 0u);
    w_u32(record + 144u, 0u);
    w_u8(record + 28u, 0u);
    w_u8(record + 29u, 0u);
    w_u8(record + 21u, 0u);
    w_u8(record + 22u, 0u);
    w_u16(record + 128u, 0u);
    w_u8(record + 36u, 0u);
    w_u8(record + 37u, 0u);
    for (index = 0u; index < 16u; ++index)
    {
        w_u8(record + 55u + index, index);
        w_u8(record + 39u + index, 64u);
        w_u16(record + 96u + 2u * index, 127u);
    }
    w_u16(record + 82u, 1u);
    w_u32(record, data);
    first = r_u8(data);
    if (first != 'S' && first != 'p')
    {
        binding->error(2u);
        return 0;
    }
    w_u32(record, data + 7u);
    first = r_u8(data + 7u);
    w_u32(record, data + 8u);
    if (first != 1u)
    {
        binding->error(1u);
        return -1;
    }
    first = r_u8(data + 8u);
    w_u32(record, data + 9u);
    second = r_u8(data + 9u);
    w_u32(record, data + 10u);
    cursor = r_u32(record);
    w_u16(record + 80u, second | (first << 8));
    first = r_u8(cursor);
    w_u32(record, cursor + 1u);
    second = r_u8(cursor + 1u);
    w_u32(record, cursor + 2u);
    tempo = r_u8(cursor + 2u) | (first << 16) | (second << 8);
    if (!tempo)
        xport_mips_break(7u);
    quotient = 60000000u / tempo;
    remainder = 60000000u % tempo;
    w_u32(record, cursor + 3u);
    w_u32(record + 140u, tempo);
    w_u32(record + 140u, quotient + (remainder > (tempo >> 1)));
    cursor = r_u32(record);
    w_u32(record + 148u, r_u32(record + 140u));
    first = r_u8(cursor);
    w_u32(record, cursor + 1u);
    w_u8(record + 36u, first);
    second = r_u8(cursor + 1u);
    w_u32(record, cursor + 2u);
    w_u8(record + 37u, second);
    delta = binding->read_delta(sequence, 0);
    first = (uint32)(sint32)r_s16(record + 80u);
    second = r_u32(record + 140u);
    saved = r_u32(record);
    product = first * second;
    current = r_u32(record);
    restart = r_u32(record);
    w_u32(record + 8u, current);
    rate = r_u32(binding->rate);
    w_u32(record + 132u, delta);
    w_u32(record + 144u, delta);
    w_u32(record + 16u, 0u);
    w_u32(record + 12u, saved);
    w_u32(record + 4u, restart);
    threshold = rate * 60u;
    if (product * 10u < threshold)
    {
        if (!product)
            xport_mips_break(7u);
        quotient = rate * 600u / product;
        w_u16(record + 82u, quotient);
        w_u16(record + 84u, quotient);
    }
    else
    {
        product = (uint32)(sint32)r_s16(record + 80u) * r_u32(record + 140u) * 10u;
        if (!threshold)
            xport_mips_break(7u);
        quotient = product / threshold;
        product = (uint32)(sint32)r_s16(record + 80u) * r_u32(record + 140u) * 10u;
        remainder = product % threshold;
        w_u16(record + 82u, 0xFFFFu);
        w_u16(record + 84u, quotient);
        if (rate * 30u < remainder)
            w_u16(record + 84u, quotient + 1u);
    }
    w_u16(record + 86u, r_u16(record + 84u));
    return 0;
}

uint32 spu_sequence_guest_open(const SpuSequenceGuestOpenBinding *binding, uint32 data, sint16 bank)
{
    uint32 mask, sequence;
    sint32 result;
    if (!binding || !binding->read_delta || !binding->publish_callbacks || !binding->error)
        sequence_fail("Missing guest sequence open binding");
    mask = r_u32(binding->opened_mask);
    if (mask != 0xFFFFFFFFu)
    {
        /* the original search rejects bit31 even when that is the only free slot */
        for (sequence = 0u; sequence < 31u; ++sequence)
        {
            if (!(mask & (1u << sequence)))
            {
                w_u32(binding->opened_mask, r_u32(binding->opened_mask) | (1u << sequence));
                result = sequence_guest_open_data(binding, (sint16)sequence, bank, data);
                binding->publish_callbacks();
                return (sint16)result == -1 ? 0xFFFFFFFFu : sequence;
            }
        }
    }
    binding->error(0u);
    return 0xFFFFFFFFu;
}

uint32 spu_voice_key_on_guest(uint32 bank_program, uint32 note_fine, uint16 left, uint16 right)
{
    uint16 volume, pan;
    if (left == right)
    {
        volume = left;
        pan = 64;
    }
    else if (left > right)
    {
        volume = left;
        pan = ((uint32)right << 6) / left;
    }
    else
    {
        volume = right;
        pan = 127u - (((uint32)left << 6) / right);
    }
    return _SsVmKeyOn(33, (sint16)(bank_program >> 8), (sint16)(bank_program & 255u), (uint16)(note_fine >> 8), volume, pan);
}

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
sint32 spu_voice_set_adsr_guest(uint16 voice, sint16 bank, sint16 program, sint16 note, uint16 adsr1, uint16 adsr2)
{
    return spu_sequence_vm_voice_set_adsr(voice, bank, program, note, adsr1, adsr2);
}
#else
sint32 spu_voice_set_adsr_guest(uint16 voice, sint16 bank, sint16 program, sint16 note, uint16 adsr1, uint16 adsr2)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 row, values, flags;
    if (voice >= 24u)
        return -1;
    row = binding.voices + 54u * voice;
    if (r_s16(row + 24u) != bank || r_s16(row + 20u) != program || r_s16(row + 14u) != note)
        return -1;
    spu_voice_cache_binding(&values, &flags);
    w_u16(values + 16u * voice + 8u, adsr1);
    w_u16(values + 16u * voice + 10u, adsr2);
    w_u8(flags + voice, r_u8(flags + voice) | 0x30u);
    return 0;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
sint32 spu_voice_key_off_guest(uint16 voice, uint32 busy)
{
    (void)busy;
    if (sequence_manager.locked == 1u)
        return -1;
    sequence_manager.locked = 1u;
    sint32 result = -1;
    if (voice < 24u)
    {
        spu_vm_state()->note.voice = voice;
        _SsVmKeyOffNow();
        result = 0;
    }
    sequence_manager.locked = 0u;
    return result;
}
#else
sint32 spu_voice_key_off_guest(uint16 voice, uint32 busy)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    sint32 result = -1;
    if (r_u32(busy) == 1u)
        return -1;
    w_u32(busy, 1u);
    if (voice < 24u)
    {
        w_u16(binding.context + 24u, voice);
        _SsVmKeyOffNow();
        result = 0;
    }
    w_u32(busy, 0u);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_set_crescendo(sint16 sequence, sint16 separation, sint16 amount, uint32 duration)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 flags = record->flags, result;
    if (!(flags & 0x104u) && amount)
    {
        record->volume_step = (uint16)((uint16)amount);
        record->volume_duration = (uint32)(duration);
        record->volume_elapsed = (uint32)(0u);
        record->volume_prev = (uint16)(0u);
    }
    record = spu_sequence_track(sequence, separation);
    record->flags = (uint32)(record->flags | 0x10u);
    record = spu_sequence_track(sequence, separation);
    result = record->flags & ~0x20u;
    record->flags = (uint32)(result);
    return result;
}
#else
uint32 spu_sequence_guest_set_crescendo(sint16 sequence, sint16 separation, sint16 amount, uint32 duration)
{
    uint32 table = sequence_guest_table();
    uint32 slot = table + 4u * (uint32)(sint32)sequence;
    uint32 offset = 176u * (uint32)(sint32)separation;
    uint32 record = r_u32(slot) + offset;
    uint32 flags = r_u32(record + 152u), result;
    if (!(flags & 0x104u) && amount)
    {
        w_u16(record + 72u, (uint16)amount);
        w_u32(record + 156u, duration);
        w_u32(record + 160u, 0u);
        w_u16(record + 74u, 0u);
    }
    record = r_u32(slot) + offset;
    w_u32(record + 152u, r_u32(record + 152u) | 0x10u);
    record = r_u32(slot) + offset;
    result = r_u32(record + 152u) & ~0x20u;
    w_u32(record + 152u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_crescendo(sint16 sequence, sint16 separation, SpuSequenceVolumeSet set_volume)
{
    #if !defined(XPORT_NATIVE_VM) || !XPORT_NATIVE_VM
    SpuVmGuestBinding binding = spu_vm_binding();
    #endif
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 elapsed = record->volume_elapsed + 1u;
    sint32 duration = record->volume_duration;
    sint16 packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    sint32 numerator, quotient, change, left, right;
    SpuSequenceTrack *current;
    record->volume_elapsed = (uint32)(elapsed);
    if (duration < (sint32)elapsed)
    {
        current = spu_sequence_track(sequence, separation);
        current->flags = (uint32)(current->flags & ~0x10u);
    }
    else
    {
        numerator = (uint32)(sint32)(sint16)record->volume_step * elapsed;
        if (!duration)
            xport_mips_break(7u);
        if (duration == -1 && numerator == (sint32)0x80000000u)
            xport_mips_break(6u);
        quotient = numerator / duration;
        change = (uint32)quotient - (uint32)(sint32)(sint16)record->volume_prev;
        if (change)
        {
            record->volume_prev = (uint16)((uint16)quotient);
            current = spu_sequence_track((uint8)packed, (sint16)((uint16)packed >> 8));

    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
            spu_vm_state()->note.sequence = (uint16)packed;
    #else
            w_u16(binding.context + 20u, (uint16)packed);
    #endif
            left = (uint32)current->volume_left + (uint32)change;
            right = (uint32)current->volume_right + (uint32)change;
            if (left >= 128)
                left = 127;
            if (left < 0)
                left = 0;
            if (right >= 128)
                right = 127;
            if (right < 0)
                right = 0;
            set_volume(packed, (sint16)left, (sint16)right, 1);
            if ((left == 127 && right == 127) || (!left && !right))
            {
                current = spu_sequence_track(sequence, separation);
                current->flags = (uint32)(current->flags & ~0x10u);
            }
        }
    }
    current = spu_sequence_track((uint8)packed, (sint16)((uint16)packed >> 8));

    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
    spu_vm_state()->note.sequence = (uint16)packed;
    #else
    w_u16(binding.context + 20u, (uint16)packed);
    #endif
    record->saved_left = (uint16)(current->volume_left);
    record->saved_right = (uint16)(current->volume_right);

    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
    return (uint32)(sint32)(sint16)spu_vm_state()->note.sequence;
    #else
    return (uint32)(sint32)r_s16(binding.context + 20u);
    #endif
}
#else
uint32 spu_sequence_guest_crescendo(sint16 sequence, sint16 separation, SpuSequenceVolumeSet set_volume)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 table = sequence_guest_table();
    uint32 slot = table + 4u * (uint32)(sint32)sequence;
    uint32 offset = 176u * (uint32)(sint32)separation;
    uint32 record = r_u32(slot) + offset;
    uint32 elapsed = r_u32(record + 160u) + 1u;
    sint32 duration = r_u32(record + 156u);
    sint16 packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    sint32 numerator, quotient, change, left, right;
    uint32 current;
    w_u32(record + 160u, elapsed);
    if (duration < (sint32)elapsed)
    {
        current = r_u32(slot) + offset;
        w_u32(current + 152u, r_u32(current + 152u) & ~0x10u);
    }
    else
    {
        numerator = (uint32)(sint32)r_s16(record + 72u) * elapsed;
        if (!duration)
            xport_mips_break(7u);
        if (duration == -1 && numerator == (sint32)0x80000000u)
            xport_mips_break(6u);
        quotient = numerator / duration;
        change = (uint32)quotient - (uint32)(sint32)r_s16(record + 74u);
        if (change)
        {
            w_u16(record + 74u, (uint16)quotient);
            current = r_u32(table + 4u * (uint8)packed);
            w_u16(binding.context + 20u, (uint16)packed);
            current += 176u * (((uint16)packed & 0xFF00u) >> 8);
            left = (uint32)r_u16(current + 88u) + (uint32)change;
            right = (uint32)r_u16(current + 90u) + (uint32)change;
            if (left >= 128)
                left = 127;
            if (left < 0)
                left = 0;
            if (right >= 128)
                right = 127;
            if (right < 0)
                right = 0;
            set_volume(packed, (sint16)left, (sint16)right, 1);
            if ((left == 127 && right == 127) || (!left && !right))
            {
                current = r_u32(slot) + offset;
                w_u32(current + 152u, r_u32(current + 152u) & ~0x10u);
            }
        }
    }
    current = r_u32(table + 4u * (uint8)packed);
    w_u16(binding.context + 20u, (uint16)packed);
    current += 176u * (((uint16)packed & 0xFF00u) >> 8);
    w_u16(record + 92u, r_u16(current + 88u));
    w_u16(record + 94u, r_u16(current + 90u));
    return (uint32)(sint32)r_s16(binding.context + 20u);
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_playback_latch(sint16 sequence, sint16 separation)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    return record->playing;
}
#else
uint32 spu_sequence_guest_playback_latch(sint16 sequence, sint16 separation)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    return r_u8(record + 20u);
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_request_pause(sint16 sequence, sint16 separation)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 result;
    #if !defined(XPORT_NATIVE_VM) || !XPORT_NATIVE_VM
    SpuVmGuestBinding binding = spu_vm_binding();
    #endif
    sint16 handle = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));

    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
    spu_vm_state()->note.sequence = (uint16)handle;
    #else
    w_u16(binding.context + 20u, (uint16)handle);
    #endif
    record->saved_left = (uint16)(record->volume_left);
    record->saved_right = (uint16)(record->volume_right);

    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
    (void)(sint16)spu_vm_state()->note.sequence;
    #else
    (void)r_s16(binding.context + 20u);
    #endif
    record = spu_sequence_track(sequence, separation);
    record->flags = (uint32)(record->flags & ~1u);
    record = spu_sequence_track(sequence, separation);
    record->flags = (uint32)(record->flags & ~8u);
    record = spu_sequence_track(sequence, separation);
    result = record->flags | 2u;
    record->flags = (uint32)(result);
    return result;
}
#else
uint32 spu_sequence_guest_request_pause(sint16 sequence, sint16 separation)
{
    uint32 table = sequence_guest_table();
    uint32 slot = table + 4u * (uint32)(sint32)sequence;
    uint32 offset = 176u * (uint32)(sint32)separation;
    uint32 record = r_u32(slot) + offset;
    uint32 result;
    SpuVmGuestBinding binding = spu_vm_binding();
    sint16 handle = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    w_u16(binding.context + 20u, (uint16)handle);
    w_u16(record + 92u, r_u16(record + 88u));
    w_u16(record + 94u, r_u16(record + 90u));
    (void)r_s16(binding.context + 20u);
    record = r_u32(slot) + offset;
    w_u32(record + 152u, r_u32(record + 152u) & ~1u);
    record = r_u32(slot) + offset;
    w_u32(record + 152u, r_u32(record + 152u) & ~8u);
    record = r_u32(slot) + offset;
    result = r_u32(record + 152u) | 2u;
    w_u32(record + 152u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_replay_mode(sint16 sequence, sint16 separation)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 flags = record->flags, result;
    if (flags & 0x204u)
        return flags & 0x100u;
    if (flags & 0x100u)
        return 0xFFFFFFFDu;
    record->flags = (uint32)(flags & ~2u);
    record = spu_sequence_track(sequence, separation);
    record->flags = (uint32)(record->flags | 8u);
    record = spu_sequence_track(sequence, separation);
    result = record->flags | 1u;
    record->flags = (uint32)(result);
    return result;
}
#else
uint32 spu_sequence_guest_replay_mode(sint16 sequence, sint16 separation)
{
    uint32 table = sequence_guest_table();
    uint32 slot = table + 4u * (uint32)(sint32)sequence;
    uint32 offset = 176u * (uint32)(sint32)separation;
    uint32 record = r_u32(slot) + offset;
    uint32 flags = r_u32(record + 152u), result;
    if (flags & 0x204u)
        return flags & 0x100u;
    if (flags & 0x100u)
        return 0xFFFFFFFDu;
    w_u32(record + 152u, flags & ~2u);
    record = r_u32(slot) + offset;
    w_u32(record + 152u, r_u32(record + 152u) | 8u);
    record = r_u32(slot) + offset;
    result = r_u32(record + 152u) | 1u;
    w_u32(record + 152u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_pause(sint16 sequence, sint16 separation, SpuSequencePackedHandler key_off)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 result;
    key_off((sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8)));
    record->playing = (uint8)(0u);
    record = spu_sequence_track(sequence, separation);
    result = record->flags & ~2u;
    record->flags = (uint32)(result);
    return result;
}
#else
uint32 spu_sequence_guest_pause(sint16 sequence, sint16 separation, SpuSequencePackedHandler key_off)
{
    uint32 table = sequence_guest_table();
    uint32 slot = table + 4u * (uint32)(sint32)sequence;
    uint32 offset = 176u * (uint32)(sint32)separation;
    uint32 record = r_u32(slot) + offset, result;
    key_off((sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8)));
    w_u8(record + 20u, 0u);
    record = r_u32(slot) + offset;
    result = r_u32(record + 152u) & ~2u;
    w_u32(record + 152u, result);
    return result;
}
#endif

uint32 spu_sequence_guest_close(const SpuSequenceGuestTableBinding *binding, sint16 sequence, SpuSequenceVolumeSet set_volume, SpuSequencePackedHandler key_off)
{
    uint32 slot = binding->table + 4u * (uint32)(sint32)sequence;
    uint32 offset = 0u, track = 0u, record, result;
    sint16 count;
    set_volume(sequence, 0, 0, 1);
    key_off(sequence);
    result = r_u32(binding->opened_mask);
    count = r_s16(binding->separations);
    result &= ~(1u << ((uint32)(sint32)sequence & 31u));
    w_u32(binding->opened_mask, result);
    if (count > 0)
    {
        do
        {
            w_u32(r_u32(slot) + offset + 152u, 0u);
            w_u8(r_u32(slot) + offset + 34u, 255u);
            w_u8(r_u32(slot) + offset + 35u, 0u);
            w_u16(r_u32(slot) + offset + 72u, 0u);
            w_u16(r_u32(slot) + offset + 74u, 0u);
            w_u32(r_u32(slot) + offset + 156u, 0u);
            w_u32(r_u32(slot) + offset + 160u, 0u);
            w_u16(r_u32(slot) + offset + 76u, 0u);
            w_u32(r_u32(slot) + offset + 172u, 0u);
            w_u32(r_u32(slot) + offset + 168u, 0u);
            w_u32(r_u32(slot) + offset + 164u, 0u);
            w_u16(r_u32(slot) + offset + 78u, 0u);
            ++track;
            w_u16(r_u32(slot) + offset + 88u, 127u);
            record = r_u32(slot) + offset;
            count = r_s16(binding->separations);
            offset += 176u;
            result = (sint32)track < count;
            w_u16(record + 90u, 127u);
        } while (result);
    }
    return result;
}

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_meta(sint16 sequence, sint16 separation, uint32 rate_address, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 cursor = record->stream.cursor, first, second, tempo, rate, product, threshold, quotient, remainder, result;
    first = spu_sequence_stream_byte(&record->stream, cursor);
    record->stream.cursor = cursor + 1u;
    second = spu_sequence_stream_byte(&record->stream, cursor + 1u);
    record->stream.cursor = cursor + 2u;
    tempo = spu_sequence_stream_byte(&record->stream, cursor + 2u) | (first << 16) | (second << 8);
    if (!tempo)
        xport_mips_break(7u);
    tempo = 60000000u / tempo;
    product = (uint32)(sint32)(sint16)record->resolution * tempo;
    (void)rate_address;
    rate = sequence_manager.tick_rate;
    record->stream.cursor = cursor + 3u;
    record->tempo = tempo;
    threshold = rate * 60u;
    if (product * 10u < threshold)
    {
        if (!product)
            xport_mips_break(7u);
        quotient = rate * 600u / product;
        record->countdown = (uint16)quotient;
        record->tick_step = (uint16)quotient;
    }
    else
    {
        product = (uint32)(sint32)(sint16)record->resolution * record->tempo * 10u;
        if (!threshold)
            xport_mips_break(7u);
        quotient = product / threshold;
        product = (uint32)(sint32)(sint16)record->resolution * record->tempo * 10u;
        remainder = product % threshold;
        record->countdown = 0xFFFFu;
        record->tick_step = (uint16)quotient;
        if (rate * 30u < remainder)
            record->tick_step = (uint16)(quotient + 1u);
    }
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_meta(sint16 sequence, sint16 separation, uint32 rate_address, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 cursor = r_u32(record), first, second, tempo, rate, product, threshold, quotient, remainder, result;
    first = r_u8(cursor);
    w_u32(record, cursor + 1u);
    second = r_u8(cursor + 1u);
    w_u32(record, cursor + 2u);
    tempo = r_u8(cursor + 2u) | (first << 16) | (second << 8);
    if (!tempo)
        xport_mips_break(7u);
    tempo = 60000000u / tempo;
    product = (uint32)(sint32)r_s16(record + 80u) * tempo;
    rate = r_u32(rate_address);
    w_u32(record, cursor + 3u);
    w_u32(record + 148u, tempo);
    threshold = rate * 60u;
    if (product * 10u < threshold)
    {
        if (!product)
            xport_mips_break(7u);
        quotient = rate * 600u / product;
        w_u16(record + 82u, quotient);
        w_u16(record + 84u, quotient);
    }
    else
    {
        product = (uint32)(sint32)r_s16(record + 80u) * r_u32(record + 148u) * 10u;
        if (!threshold)
            xport_mips_break(7u);
        quotient = product / threshold;
        product = (uint32)(sint32)r_s16(record + 80u) * r_u32(record + 148u) * 10u;
        remainder = product % threshold;
        w_u16(record + 82u, 0xFFFFu);
        w_u16(record + 84u, quotient);
        if (rate * 30u < remainder)
            w_u16(record + 84u, quotient + 1u);
    }
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_damper(sint16 sequence, sint16 separation, uint8 value, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 result;
    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
    spu_vm_state()->release_offset = value >= 64u ? 2u : 0u;
    #else
    SpuVmGuestBinding binding = spu_vm_binding();
    w_u16(binding.release_offset, value >= 64u ? 2u : 0u);
    #endif
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_damper(sint16 sequence, sint16 separation, uint8 value, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 result;
    w_u16(binding.release_offset, value >= 64u ? 2u : 0u);
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_pan(sint16 sequence, sint16 separation, uint8 value, SpuSequenceVoiceVolumeSet set_voice_volume, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 channel = record->channel;
    sint16 packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    uint32 result;
    set_voice_volume(packed, (sint8)record->bank, record->channel_program[channel], record->channel_volume[channel], value);
    record->channel_pan[channel] = value;
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_pan(sint16 sequence, sint16 separation, uint8 value, SpuSequenceVoiceVolumeSet set_voice_volume, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 channel = r_u8(record + 23u);
    sint16 packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    uint32 result;
    set_voice_volume(packed, r_s8(record + 38u), r_u8(record + channel + 55u), r_u16(record + 2u * channel + 96u), value);
    w_u8(record + channel + 39u, value);
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_volume(sint16 sequence, sint16 separation, uint8 value, SpuSequenceVoiceVolumeSet set_voice_volume, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 channel = record->channel;
    sint16 packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    uint32 result;
    set_voice_volume(packed, (sint8)record->bank, record->channel_program[channel], value, record->channel_pan[channel]);
    record->channel_volume[channel] = value;
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_volume(sint16 sequence, sint16 separation, uint8 value, SpuSequenceVoiceVolumeSet set_voice_volume, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 channel = r_u8(record + 23u);
    sint16 packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    uint32 result;
    set_voice_volume(packed, r_s8(record + 38u), r_u8(record + channel + 55u), value, r_u8(record + channel + 39u));
    w_u16(record + 96u + 2u * channel, value);
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 spu_sequence_guest_set_program_volume(sint16 bank, sint16 program, uint8 value)
{
    if (_SsVmVSetUp((uint16)bank, program) != 0)
        return 0xFFFFFFFFu;
    return spu_vab_set_program_volume(bank, program, value);
}
#else
uint32 spu_sequence_guest_set_program_volume(sint16 bank, sint16 program, uint8 value)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    if (_SsVmVSetUp((uint16)bank, program) != 0)
        return 0xFFFFFFFFu;
    #if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    (void)binding;
    return spu_vab_set_program_volume(bank, program, value);
    #else
    uint32 offset = 16u * (uint32)(sint32)program + 1u;
    w_u8(r_u32(binding.program_pointer) + offset, value);
    return r_u8(r_u32(binding.program_pointer) + offset);
    #endif
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_expression(sint16 sequence, sint16 separation, uint8 value, SpuSequenceValueHandler set_program_volume, SpuSequenceVoiceVolumeSet set_voice_volume, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 channel = record->channel;
    sint16 packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    uint32 result;
    set_program_volume((sint8)record->bank, record->channel_program[channel], value);
    set_voice_volume(packed, (sint8)record->bank, record->channel_program[channel], record->channel_volume[channel], record->channel_pan[channel]);
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_expression(sint16 sequence, sint16 separation, uint8 value, SpuSequenceValueHandler set_program_volume, SpuSequenceVoiceVolumeSet set_voice_volume, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 channel = r_u8(record + 23u);
    sint16 packed = (sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8));
    uint32 result;
    set_program_volume(r_s8(record + 38u), r_u8(record + channel + 55u), value);
    set_voice_volume(packed, r_s8(record + 38u), r_u8(record + channel + 55u), r_u16(record + 96u + 2u * channel), r_u8(record + channel + 39u));
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_bank(sint16 sequence, sint16 separation, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 cursor = record->stream.cursor;
    uint8 value = spu_sequence_stream_byte(&record->stream, cursor);
    uint32 result;
    record->stream.cursor = cursor + 1u;
    record->bank = value;
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_bank(sint16 sequence, sint16 separation, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 cursor = r_u32(record);
    uint8 value = r_u8(cursor);
    uint32 result;
    w_u32(record, cursor + 1u);
    w_u8(record + 38u, value);
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_rpn_lsb(sint16 sequence, sint16 separation, uint8 value, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 count = record->control_data[6];
    uint32 result;
    record->control_data[0] = (uint8)(value);
    record->control_data[6] = (uint8)(count + 1u);
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_rpn_lsb(sint16 sequence, sint16 separation, uint8 value, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 count = r_u8(record + 30u);
    uint32 result;
    w_u8(record + 24u, value);
    w_u8(record + 30u, count + 1u);
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_rpn_msb(sint16 sequence, sint16 separation, uint8 value, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 count = record->control_data[6];
    uint32 result;
    record->control_data[1] = (uint8)(value);
    record->control_data[6] = (uint8)(count + 1u);
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_rpn_msb(sint16 sequence, sint16 separation, uint8 value, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 count = r_u8(record + 30u);
    uint32 result;
    w_u8(record + 25u, value);
    w_u8(record + 30u, count + 1u);
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_reverb_depth(sint16 sequence, sint16 separation, uint8 value, SpuSequenceReverbDepthSet set_depth, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 result;
    set_depth(value, value);
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_reverb_depth(sint16 sequence, sint16 separation, uint8 value, SpuSequenceReverbDepthSet set_depth, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 result;
    set_depth(value, value);
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 spu_sequence_guest_set_voice_volume(sint16 sequence, sint16 bank, sint16 program, uint16 volume, uint16 pan)
{
    sequence_vm_voice_domain();
    SpuSequenceTrack *record = spu_sequence_track((uint8)sequence, (sint16)((uint16)sequence >> 8));
    uint32 updated = 0u, index = 0u;
    (void)_SsVmVSetUp((uint16)bank, program);
    spu_vm_state()->note.sequence = (uint16)sequence;
    if (!pan)
        pan = 1u;
    if (!volume)
        volume = 1u;
    while ((sint32)(sint16)index < (sint8)spu_vm_state()->events.voice_count)
    {
        SpuVoiceState *attributes = spu_vm_voice(index);
        if (!(spu_vm_state()->protection & (1u << (index & 31u))) && (sint16)attributes->sequence == sequence && (sint16)attributes->program == program && (sint16)attributes->bank == bank)
        {
            uint32 channel = record->channel;
            XASSERT(channel < 16u);
            if (channel >= 16u)
                sequence_fail("Voice volume channel outside native track");
            uint16 *channel_volume = &record->channel_volume[channel];
            SpuVabNativeView view = spu_vab_native_current();
            uint32 scaled, tone, level, left, right, balance;
            sint32 current = (sint16)*channel_volume;
            if (current != (sint32)volume && !current)
                *channel_volume = 1u;
            scaled = (uint32)(((sint16)attributes->velocity * (sint32)volume) / 127);
            scaled *= 16383u * view.header[24];
            scaled = (uint32)((sint32)scaled / 16129);
            scaled *= sequence_vm_bank_byte(view.programs, view.program_bytes, 16u * (uint32)(sint32)program + 1u);
            tone = 32u * (16u * (uint32)(sint32)(sint16)attributes->program_tone_index + (uint32)(sint32)(sint16)attributes->tone);
            scaled *= sequence_vm_bank_byte(view.tones, view.tone_bytes, tone + 2u);
            level = scaled / 16129u;
            left = (level * record->volume_left) / 127u;
            right = (level * record->volume_right) / 127u;
            balance = sequence_vm_bank_byte(view.tones, view.tone_bytes, tone + 3u);
            if (balance < 64u)
                right = (right * balance) / 63u;
            else
                left = (left * (127u - balance)) / 63u;
            balance = sequence_vm_bank_byte(view.programs, view.program_bytes, 16u * (uint32)(sint32)(sint16)attributes->program + 4u);
            if (balance < 64u)
                right = (right * balance) / 63u;
            else
                left = (left * (127u - balance)) / 63u;
            balance = (uint8)pan;
            if (balance < 64u)
                right = (right * balance) / 63u;
            else
                left = (left * (127u - balance)) / 63u;
            if ((sint16)spu_vm_state()->mono_mode == 1)
            {
                if (left < right)
                    left = right;
                else
                    right = left;
            }
            spu_vm_state()->registers[8u * index] = (uint16)((left * left) / 16383u);
            spu_vm_state()->registers[8u * index + 1u] = (uint16)((right * right) / 16383u);
            ++updated;
            spu_vm_state()->dirty[index] |= 3u;
        }
        ++index;
    }
    return updated;
}
#else
uint32 spu_sequence_guest_set_voice_volume(sint16 sequence, sint16 bank, sint16 program, uint16 volume, uint16 pan)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * ((uint16)sequence & 255u)) + 176u * (((uint16)sequence >> 8) & 255u);
    uint32 values, flags, updated = 0u, index = 0u;
    (void)_SsVmVSetUp((uint16)bank, program);
    w_u16(binding.context + 20u, (uint16)sequence);
    if (!pan)
        pan = 1u;
    if (!volume)
        volume = 1u;
    spu_voice_cache_binding(&values, &flags);
    if (!values || !flags)
        sequence_fail("Missing guest voice-volume cache binding");
    while ((sint32)(sint16)index < r_s8(binding.voice_count))
    {
        uint32 row = binding.voices + 54u * (uint32)(sint32)(sint16)index;
        if (!(r_u32(binding.protection) & (1u << (index & 31u))) && r_s16(row + 16u) == sequence && r_s16(row + 20u) == program && r_s16(row + 24u) == bank)
        {
            uint32 channel = r_u8(record + 23u);
            uint32 channel_volume = record + 96u + 2u * channel;
            uint32 scaled, tone, level, left, right, balance;
            sint32 current = r_s16(channel_volume);
            if (current != (sint32)volume && !current)
                w_u16(channel_volume, 1u);
            scaled = (uint32)((r_s16(row + 8u) * (sint32)volume) / 127);
            scaled *= 16383u * vm_vab_read8(vm_vab_header(&binding), 24u);
            scaled = (uint32)((sint32)scaled / 16129);
            scaled *= vm_vab_read8(vm_vab_programs(&binding), 16u * (uint32)(sint32)program + 1u);
            tone = 32u * (16u * (uint32)(sint32)r_s16(row + 18u) + (uint32)(sint32)r_s16(row + 22u));
            scaled *= vm_vab_read8(vm_vab_tones(&binding), tone + 2u);
            level = scaled / 16129u;
            left = (level * r_u16(record + 88u)) / 127u;
            right = (level * r_u16(record + 90u)) / 127u;
            balance = vm_vab_read8(vm_vab_tones(&binding), tone + 3u);
            if (balance < 64u)
                right = (right * balance) / 63u;
            else
                left = (left * (127u - balance)) / 63u;
            balance = vm_vab_read8(vm_vab_programs(&binding), 16u * (uint32)(sint32)r_s16(row + 20u) + 4u);
            if (balance < 64u)
                right = (right * balance) / 63u;
            else
                left = (left * (127u - balance)) / 63u;
            balance = (uint8)pan;
            if (balance < 64u)
                right = (right * balance) / 63u;
            else
                left = (left * (127u - balance)) / 63u;
            if (r_s16(binding.mono_mode) == 1)
            {
                if (left < right)
                    left = right;
                else
                    right = left;
            }
            w_u16(values + 16u * index, (left * left) / 16383u);
            w_u16(values + 16u * index + 2u, (right * right) / 16383u);
            ++updated;
            w_u8(flags + index, r_u8(flags + index) | 3u);
        }
        ++index;
    }
    return updated;
}
#endif

sint16 spu_sequence_guest_get_prog_atr(sint16 bank, sint16 program, ProgAtr *attributes)
{
#if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    return SsUtGetProgAtr(bank, program, attributes);
#else
    SpuVmGuestBinding binding = spu_vm_binding();
    uint8 *output = (uint8 *)attributes;
    uint32 displacement = 16u * (uint32)(sint32)program;
    uint32 index;
    uint16 value;
    if (!attributes || r_u8(binding.bank_flags + (uint32)(sint32)bank) != 1u)
        return -1;
    (void)_SsVmVSetUp((uint16)bank, program);
    for (index = 0u; index < 5u; ++index)
        output[index] = r_u8(r_u32(binding.program_pointer) + displacement + index);
    value = r_u16(r_u32(binding.program_pointer) + displacement + 6u);
    memcpy(output + 6u, &value, sizeof(value));
    return 0;
#endif
}

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_data_entry(sint16 sequence, sint16 separation, uint8 value, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 channel = record->channel, index, kind, result;
    ProgAtr program = {0};
    VagAtr attributes = {0};
    sint16 program_result = spu_sequence_guest_get_prog_atr((sint8)record->bank, record->channel_program[channel], &program);
    if (record->control_data[4] == 1u && record->loop_active == 0u)
    {
        record->control_data[5] = (uint8)(value);
        record->control_data[4] = (uint8)(0u);
        record->loop_active = 1u;
    }
    else if (record->control_data[6] == 2u)
    {
        if (record->control_data[1] == 0u)
        {
            if (program_result < 0)
                sequence_fail("Data Entry program attributes unavailable");
            for (index = 0u; index < program.tones; ++index)
            {
                if (spu_sequence_guest_get_vag_atr((sint8)record->bank, record->channel_program[channel], (sint16)index, &attributes) < 0)
                    sequence_fail("Data Entry tone attributes unavailable");
                if (record->control_data[0] == 0u)
                {
                    attributes.pbmax = value & 127u;
                    attributes.pbmin = value & 127u;
                }
                (void)spu_sequence_guest_set_vag_atr((sint8)record->bank, record->channel_program[channel], (sint16)index, &attributes);
            }
        }
        result = read_delta(sequence, separation);
        record->delta = result;
        record->control_data[6] = (uint8)(0u);
        return result;
    }
    else if (record->control_data[7] == 2u)
    {
        index = record->control_data[3];
        kind = record->control_data[2];
        XASSERT(kind < 20u);
        if (kind >= 20u)
            sequence_fail("Data Entry attribute outside callback table");
        SpuSequenceVabCallback callback = spu_sequence_callbacks()->attributes[kind];
        if (!callback)
            sequence_fail("Unbound Data Entry attribute callback");
        callback((sint8)record->bank, record->channel_program[channel], (sint16)(index == 16u ? 0u : index), attributes, (sint16)kind, value);
        result = read_delta(sequence, separation);
        record->delta = result;
        record->control_data[7] = (uint8)(0u);
        return result;
    }
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_data_entry(sint16 sequence, sint16 separation, uint8 value, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 channel = r_u8(record + 23u), index, kind, handlers, arguments[13] = {0}, result;
    ProgAtr program = {0};
    VagAtr attributes = {0};
    sint16 program_result = spu_sequence_guest_get_prog_atr(r_s8(record + 38u), r_u8(record + 55u + channel), &program);
    if (r_u8(record + 28u) == 1u && r_u8(record + 21u) == 0u)
    {
        w_u8(record + 29u, value);
        w_u8(record + 28u, 0u);
        w_u8(record + 21u, 1u);
    }
    else if (r_u8(record + 30u) == 2u)
    {
        if (r_u8(record + 25u) == 0u)
        {
            if (program_result < 0)
                sequence_fail("Data Entry program attributes unavailable");
            for (index = 0u; index < program.tones; ++index)
            {
                if (spu_sequence_guest_get_vag_atr(r_s8(record + 38u), r_u8(record + 55u + channel), (sint16)index, &attributes) < 0)
                    sequence_fail("Data Entry tone attributes unavailable");
                if (r_u8(record + 24u) == 0u)
                {
                    attributes.pbmax = value & 127u;
                    attributes.pbmin = value & 127u;
                }
                (void)spu_sequence_guest_set_vag_atr(r_s8(record + 38u), r_u8(record + 55u + channel), (sint16)index, &attributes);
            }
        }
        result = read_delta(sequence, separation);
        w_u32(record + 144u, result);
        w_u8(record + 30u, 0u);
        return result;
    }
    else if (r_u8(record + 31u) == 2u)
    {
        index = r_u8(record + 27u);
        kind = r_u8(record + 26u);
        arguments[0] = (uint32)(sint32)r_s8(record + 38u);
        arguments[1] = r_u8(record + 55u + channel);
        arguments[2] = index == 16u ? 0u : index;
        memcpy(arguments + 3u, &attributes, sizeof(attributes));
        arguments[11] = kind;
        arguments[12] = value;
        spu_sequence_tables(NULL, &handlers);
        if (!handlers)
            sequence_fail("Missing Data Entry handler table binding");
        (void)xport_libsnd_sequence_call(r_u32(handlers + 68u + 4u * kind), 13u, arguments);
        result = read_delta(sequence, separation);
        w_u32(record + 144u, result);
        w_u8(record + 31u, 0u);
        return result;
    }
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
static uint32 sequence_native_voice_bend(sint16 voice, sint16 sequence, sint16 bank, sint16 program, uint16 bend)
{
    uint32 index = (uint32)(sint32)voice;
    SpuVoiceState *record = spu_vm_voice(index);
    SpuVabNativeView view;
    uint32 tone, note;
    sint32 amount = (sint16)(bend - 64u), scaled, coarse, fraction;
    uint8 selected_tone, center, shift;
    uint16 pitch;
    if ((sint16)record->sequence != sequence || (sint16)record->bank != bank || (sint16)record->program != program)
        return 0u;
    view = spu_vab_native_current();
    tone = (uint16)(record->tone + 16u * (uint32)(sint32)(sint8)spu_vm_state()->note.program_tone_index);
    note = record->note;
    if (amount > 0)
    {
        scaled = amount * sequence_vm_bank_byte(view.tones, view.tone_bytes, 32u * tone + 13u);
        coarse = (sint32)note + scaled / 63;
        fraction = (scaled % 63) * 2;
    }
    else if (amount < 0)
    {
        scaled = amount * sequence_vm_bank_byte(view.tones, view.tone_bytes, 32u * tone + 12u);
        coarse = (sint32)note + scaled / 64 - 1;
        fraction = (scaled % 64) * 2 + 127;
    }
    else
    {
        coarse = (sint32)note;
        fraction = 0;
    }
    selected_tone = (uint8)record->tone;
    spu_vm_state()->note.voice = (uint16)voice;
    spu_vm_state()->note.tone = selected_tone;
    tone = 32u * (uint32)(sint32)(sint16)((uint32)(sint32)(sint8)spu_vm_state()->note.tone + 16u * (uint32)(sint32)(sint8)spu_vm_state()->note.program_tone_index);
    center = sequence_vm_bank_byte(view.tones, view.tone_bytes, tone + 4u);
    shift = sequence_vm_bank_byte(view.tones, view.tone_bytes, tone + 5u);
    pitch = SsPitchFromNote((sint16)(uint16)coarse, (sint16)(uint16)fraction, center, shift);
    spu_vm_state()->registers[8u * index + 2u] = pitch;
    spu_vm_state()->dirty[index] |= 4u;
    return 1u;
}
#else
static uint32 sequence_guest_voice_bend(const SpuVmGuestBinding *binding, sint16 voice, sint16 sequence, sint16 bank, sint16 program, uint16 bend)
{
    uint32 index = (uint32)(sint32)voice;
    uint32 row = binding->voices + 54u * index;
    uint32 tone, note, values, flags;
    VM_VAB_REF tone_source;
    sint32 amount = (sint16)(bend - 64u), scaled, coarse, fraction;
    uint8 selected_tone, center, shift;
    uint16 pitch;
    if (r_s16(row + 16u) != sequence || r_s16(row + 24u) != bank || r_s16(row + 20u) != program)
        return 0u;
    tone = (uint16)(r_u16(row + 22u) + 16u * (uint32)(sint32)r_s8(binding->context + 7u));
    note = r_u16(row + 14u);
    if (amount > 0)
    {
        scaled = amount * vm_vab_read8(vm_vab_tones(binding), 32u * tone + 13u);
        coarse = (sint32)note + scaled / 63;
        fraction = (scaled % 63) * 2;
    }
    else if (amount < 0)
    {
        scaled = amount * vm_vab_read8(vm_vab_tones(binding), 32u * tone + 12u);
        coarse = (sint32)note + scaled / 64 - 1;
        fraction = (scaled % 64) * 2 + 127;
    }
    else
    {
        coarse = (sint32)note;
        fraction = 0;
    }
    selected_tone = r_u8(row + 22u);
    w_u16(binding->context + 24u, (uint16)voice);
    w_u8(binding->context + 12u, selected_tone);
    tone = 32u * (uint32)(sint32)(sint16)((uint32)(sint32)r_s8(binding->context + 12u) + 16u * (uint32)(sint32)r_s8(binding->context + 7u));
    tone_source = vm_vab_tones(binding);
    center = vm_vab_read8(tone_source, tone + 4u);
    shift = vm_vab_read8(tone_source, tone + 5u);
    pitch = SsPitchFromNote((sint16)(uint16)coarse, (sint16)(uint16)fraction, center, shift);
    spu_voice_cache_binding(&values, &flags);
    w_u16(values + 16u * index + 4u, pitch);
    w_u8(flags + index, r_u8(flags + index) | 4u);
    return 1u;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 spu_sequence_guest_set_pitch(sint16 sequence, sint16 bank, sint16 program, uint16 bend)
{
    sequence_vm_voice_domain();
    uint32 index = 0u, result = 0u;
    sint8 count;
    (void)_SsVmVSetUp((uint16)bank, program);
    count = (sint8)spu_vm_state()->events.voice_count;
    spu_vm_state()->note.sequence = (uint16)sequence;
    if (count > 0)
    {
        do
        {
            result += (uint32)(sint32)(sint16)sequence_native_voice_bend((sint16)index, sequence, bank, program, bend);
            ++index;
        } while ((sint16)index < (sint8)spu_vm_state()->events.voice_count);
    }
    return result;
}
#else
uint32 spu_sequence_guest_set_pitch(sint16 sequence, sint16 bank, sint16 program, uint16 bend)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 index = 0u, result = 0u;
    sint8 count;
    (void)_SsVmVSetUp((uint16)bank, program);
    count = r_s8(binding.voice_count);
    w_u16(binding.context + 20u, (uint16)sequence);
    if (count > 0)
    {
        do
        {
            result += (uint32)(sint32)(sint16)sequence_guest_voice_bend(&binding, (sint16)index, sequence, bank, program, bend);
            ++index;
        } while ((sint16)index < r_s8(binding.voice_count));
    }
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_pitch_bend(sint16 sequence, sint16 separation, SpuSequencePitchSet set_pitch, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 cursor = record->stream.cursor, channel = record->channel, bend, result;
    sint16 bank = (sint8)record->bank;
    sint16 packed = (sint16)((uint32)(uint16)sequence | ((uint32)(uint16)separation << 8));
    bend = spu_sequence_stream_byte(&record->stream, cursor);
    record->stream.cursor = cursor + 1u;
    (void)set_pitch(packed, bank, record->channel_program[channel], (uint16)bend);
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_pitch_bend(sint16 sequence, sint16 separation, SpuSequencePitchSet set_pitch, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    uint32 cursor = r_u32(record), channel = r_u8(record + 23u), bend, result;
    sint16 bank = r_s8(record + 38u);
    sint16 packed = (sint16)((uint32)(uint16)sequence | ((uint32)(uint16)separation << 8));
    bend = r_u8(cursor);
    w_u32(record, cursor + 1u);
    (void)set_pitch(packed, bank, r_u8(record + 55u + channel), (uint16)bend);
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

sint16 spu_sequence_guest_get_vag_atr(sint16 bank, sint16 program, sint16 tone, VagAtr *attributes)
{
#if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    return spu_vab_get_vag_atr_native(bank, program, tone, attributes);
#else
    static const uint8 offsets[14] = {0, 1, 2, 3, 4, 5, 7, 6, 8, 9, 10, 11, 12, 13};
    SpuVmGuestBinding binding = spu_vm_binding();
    uint8 *output = (uint8 *)attributes;
    uint32 displacement, source, index;
    uint16 value;
    if (!attributes || r_u8(binding.bank_flags + (uint32)(sint32)bank) != 1u)
        return -1;
    (void)_SsVmVSetUp((uint16)bank, program);
    displacement = (uint32)(sint32)(sint16)((uint32)(sint32)tone + 16u * (uint32)(sint32)r_s8(binding.context + 7u)) * 32u;
    for (index = 0u; index < 14u; ++index)
    {
        source = r_u32(binding.tone_pointer) + displacement;
        output[offsets[index]] = r_u8(source + offsets[index]);
    }
    source = r_u32(binding.tone_pointer) + displacement;
    for (index = 16u; index < 24u; index += 2u)
    {
        value = r_u16(source + index);
        memcpy(output + index, &value, sizeof(value));
    }
    return 0;
#endif
}

sint16 spu_sequence_guest_set_vag_atr(sint16 bank, sint16 program, sint16 tone, const VagAtr *attributes)
{
#if defined(XPORT_NATIVE_VAB) && XPORT_NATIVE_VAB
    return SsUtSetVagAtr(bank, program, tone, attributes);
#else
    static const uint8 offsets[14] = {0, 1, 2, 3, 4, 5, 7, 6, 8, 9, 10, 11, 12, 13};
    SpuVmGuestBinding binding = spu_vm_binding();
    const uint8 *input = (const uint8 *)attributes;
    uint32 displacement, destination, index;
    uint16 value;
    if (!attributes || r_u8(binding.bank_flags + (uint32)(sint32)bank) != 1u)
        return -1;
    (void)_SsVmVSetUp((uint16)bank, program);
    displacement = (uint32)(sint32)(sint16)((uint32)(sint32)tone + 16u * (uint32)(sint32)r_s8(binding.context + 7u)) * 32u;
    for (index = 0u; index < 14u; ++index)
    {
        destination = r_u32(binding.tone_pointer) + displacement;
        w_u8(destination + offsets[index], input[offsets[index]]);
    }
    destination = r_u32(binding.tone_pointer) + displacement;
    for (index = 16u; index < 24u; index += 2u)
    {
        memcpy(&value, input + index, sizeof(value));
        w_u16(destination + index, value);
    }
    return 0;
#endif
}

uint32 spu_sequence_guest_nrpn_attr(uint8 attribute, sint16 bank, sint16 program, sint16 tone, VagAtr attributes, uint8 value, SpuSequenceReverbEnable set_reverb)
{
    uint16 fields[9];
    uint32 result;
    if (attribute > 14u)
        sequence_fail("Invalid guest NRPN attribute index");
    (void)spu_sequence_guest_get_vag_atr(bank, program, tone, &attributes);
    if (attribute == 0u)
        attributes.prior = value;
    else if (attribute == 1u)
        attributes.mode = value;
    else if (attribute == 2u)
        attributes.min = value;
    else if (attribute == 3u)
        attributes.max = value;
    else if (attribute == 13u)
        attributes.vibT = value;
    else if (attribute == 14u)
        attributes.porW = value;
    else
    {
        /* decode missing private ADSR inputs for original commands 11 and 12 */
        _SsUtResolveADSR(attributes.adsr1, attributes.adsr2, fields);
        switch (attribute)
        {
            case 4:
                fields[5] = 0u;
                fields[0] = value;
                break;
            case 5:
                fields[5] = 1u;
                fields[0] = value;
                break;
            case 6:
                fields[1] = value;
                break;
            case 7:
                fields[2] = value;
                break;
            case 8:
                fields[6] = 0u;
                fields[3] = value;
                break;
            case 9:
                fields[6] = 1u;
                fields[3] = value;
                break;
            case 10:
                fields[7] = 0u;
                fields[4] = value;
                break;
            case 11:
                fields[7] = 1u;
                fields[4] = value;
                break;
            case 12:
                if ((uint8)(value - 1u) < 63u)
                    fields[8] = 0u;
                else if ((uint8)(value - 64u) < 64u)
                    fields[8] = 1u;
                break;
        }
        _SsUtBuildADSR(fields, &attributes.adsr1, &attributes.adsr2);
    }
    result = (uint32)(sint32)spu_sequence_guest_set_vag_atr(bank, program, tone, &attributes);
    if (attribute == 1u)
    {
        if (value == 0u)
            return set_reverb(0u);
        if (value == 4u)
            return set_reverb(1u);
        return 4u;
    }
    return result;
}

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_reset_controllers(sint16 sequence, sint16 separation, SpuSequenceReverbEnable set_reverb, SpuSequenceHandler read_delta)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    uint32 channel, result;
    set_reverb(0);
    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
    spu_vm_state()->release_offset = 0;
    #else
    SpuVmGuestBinding binding = spu_vm_binding();
    w_u16(binding.release_offset, 0);
    #endif
    channel = record->channel;
    record->channel_program[channel] = (uint8)channel;
    channel = record->channel;
    record->control_data[0] = (uint8)(0);
    record->control_data[1] = (uint8)(0);
    record->channel_volume[channel] = 127;
    channel = record->channel;
    record->channel_pan[channel] = 64;
    result = read_delta(sequence, separation);
    record->delta = result;
    return result;
}
#else
uint32 spu_sequence_guest_reset_controllers(sint16 sequence, sint16 separation, SpuSequenceReverbEnable set_reverb, SpuSequenceHandler read_delta)
{
    uint32 table = sequence_guest_table();
    uint32 record = r_u32(table + 4u * (uint32)(sint32)sequence) + 176u * (uint32)(sint32)separation;
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 channel, result;
    set_reverb(0);
    w_u16(binding.release_offset, 0);
    channel = r_u8(record + 23u);
    w_u8(record + channel + 55u, (uint8)channel);
    channel = r_u8(record + 23u);
    w_u8(record + 24u, 0);
    w_u8(record + 25u, 0);
    w_u16(record + 96u + 2u * channel, 127);
    channel = r_u8(record + 23u);
    w_u8(record + channel + 39u, 64);
    result = read_delta(sequence, separation);
    w_u32(record + 144u, result);
    return result;
}
#endif

#if defined(XPORT_NATIVE_SEQUENCE) && XPORT_NATIVE_SEQUENCE
uint32 spu_sequence_guest_stop(sint16 sequence, sint16 separation, SpuSequencePackedHandler key_off)
{
    SpuSequenceTrack *record = spu_sequence_track(sequence, separation);
    #if !defined(XPORT_NATIVE_VM) || !XPORT_NATIVE_VM
    SpuVmGuestBinding binding = spu_vm_binding();
    #endif
    SpuSequenceTrack *current;
    uint32 initial_delta, initial_tempo, position, loop, channel;
    uint16 duration;
    record->flags = (uint32)(record->flags & ~1u);
    current = spu_sequence_track(sequence, separation);
    current->flags = (uint32)(current->flags & ~2u);
    current = spu_sequence_track(sequence, separation);
    current->flags = (uint32)(current->flags & ~8u);
    current = spu_sequence_track(sequence, separation);
    current->flags = (uint32)(current->flags & ~0x400u);
    current = spu_sequence_track(sequence, separation);
    current->flags = (uint32)(current->flags | 4u);
    key_off((sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8)));

    #if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
    spu_vm_state()->release_offset = 0;
    #else
    w_u16(binding.release_offset, 0);
    #endif
    initial_delta = record->initial_delta;
    initial_tempo = record->initial_tempo;
    duration = record->initial_tick_step;
    position = record->stream.start;
    loop = record->stream.start;
    record->playing = (uint8)(0);
    record->elapsed_delta = (uint32)(0);
    record->control_data[4] = (uint8)(0);
    record->control_data[0] = (uint8)(0);
    record->control_data[1] = (uint8)(0);
    record->control_data[6] = (uint8)(0);
    record->control_data[2] = (uint8)(0);
    record->control_data[3] = (uint8)(0);
    record->control_data[7] = (uint8)(0);
    record->channel = (uint8)(0);
    record->plays_done = (uint8)(0);
    record->control_data[4] = (uint8)(0);
    record->control_data[5] = (uint8)(0);
    record->loop_active = (uint8)(0);
    record->running_status = (uint8)(0);
    record->delta = (uint32)(initial_delta);
    record->tempo = (uint32)(initial_tempo);
    record->tick_step = (uint16)(duration);
    record->stream.cursor = (uint32)(position);
    record->stream.loop_start = (uint32)(loop);
    for (channel = 0; channel < 16u; ++channel)
    {
        record->channel_program[channel] = (uint8)channel;
        record->channel_pan[channel] = 64;
        record->channel_volume[channel] = 127;
    }
    record->saved_left = (uint16)(127);
    record->saved_right = (uint16)(127);
    return 127;
}
#else
uint32 spu_sequence_guest_stop(sint16 sequence, sint16 separation, SpuSequencePackedHandler key_off)
{
    uint32 table = sequence_guest_table();
    uint32 slot = table + 4u * (uint32)(sint32)sequence;
    uint32 offset = 176u * (uint32)(sint32)separation;
    uint32 record = r_u32(slot) + offset;
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 current, initial_delta, initial_tempo, position, loop, channel;
    uint16 duration;
    w_u32(record + 152u, r_u32(record + 152u) & ~1u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~2u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~8u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) & ~0x400u);
    current = r_u32(slot) + offset;
    w_u32(current + 152u, r_u32(current + 152u) | 4u);
    key_off((sint16)((uint32)(sint32)sequence | ((uint32)(sint32)separation << 8)));
    w_u16(binding.release_offset, 0);
    initial_delta = r_u32(record + 132u);
    initial_tempo = r_u32(record + 140u);
    duration = r_u16(record + 86u);
    position = r_u32(record + 4u);
    loop = r_u32(record + 4u);
    w_u8(record + 20u, 0);
    w_u32(record + 136u, 0);
    w_u8(record + 28u, 0);
    w_u8(record + 24u, 0);
    w_u8(record + 25u, 0);
    w_u8(record + 30u, 0);
    w_u8(record + 26u, 0);
    w_u8(record + 27u, 0);
    w_u8(record + 31u, 0);
    w_u8(record + 23u, 0);
    w_u8(record + 33u, 0);
    w_u8(record + 28u, 0);
    w_u8(record + 29u, 0);
    w_u8(record + 21u, 0);
    w_u8(record + 22u, 0);
    w_u32(record + 144u, initial_delta);
    w_u32(record + 148u, initial_tempo);
    w_u16(record + 84u, duration);
    w_u32(record, position);
    w_u32(record + 8u, loop);
    for (channel = 0; channel < 16u; ++channel)
    {
        w_u8(record + channel + 55u, (uint8)channel);
        w_u8(record + channel + 39u, 64);
        w_u16(record + 96u + 2u * channel, 127);
    }
    w_u16(record + 92u, 127);
    w_u16(record + 94u, 127);
    return 127;
}
#endif

#if XPORT_LIBSND_GUEST_CALLBACKS
static uint32 sequence_guest_mask(uint32 low, uint32 high)
{
    uint32 upper = r_u8(high);
    return (upper << 16) | r_u16(low);
}

uint32 spu_sequence_guest_flush(const SpuVmGuestFlushBinding *flush, SpuVmGuestMaskOperation noise, SpuVmGuestMaskOperation reverb)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    uint32 values, flags, ring, voice, row, quiet = 0xFFFFFFFFu;
    uint32 mask, upper, pending, key_on, pending_high, result, cache;
    spu_voice_cache_binding(&values, &flags);
    if (!values || !flags)
        sequence_fail("Missing guest voice register cache binding");
    ring = (r_u32(flush->history_index) + 1u) & 15u;
    w_u32(flush->history_index, ring);
    w_u32(binding.channel_masks + 4u * ring, 0);
    for (voice = 0; (sint32)voice < r_s8(binding.voice_count); ++voice)
    {
        row = binding.voices + 54u * voice;
        w_u16(row + 6u, spu_voice_envelope((sint32)voice));
        if (!r_u16(row + 6u))
        {
            ring = r_u32(flush->history_index);
            mask = 1u << (voice & 31u);
            w_u32(binding.channel_masks + 4u * ring, r_u32(binding.channel_masks + 4u * ring) | mask);
        }
    }
    if (!r_s8(flush->cleanup_disabled))
    {
        for (voice = 0; voice < 15u; ++voice)
            quiet &= r_u32(binding.channel_masks + 4u * voice);
        for (voice = 0; (sint32)voice < r_s8(binding.voice_count); ++voice)
        {
            row = binding.voices + 54u * voice;
            if (quiet & (1u << (voice & 31u)))
            {
                if (r_s8(row + 29u) == 2)
                {
                    mask = 1u << (voice & 31u);
                    upper = 0;
                    if (voice >= 16u)
                    {
                        mask = 0;
                        upper = 1u << ((voice - 16u) & 31u);
                    }
                    mask = (uint32)(sint32)(sint16)mask | ((upper & 255u) << 16);
                    noise(0, mask);
                }
                w_u8(row + 29u, 0);
            }
        }
    }
    pending = r_u16(binding.pending_keyoff);
    key_on = r_u16(binding.voice_masks);
    pending_high = r_u16(binding.pending_keyoff + 2u);
    w_u16(binding.voice_masks, (uint16)(key_on & ~pending));
    key_on = r_u16(binding.voice_masks + 2u);
    w_u16(binding.voice_masks + 2u, (uint16)(key_on & ~pending_high));
    for (voice = 0; voice < 24u; ++voice)
    {
        row = binding.voices + 54u * voice;
        if (r_s16(row + 30u))
            xport_libsnd_sequence_call(r_u32(flush->volume_callback), 1u, &voice);
        if (r_s16(row + 42u))
            xport_libsnd_sequence_call(r_u32(flush->pitch_callback), 1u, &voice);
    }
    for (voice = 0; voice < 24u; ++voice)
    {
        SpuVoiceAttr attributes = {0};
        attributes.voice = 1u << voice;
        cache = values + 16u * voice;
        if (r_u8(flags + voice) & 1u)
        {
            attributes.mask = 3u;
            attributes.volume.left = r_s16(cache);
            attributes.volume.right = r_s16(cache + 2u);
        }
        if (r_u8(flags + voice) & 4u)
        {
            attributes.mask |= SPU_VOICE_PITCH;
            attributes.pitch = r_u16(cache + 4u);
        }
        if (r_u8(flags + voice) & 8u)
        {
            attributes.mask |= SPU_VOICE_WDSA;
            attributes.addr = (uint32)r_u16(cache + 6u) << 3;
        }
        if (r_u8(flags + voice) & 16u)
        {
            attributes.mask |= SPU_VOICE_ADSR_ADSR1 | SPU_VOICE_ADSR_ADSR2;
            attributes.adsr1 = r_u16(cache + 8u);
            attributes.adsr2 = r_u16(cache + 10u);
        }
        if (attributes.mask)
            SpuSetVoiceAttr(&attributes);
        w_u8(flags + voice, 0);
    }
    SpuSetKey(SPU_OFF, sequence_guest_mask(binding.pending_keyoff, binding.pending_keyoff + 2u));
    SpuSetKey(SPU_ON, sequence_guest_mask(binding.voice_masks, binding.voice_masks + 2u));
    reverb(8, sequence_guest_mask(flush->reverb_low, flush->reverb_high));
    result = noise(8, sequence_guest_mask(flush->noise_low, flush->noise_high));
    w_u16(binding.pending_keyoff, 0);
    w_u16(binding.pending_keyoff + 2u, 0);
    w_u16(binding.voice_masks, 0);
    w_u16(binding.voice_masks + 2u, 0);
    w_u16(flush->noise_low, 0);
    w_u16(flush->noise_high, 0);
    return result;
}
#endif

#if defined(XPORT_NATIVE_VM) && XPORT_NATIVE_VM
uint32 spu_sequence_guest_all_key_off(void)
{
    sequence_vm_voice_domain();
    if (!spu_vm_state()->events.voice_count)
        return 0x4000u;
    SsUtAllKeyOff(0);
    return (uint32)spu_vm_state()->events.voice_count << 16;
}
#else
uint32 spu_sequence_guest_all_key_off(void)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    SpuVoiceAttr attributes = {0};
    uint32 voice = 0, row;
    attributes.mask = 0x60093u;
    attributes.pitch = 0x1000u;
    attributes.addr = 0x1000u;
    attributes.adsr1 = 0x80FFu;
    attributes.adsr2 = 0x4000u;
    if (r_s8(binding.voice_count) <= 0)
        return 0x4000u;
    do
    {
        attributes.voice = 1u << (voice & 31u);
        if (!(r_u32(binding.protection) & attributes.voice))
        {
            row = binding.voices + 54u * voice;
            w_u16(row + 2u, 24);
            w_u16(row + 6u, 0);
            w_u16(row + 16u, 255);
            w_u16(row + 18u, 0);
            w_u16(row + 20u, 0);
            w_u16(row + 22u, 255);
            SpuSetVoiceAttr(&attributes);
            w_u16(binding.context + 24u, (uint16)voice);
            _SsVmKeyOffNow();
        }
        ++voice;
    } while ((sint32)voice < r_s8(binding.voice_count));
    return voice << 16;
}
#endif

uint32 spu_sequence_guest_initialize(const SpuVmGuestInitializeBinding *initialize, sint8 voices, const SpuVmGuestInitializeOps *ops)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    SpuVoiceAttr attributes = {0};
    uint32 values, flags, voice, row, i;
    static const uint8 modulation_offsets[] = {30, 32, 34, 36, 42, 44, 46, 48, 50, 38};
    ops->transfer_mode(0);
    w_u16(binding.release_offset, 0);
    ops->initialize_heap(32, initialize->heap_table);
    spu_voice_cache_binding(&values, &flags);
    if (!values || !flags)
        sequence_fail("Missing guest voice register cache binding");
    for (i = 0; i < 192u; ++i)
        w_u16(values + 2u * i, 0);
    for (i = 0; i < 24u; ++i)
        w_u8(flags + i, 0);
    w_u16(initialize->bank_count, 0);
    for (i = 0; i < 16u; ++i)
        w_u8(binding.bank_flags + i, 0);
    w_u8(binding.voice_count, (uint32)(sint32)voices < 24u ? (uint8)voices : 24u);
    attributes.mask = 0x60093u;
    attributes.pitch = 0x1000u;
    attributes.addr = 0x1000u;
    attributes.adsr1 = 0x80FFu;
    attributes.adsr2 = 0x4000u;
    for (voice = 0; (sint32)voice < r_s8(binding.voice_count); ++voice)
    {
        row = binding.voices + 54u * voice;
        w_u16(row + 2u, 24);
        w_u16(row, 255);
        w_u8(row + 29u, 0);
        w_u16(row + 4u, 0);
        w_u16(row + 6u, 0);
        w_u16(row + 16u, 0xFFFFu);
        w_u16(row + 18u, 0);
        w_u16(row + 20u, 0);
        w_u16(row + 22u, 255);
        w_u16(row + 8u, 0);
        w_u16(row + 12u, 0);
        w_u8(row + 10u, 64);
        for (i = 0; i < sizeof(modulation_offsets); ++i)
            w_u16(row + modulation_offsets[i], 0);
        attributes.voice = 1u << (voice & 31u);
        SpuSetVoiceAttr(&attributes);
        w_u16(binding.context + 24u, (uint16)voice);
        _SsVmKeyOffNow();
    }
    spu_reverb_attributes.mask = 0;
    spu_reverb_attributes.depth.left = 0x3FFF;
    spu_reverb_attributes.depth.right = 0x3FFF;
    spu_reverb_attributes.mode = 0;
    w_u16(binding.voice_masks, 0);
    w_u16(binding.voice_masks + 2u, 0);
    w_u16(binding.pending_keyoff, 0);
    w_u16(initialize->reverb_low, 0);
    w_u16(initialize->reverb_high, 0);
    w_u16(initialize->noise_low, 0);
    w_u16(initialize->noise_high, 0);
    w_u8(initialize->cleanup_disabled, 0);
    w_u16(binding.mono_mode, 0);
    w_u16(binding.program_limit, 128);
    return ops->flush();
}

#if XPORT_LIBSND_GUEST_CALLBACKS
sint32 spu_vab_open_head_guest(uint32 header, sint16 requested_bank, uint32 allocator, uint32 argument, const SpuVabGuestOpenBinding *open, const SpuVabGuestOpenOps *ops)
{
    SpuVmGuestBinding binding = spu_vm_binding();
    sint32 bank = 16, capacity, version;
    uint32 magic, programs, tones, size_table, sample_count, i, active;
    uint32 lengths[256], total = 0, running, base, arguments[4], length;
    if (ops->transfer_busy() == 1u)
        return -1;
    ops->transfer_mode(1);
    if (requested_bank < -1 || requested_bank >= 16)
        goto no_bank;
    if (requested_bank == -1)
    {
        for (i = 0; i < 16u; ++i)
            if (!r_u8(binding.bank_flags + i))
                break;
        if (i == 16u)
            goto no_bank;
        bank = (sint32)i;
    }
    else
    {
        if (r_u8(binding.bank_flags + (uint32)(sint32)requested_bank))
            goto no_bank;
        bank = requested_bank;
    }
    w_u8(binding.bank_flags + (uint32)bank, 1);
    w_u16(open->bank_count, (uint16)(r_u16(open->bank_count) + 1u));
    w_u32(binding.header_table + 4u * (uint32)bank, header);
    magic = r_u32(header);
    if ((magic >> 8) != 0x564142u)
        goto bad_header;
    capacity = 64;
    if ((magic & 255u) == 112u && r_s32(header + 4u) >= 5)
        capacity = 128;
    w_u16(binding.program_limit, (uint16)capacity);
    i = r_u16(header + 18u);
    capacity = r_s16(binding.program_limit);
    if (capacity < (sint32)i)
        goto bad_header;
    programs = header + 32u;
    w_u32(binding.program_table + 4u * (uint32)bank, programs);
    tones = programs + ((uint32)capacity << 4);
    running = 0;
    for (i = 0; (sint32)i < capacity; ++i)
    {
        active = r_u8(programs + 16u * i);
        w_u32(programs + 16u * i + 8u, running);
        if (active)
            ++running;
    }
    w_u32(binding.tone_table + 4u * (uint32)bank, tones);
    i = r_u16(header + 18u);
    sample_count = r_u8(header + 22u);
    size_table = tones + (i << 9);
    for (i = 0; i < 256u; ++i)
    {
        if (i <= sample_count)
        {
            version = r_s32(header + 4u);
            length = r_u16(size_table + 2u * i);
            lengths[i] = length << (version >= 5 ? 3 : 2);
            total += lengths[i];
        }
    }
    arguments[0] = total;
    arguments[1] = argument;
    arguments[2] = (uint32)bank;
    arguments[3] = size_table + 512u;
    base = xport_libsnd_sequence_call(allocator, 4u, arguments);
    if (base == 0xFFFFFFFFu)
        return -1;
    if (base > 0x80000u || total > 0x80000u - base)
        goto bad_header;
    w_u32(open->body_addresses + 4u * (uint32)bank, base);
    running = 0;
    for (i = 0; i <= sample_count; ++i)
    {
        running += lengths[i];
        w_u16(programs + 16u * (i / 2u) + ((i & 1u) ? 14u : 12u), (uint16)((base + running) >> 3));
    }
    w_u32(open->body_sizes + 4u * (uint32)bank, running);
    w_u8(binding.bank_flags + (uint32)bank, 2);
    return bank;
bad_header:
    w_u8(binding.bank_flags + (uint32)bank, 0);
    ops->transfer_mode(0);
    w_u16(open->bank_count, (uint16)(r_u16(open->bank_count) - 1u));
    return -1;
no_bank:
    ops->transfer_mode(0);
    return -1;
}
#endif
