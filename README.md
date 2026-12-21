# Personal AI Homelab Platform

A local-first, modular platform for personal applications, information, automation, long-running jobs, and AI-assisted workflows.

The platform is intended to remain useful without AI. AI will provide natural-language interaction, analysis, recommendations, planning, and controlled tool execution on top of ordinary deterministic application features.

> **Status:** Early development; Food and the first deterministic Video Editor workflow are implemented
>
> The wider architecture and technology choices remain provisional. See [docs/project-design.md](docs/project-design.md) and [docs/modules/food-design.md](docs/modules/food-design.md) for current design and implementation status.

## Vision

Create one personal software platform with shared conventions for:

- personal modules such as Food, Finance, Media, and Fitness;
- a responsive dashboard for desktop and phone access;
- local-first data and optional cloud services;
- safe, typed AI tools instead of direct database access;
- long-running jobs with progress, cancellation, and history;
- controlled use of CPU, GPU, storage, and external services;
- import/export using ordinary formats such as CSV and JSON.

## Planned capabilities

- Central dashboard, navigation, settings, and authentication
- Food, nutrition, recipe, meal preparation, and shopping workflows
- Finance imports, categorisation, budgets, and analysis
- Deterministic media processing with FFmpeg/FFprobe
- Local AI inference with optional cloud providers behind an adapter
- Approved read, write, external, and destructive tool categories
- Job tracking for imports, analysis, transcription, and video processing
- Mobile-friendly browser access over a private network
- Exportable structured data and documented backup/restore procedures

## Provisional architecture

The recommended starting point is a modular monolith with specialised workers only where they are useful:

```text
Desktop / Phone Browser
          |
          v
Django control plane ---- Relational database
          |
          +---- AI orchestrator ---- Local or optional cloud provider
          |
          +---- Job system -------- Python and video workers
          |
          +---- Controlled filesystem/media storage
```

The web application owns the dashboard, module boundaries, structured data, AI orchestration, and job metadata. Heavy or dependency-specific work should run in separate worker processes rather than inside web requests.

## Initial technology direction

These choices are recommendations, not fixed requirements:

| Area | Initial direction |
| --- | --- |
| Control plane | Django |
| UI | Django templates with targeted JavaScript or HTMX |
| Database | SQLite initially, with portable ORM usage and a likely PostgreSQL promotion later |
| AI runtime | Ollama first; evaluate llama.cpp and other runtimes as needed |
| Media processing | FFmpeg and FFprobe |
| Background work | Simple worker experiment first; evaluate Django Tasks, Celery, Redis, or another queue when justified |
| Deployment | Local Windows processes first; Docker Compose only when it reduces operational friction |
| Remote access | Private network solution such as Tailscale; no public exposure by default |

## Development path

The project is intended to grow through useful vertical slices:

1. Establish the Django control plane and shared conventions.
2. Build the first Food module with relational data, calculations, forms, and exports.
3. Add Finance imports and read-only analysis.
4. Introduce the common job model and a worker for long-running tasks.
5. Deliver a deterministic video milestone: verify local clips, concatenate or transcode them, report progress, and record the output artifact.
6. Add controlled AI tools and provider abstraction around real workflows.
7. Expand into Fitness, richer media workflows, scheduling, and other modules only when useful.

## Design principles

- Local-first, not local-only.
- AI enhances core functionality; it is not a requirement for basic operations.
- Start simple and earn complexity.
- Use deterministic tools for deterministic work.
- Keep module ownership and service boundaries clear.
- Store structured state in a relational database and large files on the filesystem.
- Treat GPU-heavy work as an explicit resource with scheduling limits.
- Require approval for sensitive writes and destructive operations.
- Keep data exportable and backups recoverable.
- Record architectural rationale, including rejected alternatives.

## Repository layout

```text
.
├── backend/
│   ├── manage.py
│   ├── apps/
│   │   ├── core/
│   │   └── food/
│   ├── config/
│   └── templates/
├── docs/
│   ├── development-log.md
│   ├── modules/
│   └── project-design.md
└── README.md
```

The wider design document includes a provisional target structure for future apps, workers, adapters, and integrations.

## Current status

