#ifndef PSX_H
#define PSX_H

/* Portable PsyQ compatibility surface. The selected xport platform backend
 * supplies the window, input, timer, audio output and file services. */

#include "xport.h"
#include "psx_press.h"

/* Represent recovered MIPS BREAK instructions without a callable SDK symbol */
#if defined(_MSC_VER)
    #define trap(code) ((void)(code), __debugbreak())
#else
    #define trap(code) ((void)(code), __builtin_trap())
#endif

#if defined(__cplusplus)
extern "C"
{
#endif

    /* Access shared guest memory through stable debugger symbols */
    uint8 r_u8(uint32 address);
    uint16 r_u16(uint32 address);
    uint32 r_u32(uint32 address);
    /* Return the aligned word and observe the active LWL/LWR byte lanes */
    uint32 r_masked_u32(uint32 address, uint32 byte_mask);
    sint8 r_s8(uint32 address);
    sint16 r_s16(uint32 address);
    sint32 r_s32(uint32 address);
    sint32(w_u8)(uint32 address, uint32 value);
    sint32(w_u16)(uint32 address, uint32 value);
    sint32(w_u32)(uint32 address, uint32 value);
    sint32(w_masked_u32)(uint32 address, uint32 value, uint32 byte_mask);

/* Use the PsyQ name instead of the Windows API macro */
#ifdef OpenEvent
    #undef OpenEvent
#endif
    /* Synchronous digital PAD serial transport */
    sint32 psx_pad_serial_transfer(uint32 owner, sint32 value, uint32 port, uint32 skip_initial, sint32 timeout_error);
    uint32 psx_pad_serial_read(uint32 port);
    uint32 psx_pad_serial_ready(uint32 port);
    uint32 psx_pad_serial_release_ack(uint32 port);
    typedef uint32 (*PsxPadOwnerCallback)(uint32 owner);

    typedef struct
    {
        uint32 target;
        PsxPadOwnerCallback callback;
    } PsxPadCallbackBinding;

    void psx_pad_bind_callbacks(const PsxPadCallbackBinding *bindings, uint32 count);
    uint32 psx_pad_owner_cleanup(uint32 owner);
    uint32 psx_pad_owner_begin(uint32 owner, uint32 cleanup_target);
    void psx_pad_prepare_actuators(uint32 owner, uint32 budget);
    void psx_pad_bind_owner_packets(uint32 owner0, uint32 owner1, uint32 cleanup_callback, uint32 delay_cache, uint32 multitap_enable, uint32 actuator_budget);
    void psx_pad_bind_main_mode_commands(uint32 send_target, uint32 receive_target);

    typedef struct
    {
        uint32 descriptors, error, invalid_seek_text;
    } PSX_BIOS_FILE_GUEST_BINDING;

    sint32 psx_bios_bind_file_guest(const PSX_BIOS_FILE_GUEST_BINDING *binding);
    sint32 lseekPSX(sint32 descriptor, sint32 offset, uint32 origin);
    sint32 openPSX(const char *path, uint32 mode);
    sint32 readPSX(sint32 descriptor, void *destination, uint32 length);
    sint32 writePSX(sint32 fd, const void *src, uint32 length);

    sint32 closePSX(sint32 descriptor);
    sint32 erase(const char *path);
    sint32 format(const char *path);

    void gte_write_h(uint16 h);
    uint16 gte_read_h(void);
    void xport_missing_pad_cleanup_callback(uint32 target, uint32 owner);
    void xport_missing_guest_sprintf_format(char *destination, uint32 format_address);
    uint32 xport_missing_pad_owner_callback(uint32 target, uint32 owner);
    uint32 bzeroPSX(uint32 destination, uint32 length);
    uint32 SysEnqIntRP(uint32 priority, uint32 node);
    uint32 ChangeClearRCnt(uint32 counter, uint32 mode);
    uint32 xport_missing_cd_sync_guest_callback(uint32 guest_callback);
    uint32 _SpuDataCallback(uint32 guest_callback);
#if defined(__cplusplus)
    extern "C"
    {
#endif
        uint32 xport_guest_buffer_address(void *host_buffer, size_t bytes);
#if defined(__cplusplus)
    }
#endif
    uint32 ChangeClearPAD(uint32 mode);
    sint32 CdReset(sint32 mode);
    sint32 CdControlBPSX(uint8 command, uint8 *parameter, uint8 *result);
    sint32 StopRCnt(uint32 counter, uint32 control_slot, uint32 mask_table);
    sint32 psx_root_counter_stop(uint32 counter);
    sint32 StopCallback(void);
    sint32 Exec(uint32 guest_header, uint32 argc, uint32 argv);
    sint32 randPSX(void);
    sint32 psyq_rand_next(uint32 *seed);
    sint32 __ltdf2(double left, double right);
    extern sint32 math_errno, math_err_point;
    sint32 _err_math(sint32 error, sint32 point);
    float __floatsisf(sint32 value);
    sint32 __fixsfsi(float value);
    float __divsf3(float numerator, float denominator);
    double __extendsfdf2(float value);
    sint32 __fixdfsi(double value);
    double __floatsidf(sint32 value);
    /* Explicit soft-float carriers avoid x87 quieting of signaling NaNs */
    uint32 psx_float_bits(float value);
    float psx_float_value(uint32 bits);
    uint32 __mulsf3PSX(uint32 left, uint32 right);
    uint64 psx_double_bits(double value);
    double psx_double_value(uint64 bits);
    sint32 __gtdf2PSX(uint64 left, uint64 right);
    uint64 __adddf3PSX(uint64 left, uint64 right);
    uint64 __muldf3PSX(uint64 left, uint64 right);
    uint64 __divdf3PSX(uint64 left, uint64 right);
    uint64 __divdi3PSX(uint64 dividend, uint64 divisor);
    uint64 __udivmoddi4PSX(uint64 dividend, uint64 divisor, uint64 *remainder);
    float __truncdfsf2(double value);
    void qsortPSX(void *base, size_t count, size_t size, int (*compare)(const void *, const void *));
    uint32 sprintfPSX(uint32 destination, uint32 format, uint32 value);
    sint32 OpenEventPSX(uint32 event_class, uint32 specification, uint32 mode, uint32 guest_callback);
    sint32 EnableEventPSX(uint32 handle);
    sint32 DisableEventPSX(uint32 handle);
    sint32 CloseEventPSX(uint32 handle);
    uint32 psx_bios_init_kernel_heap(uint32 base, uint32 bytes);
    uint32 psx_bios_kernel_malloc(uint32 bytes);
    sint32 psx_bios_init_interrupt_queues(void);
    uint32 psx_bios_init_rcnt(uint32 priority);
    uint32 psx_bios_init_default_interrupts(uint32 priority);
    uint32 psx_bios_enqueue_timer_vblank(uint32 priority);
    uint32 psx_bios_reset_entry_interrupt(void);
    uint32 psx_bios_init_user_heap(uint32 base, uint32 bytes);
    uint32 mallocPSX(uint32 bytes);
    void freePSX(uint32 address);
    uint32 InitPAD(uint32 buffer0, uint32 size0, uint32 buffer1, uint32 size1);
    uint32 InitPADNative(uint8 *buffer0, uint32 size0, uint8 *buffer1, uint32 size1);
    uint32 StartPAD(void);
    void StopPAD(void);
    void EnablePAD(void);
    void DisablePAD(void);
    uint32 PAD_init2(uint32 type, uint32 destination);
    uint32 PAD_dr(void);
    uint32 ChangeClearPAD(uint32 mode);
    uint32 ReadInitPadFlag(void);
    uint32 xport_bios_init_card(uint32 mode);
    void psx_bios_bind_card_irq_initializer(void (*initializer)(void));
    uint32 xport_bios_start_card(void);
    uint32 xport_bios_stop_card(void);
    uint32 xport_bios_stop_pad(void);
    uint32 GetC0Table(void);
    uint32 GetB0Table(void);

    typedef struct PsxCardSdkBinding
    {
        uint32 init_pad_flag;
        uint32 saved_return;
        uint32 copy_source;
        uint32 first_source;
        uint32 second_source;
        uint32 first_return;
        uint32 second_return;
        uint32 clear_return;
        uint32 clear_add_pc;
    } PsxCardSdkBinding;

    void psx_bios_bind_card_sdk(const PsxCardSdkBinding *binding);
    void InitCARD(sint32 mode);
    void StartCARD(void);
    void psx_bios_bind_card_stop(void (*restore)(uint32), uint32 return_continuation);
    uint32 StopCARD(void);
    void xport_mips_overflow_exception(uint32 pc);
    uint32 VSyncCallbackPSX(uint32 guest_callback);
    uint32 ResetCallbackPSX(void);

    sint32 xport_bios_enter_critical(void);
    void xport_bios_exit_critical(void);
    void psx_bios_bind_card_patches(uint32 copy_source, uint32 first_source, uint32 second_source, uint32 first_destination, uint32 second_destination);
    void *firstfile(const char *pattern, void *record);
    uint32 psx_bios_card_write_guest(uint32 channel, uint32 sector, uint32 buffer);
    uint32 psx_bios_card_load_guest(uint32 channel);
    uint32 psx_bios_card_read_guest(uint32 channel, uint32 sector, uint32 buffer);
    void psx_bios_card_poll(void);

    typedef struct PsxCardFormatGuestBinding
    {
        uint32 records;
        uint32 defects;
        uint32 sector_buffer;
    } PsxCardFormatGuestBinding;

    void psx_card_bind_format_guest(const PsxCardFormatGuestBinding *binding);
    sint32 _card_format(sint32 channel);
    void UnDeliverEvent(uint32 event_class, uint32 spec);

    typedef uint16 u_short;
    typedef uint8 u_char;
    typedef uint16 ushort;

    typedef struct PsxGteSnapshot PsxGteSnapshot;
    typedef struct PsxGteContext PsxGteContext;

#define PSX_DRAM_SIZE 0x200000u
#define PSX_CLOCK_EVENTS 32u

    typedef sint32 (*PsxBiosEventService)(void *context);
    typedef uint64 (*PsxRootClockSample)(void *context);

    typedef struct PsxBiosCardInfoLayout
    {
        uint32 requested, status, step, retry;
        uint32 channel, buffer, handler, sector, info_handler;
    } PsxBiosCardInfoLayout;

    typedef sint32 (*PsxClockEvent)(void *context, uint64 now);
    typedef sint32 (*PsxClockAdvance)(void *context, uint64 from, uint64 to);

    typedef struct PsxClockSlot
    {
        uint64 due;
        uint64 order;
        PsxClockEvent callback;
        void *context;
        uint32 active;
    } PsxClockSlot;

    typedef struct PsxClock
    {
        uint64 now;
        uint64 sequence;
        PsxClockSlot events[PSX_CLOCK_EVENTS];
        PsxClockAdvance advance;
        void *context;
        uint32 failed;
        uint32 running;
        uint32 advancing;
    } PsxClock;

    typedef sint32 (*PsxVBlankWait)(void *context);
    typedef sint32 (*PsxGuestCallback)(void *context, uint32 address);
    void psx_bios_bind_guest_callback_service(PsxGuestCallback dispatch, void *context);
    typedef sint32 (*PsxNativeExec)(void *context, uint32 entry, uint32 argc, uint32 argv);
    void psx_bios_bind_native_exec(PsxNativeExec dispatch, void *context);
    typedef sint32 (*PsxVsyncSample)(void *context, uint32 *counter, uint32 *gpu_status);

    typedef struct PsxIrqState
    {
        uint32 status;
        uint32 mask;
        uint32 lines;
    } PsxIrqState;

    typedef struct PsxDmaChannel
    {
        uint32 base, block, control, request;
    } PsxDmaChannel;

    typedef struct PsxDmaState
    {
        PsxDmaChannel channels[7];
        uint32 priority, interrupt, halt_ticks;
    } PsxDmaState;

    typedef sint32 (*PsxDmaTransfer)(void *context, uint32 channel);
    typedef sint32 (*PsxDmaHalt)(void *context, uint32 ticks);

    typedef struct PsxDmaScheduler
    {
        PsxClock *clock;
        PsxDmaState *dma;
        PsxIrqState *irq;
        PsxDmaTransfer transfer;
        void *context;
        uint64 scheduled_at;
        uint32 event_id, active, failed;
    } PsxDmaScheduler;

    typedef struct PsxCrtcState
    {
        uint32 pal;
        uint32 horizontal_total, horizontal_start, horizontal_end;
        uint32 vertical_total, vertical_start, vertical_end;
        uint32 dot_divider, dot_external;
        uint32 fractional_ticks, fractional_dot_ticks;
        uint32 scanline, scanline_tick;
    } PsxCrtcState;

    typedef struct PsxCrtcStep
    {
        uint32 dots, hblanks, vblanks;
        uint32 in_hblank, in_vblank, line_lsb;
    } PsxCrtcStep;

    typedef struct PsxVideoTiming
    {
        PsxCrtcState crtc;
        PsxIrqState irq;
        uint64 frame;
    } PsxVideoTiming;

    typedef struct PsxTimerState
    {
        uint32 counter[3];
        uint32 target[3];
        uint32 mode[3];
        uint32 div8_carry;
    } PsxTimerState;

    typedef struct
    {
        sint16 m[3][3];
        sint32 t[3];
    } MATRIX;

    extern const MATRIX psx_identity_matrix;
    extern const uint32 psx_identity_rotation_words[5];
    sint32 gte_matrix_near_identity(const MATRIX *matrix);

    typedef struct
    {
        float vx, vy, vz;
    } VECTORF;

    typedef struct
    {
        float m[3][3];
        float t[3];
    } MATRIXF;

#define RAD12 (6.28318530718f / 4096.0f)

    // Float transforms use radians and do not access GTE registers
    MATRIXF *IdentityMatrixf(MATRIXF *matrix);
    MATRIXF *RotMatrixf(const VECTORF *angles, MATRIXF *matrix);
    MATRIXF *RotMatrixYXZf(const VECTORF *angles, MATRIXF *matrix);
    MATRIXF *RotMatrixXf(float angle, MATRIXF *matrix);
    MATRIXF *RotMatrixYf(float angle, MATRIXF *matrix);
    MATRIXF *RotMatrixZf(float angle, MATRIXF *matrix);
    MATRIXF *MulMatrix0f(const MATRIXF *left, const MATRIXF *right, MATRIXF *dst);
    MATRIXF *MulMatrixf(MATRIXF *left, const MATRIXF *right);
    MATRIXF *MulMatrix2f(const MATRIXF *left, MATRIXF *right);
    MATRIXF *CompMatrixf(const MATRIXF *left, const MATRIXF *right, MATRIXF *dst);
    MATRIXF *TransposeMatrixf(const MATRIXF *src, MATRIXF *dst);
    MATRIXF *ScaleMatrixf(MATRIXF *matrix, const VECTORF *scale);
    MATRIXF *TransMatrixf(MATRIXF *matrix, const VECTORF *pos);
    VECTORF *ApplyMatrixf(const MATRIXF *matrix, const VECTORF *src, VECTORF *dst);
    VECTORF *RotTransf(const MATRIXF *matrix, const VECTORF *src, VECTORF *dst);
    float NormalizeVectorf(const VECTORF *src, VECTORF *dst);
    VECTORF *OuterProductf(const VECTORF *left, const VECTORF *right, VECTORF *dst);
    float NormalizeQuatf(const QUATF *src, QUATF *dst);
    QUATF *SlerpQuatf(const QUATF *previous, const QUATF *current, float fract, QUATF *dst);
    QUATF *MulQuatf(const QUATF *left, const QUATF *right, QUATF *dst);
    MATRIXF *QuatMatrixf(const QUATF *quat, MATRIXF *matrix);
    QUATF *MatrixQuatf(const MATRIXF *matrix, QUATF *quat);
    void ProjectVertexf(const VECTORF *src, float focal_x, float focal_y, float near_z, float far_z, float clip[4]);
    void RotTransPersf(const MATRIXF *matrix, const VECTORF *src, float focal_x, float focal_y, float near_z, float far_z, float clip[4]);

    struct PsxGteSnapshot
    {
        MATRIX rotation;
        MATRIX light;
        MATRIX color;
        sint32 translation[3];
        sint32 back_color[3];
        sint32 h;
        sint32 ofx;
        sint32 ofy;
        sint32 flag;
        sint32 sxy[3];
        uint32 sz[4];
        sint16 v0[3];
        sint32 mac[3];
        sint32 ir[3];
        sint32 far_color[3];
        sint32 mac0;
        sint32 ir0;
        sint16 v1[3];
        sint16 v2[3];
        uint32 rgbc;
        uint32 rgb[3];
        uint32 otz;
        sint32 zsf3;
        sint32 zsf4;
        sint32 dqa;
        sint32 dqb;
    };

    struct PsxGteContext
    {
        PsxGteSnapshot registers;
        uint32 lzcs, lzcr, res1;
        uint16 ofx_frac, ofy_frac;
    };

#include "xport_trace.h"

#if defined(__cplusplus)
    extern "C"
    {
#endif
        extern uint32 SCRATCHPAD[256];
        extern uint8 DRAM[PSX_DRAM_SIZE];

        typedef enum PsxFormatArgumentKind
        {
            PSX_FORMAT_SIGNED_WORD,
            PSX_FORMAT_UNSIGNED_WORD,
            PSX_FORMAT_POINTER_WORD,
            PSX_FORMAT_STRING_REFERENCE,
            PSX_FORMAT_COUNT16_REFERENCE,
            PSX_FORMAT_COUNT32_REFERENCE
        } PsxFormatArgumentKind;

        typedef struct PsxFormatArgument
        {
            uint32 value;
            XportMemoryRef reference;
        } PsxFormatArgument;

        typedef sint32 (*PsxFormatArgumentReader)(void *context, PsxFormatArgumentKind kind, PsxFormatArgument *argument);

        uint32 psx_format_arguments(XportMemoryRef destination, XportMemoryRef format, XportMemoryRef defaults, PsxFormatArgumentReader read_argument, void *context);
        uint32 psx_format_arguments_bounded(XportMemoryRef destination, uint32 capacity, XportMemoryRef format, XportMemoryRef defaults, PsxFormatArgumentReader read_argument, void *context);
        uint32 psx_format_arguments_count(XportMemoryRef format, XportMemoryRef defaults, PsxFormatArgumentReader read_argument, void *context);

/* PsyQ LIBETC offsets are 32-bit words in the single shared scratchpad */
#define getScratchAddr(offset) (&SCRATCHPAD[(uint32)(offset)])
        void psx_gte_snapshot(PsxGteSnapshot *snapshot);
        void psx_gte_save_context(PsxGteContext *context);
        void psx_gte_restore_context(const PsxGteContext *context);
        sint32 psx_gte_import_control_registers(const uint32 registers[32]);
        sint32 psx_bios_bind_events(uint32 address, uint32 bytes);
        sint32 psx_bios_events_failed(void);
        uint32 SysDeqIntRP(uint32 priority, uint32 node);
        sint32 OpenEventGuest(uint32 event_class, uint32 specification, uint32 mode, uint32 guest_callback);
        typedef sint32 (*PsxEventCallback)(void);
        sint32 OpenEvent(uint32 event_class, sint32 specification, sint32 mode, PsxEventCallback callback);
#if !defined(XPORT_NO_PSYQ_CRITICAL_SECTION)
        sint32 EnterCriticalSectionPSX(void);
        void ExitCriticalSection(void);
#endif
        sint32 EnableEvent(sint32 event_handle);
        sint32 DisableEvent(sint32 event_handle);
        sint32 CloseEvent(sint32 event_handle);
        sint32 CdStatus(void);
        sint32 CdMode(void);
        sint32 CdLastStreamCom(void);
        void *nextfile(void *record);
        sint32 TestEvent(sint32 event_handle);
        void DeliverEvent(uint32 event_class, uint32 spec);
        void psx_bios_bind_event_service(PsxBiosEventService service, void *context);
        sint32 psx_bios_bind_card_info(const PsxBiosCardInfoLayout *layout);
        sint32 psx_bios_card_info_failed(void);
        sint32 _card_info(sint32 channel);
        sint32 psx_bios_bind_card_read(uint32 read_handler, uint32 new_card_flag);
        sint32 _card_read(sint32 channel, sint32 sector, uint8 *buffer);
        void _new_card(void);
        uint32 _card_clear(uint32 channel);
        void psx_clock_init(PsxClock *clock, uint64 now, PsxClockAdvance advance, void *context);
        sint32 psx_clock_schedule(PsxClock *clock, uint32 id, uint64 due, PsxClockEvent callback, void *context);
        sint32 psx_clock_cancel(PsxClock *clock, uint32 id);
        sint32 psx_clock_run(PsxClock *clock, uint64 until, uint32 event_budget);
        void psx_vblank_bind(PsxVBlankWait wait, void *context, uint32 initial_count);
        void psx_vblank_signal(void);
        sint32 psx_wait_events(void);
        sint32 psx_callbacks_allowed(void);
        void psx_wait_bind_service(uint32 slot, void (*service)(void));
        void psx_wait_signal_service(uint32 slot);
        void psx_sync_callbacks(void);
        void psx_native_set_vblank_present(sint32 enabled);
        void psx_native_vblank_rebase(void);
        void psx_native_poll_events(void);
        sint32 psx_vblank_failed(void);
        sint32 psx_vblank_bind_host_counter(uint32 *counter);
        sint32 psx_vblank_bind_native_counter(uint32 counter);
        sint32 psx_vblank_bind_guest(uint32 counter, uint32 callbacks, PsxGuestCallback dispatch, void *context);
        sint32 psx_vsync_bind_sdk(uint32 last_counter, uint32 last_vblank, PsxVsyncSample sample, void *context, uint32 wait_budget);
        sint32 psx_vsync_resume_second_wait(uint32 target, uint32 entry_elapsed, uint32 saved_gpu_status);
        sint32 psx_irq_validate(const PsxIrqState *state);
        sint32 psx_irq_pending(const PsxIrqState *state);
        sint32 psx_irq_line(PsxIrqState *state, uint32 irq, uint32 high);
        sint32 psx_irq_write(PsxIrqState *state, uint32 offset, uint32 value);
        uint16 psx_irq_native_mask_exchange(uint16 mask);
        sint32 psx_irq_native_acknowledge(uint32 sources);
        sint32 psx_dma_validate(const PsxDmaState *state, const PsxIrqState *irq);
        sint32 psx_dma_write_interrupt(PsxDmaState *state, PsxIrqState *irq, uint32 value);
        sint32 psx_dma_complete(PsxDmaState *state, PsxIrqState *irq, uint32 channel);
        sint32 psx_dma_bus_error(PsxDmaState *state, PsxIrqState *irq, uint32 channel);
        sint32 psx_dma_trace_write(const PsxDmaState *state, uint32 channel, XportDeviceRegion source_region, uint32 source_offset, XportDeviceRegion destination_region, uint32 destination_offset, uint32 byte_count, uint32 byte_mask);
        sint32 psx_dma_ready(const PsxDmaState *state, uint32 channel, uint32 halted, uint32 ignore_halt);
        sint32 psx_dma_request(PsxDmaState *state, PsxIrqState *irq, uint32 channel, uint32 request, uint32 halted, PsxDmaTransfer transfer, void *context);
        sint32 psx_dma_write(PsxDmaState *state, PsxIrqState *irq, uint32 offset, uint32 value, uint32 halted, PsxDmaTransfer transfer, PsxDmaHalt halt, void *context);
        sint32 psx_dma_scheduler_init(PsxDmaScheduler *scheduler, PsxClock *clock, PsxDmaState *dma, PsxIrqState *irq, uint32 event_id, PsxDmaTransfer transfer, void *context);
        sint32 psx_dma_halt(PsxDmaScheduler *scheduler, uint32 ticks);
        sint32 psx_crtc_validate(const PsxCrtcState *state);
        sint32 psx_crtc_until_vblank(const PsxCrtcState *state, uint32 *cpu_ticks);
        sint32 psx_crtc_advance(PsxCrtcState *state, uint32 cpu_ticks, PsxCrtcStep *result);
        sint32 psx_video_timing_validate(const PsxVideoTiming *state);
        sint32 psx_video_timing_advance(PsxVideoTiming *state, uint32 cpu_ticks, PsxCrtcStep *result);
        sint32 psx_timers_import(const PsxTimerState *state);
        sint32 psx_root_counter_import_irq(const PsxIrqState *state, const uint8 fired[3]);
        void psx_timers_export(PsxTimerState *state);
        sint32 psx_timers_advance(uint32 cpu_ticks, uint32 dot_ticks, uint32 hblank_ticks);
        sint32 SetRCnt(uint32 counter, uint16 target, sint32 mode);
        sint32 ResetRCnt(uint32 counter);
#if defined(__cplusplus)
    }
#endif

/* Public PsyQ-compatible ABI. Game code includes only this file; it has no
 * dependency on an installed PsyQ SDK or on this project's game headers. */
#define ONE 4096

#define MODE_NTSC 0
#define MODE_PAL 1

#define SPU_OFF 0
#define SPU_ON 1
#define SPU_OFF_ENV_ON 2
#define SPU_ON_ENV_OFF 3

#define SPU_VOICE_VOLL (0x01u << 0)
#define SPU_VOICE_VOLR (0x01u << 1)
#define SPU_VOICE_VOLMODEL (0x01u << 2)
#define SPU_VOICE_VOLMODER (0x01u << 3)
#define SPU_VOICE_PITCH (0x01u << 4)
#define SPU_VOICE_NOTE (0x01u << 5)
#define SPU_VOICE_SAMPLE_NOTE (0x01u << 6)
#define SPU_VOICE_WDSA (0x01u << 7)
#define SPU_VOICE_ADSR_AMODE (0x01u << 8)
#define SPU_VOICE_ADSR_SMODE (0x01u << 9)
#define SPU_VOICE_ADSR_RMODE (0x01u << 10)
#define SPU_VOICE_ADSR_AR (0x01u << 11)
#define SPU_VOICE_ADSR_DR (0x01u << 12)
#define SPU_VOICE_ADSR_SR (0x01u << 13)
#define SPU_VOICE_ADSR_RR (0x01u << 14)
#define SPU_VOICE_ADSR_SL (0x01u << 15)
#define SPU_VOICE_LSAX (0x01u << 16)
#define SPU_VOICE_ADSR_ADSR1 (0x01u << 17)
#define SPU_VOICE_ADSR_ADSR2 (0x01u << 18)

#define SPU_COMMON_MVOLL (0x01u << 0)
#define SPU_COMMON_MVOLR (0x01u << 1)
#define SPU_COMMON_MVOLMODEL (0x01u << 2)
#define SPU_COMMON_MVOLMODER (0x01u << 3)
#define SPU_COMMON_CDVOLL (0x01u << 6)
#define SPU_COMMON_CDVOLR (0x01u << 7)
#define SPU_COMMON_CDREV (0x01u << 8)
#define SPU_COMMON_CDMIX (0x01u << 9)

#define SPU_REV_MODE (0x01u << 0)
#define SPU_REV_DEPTHL (0x01u << 1)
#define SPU_REV_DEPTHR (0x01u << 2)
#define SPU_REV_DELAYTIME (0x01u << 3)
#define SPU_REV_FEEDBACK (0x01u << 4)

#define SPU_ALLCH 0x00ffffffu
#define SPU_KEYCH(voice) (1u << (voice))

#define SS_TICK60 1
#define SS_SERIAL_A 0
#define SS_SERIAL_B 1
#define SS_WAIT_COMPLETED 1

#define CdlModeRept 0x04
#define CdlModeDA 0x01
#define CdlPlay 0x03
#define CdlStop 0x08
#define CdlPause 0x09
#define CdlMute 0x0b
#define CdlDemute 0x0c
#define CdlGetlocP 0x11
#define CdlSetmode 0x0e
#define CdlSeekL 0x15

#define CdlNoIntr 0x00
#define CdlDataReady 0x01
#define CdlComplete 0x02
#define CdlAcknowledge 0x03
#define CdlDataEnd 0x04
#define CdlDiskError 0x05

    typedef void (*CdlCB)(uint8 status, uint8 *result);

    typedef struct
    {
        uint8 minute;
        uint8 second;
        uint8 sector;
        uint8 track;
    } CdlLOC;

    typedef struct CdlFILE
    {
        CdlLOC pos;
        uint32 size;
        char name[16];
    } CdlFILE;

    CdlFILE *CdSearchFile(CdlFILE *result, const char *path);

    typedef struct
    {
        uint8 val0;
        uint8 val1;
        uint8 val2;
        uint8 val3;
    } CdlATV;

    typedef struct
    {
        sint32 vx;
        sint32 vy;
        sint32 vz;
        sint32 pad;
    } VECTOR;

    typedef struct
    {
        sint16 vx;
        sint16 vy;
        sint16 vz;
        sint16 pad;
    } SVECTOR;

    typedef struct
    {
        uint8 r;
        uint8 g;
        uint8 b;
        uint8 cd;
    } CVECTOR;

    typedef struct
    {
        sint16 left;
        sint16 right;
    } SpuVolume;

    typedef struct
    {
        uint32 voice;
        uint32 mask;
        SpuVolume volume;
        SpuVolume volmode;
        SpuVolume volumex;
        uint16 pitch;
        uint16 note;
        uint16 sample_note;
        sint16 envx;
        uint32 addr;
        uint32 loop_addr;
        sint32 a_mode;
        sint32 s_mode;
        sint32 r_mode;
        uint16 ar;
        uint16 dr;
        uint16 sr;
        uint16 rr;
        uint16 sl;
        uint16 adsr1;
        uint16 adsr2;
    } SpuVoiceAttr;

    typedef struct
    {
        SpuVolume volume;
        sint32 reverb;
        sint32 mix;
    } SpuExtAttr;

    typedef struct
    {
        uint32 mask;
        SpuVolume mvol;
        SpuVolume mvolmode;
        SpuVolume mvolx;
        SpuExtAttr cd;
        SpuExtAttr ext;
    } SpuCommonAttr;

    typedef struct
    {
        uint32 mask;
        sint32 mode;
        SpuVolume depth;
        sint32 delay;
        sint32 feedback;
    } SpuReverbAttr;

    typedef struct
    {
        sint16 vx;
        sint16 vy;
    } DVECTOR;

    struct PSX_RECT
    {
        sint16 x;
        sint16 y;
        sint16 w;
        sint16 h;
    };

    typedef struct
    {
        SVECTOR v;
        uint8 uv[2];
        uint16 pad;
        CVECTOR c;
        DVECTOR sxy;
        uint32 sz;
    } RVECTOR;

    typedef struct
    {
        RVECTOR r01;
        RVECTOR r12;
        RVECTOR r20;
        RVECTOR *r0;
        RVECTOR *r1;
        RVECTOR *r2;
        uint32 *rtn;
    } CRVECTOR3;

    typedef struct
    {
        RVECTOR r01;
        RVECTOR r02;
        RVECTOR r31;
        RVECTOR r32;
        RVECTOR rc;
        RVECTOR *r0;
        RVECTOR *r1;
        RVECTOR *r2;
        RVECTOR *r3;
        uint32 *rtn;
    } CRVECTOR4;

    typedef struct
    {
        uint32 tag;
        uint32 code[15];
    } DR_ENV;

    typedef struct
    {
        PSX_RECT clip;
        sint16 ofs[2];
        PSX_RECT tw;
        uint16 tpage;
        uint8 dtd;
        uint8 dfe;
        uint8 isbg;
        uint8 r0;
        uint8 g0;
        uint8 b0;
        DR_ENV dr_env;
    } DRAWENV;

    typedef struct
    {
        PSX_RECT disp;
        PSX_RECT screen;
        uint8 isinter;
        uint8 isrgb24;
        uint8 pad0;
        uint8 pad1;
    } DISPENV;

    typedef union
    {
        uint32 rgbc;

        struct
        {
            uint8 r, g, b, code;
        };
    } RGBC;

    typedef struct
    {
        uint32 addr : 24;
        uint32 len : 8;
        RGBC rgbc;
    } P_TAG;

    // Packed GPU coordinate word
    typedef union
    {
        uint32 xy;

        struct
        {
            sint16 x, y;
        };
    } XY;

    typedef struct
    {
        RGBC rgbc;
        XY xy;
    } POINT_C;

    typedef union
    {
        uint16 uv;

        struct
        {
            uint8 u, v;
        };
    } UV;

    typedef struct
    {
        XY xy;

        union
        {
            struct
            {
                UV uv;
                uint16 attr;
            };

            uint32 uv_attr;
        };
    } POINT_T;

    typedef struct
    {
        RGBC rgbc;
        XY xy;

        union
        {
            struct
            {
                UV uv;
                uint16 attr;
            };

            uint32 uv_attr;
        };
    } POINT_CT;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        XY p[3];
    } POLY_F3;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        XY p[4];
    } POLY_F4;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        POINT_T p[3];
    } POLY_FT3;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        POINT_T p[4];
    } POLY_FT4;

    typedef struct
    {
        uint32 tag;
        POINT_C p[3];
    } POLY_G3;

    typedef struct
    {
        uint32 tag;
        POINT_C p[4];
    } POLY_G4;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        XY p[2];
    } LINE_F2;

    typedef struct
    {
        uint32 tag;
        POINT_C p[2];
    } LINE_G2;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        XY p[3];
        uint32 pad;
    } LINE_F3;

    typedef struct
    {
        uint32 tag;
        POINT_C p[3];
        uint32 pad;
    } LINE_G3;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        XY p[4];
        uint32 pad;
    } LINE_F4;

    typedef struct
    {
        uint32 tag;
        POINT_C p[4];
        uint32 pad;
    } LINE_G4;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        XY p[5];
        uint32 pad;
    } LINE_F5;

    typedef struct
    {
        uint32 tag;
        POINT_C p[5];
        uint32 pad;
    } LINE_G5;

    typedef struct
    {
        uint32 tag;
        POINT_CT p[3];
    } POLY_GT3;

    typedef struct
    {
        uint32 tag;
        POINT_CT p[4];
    } POLY_GT4;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        POINT_T p[1];
        sint16 w, h;
    } SPRT;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        POINT_T p[1];
    } SPRT_16;

    typedef SPRT_16 SPRT_8;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        XY p[1];

        union
        {
            struct
            {
                sint16 w, h;
            };

            uint32 wh;
        };
    } TILE;

    typedef struct
    {
        uint32 tag;
        RGBC rgbc;
        XY p[1];
    } TILE_16;

    typedef TILE_16 TILE_8;
    typedef TILE_16 TILE_1;

    typedef struct
    {
        uint32 tag;
        uint32 code[2];
    } DR_MODE;

    typedef DR_MODE DR_TWIN;
    typedef DR_MODE DR_AREA;
    typedef DR_MODE DR_OFFSET;

    typedef struct
    {
        uint32 tag;
        uint32 code[5];
    } DR_MOVE;

    typedef struct
    {
        uint32 tag;
        uint32 code[3];
        uint32 p[13];
    } DR_LOAD;

    typedef struct
    {
        uint32 tag;
        uint32 code[1];
    } DR_TPAGE;

    typedef DR_MODE DR_STP;

