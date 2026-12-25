# Video Editor Design

## Status

The current implementation has two separate workflows: a detailed manual/review-first editor and a simplified, explicit **Create a guided video** run. The manual editor supports clip editing and ordering, per-source pairing, queued FFmpeg export, local transcription, source-frame galleries, audio cues and bounded Ollama drafting; its job list updates on page refresh. Guided Create copies/reuses selected inbox recordings, pauses for uncertain role/order/pairing decisions, performs bounded local analysis and vision-capable Ollama drafting, then automatically approves and renders a validated non-empty edit for that run only. Its run page polls a bounded, project-scoped status endpoint while work is queued or running. Neither workflow publishes or uploads. Automated server-side tests cover rendered accessibility markup, but keyboard-only use, screen-reader behavior and narrow-browser layouts have not been manually verified.

An informational, seven-chapter workflow guide is linked from the Video Editor overview. **Inside the Edit** now illustrates all seven stages on one connected, original inline-SVG map: recordings → pairing → analysis → optional local AI → edit → worker → MP4. Overview fits the whole map; Next/Previous and eight named chapter buttons move a shared camera without removing earlier nodes. Each stage has bounded, timed illustrative beats, not a looping animation or simulated job progress. AI shows prepared chunks and validated suggestions; review shows ordered clips; the worker shows a queued snapshot and FFmpeg assembly; output shows a local MP4 alongside a separately dashed, labelled future concept. After the final scene, one cancellable six-second timer returns to overview. Reduced motion instead leaves an immediate static scene with an explicit Overview button. All seven accurate technical chapters remain visible below the map.

The map is optional progressive enhancement. Disabled JavaScript or failed setup leaves ordinary chapter links, text and native disclosures reachable; decorative SVG has an accessible text alternative in the selected-step title, sentence, “Inside this step” disclosure, named controls and complete guide. Keyboard Left/Right/Home/End is limited to the focused map; horizontal touch exploration preserves vertical scrolling and pinch zoom. There is no wheel listener. Reduced motion immediately sets the camera and disables decorative animation. Page-local CSS widens the guide, clips overflow at both the rounded `.inside-edit` panel and its map viewport, isolates both stacking contexts, and deliberately stacks/wraps the existing navbar; the shared base template is unchanged. Narrow layouts and open technical disclosures grow vertically rather than hiding content.

Optional Web Audio transition cues are off on every page load. Only deliberately activating the labelled sound control creates/resumes an AudioContext; the page reports sound enabled only after resume succeeds and the context is running. Quiet, original oscillator whoosh/pop/tick cues carry no unique information. Muting, navigation and hiding the page stop pending cues; missing or blocked audio reports a visible status without breaking navigation. No sound files, persistence, services or dependencies are involved.

The seven-chapter guide is presentation only: it performs no project/media reads, imports, jobs, provider calls or renderer calls. Its review-first editor illustration uses source-time evidence distinct from edited-output time; positive facecam offset means camera starts later. In that existing editor, analysis jobs are separately queued and optional AI receives bounded prepared evidence, not raw recordings, with extracted images only on explicit vision selection and capability checks. That editor's FFmpeg export uses gameplay audio (or silence), not a facecam mix; guided track-revision mixing is described below. No dependencies, assets or migrations were added for the guide. Real media/model and optional renderer-output verification remain deferred.

