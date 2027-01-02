# REST API v1

This is a source-verified inventory of the versioned Django REST API mounted at
`/api/v1/`. It describes the current implementation, not a promised external
service contract or a generated OpenAPI schema. The paths and methods below
come from the current URLconfs and view decorators; examples show the JSON
shapes used by those views. The latest supplied test and check results are
summarized under [Status, validation evidence, and known limits](#status-validation-evidence-and-known-limits);
they do not establish live API or browser behavior.

The API is for the single configured local owner using a browser session. It is
not a native-device credential system, public API, or remote-deployment
hardening layer. Native Android/Wear clients, login throttling, public
deployment, and device credential enrollment/revocation are not implemented.
Use the [owner and deployment notes in the README](../README.md#single-owner-browser-authentication).
The current settings allow only `127.0.0.1` and `localhost`, keep `DEBUG=True`,
and default `DJANGO_COOKIE_SECURE` to `false`. No private-network Android or
browser/server readiness has been verified; host and transport configuration
and a dedicated native authentication/enrollment flow remain blockers. A
previous server startup attempt failed because `DJANGO_SECRET_KEY` was absent;
the setting is required.

## Authentication, CSRF, and session lifecycle

Except for the public endpoints listed below, every versioned route requires
the configured active owner. Anonymous JSON/API requests receive `401`; an
authenticated non-owner receives `403`. Successful private responses are
marked private/no-store. Browser session cookies are HttpOnly; mutations keep
Django's CSRF protection.

The exact public v1 routes are:

| Path | Method | Access and result |
| --- | --- | --- |
| `/api/v1/health/` | GET | Anonymous static liveness only |
| `/api/v1/auth/csrf/` | GET | Anonymous; returns `{"data":{"csrf_token":"..."}}` |
| `/api/v1/auth/login/` | POST | Anonymous CSRF-protected JSON login |

`/api/v1/auth/logout/` is **owner-only POST**, not a public route. There is no
GET logout. The separate browser form routes `/auth/login/` and
`/auth/logout/` are outside the versioned API.

For a same-origin browser client, first fetch a CSRF token, then submit
credentials with that token. The browser stores and sends the session/CSRF
cookies; JavaScript does not read or set the HttpOnly session cookie.

```javascript
const csrfResponse = await fetch("/api/v1/auth/csrf/", {
  credentials: "same-origin",
});
const { data: { csrf_token } } = await csrfResponse.json();

const loginResponse = await fetch("/api/v1/auth/login/", {
  method: "POST",
  credentials: "same-origin",
  headers: {
    "Content-Type": "application/json",
    "X-CSRFToken": csrf_token,
  },
  body: JSON.stringify({ username: "owner-name", password: "..." }),
});
// Success: {"data":{"authenticated":true}}
```

Login accepts exactly `username` and `password`; it rotates the session key and
CSRF token. A logout request is `POST /api/v1/auth/logout/` with
`Content-Type: application/json`, `X-CSRFToken: <fresh token>`, and body `{}`.
Success returns `{"data":{"authenticated":false}}` and expires the session
cookie. Invalid credentials and a valid non-owner identity share
`401 invalid_credentials`; malformed JSON is `400`, unsupported media type is
`415`, and CSRF rejection is `403`. Logout requires the owner session.

If the server-side session expired or was revoked while the browser still
sends its HttpOnly session cookie, trying to log in again returns
`409 session_stale`. The API does not have a recovery endpoint, and
browser JavaScript cannot clear that cookie. Clear the stale session cookie
using browser/site-data controls outside JavaScript, then fetch a fresh CSRF
token and sign in again. Do not retry login repeatedly with the stale cookie.

## Conventions and error handling

- Include the trailing slash shown in each path. Django can redirect a known
  slashless GET/HEAD route; do not rely on redirects for writes. Unknown paths
  are not redirected.
- Use JSON request bodies and `Content-Type: application/json` for mutations.
  The JSON session endpoints enforce this. Session-authenticated writes require
  `X-CSRFToken`.
- Most successful JSON responses use `{"data": ...}`. List endpoints usually
  add `"next"`; a few include additional fields such as `version` or
  `revision`. Binary render downloads are the exception.
- Errors normally use
  `{"error":{"code":"...","message":"...","fields":{...}}}`. Validation
  details appear in `fields`. Error codes and statuses are endpoint-specific;
  do not treat a successful source inventory as a promise that every failure
  uses one exact status.
- Common outcomes include `400` invalid/validation input, `401` unauthenticated,
  `403` forbidden or CSRF failure, `404` missing/unknown path or resource,
  `405` method not allowed, `409` state/version/idempotency conflict,
  `413` oversized request, `415` unsupported media type, `429` if a throttling
  layer rejects a request, `500` sanitized unexpected failure, and `503`
  unavailable dependencies/database. Ordinary reads/updates return `200`,
  creates return `201`, and asynchronous Video enqueue returns `202`. No login
  throttling is implemented; the
  presence of a `429` error shape is not a rate-limit guarantee. Some Assistant
  operations also return `410` for expired proposals and `502` for failed
  provider turns; asynchronous Video submissions return `202`.
- `GET /api/v1/health/` is anonymous and always reports static `ok` plus API
  version. It is **liveness only**; it does not inspect a database, worker,
  Ollama, or host resource. Owner-only `GET /api/v1/readiness/` checks only
  database availability and returns `200 ready` or `503 not_ready`. It does
  not certify a worker or provider. `GET /api/v1/version/` returns the API
  version. The two owner-only monitoring routes report local system and
  Ollama snapshots; their detailed platform, timeout, and cache limits are in
  [README: Local monitoring APIs](../README.md#local-monitoring-apis).

## Route and method inventory

All paths in the tables are absolute from the site root and include their
trailing slash. Methods shown are the methods declared by the current views.
Except for the three public routes above, these paths require the configured
owner and session CSRF for writes. Unknown/future API routes remain private.

### Core

| Path | Methods | Purpose |
| --- | --- | --- |
| `/api/v1/readiness/` | GET | Database-only readiness check; owner-only |
| `/api/v1/version/` | GET | API version; owner-only |
| `/api/v1/system/monitoring/` | GET | Local host metric snapshot, including optional native-Windows NVIDIA GPU-0 metrics; owner-only |
| `/api/v1/system/ollama/` | GET | Configured Ollama installed and running-model status; owner-only |
| `/api/v1/system/shutdown/` | POST | Schedule the fixed Windows shutdown action; owner-only, session+CSRF, requires `Idempotency-Key` |
| `/api/v1/system/shutdown/{request_uuid}/` | GET | Inspect an owner-scoped shutdown request; owner-only |

### Local monitoring endpoint details

`GET /api/v1/system/monitoring/` returns a UTC `sampled_at`, a 10-second
snapshot `cache`, and per-metric objects with `state`, `value`, and `unit`.
The snapshot includes `gpu.utilization`, `gpu.memory_used`,
`gpu.memory_total`, and `gpu.temperature`. On native Windows, those fields may
report NVIDIA GPU 0 through `nvidia-smi.exe` resolved only from the native
Windows system directory. They are unavailable outside Windows and when the
executable is missing or fails, times out, or returns invalid data; unavailable
measurements use `state: "unavailable"` and `value: null`. No GPU command output
or executable path is returned.

`GET /api/v1/system/ollama/` reports `state`, `models`, and `loaded`.
`models` is the validated installed-model list (`[]` when Ollama is reachable
and has no installed models, or `null` for discovery failures). `loaded` is an
array of validated names returned as running by `/api/ps`, including `[]` when
Ollama reports no running models. Running discovery is independent of installed
discovery, and `loaded: "unknown"` means running discovery failed or could not
be established; it is not an empty running list. Synthetic tests cover the
GPU and running-model parsing, while a real Windows GPU has not been verified.

### Windows shutdown request

`POST /api/v1/system/shutdown/` is an owner-only, session-authenticated,
CSRF-protected Windows action. It requires an `Idempotency-Key` and the exact
JSON body `{"confirm":"SHUTDOWN"}`. The server resolves `shutdown.exe` from
the native Windows system directory and invokes only the fixed
`/s /t 60 /c "Homelab owner requested shutdown."` arguments with
`shell=False`. The request does not accept a command, executable path, delay,
or other arguments; there is no cancellation endpoint.

A `202` means Windows accepted a scheduled shutdown, not that the computer
actually shut down. Repeating the same key and exact body replays the saved
result; reusing that key with a changed body conflicts. Pending, unknown, and
failed reservations never relaunch the command automatically.
Inspect them through the owner-only
`GET /api/v1/system/shutdown/{request_uuid}/` endpoint and verify the host
state before any separately confirmed new operation. These routes require
Core migration
[`0002_systemshutdownrequest`](../backend/apps/core/migrations/0002_systemshutdownrequest.py).
That migration has not been applied to the development database. The API's
Windows runtime and actual shutdown behavior have not been exercised.

### Food

All mutating Food routes below require an `Idempotency-Key`, except the
read-only calculation POST. See [Idempotency](#idempotency-and-durable-writes).
Decimals in Food JSON responses are represented as strings.

| Path | Methods | Purpose / query |
| --- | --- | --- |
| `/api/v1/food/items/` | GET, POST | Catalogue; GET supports `q` and `before` |
| `/api/v1/food/items/{id}/` | GET, PATCH | Catalogue item; GET `?edit_state=1` returns an edit token |
| `/api/v1/food/items/{id}/prices/` | GET, POST | Price observations |
| `/api/v1/food/items/{id}/prices/{price_id}/` | GET, PATCH | Price observation; GET `?edit_state=1` returns an edit token |
| `/api/v1/food/items/{id}/calculate/` | POST | Read-only nutrition/estimated-cost calculation |
| `/api/v1/food/recipes/` | GET, POST | Recipes; GET supports `before` |
| `/api/v1/food/recipes/{id}/` | GET, PATCH | Recipe estimate/detail/edit; GET supports `?edit_state=1` |
| `/api/v1/food/recipes/{id}/ingredients/` | GET, POST | Recipe ingredients |
| `/api/v1/food/recipes/{id}/ingredients/{ingredient_id}/` | GET, PATCH, DELETE | Ingredient detail/edit/confirmed deletion |
| `/api/v1/food/batches/` | GET, POST | Meal-prep batches; GET supports `before` |
| `/api/v1/food/batches/{id}/` | GET | Batch and stored-snapshot totals |
| `/api/v1/food/batches/{id}/ingredients/` | GET | Batch ingredient snapshots; paginated |
| `/api/v1/food/batches/{id}/consumption/` | POST | Log batch consumption |
| `/api/v1/food/consumption/` | GET, POST | Consumption entries; GET supports `date` and `before` |
| `/api/v1/food/consumption/quick-add/` | POST | Create user-entered Quick Add consumption |
| `/api/v1/food/consumption/{id}/` | GET, PATCH, DELETE | Entry detail/edit/confirmed deletion; GET supports `?edit_state=1` |
| `/api/v1/food/consumption/{id}/recalculate/` | POST | Confirmed catalogue-based recalculation |
| `/api/v1/food/purchases/` | GET, POST | Actual purchases; GET supports `date` and `before` |
| `/api/v1/food/purchases/{id}/` | GET | Purchase detail |
| `/api/v1/food/summary/` | GET | Daily nutrition/consumption summary and separate purchase totals; optional `date` |
| `/api/v1/food/cost-history/` | GET | Date-scoped cost events; `date` and numeric `offset` |

### Assistant saved conversations (experimental)

These are persistent-conversation endpoints, not the older session-chat UI
endpoints. Historical supplied development migration results reported
Assistant `0001`–`0003`, Core `0001`, and subsequently Video `0017` applied,
with 44/44 graph nodes recorded and no drift; no database reset was reported.
The later-added Core `0002_systemshutdownrequest` has not been applied to the
development database. The historical 44/44 result does not include that
migration and does not establish migration status on another database. The
saved Assistant API and Food proposal flow remain experimental/incomplete; do
not rely on them until the documented blockers are resolved. Legacy session
chat remains separate. No native Android/Wear implementation is included.
The same Assistant URLconf is also mounted at the non-v1 compatibility path
`/assistant/api/persistent/`; it has the same relative path/method set but is
not part of the `/api/v1/` inventory.

| Path | Methods | Purpose |
| --- | --- | --- |
| `/api/v1/assistant/conversations/` | GET, POST | List/create; GET supports `archived=true|false` and UUID `before` |
| `/api/v1/assistant/conversations/adopt/` | POST | Explicitly adopt this browser session's legacy history with `{"confirm":true}` |
| `/api/v1/assistant/conversations/{uuid}/` | GET, PATCH | Summary/proposals; PATCH renames with `title` and `version` |
| `/api/v1/assistant/conversations/{uuid}/history/` | GET | Ordered message history; `after` sequence cursor |
| `/api/v1/assistant/conversations/{uuid}/send/` | POST | Submit/replay a turn with `message`, `version`, and `request_id` |
| `/api/v1/assistant/conversations/{uuid}/turns/by-request/{uuid}/` | GET | Poll turn status using its request ID |
| `/api/v1/assistant/conversations/{uuid}/interrupt/` | POST | Fence active turn with current `version` |
| `/api/v1/assistant/conversations/{uuid}/archive/` | POST | Archive without deleting history; requires `version` |
| `/api/v1/assistant/conversations/{uuid}/unarchive/` | POST | Unarchive; requires `version` |
| `/api/v1/assistant/proposals/{uuid}/` | GET | Inspect owner-scoped Food proposal |
| `/api/v1/assistant/proposals/{uuid}/confirm/` | POST | Explicitly confirm proposal with `conversation_id`, `version`, `confirm:true` |
| `/api/v1/assistant/proposals/{uuid}/reject/` | POST | Reject proposal with `conversation_id` and `version` |
| `/api/v1/assistant/profiles/` | GET | Safe profile metadata |
| `/api/v1/assistant/tools/` | GET | Tool names and current session permissions |

Saved turns use application-level UUID request IDs, not the generic
`Idempotency-Key`. A successful retry with the same request ID and identical
message/version returns the saved reply without a second inference. A changed
payload with that ID conflicts. Failed or interrupted turns are not silently
re-run: inspect
`GET .../turns/by-request/{request_id}/`, and only start a new attempt with a
new explicit request ID after a definitive terminal failure. A turn lease is
10 minutes; expired turn/tool-attempt recovery is lazy on inspection/send, not
a scheduled worker. Food proposals expire after 24 hours and require a
separate owner confirmation; the proposal is not itself approval. Archive
preserves history; no delete/reset-to-empty endpoint is present.

Turn polling includes `failure_code` only for allowlisted failed or interrupted
outcomes: `provider_failed` or `turn_failed` for failed turns, and
`turn_interrupted`, `lease_expired`, or `owner_interrupted` for interrupted
turns. Provider exception text and other internal exception/outcome details
are not returned. The existing `request_id` retry and idempotency behavior is
unchanged.

### Video Editor

Video resource paths are scoped beneath the project UUID. Database IDs within
a project are integers. Analysis, draft, render, and guided-run creation
enqueue durable job/run records and return `202`; poll the project-scoped
status path rather than expecting work to finish in the request. Pages are
bounded to 50 records unless otherwise noted.

| Path | Methods | Purpose / notes |
| --- | --- | --- |
| `/api/v1/video/projects/` | GET, POST | List by UUID `after` cursor / create project |
| `/api/v1/video/projects/{project_uuid}/` | GET, PATCH | Project detail/edit |
| `/api/v1/video/projects/{project_uuid}/settings/` | GET, PATCH | Facecam sync offset |
| `/api/v1/video/projects/{project_uuid}/assets/` | GET | Project assets; does not expose private file paths or hashes |
| `/api/v1/video/projects/{project_uuid}/assets/{asset_id}/pairing/` | GET, PUT | Confirm/update scoped gameplay/facecam pairing |
| `/api/v1/video/projects/{project_uuid}/assets/{asset_id}/transcript/` | GET | Transcript segments, time ordered |
| `/api/v1/video/projects/{project_uuid}/assets/{asset_id}/audio/results/` | GET | Audio cue results, time ordered |
| `/api/v1/video/projects/{project_uuid}/assets/{asset_id}/frames/results/` | GET | Extracted frame timestamps, time ordered |
| `/api/v1/video/projects/{project_uuid}/clips/` | GET, POST | List/create clips; listing uses signed `after` cursor and project `revision` |
| `/api/v1/video/projects/{project_uuid}/clips/order/` | PUT | Atomic ordering of up to 500 clips |
| `/api/v1/video/projects/{project_uuid}/clips/{clip_id}/` | GET, PATCH, DELETE | Scoped clip read/edit/delete |
| `/api/v1/video/projects/{project_uuid}/jobs/` | GET | Project job list |
| `/api/v1/video/projects/{project_uuid}/jobs/{job_id}/` | GET | Project-scoped job status |
| `/api/v1/video/projects/{project_uuid}/jobs/{job_id}/download/` | GET | Download a completed standalone render |
| `/api/v1/video/projects/{project_uuid}/jobs/{job_id}/cancel/` | POST | Cancel a queued standalone job only |
| `/api/v1/video/projects/{project_uuid}/assets/{asset_id}/transcribe/` | POST | Queue transcription |
| `/api/v1/video/projects/{project_uuid}/assets/{asset_id}/frames/` | POST | Queue frame extraction; requires `interval_seconds` |
| `/api/v1/video/projects/{project_uuid}/assets/{asset_id}/audio/` | POST | Queue audio analysis; requires loud/quiet thresholds |
| `/api/v1/video/projects/{project_uuid}/render/` | POST | Queue a manual render; no durable replay support |
| `/api/v1/video/projects/{project_uuid}/drafts/` | GET, POST | List completed drafts / queue manual-review draft |
| `/api/v1/video/projects/{project_uuid}/drafts/{draft_id}/suggestions/` | GET | List draft suggestions |
| `/api/v1/video/projects/{project_uuid}/drafts/{draft_id}/suggestions/{suggestion_id}/apply/` | POST | Apply a suggestion as a clip |
| `/api/v1/video/projects/{project_uuid}/runs/` | POST | Start explicitly confirmed guided run |
| `/api/v1/video/projects/{project_uuid}/runs/{run_uuid}/` | GET | Poll guided run and phase status |
| `/api/v1/video/projects/{project_uuid}/runs/{run_uuid}/download/` | GET | Download run-owned recorded output |
| `/api/v1/video/projects/{project_uuid}/runs/{run_uuid}/tracks/` | GET, POST | Read or queue a confirmed track revision |
| `/api/v1/video/projects/{project_uuid}/runs/{run_uuid}/decision/` | GET, POST | Read/resolve an explicit run decision |
| `/api/v1/video/projects/{project_uuid}/runs/{run_uuid}/cancel/` | POST | Request guided-run cancellation |
| `/api/v1/video/projects/{project_uuid}/runs/{run_uuid}/retry/` | POST | Request an eligible guided-run retry |

Both download routes accept `video/mp4`, `video/*`, or `*/*` and return an MP4
attachment for a valid output. Errors use the normal JSON envelope even when
only MP4 is requested. With unacceptable media types, `?format=json`, or an
effective MP4 quality of zero, an eligible database record returns `406`
without opening or hashing the file; a nonexistent, foreign, or ineligible
record returns `404`. When MP4 is acceptable, a missing or invalid output
returns `404`. The standalone route requires a completed,
project-scoped standalone render and verifies its recorded checksum before
streaming the same opened file. Legacy hashless outputs are not downloadable.
Secure descriptor-relative traversal is required for standalone downloads:
on Windows it is not implemented or verified, so this route fails closed with
`404`. The guided route retains its existing fallback on unsupported platforms;
that fallback is not equivalent to secure parent traversal. In-place writes by
the same user during streaming remain possible on all platforms.

Job responses include `cancellation_available`, which is true only for a
queued standalone job eligible for the standalone cancel action. Failed jobs
include an `error_code` only when their stored error exactly matches one of the
known safe errors; arbitrary historical error/provider text is not exposed.
Job detail additionally returns `output_available` and `output` metadata only
when the completed standalone render passes the existing scoped download
verifier. The metadata contains a generated filename, `video/mp4`, byte size,
and project-scoped download URL. Job-list responses omit that expensive output
verification. On Windows the standalone output route remains fail-closed
because secure descriptor-relative traversal is unsupported there; the
verifier therefore does not advertise output metadata on Windows.

The analysis result paths above are GET-only; their matching
`transcribe/`, `frames/`, and `audio/` paths are POST-only. Unknown operation
names are not supported. Jobs expose bounded status fields, not internal paths,
worker tokens, provider output, or historical error text. Standalone cancel
works only for queued standalone jobs. Guided runs use their own `cancel/` and
`retry/` actions and current run `revision`; action availability is state
dependent. If a standalone job encounters a persistent database failure while
recording terminal state, it may remain `RUNNING`; operator reconciliation is
required. Do not treat an API status response as proof that this failure mode
has been recovered.

#### Video revisions, queues, and approval boundary

For project, settings, pairing, clip, ordering, and suggestion-apply writes,
send the current project `workflow_revision` as `revision`. A changed/stale
revision returns `409 state_conflict`; reload project and clip state before an
explicit new edit. Clip pagination binds its cursor to the same revision.
Guided-run decisions, tracks, cancellation, and retry use the current run
revision from the run status. Food edit tokens and Assistant conversation
versions are separate mechanisms; do not interchange them.

To queue analysis, POST to the project's asset operation path and poll
`GET /api/v1/video/projects/{project_uuid}/jobs/` or
`.../jobs/{job_id}/`. Active duplicate work is rejected. Replacement/retry
after analysis evidence exists is not generally exposed as an automatic
operation. A database job row becomes eligible to the polling worker only
after its transaction commits. A test wrapped in Django `TestCase` does not by
itself establish durable-commit visibility. The worker is a separate process;
an HTTP `202` confirms queue-record acceptance, not job completion.

**Process-supervision limitations:** These are path-specific gaps, not a
blanket finding that all Video jobs lack supervision. Remotion/HyperFrames
are disabled by default under `VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED`;
setting it to `true` in both the Django application and Video worker is an
experimental opt-in, not safety certification. With the flag off, requests
selecting external presets fail explicitly, including queued work checked by
the worker; REST render and draft requests return `400 external_graphics_disabled`.
See [external graphics guidance](../backend/apps/video_editor/EXTERNAL_GRAPHICS.md).
With opt-in enabled, the Node graphics adapter is entered after the render worker persists an
uncertain-shutdown marker, but its `subprocess.run` boundary does not confirm
that a browser child has exited. A graphics job can therefore complete without
proof of browser shutdown; renderer/browser setup failures after the marker is
written can leave a `RUNNING` job with a shutdown-unconfirmed marker. See
[`render.py`](../backend/apps/video_editor/services/render.py) and
[`graphics.py`](../backend/apps/video_editor/services/graphics.py).
Separately, guided-run FFprobe inspection and the standalone frame-extraction
and audio-analysis worker paths do not use the common persisted process
markers: see [`automated_run.py`](../backend/apps/video_editor/services/automated_run.py),
[`media.py`](../backend/apps/video_editor/services/media.py),
[`frames.py`](../backend/apps/video_editor/services/frames.py), and
[`audio_analysis.py`](../backend/apps/video_editor/services/audio_analysis.py).
The guided run's run-owned sample-frame path is distinct and uses the process
runner. The default-off restriction does not fix these process-shutdown gaps.

Example analysis enqueue (the `Idempotency-Key` is optional on this route;
without it, a repeated request is not durably replay-protected):

```http
POST /api/v1/video/projects/3d884376-28bb-4c0b-9b11-e752525a10f7/assets/17/frames/
Content-Type: application/json
Idempotency-Key: frame-scan-17-1
X-CSRFToken: <csrf-token>

{"interval_seconds":10}
```

```json
{
  "data": {
    "id": 8,
    "type": "extract_frames",
    "status": "queued",
    "progress": null,
    "asset_id": 17,
    "run_id": null,
    "cancel_requested": false,
    "created_at": "<timestamp>",
    "started_at": null,
    "completed_at": null
  }
}
```

`POST .../render/` does not support durable idempotency: adding
`Idempotency-Key` returns `409 idempotency_unavailable`; without that header,
the request can enqueue a render but a repeated request can enqueue another.
Treat a lost render response as ambiguous and inspect jobs before any deliberate
new submission. This is a known API gap.

Standalone `/drafts/` requests cannot opt into `auto_approve:true`; that
request is rejected. The guided `/runs/` path requires
`{"recordings":[...],"idempotency_key":"...","target_seconds":60,"confirm":true}`
and explicitly authorizes automatic approval/rendering for that run; there is
no manual draft-approval gate. Create synchronously copies sources into an
attempt-owned preparation before queuing, using reservations and a consent
manifest. These checks do not make source bytes immutable: same-user in-place
changes can race later reads. Copying can block on disk reads, and interrupted
preparations can leave staging that requires manual inspection. Retry an
ambiguous request using the **same key and exact original inputs**; failed or
uncertain reservations require the [documented operator recovery](modules/video-editor-design.md#progress-recovery-revisions-and-boundaries), not automatic takeover.
Do not treat consent, manifests, or checks as proof the workflow is safe.
`recordings` must contain 1–48 inbox basenames, not file paths. The service
validates the run-specific `idempotency_key`; that JSON field is distinct from
the Core helper's `Idempotency-Key` header.

Video upload is unimplemented and blocks Android uploads; investigation has
stopped. No upload endpoint, guard, models or migration `0018` shipped. The
conceptual cross-process database admission prototype was removed because safe
cleanup was unproven. No WSGI-only upload design was shipped.

## Pagination and filters

- Food catalogue/list helpers return at most 50 records, ordered by descending
  database ID. Use `next` as the next `before` value and keep the same filters
  (for example, `q` or `date`) across pages. `cost-history/` instead uses a
  numeric `offset` and page size 50. `date` uses `YYYY-MM-DD`.
- Assistant conversation listing is newest-first, bounded to 50, with an
  opaque UUID `before` cursor and an `archived` selector (default `false`).
  History is ascending sequence order, bounded to 200, using `after` and
  `next`.
- Video pages generally return 50 items. Numeric-ID pages use `after`;
  project listing uses UUID `after`. Transcript/audio/frame pages are
  time-ordered and use the cursor ID. Clip pages require the matching project
  revision and use a signed `after` cursor; restart from the first page after
  any edit.

Example Food list response (trimmed to representative fields):

```json
{
  "data": [
    {
      "id": 42,
      "name": "Rolled oats",
      "item_type": "ingredient",
      "brand": null,
      "nutrition_basis_unit": "g",
      "calories_per_100": "200.00",
      "protein_per_100": null,
      "carbohydrates_per_100": null,
      "fat_per_100": null,
      "nutrition_source": "",
      "created_at": "<timestamp>",
      "updated_at": "<timestamp>"
    }
  ],
  "next": "42"
}
```

## Food edit tokens, costs, and idempotency

Food GET detail routes that support edits return a token only with
`?edit_state=1`. Send it back as `expected_version` with a PATCH (or confirmed
DELETE/recalculation where applicable). The token is a state fingerprint, not
a monotonic revision; stale edits return `409 stale_version`. Fetch a new state
and explicitly reconcile the intended change. Decimals are JSON strings so
their precision is retained.

Example item update:

```http
GET /api/v1/food/items/42/?edit_state=1
```

```json
{"data":{"id":42,"name":"Rolled oats","calories_per_100":"200.00","edit_token":"<token>"}}
```

```http
PATCH /api/v1/food/items/42/
Content-Type: application/json
Idempotency-Key: food-item-42-edit-1
X-CSRFToken: <csrf-token>

{"calories_per_100":"205.00","expected_version":"<token>"}
```

Consumption estimates and actual purchases are separate facts. Create
consumption with `/consumption/` (or one-off `/consumption/quick-add/`);
create actual spending with `/purchases/`. `summary` returns consumed/nutrition
totals and a separate `purchases_by_currency` object. Cost history includes
distinct purchase and consumption events; a purchase is not a logged meal and
consumption cost is an estimate, not a second payment.

### Idempotency and durable writes

`Idempotency-Key` is a header used only by views wired to the Core
DB-idempotency helper; it is not a blanket API feature:

- Food POST/PATCH/DELETE writes require the header, including catalogue,
  price, recipe/ingredient, batch, consumption and purchase writes, confirmed
  consumption deletion, and recalculation. The read-only
  `/api/v1/food/items/{id}/calculate/` POST does not.
- Video project POST/PATCH, settings PATCH, pairing PUT, clip POST/PUT/PATCH/
  DELETE, and suggestion-apply POST require the header. Asset analysis POSTs
  and manual-draft POST accept it optionally; without it, repeated enqueue
  requests are not durably replay-protected. Manual render rejects the header
  and has the unsupported replay gap described above.
- Guided-run creation and track revisions use JSON-body `idempotency_key`
  values, not the Core header helper; guided-run keys are project-scoped and
  conflicting inputs with a reused key are rejected. Run decisions, cancel,
  and retry use run revisions instead. Assistant persistent turns use
  `request_id` and conversation `version`, not this header.

For Core-helper mutations, use a fresh, unique, operation-specific key matching
`[A-Za-z0-9._~-]{1,128}`. A successful 2xx response is durably recorded for
the configured owner, independent of browser session. Retry with the **same
key and identical method, path, query string, content type, conditional
headers, and body** to replay the stored response. Reusing a key for a
different request returns `409 idempotency_conflict`. Authentication, configured-owner permission and CSRF are checked before
replay. Resource-specific checks run before replay only where a view performs
them outside the helper; the generic helper does not re-run a callback on a
replay.

The helper is limited to short JSON operations contained in one durable
transaction on the default database. It cannot include inference, filesystem
effects, external calls, non-default DB writes, or queue dispatch. Only
successful responses are retained; a failed/rolled-back operation does not
claim the key. Records and their stored JSON response bodies have **no
automatic expiry**. A replay returns the recorded response body and may
reproduce request-derived or personal data. Never
put credentials, secrets, or other sensitive request content into an
idempotent operation; retention/removal must be planned because deleting a
record can allow a delayed retry to repeat the mutation.

## Status, validation evidence, and known limits

These notes are source-derived and do not claim that every documented behavior
was individually exercised. Earlier supplied focused results were Video
**106** tests, Core auth/session **57** tests, and a clean synthetic migration
probe **43/43**; they were not rerun here. The isolated pre-flag full-suite rerun
completed with **1,105 tests, 1 failure, and no skips**; this is not a pass.
The failure was a graphics synthetic test expecting `RuntimeError` rather than
the shutdown-unconfirmed outcome. The earlier seven failures did not recur.
After the flag change, **293 focused tests passed** and independent review
reported no bypass of the flag. A later isolated full suite passed **1,166
tests with no reported skips** on a byte-verified snapshot before subsequent
download changes; it is not a post-download full-suite result. The subsequent
download-focused tests passed **18**, and an actual FFmpeg-only synthetic app
render test passed; that render was not run through the worker.
The latest isolated full suite passed **1,182 tests with no reported skips**,
using actual middleware but disabled Assistant migrations and test URLs.
The supplied development result recorded 44/44 migration graph nodes and no
drift; this is a historical graph result and does not include the subsequently
added Core `0002_systemshutdownrequest`, which remains unapplied to the
development database. The isolated test configuration does not itself verify
that database.

For the API milestone documented here, supplied validation results report
**268 focused tests passed, 0 skipped** and the full Django suite **1,243
passed, 0 skipped**. `manage.py check` reported no issues,
`makemigrations --check --dry-run` reported no changes detected, and
`git diff --check` passed. Tests used an isolated in-memory test database with
`apps.assistant.test_reliability_settings` (Assistant migrations disabled and
Core migrations enabled), synthetic credentials, dotenv disabled, and
temporary media/diagnostics directories. These are supplied results, not
commands rerun during this documentation update. No live Windows shutdown,
real GPU, Ollama, Food proposal, media, or browser/server verification was
performed.

The supplied scratch migration cycle `0016 → 0017 → 0016 → 0017` passed,
including FAILED/PREPARING cases. Reversing `0017` destroys preparation and
consent data; the scratch result does not make rollback safe for retained data.

A separate browser fixture verified this sequence: HTML owner login; Food
synthetic read **200**; JSON logout **200**; anonymous Food **401**; JSON login
without CSRF **403**; JSON login with CSRF **200**; owner Food **200**; final
logout **200**. The fixture was then stopped. Neither this fixture nor the
synthetic suite establishes real media/provider behavior or approved graphics
safety. Test summaries and route tests do not by themselves prove live
database migration, durable job visibility, or remote deployment readiness.

Additional boundaries:

- The development database migration result is described above; it does not
  establish migration status elsewhere. Saved conversations/Food proposals
  remain experimental. Refer to [Assistant persistence status in the project
  design](project-design.md#approved-phase-4-assistant-domain-persistence).
- Existing session authentication is not a native client credential protocol.
  The API has no device enrollment/revocation, login rate limit, public
  deployment guarantee, or per-resource identities beyond the configured
  single owner.
- Source, route, method, and serializer references:
  [root URLconf](../backend/config/urls.py),
  [current Django settings](../backend/config/settings.py),
  [Core URLconf](../backend/apps/core/api/urls.py) /
  [Core views](../backend/apps/core/api/views.py) /
  [shutdown control](../backend/apps/core/api/system_control.py) /
  [shutdown migration](../backend/apps/core/migrations/0002_systemshutdownrequest.py),
  [Core owner permission](../backend/apps/core/api/permissions.py),
  [session gate](../backend/apps/core/owner_auth.py),
  [idempotency helper](../backend/apps/core/api/idempotency.py),
  [Food URLconf](../backend/apps/food/api/urls.py) /
  [Food views](../backend/apps/food/api/views.py),
  [Assistant URLconf](../backend/apps/assistant/api/urls.py) /
  [Assistant views](../backend/apps/assistant/api/views.py),
  [Video URLconf](../backend/apps/video_editor/api/urls.py) /
  [Video views](../backend/apps/video_editor/api/views.py) /
  [render download verifier](../backend/apps/video_editor/views.py).
  Related tests include [Core integration tests](../backend/apps/core/test_api_integration.py),
  [Core shutdown API tests](../backend/apps/core/test_system_shutdown_api.py),
  [Core owner-session API tests](../backend/apps/core/test_session_api.py),
  [Core idempotency tests](../backend/apps/core/test_idempotency.py),
  [Food API tests](../backend/apps/food/test_api.py),
  [Assistant conversation tests](../backend/apps/assistant/test_conversations.py),
  and [Video API tests](../backend/apps/video_editor/test_api.py).
