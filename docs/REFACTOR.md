# Refactor

Command: `refactor`. Read this contract, [context](CONTEXT.md) and affected [technical](REFACTORING_CONTRACTS.md)/[workflow](REFACTOR_REFERENCE.md) sections. Follow [build policy](BUILD_POLICY.md). After compaction/restart/handoff: [restore context](REFACTOR_REFERENCE.md#context-restoration).

## Entry gate and goal

Require human confirmation of full main-functionality coverage and native-refactor authorization. Counts, builds, playable intervals and agent messages prove neither. Missing consent blocks dependent migration only; report it and continue independent work. Never start ownership migration during decomp.

After the gate create/reuse one goal for complete migration and final verification. Resume accepted work/baseline/current family after documentation changes. Scope: native owners/lifecycles, readable modules/types/names, bounded file/device contracts, original provenance, removal of all game DRAM adapters and runtime EXE/overlay dependencies, selected architectures/scenarios. Retain x86 and add x64 unless explicitly excluded.

## Preparation and change classes

Keep one recoverable source/configuration baseline and original evidence; no per-function/edit copies. Existing plan/context records defects, restrictions, scenarios, compile_policy and one contract per family: fields/types/ranges, init/reset/release, all consumers/callbacks/aliases, binary/device boundaries, adapters and final checks.

- relocation: same operations with moves/renames; check body/name lookup, binding, receiver, linkage, signatures and affected references; reuse prior semantic analysis
- representation: type/layout/storage/receiver/ABI changes; review affected producers/consumers, widths, aliases, lifetime and carried effects
- behavior: numeric/control-flow/order changes; inspect complete relevant originals and follow the authorized original-bug repair contract below

Review current C/C++, existing audits and indexed accesses first; follow [C-first review](REFACTOR_REFERENCE.md#c-first-review). Reopen MIPS only for a concrete semantic gap, contradiction or behavior change, not merely strict checking or pointer/storage migration. Mixed changes inherit the strongest applicable review; receiver/cast changes are not automatically editorial. Qualify names when historical names are unknown. Unproved lifetime, aliases, bounds, pointer domains or effects block the affected family; independent work continues.

Omit redundant startup clears of .bss data in all modules. Preserve nonzero defaults, side effects and resets on reuse.

## Original bug repairs and registry

Repair original bugs under the [authorization and lifecycle](REFACTOR_REFERENCE.md#repair-authorization-and-lifecycle) contract. Search and update the single `status/bugfixes.json`, including reverted entries, before behavior changes; use its [required fields](REFACTOR_REFERENCE.md#repair-registry-fields). Preserve Release guards for confirmed unsafe accesses, complete relevant originals, exact repair scope and verification limits. Never transfer original-equivalence acceptance to an intentional repair. SDK expansions retain their separate authority.

## Implementation sequence

Work owner-first. Under `static-only`, dependent units may remain temporarily untyped/unbuildable; record pending consumers and continue to final types. Do not add `psx_addr`/scalar codecs, old-ABI wrappers, duplicate APIs or mirrors merely for intermediate compilation/type consistency. Move final storage and its consumers together. Keep only justified file/device/external ABI boundaries; do not maintain/test disposable compatibility layers.

1. Establish final owners/lifecycles and native interfaces from reviewed evidence
2. Migrate one dependency-coherent family to its final typed owner with all readers/writers, callbacks, initialization/reset/release and meaningful names. Establish reachable index ranges from producers, not integer type capacity. Avoid interim byte arenas/mirrors; mark structural results unverified and continue
3. Remove game address lookups, scalar DRAM adapters and dual mutable state. Restore required code-embedded data as named native const tables/resources; remove EXE/overlay loaders, range readers and seed images. Follow [executable independence](REFACTOR_REFERENCE.md#executable-and-overlay-independence)
4. Forbid names without verified functional meaning. Finish [naming/cleanup](REFACTORING_CONTRACTS.md#naming-and-structure), numeric and C++ ownership checks
5. Finish selected x64 configurations/portability while preserving x86. Pointer-safe types and binary/native layout separation must already be correct during family migration
6. Adapt existing fixtures once to stable interfaces, integrate, run the required final checks/scenarios and repair real failures. Preserve known limitations and actual user acceptance scopes

## Invariants

One mutable field has one owner/source of truth. Use typed native structures, arrays and function pointers; native runtime layout need not reproduce PS1 strides/padding. Host pointers/callbacks use pointer-width types. Keep PS1 addresses, packets/tags/OT links, resource/savestate encodings and device fields at their required widths. Never turn PS1 integers into host pointers or bind shared SDK algorithms to game DRAM tables.

Preserve wrapping, fixed-point units, intermediate truncation, signed shifts, saturation, RNG consumption and callback/event order. Native float math is not an automatic replacement. Keep codecs separate from runtime objects; preserve bounds, byte order and lifetimes. Shared PSX/PsyQ behavior belongs to xport; game facts/resources/logic remain game-owned. SDK replacement/device expansion still needs the separate authority in AGENTS.md.

Keep original provenance; identify each temporary adapter's owner, direction, consumers and removal stage. No permanent mirrors, dual state, unrequested tuning or guessed fallback.

## Scoped tools

Use shared [refactor.py](../tools/refactor.py): `X refactor --cached` reads saved counts; `X refactor --finish --contract PATH --summary "OUTCOME" --next-step "NEXT"` checks declared identities/diff, refreshes once and updates progress/context with compact JSON. Check reviewed scope; do not add adapters to satisfy intermediate checks.

Use `apply_edits` or `X refactor --edits-stdin` for [hash-bound mechanical transfers](REFACTOR_REFERENCE.md#mechanical-transfers). Model review owns semantics, ownership and lifetime; no equivalence credit or source snapshots.

### Cleanup gate

Before final verification, run `X refactor cleanup` on project sources only after native interfaces stabilize and current fixed-scope counts show **F0 / R0 / P0 / S0**. Rounded 100% alone is insufficient. While any count remains, defer both preview and apply, including scoped runs. Continue migration without hiding accesses or changing scope.

Follow [pattern workflow](REFACTOR_REFERENCE.md#pattern-workflow), [CLI/config](REFACTOR_REFERENCE.md#cleanup-cli-and-configuration) and [reports](REFACTOR_REFERENCE.md#cleanup-report-and-recovery). Inspect all proposals, deferred cases and `manual_review` before `--apply`. Require profile agreement and reparse to a fixed point.

Extend the shared engine/registry with tested generic patterns, never function/variable-name exceptions or duplicate project rewriters. Test positive and unsafe near-matches, then a bounded project preview. Keep game facts in configuration; model review owns types, aliases, effects and unsupported dispatch. Follow BUILD_POLICY and batch binding/staging rules; supported-rule fixed points grant no original equivalence.

Use `X refactor index` (`index_access.py` parameters); new inventories start with `--triage --limit 10`, otherwise reuse caches. Follow [bounded work](REFACTOR_REFERENCE.md#bounded-work-and-cleanup), [index](REFACTOR_REFERENCE.md#memory-access-index) and [summary cache](REFACTOR_REFERENCE.md#checked-summary-cache). No per-field refresh/report or repeated MIPS review for mechanical changes; index hits do not prove ownership/equivalence.

## Progress

Group related F/R/P work in large batches. Track each batch. Briefly report changes, checks and counts only when the rounded overall % changes. **23% — F723 / R11197 / P286 / S0**. No reporting-only reindex.

Use one fixed archive/scope for both trees. F=address-derived definitions; R=scalar sites; P=`psx_addr`/`xport_guest_ptr`/`xport_guest_cptr`; S=direct PS1 `SCRATCHPAD`, excluding unevaluated operands/declarations/native `geometry_workspace.scratch`. Percent=round(100*(1-(F+R+P+S)/(F0+R0+P0+S0))), unclamped; zero baseline is unavailable. Use returned counts/`chat_title` when rounded percent changes; title contains only integer percent. These are lexical counts, not alias/ownership/readability/effort/runtime proof. [Accounting details](REFACTOR_REFERENCE.md#progress-accounting); terminal audit remains mandatory.

## Completion

Audit all authorized requirements against current sources, original mappings and actual final results. Require final native ownership/lifecycles, zero unclassified game-state scalar adapters, no runtime EXE/overlay dependency (including bounded reads), verified explicit Web code exclusions, selected architectures, stable mappings, required builds/scenarios and explicit human gates. Counts/searches do not prove ownership or fidelity.

Removed project copies retain reviewed native_retirement metadata (shared_sdk/native_inline/native_virtual/native_unused_interface), reason, current contract and existing evidence; never fabricate a current source/body or original identity. Use the precise retirement schema in REFACTOR_REFERENCE.md. Preserve immutable historical audits; update current legitimate source/symbol bindings and stage project sources with X stage_sources.

When only required human verification remains, stop edits and report that gate without repeated builds. Complete the goal only after every requirement is proved within its actual scope.
