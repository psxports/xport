# Runtime video contracts

Section routing and verification provenance: [LIBRARY.md](LIBRARY.md).

## Optional VRAM capacity

`XPORT_VRAM_HEIGHT` selects 512 rows by default or 1024 rows when explicitly defined for the entire consuming build. Width remains 1024 words; storage remains the single `VRAM` owner in psx_gpu.c. All translation units, including the renderer and game, must use the same setting.

With 1024 rows, TPAGE bit11 selects texture rows512..1023, in addition to bit4 selecting the256-row half. `gpu_texture_page_y` decodes this origin for CPU consumers; the shared GLSL sampler uses the same addressing. Indexed palettes retain the original CLUT encoding and must stay below row512. The default configuration masks out the extra texture bank.

Extra capacity does not change texture resolution, filtering, color/STP rules or scanout dimensions. The consuming allocator owns placement and framebuffer reservations; enabling capacity alone does not move resources. Keep existing framebuffer layout and OG raster settings when using the additional bank for texture storage.

## Recursive triangle packets

`RCpolyF3`, `RCpolyFT3`, `RCpolyG3` and `RCpolyGT3` in psx.c/h subdivide a prepared triangle using the existing GTE and GPU packet-link owners. Each takes a native writable `uint32 *work`, a numeric guest `scratch` base and an optional native `uint32 *ordering_slot`, and returns the advanced native work cursor. A null ordering_slot uses the numeric guest slot stored at scratch+20; a nonnull slot supports native ordering tables without truncating a host pointer into guest memory.

The caller supplies positive depth at scratch+0, unsigned viewport width/height at +4/+8, CLUT/page halfwords at +12/+14, flat color/command at +16 and a guest OT slot at +20. Three initial 24-byte vertex records normally occupy +24/+48/+72, with guest pointers to them at +168/+172/+176. Each vertex contains signed16 XYZ at +0/+2/+4, unsigned UV bytes at +8/+9, RGB bytes at +12..14, packed SXY at +16 and unsigned depth at +20. Gouraud emission also writes the command byte into the first vertex at +15.

Scratch recursion starts at +96 and uses an 88-byte node per level. Provide at least `96 + depth*88` writable bytes, keep initial vertex records outside recursion nodes, and keep packet and OT storage disjoint from scratch and each other. For depth d, provide capacity for up to `4^d` packets, each 20/32/28/40 bytes for F3/FT3/G3/GT3 respectively. Native packet storage follows the existing GPU link registration/lifetime contract; guest-backed work must be a bounded native mapping. The returned pointer stays in the supplied work allocation. Zero depth aborts; invalid storage is not a successful empty draw.

These entries retain arithmetic-shift midpoint rounding, unsigned UV/RGB averages, the four leaf/recursive triangle orders, cached SXY use and the complete prior OT word ORed with packet length. They do not add a leaf NCLIP or GTE FLAG rejection. They consume and change the shared GTE state without restoring it. Guest recursion RA slots and CPU call registers are replaced by the native ABI. Existing GsA4div and gs_subdivision consumers are unchanged. Native compilation, original-byte comparison fixtures and rendering integration remain required before runtime acceptance.


The typed RCpolyNative(work, input, vertices, nodes, node_count, ordering_slot, kind) entry uses that same recursive core. RCPOLY_INPUT carries depth, unsigned viewport extent, CLUT/page and flat RGBC. RCPOLY_VERTEX carries an SVECTOR, UV, RGBC, packed screen XY and unsigned depth. RCPOLY_NODE owns three midpoint vertices and three native source pointers; native layouts are not serialized scratch records. Select RCPOLY_F3, RCPOLY_FT3, RCPOLY_G3 or RCPOLY_GT3.

Supply three mutable initial vertices and an initialized, writable array of at least input.depth nodes. Initialize nodes to zero before first use. Input, vertices, nodes, packet storage and OT storage must be disjoint and valid through this synchronous call; none of their pointers are retained afterwards. The work pointer and native ordering slot must be nonnull. Zero depth, insufficient node_count, a null required argument or an invalid kind aborts. Packet capacity and registration remain the caller's responsibility under the same depth/packet-size rule above; node_count bounds nodes, not packets.

Native execution performs no guest memory access. It changes GTE, native midpoint/source records, first-vertex command bytes, packet words and the supplied OT slot. Unused native coordinate padding is not guest scratch state; the GTE consumes only signed16 Z from its second vector word. The old four APIs retain numeric scratch addressing and guest writes through SDK-private record access in the single core. Compiler, legacy scratch, native packet/GTE and rendering checks remain required for this extension; source projections alone are not runtime acceptance.

## Native ClearImage2

- `ClearImage2(PSX_RECT *rect, uint8 r, uint8 g, uint8 b)` owns the native GPU clear packet and returns0 after `DrawOTag`. Null rectangles and packet-range registration failure abort; no game DRAM binding is required
- Clamp width/height in the supplied rectangle to0..`GPU_VRAM_WIDTH-1` and0..`GPU_VRAM_HEIGHT-1`. Preserve the original low16-bit XY/size packing, E1bit0x400 and draw-mode flags
- For x/width aligned to64 pixels use the GPU fill command. Otherwise submit a tile with full draw area and zero offset, followed by captured draw-area/offset restoration. Keep mask-clear and packet order; do not replace this path with `ClearImage`
- Packet storage is shared static14-word state, rewritten for each selected path. Registration occurs on every call. Preserve the existing `DrawOTag` lifetime/reentrancy contract; this migration does not change GPU/OGL algorithms or establish complete PsyQ equivalence

## GPU environment and GTE readback

- `GetDrawEnv(DRAWENV *output)` copies the current92-byte environment from the bound PsyQ cache or the same GPU owner's native `PutDrawEnv` cache and returns `output`. Null output or no native environment returnsNULL without writing output. GPU resets invalidate the native cache
- `ReadColorMatrix(MATRIX *output)` reads controls16..20 into the first20 bytes, then21..23 into the final12 bytes. Preserve matrix padding and far-color fields; no GTE state is changed
- `SetFogFar(distance, projection)` uses wrapped32-bit negative distance shifted6, signed division and DQA/DQB writes. DQB is0x01400000. Division by zero or INT_MIN/-1 aborts; this API is not interchangeable with `SetFogNear`
- Verify `python -B tools/tests/graphics_readback_sdk_test.py --architecture x86 --output OUTPUT` and repeat with `--architecture x64`. The isolated fixture checks actual publication/getter functions, GTE accessors, matrix bytes, fog arithmetic and trap boundaries. Raster consumers use a test sink; reset invalidation is checked statically, not by a game/render/Web run

## Native draw observation

`gpu_set_draw_observer` publishes decoded primitives in submission order with the effective draw clip, texture window, page, palette and mask. A null primitive reports a command the observer cannot represent. Observation does not take ownership of rasterization or device state. The callback must return without submitting further GPU draws.

During the callback, `gpu_draw_observer_source` returns the native linked packet identity when available. Its optional part index identifies the quad half or the segment of a Gouraud polyline. Quad part zero uses corners 0, 1, 2 and part one uses corners 1, 2, 3. Gouraud segment N uses corners N and N+1. The part index keeps its original value when earlier parts are culled. The packet identity is borrowed for the duration of the callback.

`gpu_observe_vram_copies` optionally reports the decoded source rectangle and destination coordinates of a GP0 MoveImage in draw order. The observer context and active section are shared with the draw observer. Installing a draw observer clears the copy callback. Without a copy callback, an observed copy retains its ordinary null draw notification.

`gpu_set_linked_tag_observer` optionally observes each admitted native linked tag before its commands, including empty ordering-table/group tags. Its independent context and borrowed tag identity let a game place native scene groups at its own authored boundaries without decoding GPU primitives. It does not observe guest-only tags or deferred software replay. The callback must not modify tags, submit GPU work or replace the active observer during traversal. Passing NULL unregisters it; the default is disabled. It neither changes draw-observer sections nor takes ownership of raster, presentation, VRAM or command state.

`gpu_get_scanout_rect` reads the dimensions and VRAM origin of the enabled RGB15 scanout, including the current display offset. The origin can be negative when the display offset exposes the black border.

## Bounded native primitive submission

`gpu_packet_alloc(bytes)` allocates uninitialized, four-byte-aligned native packet storage and registers its rounded-up span with the existing GPU packet-link owner. Zero, sizes above the six-MiB native link window and allocation/registration failure return NULL. `gpu_packet_free(NULL)` is harmless; other frees require the exact live allocation returned by this API. Interior, unknown, already-freed and statically registered pointers abort. Do not pass these allocations to ordinary free/realloc.