#define setVector(vector, _x, _y, _z) (((vector)->vx = (sint16)(_x)), ((vector)->vy = (sint16)(_y)), ((vector)->vz = (sint16)(_z)))
#define setRECT(rect, _x, _y, width, height) (((rect)->x = (sint16)(_x)), ((rect)->y = (sint16)(_y)), ((rect)->w = (sint16)(width)), ((rect)->h = (sint16)(height)))
#define setRGB0(packet, red, green, blue) (xport_store_u8((uint8 *)(packet) + 4u, (red)), xport_store_u8((uint8 *)(packet) + 4u + 1u, (green)), xport_store_u8((uint8 *)(packet) + 4u + 2u, (blue)))
#define setRGB1(packet, red, green, blue) (xport_store_u8(&(packet)->p[1].rgbc.r, (red)), xport_store_u8(&(packet)->p[1].rgbc.g, (green)), xport_store_u8(&(packet)->p[1].rgbc.b, (blue)))
#define setRGB2(packet, red, green, blue) (xport_store_u8(&(packet)->p[2].rgbc.r, (red)), xport_store_u8(&(packet)->p[2].rgbc.g, (green)), xport_store_u8(&(packet)->p[2].rgbc.b, (blue)))
#define setRGB3(packet, red, green, blue) (xport_store_u8(&(packet)->p[3].rgbc.r, (red)), xport_store_u8(&(packet)->p[3].rgbc.g, (green)), xport_store_u8(&(packet)->p[3].rgbc.b, (blue)))
#define setXY0(packet, _x0, _y0) ((((XY *)&(packet)->p[0])->x = (sint16)(_x0)), (((XY *)&(packet)->p[0])->y = (sint16)(_y0)))
#define setXY2(packet, _x0, _y0, _x1, _y1) ((((XY *)&(packet)->p[0])->x = (sint16)(_x0)), (((XY *)&(packet)->p[0])->y = (sint16)(_y0)), (((XY *)&(packet)->p[1])->x = (sint16)(_x1)), (((XY *)&(packet)->p[1])->y = (sint16)(_y1)))
#define setXY3(packet, _x0, _y0, _x1, _y1, _x2, _y2) ((((XY *)&(packet)->p[0])->x = (sint16)(_x0)), (((XY *)&(packet)->p[0])->y = (sint16)(_y0)), (((XY *)&(packet)->p[1])->x = (sint16)(_x1)), (((XY *)&(packet)->p[1])->y = (sint16)(_y1)), (((XY *)&(packet)->p[2])->x = (sint16)(_x2)), (((XY *)&(packet)->p[2])->y = (sint16)(_y2)))
#define setXY4(packet, _x0, _y0, _x1, _y1, _x2, _y2, _x3, _y3) ((((XY *)&(packet)->p[0])->x = (sint16)(_x0)), (((XY *)&(packet)->p[0])->y = (sint16)(_y0)), (((XY *)&(packet)->p[1])->x = (sint16)(_x1)), (((XY *)&(packet)->p[1])->y = (sint16)(_y1)), (((XY *)&(packet)->p[2])->x = (sint16)(_x2)), (((XY *)&(packet)->p[2])->y = (sint16)(_y2)), (((XY *)&(packet)->p[3])->x = (sint16)(_x3)), (((XY *)&(packet)->p[3])->y = (sint16)(_y3)))
#define setWH(packet, width, height) (((packet)->w = (sint16)(width)), ((packet)->h = (sint16)(height)))
#define setUV0(packet, _u0, _v0) (xport_store_u8(&(packet)->p[0].uv.u, (_u0)), xport_store_u8(&(packet)->p[0].uv.v, (_v0)))
#define setUV3(packet, _u0, _v0, _u1, _v1, _u2, _v2) (xport_store_u8(&(packet)->p[0].uv.u, (_u0)), xport_store_u8(&(packet)->p[0].uv.v, (_v0)), xport_store_u8(&(packet)->p[1].uv.u, (_u1)), xport_store_u8(&(packet)->p[1].uv.v, (_v1)), xport_store_u8(&(packet)->p[2].uv.u, (_u2)), xport_store_u8(&(packet)->p[2].uv.v, (_v2)))
#define setUV4(packet, _u0, _v0, _u1, _v1, _u2, _v2, _u3, _v3) (xport_store_u8(&(packet)->p[0].uv.u, (_u0)), xport_store_u8(&(packet)->p[0].uv.v, (_v0)), xport_store_u8(&(packet)->p[1].uv.u, (_u1)), xport_store_u8(&(packet)->p[1].uv.v, (_v1)), xport_store_u8(&(packet)->p[2].uv.u, (_u2)), xport_store_u8(&(packet)->p[2].uv.v, (_v2)), xport_store_u8(&(packet)->p[3].uv.u, (_u3)), xport_store_u8(&(packet)->p[3].uv.v, (_v3)))
#define setlen(packet, length) xport_store_u8((uint8 *)(packet) + 3u, (length))
    uint32 gpu_packet_link(uintptr_t address);
