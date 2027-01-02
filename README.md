# Personal AI Homelab Platform

A local-first, modular platform for personal applications, information, automation, long-running jobs, and AI-assisted workflows.

The platform is intended to remain useful without AI. AI will provide natural-language interaction, analysis, recommendations, planning, and controlled tool execution on top of ordinary deterministic application features.

> **Status:** Early development; Food, the first AI Assistant slice, and the first deterministic Video Editor workflow are implemented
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
6. Extend the Ollama-backed Assistant with controlled tools around real workflows; a provider-agnostic abstraction and optional cloud providers remain future decisions.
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

The Django control plane contains Core, Food, Assistant and a Video Editor. Video supports copied local recordings, per-gameplay facecam pairing, editable and reorderable timestamp clips, queued FFmpeg rendering with optional effects/transitions, transcription, frames and audio cues. Optional Ollama drafting supports review or explicit per-request auto-approval; guided Create performs bounded local analysis and renders only after explicit per-run authorization. A separate synthetic demo needs no model. Two additional, optional local graphics adapters render a fixed Remotion intro and HyperFrames outro; they require separate Node/browser setup and are not needed for FFmpeg-only editing. Earlier implementation-supplied results recorded on 2026-12-22 reported 304 Video tests passed, 56 focused renderer tests passed, and a passing Django system check; a 2026-12-16 Video/Assistant run reported 182 passed, 0 skipped. These historical code-level reports were not rerun for this documentation update and do not verify live footage, actual renderer output, Windows behavior, or a real Ollama/Qwen model. The guided run page polls a bounded, project-scoped status endpoint while queued/running; the legacy editor job list updates on refresh. Server-side status tests do not verify actual browser interaction; manual keyboard, screen-reader and narrow-browser checks remain unverified. Timeline playback remains deferred. See the [Video design](docs/modules/video-editor-design.md) and [graphics setup](graphics/README.md) for boundaries and verification status. Accounting, receipt imports, inventory, and other personal modules remain future work.