The caller must finish every GPU reader, queued ordering-table reference and paused traversal before freeing. Free removes the mapping before releasing storage; native links can then be reused, so stale tags are invalid. No synchronization, completion callback or wait is introduced. Existing `gpu_register_packet_range` and `_at` remain borrowed static registrations; matching registration does not transfer ownership. All ranges share one dynamically sized registry, sorted by link; first-fit allocation reuses free native link spans without the former 32-registration cap. Static registrations and live owned mappings persist across ResetGraph. This source-level API still requires consuming-game lifetime checks and final native/Web validation.

`MargePrimNative(first, second)` borrows two readable and writable four-byte-aligned native packet headers. It reads their high-byte lengths in order, rejects a combined length greater than sixteen with -1 and no writes, or writes the combined length to the first header then clears the second header and returns zero. Exact self-aliasing follows that same order. Null or unaligned headers abort before access. Only the headers are accessed; the caller owns the payload layout and lifetime. It shares the length rule with guest-address `MargePrim`, whose bus-access order is unchanged, and neither submits GPU work nor invents guest addresses.

`DrawPrimNative(primitive, bytes)` borrows one four-byte-aligned native packet for the call. Its header's high byte declares the following word count; the complete declared payload must fit `bytes`. Null, unaligned, short-header and oversized declarations abort before synchronization, observation or drawing. It uses the existing `DrawSync(0)` and primitive decoder, without mapping a host pointer into guest RAM. With a transfer observer it reports GP1 DMA-off followed by each GP0 payload word, including DMA-off for an empty packet. It does not report guest packet-memory reads, validate every GP0 command before delivery or retain the packet. Existing `DrawPrim` guest-address observation is unchanged.

`PutDrawEnvNative(environment)` uses the existing draw-environment command generator, raster owner and cache publication. Null returns NULL. Native transfer observation reports the generated six or nine GP0 words through the same port path; it does not invent a guest DMA address. An active guest linked-submit provider is unsupported and aborts before changing the environment or GPU state. Existing `PutDrawEnv` and guest environment entrypoints retain their DMA/guest-span observation. These APIs do not emulate original stack identities or device timing. The isolated `tools/tests/test_native_packet_submission.py` check covers bounds, observation order, unchanged legacy routes, cache publication and linked-provider rejection; its raster sink is not rendering evidence.

## Native LIBGS phase entrypoints

`GsCOORDINATE2` and `GsVIEW2` are native runtime objects with pointer-width parent/child links. They are separate from the existing numeric guest coordinate wire layout. `GsInitCoordinate2` writes the identity local matrix, parent and zero flag, then updates a non-null parent's child link; the caller initializes and owns the remaining fields and keeps all borrowed objects alive. A native parent is null or a valid coordinate object, never an integer sentinel cast to a pointer.

`GsGetLw` shares the existing bounded100-node coordinate traversal and cache algorithm with `GsGetLs`/`GsGetLws`; native objects use their fields while existing guest entries retain their wire codec. Exact output alias with a coordinate matrix is supported. `GsSetView2` installs its matrix in the existing GS view owner, applies the inverse parent-world transform when present and publishes the saved view. These entries require initialized LIBGS state and use the same GS frame serial as the existing APIs. No second view/cache owner or game-specific memory binding is introduced. Source integration is static-only; native compilation, cache/lifecycle/alias scenarios and consumer rollout remain unverified.

`gs_initialize_display_phase(width, height, mode, dither, rgb24, reset_graph)` updates only the existing GS draw/display environments and mode. A nonzero reset_graph selects ResetGraph(3) when mode bits4..5 are3, otherwise ResetGraph(0); zero retains SetDispMask(0). It publishes PutDrawEnv before PutDispEnv and returns the borrowed display-environment pointer. PAL initialization retains its existing screen offset and pad behavior. Define XPORT_GS_DISPLAY_RESET_PSYQ43=1 consistently to select this reset policy in GsInitGraph; its default branch and later geometry/matrix/buffer phases retain their previous behavior.

`gs_initialize_display_environment(width, height, mode, dither, rgb24)` performs that same draw/display publication without ResetGraph or SetDispMask. A caller with a separately owned reset/callback boundary performs it first. `gs_initialize_display_phase` delegates here after its unchanged reset/mask selection. No callback or timing hook is installed.

`gs_initialize_viewport_phase(width, height)` resets the existing matrix phase, sprite offsets, projection center, clip and clear-packet command bytes, then returns1. It preserves active page and page origins and does not publish GPU environments. `gs_initialize_graphics_phase(width, height)` performs the existing geometry initialization, selects active page0, calls the viewport phase, then publishes clip and projection offset. GsInitGraph delegates its existing post-display sequence to this phase.

`GsInitGraph2(width, height, mode, dither, rgb24)` updates draw tpage/dither/dfe/isbg, display dimensions/interlace/RGB mode and the existing GS mode, then runs the viewport phase and returns1. It performs no reset, display publication, geometry initialization, buffer selection or page-origin change. Dimensions are16-bit, matching the PsyQ boundary. Callers preserve the subsequent buffer definition and projection publication phases.

`gs_publish_display_buffer()` selects the current active page origin in the existing display environment and returns the result of PutDispEnv. `gs_finish_display_swap()` enables display, advances the existing frame serial, toggles the active page and publishes clip then projection offset. GsSwapDispBuff calls these phases consecutively and retains its previous return value. A port may perform its existing timing update between these phases; neither phase introduces synchronization, callbacks or a second owner. Call each phase once in order for a swap. These extracted interfaces and GsInitGraph2 are source-integrated only; consumer and runtime validation remain pending.

GsSetDrawBuffOffset delegates to the existing gs_apply_center owner only. Mode4 updates the active draw-buffer offset and publishes PutDrawEnv while clearing native sprite screen offsets. Other modes send the full signed sum of center and inactive buffer to SetGeomOffset before retaining its low16 bits in the existing screen-offset fields. It does not reinitialize buffers, clipping, frame count or matrices.

`GsSetDrawBuffClip()` publishes the existing GS clip plus the active page origin through the existing `gs_apply_clip` operation and returns its borrowed `DRAWENV`. It does not select a page, update projection offsets or advance the frame. `gs_get_draw_environment()` returns a read-only borrow of that same process-lifetime GS environment, including changes not yet published to the GPU. It is distinct from the last GPU `PutDrawEnv` cache. Initialization and later GS calls overwrite its fields in place; the caller must not free it or assume a snapshot.

`gs_get_buffer_origin(page, origin)` copies the two signed16-bit coordinates of GS page0 or1 into caller-owned writable `sint16[2]`; any other page aborts. `gs_get_screen_offset(offset)` copies the existing derived GS signed16-bit screen-offset pair into a writable `sint16[2]`. These getters do not initialize GS, publish GPU/GTE state, invoke callbacks or create additional state owners. Callers preserve the GS initialization and buffer-publication order. These interfaces are source-integrated only; consumer migration and native runtime checks remain separate.

`gs_projection_center()` borrows the existing mutable signed16-bit center pair from the LIBGS owner, with process-state lifetime. Component writes change only that owner, just like GsSetOrign; they do not publish GTE/GPU state, select buffers or invoke callbacks. Existing initialization resets or replaces the values in place, without invalidating the pointer. Preserve the existing draw-buffer-offset publication phase. The pair is distinct from the derived GTE offset and raster draw offset; there is no guest-memory binding or additional center owner. Source integration is static-only; consumer/native execution remains unverified.

gs_initialize_geometry_phase calls InitGeom, SetFarColor(0,0,0), SetGeomOffset(0,0), then clears only the existing LIBGS screen-offset pair. GsInitGraph uses this extracted phase in its prior position; calling the phase directly does not reset world/light/view/clip/buffer ownership.

`gs_initialize_matrix_phase(width, height)` narrows dimensions to16 bits, updates existing screen dimensions, rejects zero width, resets the existing world/screen/light sources and restores the current GS frame serial to1. The screen aspect coefficient retains `(height << 14) / width / 3`. Bound light sources stay the same objects and are reset in place. `GsInitGraph` delegates its matrix phase to this entry; callers must preserve geometry/display/buffer initialization order.

`gs_advance_frame()` increments the existing GS frame serial and maps wraparound zero to1. It performs no swap, synchronization or callback; `GsSwapDispBuff` retains its existing call order around this phase. Native consumers must advance this same owner rather than maintaining a guest-memory serial mirror.

`GsFOGPARAM` is a pointer-free native fog descriptor with signed16-bit DQA,32-bit DQB and byte RGB fields consumed by `GsSetFogParam`. It is separate from view ownership; the caller initializes the fields before publishing the borrowed descriptor.

`gs_get_view_matrix()` borrows the existing mutable current-view `MATRIX` with process-state lifetime. Assignments change only that owner, leaving the SDK saved-view snapshot intact; they do not publish GTE registers or invoke callbacks. A later view API may overwrite the matrix in place. The caller must preserve LIBGS initialization/publication order and keep separately owned snapshots separate. No numeric guest mapping or additional view owner is introduced.