#if defined(XPORT_REGISTERED_GPU_PACKETS) && defined(__cplusplus)
    extern "C++"
    {
        template <class T>
        static inline uint32 xport_gpu_tag_link(T *packet)
        {
            return gpu_packet_link((uintptr_t)packet);
        }

        static inline uint32 xport_gpu_tag_link(uintptr_t link)
        {
            return (uint32)link & 0x00ffffffu;
        }
    }
    #define setaddr(packet, address) (((P_TAG *)(packet))->addr = xport_gpu_tag_link(address))
#elif defined(AP_X64)
    #define setaddr(packet, address) (((P_TAG *)(packet))->addr = gpu_packet_link((uintptr_t)(address)))
#else
    #define setaddr(packet, address) (((P_TAG *)(packet))->addr = (uint32)(intptr)(address) & 0x00ffffffu)
#endif
#define setcode(packet, command) xport_store_u8(&((P_TAG *)(packet))->rgbc.code, (command))
#define getlen(packet) xport_load_u8((const uint8 *)(packet) + 3u)
#define getaddr(packet) (((const P_TAG *)(packet))->addr)
#define getcode(packet) xport_load_u8(&((P_TAG *)(packet))->rgbc.code)
#define nextPrim(packet) ((void *)(intptr)(getaddr(packet) | 0x80000000UL))
#define isendprim(packet) (getaddr(packet) == 0xffffffUL)
#define addPrim(ot, packet) (setaddr(packet, getaddr(ot)), setaddr(ot, packet))
#define addPrims(ot, first, last) (setaddr(last, getaddr(ot)), setaddr(ot, first))
#define termPrim(packet) setaddr(packet, 0xffffffffUL)
#define setSemiTrans(packet, enabled) ((enabled) ? setcode(packet, getcode(packet) | 2) : setcode(packet, getcode(packet) & ~2))
#define setShadeTex(packet, raw_texture) ((raw_texture) ? setcode(packet, getcode(packet) | 1) : setcode(packet, getcode(packet) & ~1))
#define getTPage(depth, abr, x, y) ((((depth) & 3) << 7) | (((abr) & 3) << 5) | (((y) & 0x100) >> 4) | (((x) & 0x3ff) >> 6) | (((y) & 0x200) << 2))
#define getClut(x, y) (((y) << 6) | (((x) >> 4) & 0x3f))
#define setTPage(packet, depth, abr, x, y) ((packet)->p[1].attr = getTPage(depth, abr, x, y))
#define setClut(packet, x, y) ((packet)->p[0].attr = getClut(x, y))
#define psx_draw_mode(dfe, dtd, tpage) (0xe1000000UL | ((dtd) ? 0x0200UL : 0) | ((dfe) ? 0x0400UL : 0) | ((tpage) & 0x9ff))
#define psx_texture_window(texture_window) ((texture_window) ? (0xe2000000UL | (((texture_window)->y & 0xff) >> 3 << 15) | (((texture_window)->x & 0xff) >> 3 << 10) | ((~((texture_window)->h - 1) & 0xff) >> 3 << 5) | ((~((texture_window)->w - 1) & 0xff) >> 3)) : 0)
#define setDrawMode1(packet, dfe, dtd, tpage) (setlen(packet, 1), (((DR_MODE *)(packet))->code[0] = psx_draw_mode(dfe, dtd, tpage)))
#define setDrawMode(packet, dfe, dtd, tpage, texture_window) (setlen(packet, 2), (((DR_MODE *)(packet))->code[0] = psx_draw_mode(dfe, dtd, tpage)), (((DR_MODE *)(packet))->code[1] = psx_texture_window((PSX_RECT *)(texture_window))))
#define setTexWindow(packet, texture_window) (setlen(packet, 2), (((DR_TWIN *)(packet))->code[0] = psx_texture_window((PSX_RECT *)(texture_window))), (((DR_TWIN *)(packet))->code[1] = 0))
#define setLineF2(line) (setlen(line, 3), setcode(line, 0x40))
#define setLineG2(line) (setlen(line, 4), setcode(line, 0x50))
#define setLineF3(line) (setlen(line, 5), setcode(line, 0x48), (line)->pad = 0x55555555u)
#define setLineG3(line) (setlen(line, 7), setcode(line, 0x58), (line)->pad = 0x55555555u, (line)->p[2].rgbc.code = 0)
#define setLineF4(line) (setlen(line, 6), setcode(line, 0x4c), (line)->pad = 0x55555555u)
#define setLineG4(line) (setlen(line, 9), setcode(line, 0x5c), (line)->pad = 0x55555555u, (line)->p[2].rgbc.code = 0, (line)->p[3].rgbc.code = 0)
#define setLineF5(line) (setlen(line, 7), setcode(line, 0x4c), (line)->pad = 0x55555555u)
#define setLineG5(line) (setlen(line, 11), setcode(line, 0x5c), (line)->pad = 0x55555555u, (line)->p[2].rgbc.code = 0, (line)->p[3].rgbc.code = 0, (line)->p[4].rgbc.code = 0)