The Django control plane contains Core, Food, Assistant and a Video Editor. Video supports copied local recordings, per-gameplay facecam pairing, editable and reorderable timestamp clips, queued FFmpeg rendering with optional effects/transitions, transcription, frames and audio cues. Optional Ollama drafting supports review or explicit per-request auto-approval. A separate synthetic demo needs no model. Two additional, optional local graphics adapters render a fixed Remotion intro and HyperFrames outro; they require separate Node/browser setup and are not needed for FFmpeg-only editing. The latest supplied full Video/Assistant suite reported 182 passed, 0 skipped; Django checks and in-memory migration-drift validation passed. These results do not verify live footage, actual renderer output, Windows behavior, or a real Ollama/Qwen model. Video forms include tested error-feedback markup, while job status is shown on refresh rather than live-updated; manual keyboard, screen-reader and narrow-browser checks remain unverified. Timeline playback remains deferred. See the [Video design](docs/modules/video-editor-design.md) and [graphics setup](graphics/README.md) for boundaries and verification status. Accounting, receipt imports, inventory, and other personal modules remain future work.

## Food MVP Showcase

Representative Food screens using synthetic development data:

<table>
    <tr>
        <td><img src="img/food-today.png" alt="Food Today showing logged meals, incomplete nutrition, and separate purchase and consumed-cost totals" /></td>
        <td><img src="img/food-catalogue.png" alt="Food Catalogue search results for Oats" /></td>
    </tr>
    <tr>
        <td><img src="img/food-item-detail.png" alt="Oats detail with nutrition snapshots and price history" /></td>
        <td><img src="img/food-cost-history.png" alt="Food Cost History distinguishing purchases from estimated consumption costs" /></td>
    </tr>
</table>

## Development setup

### Python requirements

Use Python 3.12, 3.13, or 3.14. This project was initialized with Python 3.14 and Django 6.1.2.

### Create and activate a virtual environment

```powershell
cd "C:\Users\Ronak\Documents\Coding\Personal AI Homelab Platform"
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If PowerShell policy blocks activation, invoke the interpreter directly instead of activating:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### Install dependencies

```powershell
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```


### Video Editor: Windows setup and manual check

These are instructions for a **future target-PC check**, not a claim that Windows, a real model or recordings were verified. Use a fresh Windows virtual environment, not one copied from another OS. From the repository root, install the normal Python requirements above. Copy `.env.example` to a new root `.env`, set a private `DJANGO_SECRET_KEY`, and configure `OLLAMA_BASE_URL=http://localhost:11434`, `OLLAMA_MODEL=qwen3.5:4b` (or an installed model) and, if needed, `OLLAMA_TIMEOUT_SECONDS`. Do not copy secrets indiscriminately.

`qwen3.5:4b` is the project's configured default/example, not evidence that the model is installed, available or verified on the target PC. Confirm the selected model's actual capabilities below. Real Qwen/Ollama, Windows end-to-end, keyboard-only, screen-reader, narrow-browser and live-footage checks remain pending.

Install an FFmpeg build with H.264/AAC encoding and put both executables on `PATH`, or set `FFMPEG_PATH` and `FFPROBE_PATH` in `.env`. Verify:

```powershell
ffmpeg -version
ffprobe -version
```

For optional transcription, install and explicitly cache a model once; this download requires network access. The worker subsequently uses cached models only, on CPU:

```powershell
python -m pip install -r requirements-transcription.txt
python -c "from faster_whisper.utils import download_model; download_model('tiny')"
```

`VIDEO_EDITOR_WHISPER_MODEL` defaults to `tiny`; it may instead identify another already-cached model or local model directory. Whisper may make mistakes.

Install/start Ollama on the PC and make the chosen model available there. Check its actual capabilities rather than assuming them from the name:

```powershell
ollama list
$model = 'qwen3.5:4b' # Must match OLLAMA_MODEL in .env
$body = @{ model = $model } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:11434/api/show' -ContentType 'application/json' -Body $body | Select-Object -ExpandProperty capabilities
```

Confirm `completion` for text drafting and both `completion` and `vision` for frame-assisted drafting. Missing, unknown or incompatible capabilities fail closed; an installed name does not prove either capability. Video drafting requires loopback HTTP and does not follow redirects or proxies.

#### Optional Remotion / HyperFrames graphics setup

The normal FFmpeg workflow does not need Node.js, npm, either graphics package, or a browser. These adapters are opt-in. If checking them on the target PC, use Node.js **22.19 or newer** (the HyperFrames minimum applies to both projects) and an already-installed Chrome/Chromium executable. The worker does not download Node or a browser. Set both variables in the same Windows account/session that will start the Video worker, using the full path to an existing executable:

```powershell
$env:REMOTION_BROWSER_PATH = 'C:\Path\To\chrome.exe'
$env:HYPERFRAMES_BROWSER_PATH = 'C:\Path\To\chrome.exe'
node --version
npm --version
```

