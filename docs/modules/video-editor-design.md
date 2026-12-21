# Video Editor Design

## Status

The current implementation supports manual clip editing and ordering, per-source pairing, queued FFmpeg export, local transcription, source-frame galleries, audio cues and bounded Ollama drafting. Manual review is the default; explicit per-request auto-approval is optional. Video forms preserve invalid input and expose associated error summaries/field feedback; job status is recorded by the worker and displayed after a page refresh, not live-updated. Automated server-side tests cover rendered accessibility markup, but keyboard-only use, screen-reader behavior and narrow-browser layouts have not been manually verified.

Graphics are now available through two distinct paths. The established FFmpeg path includes code-owned arcade cards, color treatment, and selectable transitions. Optional, separately installed Node adapters render only the fixed `remotion.pulse` intro or `hyperframes.arcade` outro; FFmpeg normalizes those artifacts and assembles the final video. Missing adapter setup fails the selected render rather than silently substituting another graphic; ordinary renders without renderer graphics remain FFmpeg-only. The adapters and actual generated graphics have not been run end-to-end in this environment. Synthetic tests cover adapter command construction with mocked Node/browser processes, render workflow contracts, and FFmpeg normalization/assembly using generated media. Real-model and target-PC verification remain pending. See the [Windows setup and checklist](../../README.md#video-editor-windows-setup-and-manual-check) and [optional graphics setup and boundaries](../../graphics/README.md). Timeline playback remains separate work.

## Goals

- Turn local gameplay recordings, optionally with facecam, into reviewable landscape highlight edits.
- Keep manual editing and deterministic rendering useful without AI or network access.
- Let a local model propose a draft for review, or render only after explicit per-request auto-approval.
- Make named, bounded effects selectable in the UI and optional structured model proposals.
- Keep video-essay scenes, external downloads, and specialized renderers optional extensions.

## First workflow

1. Copy gameplay and optional facecam from the inbox into managed storage, then confirm or correct a pair and offset per gameplay source.
2. Optionally transcribe locally, analyze audio and extract frames with the worker.
3. Optionally ask same-PC Ollama for structured, source-timed suggestions from prepared transcript/cues and, when selected and supported, extracted frames.
4. Add suggestions individually and edit/reorder clips before queuing a render; alternatively explicitly approve all valid suggestions for this one request and let the worker queue the render.
5. Treat target duration as a soft aim. Download the MP4 or source-timed SRT; captions are not adjusted to the edit.

The initial output target is landscape 16:9. The current 1920x1080, 30 FPS profile is a provisional default.

## Product and safety rules

- Source recordings remain unchanged; imported files are copied into project storage.
- Manual clip creation and rendering do not call Whisper or Ollama.
- AI output is structured data, not executable commands, code, or renderer markup.
- Validate all proposed source ranges against media duration and all preset parameters against the curated catalog.
- Optional graphics accept fixed preset identifiers and bounded values only; proposal data cannot provide renderer code, shell commands, filesystem paths, or arbitrary composition text.
- AI suggestions never publish or render without user approval. The optional auto-approval checkbox explicitly authorizes adding valid suggestions and queuing a render for that request; project review mode alone does not.
- Store timestamped transcript segments so they can support both highlight selection and optional caption export.
- Keep `yt-dlp` out of the first workflow. If introduced later, support only content the user owns or is authorized to download; do not bypass DRM or access controls.

## Renderer responsibilities and graphics paths

- **FFmpeg/FFprobe:** inspect media; render the existing code-owned cards, color treatment, fades and crossfades; normalize optional renderer artifacts; assemble and export the final MP4.
- **Remotion:** one optional, fixed `remotion.pulse` intro graphic. This is not a general overlay, lower-third, subtitle, or authorable composition integration.
- **HyperFrames:** one optional, fixed `hyperframes.arcade` outro graphic. This is not the separate video-essay scene workflow.

These are separate local Node projects with directly pinned dependencies: `@remotion/cli` 4.0.550 / Remotion 4.0.550, and HyperFrames 0.10.46. The worker locates the matching JavaScript CLI entry point under each project's `node_modules`, verifies package name/version/bin metadata, and invokes it with the local Node executable without a shell or `.bin` shim. Remotion is supported by the adapter with an explicitly configured browser; HyperFrames requires Node.js 22.19 or newer and its own explicitly configured browser. No browser/runtime is downloaded automatically. The adapter builds a restricted child environment: required platform/locale variables, a PATH with the local package and Node directories plus the system PATH, temporary home/config/cache/temp directories, the explicit browser, and renderer controls. Arbitrary parent variables, proxy settings, secrets, and Node injection settings such as `NODE_OPTIONS` are not forwarded. A temporary home is used and no Remotion license key is supplied; this does not determine vendor licensing terms or dependency network behavior, so review current official documentation and package terms before optional installation or rendering. HyperFrames telemetry, update checks, and skills are disabled for its invocation.

Each adapter accepts only its assigned fixed preset/slot and a whole duration of 1–3 seconds. It supplies fixed scalar properties and code-owned templates, then writes a temporary silent MP4 inside the worker staging directory. FFmpeg normalizes it to 1920×1080 at 30 FPS, H.264/AAC with silence, checks staging/size boundaries, and combines it with the gameplay clips. FFmpeg graphics remain a separate selectable path; an FFmpeg arcade card and renderer graphic cannot occupy the same intro/outro slot. An unavailable or incompatible selected adapter fails the job and preserves an existing output; it does not fall back to another renderer or silently omit the requested graphic.

The separate `GraphicsComposition` catalog still contains proposed Remotion lower-third and HyperFrames essay-title concepts. Its immutable, one-renderer-at-a-time validation does not make those compositions available: its `require_available()` boundary fails closed. Those broader overlay/essay integrations remain deferred.

Official references: [Remotion render CLI](https://www.remotion.dev/docs/cli/render), [Remotion props](https://www.remotion.dev/docs/passing-props), [HyperFrames CLI](https://hyperframes.heygen.com/packages/cli), and [HyperFrames variables](https://hyperframes.heygen.com/concepts/variables). The adapter configuration explicitly disables HyperFrames telemetry/update checks per invocation; do not infer a general telemetry or licensing guarantee from that implementation. Actual renderer output, Windows process execution, browser compatibility, dependency installation, and license requirements remain unverified. See [graphics setup and limits](../../graphics/README.md).

The existing FFmpeg path offers validated, code-owned options: silent text-free arcade geometry intro/outro cards (1–3 seconds), vivid color, per-clip dips to black, and crossfades between adjacent clips. A dip-to-black changes video only; it does not fade audio. A crossfade blends both video and audio, is 0.5 seconds, and is bounded to connected sections of at most 32 clips. Targeted model proposals can select the bounded transitions at eligible clip boundaries. Default is no effects. Synthetic FFmpeg tests generate media, inspect decoded pixels/audio and normalized artifacts, exercise delayed facecam timing, compare source hashes, and check failure cleanup/output preservation; these tests do not use live footage or prove actual Remotion/HyperFrames output.

## Data and service design

The existing `VideoProject`, `MediaAsset`, `VideoPairing`, `VideoClip`, `VideoJob`, `VideoDraft` and `DraftSuggestion` records form the foundation. Transcript segments, extracted frames and audio results persist. Draft suggestions store validated source ranges and rationale; when requested, a separate bounded render-style proposal is also persisted for review/approval. Only the latest draft is shown. Versioned edit plans and user-authored presets remain deferred.

Pairing ranks candidates using filename tokens, duration similarity and, where available, overlap calculated from embedded recording creation times and durations. Valid overlapping timestamps can suggest a millisecond offset; otherwise the suggestion is zero. These are untrusted metadata hints, never evidence of verified sync, and neither filesystem nor import dates supply the timestamp. A user can select a different camera or none and save a corrected offset per gameplay. Positive offset means the facecam starts later. Until a pair is saved, the latest imported facecam and legacy project-wide offset remain effective.

Source-frame extraction runs as a worker job using FFmpeg, with a configurable whole-second interval (default 10 seconds) and a maximum of 200 frames per request. Requests exceeding the cap are rejected rather than truncated. Frames are JPEGs, up to 960 pixels wide, with approximate source timestamps. A completed extraction replaces the asset's previous set; an unsuccessful extraction leaves it available. An optional vision draft can send selected managed frames to local Ollama.

Audio analysis decodes the first source audio stream locally to 16 kHz stereo PCM. Each one-second window is classified by its maximum sample peak and RMS level, using independently adjustable thresholds (default -12 dBFS and -40 dBFS respectively). Adjacent matching windows are merged; quiet ranges must last at least two seconds. The final partial window is included. Times are approximate source timestamps and cues are signals, not highlight decisions. Results include the analyzed duration and thresholds. Successful reanalysis replaces prior results atomically; failure preserves them. Analysis fails explicitly rather than truncating if more than 10,000 cues are detected. Resampling and stereo downmixing mean sample peaks are not true-peak measurements.

Keep transcription, audio analysis, edit planning, preset validation, and rendering behind reusable domain services. Fake providers support automated tests without a model or network. Real Whisper/Ollama and end-to-end Windows checks are pending for this workflow.

## Validation evidence and limits

The accessibility tests exercise Django responses and assert input retention, error-summary links, `aria-invalid`/`aria-describedby` associations, focus-related markup, opened clip-edit disclosures, and clear clip/job status. The suite does not automate actual keyboard navigation, screen-reader announcements or responsive browser behavior.

The orchestrator supplied the final full `apps.video_editor` and `apps.assistant` result: 182 passed, 0 skipped. The Django check and in-memory migration-drift check also passed. The run denied network access, used unique temporary directories, and included FFmpeg-generated effects/crossfade plus fake renderer/model tests. Three stub-view tests previously omitted because of shared fixed `/tmp` paths now use unique `TemporaryDirectory` fixtures and were included. This result was supplied, not rerun for the documentation update; the in-memory drift check is not a target database migration result. These tests do not establish actual Remotion/HyperFrames output, Windows behavior, live-media quality, or real Ollama/Qwen availability or quality. Node/npm are unavailable in the present environment, and an isolated actual graphics attempt was blocked by the tool environment. Real-render, target-PC, and manual keyboard/screen-reader/responsive checks remain open.

## Initial local AI drafting

The worker prepares gameplay and effective paired-facecam transcript segments and audio cues, aligned to gameplay time. At least one speech segment must overlap gameplay; missing analysis is reported. Transcript and recording data are untrusted evidence, not instructions. Audio/video files and executable tools are not sent to the model.

Drafting supports sources up to four hours, in up to 48 five-minute windows with evidence. Evidence crossing a boundary is clipped into each relevant window. Prepared text is limited to 12,000 UTF-8 bytes per chunk, with up to 50,000 evidence items; oversized text fails rather than being silently truncated. The limit does not guarantee a model's context capacity. Vision is optional: up to four sampled JPEGs per chunk, each at most 512 KiB and with a 2 MiB per-chunk image limit, are base64-encoded for local chat. Selecting vision without extracted frames fails.

When the optional graphics-proposal checkbox is selected, the first chunk may return the bounded global effect/transition and fixed intro/outro choices; later chunks can return only their own targeted clip effects and transitions. Targeted indices refer to suggestions in that chunk, not global clip IDs. The worker aggregates and source-time-orders suggestions, validates targeted boundaries against adjacent suggestions and duration limits, and rejects malformed/unsupported data. Model text never supplies code, commands, paths, or composition markup. This chunk-local schema is an implementation boundary, not a guarantee of correct editorial choices.

The configured Ollama endpoint must be loopback HTTP; requests bypass proxies and refuse redirects. Before chat, the worker queries `/api/show` for the configured model and requires recognized `completion`, plus `vision` when selected; unknown or incompatible capabilities fail closed. Schema-constrained responses are validated, including chunk/source ranges, maximum 30 total suggestions, malformed output and unsupported tool calls. Valid structure does not ensure accurate editorial choices.

Without auto-approval, generation persists suggestions and a render-style proposal for review; neither generation nor accepting that proposal queues a render. A separate manual action is still required to add clip suggestions or queue an export. The project page exposes a CSRF-protected, project-scoped POST button to revoke an approved proposal. Revocation keeps the draft and its applied clips, stops its styles from affecting future exports, and leaves already queued render snapshots unchanged; manual render-form choices remain available. With explicit auto-approval on that request, the worker adds all valid suggestions to the existing edit and queues a render; an empty draft queues none. If the combined edit/proposal fails compatibility or render preflight (for example, an invalid crossfade boundary), the draft and suggestions remain unapplied for review, no render is queued, and a blocked reason is recorded. Neither path uploads or publishes. The draft records the model, target, pair/offset and warnings; prior drafts remain stored.

Manual clips can be added, edited, moved earlier/later, included/excluded or removed. A proposed targeted transition requires its two referenced suggestions to be added, included, and adjacent in the current edit order. If both are included but reordered apart, export is blocked; restore adjacency or revoke that proposal's approval before future exports. Each queued render captures its included clips, source identities, effective pairings, render options and graphics choices; later edits or revocation do not change that snapshot. Snapshot version 4 additionally records targeted effects/transitions; the worker validates the checksum and source content hashes. Readers retain compatibility with snapshot versions 1–3. A legacy render with no captured snapshot fails explicitly instead of reading the current edit; review and queue a new render. One active draft and one active render per project are allowed. There is no automatic recovery of jobs left running after forced shutdown.

## Offline stub scope

The first implementation slice adds a clearly labelled, development-only demo path. Its transcript and edit suggestions are synthetic, derived from metadata only, and do not analyze the recording. It exercises plan/preset validation and the review flow without loading a model. Stub mode is disabled by default and unavailable when Django debug mode is off. The stub's lower-third suggestion remains a catalog entry only; the fixed optional `remotion.pulse` and `hyperframes.arcade` paths belong to the separate real rendering workflow.

The demo providers produce an in-memory plan. Applying a demo suggestion creates a normal manual `VideoClip`; unlike the real Ollama draft path, the synthetic demo plan itself is not persisted.

## Milestones

1. **Offline edit-plan foundation:** document the design; define validated transcript, plan, and preset contracts; add deterministic fake providers and a clearly labelled stub review path; keep the existing manual editor intact.
2. **Baseline and media analysis:** optional faster-whisper transcription, persisted segments, source-timed SRT downloads, bounded interval-based source-frame extraction, and deterministic audio cues are implemented. Validate the existing workflow end-to-end on the normal PC and benchmark Whisper models and cue usefulness.
3. **Local AI drafting:** chunked text/optional vision drafting, validated persisted candidates, manual review and explicit auto-approval are implemented; manual clip reordering is available. Real-model verification, timeline playback and richer editing remain separate work.
4. **Reusable graphics:** fixed optional Remotion intro and HyperFrames outro adapters plus bounded FFmpeg options are implemented. Actual renderer output and Windows integration checks remain pending; general Remotion overlays and HyperFrames essay scenes remain future work.
5. **Video essays:** add HyperFrames as a separate scene-composition workflow after a focused compatibility and dependency spike.
6. **Optional URL import:** revisit `yt-dlp` only for a concrete, authorized-source workflow.

## Acceptance criteria

- Existing manual import, clip editing, and FFmpeg rendering continue to work without AI.
- Offline stub mode is visibly labelled as synthetic and never reports that it analyzed media.
- Invalid timestamps, unknown preset IDs, extra parameters, and out-of-range values are rejected.
- A stub plan can be reviewed and selected suggestions can be added to the existing manual edit.
- Automated tests and Django checks complete without Ollama, Whisper, or network access.
- The default manual/FFmpeg workflow and offline foundation require neither Ollama nor Node renderer dependencies; select and install optional graphics projects only when needed.

## Open technical checks

- Benchmark Whisper implementations/model sizes on the normal PC.
- Verify real Ollama/Qwen text and vision capability and output on the Windows PC; no model availability or quality is assumed.
- Manually check keyboard navigation, screen-reader behavior and narrow-browser layouts; server-side markup tests do not verify these.
- Source SRT captions are not remapped to cuts or burned into the final render.
- Validate audio-cue usefulness and the quality of transcript-based highlight selection.
- Complete the isolated target-PC synthetic output check for each implemented graphics path; first review dependency, codec, timing, audio, telemetry and licensing behavior. Do not install dependencies, download runtimes or enable telemetry without explicit authorization.
- Decide the initial rendered preset set and improve long-running job progress/recovery.

## Revision history

- 2026-12-16: Recorded the final supplied 182-pass/zero-skip Video/Assistant run, successful Django and in-memory migration-drift checks, and inclusion of the isolated stub-view tests; actual graphics, target-PC and real-model checks remain unverified.
- 2026-12-16: Documented the fixed optional Remotion intro and HyperFrames outro adapters, restricted subprocess environment, project-scoped proposal revocation, adjacency recovery, pinned local setup and fail-closed behavior; recorded bounded model proposals, approval/preflight rules, snapshot compatibility, prior stable-state test evidence, and pending real-render/target-PC checks.
- 2026-12-16: Recorded Video form/job accessibility behavior and its unverified manual-use limits; documented synthetic FFmpeg effect/audio/facecam/cleanup evidence and retained the broader catalog-only/fail-closed boundary for unimplemented renderer concepts.
- 2026-12-15: Documented per-source pairing, editable clips, bounded text/vision drafts, explicit auto-approval, render snapshots and pending target-PC checks.
- 2026-12-11: Added local, bounded interval-based frame extraction and an in-app source-frame gallery.
- 2026-12-11: Added local, threshold-adjustable audio cues and an in-app source-timed review list.
- 2026-12-11: Added a loopback-only Ollama draft slice using prepared transcript/audio evidence and explicit suggestion acceptance; real-model verification remains pending.