`gs_get_light_directions()` borrows the currently bound mutable native direction matrix. LIBGS initialization or an explicit `gte_bind_gs_light_matrices` binding must precede it; an absent binding aborts. The pointer belongs to that binding and must not be freed or retained across rebind/owner release. Field edits do not publish GTE state by themselves. This entry adds no copy, matrix owner, callback or game-memory mapping.

GsSetLightMatrix2 requires a writable native MATRIX and the direction matrix installed by gte_bind_gs_light_matrices. It delegates in-place multiplication to MulMatrix2, then publishes that same resulting pointer through SetLightMatrix. It does not use the nonmutating GsSetLightMatrix path or save/restore the intervening GTE state.

gs_set_color_matrix requires a readable native MATRIX and the existing bound color source. It copies the complete32 bytes, including native padding and translation, into that same source before SetColorMatrix. Exact self-alias is supported without memcpy; other inputs must be disjoint from the destination object. The caller's matrix is not changed. No new matrix owner, device/math algorithm or callback registry is introduced. Native Debug/Web execution and rendering remain separate verification.

## Native GTE render contexts

- Data register23 (RES1) retains a full32-bit value through `xport_gte_read_data`/`xport_gte_write_data`. It does not affect GTE arithmetic. Native context save/restore includes it; `PsxGteSnapshot` remains unchanged
- `psx_gte_save_context(PsxGteContext *context)` captures native GTE registers,screen-offset fractions and LZCS/LZCR into caller-owned storage
- `psx_gte_restore_context(const PsxGteContext *context)` restores that complete register context directly;do not reconstruct it by replaying register writes because SXYP,IRGB and read-only aliases have write side effects
- Null arguments are no-ops. Neither operation executes a GTE command,dispatches a callback or accesses game memory

The new context does not include the PsyQ SDK matrix stack,game matrix slots or lighting owners;save those separately when a replay uses them

### python

- Use a saved caller context around isolated OG render calculations. Restore it before returning;do not change simulation time or repeat gameplay updates to rebuild a render result
- Verify `python -B -m unittest tests.test_gte_context tests.test_gte_scale tests.test_gte_math_sdk -v` from tools. The context check covers all readable data/control registers,fractional screen offsets,FIFO/IRGB aliases,LZ state and nested restores

## SquareRoot0

`SquareRoot0` publishes the full signed input through the existing GTE LZCS register and reads LZCR before every return, including zero and all-one inputs. Scalar table selection and normalization retain their previous behavior; no GTE context is saved or restored.


## SquareRoot0Unsigned

SquareRoot0Unsigned(uint32 input) returns the shared PsyQ table-quantized square-root approximation over the full unsigned32 domain. It shares the SquareRoot0 core and immutable192-entry coefficient owner, with no guest address or caller coefficient table. For input0..7FFFFFFF its result and GTE effects match SquareRoot0. For bit31set it selects unsigned normalization128..255 and coefficient indices64..191; it never reads the signed sine prefix.

Every call publishes the original full input to GTE LZCS and reads rawLZCR before any return, including0/FFFFFFFF. Unsigned leading-zero selection is local CPU state; the observable GTE LZCS/LZCR values are not rewritten to the local unsigned count. No GTE context restore, command, floating-point operation, callback, allocation or extra device state is introduced. Existing signed SquareRoot0 and numeric SquareRoot0PSX retain their previous behavior. This entry is an unsigned mathematical contract, not equivalence to binary-layout-dependent signed-prefix reads. Native compilation and signed/unsigned coefficient/GTE/consumer checks remain required before runtime acceptance.

## SquareRoot0WithNegativeTable

`SquareRoot0WithNegativeTable(uint32 input, const sint16 negative[192])` writes the full input through existing GTE LZCS and reads LZCR before testing for zero. It uses the shared positive square-root coefficients and caller-owned signed coefficients for normalized negative indices -256 through -65. Every negative input requires a readable 192-element native array, including `FFFFFFFF`; positive and zero inputs do not read that array. Coefficients are read-only and are not retained.

Arithmetic uses the original 32-bit wrapping and masked shifts. The zero test is on the full input, so `FFFFFFFF` uses `negative[0]` and a final left shift of 31. No GTE command, callback, allocation, guest-memory lookup or additional device state is introduced. Existing `SquareRoot0`, `SquareRoot0PSX` and `SquareRoot12` behavior is unchanged. Caller-specific coefficient provenance and current verification limits belong to the consuming project.

## GPU reset and status boundaries

- Genuine PsyQ `_status(void)` reads GP1/status at1F801814. P2 status-bit31 wrapper has no driver argument:its original omitted prelude loads a fixed jump table,not an object parameter
- P2 queue reset retains ordered DMA/DPCR/GP1 writes at confirmed physical device ports and local saved IRQ mask. Unread legacy guest queue indices,command workspace,environment/dimension/cache clears are retired;shared native raster state and original callback owner remain authoritative. Optional guest observation bindings for other consumers are unchanged
- P2 mode0 reset specialization still awaits full SDK consolidation. No runtime-equivalence claim

`gpu_get_display_enabled()` reads the existing display-mask owner shared by native `SetDispMask` and GP1 port writes. It requires no guest MMIO binding and does not advance scanout. Fullscreen FMV uses this query to preserve the display mask; genuine PsyQ `_status` retains its guest port contract.

## Native GPU control cache

GpuPsyqStateBinding.native_state optionally borrows one GpuPsyqNativeState owner for the typed DRAWENV/DISPENV caches, video word and graph/reverse bytes. Keep this object alive until rebinding/unbinding. A nonnull native_state replaces the first five guest-address fields; optional gp1_shadow retains its existing guest-span contract. The binding stays active, preserving bound reset/GP1/observation branches. A null native_state preserves all original six-address validation and access paths. Initialize omitted native fields to zero

GpuPsyqStateBinding.native_graph_type optionally borrows the public uint32 graph-type word; GetGraphType returns its low unsigned byte before the legacy xport_gpu_graph_type_address selection. This pointer is independent of the internal graph_type byte. With no native pointer, existing guest-address and zero/native-default behavior is unchanged. These are storage bindings, not additional GPU/device algorithms


- `GpuGraphControl gpu_graph_control` owns byte-sized graph type,queue flag,reverse flag and256 command bytes.
- Genuine PsyQ `_ctl(command)` writes GP1 port1F801814 before caching its low byte by command>>24;`_getctl(index)` returns the zero-extended cache byte. Invalid indices>=256 abort instead of reading unrelated memory. Direct queue-reset GP1 writes bypass this cache as in the original

Existing guest observation bindings remain separate contracts;full shared LIBGPU ownership and snapshot compatibility policy are not declared complete

`gpu_get_display_timing` copies the current GP1 mode, horizontal range and vertical range into a borrowed `GpuDisplayTiming` output. It returns zero for a null output and one after producing all five words. Values come from the existing GPU port/scanout owners; the call does not advance scanout, change phase, reset counters, dispatch callbacks or retain the output. Consumers select their existing clock configuration from these actual accepted fields rather than reconstructing ranges from `DISPENV`.

## Legacy PsyQ display origin

`gpu_psyq_display_origin_x(environment, graph_type_address, reverse_address)` implements the stateless legacy `get_dx` boundary over existing guest storage. The environment supplies signed16 x at offset0 and width at offset4. Type1 reverse returns1024-width-x; type2 reverse returns1024-width/2-x, and type2 forward returns x/2. Signed division truncates toward zero. Other types and forward type1 return x. Each call freshly reads the graph byte, then the reverse byte only for types1/2, then the required halfwords in original order. All addresses must remain valid for those accesses; the API owns no state, emits no GPU commands and publishes no display cache.

## PsyQ 4.3 display environment profile

Define XPORT_GPU_DISP_ENV_PSYQ43=1 consistently for a consuming native/Web build to select the reviewed mode-dependent horizontal table, signed screen scaling and clamps in the existing PutDispEnv owner. Mode changes send command08 before ranges06/07, set pad0=8 to force those ranges, then retain the video byte in the published20-byte environment. Origin05 is always sent first. Native reverse uses the existing gpu_graph_control owner; bound observation retains its configured reverse source. No second cache or device owner is allocated.

The default branch is byte-preserved. The profile retains the existing native first-use/cache-invalidation force, graph-type/video validation, observer path, cache publication and display presentation. It does not claim malformed or zero-extent cold-cache equality, observer-side state mutation, pixels or timing. Initializing an original numeric SDK cache is not required. Consumer fixtures/evidence and final Debug/native/Web verification remain separate from this API contract.

## Native PsyQ 4.3 reset profile

Define XPORT_GPU_RESET_PSYQ43=1 for ResetGraph with the existing unbound synchronous native backend. The profile applies only when no PsyQ observation binding, transfer observer, linked-submit/sync provider or legacy soft-reset queue indices are configured; every other backend retains its existing branch. Mode classification uses the low three bits. Modes0/3/5 initialize the existing callback owner, clear graph debug/reverse/type, enable the graph queue and invalidate the native draw/display environment caches. Modes0/5 reset through the existing GPU port owner and clear the existing256-byte command cache. Other modes acknowledge the GPU interrupt and clear its command FIFO through that same owner, preserving the SDK flags/cache; mode3 also uses this soft device reset.