Graphics are now available through two distinct paths. The established FFmpeg path includes code-owned arcade cards, color treatment, and selectable transitions. Optional, separately installed Node adapters render only the fixed `remotion.pulse` intro or `hyperframes.arcade` outro; FFmpeg normalizes those artifacts and assembles the final video. Missing adapter setup fails the selected render rather than silently substituting another graphic; ordinary renders without renderer graphics remain FFmpeg-only. The adapters and actual generated graphics have not been run end-to-end in this environment. Synthetic tests cover adapter command construction with mocked Node/browser processes, render workflow contracts, and FFmpeg normalization/assembly using generated media. Real-model and target-PC verification remain pending. See the [Windows setup and checklist](../../README.md#video-editor-windows-setup-and-manual-check) and [optional graphics setup and boundaries](../../graphics/README.md). Timeline playback remains separate work.

## Guided Create workflow (implemented)

Guided Create is a separate, intentionally small entry point from the existing advanced editor. A user selects one to 48 recording basenames from the configured inbox, sets a target-duration aim, and submits **Create**. That deliberate action authorizes automatic approval and local FFmpeg rendering for this idempotent run only; project review settings do not grant continuing approval. Opening the form or viewing a run does not invoke Ollama; the separate review-first editor invokes it only when a user explicitly queues its Ollama draft. A dedicated worker performs six durable phases: `import`, `sources`, `preflight`, `analysis`, `draft`, and `render`. Guided-run model capability checks and drafting occur only after explicit Create queues that run.

Import copies footage to project-managed storage, verifies content hashes, and leaves inbox originals untouched. A verified existing managed copy can be reused only when its role and recorded content hash still match; a same-name inbox file containing different footage is rejected. Crash-safe import receipts record ownership of a published file. A retry may reconcile a receipt-backed, content-verified copy after a crash between file publication and database insertion; a matching name or hash without the receipt and same owned file identity is not adopted or overwritten. A failed/interrupted import may leave managed files or receipt/staging artifacts for safe retry or operator inspection; cleanup does not delete a path simply because its database row is absent.

Filename role, embedded recording time, duration and overlap are untrusted hints, not verified chronology or synchronization. The worker asks the user to confirm ambiguous roles before copying, and to confirm uncertain gameplay order, per-gameplay facecam pairing and offset before continuing. A selected camera cannot silently be assigned to multiple gameplay sources. “Other” sources remain captured but are excluded from analysis and rendering; at least one gameplay source is required. Positive facecam offset means the camera starts later.

### Local preflight and bounded analysis

The guided run requires a local Ollama model with recognized `completion` **and** `vision` capabilities. Before expensive work, the worker checks the configured model through the local Ollama `/api/show` capability response and fails closed if either capability is missing, unknown or incompatible. The configured endpoint must be loopback HTTP; requests do not follow redirects or proxies. The target model name is configuration, not proof of installation or capability. FFmpeg/FFprobe are required for the guided workflow; audio-bearing sources also require faster-whisper and its configured, locally cached model. A source without an audio stream skips transcription. Browsing does not invoke Ollama; guided model-backed work is queued only by explicit Create, while the separate review-first editor requires its own explicit draft action.

Analysis covers every applicable gameplay and facecam source in the run, not just an opening excerpt. It has explicit hard bounds: at most 48 selected sources; at most four hours of total applicable source duration; at most 48 five-minute chunks; and at most 200 representative JPEG frames per source. Each five-minute chunk is divided into two contiguous source-time cells and sampled near the beginning and end of those cells, including the beginning and tail of a source when decodable. This is representative sampling—not exhaustive frame-by-frame vision. Each image is limited to 512 KiB, all sampled images to 96 MiB per run, and prepared evidence to 50,000 items. A chunk may send at most four images / 2 MiB to vision; prepared context is limited to 12,000 bytes per chunk, model responses to 32,000 bytes, analysis artifacts to 16 MiB, and the final plan to 48 KiB / 30 suggestions. Exceeding a limit fails visibly rather than silently truncating evidence or publishing partial analysis.

For sources with audio, the worker analyzes the full audio duration using low-level cues (sample-peak threshold -12 dBFS and quiet RMS threshold -40 dBFS) and attempts local transcription even when the signal is below the quiet threshold. A quiet classification is not a speech detector and does not discard potentially intelligible speech. A fully quiet source produces a warning and does not fail solely because of quiet audio; a valid model result and successful later phases are still required to complete the run. A source without an audio stream skips audio analysis/transcription and proceeds with visual evidence. The draft uses source-timed transcript/cue evidence and the sampled images from gameplay plus its confirmed paired camera, aligned to gameplay time. Only prepared text and bounded JPEG samples go to the local Ollama endpoint; raw recordings and audio are not sent.

The model's result is a structured plan, not an instruction or executable artifact. Each suggested clip must identify an exact gameplay source from this run, use valid millisecond-precision source bounds within that media, and remain chronological and non-overlapping across the confirmed gameplay order. The plan is limited to 30 suggestions and 48 KiB; empty, malformed, out-of-range, out-of-order or unsupported results fail without being applied or rendered. Target duration is a soft aim: the worker discloses the selected duration rather than inventing footage or forcing an exact length.

After a non-empty plan passes validation, this run's explicit authorization allows its generated clips to be approved and sent to rendering without a second approval prompt. An empty plan, failed preflight, unresolved decision, or invalid plan does not queue a render. This path does not alter the advanced editor's clips, project pairings, saved transcript, or other runs. A successful export is written to a separate run/attempt path and is not allowed to overwrite an earlier run's output or source. The run is marked complete only after output publication and checksum recording; the project/run-scoped download endpoint verifies the recorded file before serving it.

### Progress, recovery, revisions and boundaries

Run and phase status, available progress, warnings and safe errors are persisted. Status and decision details are returned through bounded, project-scoped endpoints with explicit allowlists; they do not return raw media paths, hashes, transcripts or provider payloads. A phase waiting for user input releases its worker job. Cancellation is cooperative: owned child processes are stopped/reaped and partial attempt artifacts are removed before cancellation is acknowledged.

Guided jobs use worker tokens, heartbeats, expiring leases and a per-job operating-system file lock under managed storage. The worker scans for recoverable runs while polling. An expired lease alone is not proof of a dead worker: recovery requires acquiring the execution lock, revalidates completed earlier checkpoints and source content, and requires an explicit user retry. Retry starts a new attempt; it does not automatically retry, guess that a legacy unleased job is dead, or reuse unchecked staging. A checksum-verified MP4 already published before a crash can be reconciled without a second render. Other leftover temporary files or child processes after a forcible OS kill may need operator inspection.

After a completed run, a separate track-revision form can include/exclude generated clips, trim only within their generated source ranges, and adjust gameplay/camera linear-amplitude gains (each from 0 to 4). A revision is a new, explicitly authorized run; it validates the source and prior export in the worker, does not call AI or repeat source analysis, and preserves the original run and MP4. Gameplay and paired-camera audio are synchronized with the selected offset, mixed using their saved gains, and passed through a limiter; if an audio track is unavailable, the other available track or silence is used with a warning. Default gains are gameplay 1 and camera 0.501187. Synthetic FFmpeg tests exercise the mix, offsets, gain limits, limiter, output checksums, cancellation and non-overwriting publication; they do not establish output quality on target hardware or real recordings.

All workers sharing a database must use the same managed storage and a filesystem with reliable operating-system file locks; the lock-file inode must not be replaced or unlinked. The implementation has POSIX and Windows locking branches, but Windows execution and shared/network-filesystem lock behavior remain unverified. Default local storage is `media/video_editor/`, with its `inbox/` below it; `VIDEO_EDITOR_STORAGE_ROOT` and `VIDEO_EDITOR_INBOX` can override these. The database and media are separate backup responsibilities and must be backed up together. Migrations `0012`–`0016` add run/phase lifecycle records, request/decision and revision state, worker leases, and output checksum/retry-validation fields and constraints. These schema changes are additive; this documentation update did not apply them to any user database. Back up the existing database and managed media before applying the repository migration sequence. The earlier migration `0007` has its documented active-job deduplication behavior and should be reviewed separately when migrating an existing installation.

### Guided run diagnostics

The central diagnostic stream records instrumented worker, job, run, phase and supervised-process lifecycle events with available project/run/phase/job IDs. Guided Create has `import`, `sources`, `preflight`, `analysis`, `draft` and `render` phases; a track revision has `track_revision` and `render`. Queue, start, completion, failure, cancellation, decision, retry and recovery events are recorded where those hooks run, after commit for Video transitions. Logging failures do not change the Video workflow, so absence of an event is not evidence that a step did not occur.

An active superuser signed in through the existing admin login can follow **Run diagnostics** on the guided run page. The detail shows bounded run and phase metadata and a newest-first correlated timeline; system diagnostics can filter by project, run, job or phase ID. The run page's **Download sanitized ZIP** is a CSRF-protected POST containing bounded metadata and retained events; it omits exception frames even though the superuser UI can show predefined backend-relative frame/function/line details. The export can be truncated or unavailable and is never automatically uploaded. Ordinary Video access is unchanged. Setup, security caveats and safe diagnostic-directory recovery are in the [README](../../README.md#centralized-diagnostics-setup-and-recovery).

New phase-less/manual job failures store a fixed actionable message; the ordinary project page masks historical phase-less error text. Existing database rows are not rewritten, and this does not remove private data elsewhere. Guided safe messages and status remain unchanged. The worker passes caught exceptions to the protected diagnostic stream, which retains only its sanitized exception details.

For an interrupted run, consult the run's persisted status and decisions as well as retained events. A `run.recovery_started` observation may be followed by `run.recovery_blocked` if the execution lock is held; lease expiry alone does not establish worker death or PC shutdown. Recovery requires the lock and checkpoint/source validation. When valid, use the offered explicit retry, which queues background validation and a new attempt; when source or checkpoint validation is blocked, correct the source/storage issue and create a new run as directed. Never infer the cause of an interruption from missing logs. Legacy standalone jobs do not gain guided recovery, and forced termination may leave child processes or staging for operator inspection.

## Goals

- Turn local gameplay recordings, optionally with facecam, into reviewable landscape highlight edits.
- Keep manual editing and deterministic rendering useful without AI or network access.
- Let a local model propose a draft for review, or render only after explicit per-request auto-approval.
- Make named, bounded effects selectable in the UI and optional structured model proposals.
- Keep video-essay scenes, external downloads, and specialized renderers optional extensions.

## Existing review-first editor workflow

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

For the newer guided Create implementation, implementation agents supplied a final result of **304 Video tests passed**, **56 focused renderer tests passed**, and a passing Django system check, after a test-fixture fix. These are supplied results, not tests rerun for this documentation change. They support code-level behavior with synthetic/fake providers and generated media; they do not verify a real Ollama/Qwen model, Whisper model, Windows, physical device, real footage, actual browser interaction with Create, or actual graphics-renderer output. Target-PC setup and workflow checks remain pending.

The accessibility tests exercise Django responses and assert input retention, error-summary links, `aria-invalid`/`aria-describedby` associations, focus-related markup, opened clip-edit disclosures, and clear clip/job status. The suite does not automate actual keyboard navigation, screen-reader announcements or responsive browser behavior.

The earlier 2026-12-16 full `apps.video_editor` and `apps.assistant` run reported 182 passed, 0 skipped. The Django check and in-memory migration-drift check also passed at that point. The run denied network access, used unique temporary directories, and included FFmpeg-generated effects/crossfade plus fake renderer/model tests. Three stub-view tests previously omitted because of shared fixed `/tmp` paths used unique `TemporaryDirectory` fixtures and were included. This is historical supplied evidence; the in-memory drift check is not a target database migration result. These tests do not establish actual Remotion/HyperFrames output, Windows behavior, live-media quality, or real Ollama/Qwen availability or quality. Real-render, target-PC, and manual keyboard/screen-reader/responsive checks remain open.

The runner also supplied a focused Video Editor result of 136 tests passed, including guide coverage, with Django check and migration-drift check passed. That result predates a minor overview-link styling correction and is not validation of that correction or this documentation update.

### Inside the Edit first-prototype verification

Focused `call_command("test", "apps.video_editor.test_guide")` passed **7 tests, no skips**, followed by `call_command("check")` with no issues. The invocation used the existing `.venv/bin/python`, a synthetic `DJANGO_SECRET_KEY`, disabled dotenv loading, unique temporary storage/inbox paths, and an in-memory SQLite test database. The first run found one outdated disclosure-count assertion (the new map adds an eighth disclosure); it was corrected and rerun. JavaScriptCore DOM-double tests exercise camera destinations, current-step indication, bounded endpoints, overview restoration, keyboard/touch navigation, reduced-motion immediate updates, and initialization failure. Service fakes assert no provider or worker invocation. No live database migration was performed.

Actual installed headless Chrome was driven over localhost CDP against an explicitly owned Django WSGI preview (temporary storage, in-memory database, no workers or providers). Checks at 1440×1000 showed the map from y=85 to y=985 beneath the 69px navbar, with controls inside; intermediate camera values confirmed interpolation, and pairing moved the viewBox right to `255 60 680 480`. Overview restored `0 0 2900 600`. Screenshots were inspected for overview, recordings, analysis and a 390×844 phone layout. Keyboard navigation retained a visible 3px focus outline; ordinary wheel scrolling changed page position without changing the step, and the navbar remained above the map. Actual horizontal touch changed pairing to analysis. Reduced motion produced the final camera immediately and zero active animations. No-JavaScript and injected setup-failure browser checks retained all seven chapters. Open technical details remained contained and reachable.

There was no horizontal page overflow at 390px, 320px, or a 720×500 CSS viewport equivalent to 200% scaling of the desktop viewport; the latter is not an actual browser zoom-button test. Phone controls are below the visual and explanatory copy and require ordinary vertical scrolling. Initial browser checks used cached templates; the preview was restarted with uncached loaders before the final layout checks. Preview and Chrome processes were stopped. Actual screen-reader use, other browsers, physical-device pinch gestures, browser zoom controls and real-model/media behavior remain unverified. These checks validate only the first animation prototype, not a seven-scene overhaul.

### Complete motion-led guide verification — 2026-12-22

The approved presentation-only redesign replaces all four former map placeholders. All seven map stages now have original SVG artwork and stage-specific, finite animation beats. The existing technical chapters and no-JavaScript fallback remain intact. Only the guide template, its focused tests and this document were edited; existing URL/view/overview-link work was preserved and the shared base template was not edited.

Final focused run: **9 tests passed, zero skips**, including the JavaScriptCore harness for camera interpolation, bounded final return/cancellation, reduced motion, touch/keyboard navigation, setup failure, sound-off initialization, gesture activation, mute, suspended/missing/rejected audio and context reuse. Service fakes assert that guide requests do not invoke media jobs or Ollama. Django check reported **no issues**. Exact command, from the repository root:

```sh
cd backend && ../.venv/bin/python - <<'PY'
import os, tempfile
from pathlib import Path
from unittest.mock import patch
with tempfile.TemporaryDirectory(prefix='video-guide-tests-') as tmp:
    os.environ.update(DJANGO_SETTINGS_MODULE='config.settings', DJANGO_SECRET_KEY='synthetic-guide-validation-only', VIDEO_EDITOR_STORAGE_ROOT=str(Path(tmp)/'storage'), VIDEO_EDITOR_INBOX=str(Path(tmp)/'inbox'), PYTHONDONTWRITEBYTECODE='1')
    with patch('dotenv.load_dotenv', return_value=False):
        from django.conf import settings
        settings.DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:', 'TEST': {'NAME': ':memory:'}}}
        import django
        django.setup()
        from django.core.management import call_command
        with patch('socket.create_connection', side_effect=AssertionError('Network disabled for guide tests')):
            call_command('test', 'apps.video_editor.test_guide', verbosity=2)
            call_command('check')
PY
```

No persistent database was migrated: the test runner applied existing migrations only inside its in-memory test database. There are no model or migration changes.

No dedicated browser-tool search or Playwright tool was exposed in this execution context; no browser package was installed. Instead, the existing `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome` ran headless with a unique temporary profile and loopback CDP, driven by Python's standard-library socket/JSON transport. An explicitly owned WSGI preview bound only to `127.0.0.1:54312`, with an in-memory database, temporary storage/inbox, dotenv disabled, uncached template loaders and access limited to the guide URL. `curl --noproxy '*' -s -o /dev/null -w 'Local preview HTTP %{http_code}\n' http://127.0.0.1:54312/video/how-it-works/` returned **200** before browser navigation. The first CDP-driver attempt rejected Chrome's valid HTTP 101 reason phrase; correcting that driver assertion allowed the complete browser checks to pass.

Actual Chrome checks passed:

- 1440×1000 overview and all seven chapters: current-step indication, one-sentence captions, interpolated camera destinations and a bounded final return; screenshots inspected for every stage.
- Left/Right/Home/End navigation, retained visible 3px focus, actual horizontal touch navigation, and ordinary wheel scrolling without changing chapters.
- Sticky navbar at top 0, with actual `elementFromPoint` hit testing confirming it stays above the stage. Page-local stacking and viewport isolation suffice; no shared-template fix was needed.
- All eight chapter buttons, open descriptions, and actual Next/Previous clicks at 390×844, 320×640, 720×500 and 1440×500. No horizontal document overflow; controls remain reachable by vertical scrolling. 720×500 is a CSS zoom-equivalent viewport, not a browser zoom-button test.
- Reduced-motion emulation: immediate final camera, zero active animations, no automatic final return after waiting over six seconds, and a working explicit Overview return.
- Native AudioContext: zero constructors/resumes initially; a deliberate browser mouse click created/resumed one context and enabled sound; navigation and mute worked. Injected missing/rejected audio produced visible error status, stayed off and did not break navigation. This verifies activation/state, not audible quality on physical speakers.
- No-JavaScript and injected setup-failure fallback: all seven chapters remained reachable. At 320px, a native technical disclosure was actually opened without JavaScript and without horizontal overflow.

Final SVG inspection caught an unstroked chip detail; adding the stroke was followed by the final nine-test/check rerun and another actual Chrome pass across all responsive chapters/controls. Temporary screenshots were inspected outside the repository. Owned preview and Chrome processes were stopped. `git diff --check` passed; the new/untracked guide files were also checked explicitly for whitespace.

Remaining checks: actual screen-reader announcements, other browser engines, physical-device pinch gestures, browser zoom controls and audible cue quality. No private media/transcripts, real model, renderer or worker was used; their runtime/output verification remains separate. These animations do not establish any live-status, automatic-analysis, timeline-player or publishing capability.

## Review-first Ollama drafting (separate manual-editor workflow)

This section describes the separate review-first editor, not guided Create. The worker prepares gameplay and effective paired-facecam transcript segments and audio cues, aligned to gameplay time. At least one speech segment must overlap gameplay; missing analysis is reported. Transcript and recording data are untrusted evidence, not instructions. Audio/video files and executable tools are not sent to the model.

Drafting supports sources up to four hours, in up to 48 five-minute windows with evidence. Evidence crossing a boundary is clipped into each relevant window. Prepared text is limited to 12,000 UTF-8 bytes per chunk, with up to 50,000 evidence items; oversized text fails rather than being silently truncated. The limit does not guarantee a model's context capacity. Vision is optional: up to four sampled JPEGs per chunk, each at most 512 KiB and with a 2 MiB per-chunk image limit, are base64-encoded for local chat. Selecting vision without extracted frames fails.

When the optional graphics-proposal checkbox is selected, the first chunk may return the bounded global effect/transition and fixed intro/outro choices; later chunks can return only their own targeted clip effects and transitions. Targeted indices refer to suggestions in that chunk, not global clip IDs. The worker aggregates and source-time-orders suggestions, validates targeted boundaries against adjacent suggestions and duration limits, and rejects malformed/unsupported data. Model text never supplies code, commands, paths, or composition markup. This chunk-local schema is an implementation boundary, not a guarantee of correct editorial choices.

The configured Ollama endpoint must be loopback HTTP; requests bypass proxies and refuse redirects. Before chat, the worker queries `/api/show` for the configured model and requires recognized `completion`, plus `vision` when selected; unknown or incompatible capabilities fail closed. Schema-constrained responses are validated, including chunk/source ranges, maximum 30 total suggestions, malformed output and unsupported tool calls. Valid structure does not ensure accurate editorial choices.

Without auto-approval, generation persists suggestions and a render-style proposal for review; neither generation nor accepting that proposal queues a render. A separate manual action is still required to add clip suggestions or queue an export. The project page exposes a CSRF-protected, project-scoped POST button to revoke an approved proposal. Revocation keeps the draft and its applied clips, stops its styles from affecting future exports, and leaves already queued render snapshots unchanged; manual render-form choices remain available. With explicit auto-approval on that request, the worker adds all valid suggestions to the existing edit and queues a render; an empty draft queues none. If the combined edit/proposal fails compatibility or render preflight (for example, an invalid crossfade boundary), the draft and suggestions remain unapplied for review, no render is queued, and a blocked reason is recorded. Neither path uploads or publishes. The draft records the model, target, pair/offset and warnings; prior drafts remain stored.

Manual clips can be added, edited, moved earlier/later, included/excluded or removed. A proposed targeted transition requires its two referenced suggestions to be added, included, and adjacent in the current edit order. If both are included but reordered apart, export is blocked; restore adjacency or revoke that proposal's approval before future exports. Each queued render captures its included clips, source identities, effective pairings, render options and graphics choices; later edits or revocation do not change that snapshot. Snapshot version 4 additionally records targeted effects/transitions; the worker validates the checksum and source content hashes. Readers retain compatibility with snapshot versions 1–3. A legacy render with no captured snapshot fails explicitly instead of reading the current edit; review and queue a new render. One active draft and one active render per project are allowed in this review-first job path. Unlike guided runs, legacy standalone jobs have no guided checkpoint/retry recovery; after forced shutdown, handle them safely before requeueing.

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
- Decide the initial rendered preset set and continue improving progress/recovery for job paths outside the guided-run lifecycle.

## Revision history

- 2026-12-23: Documented current run-correlated diagnostics, sanitized export and recovery interpretation; no tests were run for this documentation update.
- 2026-12-22: Documented the implemented simplified Create run, bounded full-source sampling and local completion+vision preflight, safe run/phase recovery, track revisions/audio mixing, checksum-gated separate exports, managed-storage locking and additive migration guidance; recorded the supplied 304 Video/56 renderer test results and Django check while retaining target-PC/model/media verification as pending.
- 2026-12-22: Completed all seven motion-led guide scenes and optional gesture-enabled, off-by-default Web Audio cues; retained technical/no-JS fallbacks, documented nine passing focused tests and actual isolated Chrome responsive/navigation/audio-state verification.
- 2026-12-16: Recorded the final supplied 182-pass/zero-skip Video/Assistant run, successful Django and in-memory migration-drift checks, and inclusion of the isolated stub-view tests; actual graphics, target-PC and real-model checks remain unverified.
- 2026-12-16: Documented the fixed optional Remotion intro and HyperFrames outro adapters, restricted subprocess environment, project-scoped proposal revocation, adjacency recovery, pinned local setup and fail-closed behavior; recorded bounded model proposals, approval/preflight rules, snapshot compatibility, prior stable-state test evidence, and pending real-render/target-PC checks.
- 2026-12-16: Recorded Video form/job accessibility behavior and its unverified manual-use limits; documented synthetic FFmpeg effect/audio/facecam/cleanup evidence and retained the broader catalog-only/fail-closed boundary for unimplemented renderer concepts.
- 2026-12-15: Documented per-source pairing, editable clips, bounded text/vision drafts, explicit auto-approval, render snapshots and pending target-PC checks.
- 2026-12-11: Added local, bounded interval-based frame extraction and an in-app source-frame gallery.
- 2026-12-11: Added local, threshold-adjustable audio cues and an in-app source-timed review list.
- 2026-12-11: Added a loopback-only Ollama draft slice using prepared transcript/audio evidence and explicit suggestion acceptance; real-model verification remains pending.
