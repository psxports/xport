# Enhance

Agent command: `enhance`. Read [context](CONTEXT.md) and this contract. [VID.md](VID.md) owns graphics APIs, [BUILD_POLICY.md](BUILD_POLICY.md) builds and execution.

## Goal and plan

Create or resume one goal through final verification. Before creating or resuming the numbered plan, apply [planning coverage](ENHANCE_REFERENCE.md#planning-coverage). An unqualified `enhance` covers the full applicable original-asset HD path. Save requirements, dependencies, observable checks, integration and final verification in project context. Reuse existing work and begin implementation this turn.

Require a working OG producer, original assets and reproducible scenes. Identify simulation, render and resource boundaries. Record unknowns before proposing replacements. Initial Web delivery belongs to decomp. Recheck Web only for agreed affected enhancements under BUILD_POLICY.

## Implementation contract

1. Retain selectable OG rendering; add a separate game-owned HD producer (hd.c/hd.h or the project's recorded implementation language). Honor the selected OG/HD mode for the entire frame, including all split views. An effect, pass or scene with incomplete HD support must never switch presentation to OG
2. HD consumes render-only native snapshots through VID. Preserve simulation updates, input, RNG, audio dispatch and original call order. Repeated renders, paused redraws and extra viewports must not update gameplay again. Preserve the game's pause layout unless the user explicitly changes it. When the required layout includes the world, replace pause-framebuffer reuse with a fresh frozen-world render before UI in both OG and HD. A mode switch while paused must rebuild that background through the newly selected producer without resuming gameplay. Do not add a world background to menu-only pause screens; follow [paused world and UI](ENHANCE_REFERENCE.md#paused-world-and-ui)
3. Keep the existing PsyQ/GTE/software GPU owner and required draw-state/image-transfer effects. Suppress only raster/presentation according to the established API; do not create another mutable VRAM/device model
4. Use a separate render-only float path, consistent transforms/projection/fog and compact original geometry. Preserve logic fixed-point behavior. Match exact shader attribute/uniform contracts and coordinate domains from VID and the relevant reference section
5. Every consuming game must implement the [logic clock and presentation contract](#logic-clock-and-presentation) in both OG and HD. Interpolate render state only; never predict a future gameplay step
6. Establish native-resolution layout, then persistent geometry, passes and batching for full HD. Preserve material/alpha/STP, texture window, CLUT/TPAGE, ordering, depth and visibility. Verify HD effect and scene coverage during integration only. Treat gaps as unfinished HD work. No runtime coverage checks, blanket sort or guessed packet reinterpretation
7. Give every shader/buffer/texture/cache an owner and initialization/reset/release scope. Host owns graphics context lifetime; game owns VID references; VID owns implementation resources and queued lifetime. Do not edit/free submitted resources before their contract permits it
8. For continuous GPU fog, prove or explicitly authorize its color/curve source, establish an unfogged material base without double depth cue, and preserve per-view render-only parameters and blend/STP behavior; follow [radial fog and source atmosphere](ENHANCE_REFERENCE.md#radial-fog-and-source-atmosphere)
9. Add dynamic cubemap reflections only when requested for the project; reuse shared VID capture/sampling helpers and follow [dynamic cubemap reflections](ENHANCE_REFERENCE.md#dynamic-cubemap-reflections), keeping scene identity, visibility and material choices game-owned
10. Add dynamic vehicle/environment shadows or shadowed local lights only when requested; reuse shared VID depth-array capture and shadow sampling helpers, following [dynamic shadows and local lights](ENHANCE_REFERENCE.md#dynamic-shadows-and-local-lights). Keep caster visibility, light sources and quality policy game-owned

During implementation read the mapped sections for each item. For movie preparation follow [FMV.md](FMV.md) and [HOST_TOOLS.md](HOST_TOOLS.md).

## Logic clock and presentation

This is mandatory for every enhanced game, including its OG mode:

- Use only `xport_frame()` / `xport_frame_fract()` as the game clock. No game-side system-time queries, timer conversion or VBlank callback counts for simulation scheduling
- Derive pending logic steps from the xport field index and the original game's fields-per-step ratio. Execute zero, one or multiple fixed steps; advance the processed cursor only by executed steps. Preserve sub-step remainder, original tick duration and input/RNG/audio update order. Jumping an internal counter to the host frame is not catch-up
- Present on every outer-loop iteration with a usable drawable, even when no logic step is due. During ordinary play, OG repeats the last completed software image and HD interpolates completed snapshots using the xport phase. Paused frames follow the game's pause-layout contract above. Redraws must not poll game input again or advance gameplay
- Remove blocking VBlank waits and field waits from this loop. Presentation pacing belongs to the platform swap/requestAnimationFrame boundary, with no second wait. Preserve required SDK event/callback service and VRAM/device effects without implicit extra presentations
- Bound catch-up work per presentation and define the long-stall debt policy. Reseed the cursor and render history on entry, scene changes, pause/resume and OG/HD handoffs; paused or suspended time must not replay as gameplay

Implementation details and phase calculation belong to [ENHANCE_REFERENCE section 5](ENHANCE_REFERENCE.md#5-add-frame-interpolation-and-separate-logic-ticks-from-rendering). Verify zero/one/multiple due steps, repeated OG frames, distinct intermediate HD poses, unchanged state on redraw, an injected stall, near-budget load and pause/mode/scene resets. Check OG and HD separately; equal game speed must not depend on presentation rate.

For responsive local mouse control, [preview pending motion](LIBRARY_SYSTEM.md#mouse-preview) at presentation rate, even between logic ticks. Rebuild a camera, map pan or cursor from its latest committed position plus the pending delta on each redraw. Only the next logic sample consumes that delta.

Use [shared flare resolve](VID.md#shared-flare-resolve) and its [integration contract](ENHANCE_REFERENCE.md#shared-lens-flares).

## Verification and repair

Use one reproducible logical state, camera and viewport to diagnose an OG/HD difference. Distinguish original defects, initial HD defects and batching/shader regressions. Keep temporary diagnostics outside normal controls unless requested.

For selected targets verify real shader compilation/linking and pixels, pass/occlusion order, buffer lifetimes, supported index ranges and viewport/split layouts. Exercise OG->HD->OG, pause/resume, transitions/restart and object/resource teardown. Test toggles while still paused, including resize and split views. For timing/input changes cover field cadence under low and near-budget load; HD interpolation alone does not establish correct OG cadence. Build success, pixels, state preservation, performance and user acceptance are separate claims.

## Progress

At start/resumption and each rounded change rename the current chat to `enhance: n%`, n=floor(100*completed_plan_items/total_plan_items+0.5). In Codex use mcp__codex_app.set_thread_title(title=...) without threadId. If unavailable report the same fraction in chat and continue.

Keep a nonempty plan and stable denominator. Credit an item only with evidence for every mapped requirement. Reopen gaps and correct progress on discovery. A genuine scope/dependency discovery may revise the plan; record why and the new counts. Never delete unfinished items or split completed ones to raise progress. Integration and final verification remain explicit open items until their evidence passes. Do not add per-item build gates just for the progress counter.

## Completion

Reconcile the plan against the contracts again. Require usable OG, unchanged gameplay, render-only HD inputs, correct lifetimes and all final checks/user acceptance on agreed targets. Record current source/executable identities, scenarios and limitations in project evidence; asset-specific algorithms, palettes, fog values and captures do not belong in shared workflow docs. Higher-detail replacement assets or unrequested algorithms are separate work.

Stage project sources through `X stage_sources`. Report 100% and complete the goal only after every required plan item and final gate is complete.