The native GPU type remains0. Modes0/5 retain headless success and window-initialization failure(-1); mode3 retains its existing no-window-creation behavior. No guest SDK environment, DMA queue, interrupt-mask mirror or hardware type probe is introduced. The default branch and all bound/provider paths are unchanged. Original RAM layout, diagnostics, hardware timing, renderer/provider teardown and final native/Web execution are separate contracts.

## Native GPU debug ownership

- `graph_debug_level` in `psx_gpu.h` exposes the existing single SDK owner;`SetGraphDebug` and portable GPU scalar storage retain their current sint32 contract. Original byte-oriented consumers read its low uint8 value directly;do not add a DRAM mirror or invented getter

SetGraphReverse/SetGrapQue omitted IDA preludes read this state;their native entries take only the actual reverse/enabled argument.

- Native debug/reset and ABI changes are unverified pending final Debug x86;GPU queue/cache/other environment ownership remains separate migration work

## Graphics presentation

### Color and alpha fog
- `vid_fog(fog)` enables two-stage fog for subsequent custom-shader draws in the active frame. Supply `VID_FOG` with radial world distances `0 < near_dist < far_dist < horizon_dist`, normalized RGB `color`, and positive `focal[2]` matching the current projection (`clip.x = camera.x * focal[0]`, `clip.y = -camera.y * focal[1]`, `clip.w = camera.z`). `vid_fog(NULL)` disables it. Each draw snapshots the parameters
- The vertex shader reconstructs camera-space position and computes its length. It clamps logarithmic coefficients `log(max(d,near)/near)/log(far/near)` and `log(max(d,far)/far)/log(horizon/far)`, then squares each to reduce early fog density. Rasterization interpolates the coefficients; the fragment shader performs no distance, logarithm or smoothstep calculation. This approximation depends on polygon tessellation
- Custom fragment shaders call `vidFog(color)` after computing their surface color. Opaque/alpha RGB first blends into the supplied fog color; alpha then fades to zero using the second coefficient. Fully transparent fragments are discarded before depth writes. Additive/subtractive materials fade RGB toward zero using the first coefficient. Default VID shaders do not apply fog
- Fog-enabled opaque custom-shader materials use ordinary source-alpha blending; other blend modes and depth-write policies remain intact. Render horizon first and disable fog before UI. The second range reveals existing framebuffer contents, including any earlier geometry; no background texture, GPU copy or extra texture sample is used
### HD float transforms

### xport

`xport.h` defines `VEC3F` (`x/y/z`, `v[3]`) and `QUATF` (`x/y/z/w`, `v[4]`). `psx.h` defines `VECTORF` (`vx/vy/vz`) and `MATRIXF` (`float m[3][3]`, `float t[3]`). These types and the float operations in `psx.c` serve HD rendering only. Consuming projects retain their integer physics, collision, AI and simulation state; HD reads a simulation sample and must never write float transform results back to it.

Float coefficients use identity `1.0f`, translations use world units, and rotation angles use radians. Convert encoded assets and simulation inputs at the consuming game's render boundary. Build float poses from source angles, quaternions or basis vectors; converting a completed fixed-point render matrix is not a completed HD migration. Float operations accept valid finite inputs and non-null pointers, do not use the COP2 register bank, and do not emulate fixed-point rounding, wrapping or saturation.

### ApplyMatrixf

`ApplyMatrixf` applies the 3x3 part only; `RotTransf` also adds translation. `MulMatrix0f(left, right, dst)` computes `left.m * right.m` and preserves `dst.t`; `MulMatrixf` writes the left operand and `MulMatrix2f` writes the right operand. `CompMatrixf` composes both rotation/scale and translation. `TransposeMatrixf` transposes only the 3x3 part and preserves destination translation. All these operations support destination aliasing an input. `IdentityMatrixf` resets both rotation and translation.

### RotMatrixf

Axis rotations premultiply the 3x3 part and preserve translation. `RotMatrixf` builds `Rx * Ry * Rz`; `RotMatrixYXZf` builds `Ry * Rx * Rz`; both preserve destination translation. `ScaleMatrixf` scales columns, and `TransMatrixf` replaces translation. `NormalizeVectorf` returns the original length and outputs a unit vector; zero input outputs zero. `NormalizeQuatf` returns the original norm and outputs a unit quaternion; zero input outputs identity quaternion. `MulQuatf` uses Hamilton multiplication and supports in-place destinations. `QuatMatrixf` normalizes the input orientation, builds its 3x3 rotation and preserves translation.

### OuterProductf

`OuterProductf` computes a cross product and supports destination aliasing either input. `ProjectVertexf` projects an already transformed camera-space vector. `RotTransPersf` first applies the supplied matrix, then delegates to `ProjectVertexf`. Both projection entries return homogeneous clip coordinates, retain float depth in `w`, and reverse camera Y for OpenGL/WebGL presentation. Callers supply focal coefficients and `0 < near_z < far_z`. Near/far map to NDC depth -1/+1. They perform no perspective divide, viewport rounding or visibility rejection; the renderer owns clipping and viewport policy.

### python 2

Run `python -B xport/tools/tests/gte_float_test.py --output PROJECT_ROOT/status/audits/vid` on a Windows MSVC host. The fixture compiles the exact current float function closure with `/Od /MDd /D_DEBUG` and enabled assertions. It checks rotation order, composition, in-place aliases, fractional vectors, normalization, scale, projection planes and quaternion poses. It does not prove game integration or a complete runtime COP2 snapshot comparison.

The shared shader-only VID interface, OpenGL/WebGL build inputs, resource ownership and OG/HD transition contract are in [VID.md](VID.md).

Gouraud GP0 `50/52` lines and `58/5A/5C/5E` polylines use the same native integer color interpolation, clipping, draw offset, mask and semitransparency path. Polyline parsing respects packet length and terminators; shared endpoints blend once. The GPU observer fixture covers G2/G3/G4 colors, joints, terminators, clipping, offset, masks and blending; this does not establish hardware-exact line coverage or interpolation.

## Native screen matrix readback

`gs_get_screen_matrix(MATRIX *output)` copies the current screen/aspect matrix owned by the existing GS state. `GsInitGraph` initializes this matrix from the screen dimensions. The caller supplies a writable, nonoverlapping 32-byte native `MATRIX`; the copy includes padding and translation. The getter changes no GS or GTE state and invokes no callbacks.

## Native display screen rectangle

`gs_set_display_screen(const PSX_RECT *screen)` copies the four signed 16-bit fields into the existing GS display environment. The caller supplies a readable native rectangle. `GsSwapDispBuff` publishes the saved rectangle through its existing `PutDispEnv` call. The setter itself only updates that owner.

## Native INTPL and unmodulated lighting commands

- Entry: existing `xport_gte_execute` in `src/psx.c`; commands INTPL `0x11`, NCS `0x1E` and NCT `0x20`
- Reuse the existing GTE state, matrix, MAC/IR overflow and saturation, RGB FIFO and FLAG primitives; honor both shift and lm bits
- INTPL retains signed 32-bit far-color registers and saturates the intermediate signed difference before interpolation
- NCS performs the light and color transforms without color modulation; NCT applies those stages to V0, V1 and V2 with cumulative FLAG and ordered RGB FIFO updates
- Existing public `gte_intpl12`, color-modulated helpers and register/state ownership remain unchanged
- AC3 authorization and bounded register validation: consuming project `status/native-sdk-migration/native-gte-operation-route-proposal.json` and `native-gte-added-ops-test.json`; these fixtures do not establish hardware timing or full-game equivalence

## Native packed-color GTE access

- Entry: existing `xport_gte_write_data/read_data` in `src/psx.c`
- Writing IRGB data register28 unpacks the low15 RGB555 bits into current IR1, IR2 and IR3 scaled by128; high input bits are ignored
- Reading IRGB28 or ORGB29 derives RGB555 from signed IR1/2/3 divided by128 and saturated to0..31; ORGB writes preserve state
- These accesses preserve MAC, RGB FIFO, FLAG and all other state; no separate IRGB storage, memory domain or driver is introduced
- AC3 authorization and bounded validation: consuming project `status/native-sdk-migration/native-gte-packed-color-proposal.json` and `native-gte-packed-color-test.json`; actual game scenario acceptance remains separate

## Batched triple projection

