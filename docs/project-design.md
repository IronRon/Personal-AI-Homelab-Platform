# Personal AI Homelab Platform — Living Project Design

> **Document status:** Living design document — early research and design  
> **Version:** 1.2.2
> **Last updated:** 2026-12-30
> **Research snapshot:** 2026-10-11  
> **Intended path:** `docs/project-design.md`  
> **Implementation status:** Food is in early implementation; platform-wide architecture remains provisional

## Status legend

This document intentionally separates commitments from ideas.

| Status | Meaning |
|---|---|
| **Confirmed** | A requirement, constraint, or principle that is currently intended to guide the project. |
| **Proposed** | The current recommended direction, but still open to challenge or replacement. |
| **Under Consideration** | A plausible option that needs research, experimentation, or a later decision. |
| **Future Idea** | Deliberately outside the near-term scope; recorded so it is not lost. |
| **Implemented** | Exists in working code and has been tested. |
| **Deprecated** | Previously considered or implemented but no longer recommended. |

> **Maintenance rule:** A suggestion in a conversation does **not** become a confirmed design decision merely because it appears in this document. Only explicitly accepted decisions should move to **Confirmed** or **Implemented**.

---

# 1. Project overview and vision

## 1.1 Vision

**Confirmed** — Build a local-first, modular, AI-enhanced personal homelab platform that acts as a central place for personal applications, information, automation, long-running jobs, and experiments.

The system should be valuable even if every AI service is turned off. AI should sit **above** normal application functionality and provide natural-language interaction, analysis, planning, recommendations, and controlled tool execution rather than becoming a mandatory dependency for basic operations.

Initial example domains include:

- food, recipes, nutrition, meal preparation, grocery cost analysis;
- personal finance and budgeting;
- AI-assisted video editing and content creation;
- fitness and activity tracking;
- system monitoring and other homelab utilities;
- future modules that have not yet been designed.

The long-term goal is not simply to host several unrelated web apps. It is to create a personal software platform with common conventions for data, jobs, tools, AI access, security, navigation, observability, and cross-module integration.

## 1.2 Guiding principles

1. **Local-first, not local-only.** Personal data and ordinary processing should remain local where practical, while optional cloud services may be used deliberately when they provide a meaningful capability advantage.
2. **AI is an enhancement.** Core features should remain deterministic and usable without an LLM.
3. **Modular boundaries matter more than deployment boundaries.** A module can be well separated in code without becoming a separate microservice or container.
4. **Start simple and earn complexity.** Introduce queues, service separation, vector databases, MCP servers, or agent frameworks only when a demonstrated use case justifies them.
5. **Prefer deterministic tools for deterministic work.** For example, an LLM may plan a video edit, while FFmpeg or another renderer performs the actual transformation.
6. **Use one source of truth for structured data.** CSV and JSON should be good import/export formats, not an accidental database for interconnected application state.
7. **Make expensive resources explicit.** GPU inference, transcription, video encoding, and large-file processing should be scheduled so they do not compete unpredictably for the RTX 4060.
8. **Build useful vertical slices.** Each development phase should end with a feature that can be demonstrated and used.
9. **Preserve replaceability.** AI models, inference runtimes, job backends, storage engines, and specialised workers should be replaceable behind stable interfaces where doing so is inexpensive.
10. **Keep historical rationale.** Rejected ideas and superseded decisions should remain discoverable through ADRs and the revision log.

---

# 2. Goals and non-goals

## 2.1 Goals

| Goal | Status | Notes |
|---|---|---|
| Modular applications with clear boundaries | **Confirmed** | Food, Finance, Media, Fitness, etc. should not become one tightly coupled codebase. |
| Central web dashboard | **Confirmed** | Navigation, status, jobs, AI interaction, module summaries, and settings. |
| Responsive phone access | **Confirmed** | Mobile browser first; native mobile app is not required initially. |
| Local AI inference | **Confirmed** | Start with free local models and evaluate quality on real tasks. |
| Optional cloud AI | **Proposed** | Used selectively through the same provider abstraction when local models are insufficient. |
| Long-running jobs | **Confirmed** | Required for transcription, imports, analysis, video processing, and later automation. |
| Tool-based AI actions | **Confirmed** | AI should invoke narrow application capabilities rather than write directly to databases. |
| Self-hosting | **Confirmed** | Initial host is the Windows desktop; deployment should remain portable. |
| Incremental development | **Confirmed** | Avoid months of infrastructure before usable features exist. |
| Exportability | **Confirmed** | Structured data should be exportable in ordinary formats such as CSV/JSON. |
| Observability | **Proposed** | Job history, logs, tool calls, failures, and system status should be visible. |

## 2.2 Non-goals for the initial system

- **No microservices-by-default.** Separate deployment should be introduced for technical reasons, not as an architectural aesthetic.
- **No public internet exposure by default.** Remote access should initially use a private network solution such as Tailscale rather than router port forwarding.
- **No autonomous financial transactions.** The Finance module initially analyses imported data; it does not transfer money, trade, or initiate payments.
- **No fully autonomous destructive AI.** Deleting data, overwriting media, bulk modifications, or external side effects should require approval or stronger controls.
- **No requirement for a native mobile app.** A responsive web UI is the first target.
- **No requirement for RAG or a vector database.** Add semantic retrieval only when a concrete information-retrieval problem appears.
- **No requirement for multi-agent orchestration.** A single orchestrator with well-designed tools is the default starting point.
- **No requirement to automate an NLE such as DaVinci Resolve.** Deterministic, editor-independent pipelines should work first.
- **No expectation that an 8 GB GPU can run every interesting model simultaneously.** Resource scheduling and smaller models are part of the design.

---

# 3. Confirmed requirements, assumptions, and open questions

## 3.1 Confirmed requirements and constraints

| Area | Current requirement / constraint |
|---|---|
| Host | Windows desktop PC initially. |
| GPU | NVIDIA RTX 4060 with 8 GB VRAM. |
| RAM | 32 GB DDR4. |
| CPU | Intel Core i9. |
| AI cost | Begin with free/local inference; optional paid APIs may be introduced later. |
| Dashboard | Accessible from desktop and phone. |
| Data | Personal data should remain local by default. |
| AI | AI should be replaceable and should operate through controlled tools. |
| Video | Rendering need not be performed by the LLM itself. |
| DaVinci | Only the free edition is currently available; project design must not depend on Studio-only capabilities. |
| Development style | Solo-developer friendly, documented, incremental, and suitable for long-term learning. |

## 3.2 Working assumptions

These assumptions should be revisited when they stop being true.

- **Proposed assumption:** The platform initially has one human user.
- **Proposed assumption:** Availability requirements are modest; the desktop may be turned off and the platform does not initially need 24/7 uptime.
- **Proposed assumption:** Most structured datasets are small to medium by server standards; video files are the main storage-heavy workload.
- **Proposed assumption:** Local file paths are acceptable for media in the first deployment, with database records storing metadata rather than video blobs.
- **Proposed assumption:** The project can tolerate occasional manual recovery while infrastructure is immature, provided data is backed up.
- **Proposed assumption:** Phone access primarily needs dashboards, forms, AI requests, job monitoring, and light administration rather than full video editing.
- **Proposed assumption:** Only a small number of GPU-heavy jobs need to run concurrently; in practice GPU concurrency may be deliberately limited to one heavy job at a time.

## 3.3 Important open questions

- Should the first persistent database be SQLite or PostgreSQL?
- Should the first web UI use Django templates plus light JavaScript/HTMX, or a separate React frontend?
- Should the first production-style job queue use Celery + Redis, a Django 6 Tasks backend, or a simpler custom worker?
- Is MCP useful immediately, or should internal typed tools be built first and later exposed through MCP?
- Which local model provides the best combination of tool reliability, latency, multimodal capability, and memory use on the RTX 4060?
- Should local inference be served by Ollama, llama.cpp, or another runtime after initial experiments?
- Does DaVinci Resolve Free expose enough automation in the current installed version to justify an integration, or should Resolve remain a manual finishing step?
- Is the Windows host sufficient long-term, or should a later always-on Linux server become the control plane while the desktop remains a GPU worker?

---

# 4. Proposed functional requirements

The IDs below are useful for discussion and testing; they are not a complete specification.

## 4.1 Platform-level requirements

| ID | Requirement | Priority | Status |
|---|---|---:|---|
| PLAT-01 | Show enabled modules in one dashboard. | MVP | **Proposed** |
| PLAT-02 | Provide consistent navigation and settings. | MVP | **Proposed** |
| PLAT-03 | Allow modules to expose safe application actions as tools. | MVP | **Proposed** |
| PLAT-04 | Provide an AI chat/request interface that can call approved tools. | MVP | **Proposed** |
| PLAT-05 | Record long-running jobs with status, progress, result, error, timestamps, and cancellation state. | MVP | **Proposed** |
| PLAT-06 | Display running and historical jobs. | MVP | **Proposed** |
| PLAT-07 | Support data import/export using ordinary formats. | MVP | **Confirmed** |
| PLAT-08 | Allow remote access from a phone over a secure private connection. | MVP+ | **Confirmed** |
| PLAT-09 | Support scheduled work and recurring automation. | Later | **Proposed** |
| PLAT-10 | Allow modules to publish or consume stable cross-module services. | Later | **Confirmed principle** |

## 4.2 AI requirements

| ID | Requirement | Priority |
|---|---|---:|
| AI-01 | Select model/provider without changing domain code. | MVP |
| AI-02 | Support structured tool calls with schema validation. | MVP |
| AI-03 | Log model/provider and tool activity for debugging. | MVP |
| AI-04 | Require approval for sensitive write/destructive tools. | MVP |
| AI-05 | Distinguish read-only, write, external-side-effect, and destructive tools. | MVP |
| AI-06 | Support local models first and cloud providers optionally. | MVP+ |
| AI-07 | Route vision tasks only to models/providers that actually support images. | Later |
| AI-08 | Allow background AI workflows to report progress through the job system. | Later |

## 4.3 Data and import requirements

- Imports must be repeatable or traceable through an `ImportBatch`-style record where relevant.
- Original imported files should be retained or hash-addressed until the import has been verified.
- AI-generated values should be distinguishable from user-entered or source-imported values when that distinction matters.
- Nutritional values and financial categorisation should retain provenance where practical.
- Media files should remain files; large binary data should not be placed directly in the relational database without a specific reason.

---

# 5. Non-functional requirements

| Area | Requirement / target |
|---|---|
| **Privacy** | Personal data remains local by default; cloud AI receives only data deliberately selected for a task. |
| **Maintainability** | Domain logic should be callable independently of HTTP views and AI prompts. |
| **Portability** | Avoid Windows-only assumptions in domain code; isolate OS-specific paths/process invocation. |
| **Recoverability** | Database and important configuration must have a documented backup/restore path. |
| **Observability** | Failures should be diagnosable from structured logs, job records, and agent/tool traces. |
| **Security** | No arbitrary shell access for the AI; file and command tools are allow-listed and scoped. |
| **Performance** | Ordinary dashboard operations should not wait for LLM inference or heavy video tasks. |
| **Resource control** | GPU-heavy work should be queued or mutually exclusive when required by VRAM limits. |
| **Usability** | Common actions should remain available through normal forms/buttons instead of requiring chat. |
| **Testability** | Tool handlers and domain services should be testable without a real LLM. |
| **Data ownership** | Each module owns its main tables and writes to them through its own service layer. |
| **Evolvability** | Service/API boundaries should permit later extraction into processes or services without requiring that extraction now. |

---

# 6. Application modules and potential features

## 6.1 Food, nutrition, and meal preparation

### Scope

**First implemented domain, with additional work ongoing.** Food is a server-rendered Django app in the existing modular monolith. Its UI covers catalogue, consumption, one-off Quick Add meals, Recipe management, Meal Prep Batch workflows, and simple Food Purchase/Cost History.

The detailed, living specification is maintained in [docs/modules/food-design.md](modules/food-design.md). This document provides the wider platform architecture and principles; the module document records Food-specific requirements, decisions, open questions, milestones, and acceptance criteria.

### Current implementation and accepted data decisions

- `FoodItem` remains the shared catalogue for generic ingredients and products.
- `Recipe` is a reusable plan. `RecipeIngredient` links planned quantities to existing FoodItems, and recipe nutrition/cost estimates use current FoodItem and selected PriceObservation data.
- Recipe list, create/edit, detail, and planned ingredient add/edit/remove workflows are available through Django templates. Detail estimates are recalculated from current catalogue data and show nutrition/cost completeness independently.
- `MealPrepBatch` represents a cooking event. Its actual inputs are stored as `BatchIngredient` rows with copied names, nutrient contributions, cost, currency, and provenance.
- Batch totals are calculated from those stored ingredient snapshots only. Later FoodItem, PriceObservation, or Recipe changes do not silently alter historical batch values.
- Recipe estimates and batch totals report component completeness independently; mixed currencies are not added together, and batch creation rejects mixed known-cost currencies.
- `ConsumptionEntry` is the unified consumption log for FoodItem and MealPrepBatch sources. Batch consumption scales saved batch snapshots by the amount consumed and stores the resulting historical values; it does not recalculate from current catalogue data.
- Quick Add uses the same consumption log with an explicit source marker, optional `g`/`ml` measurement, and user-entered nullable estimates. It does not create catalogue or purchase records; estimate edits are direct, not catalogue recalculation.
- `FoodPurchase` records actual Food spending separately from `PriceObservation` catalogue prices and estimated consumption costs. Cost History distinguishes purchases, Meal Prep estimates, ordinary consumption, and batch consumption; Today shows purchased and consumed costs separately by currency.
- The optional batch reference uses `SET_NULL`: deleting a batch preserves the consumption entry's source name and nutrition/cost snapshots. Batch-backed entries remain protected from catalogue-based recalculation.
- Recipe and batch models/services use the current Django app, database, and service patterns. No worker, queue, AI runtime, MCP integration, external database, or separate service was added for this feature.

Recipe plans can be loaded into editable actual ingredient rows during batch creation. Accounting, receipt grouping/imports, purchase-to-inventory integration, Quick Add promotion into reusable FoodItems, cumulative batch availability/inventory, batch editing/recalculation, count-based portions and conversions, and arbitrary manual total overrides remain deferred. Food AI integration and final MVP desktop/mobile polish are also outstanding. The current owner-only Food resource API is documented in the [REST API v1 guide](API.md); this does not complete the broader AI integration.

