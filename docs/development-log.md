# Development Log

### 2026-12-15 — Video Workflow and Target-PC Documentation
**Area:** Video Editor / Documentation

**Summary:**
Documented the observed Video workflow and a pending Windows end-to-end checklist in the [README](../README.md#video-editor-windows-setup-and-manual-check) and [Video design](modules/video-editor-design.md).

**Completed:**

- Code inspected includes per-gameplay pairing, editable/reorderable clips, bounded text/optional vision drafts, explicit auto-approval and captured render snapshots. Pair metadata is a hint, not verified sync; manual editing remains AI-independent. No upload is performed.
- Inspected the subsequently added validated FFmpeg render options: text-free silent arcade cards, video-only fades and vivid color, selected for manual or auto-approved rendering and frozen in snapshots. Remotion and HyperFrames remain unintegrated.
- Documented migration duplicate handling, legacy renders, worker limitations, and the isolated, ephemeral preview. Remotion is not integrated; HyperFrames documentation URLs checked for this work were unverified.

**Testing and verification:**

- Runner reported, from `backend/`: `DJANGO_SECRET_KEY='synthetic-video-validation-key' ../.venv/bin/python manage.py test apps.video_editor apps.assistant --verbosity 2` passed 128 tests, 0 skipped, including generated FFmpeg render/decode and source-preservation checks.
- Runner reported `DJANGO_SECRET_KEY='synthetic-video-validation-key' ../.venv/bin/python manage.py check` passed, and in-memory SQLite `call_command('makemigrations', check=True, dry_run=True)` found no changes. These checks were not independently rerun during documentation editing.
- Video agent subsequently reported 6 focused preset tests passing, including an actual generated FFmpeg render, and 77 Video regression tests passing before the final test addition. Exact commands were not supplied; these results were not independently rerun. The earlier 128-test baseline predates the preset changes and is not a current full-suite result.

**Known issues / deferred work:**

- No real Ollama/Qwen, real recordings, Windows, accessibility or browser review was verified for this session. Timeline playback, mixed audio and graphics renderer integrations remain deferred. The project design's older Video status needs a separate sync.
- A current combined suite after the preset changes remains unverified; rerun checks after the implementation settles.
- The project template still describes frame AI analysis as future work and says every auto-approved draft queued a render, even when no suggestions were returned. These UI statements need a separate code decision.

**Next steps:**

- Follow the Windows checklist with a capable local model and owned or generated media; inspect jobs, output, error recovery and sync. Reconcile cross-domain documentation after the implementation settles.

**Git status:**

- Runner reported a dirty worktree with 17 tracked unstaged files, extensive untracked files and no staged files before these documentation edits; some changes predated this session. Fresh status/diffs were unavailable here. No staging, commit or push was performed during this documentation work.

---

### 2026-12-11 — Initial Local Ollama Video Draft
**Area:** Video Editor / AI Drafting

- Added a queued Ollama draft using existing source-timed gameplay and synced facecam transcript/audio evidence. The model receives no executable tools, media files, or frames; missing context is surfaced and oversized requests fail explicitly.
- Added loopback-only requests with schema-constrained output, validation, persistent suggestions, and individual user acceptance before any clip is added. Drafting does not render automatically.
- Added migration `video_editor.0005` and fake-provider tests. Ollama remains blocked on the Mac; real-model verification is pending on Windows.
- Applied the migration locally; all 214 Django tests, migration checks, and system checks passed. Verified the draft controls load without invoking Ollama.
- Gameplay/facecam audio mixing, additional sound tracks, timeline preview, reordering, and graphics remain separate work.

---

### 2026-12-11 — Local Audio Cues
**Area:** Video Editor / Media Analysis

- Added queued, local FFmpeg audio analysis with adjustable loud sample-peak and quiet RMS thresholds; adjacent one-second windows are merged into source-timed cues.
- Persisted results for project-page review and future planning; failed reanalysis preserves previous results. Analysis fails explicitly if it would exceed 10,000 cues.
- Added migration `video_editor.0004` and focused tests, including synthetic audio decoded by FFmpeg. These signals do not select or edit highlights automatically.
- Applied the migration locally and analyzed the supplied gameplay recording: the default thresholds detected two quiet sections and no loud peaks. The full Django suite passed (203 tests); migration and system checks passed.

---

### 2026-12-11 — Local Source-Frame Extraction
**Area:** Video Editor / Media Analysis

- Added queued FFmpeg extraction of source frames at configurable whole-second intervals, defaulting to 10 seconds and limited to 200 frames per recording.
- Added an in-app gallery with approximate source timestamps and project-scoped image access. A successful extraction replaces the prior set; failure preserves it.
- Added migration `video_editor.0003` and focused tests, including extraction from a synthetic video using FFmpeg.
- Applied the migration locally and extracted 14 frames from the supplied gameplay sample. The full Django suite passed (195 tests); migration and system checks passed.
- At that point frame analysis by AI, audio cues, and model integration remained future work.

---

### 2026-12-11 — Local Video Transcription and SRT
**Area:** Video Editor / Transcription

- Added optional faster-whisper CPU transcription jobs, persisted source-timed transcript segments, and SRT downloads.
- Transcription uses an explicitly downloaded local model and does not upload recordings. The default `tiny` model is for testing; output requires review.
- Added migration `video_editor.0002` and tests for queueing, failure preservation, source validation, and SRT timing.
- The two supplied sample recordings were copied into a separate local project. The local tiny model completed both jobs (camera: 3 segments; gameplay: 14 segments).
- The first camera attempt failed because PyAV 19 removed a required argument; `requirements-transcription.txt` now constrains PyAV below 19 and the retry succeeded.
- Captions remain timed to the source recording, not the edited output. At that point Whisper benchmarking on the normal PC, audio cues, frame extraction, AI drafting, and graphics integrations remained deferred.

---

### 2026-12-11 — Offline Video Edit-Plan Foundation
**Area:** Video Editor / Planning

**Summary:**
Added a model-free foundation for the future gameplay draft workflow without changing the existing manual editor or FFmpeg rendering path.

**Completed:**

- Added the approved Video Editor design and milestone plan.
- Added immutable transcript, edit-plan, suggestion, and preset contracts with source-range and preset-parameter validation.
- Added deterministic synthetic transcript/planner providers and a clearly labelled demo path gated by `VIDEO_EDITOR_STUB_MODE` and Django debug mode.
- Added the ability to review a synthetic suggestion and add its timestamp range as a regular manual clip.
- Documented that catalog presets are not rendered yet; real Whisper/Ollama providers, persistent plans, Remotion, HyperFrames, and `yt-dlp` remain later work.

**Verification:**

- `manage.py test` — 184 tests passed.
- `manage.py makemigrations --check --dry-run` — no changes detected.
- `manage.py check` — no issues.
- Applied existing migrations to a fresh ignored local SQLite database and smoke-tested `/` and `/video/` — both returned HTTP 200.

**Limitations:**

- Stub text and suggestions are synthetic and do not analyze media.
- Edit plans and transcript segments are not persisted; accepted suggestions become ordinary `VideoClip` records.
- No migration was needed. No model or renderer integrations were added.
- The live server was stopped after smoke testing. No commit was created.

---

### 2026-11-16 — Video Editor Milestone 1: Local Media and Basic Cutting
**Area:** Video Editor / Media Processing

**Summary:**
Added the first deterministic Video Editor workflow to the existing Django modular monolith. This milestone deliberately does not use an LLM; media inspection and rendering are handled by FFprobe and FFmpeg.

**Completed:**

- Added the `apps.video_editor` Django app with project, media asset, clip, and background job models.
- Added project creation and project dashboard pages, plus navigation from the platform home page.
- Added a local inbox workflow. Supported recordings are copied into project storage, SHA-256 verified, and probed for duration, resolution, frame rate, and codecs. Original recordings are left untouched.
- Added manual facecam synchronisation in milliseconds, with positive offsets meaning the facecam starts later than gameplay.
- Added timestamp-based clip selection, inclusion/exclusion, and removal from the edit.
- Added a database-backed render queue and `run_video_worker` management command so long FFmpeg operations do not run inside web requests.
- Added FFmpeg rendering to 1920×1080 H.264/AAC MP4, normalising frame rate and audio; an imported facecam is overlaid in the lower-right corner.
- Added focused tests for project routes, sync settings, clip validation, job enqueueing, and safe media import.

**Technical decisions:**

- Store large media files on disk and only metadata/relative paths in SQLite.
- Copy source files into project storage; never edit or delete the originals.
- Use a local inbox rather than browser uploads for large recordings.
- Keep the first render workflow deterministic and independent of Ollama.
- Use a single polling worker initially; defer Celery/Redis and a shared job framework until there is a demonstrated need.

**Known issues / deferred work:**

- The current UI selects clips by entering timestamps; playback preview, waveform/timeline editing, drag-to-reorder, and automatic refresh are not included.
- The current renderer uses a fixed 1920×1080, 30 FPS output and a fixed facecam overlay position/size.
- The worker is intended to run as one local process; recovery of jobs left in `running` after a forced shutdown is not yet implemented.
- AI highlight detection, transcription, scene/audio analysis, transitions, sound effects, and subtitle generation are later milestones.
- Full Django tests and migration checks still need to be run in the user's Windows virtual environment with the project's pinned Django version.

**Next steps:**

- Install/verify FFmpeg and FFprobe on the Windows PC.
- Apply the migration, run the focused Video Editor tests, and test a short gameplay + facecam sample end to end.
- Add preview support and improve clip ordering only after the basic render is verified.

**Git status:**

- Implementation files prepared locally; no commit created.

---


This is the chronological record of meaningful development work on the Personal AI Homelab Platform. Entries are newest first. Design documents describe intended requirements and rationale; this log records work actually performed and verification evidence.

## 2026-10-26 — Quick Add Meals

**Area:** Food / Consumption

**Summary:**
Added a one-off Quick Add path for logging food without first creating a reusable FoodItem.

**Completed:**


**Technical decisions:**


**Testing and verification:**

- `git diff --check` passed. No browser or desktop/mobile review was performed.
- `showmigrations food` reports 0001-0004 applied and 0005 unapplied; no migration was applied during this slice.

**Known issues / deferred work:**


**Next steps:**


**Git status:**

- Implementation and documentation edits are uncommitted; no staging, commit, or push was performed.

## 2026-10-25 — Food Purchase and Cost History

**Area:** Food / Purchase and Cost History

**Summary:**
Added a minimal actual Food purchase record and a Cost History view that keeps purchases distinct from estimated Meal Prep and consumption costs.

**Completed:**

- Added `FoodPurchase` with description, purchase timestamp, actual amount/currency, and optional FoodItem, quantity/unit, and source.
- Added purchase creation and a local-date Cost History timeline with distinct PURCHASE, MEAL PREP, CONSUMPTION, and ATE FROM BATCH events.
- Today now shows actual purchase totals separately from estimated consumed cost, grouped by currency.
- Added focused model/form/service, event-classification, date-filter, Today separation, and no-double-counting tests.

**Technical decisions:**

- `PriceObservation` remains catalogue pricing, not proof of purchase. Saving a purchase creates no consumption entry; consuming food or creating/eating a Batch creates no purchase record.
- Meal Prep and consumption values remain estimated snapshot events. They never add to actual purchase spending, and currencies are not converted or combined.
- Migration `0004_foodpurchase` is additive. It was not applied during this implementation.

**Testing and verification:**

- `python manage.py check` passed.
- `python manage.py makemigrations --check --dry-run` reported no changes.
- `python manage.py test apps.food` passed: 116 tests.
- `python manage.py test apps.core apps.food` passed: 118 tests.
- `git diff --check` passed.
- `showmigrations food` reported migrations 0001–0003 applied and 0004 unapplied.
- Full browser and desktop/mobile review were not performed.

**Known issues / deferred work:**

- Receipt grouping/imports, bank/Finance accounting, budgets, purchase-to-inventory links, stock depletion, quick-add meals, cumulative Batch availability, portions/conversions, AI/API work, and final MVP polish remain deferred.

**Next steps:**

- Continue Food MVP polish and later evaluate the deferred Finance and inventory boundaries separately.

**Git status:**

- Implementation and documentation changes are uncommitted; no staging, commit, or push was performed.

## 2026-10-25 — Meal Prep Batch UI and Consumption

**Area:** Food / Meal Prep UI

**Summary:**
Added server-rendered Meal Prep Batch creation and historical detail, then connected saved batches to the unified consumption log.

**Completed:**

- Added a batch list; creation from the Recipe detail action or directly; Recipe selection and an explicit “Load planned ingredients” POST action; editable actual rows; and a read-only detail page.
- Add/remove ingredient rows use server-rendered POST round-trips without JavaScript. Existing PriceObservation selection rules apply; blank rows are ignored and at least one active ingredient is required.
- Only final submission calls transactional `create_meal_prep_batch()`, which owns validation and snapshots. Read-only detail calls `calculate_batch_totals()` over stored snapshots and shows totals/completeness.
- Added batch navigation and focused form/workflow coverage for price policy, units, invalid-value retention, mixed-currency rejection, Recipe prefill, row actions, and snapshot stability.
- Added a “Log as eaten” flow from batch detail. It records an amount, timestamp, and optional meal category in `ConsumptionEntry`, then redirects to the local-date Food Today view.
- Batch consumption scales saved ingredient nutrition/cost snapshots by consumed amount relative to batch yield. Unknown components remain unknown; known costs retain their currency and unlike currencies are not combined.
- Added nullable batch provenance to `ConsumptionEntry`, source constraints, and migration compatibility coverage for existing entries.

**Technical decisions:**

- Recipe planned rows can be copied into editable actual rows; selecting a Recipe alone does not persist ingredient rows. Interim POST actions only rebuild the form; final creation is the persistence boundary.
- Price input selects existing observations; nutrition, cost, and provenance snapshots remain owned by `create_meal_prep_batch()`.
- Completed batches are read-only and historical totals use stored snapshots. This UI slice made no schema changes or dependency additions.
- New entries require exactly one source through model/service validation; database constraints reject two simultaneous sources but do not independently enforce source presence. Batch-backed entries cannot reference a price observation.
- Deleting a batch nulls its optional foreign key without erasing the entry's source name or nutrition/cost snapshots. Batch-backed entries cannot be recalculated from catalogue values, including after that link is cleared.
- Each consumed amount is limited to the batch yield, but cumulative consumption across entries is not capped and remaining availability is not tracked.

**Testing and verification:**

- User-reported implementation-run results, not rerun during this documentation sync: `python manage.py check` passed; `python manage.py makemigrations --check --dry-run` reported no changes; Food tests passed (105); Core + Food tests passed (107); `git diff --check` passed; and the migration compatibility test passed.
- User-reported calculation check passed: consuming 300 g from a 1,200 g batch with 2,400 kcal snapshots produced 600 kcal.
- User reported migrations 0001-0003 all unapplied in the development database and none applied. No migration was applied during this documentation sync.
- Checks rerun during this documentation sync: none. Command execution was unavailable, so `git diff --check`, `git diff --cached --check`, `python manage.py check`, and `python manage.py makemigrations --check --dry-run` could not be rerun.
- Browser smoke covered only the batch list and one-row create form. Broader browser-flow checks and desktop/mobile review remain outstanding.

**Known issues / deferred work:**

- Basic purchase history, quick-add meals, cumulative batch availability/inventory, portions/count units/conversions, batch editing/recalculation, AI/API work, and manual snapshot overrides remain deferred.
- Final MVP polish and full desktop/mobile review remain outstanding; the reported browser smoke did not cover the batch-consumption flow.

**Next steps:**

- Continue with prioritized Food MVP polish and deferred purchase-history, quick-add, availability, and responsive-review work.

**Git status:**

- No staging, commit, or push was performed during this documentation sync. Fresh `git status` and staged/unstaged diffs could not be queried in this session.

### 2026-10-25 — Recipe Management UI
**Area:** Food / Recipe UI

**Summary:**
Added server-rendered Recipe management and planned ingredient workflows on top of the existing Food data foundation.

**Completed:**

- Added Recipe list, metadata create/edit, detail, and planned ingredient create/edit/POST-only removal routes and pages, plus a Recipes link in Food navigation.
- Recipe detail calls the existing estimate service. Estimates use current FoodItem and PriceObservation values, show completeness independently for calories, protein, carbohydrates, fat, and cost, and do not present incomplete subtotals as complete totals.
- Added server-rendered price choices using the existing zero/one/multiple observation policy, Recipe-parent scoping for ingredient updates/removal, and friendly handling when catalogue edits make a stored ingredient selection invalid.
- Added focused Recipe UI tests for list/detail, create/edit, ingredient CRUD and validation, price policy, live estimate updates, missing data, mixed currencies, stale catalogue data, and absence of batch/consumption side effects.

**Technical decisions:**

- Recipe estimates remain dynamic; editing Recipe metadata or planned ingredients does not create batch snapshots.
- Views delegate nutrition and cost calculations to `calculate_recipe_estimate()`.
- RecipeIngredient removal is POST-only and lookup is constrained to its parent Recipe.
- No schema changes or migration were needed.

**Testing and verification:**

- Reported for the Recipe UI implementation: `python manage.py check` passed; `python manage.py makemigrations --check --dry-run` reported no changes; `python manage.py test apps.food` passed with 72 tests; the full Django suite passed with 74 tests; and `git diff --check` passed.
- These implementation checks were not rerun during this documentation-sync pass.

**Known issues / deferred work:**

- Meal Prep Batch forms, views, templates, browser-based batch creation, and batch-backed `ConsumptionEntry` remain future work.
- Count-based portions, servings, unit conversion, inventory, purchase accounting, arbitrary nutrition/cost overrides, AI, and APIs remain deferred.

### 2026-10-25 — Recipe and Meal-Prep Data Foundation
**Area:** Food / Data Layer

**Summary:**
Added the first Recipe and meal-prep batch data foundation to the existing Food Django app. Recipe estimates remain dynamic; cooked batch ingredient values are historical snapshots.

**Completed:**

- Added `Recipe` and `RecipeIngredient` for reusable plans using existing `FoodItem` records.
- Added `MealPrepBatch` and `BatchIngredient` for actual cooking events, positive gram/millilitre yield, actual ingredient inputs, and copied nutrition/cost/currency/name/provenance snapshots.
- Added dynamic recipe estimates, batch total aggregation from snapshots only, shared price-selection behavior, independent nutrient/cost completeness, and rejection of mixed known-cost currencies.
- Added transactional batch creation with explicit model validation. Recipe deletion preserves batches; deleting FoodItems or price observations nulls batch references while preserving snapshots; recipe ingredient FoodItem references are protected.
- Changed `backend/apps/food/models.py` and `backend/apps/food/services/calculations.py`; added `backend/apps/food/services/meal_prep.py`; extended `backend/apps/food/tests.py`.
- Added additive migration `backend/apps/food/migrations/0002_recipe_mealprepbatch_recipeingredient_and_more.py` and focused model, calculation, and service coverage in `backend/apps/food/tests.py`.
- Added short code docstrings/comments at the estimate, snapshot, completeness, currency, and transactional-validation boundaries.

**Technical decisions:**

- `FoodItem` remains the shared ingredient/product catalogue; Recipe estimates use current catalogue values.
- BatchIngredient snapshots, not current catalogue or Recipe records, are the source for historical batch totals.
- Missing values remain nullable and mark their corresponding totals incomplete. Known subtotals do not imply complete totals.
- Batch creation validates with `full_clean()` because model `save()` does not call it, and the transaction prevents partial batches.
- The batch service accepts actual input rows and an optional Recipe association; it does not yet copy RecipeIngredient rows automatically.

**Testing and verification:**

- `python manage.py check` passed.
- `python manage.py makemigrations --check --dry-run` reported no changes.
- `python manage.py test apps.food` passed: 57 tests.
- `python manage.py test` passed: 59 tests.
- `git diff --check` passed.
- The migration was not applied to the development database.

**Known issues / deferred work:**

- No recipe/batch forms, views, URLs, templates, or user-facing workflows were added.
- `ConsumptionEntry` does not yet reference batches; yield-based batch consumption remains future work.
- Count-based portions, conversions, inventory, purchase accounting, arbitrary nutrition/cost overrides, AI, and infrastructure remain deferred.

**Git status:**

- Implementation paths were already staged when documentation synchronization began. No staging, commit, or push was performed during this work; documentation and comment updates remain unstaged.

### 2026-10-11 — Phase 4 Food Verification and User Experience
**Area:** Food / Core UI

**Summary:**
Completed the Food module verification and usability pass before recipes and meal preparation.

**Completed:**

- Made Food Today the main Food landing page at `/food/`.
- Added named-route navigation between Today, Log Food, Food Catalogue, and Consumption History.
- Moved the catalogue to `/food/catalogue/` and changed the central dashboard Food link to use the named Today route.
- Added shared Food navigation, contextual actions, empty-state guidance, responsive styling, and explanatory help text.
- Clarified Ingredient versus Product terminology, including supermarket, workplace canteen, restaurant, takeaway, and ready-meal products.
- Documented outside-meal support and the current grams/millilitres limitation.
- Updated [food-design.md](modules/food-design.md) and [food-mvp-plan-1.md](modules/food-mvp-plan-1.md).

**Technical decisions:**

- No schema change was needed for outside meals: they can currently be represented as `Product` records with optional brand/source, estimated nutrition, and price observations.
- Serving, count, density, and portion conversions remain deferred.
- Global navigation remains focused on the Homelab and Food entry point; Food-specific navigation is local to Food pages.

**Testing and verification:**

- Django system check passed.
- Migration consistency check reported no changes.
- Focused Food tests passed: 36 tests.
- Full Django test suite passed: 38 tests.
- Live HTTP smoke checks returned `200` for `/`, `/food/`, `/food/catalogue/`, `/food/today/`, `/food/log/`, and `/food/history/`.
- Static diagnostics and `git diff --check` passed.
- Screenshot-based visual inspection was not independently performed; manual desktop/mobile review remains pending.

**Known issues / deferred work:**

- Recipes, meal preparation, daily targets, AI/MCP, imports, OCR, advanced analytics, and serving/density conversions remain deferred.

**Next steps:**

- Review the UI manually at desktop and narrow/mobile widths.
- Design the recipe foundation before implementing meal-prep batches.

**Git status:**

- Commit `18e7b9b` (`master`, `origin/master`): Phase 4 navigation, contextual help, and responsive design improvements.
- Worktree was clean at the time of inspection.

### 2026-10-11 — Phase 3 Food Consumption Logging
**Area:** Food

**Summary:**
Implemented service-backed consumption logging, historical correction rules, Today summaries, and consumption history.

**Completed:**

- Added application services for consumption creation, metadata-only updates, explicit recalculation, date filtering, and daily summaries.
- Wired snapshot creation through the existing `calculate_consumption` service.
- Added logging, Today, history, edit, and POST-only deletion workflows.
- Applied the multiple-price policy: one observation is auto-selected, multiple require explicit selection, and no observation leaves cost unknown.
- Preserved historical snapshots when catalogue data changes.

**Technical decisions:**

- Date and meal-category edits do not recalculate snapshots.
- Food, quantity, unit, or price changes require deliberate recalculation confirmation.
- Per-nutrient completeness flags prevent unknown values from being displayed as zero totals.
- Reporting uses the configured `Europe/Dublin` timezone.

**Testing and verification:**

- Focused Food tests passed: 34 tests.
- Full Django test suite passed: 36 tests.
- Django check and migration consistency checks passed.
- Live HTTP smoke checks returned `200` for the homepage, Food catalogue, Today, logging, and history pages.

**Known issues / deferred work:**

- Daily targets, recipes, meal preparation, serving conversions, AI/MCP, imports, OCR, and advanced analytics remain deferred.

**Next steps:**

- Verify the workflow manually in desktop and mobile browsers.
- Improve navigation and user guidance before designing recipes.

**Git status:**

- Commit `0847465`: consumption logging and daily summary features.

### 2026-10-11 — Phase 2 Food Catalogue Management
**Area:** Food

**Summary:**
Implemented the server-rendered Food catalogue and price management workflow.

**Completed:**

- Added FoodItem and PriceObservation ModelForms.
- Added catalogue listing, name/brand search, create/edit pages, FoodItem detail, and price-history pages.
- Added nutrition and package-unit validation, optional unknown nutrition, success messages, and responsive shared styling.
- Updated the database-backed route test to use `TestCase`.

**Testing and verification:**

- Focused Food tests passed: 22 tests.
- Full Django test suite passed: 24 tests.
- Django check and migration consistency checks passed.
- Live smoke checks returned `200` for `/`, `/food/`, and `/food/new/`.

**Known issues / deferred work:**

- Consumption logging and automatic snapshot creation were not yet implemented at this point.
- Recipes, meal preparation, AI, imports, OCR, and infrastructure remained deferred.

**Next steps:**

- Implement service-backed consumption logging and Today summaries.

**Git status:**

- Commit `cebf400`: Food catalogue management with item creation, editing, and price observations.

### 2026-10-11 — Phase 1 Food Models and Calculations
**Area:** Food / Data Layer

**Summary:**
Implemented the initial Food persistence and reusable calculation foundation.

**Completed:**

- Added `FoodItem`, `PriceObservation`, and `ConsumptionEntry` models.
- Added the initial Food migration.
- Added Decimal nutrition scaling, proportional allocated-cost calculation, and timezone-aware daily aggregation services.
- Added explicit nutrition/cost snapshot fields and validation for unknown values, incompatible units, and invalid quantities.
- Set the reporting timezone to `Europe/Dublin`.

**Technical decisions:**

- Use a unified FoodItem with ingredient/product type for the first slice.
- Store current nutrition directly on FoodItem and historical values on ConsumptionEntry.
- Support grams and millilitres only; defer density, count, and serving conversions.
- Treat allocated consumed cost separately from grocery expenditure.

**Testing and verification:**

- Focused Food tests passed: 12 tests after migration creation.
- Full Django test suite passed: 16 tests.
- Django checks, migration checks, and diagnostics passed.

**Known issues / deferred work:**

- The calculation helper initially did not persist snapshots automatically; that was intentionally completed in Phase 3 through application services.
- Catalogue UI, consumption UI, recipes, meal preparation, and AI remained deferred.

**Next steps:**

- Build the Food catalogue workflow.

**Git status:**

- Commit `29c8ca0`: Food models and calculation services.

### 2026-10-11 — Food Design and Implementation Planning
**Area:** Food / Product Planning

**Summary:**
Completed the Food discovery process and documented the approved starting design and Basic Food Tracking implementation plan.

**Completed:**

- Defined unified consumption logging, nutrition/cost snapshots, ingredient/product concepts, recipes, meal preparation, provenance, and future AI tool boundaries.
- Recorded unresolved questions around grocery expenditure, serving/density conversions, meal preparation priority, and future reporting.
- Created the phased plan for models/calculations, catalogue management, consumption logging, and verification.

**Technical decisions:**

- AI should call validated application services rather than issue SQL.
- Core functionality remains deterministic and useful without AI.
- SQLite and the existing Django modular-monolith approach remain the initial platform direction.

**Known issues / deferred work:**

- This entry records planning and documentation, not implementation of the planned features.

**Next steps:**

- Implement Phase 1 only, with tests and migration verification.

**Git status:**

- Commits `03d295e` and `059aa43`: Food design documentation and initial milestone plan.

### 2026-10-11 — Django Foundation and Copilot Workflow
**Area:** Core / Developer Workflow

**Summary:**
Established the Django project foundation and reusable Copilot planning workflow.

**Completed:**

- Created the Django project under `backend/` with `config` settings and SQLite.
- Added `core` and `food` Django apps, dashboard placeholder, Food placeholder, templates, and initial route tests.
- Added project README and `.gitignore` documentation.
- Added project-wide Copilot instructions, the Product Discovery agent, `grill-me`, and `implement-milestone` skills.
- Defined the platform as local-first, modular, AI-enhanced, and incremental.

**Testing and verification:**

- Django foundation checks, migrations, and initial route tests were executed successfully according to the project setup record.
- Later milestone work independently verified the existing Core and Food routes.

**Known issues / deferred work:**

- The development server is a local development server only.
- Food functionality initially consisted of placeholders and was expanded by later entries.

**Next steps:**

- Continue milestone-based development with approved plans and explicit verification.

**Git status:**

- Commits `d505d70`, `5f9175f`, and `7d2dbba` cover the Django foundation, Copilot workflow setup, and initial project design.