- `RotTransPers3N(vertices, screen_xy, depth, flags, groups)` in `psx.h`/`psx.c` uses the existing `gte_project3_full_depth` and GTE state owner
- Each group consumes three contiguous8-byte `SVECTOR` values and writes three packed32-bit XY values, three unsigned16-bit full depths and one16-bit `FLAG >> 12`
- Buffers must cover `max(groups,1)` groups; zero and negative counts still process one triple. `INT32_MIN` aborts after projection before output stores
- Stage each complete input triple before projection and publish XY, depths, then flags; later groups observe any earlier output alias writes
- Validate packed widths, alias order, nonpositive counts and same-owner GTE state with `python -B tools/tests/gte_batched_projection_test.py --architecture x86 --output OUTPUT` and the equivalent x64 command
- Fixtures establish the API contract; game rendering, Web behavior and original hardware timing require separate verification

### psx_identity_matrix

`psx_identity_matrix` is the immutable fixed-point identity MATRIX with diagonal4096 and zero translation. `psx_identity_rotation_words[5]` is the same rotation in packed GTE control-register order,including zero upper padding in the fifth word. Use the matrix for native PsyQ matrix inputs and the words for packed register/record copies;neither depends on a consuming game's DRAM or executable tables. Preserve non-const SDK signatures by passing a local matrix copy when required;do not cast away const.

### FIELD_RATE

`FIELD_RATE` remains the nominal SDK rate. The default physical VBlank ratio follows DuckStation: FIELD_RATE=50 selects 53203425/(3406*314) Hz (PAL); FIELD_RATE=60 selects 53693175/(3413*263) Hz (NTSC). Other rates retain FIELD_RATE/1. Explicit FIELD_RATE_NUMERATOR / FIELD_RATE_DENOMINATOR overrides remain supported; define both for a custom profile. Native VBlank polling, field pacing, GPU skip deadlines and Windows-null/Web PCM counts share this ratio. xport_frame_fract(uint64 *idx) returns the phase and publishes the frame index from one timestamp; xport_frame() returns only the absolute physical field index from the same calculation. xport_timer_wait_frame(target_field) checks that index after each Sleep(1) on Windows or emscripten_sleep(1) on Web; an already reached target returns immediately. No inverse field-to-time conversion or accumulated rounded periods are used. Consumers use these helpers for logic indices and interpolation phases; nominal SDK tick constants remain unchanged.

### xport_gte_execute

GTE `xport_gte_execute` supports GPF (0x3D) and GPL (0x3E), preserving sf/lm, 44-bit MAC overflow, IR saturation and RGB FIFO/code. Verify from tools with `python -B -m unittest tests.test_gte_scale -v`. BIOS `InitPAD` accepts a null/zero unused second port without publishing into DRAM0; enabled buffer validation is unchanged. Verify with `python -B -m unittest tests.test_bios_pad_optional_port -v`. These changes add no bindings or required consumer migrations.

## Modules

Native and Web execute every submitted GPU frame. Blocking `VSync(0)` and `VSync(n>1)` count fields since the preceding completed native blocking wait; fields already delivered by event polling or query modes satisfy that wait. Every completed blocking wait updates its counter. Query modes and provider-bound/SDK-sampled waits retain their contracts. GPU primitives, OT passes, background fills, ClearImage, menu clearing and presentation are not suppressed based on elapsed host time. Hardware interlaced field behavior and the explicit OG/HD raster switch remain unchanged.

## gpu_observer_test 2

Validate GPU raster/state/transfers with `gpu_observer_test.py --configuration Debug`, VSync binding isolation with `--fixture vsync_callback`, and native/Web waits with `python -B -m unittest tests.test_native_timing tests.test_web_timing` from `tools`. Use project-specific final verification gates when required; no gameplay equivalence is implied by isolated fixtures.

## gpu_frame_begin

`gpu_frame_begin` and `gpu_frame_end` bracket a complete host frame across blocking VSync and every viewport/OT submission. `gpu_present` suppresses output while a scope is active; call it after the final end to display completed pixels. Scopes nest, do not suppress GPU commands or transfers, and reset on GPU reset/load. A game that presents explicitly can call `psx_native_set_vblank_present(0)` to disable implicit scanout from native VBlank polling. This leaves VBlank processing, explicit `gpu_present` calls and fullscreen movie presentation active.

## GsSPRITE

`GsSPRITE` is the pointer-free36-byte PsyQ sprite descriptor from `libgs.h`. The shared record uses fixed-width xport aliases: attribute at0, x/y at4/6, w/h at8/10, tpage at12, u/v at14/15, cx/cy at16/18, RGB at20/21/22, mx/my at24/26, scalex/scaley at28/30 and rotate at32. Native game list links and draw priority belong outside this descriptor. Existing `GsSortSprite`/`GsSortFastSprite` interfaces and algorithms are unchanged. Static field/layout review does not replace final compiler and execution checks.

## GsSortGLineNative

`GsGLINE` is the pointer-free20-byte LIBGS descriptor: attribute at0, signed16-bit x0/y0/x1/y1 at4/6/8/10, and RGB0/RGB1 bytes at12..17. Game list nodes belong outside it. `GsSortGLineNative(line, ot, priority)` emits the LIBGS gradient line with drawing-mode prefix using the existing native SDK screen offsets/work cursor and bounded OT linker. Negative attribute emits nothing. Coordinates wrap to16bits; attribute bits retain blend/semi-transparency commands. The six-word packet uses a five-word GPU payload, clears the destination OT length and advances the same SDK cursor by24bytes. The unused second-colour command byte is initialized0.

The caller supplies at least24bytes of registered work storage, registered OT tags and a valid priority-offset index, keeping them alive through all readers. No guest binding, separate cursor or rasterizer is introduced. Legacy wire APIs retain their contracts; native use does not synchronize untranslated guest SDK globals. Source integration is not compiler/runtime acceptance.

## GsSortSpriteNative

`GsSortSpriteNative(sprite, ot, priority)` and `GsSortFastSpriteNative(sprite, ot, priority)` borrow a `GsSPRITE` descriptor and a `GsNativeOT` with registered tag storage. They reuse the existing sprite generators, native SDK world/screen offsets, and the work cursor selected by `GsSetWorkBase`. Register work storage and keep packet/OT spans alive through every reader. Normal sorting needs at most40bytes of work space; fast sorting needs24bytes. The normal simple path uses24bytes; rotated/scaled rendering uses40bytes and retains the existing GTE operations. A disabled or empty sprite emits nothing.

Both frontends use the existing bounded native OT linker at `priority - ot->offset` and advance the same SDK cursor. Fast sorting retains its existing addition of the destination tag length to the five-word packet length; normal sorting clears the destination length as before. No guest descriptor, game binding, separate cursor, or renderer is added. Existing wire `GsSortSprite`/`GsSortFastSprite` and guest-bound APIs keep their contracts. Consumers must migrate their SDK world/offset producers as well; these APIs do not synchronize untranslated guest globals. Source integration is not compiler/runtime acceptance.

## GsSortBoxFillGuest

`GsSortBoxFillGuest(binding, box, ordering_table, priority)` emits the existing five-word box packet into the guest work buffer. The native box uses attribute at0, U16 x/y/width/height at4/6/8/10 and RGB bytes at12/13/14. The existing `GsSpriteGuestBinding` supplies guest `screen_offsets` and `work_cursor` addresses; `world` is unused. The ordering table is a numeric guest descriptor. A negative attribute emits nothing; otherwise the guest linker updates its OT tag and advances the guest cursor by20bytes. The binding is borrowed for this call and adds no owner state. `GsSortBoxFill` retains the native work-buffer interface.

## GsSortBoxFillNative

`GsSortBoxFillNative(box, ot, priority)` uses the existing box packet generator with a `GsNativeOT` destination. It borrows the same pointer-free box layout as `GsSortBoxFillGuest`, the SDK native screen offsets and the work cursor selected by `GsSetWorkBase`. A negative attribute emits nothing. Otherwise the five-word packet is linked at `ot->org[priority - ot->offset]`, its OT length byte is cleared, and the same SDK work cursor advances by20bytes. The target index must lie in the declared positive tag count. Register packet and OT storage before linking and keep both alive through all GPU readers.

This frontend adds no state owner or guest binding. The wire-descriptor `GsSortBoxFill` and guest-bound `GsSortBoxFillGuest` retain their interfaces and packet generation. Native descriptor use does not connect an untranslated game's guest cursor or offset globals to the SDK; consumers must migrate those producers too. Source integration alone does not establish compiler or execution acceptance.

## GsSortOtPSX

`GsSortOtPSX(source_ot, destination_ot)` sorts a numeric guest five-word LIBGS ordering-table descriptor into another. It preserves packet-length bytes, follows 24-bit links to the terminal tag and retains alias-sensitive read/write order. The splice uses the previous traversal node, leaving the two reusable SDK terminal packets outside the merged list. Clearing another source table must not truncate an earlier merge. Verify this boundary with `tests.test_gs_sort_ot`. This API requires no new consumer bindings or modules and leaves existing native GPU links unchanged.

## GsClearOtNative