### Candidate entities

The conceptual `Ingredient` and `Product` rows below are currently represented by the single `FoodItem` model with an item type; they are not separate Django models.

| Entity | Purpose |
|---|---|
| `Ingredient` | Generic ingredient concept, e.g. chicken breast, basmati rice. |
| `Product` | Specific purchasable item/brand/package with pack size and nutrition label. |
| `PriceObservation` | Price paid or observed for a product, store, date, normal/reduced price. |
| `Recipe` | Reusable preparation with servings and instructions. |
| `RecipeIngredient` | Quantity/unit linking a recipe to an ingredient or product. |
| `MealPrepBatch` | A particular cooking session with actual quantities, cost, yield, and date. |
| `Portion` | Optional explicit portion record if portions vary. |
| `NutritionSource` | Provenance for nutrition values: label, public dataset, estimate, manual entry. |
| `ShoppingList` | Planned purchases generated manually or from selected recipes. |
| `BatchIngredient` | Actual batch input and historical nutrition/cost contribution snapshots. |

### Useful calculations

- total batch cost;
- cost per serving;
- calories and protein per serving;
- grams of protein per euro;
- euro per 100 g of protein;
- calories per gram of protein;
- cost per day/week;
- normal price versus reduced price comparisons;
- estimated active preparation time per serving;
- optional convenience score, explicitly labelled subjective rather than pretending to be objective.

### Design note: homemade versus ready-meal comparisons

A reduced ready meal should not overwrite its normal price. `PriceObservation` should retain both the actual purchase price and, when known, a reference/normal price. This makes it possible to answer two different questions:

1. “Was this discounted meal good value **today**?”
2. “Is this product normally a better value than meal prep?”

### Data sources

**Proposed:** Use manual entry and package-label data first. Public food datasets or external nutrition APIs can be added as enrichment sources, but should not become a hard dependency.

**Future Idea:** Image-based extraction from labels and receipts. Extracted values should be shown for confirmation before becoming trusted structured data.

### AI tools — examples

- `food.search_recipes(filters)` — read-only;
- `food.get_recipe(recipe_id)` — read-only;
- `food.calculate_batch(batch_draft)` — read-only calculation;
- `food.create_meal_prep_batch(payload)` — write, confirmation for large inferred changes;
- `food.compare_meals(meal_ids, metrics)` — read-only;
- `food.generate_shopping_list(recipe_ids, servings)` — creates a draft;
- `food.suggest_meals(constraints)` — AI-assisted recommendation using deterministic stored data.

The AI should call application services; it should not issue SQL.

---

## 6.2 Personal finance and budgeting

### MVP scope

- import bank/exported transaction CSVs;
- map source columns into a canonical transaction format;
- categorise transactions manually and by deterministic rules;
- track monthly income, expenses, savings, and budgets;
- display category and time-period trends;
- identify likely recurring costs;
- export processed data;
- generate natural-language summaries through AI.

### Candidate entities

| Entity | Purpose |
|---|---|
| `Account` | Logical account/source, not necessarily a live banking connection. |
| `Transaction` | Canonical transaction record. |
| `Category` | Hierarchical or flat spending category. |
| `CategorisationRule` | Deterministic merchant/text rule. |
| `Budget` | Target amount by category and period. |
| `ImportBatch` | Traceability for a CSV import. |
| `RecurringSeries` | Optional detected/confirmed recurring expense pattern. |

### Important safety boundary

**Confirmed for early phases:** Finance is read/import/analyse only. No AI tool should initiate bank transfers, trades, card actions, or other external financial transactions.

### AI role

Use AI for ambiguous categorisation suggestions, summaries, anomaly explanation, and natural-language queries. Prefer deterministic rules for merchants that have already been confirmed.

---

## 6.3 AI-assisted video editing and content creation

### Principle

**Proposed:** The AI is the planner/orchestrator; deterministic tools perform media operations.

The system should represent an edit as structured data rather than asking an LLM to directly manipulate every frame. A future `EditPlan` could contain cuts, source ranges, overlays, crop/reframe instructions, captions, audio operations, and generated graphic assets.

### Candidate entities

| Entity | Purpose |
|---|---|
| `VideoProject` | Project-level metadata and desired output. |
| `MediaAsset` | Video/audio/image/subtitle source with path, duration, codec metadata, hash. |
| `TranscriptSegment` | Timestamped speech. |
| `DetectedSegment` | Silence, scene, reaction, highlight candidate, etc. |
| `EditPlan` | Versioned structured edit instructions. |
| `RenderArtifact` | Produced proxy, preview, subtitle file, final render, thumbnail, etc. |
| `VideoJob` | Link to the common job system and processing stage. |

### Recommended capability sequence

1. inspect media metadata with FFprobe;
2. concatenate compatible clips;
3. show progress and produce an output artifact;
4. introduce safe transcoding when streams are incompatible;
5. extract/transcribe audio;
6. detect silence and scene boundaries;
7. construct a reviewable edit plan;
8. apply simple cuts and webcam placement;
9. add subtitles/captions;
10. add reusable overlays/effects;
11. experiment with highlight detection and more subjective AI editing.

### Technology roles

| Technology | Potential role | Current view |
|---|---|---|
| **FFmpeg / FFprobe** | Media inspection, concat, trim, transcode, crop, scale, overlay, audio filters, final encoding | **Implemented core for the current Video workflow** — deterministic and editor-independent; broader capabilities remain future work. |
| **faster-whisper / Whisper** | Local speech transcription and timestamps | **Implemented optional local transcription** — target-PC model/precision benchmarking remains pending. |
| **Remotion** | Programmatic React-based compositions, captions, intros, animated graphics, overlays | **Narrow optional adapter implemented:** fixed `remotion.pulse` intro. General overlays/captions remain proposed; not the primary long-form cutter. |
| **HyperFrames** | Deterministic HTML-to-video rendering designed with agent workflows in mind | **Narrow optional adapter implemented:** fixed `hyperframes.arcade` outro. Separate video-essay scenes remain proposed; actual target-PC rendering remains unverified. |
| **DaVinci Resolve Free** | Manual review/final finishing; possible timeline interchange or automation experiment | **Under Consideration** — do not make MVP depend on external scripting until the installed free edition is verified experimentally. |
| **OpenCV / scene tools** | Frame analysis, tracking, computer-vision utilities | **Later** — introduce only for concrete detection/reframing needs. |

### DaVinci Resolve stance

The project should not assume Studio-only features or undocumented automation behaviour. A safe first design is:

- generate an ordinary finished file and/or interchange artefacts where practical;
- use Resolve Free manually for final corrections;
- run a dedicated proof-of-concept against the installed Resolve version before creating any hard dependency on its scripting APIs.

**Implementation status (2026-11-16; graphics update 2026-12-16):** The first local deterministic workflow now exists in `backend/apps/video_editor/`. It supports project creation, local inbox imports with copy/hash verification, FFprobe metadata, manual facecam offset, timestamp-based gameplay clip selection, a database-backed render queue, and FFmpeg export. The initial output is 1920×1080 at 30 FPS with H.264/AAC; an imported facecam is overlaid in the lower-right corner. It intentionally does not require an LLM.