The Assistant provides Ollama-backed chat, discovered installed-model names, shared editable profiles, and permission-gated Food tools with separate write confirmation. Legacy session chat remains available and can still be used without adopting it. The saved-conversation implementation remains experimental. Reliability changes record tool attempts before execution, recover expired retries, and roll back Food confirmations on database failures. The saved UI retains an unresolved request's ID and payload for same-tab retries; its message is temporarily stored in that tab's session storage. Authentication middleware database failures and real deployments remain unverified. Previously supplied Assistant migration results are noted below; Core `0002_systemshutdownrequest` for the shutdown API is not applied to the development database, and those historical results do not establish migration status elsewhere. Model installation is not proof of loaded state or behavior; Ollama is the only provider. Its configured endpoint is not restricted to loopback, so local-only use depends on trusted endpoint/network configuration. Long-term memory and benchmarking remain deferred. Earlier profile/discovery validation reported 751 tests and fake-provider browser checks; those historical browser results do not validate the new saved-conversation controls. See [Assistant persistence and API contract](docs/project-design.md#approved-phase-4-assistant-domain-persistence).

The current source also has a session-authenticated [REST API v1 inventory](docs/API.md) for Core, Food, saved Assistant conversations, and Video. It remains configured-owner browser-session access with CSRF on writes, not a dedicated native-device authentication API. Android clients are not ready for private-network use: current `ALLOWED_HOSTS` are loopback-only, `DEBUG=True`, and `DJANGO_COOKIE_SECURE` defaults to `false`; deliberate host/transport configuration, native credential/enrollment support, and live browser/server verification remain outstanding. No private-network Android readiness is claimed. Saved Assistant routes remain experimental despite prior migration results; known blockers remain. Guided Video auto-approval has preparation and consent-manifest checks but no manual draft-approval gate; source bytes can still change during inference, so it is not safe to rely on.

**Video process-supervision status:** External Remotion/HyperFrames graphics are now disabled by default; `VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=true` opts in experimentally and is not safety-certified. The adapter can report success without proof its browser process has shut down; missing renderer dependencies after entry can leave a persisted shutdown-unconfirmed marker on a running job. Guided FFprobe and standalone frame/audio workers bypass supervised persisted process markers; this does not describe all Video jobs. These shutdown gaps are not fixed. See [external graphics guidance](backend/apps/video_editor/EXTERNAL_GRAPHICS.md) and [Video process-supervision limits](docs/API.md#video-revisions-queues-and-approval-boundary).

Earlier supplied focused results were 106 Video tests, 57 Core auth/session tests, and a clean synthetic migration probe (43/43); they were not rerun here. The isolated **pre-flag** full-suite rerun completed with 1,105 tests, 1 failure, and no skips—not a pass. The failure was a graphics synthetic test expecting `RuntimeError` rather than the shutdown-unconfirmed outcome; the earlier seven failures did not recur. After the flag change, 293 focused tests passed and independent review found no flag bypass. A later isolated full suite passed 1,166 tests with no reported skips on a byte-verified snapshot **before subsequent download changes**, not a post-download full run. Subsequent download-focused tests passed 18, and an actual FFmpeg-only synthetic app render test passed without the worker. The latest earlier isolated full suite passed 1,182 tests with no reported skips, using actual middleware but disabled Assistant migrations and test URLs. The subsequent API milestone supplied results of 268 focused tests passed/0 skipped and 1,243 full-suite tests passed/0 skipped, with clean Django and migration checks; the exact scope and test environment are in [API validation notes](docs/API.md#status-validation-evidence-and-known-limits). These results do not establish real media/provider behavior or approved graphics safety.

The supplied local start attempt failed because `DJANGO_SECRET_KEY` was missing; the server is not running. No secrets were changed.

### Saved Assistant conversations

In `/assistant/`, use **Create saved conversation**, select an existing conversation,
or explicitly **Save this session's legacy history**. A saved conversation can be
opened on another authenticated owner browser using the same selection or
`/assistant/?conversation=<uuid>`. Refresh to see other sessions' updates and Food
proposal outcomes. Creating another conversation preserves the previous archive.
Legacy reset still affects only legacy chat; the saved-turn interruption control
fences an active turn without deleting history.

For an unresolved saved send, retry the original request rather than submitting
a new one. The browser stores its message, version and request ID in same-tab
session storage across refreshes and conversation switches; storage being
unavailable prevents a new saved send. If the draft was edited, retrying asks
for confirmation and preserves the edits. This recovery is tab-scoped: if the
tab or its storage is lost, inspect the saved history before sending again.
When the server confirms the turn failed or was interrupted, the draft remains
available for an explicit new send with a new request ID; no resend is automatic.

Permissions and model/profile configuration remain **per session**, not per saved
conversation. Configure the session in legacy mode before selecting saved chat;
the saved-mode Apply/thinking override controls are disabled. Saved turns use the
current session profile's thinking preference (or configured legacy default).
Food confirmation requires current write permission and the proposal's original
configuration, explicit owner confirmation, an unchanged conversation version,
unexpired proposal and revalidated Food state. Proposals expire after **24 hours**.
Terminal proposals cannot execute again. A failed proposal requires a new one;
a response lost after success can be safely retried with the same IDs.

Food confirmation currently requires the existing **single SQLite database**:
its write lock serializes Assistant confirmation with manual Food mutations.
A conservative hash of all Food state invalidates pending proposals even after
unrelated Food edits. Other database backends fail closed until Food provides a
shared locking contract. There is no worker or automatic retry/approval.

Historical supplied development migration results report Assistant `0001`–`0003`,
Core `0001`, and subsequently Video `0017` applied, all 44/44 graph nodes
recorded, and no drift; no database reset was reported. Video `0017` was
applied before subsequent changes. Core `0002_systemshutdownrequest` has since
been added but was not applied to the development database; the historical
44/44 graph result does not include it. The scratch
`0016 → 0017 → 0016 → 0017` cycle passed, including FAILED/PREPARING cases,
but rolling back destroys preparation and consent data. This does not establish
migration status on another database. Both mounts exist:
`/api/v1/assistant/` and `/assistant/api/persistent/`. The legacy Assistant chat
remains available. Do not rely on saved Assistant/Food proposals until the
unresolved blockers above are fixed.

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

### Single-owner browser authentication

All existing Food, Assistant and Video data is treated as belonging to one trusted
owner. Set the nonsecret `HOMELAB_OWNER_USERNAME` in your environment (see
[.env.example](.env.example)) to the **exact username of an existing active Django
user**. There is no first-user selection, signup, automatic user creation, per-record
ownership or data reassignment. Missing, unknown or disabled owner configuration
fails closed. Do not recycle the owner username or change it to transfer data.

Sign in at `/auth/login/`; `/admin/login/` uses the same owner-only form with
Django's existing admin styling. A regular active owner can use the applications;
admin additionally requires staff permissions, and diagnostics requires superuser
status. For both admin and diagnostics, configure an active owner with staff and
superuser status (Django's normal `createsuperuser` command supplies both when
deliberately setting up a new installation). Other users, including other
superusers, cannot access private routes. No real users were created by this change.

Public endpoints are the two login pages, `GET /api/v1/health/` (static liveness
only, not a database/worker/provider readiness check), `GET /api/v1/auth/csrf/`,
and CSRF-protected `POST /api/v1/auth/login/`. The versioned logout route is
owner-only `POST /api/v1/auth/logout/`. Django staticfiles may serve public UI
assets; never place private data in static directories. No public media mount is
configured. All other routes, including unknown/future paths and downloads,
require the active configured owner. Browser
requests redirect to login with a safely validated `next`; `/api/v1/`, legacy
`/assistant/api/`, guided status and JSON/AJAX requests return a JSON error envelope
with 401 for anonymous access and 403 for authenticated non-owner access.

Sessions and normal Django CSRF protections remain enabled. Login rotates the
session key and CSRF token; logout is a CSRF-protected POST to `/auth/logout/`
(or Django admin logout) and clears the session. Signed-in owners can use the
visible **Sign out** button in command navigation; a GET never logs you out.
Assistant permissions, confirmation requirements and session-concurrency
rules are unchanged. Private responses are no-store and must not be cached by a proxy.

This is not remote-deployment hardening. `DEBUG = True` remains development-only.
Use HTTPS and set `DJANGO_COOKIE_SECURE=true` for HTTPS deployment; the default
false supports localhost HTTP. Configure trusted hosts, transport and host security
deliberately; Tailscale, IP/Host headers and DEBUG never grant application access.
Native-device credentials/enrollment/revocation are **not implemented**; see the
[owner policy and route inventory](docs/project-design.md#single-owner-browser-authentication-phase-2).
The [REST API v1 guide](docs/API.md) describes the login flow, exact method
inventory, pagination and domain-specific write/retry boundaries. There is no
login throttling or public-deployment guarantee. If the API reports
`409 session_stale`, the expired/revoked HttpOnly session cookie must be cleared
outside JavaScript before trying again; no API recovery endpoint exists.

### Local monitoring APIs

The configured signed-in owner can GET `/api/v1/system/monitoring/` and
`/api/v1/system/ollama/`; both return a `data` envelope and no-store headers.
Anonymous and non-owner requests retain the 401/403 API errors. These routes do
not enable remote or native-device access.

The system snapshot reports UTC `sampled_at`, per-metric `state`, `value` and
`unit`. Windows uses native uptime, physical memory and CPU counters; Linux uses
fixed `/proc` files. CPU utilization is a 100 ms aggregate counter delta.
Logical CPU count and root-filesystem disk total/free use Python's OS interfaces
(on Windows, the root of the server's current drive). macOS currently has CPU
count and disk only. The GPU snapshot may report NVIDIA GPU-0 utilization,
memory used/total and temperature on native Windows. The implementation resolves
`nvidia-smi.exe` only from the native Windows system directory. GPU metrics are
unavailable outside Windows and when the executable is missing or fails, times
out, or returns invalid data; unsupported or failed measurements are null, not
zero. No GPU command output or arbitrary path is queried or returned.

Ollama discovery reports `installed`, `empty`, `unavailable`, `timeout` or
`provider_error`; failed installed lists are null, not empty. `loaded` is an array
of validated running model names returned by Ollama's `/api/ps`; it is `[]` when
no running models are reported and `"unknown"` when running discovery fails.
Running discovery is independent of installed-model discovery. Neither discovery
result proves inference health or worker liveness. The existing provider uses a
socket timeout capped at three seconds; DNS, redirects and repeated socket
operations are not a total wall-clock deadline. The existing provider allows
non-loopback endpoints and proxy/redirect behavior, so use a trusted local
configuration. No inference is performed.

Each endpoint keeps a separate, locked, in-process snapshot for 10 seconds after
sampling completes, including failures; `cache.age_seconds` is monotonic age
and `cache.ttl_seconds` is the refresh threshold. `sampled_at` is the UTC
completion time, not the time of each individual measurement. Concurrent refreshes
wait for the same sample; multiple Django processes have independent caches.
Synthetic tests cover the Windows NVIDIA probe and running-model parsing; they
do not verify real host counters, an actual Windows GPU or an Ollama
installation. See [monitoring design](docs/project-design.md#local-system-and-ollama-monitoring-phase-3).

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

Video now has two distinct entry points: the existing manual/review-first editor and **Create a guided video**, which runs a bounded, local analysis/draft/render pipeline. This section is a **future target-PC checklist**, not a claim that Windows, real footage, Whisper, Ollama/Qwen, or a full Create run were verified. Use a fresh Windows virtual environment, not one copied from another OS. A response from a server already bound to port 8000 is not workflow verification; check the process, database, storage, worker and model you intend to use.

The guided Create action explicitly authorizes automatic approval and rendering for that run only, without a manual draft gate; it does not publish or upload. Video upload is unimplemented and blocks Android uploads; investigation has stopped. No upload endpoint, guard, models or migration `0018` shipped, and no WSGI-only upload design was shipped. Create synchronously copies sources into a reserved preparation and binds a consent manifest before queuing. A blocked disk read can stall the request, and orphan staging or uncertain reservations need manual inspection; retry ambiguous requests with the same key and exact original inputs. Viewing the form does not start AI. After import and source decisions, the worker checks the configured local Ollama model for both `completion` and `vision` before analysis and drafting. If source roles, chronology or camera pairing are uncertain, the run pauses for your decision rather than guessing. Source bytes can still change during inference; explicit confirmation and checks do not make footage immutable. Do not rely on this workflow as safe or complete. See the [Video design](docs/modules/video-editor-design.md) and [REST API v1 limitations](docs/API.md#video-revisions-queues-and-approval-boundary) for recovery, storage and API boundaries.

Implementation agents supplied a final result of 304 Video tests passed after a test-fixture fix, 56 focused renderer tests passed, and a passing Django system check. These code-level results are not Windows/model/real-footage/browser or renderer-output verification and were not rerun for this documentation change.

From the repository root, install the normal Python requirements above. Copy `.env.example` to a new root `.env`, set a private `DJANGO_SECRET_KEY`, and configure `OLLAMA_BASE_URL=http://localhost:11434`, `OLLAMA_MODEL=qwen3.5:4b` (or an installed model), and, if needed, `OLLAMA_TIMEOUT_SECONDS`. Do not copy secrets indiscriminately. The configured model name is an example/default, not proof it is installed or vision-capable.

`qwen3.5:4b` is the project's configured default/example, not evidence that the model is installed, available or verified on the target PC. Confirm the selected model's actual capabilities below. Guided Create requires both `completion` and `vision`; the separate review-first editor's text-only draft needs `completion`, and its optional frame-assisted draft also needs `vision`. Real Qwen/Ollama, Windows end-to-end, keyboard-only, screen-reader, narrow-browser and live-footage checks remain pending.

Install an FFmpeg build with H.264/AAC encoding and put both executables on `PATH`, or set `FFMPEG_PATH` and `FFPROBE_PATH` in `.env`. Verify:

```powershell
ffmpeg -version
ffprobe -version
```

Guided Create runs with audio-bearing sources, and optional transcription in the review-first editor, need faster-whisper and a locally cached model. A source with no audio stream skips transcription. Install and explicitly cache a model once; downloading it requires network access. The worker uses cached models only, on CPU:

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

For guided Create, confirm that the selected model reports both `completion` and `vision`. The manual editor's text-only draft requires `completion`; frame-assisted drafting requires both. Missing, unknown or incompatible capabilities fail closed; an installed name does not prove either capability. Video drafting requires loopback HTTP and does not follow redirects or proxies.

#### Optional Remotion / HyperFrames graphics setup

The normal FFmpeg workflow does not need Node.js, npm, either graphics package, or a browser. These adapters are disabled by default; opt-in is experimental and not safety-certified. Set `VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=true` in both the Django application and Video worker environments and restart both only if accepting the [documented shutdown risks](backend/apps/video_editor/EXTERNAL_GRAPHICS.md). If checking them on the target PC, use Node.js **22.19 or newer** (the HyperFrames minimum applies to both projects) and an already-installed Chrome/Chromium executable. The worker does not download Node or a browser. Set both variables in the same Windows account/session that will start the Video worker, using the full path to an existing executable:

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

**Existing data and migration:** Stop Django and **all** video workers; back up the SQLite database and managed media together before transferring or migrating. The default database `backend/db.sqlite3` also contains other modules' data. The default storage is `media/video_editor/`; `VIDEO_EDITOR_STORAGE_ROOT` and `VIDEO_EDITOR_INBOX` can override it. Transfer the complete code including migrations, not just documentation. Do not assume any migration has already been applied on the target PC: migrations `0012`–`0016` add guided-run/phase state, request and revision fields, worker leases, and output-checksum/retry-validation fields and constraints. These schema migrations are additive; this documentation update did not apply them to a user database. Review the migration sequence and take the backup before applying it. Earlier migration `0007` keeps at most one active render and one active draft per project, preferring a running job, then the oldest and lowest ID; duplicates are marked failed with prior details retained, not deleted. Inspect kept and failed jobs after migration; ensure no old worker is executing them before any requeue. Reversing `0007` does not reactivate failed duplicates. Migrations `0010` and `0011` add graphics-proposal and blocked-reason fields.

Guided runs have lease/heartbeat recovery: the worker only recovers a run after its execution lock is free, revalidates source/checkpoint evidence, and exposes an explicit retry rather than automatically restarting work. Legacy standalone jobs do not use that guided retry workflow; a forced shutdown may require operator/developer handling. A forcibly killed native media process or orphan temporary file may also need inspection.

From `backend`, apply migrations and start the local development server; in a **second** activated PowerShell terminal in `backend`, start one worker:

```powershell
python manage.py migrate
python manage.py check
python manage.py runserver 127.0.0.1:8000
# Second terminal:
python manage.py run_video_worker
```

**Guided Create target-PC check (not yet verified on Windows):**

1. With the target project's server and one worker that you started, add a short owned recording with visible gameplay and clear speech to the configured inbox. For a facecam check, add its recording too. Open `/video/`, create a project, then choose **Create a guided video** and select the inbox recordings. Use a target PC with the configured Whisper model cached and the configured local Ollama model reporting both required capabilities.
2. Submit Create and follow the run status and phase messages. Confirm the local preflight succeeds before analysis; if roles, order or pairing are uncertain, make the requested decision in the run page. Check that full-source analysis and a non-empty validated draft proceed to render, while an invalid/empty result does not auto-render. The UI status endpoint is project-scoped and bounded; this does not imply upload or publication.
3. Use **Verify and download MP4** only when the run reports a completed output. Play it and inspect metadata/decodability with the FFprobe/FFmpeg checks below. Confirm the source and any earlier output remain unchanged. Then inspect generated tracks and, if desired, authorize a track revision: change an include/trim or audio gain and confirm it is a separate run/output that does not request another model draft. Check gameplay/camera synchronization and mixed audio with your own source; audio quality is not guaranteed by successful rendering.
4. Optionally queue cancellation while work is active and retry a failed/recovered phase only after correcting the issue. Recovery is not an automatic retry. Check the target file/database/media backup before applying migrations; test the workflow on owned or generated footage.

**Existing manual/review-first editor end-to-end checklist:**

1. Open `http://127.0.0.1:8000/video/`, create a project, and use short recordings you own or generated samples. For a model-free render sample, from the repository root create the inbox and a new test video (this tone contains **no speech**):

   ```powershell
   New-Item -ItemType Directory -Force media\video_editor\inbox
   ffmpeg -n -f lavfi -i "color=c=blue:s=320x180:r=30:d=5" -f lavfi -i "sine=frequency=440:duration=5" -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest media\video_editor\inbox\generated-test.mp4
   ```

   `-n` avoids overwriting an existing sample. For transcription/drafting, use a short owned or newly recorded sample with intelligible speech; a tone alone cannot satisfy the speech requirement.
2. Refresh, select inbox files and import by role, in separate gameplay/facecam batches as needed. Originals are copied and hash-checked, not modified. For each gameplay source, inspect and correct the suggested facecam or select none, then save its offset: positive means the camera starts later. Filename, duration and embedded creation-time overlap are **untrusted hints**, not sync verification; file/import dates are not used. Without a saved pair, the legacy latest facecam and project-wide offset apply.
3. Add source-second clips; edit times/title, move earlier/later, include/exclude or remove them. Optionally select predefined FFmpeg arcade intro/outro cards, the fixed Remotion intro or HyperFrames outro (after optional setup above), vivid color and clip transitions. A renderer graphic and an FFmpeg card cannot both occupy the same slot. Cards/graphics are silent; FFmpeg normalizes graphics and adds silence. A dip-to-black changes video only; a crossfade blends video and audio. Transitions require clips of at least 0.5 seconds. Refresh job status, download and play the finished MP4, check cuts and camera alignment, and verify originals remain intact. Export uses 1920×1080/30 FPS H.264/AAC and gameplay audio (or silence); facecam audio is not mixed. The output is stored under `media/video_editor/projects/<project-id>/renders/` by default.
4. Only if the experimental flag is enabled and its documented risks accepted, and Node/browser packages were separately installed, run a synthetic render with `remotion.pulse` as the intro and another with `hyperframes.arcade` as the outro; also check a no-graphics FFmpeg render. Confirm each finishes or displays a useful setup/render error—never treat an FFmpeg-only render as proof the graphics adapter ran or of browser shutdown. Inspect output metadata and decodability:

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

For Assistant setup, configure `OLLAMA_BASE_URL` for the Ollama endpoint you intend to use, start that service, and open `/assistant/`. **Refresh models** queries Ollama for its installed-model list; the monitoring API independently reports running names from `/api/ps` as `loaded`, or `"unknown"` if that discovery fails. The Assistant neither enforces loopback-only URLs nor bypasses proxies or refuses redirects, so a local-only setup must use a trusted local endpoint and network. The Assistant profile schema migration, [0001_initial.py](backend/apps/assistant/migrations/0001_initial.py), was applied to the development database in the supplied migration result; confirm migration status separately for any other database.

### Centralized diagnostics setup and recovery

The current code writes bounded, structured Python JSONL events for requests and instrumented Video worker/run/phase/job activity. It is not a general capture of all Python logs. Diagnostics are best effort: failures can lose events without stopping the application, and they cannot reconstruct errors from before logging or events already lost or rotated.

After applying migrations, create an administrator from `backend` if you do not already have one:

```powershell
python manage.py createsuperuser
```

Start the server as above, configure `HOMELAB_OWNER_USERNAME` to that active superuser's exact username, sign in at `http://127.0.0.1:8000/admin/login/`, then open `http://127.0.0.1:8000/diagnostics/`. Django's `createsuperuser` supplies staff and superuser status. Every diagnostics page, run detail and export requires the owner and active superuser status; anonymous browser requests redirect to `/auth/login/`, and authenticated non-owners or non-superusers are denied. Ordinary Video pages now also require the owner. Keep the server on a trusted host and network: the current development settings have `DEBUG = True` and are not production security settings.

Settings are environment variables or entries in the root `.env`, loaded at startup. Set the same values for Django and every cooperating worker; restart them after changes. Choose a private local directory that resolves **outside the repository**, including after resolving symlinks. The default is `~/.personal-ai-homelab/diagnostics` under the process user's home; check that it is outside your checkout and shared by the intended processes. For example, on Windows use a private directory such as `C:\PersonalAI-Diagnostics` outside the checkout for `DIAGNOSTICS_DIR`, after arranging its access controls.

| Setting | Default | Accepted values |
| --- | --- | --- |
| `DIAGNOSTICS_DIR` | `~/.personal-ai-homelab/diagnostics` | Nonempty path resolving outside the repository |
| `DIAGNOSTICS_MAX_BYTES` | `5242880` | 4096–52428800 bytes per log file |
| `DIAGNOSTICS_BACKUP_COUNT` | `5` | 0–20 rotated files in addition to the active file |
| `DIAGNOSTICS_LOCK_WAIT_MS` | `250` | 0–2000 milliseconds |

Values are checked lazily; invalid settings make diagnostics unavailable, not Django. Cooperating processes on one host must use the same directory and settings and reliable OS file locks. The active `events.jsonl`, numbered backups and `.events.lock` share a lock for writes, rotation and reads. Do not replace or unlink the lock file while processes are running. POSIX creation applies directory `0700` and file `0600`; on Windows, `chmod` does not establish private ACLs. Configure and verify Windows directory and inherited file ACLs yourself. Network/shared filesystem locking and Windows execution have not been verified; this mechanism is not protection against a hostile local user racing filesystem changes.

#### Severity-based time retention

Time retention is enabled by default and uses UTC event timestamps. The default age limits are 24 hours for `DEBUG`/`INFO`, 72 hours for `WARNING`/`ERROR`, and 168 hours for `CRITICAL`. `DIAGNOSTICS_RETENTION_ENABLED` accepts `true`, `false`, `1` or `0` (case-insensitive). Each `DIAGNOSTICS_RETENTION_{ROUTINE,WARNING,CRITICAL}_HOURS` value must be an integer from 1 to 720, in nondecreasing severity order. `DIAGNOSTICS_RETENTION_INTERVAL_SECONDS` accepts 10–3600 (default `60`); `DIAGNOSTICS_RETENTION_TICK_BYTES` accepts 65536–1048576 (default `262144`). Set these consistently for cooperating processes and restart them after changes. Invalid retention settings do not prevent Django startup, but maintenance will not run.

Maintenance is incremental and conservative: each tick examines one bounded file step (up to 2000 records and a configured byte budget). Only complete, validated UTC JSONL records are eligible for time expiry. Unknown/opaque records, malformed or partial tails, future-dated records and uncertain files are preserved; unsupported or oversized candidates can block maintenance. This means retention may take multiple ticks and may leave expired records in place rather than risk deleting uncertain data. Separately, the stream's byte/file rotation can evict the oldest eligible backup under size pressure before its severity-based age limit; size eviction is also refused when the file cannot be validated or safely certified. Neither policy is a guarantee that all records will remain for their nominal age.

From `backend`, inspect a bounded dry-run first; the command is dry-run unless `--apply` is explicitly supplied. `--max-ticks` is limited to 1–1000 and defaults to one tick:

```powershell
python manage.py maintain_diagnostics --max-ticks 20
python manage.py maintain_diagnostics --max-ticks 20 --apply
```

The result is a bounded summary, not a complete inventory. Applying retention modifies the diagnostic stream; keep any backup private and stop cooperating processes before manual directory recovery. A continuously running Video worker schedules bounded apply work on its maintenance timer, off the job-execution thread. `python manage.py run_video_worker --once` processes at most one queued job and does not schedule maintenance; scheduler contention or an unfinished backlog may defer work. Maintenance is best effort and can fail without stopping ordinary application or Video job work.

The system page filters retained events by event type, component, severity, project/run/job/phase IDs and time; request IDs are displayed but have no UI filter. A signed-in superuser can follow **Run diagnostics** from a guided run to see its metadata, phases and correlated events, and use **Download sanitized ZIP**. These responses use private no-store/no-cache controls and `nosniff`. The ZIP is a CSRF-protected POST bounded to 100 retained events, 100 phase records and 1 MiB; it omits exception frames. The UI can show an allowlisted exception class and up to 12 predefined backend-relative code frames with function and line; these are not raw tracebacks. The closed schema excludes exception messages, secrets, worker tokens, absolute paths, process stderr, prompts, transcripts and media. It is not a guarantee of perfect redaction: protect logs and review an export before sharing it. New phase-less Video job failures store a fixed safe message; the project page masks historical phase-less error text, but existing database rows are not rewritten. This does not sanitize other stored data or pages. Nothing is uploaded automatically. See [security and architecture](docs/project-design.md#centralized-diagnostics-current-code) and [Video diagnostics](docs/modules/video-editor-design.md#guided-run-diagnostics).

**If diagnostics are unavailable or events are missing:**

1. Check the process console for the rate-limited `Diagnostics unavailable; events may be lost.` warning. Check matching configuration, outside-repository resolution, directory permissions/ACLs, disk space, lock contention and filesystem reliability. An empty or truncated timeline is not proof that no error occurred; pages can shift while logs rotate or new events arrive.
2. Stop Django and **all** cooperating workers before examining or changing the diagnostic directory. Make a private backup of the **entire** directory, including hidden entries and numbered files, without following symlinks; protect that backup as sensitive data. Do not delete files or replace the lock to clear an error.
3. If any `.rotation-*` entry exists, reads and writes fail closed, even if it is a file or symlink; directory scans also fail closed beyond 1024 entries. Without following links, inspect the backup and reconcile the live `events.jsonl`, numbered backups and staged artifacts; preserve all retained data, avoid overwriting existing files, and seek operator/developer help if their correct order or ownership is uncertain. After verifying the retained layout, securely archive the staging entries outside the diagnostic directory, then restart the processes. A failed rollback can temporarily exceed the configured retention limit until manual handling; a crash can also leave an incomplete layout.
4. Recheck availability and the relevant run after restart. Missing events cannot be recovered from diagnostics alone; a reported write failure can also occur after publication. No fsync or crash-atomicity guarantee is made. For interrupted Video work, follow the [guided recovery rules](docs/modules/video-editor-design.md#progress-recovery-revisions-and-boundaries), not assumptions about a PC shutdown.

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