`GsNativeOT` is a host descriptor with pointer-width `org` and `tag`, a tag `count`, and 32-bit `offset`/`point`. It is separate from the five-word guest descriptor accepted by `GsClearOt`, `GsSortOtPSX` and the existing sprite sorters. `org` must lend a mutable registered GPU array of `count` words; count is positive and at most `PSX_DRAM_SIZE/4`. The descriptor does not own or alias tag storage.

`GsClearOtNative(offset, point, ot)` truncates offset/point to16bits, records the last tag and uses `ClearOTagR`. The lowest tag links to the shared immutable four-NOP terminator. Register storage before clearing; keep it alive and unchanged through every reader, merged destination and paused traversal.

`GsSortOtNative(source, destination)` splices source into `destination->org[source->point - destination->offset]`. It traverses the source's depth-zero chain through registered links or guest RAM tags, keeps real depth-zero primitives and excludes the reusable terminator. It uses `AddPrims` and retains both length bytes. Invalid bounds/links or traversal beyond65536nodes abort. Clear a source before its next merge, after all destinations using it finish; clearing a distinct source does not mutate prior merged lists. Existing wire APIs and sprite interfaces retain their contracts.

## GetODE

`GetODE()` returns GPUSTAT bit31 through the existing supplied GPU status source when bound. Native execution owns `GpuScanoutState` in `psx_gpu.c`: GP1 display origin, vertical range and mode configure scanout; the platform timer advances raster ticks at the PAL/NTSC nominal video clocks. Progressive mode uses display-origin plus scanline parity; interleaved mode uses the latched display field within the active range. Native `PutDispEnv` publishes these commands without guest PsyQ bindings. The scanout state, fractional tick carry and native display cache belong to the size-bound GPU snapshot; prior scalar-block sizes are rejected and loading rebases the host timer. This raster-clock model does not establish CPU-cycle, DMA, IRQ or rendering timing equivalence and does not implement a complete native GPUSTAT register. Game code calls only `GetODE`, without host synchronization or guest MMIO reads.

## GsSetFlatLight

`GsSetFlatLight(index, descriptor)` uses the existing integer `SquareRoot0` and wraps the direction square sum and negated fixed-point numerators to 32 bits. Zero length returns `-1` without publishing matrices. Indices `0..2` replace one direction row and one color column; other indices retain both matrices and return zero after color publication. Bind caller-owned native `MATRIX` objects with `gte_bind_gs_light_matrices` before the call and clear the binding before those objects expire. An absent binding aborts. This new entry adds no required consumer symbols or project modules. A translated guest consumer imports and exports its reviewed LIBGS matrices through its own typed adapter. The binding is transient host state and is outside the portable snapshot contract.

## DrawPrim

Native GP0(02) fills in `DrawPrim` and OT execution convert RGB888 to RGB555, align X down and width up to16pixels, mask width/height to10/9bits and wrap coordinates in1024x512 VRAM. Zero dimensions write nothing. Drawing clip/offset/mask state does not affect fills; disabled polygon raster still executes them. Interlaced480i skips the active display-field parity unless draw-to-display is enabled, using existing scanout state. No API/binding/snapshot migration is required. This does not establish GPU-cycle timing equivalence

## psx 3

PsyQ GPU packet types remain declared in `psx.h`. Use their fixed-width fields directly: signed SDK `long` fields require `sint32`, unsigned words require `uint32`, coordinates require `sint16`. Do not duplicate these types in consuming games. Packet sizes include the four-byte DMA tag: `POLY_FT4` and `POLY_GT3` are 40 bytes, `LINE_F3` is 24 bytes, `SPRT` is 20 bytes, and `DR_MODE` is 12 bytes.

## XY

GPU packet views: `XY.xy` or `XY.x/y`; `RGBC.rgbc` or `RGBC.r/g/b/code`; `UV.uv` or `UV.u/v`. Vertex records are `POINT_C` (RGBC rgbc + XY xy, 8 bytes), `POINT_T` (XY xy + UV uv + uint16 attr, 8 bytes) and `POINT_CT` (RGBC rgbc + XY xy + UV uv + uint16 attr, 12 bytes). `P_TAG` has `RGBC rgbc` at byte 4 and remains 8 bytes; generic command access uses `rgbc.code`. Flat packets keep one `RGBC rgbc`; all vertices are stored only in `p[]`. `attr` is CLUT at vertex 0, texture page at vertex 1, and the original format's reserved/depth-bias word at later vertices; retain each audited consumer's meaning. `LINE_F2..5` use `XY p[]`; `LINE_G2..5` use `POINT_C p[]`. F5/G5 are xport extensions, not original PsyQ typedefs; repeat vertex 0 at vertex 4 to close a quad. `setLineF/G2..5` preserve command/length/terminator semantics. Binary packet layouts remain unchanged; source callers must migrate removed named vertex/color/UV/texture fields to these views. Sprite/tile owners use `p[0]`; generic PsyQ setters remain callable.

## GsSortClearNative

`GsSortClearNative(red, green, blue, ordering_tail)` appends the existing GS clear packet to a writable native OT tail through `AddPrim`. It uses the same active buffer, dimensions, 24-bit display width adjustment and packet storage as `GsSortClear`. The caller keeps the tail alive through submission and registers native packet storage before linking. The old wire-descriptor entrypoint retains its interface and reads its tail after preparing the packet. No native GS descriptor, registry or device state is added. Clear native OT arrays with the existing `ClearOTagR`.

## gpu_register_packet_range

For native packet owners, call `gpu_register_packet_range(begin, size)` before linking their packets. It returns one for a registered range, including an exact repeated registration, and zero for null, empty, unaligned, overlapping, guest-memory, allocation-failure or exhausted-link-space requests. The registry grows dynamically and assigns aligned 24-bit links by first fit in `[0x200000, 0x800000)`, reusing released spans. Static registrations keep their address and storage for the process lifetime; they have no unregister operation. Owned allocations use the lifecycle below. Use the native PsyQ functions `ClearOTag`, `ClearOTagR`, `AddPrim` and `AddPrims`; C++ consumers can opt into range-aware lowercase tag macros with `XPORT_REGISTERED_GPU_PACKETS`. Typed packet pointers use `gpu_packet_link`; numeric tags and the terminator retain their 24-bit representation. `DrawOTag` resolves registered links alongside ordinary guest RAM chains and rejects a registered packet whose header length exceeds its range. Registration is opt-in; existing `gpu_register_dma_range` and legacy pointer tags retain their compatibility path. Do not combine registered links with unregistered native pointer tags in one chain: their 24-bit domains can overlap. Native or guest ordering tables with guest and registered packets are supported.

`gpu_register_packet_range_at(begin, size, link)` uses the same registry and process lifetime with an explicit physical link span ending at or below `0x200000`. The host pointer, size and link must be four-byte aligned. It rejects null/empty ranges, host overflow, guest-memory starts, overlap with another registered host or link span, and registry allocation failure. An exact host-span repeat succeeds only for the same link. It does not advance the automatic allocator or add another decoder; registered links already take precedence over guest DRAM during traversal. Keep the storage alive at the same address for the process lifetime.

## PutDrawEnv

`PutDrawEnv` accepts a native `DRAWENV *` without narrowing the pointer to a guest address. Packet encoding, observer submission, raster application and the bound PsyQ cache use that same owner. `gpu_put_draw_env` and `gpu_draw_env` retain their explicit guest-address contracts for translated device boundaries. A native environment cannot be submitted to a guest-only linked-submit hook; that hook reports failure instead of inventing a guest mirror.

## rsincos

Use `rsincos(angle, &sine, &cosine)` when a translated game function reads PsyQ's packed `rcossin_tbl` directly. This function computes both original signed 16-bit table values for the same angle and is not equivalent to calling `rsin` and `rcos` separately. Do not expose or duplicate the packed guest table solely for those reads. The private `gte_sincos_quarter[1024][2]` in `psx.c` reconstructs all 4096 packed pairs by quadrant swaps and signs, preserving duplicated endpoints. The reconstructed 16384-byte table has SHA-256 `b106234165685d79392c926192d1b2f9e30125307abde6040747e401a35d0e87`; it matches both reviewed PsyQ `LIBGTE.LIB` distributions and the classified original library data. Scalar `rsin`/`rcos` retain their separate 1025-entry quarter table.

## psx_irq_native_mask_exchange

`psx_irq_native_mask_exchange(mask)` returns the previous 16-bit native IRQ mask and applies the new mask through `psx_irq_write` to the existing native interrupt state. It does not register or replace an MMIO handler, allocate additional state or dispatch interrupts. Existing consumers need no migration. Gran Turismo uses it for its reviewed `0x1F801074` mask exchange after the observed GPU reset blocker; other unresolved device registers retain fail-fast boundaries.

## psx_irq_native_acknowledge