#define setPolyF3(packet) (setlen(packet, 4), setcode(packet, 0x20))
#define setPolyFT3(packet) (setlen(packet, 7), setcode(packet, 0x24))
#define setPolyG3(packet) (setlen(packet, 6), setcode(packet, 0x30))
#define setPolyGT3(packet) (setlen(packet, 9), setcode(packet, 0x34))
#define setPolyF4(packet) (setlen(packet, 5), setcode(packet, 0x28))
#define setPolyFT4(packet) (setlen(packet, 9), setcode(packet, 0x2c))
#define setPolyG4(packet) (setlen(packet, 8), setcode(packet, 0x38))
#define setPolyGT4(packet) (setlen(packet, 12), setcode(packet, 0x3c))
#define setSprt8(packet) (setlen(packet, 3), setcode(packet, 0x74))
#define setSprt16(packet) (setlen(packet, 3), setcode(packet, 0x7c))
#define setSprt(packet) (setlen(packet, 4), setcode(packet, 0x64))
#define setTile1(packet) (setlen(packet, 2), setcode(packet, 0x68))
#define setTile8(packet) (setlen(packet, 2), setcode(packet, 0x70))
#define setTile16(packet) (setlen(packet, 2), setcode(packet, 0x78))
#define setTile(packet) (setlen(packet, 3), setcode(packet, 0x60))

/* PsyQ declares these primitive initializers as macros. Keep the familiar
 * uppercase spellings used by reconstructed game code without adding wrapper
 * functions or another packet-initialization semantic. */
#define SetDrawMode(packet, dfe, dtd, tpage, texture_window) setDrawMode(packet, dfe, dtd, tpage, texture_window)
#define SetDrawMode1(packet, dfe, dtd, tpage) setDrawMode1(packet, dfe, dtd, tpage)
#define SetPolyF3(packet) setPolyF3(packet)
#define SetPolyF4(packet) setPolyF4(packet)
#define SetPolyFT3(packet) setPolyFT3(packet)
#define SetPolyFT4(packet) setPolyFT4(packet)
#define SetPolyG3(packet) setPolyG3(packet)
#define SetPolyG4(packet) setPolyG4(packet)
#define SetPolyGT3(packet) setPolyGT3(packet)
#define SetPolyGT4(packet) setPolyGT4(packet)
#define SetSemiTrans(packet, enabled) setSemiTrans(packet, enabled)
#define SetShadeTex(packet, raw_texture) setShadeTex(packet, raw_texture)
#define SetSprt(packet) setSprt(packet)
#define SetSprt16(packet) setSprt16(packet)
#define SetSprt8(packet) setSprt8(packet)
#define SetTexWindow(packet, texture_window) setTexWindow(packet, texture_window)
#define SetTile(packet) setTile(packet)
#define SetTile1(packet) setTile1(packet)
#define SetTile16(packet) setTile16(packet)
#define SetTile8(packet) setTile8(packet)