The documented operating model remains one manually started worker process, launched with `python manage.py run_video_worker`; it polls queued jobs and scans for interrupted guided-run attempts. The worker uses attempt tokens, heartbeats and expiring leases. For an eligible guided run, recovery waits for the lease to expire and the per-job operating-system lock to become available, then revalidates source content and prior completed checkpoints where applicable. It pauses for an explicit retry rather than automatically restarting; invalid or missing evidence blocks safe retry. This recovery is specific to guided runs, not legacy standalone jobs. A forcible process kill can still leave orphan staging files or native media processes that need operator inspection. A standalone job may remain `RUNNING` after a persistent database failure prevents recording its terminal state; operator reconciliation is required. Workers sharing a database must use the same managed storage and reliable OS file locks. Local transcription, interval-based source-frame extraction, deterministic audio cues, and bounded Ollama drafting are also supported; see the [Video Editor design](modules/video-editor-design.md). Preview/timeline editing and edited-output subtitles remain deferred. Manual clip reordering, code-owned FFmpeg cards/color/dips, and video-and-audio crossfades are implemented. Optional separate Node adapters add the fixed Remotion pulse intro and HyperFrames arcade outro; FFmpeg normalizes these graphics and assembles the final video. The project page exposes a CSRF-protected, project-scoped POST control to revoke an approved render-style proposal; revocation preserves clips/draft and affects future exports only, leaving queued snapshots unchanged. An approved targeted transition requires adjacent included clips; if reordered apart, restore adjacency or revoke approval before a future export. **Auto-approval is not safe to rely on:** preparation and consent-manifest checks do not prevent source bytes changing during inference, and there is no manual draft-approval gate. The adapters are not required for normal FFmpeg renders and their actual output/Windows behavior remains unverified. Broader Remotion overlays and HyperFrames essay scenes remain proposed. See [optional graphics setup](../graphics/README.md) and the [REST API v1 queue and approval notes](API.md#video-revisions-queues-and-approval-boundary).

**Video process-supervision status (2027-01-01):** Remotion/HyperFrames are now disabled by default under `VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED`; opt-in is experimental and not safety-certified. When enabled, the graphics adapter can complete without proof that its browser child has shut down; setup failures after its uncertain-shutdown marker is written can leave a running job marked shutdown-unconfirmed. Guided-run FFprobe inspection and standalone frame/audio worker paths bypass the common persisted process markers. These findings are limited to those paths, not every Video job; the default-off restriction does not fix them. The supplied flag-focused result was 293 tests passed, with independent review reporting no bypass. See [external graphics guidance](../backend/apps/video_editor/EXTERNAL_GRAPHICS.md) and the [source-scoped API notes](API.md#video-revisions-queues-and-approval-boundary).

**Current Video preparation and validation:** Guided Create uses reservations, a consent manifest and synchronous source copying before queueing. Blocked disk reads and orphan staging can require operator intervention; ambiguous retries must retain the exact key and inputs. These controls do not make footage immutable. The new project-scoped standalone render download verifies a recorded checksum and streams the same descriptor, but same-user in-place writes remain possible; its Windows route fails closed. Video upload is unimplemented and blocks Android uploads; investigation has stopped. No upload endpoint, guard, models or migration `0018` shipped, and no WSGI-only upload design was shipped. The conceptual cross-process database admission prototype was removed because safe cleanup was unproven. See the [API download contract](API.md#video-editor) and [preparation recovery](modules/video-editor-design.md#progress-recovery-revisions-and-boundaries).

Supplied verification: an isolated 1,166-test full suite passed with no reported skips on a byte-verified snapshot before subsequent download changes. Subsequent download-focused tests passed 18, and an FFmpeg-only synthetic app render test passed without the worker. The latest isolated full suite passed 1,182 tests with no reported skips, using actual middleware but disabled Assistant migrations and test URLs. The supplied development migration result recorded 44/44 graph nodes and no drift.

**Acceptance target:** Given 2–5 local gaming clips and an explicit order, the platform creates a job, verifies input files, concatenates or safely transcodes them, reports progress in the dashboard, and records the final output path and result.

No LLM is required for this milestone.

---

## 6.4 Fitness and personal tracking

**Future Idea / later module.**

Candidate entities:

- `WorkoutSession`;
- `Exercise`;
- `ExerciseSet`;
- `BodyMetric` (weight, measurements);
- `ActivitySummary` (steps/activity imported manually or from a future integration);
- `TrainingPlan`.

A higher-level progress view may consume read-only summaries from both Food and Fitness without writing directly into either module’s tables.

### Cross-module rule

Prefer:

`FitnessProgressService -> FoodSummaryService + WorkoutSummaryService`

rather than:

`FitnessProgress -> imports Food ORM models and writes arbitrary queries everywhere`.

The first approach keeps the data model evolvable and makes later service extraction possible.

---

## 6.5 Future modules

Record without prioritising:

- system/performance monitoring;
- personal analytics and reporting;
- file/media library management;
- home automation integrations;
- household inventory;
- personal knowledge/document search;
- notifications and reminders;
- homelab service health dashboard;
- backups/status management;
- additional creator tooling.

These should not block the Food → Finance → Jobs → Video path.

---

# 7. Architectural alternatives and trade-offs

## 7.1 Alternative A — Modular monolith

**Shape:** One Django application/deployment, multiple domain apps, one relational database, in-process service calls, optional worker process.

### Advantages

- lowest operational complexity;
- one authentication/session model;
- easy database transactions;
- easiest debugging for a solo developer;
- fast development of cross-module UI;
- module boundaries can still be enforced in code.

### Disadvantages

- GPU/video workloads do not belong inside web request processes;
- careless imports can create tight coupling;
- a failure or dependency conflict can affect the whole application;
- specialised Node/video components become awkward if forced into the same process.

### Suitability

Very strong for the central control plane, Food, Finance, Fitness, settings, AI request records, and job metadata.

---

## 7.2 Alternative B — Service-oriented / microservices

**Shape:** Food, Finance, Video, AI, and other domains each run as separate services with APIs and often separate databases/queues.

### Advantages

- strong runtime isolation;
- independent dependency stacks and scaling;
- natural fit for specialised workers;
- good learning opportunity for distributed systems.

### Disadvantages

- authentication, networking, schemas, retries, observability, deployments, and testing become significantly more complex;
- local debugging is slower;
- cross-service consistency becomes a real problem;
- many services would initially exist for organisational reasons rather than load or reliability reasons.

### Suitability

**Not recommended as the starting architecture.** It may be appropriate later for a permanently running video/AI worker, a remote GPU box, or a module with incompatible dependencies.

---

## 7.3 Alternative C — Hybrid control plane + specialised workers

**Shape:** A modular monolith owns the UI, structured data, authentication, modules, AI orchestration, and job records. Heavy or dependency-specific work runs in separate worker processes/containers and communicates through stable job/tool interfaces.

### Advantages

- keeps ordinary product development simple;
- isolates GPU/video workloads;
- supports Python and Node-based media tooling without contaminating the web process;
- allows later relocation of a worker to another machine;
- avoids requiring a network API for every module.

### Disadvantages

- requires a job/progress protocol;
- worker lifecycle and failure handling need design;
- some local-process versus network boundaries must be decided gradually.

### Recommendation

**Proposed:** Start with Alternative C, implemented as a modular monolith plus only the specialised processes actually required.

---

# 8. Recommended provisional architecture

## 8.1 High-level structure

```mermaid
flowchart TB
    U[Desktop / Phone Browser]
    WEB[Django Personal Hub\nDashboard + Modules + Auth]
    DB[(Relational Database)]
    FILES[(Local File / Media Storage)]
    AI[AI Orchestrator]
    PROV[AI Provider Adapter]
    LOCAL[Local Inference\nOllama / llama.cpp]
    CLOUD[Optional Cloud AI]
    JOBS[Job Service / Queue]
    PYWORK[Python Worker\nimports / analysis / transcription]
    VIDWORK[Video Worker\nFFmpeg / optional Node renderer]

    U --> WEB
    WEB --> DB
    WEB --> FILES
    WEB --> AI
    WEB --> JOBS

    AI --> PROV
    PROV --> LOCAL
    PROV -. optional .-> CLOUD
    AI -->|validated tools| WEB

    JOBS --> PYWORK
    JOBS --> VIDWORK
    PYWORK --> DB
    PYWORK --> FILES
    VIDWORK --> FILES
    VIDWORK --> DB
```

### Interpretation

- **Django is the control plane**, not necessarily the executor of heavy work.
- Domain services live behind the web views and are reusable by AI tools, imports, scheduled jobs, and tests.
- Workers receive identifiers and structured job payloads, not arbitrary natural-language commands.
- Files remain in controlled workspace directories; the database stores paths, metadata, hashes, and state.
- Local/cloud model choice lives behind one provider interface.

## 8.2 Suggested code-level module boundaries

```text
personal-hub/
├─ apps/
│  ├─ core/          # navigation, settings, shared primitives
│  ├─ jobs/          # Job model, progress, cancellation, history
│  ├─ ai/            # provider adapters, orchestrator, tool registry
│  ├─ food/
│  ├─ finance/
│  ├─ media/
│  └─ fitness/       # later
├─ services/         # optional cross-cutting application services
├─ workers/          # worker entry points / task handlers
├─ adapters/         # external APIs, local inference, filesystem, MCP
├─ templates/
├─ static/
├─ docs/
│  ├─ project-design.md
│  └─ adr/
└─ tests/
```

This is illustrative, not prescribed. Standard Django app layout may place services inside each app (`food/services.py`, `food/tools.py`, etc.) instead of a global services directory.

## 8.3 Layering rule

**Proposed:**

```text
HTTP view / UI / AI tool / background task
                 ↓
          application service
                 ↓
       domain logic + repositories/ORM
                 ↓
              database
```

An AI tool and a normal web form should ideally call the **same** application service. That prevents two versions of the business logic from appearing.

## 8.4 Module relationship

```mermaid
flowchart LR
    CORE[Core Platform]
    FOOD[Food]
    FIN[Finance]
    FIT[Fitness]
    MEDIA[Media]
    REPORT[Future Personal Analytics]

    CORE --> FOOD
    CORE --> FIN
    CORE --> FIT
    CORE --> MEDIA

    REPORT -->|read summaries| FOOD
    REPORT -->|read summaries| FIN
    REPORT -->|read summaries| FIT

    FIT -. optional nutrition summary .-> FOOD
```

Arrows represent explicit service/API dependencies, not permission to read another module’s tables arbitrarily.

---

# 9. Technology options and comparison tables

## 9.1 Backend framework

| Option | Strengths | Weaknesses | Recommendation |
|---|---|---|---|
| **Django** | ORM, migrations, auth, admin, forms, templates, strong monolith structure; Django 6.0 includes a Tasks API contract | Heavier than a small API framework; async/high-throughput APIs are not its main reason to choose it | **Proposed control plane**. Strong fit for many data-heavy personal modules. |
| **FastAPI** | Excellent typed API ergonomics, OpenAPI, lightweight services, async-first patterns | Less built-in product/admin/auth structure; separate frontend often required | **Under Consideration for extracted workers/services**, not necessary for every module. |
| **Node.js / Express** | Broad JS ecosystem; useful if most code becomes JavaScript/TypeScript | Rebuilds many features Django already provides; splits primary project language | **Not preferred for core**, but Node is acceptable for Remotion/HyperFrames workers. |
| **Other Python frameworks** | Could be lighter or more specialised | Additional learning and less direct benefit for current needs | Research only if a concrete limitation appears. |

### Provisional recommendation

Use Django for the central application. Do not turn FastAPI into an internal network hop merely to claim a service architecture. If the video or AI subsystem later needs an independently deployable HTTP service, FastAPI is a strong candidate there.

## 9.2 Frontend

| Option | Strengths | Weaknesses | Recommended use |
|---|---|---|---|
| **Django templates + small JS/HTMX** | One deployment, rapid forms/tables/dashboard work, minimal API duplication | Less suitable for extremely rich client-side editing | **Proposed MVP**. |
| **React + Vite** | Rich interactive components, familiar ecosystem, reusable complex UI | Separate build/app/API boundary; more state/auth plumbing | Add if dashboard interactions genuinely demand it. |
| **Next.js** | Full React framework with routing/server features | Duplicates responsibilities of Django if used as another full backend | Not justified initially. |
| **Vue/Svelte/etc.** | Good UI frameworks | Additional stack without a current requirement | Research only if desired for learning. |

**Constructive challenge:** A separate React frontend is not automatically “more scalable”. For a one-user dashboard dominated by forms, tables, charts, job status, and mobile views, server-rendered Django plus targeted interactivity is likely to produce useful features faster.

## 9.3 Structured storage

| Option | Strengths | Weaknesses | Recommendation |
|---|---|---|---|
| **SQLite** | Zero service to run, one file, excellent for early local development | Concurrent write limits and operational constraints become more relevant with many workers | **Proposed initial DB**, provided ORM usage remains portable. |
| **PostgreSQL** | Strong concurrency, indexing, data integrity, JSON support, mature operations | Extra service/container and backup configuration | **Likely long-term DB**; migrate before workload/concurrency makes SQLite awkward. |
| **CSV/JSON** | Human-readable, portable, good interchange | Weak constraints, joins, transactions, concurrency, migrations | **Import/export only**, not the platform source of truth. |
| **Vector DB** | Semantic similarity search | Adds another storage system and embedding lifecycle | **Do not add until a real semantic retrieval requirement exists.** |

### Suggested promotion triggers from SQLite to PostgreSQL

Move when one or more are true:

- multiple workers produce frequent concurrent writes;
- the app becomes an always-on service;
- job/event volume makes locking noticeable;
- deployment moves to a dedicated Linux host;
- PostgreSQL-specific capabilities solve a real problem.

## 9.4 Background processing

| Option | Strengths | Weaknesses | Recommended stage |
|---|---|---|---|
| **Synchronous/in-process** | Zero infrastructure | Blocks requests; unsafe for long work | Tiny operations only. |
| **Simple DB-backed worker process** | Easy to understand; excellent learning step; full control | Must implement leasing/retry/cancellation carefully | **Good first job-system experiment**. |
| **Django 6 Tasks API + backend** | Standard Django-facing task contract | Django provides task plumbing but not a production worker by itself; backend choice still required | **Worth evaluating** before Phase 4. |
| **Celery + Redis** | Mature retries, routing, scheduling, monitoring ecosystem | More services/configuration and operational concepts | **Strong Phase 4 candidate** when jobs become important. |
| **RQ/Dramatiq/other lightweight queues** | Simpler than Celery in some deployments | Smaller feature/ecosystem trade-offs | **Under Consideration**. |

## 9.5 Deployment

**Proposed staged approach:**

1. Start with a Python virtual environment and local processes on Windows.
2. Run local AI runtime natively where easiest.
3. Add Docker Compose for infrastructure when it removes more friction than it adds (for example PostgreSQL/Redis).
4. Do not force GPU inference/video into containers until the Windows/WSL2/NVIDIA path has been tested and provides a benefit.
5. Later, move the control plane to an always-on Linux server/NAS if desired while keeping the RTX desktop as a GPU worker.

Docker Compose remains attractive because it describes multi-container services, networks, and volumes in one configuration, but containerisation is a deployment tool rather than the project architecture itself.

---

# 10. AI model, agent, and tool integration

## 10.1 AI provider abstraction

**Proposed:** Domain code should depend on a small internal interface rather than the Ollama/OpenAI/other SDK directly.

Conceptual capabilities:

```text
AIProvider
├─ generate_text(request)
├─ generate_structured(request, schema)
├─ run_tool_loop(request, tools)
├─ supports_vision
├─ supports_tools
└─ model_metadata
```

Provider implementations might include:

- `OllamaProvider`;
- `LlamaCppProvider`;
- future cloud provider adapters;
- a test/fake provider for automated tests.

Do not force every provider to expose identical advanced features. Store a capability matrix and fail clearly when a selected model cannot perform vision or reliable tool use.

## 10.2 Local inference runtime options

### Ollama

**Proposed first runtime.** It provides a low-friction local model server and tool-capable models. This is valuable for experimentation before optimising lower-level inference.

### llama.cpp

**Under Consideration.** Useful when finer control over GGUF quantisation, GPU/CPU offload, server options, or runtime behaviour becomes important. Current `llama-server` supports OpenAI-style endpoints, schema-constrained JSON, multimodal operation, and function/tool calling.

### Other runtimes

LM Studio or other local servers may be evaluated, especially if their GUI, model management, or MCP support improves the workflow. Avoid designing domain code around a runtime-specific API.

## 10.3 Candidate local models for the current hardware

The table is a **research shortlist, not a benchmark**. Package sizes are useful hints, not the same thing as total runtime VRAM. Context KV cache, images, runtime overhead, and offload strategy also consume memory.

| Model candidate | Current published local package characteristics | Likely role on RTX 4060 8 GB | Status |
|---|---|---|---|
| **Qwen 3.5 9B** | Ollama lists multimodal/tool/thinking support; roughly 6.6–7.6 GB variants; very large advertised context ceiling | Strong candidate for primary agent experiment, but 8 GB VRAM leaves little headroom and practical context must be tested | **Proposed experiment** |
| **Qwen3 8B Q4_K_M** | Ollama package about 5.2 GB; tool/thinking support | More VRAM headroom; good baseline for tool reliability/latency comparison | **Proposed baseline** |
| **Gemma 3 4B** | Ollama package about 3.4 GB; image + text; 128K advertised context | Lightweight local vision/extraction candidate | **Proposed vision experiment** |
| **gpt-oss 20B** | Ollama package about 14 GB, tool/reasoning focused; designed to run with system memory beyond an 8 GB GPU | Heavier reasoning experiment using CPU/RAM offload; unlikely to be the everyday low-latency agent on this GPU | **Under Consideration** |

### Important model-testing rule

Do not select a model from public benchmark scores alone. Build a small **project-specific evaluation set**:

- correct tool selection;
- correct JSON/tool arguments;
- refusal to invent IDs;
- ability to ask for missing required information;
- recipe/budget query quality;
- multi-step tool loop reliability;
- image label extraction accuracy;
- latency and peak resource usage on this exact PC.

The winning model may be different for ordinary tool calls and vision work.

## 10.4 Single agent versus multiple agents

**Proposed:** Start with one central orchestrator and module-specific tools.

Why:

- the system has one user and a manageable number of domains;
- multi-agent systems introduce routing, duplicated context, more failure modes, and harder debugging;
- many “specialist agents” are better represented as deterministic workflows or prompts behind a single orchestrator.

Introduce specialised agents only when an experiment proves a benefit, for example a long-running media planner with a distinct context and tool set.

## 10.5 Internal tools versus MCP

### Recommended sequence

1. Define typed internal application tools in Python.
2. Validate their arguments with normal schemas/models.
3. Make them callable by the local orchestrator.
4. Expose selected tools through an MCP adapter if interoperability with external clients becomes useful.

This avoids making the project’s own architecture dependent on MCP while preserving an easy path to MCP.

### Why MCP remains attractive

Current MCP tool definitions are schema-described and discoverable. The specification explicitly expects input validation, access control, timeouts, logging, and user confirmation for sensitive operations. This aligns well with the project’s desired safety model.

### Tool metadata

Each internal/MCP tool should carry metadata such as:

```text
name
module
input_schema
output_schema
risk_level: read | write | external | destructive
requires_confirmation: bool
allowed_paths / scopes
expected_runtime
idempotent: bool
```

### Direct database access by AI

**Not recommended.** Prefer narrow tools such as `finance.list_transactions(...)` over `execute_sql(query)`.

Reasons:

- easier permission enforcement;
- stable semantics after schema changes;
- validation and domain invariants stay in one place;
- audit logs are understandable;
- easier to mock/test;
- greatly reduces accidental bulk modification.

## 10.6 Approval policy

Suggested defaults:

| Operation | Default policy |
|---|---|
| Read a recipe or summary | Auto-allow |
| Calculate a hypothetical budget | Auto-allow |
| Create a draft shopping list | Auto-allow, clearly marked draft |
| Add one confirmed transaction category | Allow after preview or trusted setting |
| Bulk recategorise transactions | Confirm |
| Delete database records | Confirm |
| Overwrite/delete source media | Confirm and preferably prohibit by default |
| Execute a shell command derived from model text | Prohibit; use predefined command handlers instead |
| Send personal data to a cloud model | Confirm or require an explicit configured policy |

## 10.7 Agent observability and testing

Record enough to reproduce problems:

- agent run ID;
- model/provider;
- prompt/template version;
- tools exposed;
- tool calls and validated arguments;
- tool results or safe summaries;
- errors/retries;
- elapsed time;
- token/resource metrics when available;
- user approval events.

Logs containing finance data, raw prompts, or secrets should be redactable and have a retention policy.

---

# 11. Data architecture and storage options

## 11.1 Source-of-truth strategy

**Proposed:** Relational database for structured application state; filesystem for large files; CSV/JSON for interchange.

```mermaid
flowchart LR
    CSV[CSV / JSON Imports] --> APP[Module Services]
    APP --> DB[(SQLite -> PostgreSQL)]
    APP --> FS[(Media / Attachments / Exports)]
    DB --> EXP[CSV / JSON Exports]
```

## 11.2 Data ownership

Each module should own its main entities. Cross-module data use should happen through:

1. application service calls in the same process;
2. stable read models/DTOs;
3. an API if/when the module moves to another process;
4. events for workflows that genuinely benefit from asynchronous decoupling.

Avoid cross-module foreign keys unless the semantic relationship is fundamental and unlikely to create coupling problems. An opaque reference or shared core entity may sometimes be better.

## 11.3 Files and media

Store metadata in the database:

- stable media ID;
- path relative to a configured media root where possible;
- file size;
- hash/checksum when useful;
- duration/codec/resolution;
- created/imported timestamp;
- project association;
- generated-versus-source flag.

Never allow an AI-generated path to escape the configured workspace root. Resolve and normalise the path server-side.

## 11.4 Vector storage

**Deferred.** Potential future use cases include semantic search across notes, recipes, transcripts, or documentation. If such a feature is built, first test whether ordinary relational/full-text search is sufficient. Do not operate a dedicated vector database merely because the platform contains an LLM.

## 11.5 Backup unit

A useful backup should include:

- relational database dump/copy using the correct method for the selected DB;
- configuration excluding secrets or with secrets separately protected;
- user-created files that cannot be regenerated;
- media-project metadata and edit plans;
- optional generated artefacts depending on storage cost;
- version information needed to restore.

Large original video footage may require a different backup policy from small personal/finance data.

---

# 12. Component communication and API design

## 12.1 Communication hierarchy

Prefer the simplest mechanism that satisfies the boundary:

| Situation | Preferred first mechanism |
|---|---|
| Django view → Food domain | Direct Python application-service call |
| AI tool → Food domain | Validated Python tool handler calling the same service |
| Browser → Django | HTTP forms/JSON endpoints |
| Browser ← job progress | Server-Sent Events (SSE) or short polling initially |
| Django → long-running worker | Job queue / structured job record |
| Worker → progress | Job progress updates/events |
| Separate future service | REST/HTTP unless streaming or event semantics justify something else |
| External AI client → project tools | MCP adapter when useful |
| Scheduled task | Job scheduler enqueues the same task type used interactively |

## 12.2 REST APIs

Do not create REST endpoints for every internal function. Add endpoints when a browser, external integration, or separately deployed component needs them.

**Implemented:** A Django REST Framework foundation is mounted at `/api/v1/`.
The current source also mounts owner-only Core, Food, Video, and experimental
saved-Assistant routes. Their exact paths, methods, response shapes, filters,
pagination, authentication/CSRF lifecycle, idempotency and known gaps are
inventoried in the [source-verified REST API v1 guide](API.md); that guide is
not a generated OpenAPI schema. `GET /api/v1/health/` is anonymous and returns
only static liveness plus API version. Owner-only `GET /api/v1/readiness/`
checks the database only; neither endpoint establishes worker, Ollama, or host
readiness.

API and JSON access uses sanitized 401/403 errors for anonymous/non-owner
requests, session authentication, owner access, and CSRF on session-authenticated
mutations. DRF and API middleware normalize handled errors, including unknown
versioned paths and unexpected server errors, to a safe error envelope. This
foundation does not provide native-device credentials, login throttling, or
remote-deployment hardening. The saved Assistant API remains experimental;
the supplied development migration results report Assistant `0001`–`0003`, Core
`0001` and subsequently Video `0017` applied, 44/44 graph nodes recorded, no
drift, and no database reset. Video `0017` preceded subsequent changes; no new
migration exists yet. The scratch `0016 → 0017 → 0016 → 0017` cycle passed,
including FAILED/PREPARING cases, but reversing `0017` destroys preparation and
consent data. Other database migration status is not established. Video guided
auto-approval still has a source-byte race and no manual draft gate; manual
REST render enqueue has no durable idempotency.
Polling and pagination are present in domain routes, but a formal OpenAPI
schema and native-device authentication remain unimplemented.

### Local system and Ollama monitoring (Phase 3)

The existing configured-owner session gate and DRF permission protect read-only
`GET /api/v1/system/monitoring/` and `GET /api/v1/system/ollama/`. Denials remain
401/403 and responses are no-store. There are no writes, schema changes, new
dependencies, native clients or remote-deployment guarantees.

System output contains `sampled_at` (UTC completion), `cache` and metrics as
`{"state":"available"|"unavailable","value":number|null,"unit":string}`.
Windows uses `GetTickCount64`, `GlobalMemoryStatusEx` and a 100 ms
`GetSystemTimes` delta; Linux reads fixed `/proc/uptime`, `/proc/meminfo` and
`/proc/stat` (idle includes iowait). Memory is physical total and available,
in bytes. CPU is aggregate percentage and logical count. Root-filesystem disk
total/free in bytes uses the server's current drive root on Windows and `/` on
POSIX; it is not an inventory of disks. CPU count and disk are supported on
macOS, while uptime, memory and CPU utilization are unavailable there. GPU
utilization, memory and temperature are unavailable everywhere. Errors and
unsupported measurements are null, while measured zero remains available.
There are no hardware subprocesses or exposed paths.

Ollama uses Assistant's bounded, validated installed-model discovery, with a
configured timeout clamped to 1–3 seconds. States are `installed`, `empty`,
`unavailable` (connection), `timeout`, and `provider_error` (HTTP or invalid
response/configuration); `models` is null on failures, and `loaded` is always
`unknown`. It runs no inference and indicates neither model readiness nor worker
liveness. The existing transport permits configured non-loopback endpoints,
proxies and redirects; its socket timeout is not a total wall-clock deadline.
Only trusted local configuration provides the intended local operation.

Each independent, process-local cache serializes refreshes and retains successes
and failures for 10 seconds after sample completion. `cache.age_seconds` uses
monotonic elapsed time and `cache.ttl_seconds` describes the refresh threshold.
Concurrent callers wait for a refresh; no stale sample is served while it runs.
Processes can disagree, and individual measurements precede `sampled_at`.
Synthetic tests use fake OS counters and provider responses; target Windows,
actual hardware and a real Ollama installation have not been verified.

Candidate platform endpoints later:

```text
POST   /api/jobs
GET    /api/jobs/{id}
POST   /api/jobs/{id}/cancel
GET    /api/jobs/{id}/events
POST   /api/ai/runs
GET    /api/modules
```

Module endpoints can evolve as needed.

## 12.3 SSE versus WebSockets

**Proposed first choice: SSE** for job progress because updates are primarily server → browser. It is simpler than a persistent bidirectional protocol and works well for percentages, stages, log snippets, and completion notifications.

Use WebSockets later if the UI needs genuinely bidirectional low-latency interaction.

## 12.4 Events

Do not build an event bus initially. If cross-module asynchronous workflows appear, introduce an explicit event abstraction with named, versionable payloads. A transactional outbox can be considered if reliable cross-process events become important.

---

# 13. Background job and automation system

## 13.1 Core job model

A common `Job` abstraction should outlive whichever queue implementation is selected.

Suggested fields/concepts:

```text
id
job_type
module
status: queued | running | succeeded | failed | cancelled
stage
progress_current / progress_total or percent
created_at / started_at / finished_at
input_reference
result_reference
error_code / safe_error_message
cancel_requested
attempt
worker_id
resource_class: cpu | gpu | io | video
parent_job_id (optional)
```

Do not store huge payloads/results directly in the queue message. Store stable IDs pointing to database records/files.

## 13.2 Resource-aware execution

With 8 GB VRAM, the first design should assume **one heavyweight GPU workload at a time** unless testing proves otherwise.

Examples:

- unload or idle the primary LLM before a large transcription job if VRAM is insufficient;
- do not load a vision model, transcription model, and large text model concurrently by default;
- reserve video encoding/transcription as explicit GPU resource classes;
- permit CPU/IO jobs to proceed concurrently where safe.

This can initially be implemented as a single GPU worker queue/concurrency limit rather than a sophisticated scheduler.

## 13.3 Reliability behaviour

Long jobs should be:

- idempotent where possible;
- resumable by stage where practical;
- cancellable at safe checkpoints;
- explicit about whether retry is safe;
- able to distinguish user cancellation from failure;
- unable to overwrite source assets by default;
- able to leave intermediate files in a recoverable/cleanable workspace.

## 13.4 Queue evolution

**Phase A:** A simple separate Python worker that claims queued DB jobs may be sufficient for learning and the first video concat task.

**Phase B:** Before substantial automation, evaluate Django’s Tasks abstraction and established queues such as Celery + Redis. Celery is a strong candidate once retries, scheduling, routing, inspection, and multiple worker types are required.

### Important current Django note

Django 6.0’s Tasks framework defines task creation/enqueueing/tracking contracts, but Django’s built-in backends are development/testing oriented; external infrastructure still performs actual production background execution. Therefore “Django Tasks” does not eliminate the queue/worker architecture decision.

## 13.5 Task execution flow

```mermaid
sequenceDiagram
    participant U as User / AI
    participant W as Django Web App
    participant Q as Job System
    participant X as Worker
    participant D as DB / Files
    participant B as Browser Dashboard

    U->>W: Request long-running operation
    W->>W: Validate + authorise
    W->>D: Create Job record
    W->>Q: Enqueue job ID
    W-->>U: Return job ID immediately
    Q->>X: Claim job
    X->>D: Mark running / stage updates
    B->>W: Subscribe/poll job status
    X->>D: Write progress + artefacts
    W-->>B: Stream progress
    X->>D: Mark succeeded/failed/cancelled
    W-->>B: Final status + result
```

## 13.6 Scheduling

Start simple:

- Windows Task Scheduler or a management command can trigger early recurring work;
- later, use the chosen queue’s scheduler (for example Celery Beat) if recurring jobs become numerous;
- scheduled actions should enqueue the same job types used manually rather than creating separate execution paths.

---

# 14. Frontend and dashboard design

## 14.1 Mobile-first-enough web UI

**Proposed:** Responsive web application rather than native Android/iOS app.

Benefits:

- one codebase;
- immediately accessible from desktop and phone;
- easy to add to home screen later as a PWA;
- ideal for dashboards, forms, status, and AI requests.

## 14.2 Dashboard areas

### Home

- enabled module cards;
- key Food/Finance summaries;
- currently running jobs;
- latest failures requiring attention;
- shortcut to AI assistant;
- machine/resource summary later.

### Jobs

- queue/running/completed tabs;
- current stage and progress;
- start/end time;
- cancel/retry actions where safe;
- expandable logs;
- result/download/open action.

### AI

- chat/request interface;
- visible tool calls;
- confirmation UI for sensitive calls;
- model/provider selector for experimentation;
- link AI results back to underlying module records rather than storing everything as chat text.

### Module pages

Each module should still provide normal UI for its own data. AI is a shortcut and analysis layer, not the only interface.

## 14.3 Charts

Use a lightweight chart library when actual historical data exists. Do not build a large custom visualisation framework. Common requirements are likely line charts, category bars, stacked spending, weight trends, and cost/protein comparisons.

## 14.4 Accessibility/usability

- touch-friendly controls on phone;
- meaningful error messages rather than raw worker traces;
- preserve desktop access to detailed logs;
- show AI uncertainty/source provenance where values are estimates;
- make destructive actions visually distinct;
- avoid hiding critical controls exclusively behind chat.

---

# 15. Security, privacy, and reliability

## 15.1 Essential protections for version 1

| Area | Essential first protection |
|---|---|
| Authentication | Use Django authentication even for a one-user app once it is reachable beyond localhost. |
| Network | Bind conservatively; prefer LAN/private overlay access rather than public port forwarding. |
| Remote access | **Proposed:** Tailscale or equivalent encrypted private network. |
| CSRF/session security | Keep normal Django protections enabled. |
| AI tools | Allow-list tools; validate every argument; prohibit arbitrary SQL/shell by default. |
| File access | Restrict to configured roots; canonicalise paths; reject traversal/outside-root paths. |
| Subprocesses | Construct commands from typed options; do not pass AI-produced strings into a shell. |
| Secrets | Keep API keys out of Git; load from environment/secret storage. |
| Finance data | Local by default; do not send to cloud AI silently. |
| Backups | Automated or at least repeatable database/config backup before valuable data accumulates. |
| Logs | Redact secrets; avoid logging entire private datasets unnecessarily. |
| Source media | Treat as read-only by default; create outputs in separate directories. |

Tailscale is attractive for this project because it provides an encrypted private network between devices without requiring public inbound ports. Authentication is still useful at the application layer.

### Single-owner browser authentication (Phase 2)

**Approved and implemented:** One explicitly configured trusted human owner.
`HOMELAB_OWNER_USERNAME` must exactly identify an existing active Django user;
absent, unknown and inactive identities fail closed. No enrollment, first-user
selection, ownership reassignment or per-record migration is performed. All
existing Food, Assistant and Video data belongs to this owner. Do not recycle the
configured username or use configuration changes to transfer ownership.

Middleware after Django authentication gates requests before view callbacks,
including GETs, POSTs, downloads and unresolved/future paths. Other authenticated
users—including staff and superusers—are forbidden. The policy is independent of
DEBUG, Tailscale, IP/Host headers and network location. API/JSON/AJAX access failures
return `{"error": {"code": "...", "message": "...", "fields": {}}}` with anonymous
401 and non-owner 403; browser navigation redirects to `/auth/login/?next=...`.
CSRF failures on JSON endpoints return the same sanitized 403 shape.

Django's owner-restricted AuthenticationForm/LoginView reuse `admin/login.html`,
without requiring staff for ordinary application login. Admin still requires
staff permissions and diagnostics still requires active superuser status, **in
addition to** the owner gate. Login uses Django's safe-next handling and rotates
the session key and CSRF token. Logout is POST/CSRF-only and flushes the session.
Assistant's custom session backend, pending-write confirmations, session permission
switches and concurrency rules are retained; authorization does not approve a write.
Private responses use private/no-store/no-cache controls and nosniff.

#### Route inventory and access policy

Inventory verified from root and every application URLconf before implementation.
Below, paths are relative to their mount; `<id>` preserves the existing converter
(integer IDs except Video project/run UUIDs and action/direction strings).
All listed domain paths are private for **every method**. This is an inventory,
not a new API or permission to mutate with GET.

| Mount | Existing paths / policy |
| --- | --- |
| `/` | Empty path (home): owner |
| `/food/` | Empty path, `catalogue/`, `new/`, `today/`, `log/`, `quick-add/`, `history/`, `cost-history/`, `purchases/new/` |
| `/food/` | `consumption/<pk>/edit/`, `consumption/<pk>/delete/` |
| `/food/` | `recipes/`, `recipes/new/`, `recipes/<pk>/`, `recipes/<pk>/edit/`, `recipes/<recipe_pk>/ingredients/new/`, `recipes/<recipe_pk>/ingredients/<pk>/edit/`, `recipes/<recipe_pk>/ingredients/<pk>/delete/` |
| `/food/` | `batches/`, `batches/new/`, `batches/<batch_pk>/consumption/new/`, `batches/<pk>/`, `<pk>/`, `<pk>/edit/`, `<food_item_pk>/prices/new/`, `<food_item_pk>/prices/<pk>/edit/` |
| `/assistant/` | Empty path, `new/` |
| `/assistant/` | `api/chat/`, `api/models/`, `api/thinking/`, `api/profiles/`, `api/configuration/apply/`, `api/settings/`, `api/food-action/confirm/`, `api/food-action/cancel/`: JSON 401/403 |
| `/video/` | Empty path, `how-it-works/`, `new/`, `<project_id>/` |
| `/video/<project_id>/` | `guided/`, `guided/<run_id>/`, `guided/<run_id>/status/` (JSON 401/403), `guided/<run_id>/decision/`, `guided/<run_id>/action/<action>/`, `guided/<run_id>/tracks/`, `guided/<run_id>/download/` |
| `/video/<project_id>/` | `draft/ollama/`, `draft/suggestions/<suggestion_id>/add/`, `draft/<draft_id>/approve-render-proposal/`, `draft/<draft_id>/revoke-render-proposal/`, `draft/stub/`, `draft/stub/<suggestion_index>/add/` |
| `/video/<project_id>/` | `pairings/<asset_id>/`, `import/`, `assets/<asset_id>/transcribe/`, `assets/<asset_id>/transcript.srt`, `assets/<asset_id>/audio/analyze/`, `assets/<asset_id>/frames/extract/`, `assets/<asset_id>/frames/<frame_id>/`, `sync/` |
| `/video/<project_id>/` | `clips/add/`, `clips/<clip_id>/edit/`, `clips/<clip_id>/move/<direction>/`, `clips/<clip_id>/toggle/`, `clips/<clip_id>/delete/`, `render/`, `jobs/<job_id>/download/` |
| `/diagnostics/` | Empty path, `runs/<run_id>/`, `runs/<run_id>/export/`: owner plus active superuser; export remains POST/CSRF |
| `/admin/` | Django admin index, app/model lists, object CRUD/history, password change, autocomplete, JS i18n and logout: owner plus normal Django admin permissions; `/admin/login/` now uses the public owner-only form |
| `/api/v1/` | `health/`: public static GET liveness; `auth/csrf/`: public GET; `auth/login/`: public CSRF-protected POST; `auth/logout/`, `readiness/`, `version/`, `system/monitoring/`, and `system/ollama/`: owner-only; all domain API routes and unknown/future paths owner-only |
| New auth routes | `/auth/login/`: public owner-only login form; `/auth/logout/`: owner-only POST/CSRF logout |
| Static / media / unknown | Django staticfiles serves only public UI assets outside normal app middleware; no public media URL mount. Similar prefixes and unknown/future private paths are not exemptions |

Automated tests traverse the complete URL tree with synthetic converter values
and ordinary real clients for anonymous/non-owner GET and POST requests, separately
checking admin, public endpoints, configuration failure, disabled users, JSON
errors, CSRF, safe redirects, login rotation and logout. Existing workflow suites
use an authenticated synthetic-owner client, not a middleware bypass.

**Fresh isolated validation (2026-12-30):** 770 tests passed across Core,
Assistant, Food and Video; Django system checks passed and
`makemigrations --check --dry-run` reported no changes. The test run used Django's
temporary test database, disabled dotenv loading and redirected diagnostics to
session-state storage. Initial fixture failures were corrected without changing
domain logic. These results are not real-provider, real-data, Windows or browser
interaction verification.

**Deployment limitations:** Existing DEBUG/development host settings are not
hardened. Session cookies are HttpOnly/SameSite=Lax; CSRF remains enabled. Set
`DJANGO_COOKIE_SECURE=true` with HTTPS, and configure trusted hosts/transport/host
security separately. No real users, databases or media were inspected or modified.
No native devices, credential issuance or remote transport were validated.

**Native-device plan only:** First specify a separate explicitly owner-authorized
device enrollment flow, credential storage, expiration/rotation/revocation and
lost-device behavior. Review permissions for each narrowly exposed domain API;
do not treat native apps as CSRF-exempt browser sessions or add shared tokens by
default. Implementation requires another approved milestone.

### Centralized diagnostics (current code)

The current Core implementation uses a dedicated Python logger and a closed schema to write UTC structured JSONL, rather than forwarding arbitrary application loggers. Middleware generates a request UUID instead of trusting a request header; instrumented Video transitions and supervised processes attach available project, run, phase and job IDs. Video transition events are emitted after transaction commit. Correlation is partial, not a complete audit trail.

Each event permits only predefined types, components, severity, bounded categorical/numeric fields and validated IDs. Exceptions retain an allowlisted class and at most 12 allowlisted backend-relative file/function/line frames after examining at most 100 traceback nodes; other frames are omitted. No exception messages, absolute paths, credentials, worker tokens, request contents, subprocess stderr/arguments, prompts, transcripts or media are intentionally included. The result is not an original traceback or a guarantee of perfect redaction. Restrict access to both logs and exports and review before sharing.

This schema is not a platform-wide error-sanitization boundary. New phase-less Video job failures store a fixed safe message, and the project page masks historical phase-less error text; existing database rows are not rewritten, and other stored data is not thereby sanitized. The diagnostic reader supports request-ID filtering, but the system page does not expose that filter.

The active Django superuser check applies independently to the system page, run detail and export, now behind the configured-owner gate; anonymous browser requests go to owner login, other authenticated users are forbidden. Responses use private no-store/no-cache controls and `nosniff`; export is a CSRF-protected POST. Ordinary Video access now requires the owner too. Current `DEBUG = True` settings are development-only, not a hardened deployment. Setup, settings, permissions, backup and recovery are in the [README](../README.md#centralized-diagnostics-setup-and-recovery).

The per-host stream uses a common advisory OS lock for appends, rotation and reads, with all cooperating processes using the same outside-repository directory and configuration. Reads validate the stored schema and scan at most 2 MiB / 2000 lines, returning newest first in shifting bounded pages. The run ZIP contains at most 100 retained events and 100 phase records, excludes exception frames and is bounded to 1 MiB; it indicates unavailable or truncated data. It is a sanitized snapshot, not an uploaded report or retrospective reconstruction. See [Video diagnostics](modules/video-editor-design.md#guided-run-diagnostics).

Diagnostics fail open for application work: storage/configuration/lock failures issue a constant rate-limited console warning and may lose events. Rotation stages the new event and attempts rollback; an unresolved `.rotation-*` entry blocks subsequent diagnostic reads and writes until an operator backs up, reconciles and archives it. Retention can temporarily be exceeded after failed rollback. Process or OS crashes can leave incomplete layouts; there is no fsync or crash-atomicity promise. POSIX permission modes do not substitute for Windows ACLs, reliable local filesystem locking or host security; hostile local filesystem races are outside the protection boundary. Windows and network-filesystem behavior remain unverified.

#### Ollama usage diagnostics

`OLLAMA_NUM_CTX` configures the context sent with chat requests; its default is `8192`. Each allowlisted chat operation can record its operation/outcome, configured context size when it falls within the diagnostic schema's numeric bound, measured serialized request/response byte sizes, bounded elapsed time, and exact-integer provider usage/timing metrics when those fields are present and valid. Capability checks record only their operation, outcome and bounded transport measurements, not chat-generation metrics. Failure classification uses closed categories; narrowly recognized Ollama error envelopes can identify conditions such as a missing model, exhausted context or exhausted resources, while ambiguous or unrecognized responses remain generic HTTP/unknown failures.

The diagnostic schema does not accept the model name, prompts, message history, model output or reasoning, tool payloads, provider response bodies, URL/headers, exception messages or raw error text. It does not infer token counts from byte counts. These restrictions apply to this diagnostic stream, not to other application storage or logging. The configured context value is not evidence that any particular model is available or behaves as expected.

#### Derived monitoring snapshots and worker observations

The monitoring service derives bounded aggregates from durable Video run and job rows; it does not build a transition ledger from diagnostic events. Runs and jobs are independent cohorts by their own creation timestamps, so a retried job contributes another job attempt, not another run. The default inclusive UTC lookback is 90 days; `MONITORING_AGGREGATE_LOOKBACK_DAYS` accepts canonical integer values from 1 to 366. Each cohort examines at most 10,000 rows, independently. Grouped counts use each record's current status at query time, not status-at-transition history. Valid start/completion timestamps contribute a mean-duration sample; other records may count without contributing a duration sample.

The two cohort queries are independent and are not an atomic snapshot. A cohort may be incomplete at its row cap or unavailable on query/configuration error; invalid lookback configuration returns unavailable cohorts without querying. These are bounded derived counts, not exactly-once accounting or guaranteed all-time totals. Query execution itself has no hard time bound. The aggregate DTO omits record IDs, paths, provider payloads and private record content. Dashboard presentation is evolving; this describes the service data and its limitations rather than promising a particular chart or card.

The worker observation examines only the newest 200 retained Video diagnostic events for `worker.started`, `worker.completed` or `worker.failed`. A 24-hour age threshold labels an observed event stale; it does not identify a live process. Disabled/lost/rotated logs, truncation, lock contention and clock changes can hide activity. Thus an observed event cannot establish current worker presence or health, and a `worker.completed` event does not prove present-day shutdown; absence of an event proves neither that work did nor did not occur. Guided run lease recovery remains a separate explicit workflow: lease expiry alone is not proof of a dead worker, and recovery requires obtaining the job lock and validating checkpoints/source before an explicit retry.

#### Severity-based time retention

The current defaults retain valid `DEBUG`/`INFO` records for 24 hours, `WARNING`/`ERROR` for 72 hours and `CRITICAL` for 168 hours, evaluated against UTC timestamps. Retention is enabled by default. The three hour values must each be 1–720 and ordered from routine through warning to critical; the interval is 10–3600 seconds (default 60), and each tick's byte budget is 65536–1048576 (default 262144). The enable flag accepts boolean values or `true`/`false`/`1`/`0` strings. Invalid settings disable maintenance without preventing application startup.

`maintain_diagnostics` is dry-run by default; destructive work requires the explicit `--apply` option. A tick processes a bounded step of one file, at most 2000 records and its configured byte budget. The CLI limits a request to 1–1000 ticks. The long-running Video worker schedules bounded apply work off its job thread; `run_video_worker --once` does not schedule a maintenance timer. Busy locks, concurrent preparation, source rotation, or a large backlog can defer completion; failures are best effort and do not stop ordinary application work.

Time expiry applies only to complete records that validate against the known schema and UTC timestamp rules. Opaque/unknown records and trailing fragments are copied verbatim; future timestamps are retained. Oversized or changed sources, uncertain preparation and unresolved publication artifacts are preserved or block work rather than being automatically deleted. The separate JSONL size/file cap may evict the oldest eligible backup earlier than its severity age limit, but only when its records can be validated or a matching sealed-file certificate proves eligibility. Unprovable size eviction blocks that rotation. There is no hard filesystem-operation deadline or automatic cleanup/recovery guarantee for uncertain scratch/publication artifacts; use the documented manual recovery procedure if they are encountered. See the [README retention and recovery guidance](../README.md#severity-based-time-retention).

## 15.2 AI-specific threats

### Prompt injection from imported content

Receipts, CSV descriptions, documents, subtitles, or web-sourced recipe text are **data**, not trusted instructions. The agent layer should clearly separate untrusted content from system/tool instructions.

### Over-broad tools

A tool called `run_command(command)` is risky. Prefer `video.concatenate(project_id)` or `media.probe(asset_id)`, where the server controls the executable and arguments.

### Data exfiltration

Cloud model adapters should have an explicit data-sharing policy. The system should be able to show what content will leave the machine before sensitive jobs run.

### Tool confirmation

Current MCP guidance recommends a human-in-the-loop capability for sensitive tool operations, clear indicators when tools are invoked, input validation, access control, timeouts, and audit logging. These principles should apply even if the first implementation is not MCP.

## 15.3 Later hardening

- Windows BitLocker/full-disk encryption or equivalent host encryption;
- dedicated service accounts;
- reverse proxy and stronger TLS policy if not handled by private-network tooling;
- secret manager;
- database encryption strategy where justified;
- network segmentation for dedicated homelab hosts;
- signed/verified plugin or MCP-server allow-list;
- security scanning/dependency updates;
- backup encryption and off-machine copies;
- configurable audit-log retention.

---

# 16. Hardware limitations and performance considerations

## 16.1 Current machine

- **GPU:** RTX 4060, 8 GB VRAM;
- **RAM:** 32 GB DDR4;
- **CPU:** Intel Core i9;
- **OS:** Windows.

## 16.2 AI implications

8 GB VRAM is sufficient for useful local models, especially 4B–9B quantised models, but it is not enough to treat VRAM as unlimited.

Important considerations:

- model file size is not total runtime memory;
- large context windows require additional KV cache memory;
- multimodal images add overhead;
- a 14 GB model such as gpt-oss 20B cannot fit entirely in 8 GB VRAM and will rely on system RAM/CPU/offload strategies;
- tool reliability should be valued more than raw parameter count for the primary agent.

**Proposed operating pattern:** Keep one modest everyday agent model available, and explicitly load/unload specialised models for heavy reasoning, transcription, or vision tasks when needed.

## 16.3 Transcription

`faster-whisper` is worth a local experiment. Its published project benchmarks include an 8 GB RTX 3070 Ti and show substantially different VRAM usage depending on model/precision/batching. Those numbers should **not** be treated as performance promises for the RTX 4060, but they support the feasibility of testing GPU transcription within this memory class.

Start by measuring:

- small/medium/turbo or distilled model quality on gaming commentary;
- FP16 versus INT8/int8-float16 where supported;
- peak VRAM;
- time to transcribe 10 and 60 minutes;
- subtitle timestamp quality.

## 16.4 Video workloads

Storage and I/O can matter as much as inference.

- Keep original footage outside the database.
- Avoid unnecessary re-encodes when stream-compatible concat can be used.
- Use proxy media only when it solves a real performance issue.
- Track intermediate files so stale render caches can be cleaned safely.
- Prefer GPU encoding only after testing output quality, driver support, and contention with inference workloads.

## 16.5 Windows considerations

Native Windows is a valid initial environment. Do not introduce WSL2/Docker GPU complexity merely for architectural purity.

Isolate operating-system-specific behaviour behind adapters:

- path handling;
- subprocess invocation;
- executable discovery;
- hardware monitoring;
- service startup.

A future Linux control-plane host should therefore require deployment changes rather than domain rewrites.

---

# 17. Deployment and development environment

## 17.1 Initial development setup

**Proposed:**

- Git repository;
- Python virtual environment (or a modern Python environment manager after evaluation);
- Django app running natively on Windows;
- SQLite initially;
- Ollama natively for first AI experiments;
- FFmpeg/FFprobe available as controlled external executables;
- Node.js is optional for the separate fixed Remotion/HyperFrames graphics adapters; the ordinary FFmpeg workflow remains independent of Node and npm;
- automated tests and formatting from the start;
- `.env`/local secret configuration excluded from source control.

## 17.2 Docker strategy

**Under Consideration / staged:**

Docker Compose becomes useful when the platform gains long-running infrastructure services such as PostgreSQL and Redis. It can later define:

```text
web
postgres
redis
worker-cpu
worker-video (if GPU/container setup is worthwhile)
```

However, the first prototype does not need to containerise local AI or FFmpeg to prove the architecture.

## 17.3 Remote access

**Proposed:** Tailscale between desktop and phone before any public exposure.

Later deployment choices:

- keep everything on desktop;
- move Django/PostgreSQL/Redis to a small always-on server;
- expose the desktop as a private GPU worker;
- store bulk media on a NAS;
- retain the same logical job/provider interfaces.

## 17.4 Environments

Even for a personal project, keep at least:

- **development** data/config;
- **personal/real** data/config.

Do not test destructive migrations or AI write tools against the only copy of real finance data.

---

# 18. Proposed development roadmap

## Phase 0 — Technical spikes before architecture lock-in

**Goal:** Replace assumptions with small measurements.

**Dependencies:** None.

**Deliverables:**

- run at least Qwen3 8B and Qwen 3.5 9B (or current equivalents) locally;
- execute a tiny schema-validated tool-call test suite;
- create a minimal Django page visible on desktop and phone over LAN/private network;
- run FFprobe and concatenate a few known-compatible clips from a script;
- record observations in the Experiments section of this document or a linked file.

**Challenges:** VRAM headroom, Windows setup, model tool-call variance, codec compatibility.

**Acceptance criteria:** There is evidence for at least one viable local model/runtime and one viable deterministic video path.

**Deferred:** MCP, production queue, polished UI, cloud AI.

---

## Phase 1 — Foundation and first vertical slice

**Goal:** Establish the platform skeleton without overbuilding it.

**Dependencies:** Phase 0 findings.

**Current status:** The Django project, Core and Food apps, SQLite configuration, shared templates, Food migrations, and tested Food catalogue/consumption workflows exist. Assistant supports Ollama-backed chat with Food tools, session-scoped settings and the separately approved persistent conversation/Food proposal slice below. Phase 2 single-owner browser authentication is implemented (see security above); a common Job model, provider-agnostic AI abstraction, platform-wide activity audit and long-term assistant memory remain future work.

**Implemented Assistant milestone (limited slice):**

- The Assistant calls the configured Ollama HTTP API. Its model selector discovers installed model names from Ollama `/api/tags`; thinking choices are queried from `/api/show`. This is model discovery, not provider discovery: the Assistant currently supports Ollama only. The UI reports installed models, while loaded state remains unknown. Discovery distinguishes unreachable, timeout, and provider/response errors; if discovery is unavailable, only the configured legacy model can be tried when applying a configuration. A configured model name is not proof that it is installed, loaded, or capable of reliable tool use.
- The regular Assistant path does not enforce loopback-only URLs, bypass proxies, or refuse redirects. Local-first intent therefore does not guarantee that prompts remain on the same machine; configure a trusted endpoint and network. The separate Video drafting path has stricter loopback transport rules, which do not apply here.
- Saved profiles are shared by the local application instance, not per-account. A profile stores its preferred model, optional customization prompt, temperature, top-p, optional output-token limit, and default thinking preference. Applying it copies those settings and the current context-size setting into the current Django browser session. Saving or editing a profile does not apply it to an existing session snapshot. If the saved preference differs from the model pinned to the session, the interface offers an accessible, explicit choice to use the pinned model rather than silently replacing it.
- The profile prompt is passed separately as explicitly untrusted user customization; it does not replace the fixed, application-owned system instructions. Tool availability and authorization remain server-controlled by the current session's read/write switches and per-tool allowlists. Write-tool calls create validated pending proposals; a separate server-side confirmation is required to make the Food change. A profile cannot grant tool permissions.
- Applying a different configuration while history exists requires confirmation and retains that history for replay under the new configuration, marked by a configuration boundary. A new conversation clears the recent chat history, pending proposal, and active turn. If a saved profile is selected, reset refreshes the session snapshot from it; if it was deleted, the selection is cleared and the configured legacy model is used. A session-only model/configuration with no saved profile remains applied across reset. Profile edits/deletion do not rewrite an already-applied session snapshot before reset, and reset does not change the session's tool permissions.
- Explicit thinking On/Off choices are offered only when Ollama reports recognizable supported choices. For a profile/session configuration, “Default” omits the request's `think` field; the legacy unprofiled path continues to use configured `OLLAMA_THINK`. Unknown or unavailable capability data does not authorize an explicit On/Off choice, which is rejected. A reported “off” may map to a model's lowest named level and is not proof that reasoning is disabled. The UI displays only thinking text actually returned by Ollama; absent text stays empty, and returned text may be incomplete rather than a complete record of internal processing.
- Legacy conversation mode keeps at most the latest 40 messages in the Django browser session; explicit saved mode adds persistent archives as described below. Long-term assistant memory and model benchmarking are deferred. The project-specific model comparison remains pending, and fake-provider tests do not establish real Ollama inference quality or model availability.
- The initial Assistant profile migration, [0001_initial.py](../backend/apps/assistant/migrations/0001_initial.py), has been applied to the development database according to the supplied migration result above. Check migration status separately for other databases.

**Final validation evidence supplied for this milestone:** 751 full-suite tests passed; the Django check, migration-drift check, and diff check passed. Fake-provider isolated browser checks verified delayed profile deletion and superseded responses at desktop 1440×1000 and mobile 390×844, with no overflow or browser errors. Earlier fake-provider UI/profile/thinking/Food-permission checks covered widths 390, 800, and 1440. No real database was migrated or used, and no real model/provider or inference was tested. Zoom and assistive-technology testing remain unverified. Relevant test coverage includes [profile and discovery tests](../backend/apps/assistant/test_profiles_and_discovery.py), [session-isolation tests](../backend/apps/assistant/test_session_isolation.py), [agent tests](../backend/apps/assistant/test_agent.py), and [view tests](../backend/apps/assistant/test_views.py).

### Approved Phase 4 Assistant-domain persistence

**Experimental and incomplete.** This approved API roadmap slice is separate
from the older background-processing phase below. The persisted implementation
and both URL mounts exist in the working tree, but it is not complete or safe
to rely on. Legacy session chat remains available. No native Android/Wear
client, deployment, worker or provider SDK is included.

The four independently reviewed reliability failure modes have targeted
remediation and synthetic tests. Saved sends retain their request ID, exact
message and version in tab-scoped session storage until success or a definitive
terminal response; storage failure prevents a new send. Retrying an unresolved
request after editing asks for confirmation and keeps the edits. Losing the tab
or its storage loses this retry identity; inspect saved history before sending
again. A provider/turn failure is flagged terminal only after the persisted turn
is confirmed failed; the UI preserves the draft and waits for an explicit new
send. Unconfirmed failures retain the original retry identity. Authentication
middleware database failures occur outside Assistant's endpoint handling and
are not mapped by this remediation. The development migration has since been
applied as reported above, but saved Assistant/Food proposals remain
experimental and should not be relied on while blockers remain. The migration
result does not establish real-provider or deployment validation.

- UUID conversations belong to the current configured owner's user row. Messages
  have unique per-conversation sequence numbers and persist without the legacy
  40-message truncation. Only the last 40 user/assistant messages enter
  `run_assistant_turn`; boundaries and private tool/provider traces do not.
- Persistent turn records bind a client UUID request ID to the message/version
  digest. Successful retries return the recorded reply without inference;
  mismatched payloads and failed/interrupted retries conflict. A new explicit
  request ID is needed for a new attempt.
- A **10-minute** database lease and version fence serialize turns across owner
  sessions. Reservation commits before inference; completion reacquires a
  conditional write lock, verifies token/version/expiry and the originating
  session's guarded active token, permissions and configuration. Only that token
  can be released. The fresh session's owner ID/authentication hash must still
  match; expired/removed sessions are never recreated to authorize completion.
  Permission/config changes, legacy reset, interruption or a
  replacement lease discard delayed results. Expired crashed turns are marked
  interrupted in a committed recovery transaction before retry decisions. An interruption
  retains history and advances the version. Another session cannot clear the
  originating session's active token; that token clears on completion or expires
  within ten minutes. No automatic inference retry occurs.
- Each safe-named tool attempt is committed as started/unknown before execution;
  its outcome is fenced by the turn lease. Crash recovery and interruption mark
  unfinished attempts interrupted/unknown. Records contain no arguments or
  provider bodies. A validated write proposal remains started/unknown until its
  proposal, audit link and proposed outcome commit together; proposal validation
  is not Food execution. Failed-turn
  accounting/lease release commits independently of session cleanup.
- Food proposals have immutable server-validated arguments/preview, UUID, version,
  configuration/domain digests, **24-hour** expiry, terminal status and lifecycle
  events. Creation is not approval. Current owner/session write permission,
  original configuration, conversation/proposal version, expiry and Food state
  are checked under the same write transaction as confirmation. Approval,
  `execute_food_write_tool`, terminal execution result and history commit
  together.   A savepoint rolls back domain-validation failures, then persists approved
  plus failed events. Database errors abort the outer transaction, leaving the
  proposal pending and retryable. Outer rollback leaves no Food side effect or
  committed approval. Duplicate terminal requests never run the tool again;
  expired/rejected/failed proposals cannot be reactivated. Stale pending proposals
  can be rejected at the current conversation version, never approved.
- Confirmation deliberately requires all Assistant/session/Food writes on the
  same **SQLite** database. Its database write lock serializes existing manual
  Food writers without modifying Food services. Other backends fail closed:
  portable confirmations require a coordinated Food-domain row-lock protocol.
  The local-MVP domain fingerprint conservatively covers all Food rows, including
  reference and price-selection data; unrelated Food edits can invalidate a
  proposal. Only the hash is retained, not another copy of the Food database.
- Explicit adoption moves only the requesting owner's current legacy session
  history/proposal in one guarded transaction. A keyed session digest makes
  adoption idempotent; other sessions are never scanned. A malformed/configuration-
  stale legacy proposal blocks adoption and leaves legacy state intact. Adopted
  legacy history is removed from that session atomically. Subsequent legacy
  messages in the same session are **not** silently re-imported: adoption returns
  the original archive; use saved mode to continue or leave new legacy chat
  session-bound. A proposal gets a fresh UUID/24-hour expiry only on explicit
  adoption; old legacy identifiers cannot execute the adopted proposal.
- Desktop native controls use existing styling and accessible labels/statuses to
  create/select/adopt/refresh saved conversations and inspect proposal outcomes.
  `/assistant/?conversation=<uuid>` opens the same archive across owner sessions.
  Permissions/configuration remain session-specific. Configure in legacy mode
  first; saved mode disables configuration Apply and per-turn thinking overrides.
  Saved turns respect the session profile thinking preference. The legacy
  reasoning UI remains; persistent API/history intentionally omits thinking.

#### Core mount contract and relative API

Both mounts exist in the working tree. The `apps.assistant.api.urls` routes are
mounted at `/api/v1/assistant/` with the `assistant_api` application namespace
and at `/assistant/api/persistent/` with namespace `assistant_persistent` for
desktop compatibility. The working-tree mount wording supersedes earlier notes
that described the Core mount as pending or absent. Tests use [an isolated
URLconf](../backend/apps/assistant/test_persistent_urls.py); the presence of
these working-tree mounts is not evidence of a live migration or deployment.

All routes explicitly use DRF `IsOwner`, `SessionAuthentication` and normal
session CSRF. Success uses `data`; failures use a safe error envelope or a
terminal proposal DTO with 409/410. No credentials, paths, raw arguments,
customization prompts, fingerprints or provider error bodies are returned.

| Relative path | Methods and payload |
| --- | --- |
| `conversations/` | GET: stable newest-first pages of 50, `?before=<uuid>` and `next`; POST: optional `{"title":"..."}` (100 characters) |
| `conversations/adopt/` | POST `{"confirm":true}`: explicit requesting-session adoption |
| `conversations/<uuid>/` | GET: summary/version, proposal previews/statuses/events |
| `conversations/<uuid>/history/` | GET: ascending message sequence, 200 per page; `?after=<sequence>` and `next`, no history truncation |
| `conversations/<uuid>/send/` | POST `{"message":"...","version":0,"request_id":"<uuid>"}`; returns recorded answer, current summary and proposals |
| `conversations/<uuid>/interrupt/` | POST `{"version":0}`; fences active turn, preserves history |
| `proposals/<uuid>/` | GET: inspect preview/status/events; lazily records expiry |
| `proposals/<uuid>/confirm/` | POST `{"conversation_id":"<uuid>","version":1,"confirm":true}` |
| `proposals/<uuid>/reject/` | POST `{"conversation_id":"<uuid>","version":1}` |
| `profiles/`, `tools/` | GET: safe profile metadata (no prompt) and tool names/current session permissions; no provider calls |

Proposal expiry is lazy on inspection/send/decision; turn recovery occurs on
inspection or send, not a background scheduler.
Expired/rejected/failed confirmations return 410/409; executed confirmation
retries return the saved result. Version/lease/concurrency conflicts return 409,
while other Assistant-handled database failures return 503:
refresh before another explicit attempt. Saving history or CRUD never calls a
provider. No conversation deletion/reset-to-empty endpoint is supplied: create
a new conversation to preserve the old archive.

**Database:** [0002](../backend/apps/assistant/migrations/0002_conversation_conversationmessage_conversationturn_and_more.py)
adds conversations, ordered messages, fenced turns, Food proposals/events and
safe tool execution records. It depends on `0001` and the swappable auth user.
It was initially tested on synthetic databases. Subsequently, the supplied
development migration results reported Assistant `0001`–`0003`, Core `0001`
and Video `0017` applied without a database reset, with 44/44 graph nodes
recorded and no drift. This does not establish other databases' status or
resolve the blockers; do not rely on saved Food proposals yet.

**Verification:** New [persistent tests](../backend/apps/assistant/test_conversations.py)
use fake Ollama transport only. Earlier synthetic validation passed 152 and
317-test suites; the most recent supplied run passed **335 synthetic tests**
after the P1 incomplete-preview and UI stale-refresh fixes. The reliability
remediation passed 76 focused tests and 346 Assistant/Food/Core tests. Follow-up
crash-boundary and saved-send work passed 62 focused tests, including a simulated
JavaScript runtime test, and 350 Assistant/Food/Core tests. Both used in-memory
SQLite with Assistant migrations disabled; MigrationRecorder was checked for
absence of Assistant 0002. Django check and migration-drift checks passed without
applying migrations; tests applied other apps' migrations only to the synthetic
database. Source/rendered-template checks cover native controls, labels and safe
output. Those historical checks did not verify browser interaction,
keyboard/zoom/screen-reader use, real Ollama, hardware, a development migration,
or non-SQLite concurrency; the later development migration result is above.

**Suggested deliverables:**

- Django project and module conventions;
- authentication;
- responsive shell/dashboard;
- SQLite database and migrations;
- `Job` table with basic status display, even if execution is still simple;
- a provider-agnostic abstraction beyond the current Ollama-specific Assistant service;
- additional domain tools beyond the current Assistant Food tools;
- audit/log record for AI tool calls.

**Technical challenges:** Avoiding coupling between views, tools, and ORM.

**Acceptance criteria:** From the browser, the user can ask the local AI a constrained Food question, the AI calls a validated application tool, and the result is shown without the model accessing the database directly.

The current Assistant covers this limited slice using Ollama and Food tools plus the explicitly saved conversation/proposal records above. Automated/fake-provider validation does not verify real local-model behavior; broader provider abstraction, platform-wide audit and native-device authentication remain open.

**Deferred:** Production queue, MCP server, PostgreSQL, cloud providers.

---

## Phase 2 — First useful application: Food

**Goal:** Make the platform worth using every week.

**Dependencies:** Core module conventions.

**Current status:** The Food catalogue and consumption workflows are implemented. Recipe/RecipeIngredient models, dynamic recipe estimates, Recipe list/detail/edit and ingredient management UI, MealPrepBatch/BatchIngredient models, snapshot-based batch totals, transactional batch creation, and Meal Prep list/direct-or-Recipe-prefilled create/read-only detail UI are implemented. Batch-backed consumption, exports, shopping lists, and AI query tools are not complete; the broader acceptance target below remains future work.

**Suggested deliverables:**

- products/ingredients/recipes;
- meal-prep batch entry;
- cost and nutrition calculations;
- ready-meal comparison;
- normal versus reduced price support;
- CSV/JSON export;
- mobile-friendly dashboard;
- shopping-list draft;
- AI query tools over real Food data.

**Technical challenges:** Units, serving calculations, nutrition provenance, historical price modelling.

**Acceptance criteria:** A real weekly meal prep can be entered and compared against at least one purchased ready meal using cost/serving, protein/serving, calories/serving, and protein/€.

**Deferred:** OCR, external nutrition APIs, automatic grocery scraping.

---

## Phase 3 — Finance and shared conventions

**Goal:** Add a second independent domain and verify modularity.

**Dependencies:** Stable import/export and application-service patterns.

**Suggested deliverables:**

- bank CSV import mapping;
- `ImportBatch` provenance;
- transaction list and category rules;
- monthly budget dashboard;
- recurring-cost view;
- AI read/analysis tools;
- documented module interface conventions.

**Technical challenges:** Duplicate imports, inconsistent bank CSV formats, category corrections.

**Acceptance criteria:** A real exported CSV can be imported twice without silently duplicating data; monthly totals reconcile to the source; AI can answer read-only budget questions through tools.

**Deferred:** Live bank connectivity, payment initiation, forecasting sophistication.

---

## Phase 4 — Background processing and automation

**Goal:** Make long-running work a first-class platform capability before video becomes complex.

**Dependencies:** `Job` model already exercised by earlier phases.

**Suggested deliverables:**

- evaluate/choose queue approach;
- dedicated worker process;
- retries and safe idempotency rules;
- cancellation checkpoints;
- SSE/polling progress UI;
- worker heartbeat;
- resource class / GPU concurrency limit;
- scheduler for simple recurring tasks;
- migrate to PostgreSQL if concurrency/testing justifies it.

**Technical challenges:** Worker crashes, stale leases, queue durability, cancellation semantics.

**Acceptance criteria:** A deliberately slow test task can survive web requests ending, update progress, be cancelled safely, and report a useful error after failure.

**Deferred:** Distributed workers across machines unless already needed.

---

## Phase 5 — Video editing pipeline

**Goal:** Deliver deterministic useful automation before subjective “AI editing”.

**Dependencies:** Reliable job system and controlled filesystem tools.

**Suggested deliverables:**

### 5A — Basic media jobs

- import/project registration;
- FFprobe metadata;
- ordered concat;
- progress tracking;
- output artefact record;
- source protection.

### 5B — Transcription and structural analysis

- local transcription experiment/selection;
- subtitles;
- silence detection;
- scene segmentation if useful;
- review UI for detected ranges.

### 5C — AI edit planning

- structured/versioned `EditPlan`;
- AI proposes cuts from transcript/signals;
- user previews/approves the plan;
- deterministic execution.

### 5D — Graphics and optional NLE integration

- **Implemented, default off:** fixed `remotion.pulse` intro and `hyperframes.arcade` outro adapters, with FFmpeg normalization/final assembly. Experimental opt-in is not safety-certified; see [external graphics guidance](../backend/apps/video_editor/EXTERNAL_GRAPHICS.md) and [graphics setup](../graphics/README.md).
- Keep broader Remotion overlays and HyperFrames scene-based essay compositions separate; validate their distinct roles and interoperability with FFmpeg before extending the integration or making any dependency required.
- add reusable effect/title templates beyond the fixed optional graphics already implemented;
- experiment with Resolve Free integration or timeline interchange, without making it mandatory.

**Technical challenges:** incompatible codecs, time bases, A/V sync, GPU contention, huge temporary files, subjective highlight quality.

**Acceptance criteria:** A multi-clip gaming project can progress from registered source files to a finished output while the phone dashboard accurately reports stages and preserves the original media.

**Deferred:** Fully automatic hour-long editorial judgement, face tracking, advanced colour/audio mastering.

---

## Phase 6 — Expansion and refinement

**Goal:** Use real usage to choose the next architecture improvements.

Potential work:

- Fitness module;
- cross-module personal analytics;
- cloud-provider adapter;
- MCP exposure for selected tools;
- PWA polish;
- move control plane to always-on Linux hardware;
- NAS/media separation;
- smarter model routing;
- notifications;
- system monitoring;
- improved backup/restore tooling.

**Acceptance criteria:** Chosen based on demonstrated pain or user value, not a predetermined architecture checklist.

---

# 19. Risks, challenges, and mitigation strategies

| Risk | Why it matters | Mitigation |
|---|---|---|
| Scope expands faster than implementation | Many attractive modules can prevent any one from becoming useful | Keep phase acceptance criteria; maintain backlog; one primary module at a time. |
| Local LLM tool calls are unreliable | Wrong IDs/arguments could damage data | Strict schemas, read/write risk levels, approval, service validation, tests, audit trail. |
| Model ecosystem changes rapidly | Today’s recommended model may be obsolete soon | Provider abstraction + project-specific evaluation suite; record research date. |
| 8 GB VRAM contention | LLM, transcription, vision, and encoding may not coexist | GPU queue/concurrency=1 initially; staged loading/unloading; measure memory. |
| Windows media/tooling inconsistencies | Paths, CUDA libraries, executable behaviour differ | OS adapter layer; small spikes; avoid assuming Linux-only deployment. |
| CSV imports vary | Finance sources may change columns/date formats | Import profiles + preview + `ImportBatch` + deduplication keys. |
| Nutrition data is approximate | Labels, databases, and homemade portions vary | Store provenance and assumptions; communicate estimates. |
| SQLite write contention later | Workers/jobs increase concurrent writes | Define PostgreSQL migration trigger; keep ORM portable. |
| Queue loses work or retries unsafe jobs | Long video jobs are expensive | Durable job record, explicit attempt state, idempotency, checkpointing. |
| Video storage explodes | Raw footage and intermediates are large | Configurable media roots, cleanup policy, avoid copying originals unnecessarily. |
| AI sees sensitive data | Finance/personal data may leave device through cloud model | Local-by-default routing; explicit cloud policy/confirmation; redacted tool outputs. |
| Arbitrary shell/file tools become dangerous | LLM output is not trustworthy executable input | No generic shell tool; predefined operations; path allow-list; no source overwrite. |
| Tight cross-module ORM coupling | Makes later changes/extraction painful | Service/read-model boundaries and ownership conventions. |
| Overengineering MCP/microservices | Infrastructure consumes project time | Internal typed tools first; extract only from demonstrated needs. |

---

# 20. Future ideas and possible enhancements

## Feature backlog

These are intentionally not commitments.

### Food

- nutrition label photo extraction;
- receipt parsing;
- ingredient stock/pantry;
- price history by shop;
- “best protein per euro” recommendation;
- food-waste tracking;
- automatic recipe scaling and substitutions;
- external nutrition database enrichment.

### Finance

- improved rule engine;
- cash-flow forecasting;
- savings goal tracking;
- investment portfolio read-only views;
- privacy-preserving receipt/merchant matching;
- future financial-data connectors after security review.

### Video

- automatic chapters;
- subtitle styling;
- vertical short generation;
- webcam reframe/placement;
- death/event counters from game footage;
- reusable branded templates;
- thumbnail generation;
- content-aware highlight suggestions;
- edit-plan comparison and versioning;
- manual NLE hand-off/import.

### Platform

- notification centre;
- push/email notifications for completed long jobs;
- service health page;
- backup dashboard;
- plugin/module registry;
- permission scopes for third-party MCP servers;
- voice interface;
- document/knowledge search when a real retrieval use case exists;
- multi-machine worker routing;
- dedicated homelab server/NAS.

---

# 21. Open questions and research topics

## 21.1 High priority — answer through early experiments

1. **Primary local model:** Qwen3 8B versus Qwen 3.5 9B versus another current 4B–9B candidate on real project tool tests.
2. **Inference runtime:** Is Ollama sufficient, or does llama.cpp offer a meaningful practical advantage for this PC?
3. **Database start:** Is SQLite adequate through the Food + Finance stages, or is PostgreSQL-in-Compose simple enough to justify from Phase 1?
4. **Frontend:** Does Django template + light JS/HTMX provide enough interactivity for the desired mobile dashboard?
5. **Job backend:** Simple worker first versus adopting a mature queue early.
6. **GPU scheduling:** How much VRAM/headroom remains during Qwen 3.5 9B use at practical context sizes?
7. **Transcription:** Which Whisper/faster-whisper model/precision gives acceptable gaming-commentary accuracy and speed?
8. **FFmpeg concat:** What percentage of normal recording sessions can be stream-concatenated without re-encode?

## 21.2 Medium priority

- Which internal tool schema library should be standardised: Django forms/serializers, Pydantic, JSON Schema, or a thin combination?
- When does MCP add enough interoperability to justify an adapter/server?
- How should cross-module read models be versioned?
- Should job logs be stored in the relational DB, files, or both?
- What backup destination is appropriate before finance data becomes important?
- Should the phone experience become a PWA?
- What is the best Windows service/startup mechanism for the local platform?

## 21.3 Video research

- Verify Resolve Free automation/scripting capabilities in the exact installed version.
- Test whether generating interchange/timeline data is more stable than direct NLE automation.
- Complete the target-PC synthetic output check for the implemented Remotion intro and HyperFrames outro; actual adapter output is not yet verified.
- Compare broader Remotion overlay and HyperFrames essay-scene work separately; the existing fixed adapters do not establish interoperability or justify making either dependency required.
- Measure rendering cost, interoperability, telemetry behavior, licensing constraints, and dependency complexity before expanding use.
- Evaluate scene/silence/highlight signals before introducing a computer-vision stack.

---

# 22. Architecture Decision Records (ADRs) / decision log

This table is a summary. Important decisions should later receive individual files such as `docs/adr/0002-hybrid-control-plane-workers.md`.

| ADR | Decision | Status | Rationale / revisit trigger |
|---|---|---|---|
| ADR-0001 | Platform is local-first and AI-optional | **Confirmed principle** | Core apps must remain useful without a model. Revisit only if project purpose changes. |
| ADR-0002 | Prefer modular monolith + specialised workers over microservices | **Proposed** | Best complexity/value balance for one developer; revisit if modules move to separate machines or dependency conflicts become severe. |
| ADR-0003 | Relational DB is source of truth; CSV/JSON are interchange | **Proposed** | Better integrity/querying while preserving exportability. |
| ADR-0004 | Start with SQLite, maintain ORM portability toward PostgreSQL | **Proposed** | Lowest friction; revisit at concurrency/deployment triggers. |
| ADR-0005 | AI providers sit behind an internal abstraction | **Proposed** | Prevent model/provider lock-in and allow local/cloud routing. |
| ADR-0006 | AI acts through domain tools, not arbitrary SQL/shell | **Proposed** | Safety, auditability, stable domain semantics. |
| ADR-0007 | Build internal typed tools first; add MCP as an adapter when useful | **Proposed** | Avoid protocol-driven overengineering while preserving interoperability. |
| ADR-0008 | One central orchestrator before multi-agent design | **Proposed** | Simpler evaluation and debugging. |
| ADR-0009 | Responsive web UI before native mobile app | **Proposed** | Lowest effort for cross-device access. |
| ADR-0010 | Prefer SSE for initial one-way job progress | **Proposed** | Simpler than WebSockets for current requirements. |
| ADR-0011 | Treat original video media as read-only by default | **Proposed** | Prevent destructive automation mistakes. |
| ADR-0012 | Limit heavyweight GPU work to controlled concurrency | **Proposed** | 8 GB VRAM is the main shared bottleneck. |

## ADR template

```markdown
# ADR-XXXX — Short decision title

- Status: Proposed | Accepted | Superseded | Rejected
- Date: YYYY-MM-DD
- Context:
- Decision:
- Alternatives considered:
- Consequences:
- Evidence / experiment:
- Revisit when:
```

---

# 23. Document revision history and next steps

## 23.1 Revision history

| Version | Date | Summary |
|---|---|---|
| 0.1.0 | 2026-10-11 | Initial living design covering platform vision, modules, architecture alternatives, provisional hybrid architecture, AI/tool design, jobs, security, hardware, and phased roadmap. |
| 0.2.0 | 2026-10-25 | Recorded the implemented Food recipe and meal-prep data foundation while retaining the provisional status of platform-wide architecture and future workflows. |
| 0.3.0 | 2026-10-25 | Recorded Recipe list, edit, ingredient-management, and dynamic-estimate UI; Meal Prep Batch UI and batch-backed consumption remain deferred. |
| 0.4.0 | 2026-10-25 | Recorded Meal Prep Batch list, direct/Recipe-prefilled creation, and snapshot-based read-only detail; batch-backed consumption remains deferred. |
| 0.5.0 | 2026-10-25 | Recorded batch-backed consumption and simple Food Purchase/Cost History with separate purchase and consumption totals. |
| 0.6.0 | 2026-10-26 | Recorded one-off Quick Add consumption with optional measurements and user-entered snapshots. |
| 0.7.0 | 2026-12-16 | Recorded the narrow optional Remotion/HyperFrames adapters, proposal revocation and adjacency recovery, restricted subprocess environment, and pending final test/target-PC validation. |
| 0.8.0 | 2026-12-16 | Recorded the final supplied 182-pass/zero-skip Video/Assistant test run and successful Django/in-memory migration-drift checks; actual graphics, target-PC, and real-model checks remain pending. |
| 0.9.0 | 2026-12-23 | Documented current centralized diagnostics code, security and operational boundaries; no tests were run for this documentation update. |
| 1.0.0 | 2026-12-25 | Documented configured Ollama usage diagnostics, bounded derived monitoring and worker-observation semantics, and conservative severity/time retention; no tests or runtime checks were run for this documentation update. |
| 1.1.0 | 2026-12-26 | Recorded the implemented Assistant profile/discovery/session-configuration slice, its provider and inference limits, and the accessible pinned-model choice. Final supplied validation passed 751 isolated tests plus Django, migration-drift, and diff checks; fake-provider browser validation covered profile/concurrency behavior and desktop/mobile layouts. No real database or real model/provider was used; zoom and assistive-technology checks remain unverified. Persistent conversations, memory, and benchmarking remain deferred. |
| 1.2.0 | 2026-12-30 | Added the DRF API foundation and anonymous liveness endpoint; native authentication, domain authorization and remote deployment remain deferred. Core and Assistant tests passed, as did Django and migration-drift checks. |
| 1.2.1 | 2026-12-30 | Implemented the approved Phase 2 single-owner browser/session gate, owner-only login, POST/CSRF logout, JSON 401/403 failures and complete route inventory. Fresh isolated validation passed 770 tests, Django checks and migration-drift checks. Preserved existing domain data and Assistant confirmation/concurrency rules without migrations. Native devices and deployment hardening remain deferred. |
| 1.2.2 | 2026-12-30 | Added experimental Assistant-domain persistence in the working tree: conversations, fenced turns, explicit owner-session legacy adoption, durable Food proposal lifecycle and relative owner-only API plus desktop hooks. Both URL mounts now exist in the working tree and 0002 remains unapplied live. Independent review found unresolved crash-audit, database-outage/409, rollback/failure-status and stale-retry blockers, so the slice is incomplete and not safe to rely on. P1 incomplete-preview and UI stale-refresh findings were fixed in synthetic validation; the supplied run passed 335 tests. Legacy chat remains available; live migration and real providers were not used. |
| 1.3.0 | 2026-12-30 | Added owner-only local system and Ollama monitoring snapshots with process-local caching and explicit unavailable states. Synthetic validation does not establish real Windows, hardware or provider behavior. No schema or deployment changes. |
| 1.4.0 | 2026-12-30 | Synchronized README and project design with the source-verified `/api/v1/` route/method inventory and added [REST API v1 documentation](API.md), including owner-session/CSRF flow, idempotency limits, polling/pagination, and known Assistant/Video gaps. Supplied focused results were recorded without rerunning them; the full suite was still running, so no full-suite result is asserted. |

## 23.2 Experiments and findings

Keep experiment results concise and link to larger notes if needed.

| Experiment | Date | Result | Design impact |
|---|---|---|---|
| Local model tool-call comparison | Not run | Pending | Will influence AI-001 / primary model choice. |
| Django mobile dashboard spike | Not run | Pending | Will influence frontend choice. |
| FFmpeg ordered concat | Not run | Pending | Validates first Media milestone. |
| faster-whisper RTX 4060 test | Not run | Pending | Determines transcription model/precision. |
| Resolve Free scripting/interchange spike | Not run | Pending | Determines whether Resolve becomes an integration target. |
| Fixed Remotion/HyperFrames graphics output on target PC | Not run | Pending | Verify the implemented optional intro/outro and output profile. |
| Comparative Remotion vs HyperFrames overlay spike | Not run | Pending | Determines whether to expand beyond the implemented fixed graphics. |

## 23.3 How to update this document

When revising the design:

1. Change only the sections affected by new evidence or decisions.
2. Preserve rejected alternatives and rationale in the ADR log.
3. Update **Status** labels rather than silently converting proposals into commitments.
4. Add an entry to Revision History for meaningful changes.
5. If implementation contradicts the document, mark the document outdated immediately and record which side is authoritative until reconciled.
6. Add experiment evidence before making hardware/performance claims.
7. Mark features **Implemented** only after they exist and have been exercised.
8. When a current external technology is referenced, record the research date because AI/runtime/video tooling changes quickly.

## 23.4 Plans versus implementation

A simple convention for future sections:

```text
[CONFIRMED]   user/project requirement
[PROPOSED]    current recommendation
[RESEARCH]    needs experiment
[IMPLEMENTED] exists in the project
[DEPRECATED]  intentionally no longer used
```

This prevents future ChatGPT revisions from treating a brainstormed feature as completed work.

---

# 24. Illustrative end-to-end workflows

## 24.1 AI recipe request

```mermaid
sequenceDiagram
    participant U as User
    participant UI as Dashboard / AI Chat
    participant A as AI Orchestrator
    participant T as Food Tool
    participant F as Food Service
    participant DB as Database

    U->>UI: "Show my cheapest high-protein chicken meal prep"
    UI->>A: User request
    A->>T: food.compare_meals(filters)
    T->>T: Validate arguments + permission
    T->>F: Query comparison service
    F->>DB: Read recipes/batches/prices/nutrition
    DB-->>F: Structured data
    F-->>T: Ranked metrics
    T-->>A: Structured result
    A-->>UI: Explanation + links to records
    UI-->>U: Result
```

The ranking data is deterministic. The LLM explains it; it does not invent the costs or protein values.

## 24.2 Finance CSV import

```mermaid
sequenceDiagram
    participant U as User
    participant W as Finance UI
    participant J as Job System
    participant X as Import Worker
    participant DB as Database

    U->>W: Upload bank CSV
    W->>W: Validate file type/size
    W->>DB: Create ImportBatch
    W->>J: Enqueue import batch ID
    J->>X: Process batch
    X->>X: Parse + normalise + deduplicate
    X->>DB: Store transactions + import summary
    X->>DB: Update progress/result
    W-->>U: Dashboard shows totals and review items
```

AI categorisation, if used, should happen as a reviewable enrichment step rather than being required to parse basic transactions.

## 24.3 Video compilation request

```mermaid
sequenceDiagram
    participant U as User
    participant UI as Dashboard / AI
    participant A as AI Orchestrator
    participant M as Media Service
    participant J as Job System
    participant V as Video Worker
    participant FS as Media Storage

    U->>UI: "Compile these clips in this order"
    UI->>A: Request + selected asset IDs
    A->>M: create_compilation(asset_ids, order)
    M->>M: Validate assets and paths
    M->>J: Create video job
    J-->>UI: Job ID
    J->>V: Claim job
    V->>FS: Probe input media
    V->>FS: Concat or transcode safely
    V->>J: Progress / stage updates
    UI-->>U: Live progress on phone
    V->>FS: Write final output
    V->>J: Mark succeeded + artifact ID
    UI-->>U: Finished file available
```

The AI is optional here: the same operation should be available through a normal “Create compilation” form.

---

# 25. Research notes and source snapshot

These references support technology observations in this design. They are not endorsements and should be revisited as the project evolves.

- Ollama — Qwen3 8B model page: https://ollama.com/library/qwen3:8b
- Ollama — Qwen 3.5 family: https://ollama.com/library/qwen3.5
- Ollama — Gemma 3 family: https://ollama.com/library/gemma3
- Ollama — gpt-oss 20B: https://ollama.com/library/gpt-oss:20b
- llama.cpp server documentation: https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md
- llama.cpp function calling: https://github.com/ggml-org/llama.cpp/blob/master/docs/function-calling.md
- Model Context Protocol 2026-07-28 tool specification: https://modelcontextprotocol.io/specification/2026-07-28/server/tools
- Django 6.0 Tasks documentation: https://docs.djangoproject.com/en/6.0/ref/tasks/
- Celery broker/backend documentation: https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/
- Docker Compose documentation: https://docs.docker.com/compose/
- Tailscale homelab guidance: https://tailscale.com/use-cases/homelab
- OpenAI Whisper repository: https://github.com/openai/whisper
- faster-whisper repository and benchmark notes: https://github.com/SYSTRAN/faster-whisper
- Remotion renderer documentation: https://www.remotion.dev/docs/renderer
- HyperFrames introduction: https://hyperframes.app/docs/1-startup/1-introduction
- HyperFrames engine documentation: https://hyperframes.app/docs/5-packages/engine
- Blackmagic Design developer resources: https://www.blackmagicdesign.com/developer

---

# 26. Concise initial direction

The best provisional starting direction is:

1. **Django modular monolith as the control plane** for authentication, dashboard, Food/Finance data, AI requests, and job records.
2. **SQLite for the first vertical slices**, while keeping ORM usage portable and defining explicit triggers for migration to PostgreSQL.
3. **Responsive server-rendered web UI with light interactivity**, rather than immediately maintaining a separate SPA.
4. **Ollama as the first local inference runtime**, benchmarked with Qwen3 8B and Qwen 3.5 9B; use a smaller vision model such as Gemma 3 4B only if it wins a real task experiment.
5. **One AI orchestrator with typed tools**, strict validation and approval rules; design the schemas so an MCP adapter can be added later rather than requiring MCP internally from day one.
6. **A common Job abstraction early**, followed by a proper queue/worker architecture before substantial video processing.
7. **FFmpeg/FFprobe as the core video engine**; AI produces structured plans; transcription and generated graphics are separate optional stages.
8. **Tailscale/private access for phone use** instead of public exposure.
9. **Resource-aware GPU scheduling** because the RTX 4060’s 8 GB VRAM is the main shared constraint.

# 27. Most important unresolved architectural decisions

1. SQLite first versus PostgreSQL from the first Dockerised environment.
2. Django templates + light JS/HTMX versus React once the dashboard becomes interactive.
3. Ollama versus llama.cpp as the longer-term local inference runtime.
4. Primary local agent model after project-specific tool-call testing.
5. Simple DB worker versus Django Tasks backend versus Celery/Redis for Phase 4.
6. The point at which MCP provides enough external interoperability to justify maintaining an MCP server.
7. Whether Resolve Free can provide a reliable automation or interchange path on the installed version.
8. Remotion versus HyperFrames versus no separate graphics framework for early video work.
9. When/if the control plane should move from the Windows desktop to an always-on Linux/NAS host.

# 28. First small technical experiments worth trying

1. **Local tool-call bake-off:** Run 15–30 realistic Food/Finance tool scenarios through Qwen3 8B and Qwen 3.5 9B. Record correctness, latency, VRAM, and malformed-call rate.
2. **Minimal vertical slice:** Django page → typed `calculate_meal_metrics` service → local LLM tool call → displayed result. No MCP and no queue yet.
3. **Phone access spike:** Serve the dashboard over the LAN, then test secure access over Tailscale with Django authentication enabled.
4. **Video baseline:** FFprobe 3 sample gaming clips, concatenate compatible clips, deliberately test an incompatible case, and capture machine-readable progress.
5. **Transcription spike:** Transcribe a 10-minute representative gaming clip with two faster-whisper configurations and measure quality/VRAM/time.
6. **Graphics spike:** Build the same 5-second title/lower-third in Remotion and HyperFrames; compare developer experience, render behaviour, and dependency cost.
7. **Resolve spike:** On the installed free edition, verify exactly what scripting/import/interchange operations can be automated before designing any integration.

# 29. Next practical steps toward a working prototype

1. Continue recording accepted architectural decisions in ADRs; the repository and living design document already exist.
2. Completed: add Meal Prep Batch list, creation, and read-only detail using the implemented Food data foundation.
3. Completed: add batch-backed `ConsumptionEntry` creation using the batch yield unit and preserve consumption snapshots.
4. Completed: add simple actual Food purchases and Cost History, keeping purchases separate from estimated Meal Prep and consumption costs.
5. Completed: add one-off Quick Add consumption without requiring a reusable FoodItem.
6. Complete desktop/mobile review of the recipe, batch, purchase, Quick Add, and consumption workflows.
7. Run the documented Phase 0 model and video experiments before selecting AI, queue, or video-framework technologies.
8. Revisit Finance and other modules after the Food workflows answer real ongoing needs.
9. Add only the infrastructure required by the next accepted feature.

The project should remain deliberately boring at its centre — reliable data models, service boundaries, jobs, permissions, logs, and files — so that experimental AI and media capabilities can change rapidly around it without forcing a rewrite of the whole platform.