Check that Node reports at least `v22.19.0`, and confirm both configured browser paths exist and point to executable browsers. Before installing, review each local manifest, the package dependency/install scripts and applicable license terms. The manifests pin direct package versions (`@remotion/cli`/Remotion `4.0.550`; HyperFrames `0.10.46`), but no lockfile is supplied, so transitive dependencies are not locked by this repository. `npm install` contacts the registry, resolves dependencies and can run package lifecycle scripts; it writes local install artifacts. Do this only on a trusted target PC after the review, not as part of ordinary Python setup:

```powershell
cd graphics/remotion
npm install
cd ../hyperframes
npm install
cd ../..
```

Install the two projects separately. The worker invokes each verified JavaScript CLI entry point from its own `node_modules`, not `npx` or Windows `.cmd` shims. It accepts only the fixed `remotion.pulse` **intro** and `hyperframes.arcade` **outro**, each 1–3 whole seconds. A missing Node executable, package, matching CLI metadata, or explicitly configured browser fails that requested render; there is no silent fallback to another graphic. The adapter constructs a restricted subprocess environment with required platform/locale variables, PATH entries for the package and Node plus system PATH, temporary home/config/cache/temp directories, the explicit browser, and renderer controls. It does not forward arbitrary parent variables, proxy settings, secrets, or Node injection settings such as `NODE_OPTIONS`. HyperFrames telemetry, update checks, and skills are disabled for its worker invocation. Remotion uses a temporary home and no license key is supplied; this does not determine vendor licensing terms or other dependency network behavior. Review current [Remotion CLI documentation](https://www.remotion.dev/docs/cli/render), [Remotion props documentation](https://www.remotion.dev/docs/passing-props), [HyperFrames CLI documentation](https://hyperframes.heygen.com/packages/cli), and [HyperFrames variables documentation](https://hyperframes.heygen.com/concepts/variables) before optional use.

**Existing data and migration:** Stop Django and **all** video workers; back up the SQLite database and media together before transferring or migrating. The default database `backend/db.sqlite3` also contains other modules' data. The default storage is `media/video_editor/`; `VIDEO_EDITOR_STORAGE_ROOT` and `VIDEO_EDITOR_INBOX` can override it. Transfer the complete code including migrations, not just documentation. Migration `0007` keeps at most one active render and one active draft per project, preferring a running job, then the oldest and lowest ID; duplicates are marked failed with prior details retained, not deleted. Inspect kept and failed jobs after migration; ensure no old worker is executing them before any requeue. Reversing the migration does not reactivate failed duplicates. Migrations `0010` and `0011` add graphics-proposal and blocked-reason fields; apply the repository's migration sequence after the backup, but do not assume any migration has already been applied on the target PC. Jobs stuck running after a shutdown have no automatic recovery; stop workers and seek a safe operator/developer recovery before requeueing.

From `backend`, apply migrations and start the local development server; in a **second** activated PowerShell terminal in `backend`, start one worker:

```powershell
python manage.py migrate
python manage.py runserver 127.0.0.1:8000
# Second terminal:
python manage.py run_video_worker
```

**Manual end-to-end checklist:**

1. Open `http://127.0.0.1:8000/video/`, create a project, and use short recordings you own or generated samples. For a model-free render sample, from the repository root create the inbox and a new test video (this tone contains **no speech**):

   ```powershell
   New-Item -ItemType Directory -Force media\video_editor\inbox
   ffmpeg -n -f lavfi -i "color=c=blue:s=320x180:r=30:d=5" -f lavfi -i "sine=frequency=440:duration=5" -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest media\video_editor\inbox\generated-test.mp4
   ```

   `-n` avoids overwriting an existing sample. For transcription/drafting, use a short owned or newly recorded sample with intelligible speech; a tone alone cannot satisfy the speech requirement.
2. Refresh, select inbox files and import by role, in separate gameplay/facecam batches as needed. Originals are copied and hash-checked, not modified. For each gameplay source, inspect and correct the suggested facecam or select none, then save its offset: positive means the camera starts later. Filename, duration and embedded creation-time overlap are **untrusted hints**, not sync verification; file/import dates are not used. Without a saved pair, the legacy latest facecam and project-wide offset apply.
3. Add source-second clips; edit times/title, move earlier/later, include/exclude or remove them. Optionally select predefined FFmpeg arcade intro/outro cards, the fixed Remotion intro or HyperFrames outro (after optional setup above), vivid color and clip transitions. A renderer graphic and an FFmpeg card cannot both occupy the same slot. Cards/graphics are silent; FFmpeg normalizes graphics and adds silence. A dip-to-black changes video only; a crossfade blends video and audio. Transitions require clips of at least 0.5 seconds. Refresh job status, download and play the finished MP4, check cuts and camera alignment, and verify originals remain intact. Export uses 1920×1080/30 FPS H.264/AAC and gameplay audio (or silence); facecam audio is not mixed. The output is stored under `media/video_editor/projects/<project-id>/renders/` by default.
4. If Node/browser packages were separately installed, run a synthetic render with `remotion.pulse` as the intro and another with `hyperframes.arcade` as the outro; also check a no-graphics FFmpeg render. Confirm each finishes or displays a useful setup/render error—never treat an FFmpeg-only render as proof the graphics adapter ran. Inspect output metadata and decodability:

   ```powershell
   ffprobe -v error -show_entries stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels:format=duration -of json "path\to\render.mp4"
   ffmpeg -v error -i "path\to\render.mp4" -f null -
   ```

   Check for the expected 1920×1080, 30 FPS H.264 video and AAC audio profile, plausible duration, and no decode errors. The model-free generated tone sample above is suitable for rendering but contains no speech.
5. On speech-bearing gameplay or its synced facecam, queue transcription and inspect **View transcript** and source-timed SRT. Queue audio analysis and inspect approximate cues; defaults are -12 dBFS peak and -40 dBFS quiet RMS. Queue **Source frames** and inspect the gallery; the default interval is 10 seconds, with a 200-frame limit. Successful reanalysis replaces previous results; failures preserve them. SRT is not remapped to cuts or burned into output.
6. Under **Draft with local Ollama**, select gameplay and leave auto-approval unchecked. The optional graphics-proposal checkbox asks for bounded effects/transitions and fixed graphics choices; it does not request or execute generated code or commands. Queue, let the worker process, refresh, inspect warnings, clips, and render-style proposal. Accepting a style proposal does not add clips or queue a render. Add chosen suggestions individually, correct/reorder clips, then explicitly queue a render. If an approved proposal includes a targeted transition, both referenced suggestions must be added and included and the clips must remain adjacent in edit order; if both are included but a later reorder separates them, export is blocked. Restore their adjacency or revoke that proposal's approval before future exports. The project-scoped POST revocation keeps the draft/clips and does not change already queued snapshots. For a multi-chunk draft, targeted proposal indexes are local to each five-minute chunk and cannot refer across chunk boundaries. Repeat with vision selected only after extracting frames and confirming `vision`; bounded JPEG frames and prepared text are sent to the local model, not audio or video files. Check real results against the source rather than treating valid JSON as editorial accuracy.
7. To test **opt-in auto**, start with an edit you are willing to render and explicitly check the one-request approval box. The worker applies all valid suggestions and bounded style/graphics choices only if the combined edit passes preflight; incompatible proposals remain unapplied in the saved draft, with no render queued. If there are no suggestions, no render is queued. Review mode alone grants no permission. No upload or publication occurs. Refresh until the separate render completes and inspect the output.
8. For failures, inspect the displayed job error, fix the model/capability, source, executable, browser, storage or limits, then queue a new job when no conflicting job is active. Only one active draft and one active render per project are allowed. Render jobs capture the edit, pairing, render options and graphics at enqueue; later changes or revocation require a new render. Revocation affects future exports only; queued snapshots remain unchanged. Supported versioned snapshots retain compatibility with earlier versions, but a legacy render without a snapshot fails rather than rendering the current edit; review and queue a new render.

The temporary preview at `http://127.0.0.1:8765/video/`, when supplied, uses an isolated ephemeral database/storage, no worker, and Python with `--noreload`; it is UI-only, may disappear, and is not the Windows setup or persistent project storage. The debug-only `VIDEO_EDITOR_STUB_MODE=true` path is separately synthetic and calls neither Whisper nor Ollama.

### Run the project

```powershell
cd backend
python manage.py migrate
python manage.py runserver 127.0.0.1:8000
```

### Run tests

```powershell
cd backend
python manage.py test
```

### Project structure

```text
.
├── backend/
│   ├── apps/
│   │   ├── core/
│   │   └── food/
│   ├── config/
│   ├── templates/
│   ├── manage.py
│   └── db.sqlite3
├── docs/
│   └── project-design.md
├── .gitignore
├── README.md
├── requirements.txt
└── .venv/
```

## Documentation

- [Project design](docs/project-design.md): requirements, architecture, modules, technology comparisons, AI safety model, data strategy, job system, and roadmap notes.
- [Video Editor design](docs/modules/video-editor-design.md): approved gameplay workflow, edit-plan/preset contracts, optional renderer roles, offline development, and milestones.
- [Food module design](docs/modules/food-design.md): Food requirements, implemented data foundations, deferred workflows, and cost/nutrition rules.
