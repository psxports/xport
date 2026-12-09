#include "psx.h"
#include "psx_spu.h"

sint32 _SpuRSetVoiceAttr(const SpuVoiceAttr *attributes, sint32 first, sint32 last, sint32 deferred)
{
    sint32 voice;
    sint32 single;
    if (!attributes)
        return -3;
    single = first == last;
    if (first < 0)
        first = 0;
    if (last >= 24)
        last = 23;
    if (first >= 24 || last < 0 || last < first)
        return -3;
    for (voice = first; voice <= last; ++voice)
    {
        SpuVoiceAttr current = *attributes;
        if (!single && !(current.voice & (1u << voice)))
            continue;
        current.voice = 1u << voice;
        SpuSetVoiceAttr(&current);
    }
    (void)deferred;
    return 0;
}

static uint32 ss_get_sequence_volume(sint16 handle, uint16 *left, uint16 *right)
{
    return spu_sequence_vm_get_sequence_volume(&spu_sequence_scheduler, handle, left, right);
}

static uint32 ss_set_sequence_volume(sint16 handle, sint16 left, sint16 right, sint16 mode)
{
    return spu_sequence_vm_set_sequence_volume(&spu_sequence_scheduler, handle, left, right, mode);
}

void _SsSndCrescendo(sint16 sequence, sint16 separation)
{
    spu_sequence_scheduler_crescendo(&spu_sequence_scheduler, sequence, separation, ss_get_sequence_volume, ss_set_sequence_volume);
}

void _SsSndDecrescendo(sint16 sequence, sint16 separation)
{
    spu_sequence_scheduler_decrescendo(&spu_sequence_scheduler, sequence, separation, ss_get_sequence_volume, ss_set_sequence_volume);
}

void _SsSndTempo(sint16 sequence, sint16 separation)
{
    spu_sequence_scheduler_tempo_ramp(&spu_sequence_scheduler, sequence, separation);
}

void _SsSndPause(sint16 sequence, sint16 separation)
{
    spu_sequence_scheduler_pause(&spu_sequence_scheduler, sequence, separation, spu_sequence_vm_sequence_key_off);
}

void _SsSndReplay(sint16 sequence, sint16 separation)
{
    spu_sequence_scheduler_replay_mode(&spu_sequence_scheduler, sequence, separation);
}

void SsSetTableSize(SpuSequenceSchedulerTrack *table, sint16 sequences, sint16 separations)
{
    spu_sequence_scheduler_set_table(&spu_sequence_scheduler, table, sequences, separations);
}

uint32 spu_sequence_guest_set_table(const SpuSequenceGuestTableBinding *binding, uint32 workspace, sint16 sequences, sint16 separations)
{
    uint32 sequence, separation, offset, slot, record, result;
    if (!binding)
        abort();
    w_u16(binding->sequences, (uint16)sequences);
    w_u16(binding->separations, (uint16)separations);
    offset = 0;
    for (sequence = 0; (sint32)sequence < sequences; ++sequence)
    {
        w_u32(binding->table + 4u * sequence, workspace + 176u * offset);
        offset += (uint32)(sint32)separations;
    }
    for (sint32 reserved = sequences; reserved < 32; ++reserved)
        w_u32(binding->opened_mask, r_u32(binding->opened_mask) | (1u << ((uint32)reserved & 31u)));
    result = (uint32)(sint32)r_s16(binding->sequences);
    for (sequence = 0; (sint32)sequence < r_s16(binding->sequences); ++sequence)
    {
        slot = binding->table + 4u * sequence;
        offset = 0;
        for (separation = 0; (sint32)separation < r_s16(binding->separations); ++separation)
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
            w_u16(r_u32(slot) + offset + 88u, 127u);
            w_u16(r_u32(slot) + offset + 90u, 127u);
            w_u16(r_u32(slot) + offset + 92u, 127u);
            record = r_u32(slot) + offset;
            offset += 176u;
            result = (sint32)(separation + 1u) < r_s16(binding->separations);
            w_u16(record + 94u, 127u);
        }
        result = (sint32)(sequence + 1u) < r_s16(binding->sequences);
    }
    return result;
}

void _SsVmSeqKeyOff(sint16 sequence)
{
    spu_sequence_vm_sequence_key_off(sequence);
}