#if defined(__cplusplus)
    extern "C"
    {
#endif

        void AddPrim(void *ot, void *prim);
        void AddPrims(void *ot, void *first, void *last);
        VECTOR *ApplyMatrix(MATRIX *matrix, SVECTOR *input, VECTOR *output);
        VECTOR *ApplyMatrixLV(MATRIX *matrix, VECTOR *input, VECTOR *output);
        VECTOR *ApplyTransposeMatrixLV(MATRIX *matrix, VECTOR *input, VECTOR *output);
        VECTOR *ApplyRotMatrix(SVECTOR *input, VECTOR *output);
        VECTOR *ApplyRotMatrixLV(const VECTOR *source, VECTOR *destination);
        uint32 ApplyRotMatrixLVPSX(uint32 source, uint32 destination);
        MATRIX *MulRotMatrix(MATRIX *matrix);
        MATRIX *MulRotMatrix0(const MATRIX *source, MATRIX *destination);
        uint32 MulRotMatrixPSX(uint32 matrix);
        uint32 MulRotMatrix0PSX(uint32 source, uint32 destination);
        SVECTOR *ApplyMatrixSV(MATRIX *matrix, SVECTOR *input, SVECTOR *output);
        sint32 AverageZ3(sint32 z0, sint32 z1, sint32 z2);
        sint32 AverageZ4(sint32 z0, sint32 z1, sint32 z2, sint32 z3);
        sint32 ClearImage(PSX_RECT *rectangle, uint8 red, uint8 green, uint8 blue);
        sint32 ClearImage2(PSX_RECT *rectangle, uint8 red, uint8 green, uint8 blue);
        uint32 *ClearOTag(uint32 *ot, sint32 count);
        uint32 ClearOTagPSX(uint32 ot, uint32 count, uint32 header_address, uint32 header_target, uint32 debug_flag_address, uint32 debug_callback_slot, uint32 debug_format_address);
        uint32 SetDrawMovePSX(uint32 destination, uint32 rectangle, uint32 x, uint32 y);
        void SetDrawMove(DR_MOVE *packet, PSX_RECT *rectangle, sint32 x, sint32 y);
        uint32 xport_guest_call3(uint32 target, uint32 argument0, uint32 argument1, uint32 argument2);
        uint32 xport_guest_call0(uint32 target);
        sint32 xport_guest_call2(uint32 target, uint32 argument0, uint32 argument1);
        typedef uint32 (*PsxGuestDispatch)(uint32 target, uint32 argument_count, uint32 argument0, uint32 argument1, uint32 argument2);
        void psx_bind_guest_dispatch(PsxGuestDispatch dispatch);
        uint32 psx_dispatch_guest_call(uint32 target, uint32 argument_count, uint32 argument0, uint32 argument1, uint32 argument2);
        uint32 xport_guest_call_known_registers(uint32 target, uint32 *registers, uint32 known_register_mask);
        uint32 *ClearOTagR(uint32 *ot, sint32 count);
        sint32 ccos(sint32 a);
        sint32 csin(sint32 a);
        sint32 catan(sint32 a);
        sint32 rcos(sint32 a);
        sint32 rsin(sint32 a);
        uint32 SquareRoot0(sint32 input);
        uint32 SquareRoot0Unsigned(uint32 input);
        uint32 SquareRoot0WithNegativeTable(uint32 input, const sint16 negative[192]);
        uint32 SquareRoot0PSX(uint32 input, uint32 table_address);
        uint32 SquareRoot12(sint32 input);
        uint32 SquareRoot12PSX(uint32 input, uint32 table_address);

        typedef struct
        {
            sint32 vx, vy, vz;
            uint8 r, g, b, pad;
        } GsF_LIGHT;

        typedef struct GsSortAttributes
        {
            uint32 bits3_4;
            uint32 bit5;
            uint32 bit6;
            uint32 bits9_11;
            uint32 bit30;
        } GsSortAttributes;

        typedef uint32 *(*GsPrimitiveHandler)(GsSortAttributes *attributes, uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        extern const GsPrimitiveHandler gs_primitive_handlers[70];
        uint32 *GsTMDfastF3L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastF3LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastF3NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastG3L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastG3LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastG3NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastF4L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastF4LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastF4NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTF3L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTF3LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTF3NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastG4L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastG4LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastG4NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTF4L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTF4LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTF4NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTG3L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTG3LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTG3NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTG4L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTG4LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTG4NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastF3GNL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsTMDfastF3GL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        void gs_subdivision_midpoint(uint32 destination, uint32 left, uint32 right);
        void gs_set_subdivision_controls(sint32 distance, sint16 width, sint16 height);

        typedef struct RCPOLY_VERTEX
        {
            SVECTOR position;
            UV uv;
            RGBC color;
            XY screen;
            uint32 depth;
        } RCPOLY_VERTEX;

        typedef struct RCPOLY_NODE
        {
            RCPOLY_VERTEX midpoint[3];
            RCPOLY_VERTEX *source[3];
        } RCPOLY_NODE;

        typedef struct RCPOLY_INPUT
        {
            uint32 depth, width, height;
            uint16 clut, page;
            RGBC flat;
        } RCPOLY_INPUT;

        typedef enum RCPOLY_KIND
        {
            RCPOLY_F3,
            RCPOLY_FT3,
            RCPOLY_G3,
            RCPOLY_GT3
        } RCPOLY_KIND;

        uint32 *RCpolyNative(uint32 *work, const RCPOLY_INPUT *input, RCPOLY_VERTEX vertices[3], RCPOLY_NODE *nodes, size_t node_count, uint32 *ordering_slot, RCPOLY_KIND kind);
        uint32 *RCpolyF3(uint32 *work, uint32 scratch, uint32 *ordering_slot);
        uint32 *RCpolyFT3(uint32 *work, uint32 scratch, uint32 *ordering_slot);
        uint32 *RCpolyG3(uint32 *work, uint32 scratch, uint32 *ordering_slot);
        uint32 *RCpolyGT3(uint32 *work, uint32 scratch, uint32 *ordering_slot);
        uint32 *GsA4divF3L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divF3LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divF3NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divNF3(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divG3NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divG3L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divG3LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divF4NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divG4NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTF3NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTG3NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTG4NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTG4L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTG4LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTNG4(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTG3L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTG3LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTNG3(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTF4NL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTF4L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTF4LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTNF4(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTF3L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTF3LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divTNF3(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divG4L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divG4LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divNG4(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divF4L(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divF4LFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divNF4(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsA4divNG3(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 gs_subdivision_triangle_bounds(uint32 packet, uint32 scratch);
        uint32 *GsTMDfastF3GLFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsTMDfastG3GL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsTMDfastG3GLFG(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsTMDfastG3GNL(uint32 primitive, uint32 vertices, uint32 normals, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table, uint32 scratch);
        uint32 *GsTMDfastNF3(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastNG3(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTNF3(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTNG3(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastNF4(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastNG4(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTNF4(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        uint32 *GsTMDfastTNG4(uint32 primitive, uint32 vertices, uint32 *work, uint32 count, uint32 shift, uint32 ordering_table);
        void gs_set_screen_dimensions(sint32 width, sint32 height);
        void GsMapModelingData(uint32 model);
        void GsLinkObject4(uint32 model, uint32 object, uint32 index);

        typedef struct GsNativeModel
        {
            const uint8 *base, *vertices, *normals, *primitives;
            uint32 size;
            uint32 vertex_count, normal_count, primitive_count, primitive_bytes;
        } GsNativeModel;

        void GsLinkObject4Native(GsNativeModel *model, uint8 *base, uint32 size, uint32 index);
        void GsClearOt(uint32 offset, uint32 point, void *ordering_table);

        typedef struct GsNativeOT
        {
            uint32 *org;
            uint32 count;
            uint32 offset;
            uint32 point;
            uint32 *tag;
        } GsNativeOT;

        void gs_sort_object4_native(uint32 flags, const GsNativeModel *model, const GsNativeOT *ot, uint32 shift);

        void GsClearOtNative(uint32 offset, uint32 point, GsNativeOT *ordering_table);
        GsNativeOT *GsSortOtNative(const GsNativeOT *source, GsNativeOT *destination);
        void gs_set_display_screen(const PSX_RECT *screen);
        DISPENV *gs_initialize_display_environment(uint32 width, uint32 height, uint32 mode, uint32 dither, uint32 rgb24);
        DISPENV *gs_initialize_display_phase(uint32 width, uint32 height, uint32 mode, uint32 dither, uint32 rgb24, uint32 reset_graph);
        sint32 gs_initialize_viewport_phase(uint32 width, uint32 height);
        void gs_initialize_graphics_phase(uint32 width, uint32 height);
        sint32 GsInitGraph2(uint16 width, uint16 height, uint32 mode, uint8 dither, uint16 rgb24);
        DISPENV *gs_publish_display_buffer(void);
        void gs_finish_display_swap(void);
        void GsInitGraph(uint32 width, uint32 height, uint32 mode, uint32 dither, uint32 rgb24);
        void GsDefDispBuff(uint32 x0, uint32 y0, uint32 x1, uint32 y1);
        sint32 GsInit3D(void);
        const DRAWENV *gs_get_draw_environment(void);
        void gs_get_buffer_origin(uint32 page, sint16 origin[2]);
        void gs_get_screen_offset(sint16 offset[2]);
        DRAWENV *GsSetDrawBuffClip(void);
        sint16 *gs_projection_center(void);
        void GsSetOrign(sint16 x, sint16 y);
        void GsSetClip2D(const PSX_RECT *rectangle);
        void GsSetFarClip(uint32 distance);
        uint32 GsGetActiveBuff(void);
        uint32 GsSwapDispBuff(void);
        void GsSortClear(uint8 red, uint8 green, uint8 blue, void *ordering_table);
        void GsSortClearNative(uint8 red, uint8 green, uint8 blue, uint32 *ordering_tail);
        void GsSortBoxFill(const void *box, void *ordering_table, uint32 priority);
        void GsSortBoxFillNative(const void *box, const GsNativeOT *ordering_table, uint16 priority);
        void GsSortFastSprite(const void *sprite, void *ordering_table, uint32 priority);
        void GsSortSprite(const void *sprite, void *ordering_table, uint32 priority);

        // pointer-free PsyQ sprite descriptor shared by native sorters
        typedef struct GsSPRITE
        {
            uint32 attribute;
            sint16 x, y;
            uint16 w, h, tpage;
            uint8 u, v;
            sint16 cx, cy;
            uint8 r, g, b;
            sint16 mx, my;
            sint16 scalex, scaley;
            sint32 rotate;
        } GsSPRITE;

        void GsSortFastSpriteNative(const GsSPRITE *sprite, const GsNativeOT *ordering_table, uint16 priority);
        void GsSortSpriteNative(const GsSPRITE *sprite, const GsNativeOT *ordering_table, uint16 priority);

        typedef struct GsGLINE
        {
            uint32 attribute;
            sint16 x0, y0, x1, y1;
            uint8 r0, g0, b0, r1, g1, b1;
        } GsGLINE;

        void GsSortGLineNative(const GsGLINE *line, const GsNativeOT *ordering_table, uint16 priority);

        typedef struct GsSpriteGuestBinding
        {
            uint32 world, screen_offsets, work_cursor;
        } GsSpriteGuestBinding;

        void GsSortSpriteGuest(const GsSpriteGuestBinding *binding, uint32 sprite, uint32 ordering_table, uint16 priority);
        void GsSortBoxFillGuest(const GsSpriteGuestBinding *binding, const void *box, uint32 ordering_table, uint16 priority);

        typedef struct GsCOORDINATE2
        {
            uint32 flg;
            MATRIX coord;
            MATRIX workm;
            uint32 param;
            struct GsCOORDINATE2 *super;
            struct GsCOORDINATE2 *sub;
        } GsCOORDINATE2;

        typedef struct GsFOGPARAM
        {
            sint16 dqa;
            uint32 dqb;
            uint8 r, g, b;
        } GsFOGPARAM;

        typedef struct GsVIEW2
        {
            MATRIX view;
            GsCOORDINATE2 *super;
        } GsVIEW2;

        void GsInitCoordinate2(GsCOORDINATE2 *parent, GsCOORDINATE2 *output);
        void GsGetLw(GsCOORDINATE2 *coordinate, MATRIX *world);
        sint32 GsSetView2(const GsVIEW2 *view);
        void GsGetLsNative(GsCOORDINATE2 *coordinate, MATRIX *screen);
        void GsGetLwsNative(GsCOORDINATE2 *coordinate, MATRIX *world, MATRIX *screen);
        void GsGetLs(uint32 coordinate, MATRIX *screen);
        void GsGetLws(uint32 coordinate, MATRIX *world, MATRIX *screen);
        MATRIX *gs_get_view_matrix(void);
        void gs_get_screen_matrix(MATRIX *matrix);

        typedef struct GsNativeRefView
        {
            uint32 coordinates[6];
            uint32 roll;
            GsCOORDINATE2 *super;
        } GsNativeRefView;

        sint32 GsSetRefView2Native(const GsNativeRefView *view);
        sint32 GsSetRefView2(uint32 view);
        void GsSetLightMode(sint32 mode);
        void gs_sort_object4(uint32 object, uint32 ordering_table, uint32 shift, uint32 scratch);
        void gte_bind_gs_light_matrices(MATRIX *directions, MATRIX *colors);
        MATRIX *gs_get_light_directions(void);
        void GsSetLightMatrix(const MATRIX *matrix);
        void GsSetDrawBuffOffset(void);
        void gs_initialize_geometry_phase(void);
        void gs_initialize_matrix_phase(uint32 width, uint32 height);
        void gs_advance_frame(void);
        void GsSetLightMatrix2(MATRIX *matrix);
        void gs_set_color_matrix(MATRIX *matrix);
        void GsSetAmbient(sint32 red, sint32 green, sint32 blue);
        void GsSetFogParam(const void *parameters);
        sint32 GsSetFlatLight(sint32 index, const GsF_LIGHT *light);
        void GsSetWorkBase(uint32 *work);
        uint32 *GsGetWorkBase(void);
        void gs_set_clip_distance(sint32 distance);
        sint32 gs_get_clip_distance(void);
        uint32 GsSortOtPSX(uint32 source_ot, uint32 destination_ot);
        void rsincos(sint32 angle, sint32 *sine, sint32 *cosine);
        sint32 ratan2(sint32 y, sint32 x);
        sint32 DrawSync(sint32 mode);
        void DrawPrim(void *primitive);
        void DrawPrimNative(void *primitive, size_t bytes);
        void DrawOTag(uint32 *ot);
        uint32 BreakDraw(void);
        uint32 *ClearOTagRNativePSX(uint32 *ot, sint32 count, uint32 header_address, uint32 header_target);
        uint32 *ClearOTagRPSX(uint32 *ot, sint32 count, uint32 header_address, uint32 header_target, uint32 guest_ot);
        uint32 DrawOTagPSX(uint32 guest_ot);
        uint32 DrawPrimPSX(uint32 primitive, uint32 driver_slot, uint32 guest_gp, uint32 guest_entry);
        uint32 xport_gpu_guest_dispatch(uint32 target, uint32 *registers, uint32 known_register_mask);
        uint32 SYS_OBJ_172CPSX(uint32 x, uint32 y, uint32 extent);
        uint32 SYS_OBJ_17C4PSX(uint32 x, uint32 y, uint32 extent);
        uint32 SYS_OBJ_185CPSX(uint32 x, uint32 y);
        uint32 SYS_OBJ_170CPSX(uint32 dfe, uint32 dtd, uint32 tpage);
        uint32 SYS_OBJ_1878PSX(uint32 rectangle);
        uint32 SYS_OBJ_149CPSX(uint32 packet, uint32 environment, uint32 extent);
        uint32 PutDrawEnvPSX(uint32 environment, uint32 state, uint32 debug_format, uint32 guest_gp, uint32 guest_entry, uint32 (*copy_guest)(uint32 destination, uint32 source, uint32 bytes));
        uint32 xport_sdk_texture_frame_acquire(size_t bytes);
        void xport_sdk_texture_frame_release(uint32 address, size_t bytes);
        uint32 xport_sdk_draw_env_frame_acquire(size_t bytes);
        void xport_sdk_draw_env_frame_release(uint32 address, size_t bytes);

        MATRIX *CompMatrix(MATRIX *left, MATRIX *right, MATRIX *destination);
        MATRIX *CompMatrixLV(MATRIX *left, MATRIX *right, MATRIX *destination);
        uint32 xport_gpu_draw_otag_guest_result(uint32 guest_ot);
        void xport_gpu_clear_otag_r_guest_driver(uint32 guest_ot, uint32 count);
        uint32 xport_guest_frame_acquire(size_t bytes);
        void xport_guest_frame_release(uint32 address, size_t bytes);
        void FlushCache(void);
        uint16 GetClut(sint32 x, sint32 y);
        sint32 GetRCnt(uint32 counter);
        uint16 GetTPage(sint32 depth, sint32 abr, sint32 x, sint32 y);
        sint32 GetGraphType(void);
        sint32 krom_bind_font(const uint8 *pixels, uint32 bytes, uint32 first_offset, uint32 kanji_offset);
        const uint8 *Krom2RawAdd2(uint32 character);
        const uint8 *Krom2RawAdd(uint32 character);
        void FntLoad(sint32 x, sint32 y);
        sint32 FntOpen(sint32 x, sint32 y, sint32 w, sint32 h, sint32 bg, sint32 n);
        void SetDumpFnt(sint32 id);
        sint32 FntPrint(const char *fmt, ...);
        uint32 *FntFlush(sint32 id);
        sint32 GetODE(void);
        void InitGeom(void);
        sint32 Lzc(sint32 value);
        sint32 cln(sint32 value);
        void xport_gte_write_data(uint32 register_index, uint32 value);
        void xport_gte_mvmva(uint32 command);
        void xport_gte_write_control(uint32 index, uint32 value);
        uint32 xport_gte_read_control(uint32 index);
        uint32 xport_gte_read_data(uint32 register_index);
        uint32 xport_gte_read_flag(void);
        uint32 xport_gte_read_screen_offset(uint32 axis);
        uint32 xport_gte_read_translation(uint32 axis);
        void xport_gte_bind_normalization_profile(const sint16 *table, sint32 first_index, uint32 count, uint32 wrap_sum);
        uint32 VectorNormalSS(SVECTOR *source, SVECTOR *destination);
        void xport_gte_execute(uint32 command);
        void xport_gte_write_unavailable_data(uint32 register_index, uint32 value);
        void xport_gte_complete_rtpt(void);
        uint32 xport_guest_call_known_registers_post_sdk(uint32 target, uint32 *registers, uint32 known_register_mask);
        uint32 xport_guest_nonlocal_transfer(uint32 owner_entry, uint32 source_pc, uint32 target, uint32 known_gpr_mask, const uint32 *known_gpr_values);
        sint32 LoadImagePSX(PSX_RECT *rectangle, uint32 *pixels);
        uint16 LoadClut(uint32 *pixels, sint32 x, sint32 y);
        uint16 LoadTPage(uint32 *pixels, sint32 depth, sint32 abr, sint32 x, sint32 y, sint32 width, sint32 height);
        sint32 MoveImage(PSX_RECT *rectangle, sint32 x, sint32 y);
        sint32 NormalClip(sint32 point0, sint32 point1, sint32 point2);
        VECTOR *OuterProduct0(VECTOR *left, VECTOR *right, VECTOR *output);
        VECTOR *OuterProduct12(VECTOR *left, VECTOR *right, VECTOR *output);
        VECTOR *Square0(VECTOR *input, VECTOR *output);
        VECTOR *Square12(VECTOR *input, VECTOR *output);
        uint32 PadRead(sint32 controller);
        void PadInit(sint32 mode);
        sint32 PadGetState(sint32 port);
        uint32 PadGetStatePSX(uint32 port);

        void PadSetActPSX(uint32 port, uint32 actuator, uint32 length);
        uint32 PadSetActAlignPSX(uint32 port, uint32 alignment);
        sint32 PadInfoMode(sint32 port, sint32 term, sint32 offset);
        void PadInitDirect(uint8 *pad1, uint8 *pad2);
        uint32 PadInitDirectPSX(uint32 first_packet, uint32 second_packet);
        uint32 PadStartComPSX(void);

        void PadSetAct(sint32 port, uint8 *actuator, sint32 length);
        sint32 PadInfoAct(sint32 port, sint32 actuator, sint32 term);
        sint32 PadSetActAlign(sint32 port, uint8 *alignment);
        sint32 PadSetMainMode(sint32 port, sint32 mode, sint32 lock);
        void PadStartCom(void);
        void PadStopCom(void);
        sint32 PadChkVsync(void);
        uint32 setRC2wait(uint32 wait);
        void PopMatrix(void);
        void PushMatrix(void);
        sint32 psx_gte_bind_matrix_stack(uint32 depth_address, uint32 base_address, uint32 capacity);
        void ReadGeomOffset(sint32 *x, sint32 *y);
        sint32 ReadGeomScreen(void);
        void ReadRotMatrix(MATRIX *matrix);
        void ReadLightMatrix(MATRIX *matrix);
        void ReadColorMatrix(MATRIX *matrix);
        sint32 ResetGraph(sint32 mode);
        sint32 psx_pc_set_root(const char *root, sint32 uppercase);
        sint32 PCinit(void);
        sint32 PCopen(char *name, sint32 flags, sint32 permissions);
        sint32 PCcreat(char *name, sint32 permissions);
        sint32 PCclose(sint32 handle);
        sint32 PClseek(sint32 handle, sint32 offset, sint32 origin);
        sint32 PCread(sint32 handle, char *buffer, sint32 count);
        sint32 PCwrite(sint32 handle, char *buffer, sint32 count);

        typedef struct DIRENTRY
        {
            char name[20];
            sint32 attr, size;
            struct DIRENTRY *next;
            sint32 head;
            char system[4];
        } DIRENTRY;

        typedef void (*MemCB)(sint32 command, sint32 result);
        sint32 psx_memcard_mount(sint32 channel, uint8 *image, size_t bytes);
        void MemCardInit(sint32 mode);
        void MemCardStart(void);
        void MemCardStop(void);
        void MemCardEnd(void);
        sint32 MemCardExist(sint32 channel);
        sint32 MemCardAccept(sint32 channel);
        sint32 MemCardSync(sint32 mode, sint32 *command, sint32 *result);
        MemCB MemCardCallback(MemCB callback);
        sint32 MemCardReadFile(sint32 channel, char *name, uint32 *buffer, sint32 offset, sint32 bytes);
        sint32 MemCardWriteFile(sint32 channel, char *name, uint32 *buffer, sint32 offset, sint32 bytes);
        sint32 MemCardFormat(sint32 channel);
        sint32 MemCardCreateFile(sint32 channel, char *name, sint32 blocks);
        sint32 MemCardDeleteFile(sint32 channel, char *name);
        sint32 MemCardGetDirentry(sint32 channel, char *pattern, DIRENTRY *directory, sint32 *files, sint32 offset, sint32 maximum);
        sint32 ResetCallback(void);
#if defined(XPORT_CALLBACK_CONTEXT_PSYQ43) && XPORT_CALLBACK_CONTEXT_PSYQ43
        sint32 CheckCallback(void);
#endif
        typedef void (*PsxInterruptCallback)(void);

        typedef struct PsxCallbackDriver
        {
            uint16 initialized;
            uint16 saved_interrupt_mask;
            uint32 saved_dma_control;
        } PsxCallbackDriver;

        extern PsxCallbackDriver psx_callback_driver;
        PsxCallbackDriver *psx_callback_reset_driver(void);
        PsxCallbackDriver *stopIntr(void);
        PsxCallbackDriver *restartIntr(void);
        PsxInterruptCallback InterruptCallback(sint32 interrupt, PsxInterruptCallback callback);
        PsxInterruptCallback psx_bios_vsync_callback(PsxInterruptCallback callback);

        typedef struct PsxVsyncCallbacks
        {
            PsxInterruptCallback native_callback;
            uint32 guest_callback;
        } PsxVsyncCallbacks;

        PsxVsyncCallbacks psx_bios_vsync_exchange(PsxVsyncCallbacks callbacks);
        PsxInterruptCallback setIntrVSync(uint32 slot, PsxInterruptCallback callback);
        void trapIntrVSync(void);
        void psx_interrupt_raise(uint32 interrupt);
        MATRIX *RotMatrix(SVECTOR *rotation, MATRIX *matrix);
        MATRIX *gte_rot_matrix_scalar(SVECTOR *rotation, MATRIX *matrix);
        /* build the scalar YXZ rotation without touching GTE state */
        sint16 *gte_rot_matrix_yxz_scalar(const sint16 rotation[3], sint16 matrix[9]);
        MATRIX *RotMatrixX(sint32 angle, MATRIX *matrix);
        MATRIX *RotMatrixY(sint32 angle, MATRIX *matrix);
        MATRIX *RotMatrixZ(sint32 rotation, MATRIX *matrix);
        MATRIX *RotMatrixYXZ(SVECTOR *rotation, MATRIX *matrix);
        MATRIX *MulMatrix(MATRIX *left, MATRIX *right);
        MATRIX *MulMatrix0(MATRIX *left, MATRIX *right, MATRIX *destination);
        MATRIX *SetMulMatrix(MATRIX *left, MATRIX *right);
        MATRIX *MulMatrix2(MATRIX *source, MATRIX *destination);
        void RotTrans(SVECTOR *input, VECTOR *output, sint32 *flags);
        sint32 RotTransPers(SVECTOR *input, sint32 *screen_xy, sint32 *projection, sint32 *flags);
        sint32 RotTransPers4(const SVECTOR *a, const SVECTOR *b, const SVECTOR *c, const SVECTOR *d, sint32 *xy0, sint32 *xy1, sint32 *xy2, sint32 *xy3, sint32 *projection, sint32 *flags);
        void RotTransSV(SVECTOR *input, SVECTOR *output, sint32 *flags);
        MATRIX *ScaleMatrix(MATRIX *matrix, VECTOR *scale);
        MATRIX *ScaleMatrixL(MATRIX *matrix, VECTOR *scale);
        void SetDispMask(sint32 enabled);
        DISPENV *SetDefDispEnv(DISPENV *environment, sint32 x, sint32 y, sint32 width, sint32 height);
        DRAWENV *SetDefDrawEnv(DRAWENV *environment, sint32 x, sint32 y, sint32 width, sint32 height);
        void gpu_bind_draw_area_bounds(uint32 width_address, uint32 height_address);
        uint32 SetDrawArea(DR_AREA *packet, const PSX_RECT *rectangle);
        void SetDrawLoad(DR_LOAD *packet, const PSX_RECT *rectangle);
        void SetDrawOffset(void *packet, const sint16 *offset);
        void SetDrawEnv(DR_ENV *packet, DRAWENV *environment);
        void SetDrawStp(DR_STP *packet, sint32 enabled);
        void SetFarColor(sint32 red, sint32 green, sint32 blue);
        void SetFogNear(sint32 distance, sint32 projection);
        void SetFogFar(sint32 distance, sint32 projection);
        uint32 SetFogNearFar(sint32 near_distance, sint32 far_distance, sint32 projection);
        void SetGeomOffset(sint32 x, sint32 y);
        void SetGeomScreen(sint32 distance);
        sint32 SetGraphDebug(sint32 level);
        sint32 SetGraphReverse(sint32 reverse);
        sint32 SetGraphQue(sint32 enabled);
        void SetBackColor(sint32 red, sint32 green, sint32 blue);
        void gte_set_back_color_raw(sint32 red, sint32 green, sint32 blue);
        void gte_set_far_color_raw(sint32 red, sint32 green, sint32 blue);
        void gte_write_ir0(sint32 value);
        void gte_intpl12(const SVECTOR *input, const SVECTOR *far_color, sint32 factor, VECTOR *output);
        void gte_gpf12(const SVECTOR *input, sint32 scale, VECTOR *output);
        void gte_gpf0(const SVECTOR *input, sint32 scale, VECTOR *output);
        void gte_gpl12(const SVECTOR *input, sint32 scale, VECTOR *output);
        void gte_gpl0(const SVECTOR *input, sint32 scale, VECTOR *output);
        uint32 LoadAverageShort12(SVECTOR *first, SVECTOR *second, sint32 first_weight, sint32 second_weight, SVECTOR *output);
        uint32 LoadAverageByte(uint8 *first, uint8 *second, sint32 first_weight, sint32 second_weight, uint8 *output);
        uint32 LoadAverageCol(uint8 *first, uint8 *second, sint32 first_weight, sint32 second_weight, uint8 *output);
        void SetColorMatrix(MATRIX *matrix);
        void SetLightMatrix(MATRIX *matrix);
        void SetRotMatrix(MATRIX *matrix);
        void SetTransMatrix(MATRIX *matrix);
        void ColorMatCol(SVECTOR *normal, CVECTOR *color, CVECTOR *output, sint32 matc);
        uint32 gte_normal_color_col(const SVECTOR *normal, uint32 color);
        uint32 gte_normal_color_col_depth(const SVECTOR *normal, uint32 color);
        void gte_normal_color_col3(const SVECTOR normals[3], uint32 color, uint32 output[3]);
        void gte_transform_light(const SVECTOR *input, VECTOR *output, sint32 *flags);
        sint32 StoreImage(PSX_RECT *rectangle, uint32 *pixels);
        MATRIX *TransposeMatrix(MATRIX *source, MATRIX *destination);
        DISPENV *PutDispEnv(DISPENV *environment);
        uint32 PutDispEnvPSX(uint32 environment, uint32 debug_level_address, uint32 debug_callback_address, uint32 debug_format_address, uint32 driver_table_address, uint32 cache_address, uint32 reverse_flag_address, uint32 divisors_address, uint32 ranges_address, uint32 guest_gp, uint32 guest_entry, sint32 (*get_video_mode)(void), uint32 (*copy_bytes)(uint32 destination, uint32 source, uint32 bytes));
        PsxInterruptCallback DrawSyncCallback(PsxInterruptCallback callback);
        DRAWENV *PutDrawEnv(DRAWENV *environment);
        DRAWENV *PutDrawEnvNative(DRAWENV *environment);
        DRAWENV *GetDrawEnv(DRAWENV *environment);
        void SsEnd(void);

        typedef struct SndVolume2
        {
            sint16 left;
            sint16 right;
        } SndVolume2;

        typedef struct VabHdr
        {
            sint32 form;
            sint32 ver;
            sint32 id;
            uint32 fsize;
            uint16 reserved0;
            uint16 ps;
            uint16 ts;
            uint16 vs;
            uint8 mvol;
            uint8 pan;
            uint8 attr1;
            uint8 attr2;
            uint32 reserved1;
        } VabHdr;

        typedef struct ProgAtr
        {
            uint8 tones;
            uint8 mvol;
            uint8 prior;
            uint8 mode;
            uint8 mpan;
            sint8 reserved0;
            sint16 attr;
            uint32 reserved1;
            uint32 reserved2;
        } ProgAtr;

        typedef struct VagAtr
        {
            uint8 prior;
            uint8 mode;
            uint8 vol;
            uint8 pan;
            uint8 center;
            uint8 shift;
            uint8 min;
            uint8 max;
            uint8 vibW;
            uint8 vibT;
            uint8 porW;
            uint8 porT;
            uint8 pbmin;
            uint8 pbmax;
            uint8 reserved1;
            uint8 reserved2;
            uint16 adsr1;
            uint16 adsr2;
            sint16 prog;
            sint16 vag;
            sint16 reserved[4];
        } VagAtr;

        typedef char XPORT_VAB_HDR_SIZE_CHECK[sizeof(VabHdr) == 32 ? 1 : -1];
        typedef char XPORT_PROG_ATR_SIZE_CHECK[sizeof(ProgAtr) == 16 ? 1 : -1];
        typedef char XPORT_VAG_ATR_SIZE_CHECK[sizeof(VagAtr) == 32 ? 1 : -1];

        typedef struct SndRegisterAttr
        {
            SndVolume2 volume;
            sint16 pitch;
            sint16 mask;
            sint16 addr;
            sint16 adsr1;
            sint16 adsr2;
        } SndRegisterAttr;

        void SsQueueRegisters(sint32 voice, SndRegisterAttr *attributes);
        void SsInit(void);
        void SsInitHot(void);
        void SsQuit(void);
        void SsSetMVol(sint16 left, sint16 right);
        void SsSetSerialVol(sint8 serial, sint16 left, sint16 right);
        void SsSetTickMode(sint32 mode);
        void SsStart(void);
        sint16 SsUtKeyOn(sint16 bank, sint16 program, sint16 tone, sint16 note, sint16 fine, sint16 left, sint16 right);
        void xport_libsnd_bind_voice_limits(uint32 protection_address, uint32 count_address);
        void xport_libsnd_bind_voice_volume(uint32 volume_address, uint32 flags_address);
        void xport_libsnd_bind_sequence_table(uint32 table_address);
        uint32 _SsSeqPlay(sint16 sequence, sint16 separation);
        uint32 SsChannelMute(sint16 sequence, sint16 separation, uint16 mask);
        void xport_libsnd_bind_sequence_handlers(uint32 table_address);
        void spu_sequence_tables(uint32 *sequences, uint32 *handlers);
        uint32 _SsGetSeqData(sint16 sequence, sint16 separation);
        uint32 _SsSetControlChange(sint16 sequence, sint16 separation, uint8 control);
        uint32 _SsContNrpn2(sint16 sequence, sint16 separation, uint8 value);
        uint32 _SsContNrpn1(sint16 sequence, sint16 separation, uint8 value);
        uint32 _SsSetProgramChange(sint16 sequence, sint16 separation, uint8 program);
        uint32 _SsNoteOn(sint16 sequence, sint16 separation, uint8 note, uint8 velocity);
        uint32 _SsVmKeyOn(sint16 identity, sint16 bank, sint16 program, uint16 note, uint16 velocity, uint16 volume);
        uint32 _SsVmKeyOff(sint16 identity, sint16 bank, sint16 program, uint16 note);
        uint32 SsVoKeyOff(uint32 voice_program, uint32 note_volume);
        sint32 _SsVmVSetUp(uint16 bank, sint16 program);
        uint32 _SsVmSelectToneAndVag(uint8 *tones, uint8 *vags);
        uint32 _SsVmAlloc(void);
        uint32 _SsVmDoAllocate(void);
        uint32 _SsVmKeyOnNow(uint16 pitch);
        uint32 _SsVmKeyOffNow(void);
        uint32 vmNoiseOff(uint8 voice);
        uint32 note2pitch(void);
        uint16 _spu_note2pitch(uint16 center_note, uint16 center_fine, uint16 note, uint16 note_fine);
        uint32 _spu_FsetRXXa(sint32 register_index, uint32 address);
        uint16 SsPitchFromNote(sint32 note, sint16 fine, uint8 center, uint8 shift);
        void xport_libsnd_bind_sequence_mark_table(uint32 table_address);
        uint32 _SsReadDeltaValue(sint16 sequence, sint16 separation);
        uint32 _SsSeqGetEof(sint16 sequence, sint16 separation, uint32 event);
        uint32 _SsSndNextSep(sint16 sequence, sint16 separation);
        sint32 SsUtSetDetVVol(uint16 voice, sint16 left, sint16 right);
        sint32 SsVoiceCheck(uint32 voice, sint32 bank_program, sint16 note);
        uint32 SsVoKeyOn(uint32 bank_program, uint32 note_fine, uint16 left, uint16 right);
        sint16 SsUtKeyOnV(sint16 voice, sint16 bank, sint16 program, sint16 tone, sint16 note, sint16 fine, sint16 left, sint16 right);
        sint16 SsUtGetVabHdr(sint16 bank, VabHdr *attributes);
        sint16 SsUtGetProgAtr(sint16 bank, sint16 program, ProgAtr *attributes);
        sint16 SsUtGetVagAtr(sint16 bank, sint16 program, sint16 tone, VagAtr *attributes);
        sint16 SsUtSetVagAtr(sint16 bank, sint16 program, sint16 tone, const VagAtr *attributes);
        sint16 SsVabOpenHead(uint8 *header, sint16 requested_bank);
        void SsVabClose(sint16 bank);
        sint16 SsVabTransBody(uint8 *body, sint16 bank);
        sint16 SsVabTransCompleted(sint16 mode);
        sint32 CdControl(uint8 command, uint8 *parameter, uint8 *result);
        sint32 CdControlB(uint8 command, uint8 *parameter, uint8 *result);
        sint32 CdControlF(uint8 command, uint8 *parameter);
        sint32 CdRead2(sint32 mode);
        sint32 CdMix(CdlATV *volume);
        sint32 CdPlay(sint32 mode, sint32 *track, sint32 offset);
        sint32 CdDiskReady(sint32 mode);
        sint32 CdGetToc(CdlLOC *toc);
        sint32 CdSetToc(const CdlLOC *toc, sint32 track_count);
        PsxInterruptCallback CdDataCallback(PsxInterruptCallback callback);
        CdlCB CdReadyCallback(CdlCB callback);
        CdlCB CdSyncCallback(CdlCB callback);
        CdlCB CdReadCallback(CdlCB callback);
        sint32 CdSetDebug(sint32 level);
        void srandPSX(uint32 seed);
        sint32 CdGetToc2(sint32 mode, CdlLOC *toc);
        PsxInterruptCallback DMACallback(uint32 channel, PsxInterruptCallback callback);

        PsxInterruptCallback setIntrDMA(uint32 channel, PsxInterruptCallback callback);
        uint32 DMACallbackGuest(uint32 channel, uint32 storage, uint32 callback, PsxInterruptCallback dispatch);
        PsxInterruptCallback psx_dma_callback_native(uint32 channel);
        typedef uint32 (*CdGuestCallback)(uint32 event, uint32 response);

        typedef struct CD_GUEST_BINDING
        {
            uint32 context;
            uint32 events;
            uint32 responses;
            uint32 strings;
            uint32 command_flags;
            uint32 command_names;
            uint32 event_names;
            uint32 poll_enabled;
            CdGuestCallback (*resolve)(uint32 address);
            void (*dispatch)(uint32 target, uint32 event, uint32 response);
            const volatile uint16 *native_poll_active;
        } CD_GUEST_BINDING;

        void cd_bind_guest(const CD_GUEST_BINDING *binding);
        void cd_publish_guest_irq(uint32 interrupt, const uint8 *response, uint32 length);
        sint32 CD_cw(uint8 command, const uint8 *parameter, uint8 *result, uint32 asynchronous);
        sint32 CD_sync(sint32 mode, uint8 *result);
        sint32 CdSync(sint32 mode, uint8 *result);
        void CdFlush(void);
        sint32 CdDataSync(sint32 mode);
        sint32 CdGetDiskType(void);
        sint32 CdGetSector(void *destination, sint32 words);
        sint32 CdRead(sint32 count, uint32 *destination, sint32 mode);
        sint32 CdReadSync(sint32 mode, uint8 *result);
        sint32 CdPosToInt(CdlLOC *position);
        uint32 CdReadyCallbackPSX(uint32 callback);
        uint32 DsReadyCallbackPSX(uint32 storage, uint32 callback);
        uint32 CdSyncCallbackPSX(uint32 callback);
        void SpuGetCommonAttr(SpuCommonAttr *attr);
        void SpuGetVoiceAttr(SpuVoiceAttr *attr);
        sint32 SpuGetKeyStatus(uint32 voice_bit);
        void SpuGetAllKeysStatus(uint8 *status);
        void spu_bind_key_status_guest(uint32 state_address, uint32 registers_pointer_address);
        void SpuInit(void);
        uint32 SpuStart(void);
        void SpuInitHot(void);
        void SpuQuit(void);
        void SpuSetCommonAttr(SpuCommonAttr *attr);
        uint32 WaitEventPSX(uint32 handle);

        void spu_bind_key_guest(uint32 state_address, uint32 event_mode_address, uint32 event_flags_address, uint32 pending_mask_address, uint32 registers_address);
        void SpuSetKey(sint32 on_off, uint32 voice_bit);
        sint32 SpuSetReverb(sint32 enabled);
        sint32 SpuSetReverbModeParam(SpuReverbAttr *attr);
        uint32 SpuSetReverbVoice(sint32 on_off, uint32 voice_bit);
        sint32 SpuMalloc(sint32 bytes);
        void xport_mips_break(uint32 code);
        sint32 CD_vol(CdlATV *volume);
        sint32 MargePrim(uint32 first, uint32 second);
        sint32 MargePrimNative(uint32 *first, uint32 *second);
        void SpuFree(uint32 address);
        sint32 SpuSetTransferMode(sint32 mode);
        uint32 SpuSetTransferStartAddr(uint32 address);
        uint32 SpuWrite(const void *source, uint32 byte_count);
        sint32 SpuReadDecodedData(void *destination, sint32 flags);
        sint32 SpuIsTransferCompleted(sint32 mode);
        void SpuSetVoiceAttr(const SpuVoiceAttr *attr);
        void SpuSetVoiceLoopStartAddr(sint32 voice, uint32 loop_start_address);
        void SpuSetVoicePitch(sint32 voice, uint16 pitch);
        void SpuSetVoiceStartAddr(sint32 voice, uint32 start_address);
        void SpuSetVoiceVolume(sint32 voice, sint16 left, sint16 right);
        MATRIX *TransMatrix(MATRIX *matrix, VECTOR *translation);
        sint32 VSync(sint32 mode);
        intptr VSyncCallback(PsxInterruptCallback callback);
        sint32 VectorNormal(VECTOR *input, VECTOR *output);
        sint32 VectorNormalS(VECTOR *input, SVECTOR *output);
        sint32 MatrixNormal(MATRIX *input, MATRIX *output);
        sint32 SetVideoMode(sint32 mode);
        sint32 GetVideoMode(void);
        uint32 memmovePSX(uint32 destination, uint32 source, sint32 bytes);
        sint32 gte_project(const SVECTOR *input, sint32 *screen_xy, sint32 *flags);
        sint32 gte_project_full_depth(const SVECTOR *input, sint32 *screen_xy, sint32 *flags);
        void RotTransPers3N(const SVECTOR *vertices, sint32 *screen_xy, uint16 *depth, uint16 *flags, sint32 groups);
        void gte_project3_full_depth(const SVECTOR input[3], sint32 screen_xy[3], sint32 depth[3], sint32 *flags);
        void gte_interpolate_project3(const SVECTOR first[3], const SVECTOR second[3], sint32 screen_xy[3], sint32 depth[3], sint32 *flags);
        void gte_rotate_packed(const uint32 registers[5], uint32 xy, uint32 z, sint32 output[3]);
        void gte_transform_raw(const SVECTOR *input, VECTOR *output);
        void gte_transform(const SVECTOR *input, VECTOR *output, sint32 *flags);

#if defined(__cplusplus)
    }
#endif

/* Pad services */
#if defined(__cplusplus)
    extern "C"
    {
#endif

        void pad_publish(sint32 controller, sint32 connected, uint16 buttons);

#if defined(__cplusplus)
    }
#endif

    /* PS-X executable loading */
    typedef struct PSX_EXE
    {
        const char *path;
        uint32 load_address;
        uint32 bss_start;
        uint32 bss_end;
        uint32 heap_metadata;
        uint32 heap_start;
        uint32 heap_size;
    } PSX_EXE;

#if defined(__cplusplus)
    extern "C"
    {
#endif
        sint32 xport_psx_exe_load(const PSX_EXE *executable);
        void InitHeap(uint32 address, uint32 bytes);
        sint32 xport_cd_file_size(uint32 guest_path, const char *root, size_t *size);
        sint32 xport_cd_file_size_native(const char *src, const char *root, size_t *size);
        sint32 xport_cd_file_read_native(const char *src, const char *root, void *dst, size_t cap, size_t *size);
        sint32 xport_cd_file_read(uint32 guest_path, const char *root, uint32 destination, size_t capacity, size_t *size);
#if defined(__cplusplus)
    }
#endif

    sint32 SetConf(sint32 events, sint32 threads, uint32 stack_top);
    sint32 _96_init(void);
    uint32 _96_remove(void);
    sint32 InitTAP(uint32 first_buffer, uint32 second_buffer, sint32 first_mode, sint32 second_mode);
    sint32 StartTAP(void);
    sint32 MemCardInitPSX(void);
    uint32 chkRC2wait(uint32 *registers);
    sint32 MemCardStartPSX(void);

    uint32 MemCardExistPSX(uint32 channel);
    uint32 MemCardSyncPSX(uint32 mode, uint32 command, uint32 result);
    uint32 MemCardOpenPSX(uint32 channel, uint32 filename, uint32 mode);
    uint32 MemCardReadFilePSX(uint32 channel, uint32 filename, uint32 destination, uint32 offset, uint32 length);
    uint32 MemCardClosePSX(void);

    uint32 CdSearchFileGuest(uint32 destination, uint32 filename);

    uint32 _spu_Fw(uint32 source, uint32 length);
    void SpuSetReverbDepth(SpuReverbAttr *attr);
    sint32 SpuReserveReverbWorkArea(sint32 mode);
    sint32 SpuClearReverbWorkArea(sint32 mode);
    sint32 SpuIsReverbWorkAreaReserved(sint32 mode);

    sint32 StartRCnt(uint32 counter);
    void psx_root_counter_bind(uint32 control_slot, uint32 mask_table);
    void psx_native_bus_bind(void);
    void psx_native_irq_spu_bus_bind(void);
    uint32 InterruptCallbackGuest(sint32 interrupt, uint32 storage, uint32 enabled_mask, uint32 callback, PsxInterruptCallback dispatch);
    void psx_root_counter_bind_clock(PsxRootClockSample sample, void *context);
    void psx_root_counter_poll(void);

    void psx_bios_bind_tap_interrupt(uint32 node);
    void psx_bios_bind_card_end_patch(uint32 table, uint32 saved_words);
    uint32 StopTAP(void);
    sint32 MemCardEndPSX(void);

    uint32 xport_gpu_status_read_missing(uint32 address);
    uint32 xport_cd_controller_read_missing(uint32 address, uint32 width);
    void xport_cd_controller_write_missing(uint32 address, uint32 width, uint32 value);
    void xport_memory_control_write32_missing(uint32 address, uint32 value);
    uint32 CDREAD_OBJ_32CPSX(uint32 retry);

#if defined(__cplusplus)
}
#endif

#endif