`psx_irq_native_acknowledge(sources)` clears the selected native IRQ status bits through the existing `psx_irq_write` state contract and rejects masks outside the eleven IRQ sources. `ResetGraph(1)` also supports the synchronous native rasterizer when distinct DRAM queue head/tail words are bound by `gpu_bind_soft_reset`, and no transfer observer, linked submit hook or asynchronous sync sampler is installed. It clears the bound queue, acknowledges GPU IRQ and issues GP1 IRQ/FIFO reset commands while retaining VRAM and drawing/display state. Native packet submissions are complete calls, so this path has no partial FIFO or active hardware DMA transfer. Other reset paths retain their previous contracts; asynchronous modes remain unsupported by this native path. Gran Turismo scopes this binding to its observed `0x1F8010A8` startup blocker and keeps unresolved hard-reset hardware accesses fail-fast.

## CompMatrix

`MATRIX *CompMatrix(MATRIX *left, MATRIX *right, MATRIX *destination)` composes fixed-point matrices through the existing GTE owner. All three pointers must reference readable/writable 32-byte MATRIX storage as appropriate. It loads the left rotation before publishing output coefficients, supports an in-place destination, narrows the right translation to signed16 GTE vector components and checks each final signed32 translation addition. Overflow terminates before translation stores. Coefficient stores include the original sign-extended final IR3 word at offset16, so padding is written. The final GTE state comes from the fourth MVMVA486012 command. `CompMatrixLV` retains its separate full-width translation contract.

## ApplyMatrixLV

`VECTOR *ApplyMatrixLV(MATRIX *matrix, VECTOR *input, VECTOR *output)` publishes the five rotation controls and runs the original high/low MVMVA41E012/49E012 sequence through the shared GTE owner. Splitting negative components uses wrapped32-bit negation and arithmetic shifts; both parts enter signed16 IR registers. Large input words therefore retain the original narrowing behavior. The final rotation controls, MAC, IR and FLAG remain observable; unrelated translation controls and vertex registers are preserved.

The function snapshots matrix coefficients and inputXYZ before output stores, supporting input/output and matrix/output aliasing. It returns output, writes XYZ and clears native output.pad. Null arguments return output without executing GTE operations. Guest adapters must retain their own original12-byte output span. Verify the affected matrix, endpoint, state, alias and padding contracts with `python -B -m unittest tests.test_gte_math_sdk -v` from tools; game scenarios remain separate evidence.

## ApplyTransposeMatrixLV

`VECTOR *ApplyTransposeMatrixLV(MATRIX *matrix, VECTOR *input, VECTOR *output)` uses the same long-vector split as `ApplyMatrixLV`, with transposed rotation controls and the original V0-based MVMVA406012/486012 commands. It leaves the packed low-part vector in GTE data0/1, rather than preserving V0 as the IR-based operation does. Rotation controls, MAC, IR and FLAG remain observable; translation controls are unchanged.

Matrix coefficients and inputXYZ are read before output stores. The native output is a full VECTOR with pad cleared; guest adapters publish only the original12-byte XYZ span. Null arguments return output without GTE work. The affected SDK matrix test above covers both operations, asymmetric coefficients, signed split boundaries, large inputs and aliases.

## VectorNormalS

`VectorNormalS` snapshots the three input components before output stores, truncates them to signed16 IR values, executes the original SQR0/LZCS/GPF0 sequence and returns the signed squared length. Without an explicit normalization profile, signed squared-length overflow stops before LZCS or output writes. It preserves masked arithmetic output shifts, GPF IR/MAC/FLAG and RGB FIFO effects; unrelated GTE state and structure padding remain unchanged. The existing signature and null-output return-zero behavior are retained; a readable input VECTOR is required. Default `VectorNormal` and `VectorNormalSS` behavior is unchanged. Native callers that intentionally reproduce an image-specific zero-vector IR0 may restore only IR0 after a zero return: all three squared input components are then zero, so the GPF MAC/IR/FLAG and RGB FIFO effects are independent of its coefficient.

`xport_gte_bind_normalization_profile(table, first_index, count, wrap_sum)` opts all three normalization entries into one shared SQR0/LZCS/GPF0 implementation. The signed16 coefficient span is borrowed until replacement or explicit reset and must remain readable and unchanged. Lookup indices use signed arithmetic shifts of the squared sum, including the zero index -64; out-of-span lookups terminate. A nonzero `wrap_sum` permits original low32 squared-sum addition; zero retains checked signed addition. The flag must be0 or1. Passing `(NULL, 0, 0, 0)` restores the previous default APIs. Binding changes no GTE registers; `InitGeom` retains this host configuration. Callers own profile setup/reset and must not share a process between differently configured consumers without rebinding. Game-specific table bytes, provenance and runtime verification belong to the consuming project.

## MatrixNormal

`sint32 MatrixNormal(MATRIX *input, MATRIX *output)` orthonormalizes the first two input rows through two GTE OP12 commands and three calls to the existing `VectorNormalS` service. It returns the squared length from the final normalization, not a matrix pointer. Input and output may alias; the third input row is not read. Only the nine output coefficients are written, in row order; translation and padding remain unchanged. GTE rotation controls 0, 2 and 4 are restored before normalization; vector, IR, MAC, LZCS/LZCR, FLAG and RGB FIFO effects remain observable. Null input or output returns zero before touching state. Zero-vector handling and signed squared-length overflow follow `VectorNormalS`, including its native zero coefficient policy.

## gpu_decode_tim_body

`gpu_decode_tim_body(src, size, image)` is a bounded native TIM codec in `psx_gpu.c`. The input starts at the mode word after the four-byte TIM magic; full-file callers validate magic `0x10` themselves. `GpuTimImage` owns rectangle values and borrows pixel/CLUT pointers from the input for its lifetime. Decode supports pixel modes 0..3 with optional CLUT, checks the CLUT block extent and both rectangle payload lengths against the supplied span, requires four-byte CLUT block alignment and leaves the output unchanged on failure. The final pixel block length word is ignored, as in the existing SDK-style readers; actual pixel extent is derived from rectangle dimensions. This also accepts files whose final length word excludes the block header. Pixel payloads may have two-byte padding; no pixel-format reinterpretation or allocation occurs. This codec is not an implementation of the stateful PsyQ `OpenTIM`/`ReadTIM` ABI.

## gpu_read_tim_body

`gpu_read_tim_body(src, size, image)` reads TIM header metadata into `GpuTimImage` without validating pixel geometry. Input starts at the mode word after magic, which the caller validates. It preserves all mode bits and follows the optional CLUT length rounded down to a multiple of four. Each referenced block header must fit the supplied span; the output is unchanged on failure. Rectangle values, including negative dimensions and carried bytes after short blocks, are preserved. Returned CLUT/pixel pointers borrow the input and do not establish readable pixel payload extents. Allocation, upload validation and cursor ownership remain with the caller. The geometry-validating `gpu_decode_tim_body` contract is unchanged. This stateless metadata operation does not implement the PsyQ debug callbacks or the `OpenTIM`/`ReadTIM` cursor ABI.

## gpu_render_list

`gpu_render_list_suspend_bounded` takes a draw region and a protected texture-source rectangle. A draw outside the region or from an overlapping texture page or palette materializes the skipped prefix and resumes software drawing. With `require_clear` set, the first primitive must be an opaque variable-size rectangle filling the draw region with destination-mask checking disabled. State commands can precede it. No list is sealed without the required clear. Callers supply canonical, nonwrapping rectangles and preserve the atlas contents until replay. Native draw-environment clears describe their actual VRAM rectangle through the barrier, including a read when mask checking applies.

`gpu_render_list_create/free` owns an opaque CPU copy of native drawing commands for frozen OG reconstruction. After applying the initial native `DRAWENV` in canonical VRAM coordinates, call `gpu_render_list_begin(list, environment)`, execute the original `DrawPrim`/`DrawOTag` stream once and call `gpu_render_list_end(list)`. Collection does not enable rasterization. The GPU's existing command decoder copies complete commands; the game does not parse packets. Only one collection may be active; linked-submit providers and nonzero alternate raster surfaces are unsupported. Freeing an active list detaches collection. A later begin reuses its capacity.

Supported commands are polygons, lines, rectangles, NOP/cache-clear and E1..E6 drawing state. GP0 fills/image transfers, direct SDK uploads/moves/clears, port writes or another native environment during collection invalidate the list; end and replay return zero. The initial environment's clear remains supported. GPU graph reset invalidates previously completed lists. This API does not preserve textures, palettes, framebuffer seeds or simulation state. The caller owns those dependencies and must establish that its frozen scene is reconstructible from the current canonical VRAM. Readback operations are not replayed. HD rendering still consumes semantic game snapshots, not this OG command stream.

`gpu_render_list_replay(list)` synchronously executes a completed list through the same software rasterizer, including its initial environment, while preserving the caller's drawing state and raster-selection flag. It invalidates the VRAM version, does not present, dispatch DMA/SDK callbacks or run game code, and rejects an active collection or invalid list. The caller brackets reconstruction/image moves with the existing frame scopes and builds the complete original image before exposing it. Neither lists nor replay create another VRAM/device owner. Target acceptance and source/executable evidence belong to the consuming project.

`gpu_render_list_suspend(list)` collects from the current software draw state and suppresses rasterization until `gpu_render_list_end(list)`. It supports a synchronous drawing-command submission with the default raster surface, software rasterization enabled and no external transfer provider. Commands still update draw state and notify the draw observer. An unsupported command or collection failure rasterizes the skipped prefix before executing that command, restores normal rasterization and makes end return zero. A successful end restores the raster flag and seals the list for explicit replay with the captured initial state. Replay of this list emits no draw observer events. Callers must resolve any VRAM dependency before crossing this scope or before replaying against changed source textures. Marker registration belongs to ordinary begin and is unavailable during suspension.

`gpu_set_vram_barrier` installs an optional synchronous callback for the owner of retained drawing lists. The two rectangle arguments describe VRAM reads and writes in wrapping device coordinates. Two null arguments require the owner to materialize any outstanding draws before an unbounded operation or software presentation. A rectangle is borrowed only for the call. Replay does not call the barrier again. Passing null removes the callback. Code accessing raw VRAM directly must already have resolved its dependencies.

For deferred native textured polygons, `gpu_render_list_defer_polygon(list, marker, page, source, bytes)` registers a zero-length OT tag in an explicitly registered native packet range during an active raster-disabled collection. It copies opaque game-owned preparation facts. The existing OT walker records the encountered slot in its exact stream position and applies only the embedded polygon TPAGE effect; it emits no geometry. Markers absent from that OT are ignored. Registration rejects duplicate markers and raster-enabled collection. These are native capture slots, not guest GP0 commands or callbacks.

After end, `gpu_render_list_deferred_count` bounds slot iteration; `gpu_render_list_deferred_source` returns copied facts for encountered unresolved slots and NULL otherwise. The game supplies a complete single textured polygon through `gpu_render_list_resolve_polygon`, which validates its length and matching TPAGE and copies its bytes. Source pointers last until the next begin/free; no caller packet or marker is borrowed during replay. An unresolved encountered slot makes replay fail before changing VRAM. Resolved polygons use the original command decoder at their recorded positions. Begin reuses capacities and resets all slot identities; reset generation and free retain the ordinary list lifetime contract.

`gpu_render_list_defer_draw(list, marker, source, bytes)` provides the same ownership and ordering contract for drawing commands with no embedded drawing-state effect. `gpu_render_list_resolve_draw` accepts one complete untextured flat/Gouraud polygon, fixed two-point flat/Gouraud line or rectangle (including textured sprites and fixed-size rectangles), validates its command length and copies it. These slots inherit the recorded drawing state; collection does not change TPAGE. Textured polygons, polylines, state and transfer commands are rejected by this resolver. Fixed line commands 0x40..0x43 and 0x50..0x53 retain their exact three/four-word payload lengths. Use the polygon variant for geometry with an embedded TPAGE effect, and retain actual state commands in the original stream.


`gpu_render_list_defer_packets(list, marker, page, page_effect, source, bytes, prepare, release)` extends those native slots to an ordered group of packets. It supports ordinary collection and unbounded suspension; bounded suspension is rejected. Registration copies the preparation facts and, on success, takes their resource ownership: `release` runs once when the list begins again or is freed, including unseen markers and failed preparation. The caller retains resources before registration and releases them itself if registration fails. The optional final polygon-page effect is applied at the marker during collection and after the group during replay.

`prepare` is invoked synchronously only when an encountered unresolved group must materialize, including an unsupported operation that flushes a suspended prefix. It returns a borrowed array of tagged packets and a word count. VID/GL or PSX GPU submission, VRAM/state changes, list mutation and gameplay updates are forbidden in this preparation callback. Isolated game-owned GTE calculations must save/restore the native context. Nested replay and new collection are rejected while preparing. The GPU owner validates and copies the complete array before drawing: only fixed polygon/line/rectangle packets, NOP/cache-clear and E1..E6 state are admitted; transfers, polylines, truncation and inconsistent lengths fail without altering VRAM. An empty group is valid. Resolved groups reuse their copied packets on subsequent replay. Ordinary HD presentation does not prepare software geometry; the game still supplies HD geometry through VID.


## VRAM change revisions

`gpu_vram_version()` identifies the existing GPU owner's invalidation boundary. `gpu_vram_row_version(row)` returns the revision of a potentially changed row0..511, or0 for an invalid row. Consumers retain their own last-seen revisions; querying never clears another consumer's changes. A new cache reads every row. Equal row revisions permit skipping comparison; differing revisions are conservative and do not prove changed pixel bytes

Native/guest image uploads, copies and fills mark their wrapped destination rows; GP0 upload words conservatively mark up to two rows. Bulk restore/reset, list replay, raster handoff and existing readback invalidation boundaries mark the full image. Version rollover invalidates all rows. These revisions preserve the existing execution/invalidation checkpoints; they are not a concurrent write observer or a replacement VRAM owner. Direct VRAM writes outside the GPU contract must retain their existing full invalidation boundary before consumers read

## Optional signed-byte font glyphs

Define XPORT_FONT_SIGNED_GLYPH=1 to select the original signed-byte glyph-coordinate calculation in the existing FntFlush owner. Lowercase ASCII retains its uppercase atlas mapping. Other bytes are sign-extended before subtracting32, then signed quotient/remainder by16 determine the UV bytes. The conversion uses an explicit0..255 to-128..127 expression, independent of the host char signedness. Atlas data, packet ownership, ordering, geometry and default behavior are unchanged.

This profile does not change FntOpen validation, text bounds, negative capacities, color-control parsing or other font lifecycle behavior. It establishes no complete FntOpen/FntFlush or renderer equivalence; consumer domains and native/Release/Web checks remain separate.

## Native TIM block headers and image spans

`gpu_read_tim_block_header(src, size, rect, block_size)` reads the12-byte TIM block header into caller-owned native outputs. Inputs and outputs must be disjoint; input is borrowed only for the call. Null arguments or size below12 return0 without changing outputs. The reader does not round the encoded block size, inspect mode bits or validate pixel payloads; the consuming format owns those rules. Existing `gpu_read_tim_body` retains its word-rounded CLUT skip and `gpu_decode_tim_body` retains its stricter mode/block checks.

`gpu_load_image_span(rectangle, pixels, bytes)` borrows readonly pixels for one synchronous upload through the same operation core as `LoadImagePSX`. The source must remain immutable and disjoint from written VRAM during the call. It rejects null pointers, negative extents, insufficient capacity or allocation failure with-1; pointer/extent/capacity failures occur before GPU side effects. Nonnegative dimensions require `w*h*2` readable bytes. Unaligned sources or source spans lacking the final padded observer word use a temporary aligned copy with zero tail padding, released before return; sufficiently padded aligned sources are borrowed directly. Only the requested pixel bytes are copied or uploaded. No source or rectangle is retained. The legacy `LoadImagePSX` signature, operation order, queue/observer behavior and tracing remain unchanged. Actual device/execution acceptance is separate from this structural interface contract.

## Bounded native VLC decoding

`mdec_vlc_decode_span(source, source_bytes, destination, destination_words, table)` performs one complete PsyQ VLC decode through the existing shared decoder algorithm. Source and destination must be disjoint,4-byte-aligned buffers with the declared readable byte and writable word capacities. Optional `table` must be a complete34816-halfword table initialized by `DecDCTvlcBuild`,disjoint from both buffers;non-null tables require MDEC_CUSTOM.

The call checks the12-byte header,the header-declared output end,every subsequent source halfword and every output write/advance. An odd final source byte is unavailable as a halfword. Return0 means decode completed;return-1 means invalid arguments,truncated source or insufficient destination capacity. Failure may leave partial output,which must be discarded. No padding or fallback is synthesized for missing source data.

The native entry uses one stack-local context over the same token batching,coefficient arithmetic and default/custom tables. It neither reads nor changes global PsyQ continuation contexts or chunk limits. Existing `DecDCTvlc`,`DecDCTvlc2` and their size/continuation APIs retain their unbounded legacy contracts. The new API does not perform MDEC input/output,GPU upload,callbacks or device resets. Capacity checks do not prove frame dimensions or a complete caller lifecycle;build/runtime acceptance remains separate.

## gpu_packet_alloc

`gpu_packet_alloc(bytes)` returns uninitialized registered native storage, rounded up to four bytes. It returns NULL for zero, more than6MiB, allocation failure or no free link span. `gpu_packet_free(allocation)` unregisters and releases only an exact owned base; NULL is a no-op, and invalid/interior/static/double frees abort. Exact repeated static registration of an owned range does not change its ownership.

Finish all GPU readers, queued OTs and paused traversals before freeing. Neither function inserts a draw fence or invokes callbacks. Registry entries survive `ResetGraph`; `gpu_register_dma_range` remains a separate legacy service.
