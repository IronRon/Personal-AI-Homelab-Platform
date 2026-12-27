# Personal AI Homelab --- UI Design Specification

**Status:** Initial visual direction\
**Scope:** Desktop-first platform shell and command-centre dashboard,
with principles reusable across all modules.

## 1. Product and design intent

The Personal AI Homelab should feel like a personal intelligence and
operations system: a capable, futuristic workspace bringing together
local AI, video production, food, finance, devices and system
operations.

The interface should feel distinctive and cinematic without becoming a
movie prop. It must remain practical, readable, fast to navigate and
useful during extended sessions.

### Core principles

1.  Purpose before decoration: every panel, chart, animation and status
    indicator must communicate useful information or support an action.
2.  Desktop-first and full-width: use the available viewport
    intelligently; avoid a narrow centred column when information
    benefits from a wide layout.
3.  Clear hierarchy: current system state and important actions should
    be immediately visible.
4.  Cinematic but controlled motion: use depth, directional movement and
    holographic effects to reinforce navigation or state changes, not
    distract.
5.  Consistent system, distinct modules: share navigation, tokens,
    spacing, typography, components and status semantics.
6.  Real data only: never invent telemetry, progress, forecasts or
    activity.
7.  Responsive by design: adapt to smaller windows, tablets and foldable
    screens.

## 2. Visual identity

### Inspiration

-   **Black Clover / anti-magic atmosphere:** dark, dramatic, angular
    silhouettes, grimoire-like framing, sharp accents, mysterious
    geometric motifs and an energetic red-black identity. Use broad
    visual inspiration only; do not reproduce characters, logos, artwork
    or protected symbols.
-   **JARVIS / advanced technical interfaces:** concentric rings, radial
    gauges, orbital paths, technical connectors, data labels, fine
    grids, layered panels and precise visualisation.
-   **Premium SaaS usability:** strong hierarchy, disciplined spacing,
    readable typography, predictable navigation, consistent components
    and accessibility.

Avoid generic neon cyberpunk styling, indiscriminate glow, excessive
glassmorphism, random hexagons, fake scan lines and dense unreadable
microtext.

### Mood

Dark, sophisticated, technical and atmospheric. Confident rather than
noisy. Angular and energetic in selected details, calm and orderly in
the content layout. Red is the main identity accent, not a universal
status colour.

### Initial colour tokens

  Token                  Value                       Use
  ---------------------- --------------------------- ----------------------------
  `--ui-bg`              `#08090D`                   Main background
  `--ui-bg-raised`       `#0E1118`                   Raised page regions
  `--ui-panel`           `#11151D`                   Standard panels
  `--ui-panel-raised`    `#171C26`                   Elevated panels
  `--ui-border`          `#29303B`                   Subtle borders
  `--ui-border-strong`   `#414B59`                   Emphasised boundaries
  `--ui-text`            `#F2F4F7`                   Primary text
  `--ui-text-muted`      `#A0A9B6`                   Secondary text
  `--ui-text-subtle`     `#737E8C`                   Metadata
  `--ui-accent`          `#E6323B`                   Primary anti-magic red
  `--ui-accent-bright`   `#FF4B55`                   Active highlights
  `--ui-accent-deep`     `#761D2A`                   Deep red surfaces
  `--ui-accent-glow`     `rgba(230, 50, 59, 0.22)`   Restrained glow
  `--ui-secondary`       `#8D72D8`                   Optional violet series
  `--ui-info`            `#64B9E8`                   Informational states
  `--ui-success`         `#35C58A`                   Healthy / online / success
  `--ui-warning`         `#E8AC48`                   Warning / degraded
  `--ui-danger`          `#F0525C`                   Error / critical

Use semantic tokens rather than hard-coded component colours. Red is for
identity, active selection and critical states only when contextually
appropriate. Green means healthy/online/success, amber means
warning/degraded and red means error/critical. Never communicate status
by colour alone. Gradients and glow must be subtle and purposeful.

## 3. Shape language and surfaces

Create three compatible shape families:

### Grimoire / anti-magic geometry

Use angular cuts, tapered lines, asymmetry, layered borders, original
geometric emblems and ornamental line work for selected headers,
dividers, active navigation markers and featured panels.

### Technical HUD geometry

Use concentric rings, radial gauges, segmented arcs, orbital paths,
directional arrows, data-flow connectors and fine grid lines for real
telemetry, progress and meaningful system relationships.

### SaaS component structure

Use consistent cards, tables, forms, menus, tabs and panels. Angular
accents decorate a predictable component system; do not make every
component a different shape.

Prefer one subtle border and a restrained highlight over multiple bright
outlines. Reserve stronger glow for active, selected, focused, running
or critical states. Maintain visible keyboard focus.

## 4. Typography

Suggested system: - **Manrope:** primary interface and body text. -
**Rajdhani:** selected technical headings and large metrics. -
**JetBrains Mono:** IDs, logs, timestamps and technical metadata.

Use sensible fallbacks. Body text must remain comfortable to read. Do
not use uppercase microtext for every label. Use tabular numerals for
changing metrics and aligned numeric columns. Keep logs and IDs
monospace, but descriptions in the primary interface font.

## 5. Application shell and desktop layout

The desktop shell should use the available viewport width and height.

Recommended structure: - Persistent left navigation rail/sidebar. - Top
command bar with global search/command entry, system-wide status,
notifications and settings/profile access. - Main content canvas
occupying the remaining width. - Optional contextual detail drawer where
it provides value.

Initial modules: Overview / Command Centre, Assistant, Video Studio,
Food, Finance, Devices, Systems / Diagnostics and Settings. Preserve
existing route names and product terminology.

Wide desktop should support multi-column dashboards. Standard laptops
should wrap or stack lower-priority panels. Narrow windows and tablets
should collapse navigation and reflow panels. Foldable/mobile layouts
should prioritise glanceable information and touch-friendly controls.
Avoid horizontal overflow and miniature desktop layouts.

## 6. Command Centre dashboard

The first redesign target is the main Overview / Command Centre.

### Information hierarchy

1.  Global platform and service state.
2.  CPU, GPU, memory and storage where metrics are available.
3.  Active jobs, especially the current video run.
4.  Recent worker, job, model and system events.
5.  Performance trends.
6.  Connected services such as Django, Ollama, worker processes and
    devices, based on actual health checks.

### Suggested desktop composition

-   Top: page heading, concise summary and global status.
-   First row: resource/status cards.
-   Main feature area: wide active video pipeline card, with recent
    activity beside it.
-   Lower area: system performance charts, Ollama inference latency,
    connected-service topology and other useful summaries.
-   Additional sections may continue below the fold. Do not compress
    everything into a narrow column.

### Active job card

Show only available data: project/run name, state, current phase, phase
sequence, meaningful progress, elapsed time, reliable remaining-time
estimate and controls supported by the existing backend. Do not invent
progress or estimates.

### Activity feed

Show event type, severity, timestamp and concise description. Group
related lifecycle events. Avoid long UUIDs as primary content; provide
copy/detail affordances. Link to run details where routes exist.
Paginate or limit the feed.

### Charts

Potential charts include CPU/GPU/memory utilisation, Ollama request
latency and outcomes, job duration and success/failure trends, queue
depth and worker activity, and historical storage use.

Axes, units, labels, legends and time ranges must be clear. Use
consistent series colours. Provide loading, stale, empty and error
states. Do not fabricate historical data. If historical metrics are not
captured, label them unavailable or identify the backend work required.

### Connected services

A topology view may show real dependencies and connection states.
Animate lines only where they represent genuine connections or data
flow. Provide a text-based status alternative.

## 7. Motion, depth and cinematic effects

The desired direction is visually intense and cinematic, including
future holographic and 3D effects.

Explore: - Panels entering from sides or above during page
transitions. - Layered reveals of dashboard sections. - Depth shifts and
subtle perspective on selected hero panels. - Radial rings drawing into
place on initial display. - Directional data-flow lines for genuine
service connections. - Animated job progress. - Restrained red energy
traces around active elements. - Smooth chart updates. - Contextual
drawers sliding in and out.

Motion must communicate hierarchy, direction, state or cause and effect.
Routine polling must not replay cinematic entrances. Avoid flashing,
rapid pulsing, excessive parallax and distracting particles. Keep
controls stable during transitions. Respect reduced-motion settings.
Prefer transform and opacity where practical. Consider performance on
mobile GPUs.

3D is a future enhancement, not a prerequisite. Evaluate performance,
accessibility, maintainability and fallback behaviour before adding a 3D
library. The dashboard must remain useful when 3D is disabled.

## 8. Interaction and usability

All interactive elements need clear hover, focus, active, disabled,
loading and error states. Support keyboard navigation and visible focus.
Do not rely on hover-only information. Use tooltips for secondary
detail, not essential instructions. Confirm destructive actions. Make
background-job states understandable. Prefer inline details or
contextual drawers over unnecessary modals. Make status and chart
information accessible where practical.

## 9. Technical constraints

-   Inspect existing Django templates, static assets, routes, APIs and
    component patterns before changes.
-   Preserve routes, permissions, CSRF behaviour, forms, polling, data
    bindings and backend contracts.
-   Do not rewrite backend functionality as part of a visual redesign
    unless separately approved.
-   Do not introduce a frontend framework or large animation/chart
    dependency without explaining the benefit and cost.
-   Prefer reusable CSS tokens and components over duplicated
    page-specific styling.
-   Keep JavaScript modular; avoid unnecessary polling or animation
    work.
-   Do not hard-code fake metrics or sample events into production
    templates.
-   Preserve superuser-only access and existing authorisation rules.
-   Test desktop and narrow viewport layouts, browser console, Django
    checks and relevant tests.

## 10. First implementation milestone

Limit the first implementation to **one page/layout: the main
Diagnostics System / Command Centre overview**. Confirm the exact
existing route and template before editing.

1.  Inspect the page and identify actual available data.
2.  Propose a page layout and component breakdown.
3.  Map each widget to a real data source.
4.  Implement only the shared shell styling needed by that page.
5.  Add responsive behaviour and deliberate motion.
6.  Validate existing diagnostics functionality and permissions.
7.  Capture screenshots at wide desktop and laptop widths for review.

Do not redesign every module in this milestone. Do not invent backend
metrics. Do not commit or push unless explicitly asked.

## 11. Acceptance criteria

-   Uses desktop width effectively and no longer appears squeezed into a
    narrow central column.
-   Clearly dark, red-accented, angular and technical without becoming
    noisy.
-   System state and active work are immediately understandable.
-   Typography, spacing, panels and charts are consistent.
-   Every metric and event is backed by real data or labelled
    unavailable.
-   Motion is intentional and does not interfere with reading or
    interaction.
-   Works at wide desktop and ordinary laptop widths.
-   Existing functionality, permissions, routes and tests continue to
    work.

**Design north star:** a cinematic personal intelligence command centre,
with the atmosphere of dark anti-magic, the precision of a holographic
technical interface, and the clarity of a premium professional product.

## 12. Implementation status and revision note — 2026-12-25

### Diagnostics Command Centre visual milestone

- **Implemented:** The diagnostics-only shell and overview received a visual redesign in the [overview template](../backend/templates/core/diagnostics_system.html). The shared diagnostics presentation is defined in the [base template](../backend/templates/core/diagnostics_base.html); the [run detail template](../backend/templates/core/diagnostics_run.html) inherits it, while the overview-specific styling is scoped to the overview.
- **Scope boundary:** This was visual-only: no backend or data-contract changes, dependencies, migrations, or invented telemetry. The overview does not provide resource metrics, a live active run, or service topology; these remain undelivered and require real data and separately approved scope.
- **Validation reported by tester:** 21 Django tests passed across [core diagnostic view tests](../backend/apps/core/test_diagnostic_views.py) and [video-editor monitoring tests](../backend/apps/video_editor/test_monitoring.py), and the Django check passed. Screenshots for desktop, laptop, mobile, and run detail were reviewed; no horizontal overflow was observed at 390px; reduced motion disabled the entrance animation; the first Tab focused the skip link; selected color pairs exceeded 4.5:1 contrast.
- **Validation limits:** No full contrast audit, browser zoom check, complete keyboard traversal, full-page overflow check, or review of every visual state was reported. Chrome `/favicon.ico` returned 404. An independent source reviewer reported no actionable findings but could not access the diff or validate in a browser.

### Accepted implementation follow-up — 2026-12-25

- **Implemented:** The diagnostics overview and run detail share the diagnostic styles and navigation; only the overview opts into the full-width command shell, while the run detail retains the platform's outer shell. The event timeline keeps event type, severity, component, timestamp, and key context visible, with a native disclosure for IDs, sanitized fields, and exception details.
- **Scope:** Presentation only. Existing real diagnostic and monitoring data is unchanged; no backend functionality, dependencies, or migrations were added.
- **Verification reported for the accepted implementation:** 26 tests passed with zero skips or failures across [core diagnostic view tests](../backend/apps/core/test_diagnostic_views.py) and [Video Editor monitoring tests](../backend/apps/video_editor/test_monitoring.py), using a synthetic isolated in-memory test database; the Django check passed. Independent source review, after fixes to HTTP status and exception handling, found no remaining actionable issues; the reviewer could not inspect the git diff.
- **Not verified in this task:** Browser or screenshot review, keyboard, zoom, contrast, responsive behavior, and browser-console checks; browser automation was unavailable. No fresh visual validation is claimed.

## 13. Milestone 2 — current implementation and validation status (2026-12-25)

This revision records the current shared-shell implementation; it does not replace the earlier milestone history above. The initial token table and layout remain design direction where they differ from the live templates.

### Implemented contract

- **Shared shell and navigation:** [`base.html`](../backend/templates/base.html) includes the shared styles and navigation. The desktop sidebar is fixed at `15rem` (240px); the header is `4.5rem` high, and the main canvas uses the remaining viewport width with `clamp(1rem, 3vw, 2rem)` horizontal padding. At `max-width: 768px`, the sidebar becomes static, shell offsets are removed, and the `details` navigation disclosure is shown. Its script keeps a focused link visible on narrow viewports and opens navigation on wide viewports. Links use `aria-current="page"` for exact routes and `"location"` for module subpaths; Diagnostics is only rendered for authenticated, active superusers. The corresponding protected views enforce the same role boundary.
- **Live shared tokens and components:** [`command_shell_styles.html`](../backend/templates/ui/command_shell_styles.html) sets `--ui-bg: #08090d`, `--ui-sidebar: #0e1118`, `--ui-panel: #11151d`, `--ui-panel-raised: #171c26`, `--ui-border: #414955`, `--ui-text: #f2f4f7`, `--ui-muted: #b2bcc9`, `--ui-accent: #e74650`, and `--ui-focus: #ffd56b` (with compatibility aliases for existing module CSS). The live body font is system UI. The skip link appears on focus; visible focus uses a 3px outline with 3px offset. Shared button, card, message, form, and panel rules preserve some module-specific treatments: Home cards are dark, while existing Food cards remain light. The global reduced-motion rule minimizes animation and transition duration. The shell stylesheet itself defines no entrance animation.
- **Responsive content:** Shared tables can scroll within their own bounds. Assistant stacks its chat and reasoning columns at `max-width: 1100px` to account for the desktop rail, then stacks settings and composer controls at `max-width: 560px`. The diagnostics overview uses two-column snapshot/workspace layouts above 1100px and stacks them at or below that width; its cohort grid and rows also reflow at narrower breakpoints.
- **Assistant model and permissions:** [`chat.html`](../backend/templates/assistant/chat.html) displays “Configured model” from `settings.OLLAMA_MODEL`, supplied by [`assistant/views.py`](../backend/apps/assistant/views.py). This is the configured model label, not evidence that Ollama is reachable or the model is loaded. Food tool permissions are stored in the browser session; write access is disabled by default and a prepared write still requires a separate explicit confirmation.
- **Diagnostics data semantics:** The overview and shared presentation are implemented in [`diagnostics_system.html`](../backend/templates/core/diagnostics_system.html), [`diagnostics_base.html`](../backend/templates/core/diagnostics_base.html), and [`diagnostics_events.html`](../backend/templates/core/diagnostics_events.html). They distinguish unavailable, incomplete, unknown, and empty data rather than implying zero or health. Worker status is only the last matching recorded Video Editor event among at most 200 retained events; a 24-hour freshness threshold labels that observation stale, not the worker dead or alive. Run/job cohorts show current database status by UTC creation day (not a status-transition history), with a configurable inclusive lookback defaulting to 90 days, a 10,000-row cap per cohort, and bounded displayed groups. Duration means include valid samples and their sample counts. Event pages show at most 50 newest retained sanitized events and are a bounded, shifting snapshot; truncation and unavailable data are called out. These meanings are implemented by [`monitoring.py`](../backend/apps/video_editor/services/monitoring.py) and [`diagnostic_views.py`](../backend/apps/core/diagnostic_views.py). Diagnostics pages and navigation are restricted to authenticated, active superusers.

### Validation and remaining work

- **Automated:** The supplied result for the isolated complete Django app suite is **690 passed, 0 failed, 0 skipped**; the Django system check passed. Validation used in-memory SQLite and temporary storage. No backend schema changes were made. No documentation tests were needed.
- **Browser:** The tester checked Home at 1920×1080, 1440×900, 768×900, and 390×844, plus Food and Video blank pages and Assistant. No horizontal overflow was observed at the tested widths; keyboard skip-to-main and the mobile navigation disclosure worked. Reduced motion was emulated, with no active animation observed. Home's dark cards were confirmed again after reload. Assistant was rechecked at 851, 900, 1099, and 1100px: chat and reasoning stacked, the textarea and Send control remained visible, and no main/document overflow was observed. Authenticated Diagnostics overview and synthetic run detail were checked at 1920×1080, 1440×900, 768px, and 390px; navigation/current-page indication, skip/focus, document overflow, unknown-state wording, and monitored console-error checks passed. These are bounded checks, not complete accessibility validation.
- **Browser evidence limits:** Run-detail screenshots were captured in subagent output, but no standalone links are available; overview screenshots were not captured. Unavailable-state rendering was not observed. 200% zoom remains unverified. Do not infer comprehensive visual coverage, all Diagnostics states, or complete accessibility validation.
- **Other recorded evidence:** A separate general-purpose reviewer inspected the actual 11-file unstaged diff and reported no high-confidence regressions. The swarm reviewer verified the prior finding was resolved in source but did not have access to the diff. The design critic's navigation, CSS, and focus concerns were addressed by the owner. The temporary test user, synthetic project, and run were verified deleted, and logout succeeded; session-row deletion was not independently verified. No changes were made to real data or the backup.
- **Status:** Milestone 2 remains **incomplete**. 200% zoom and unavailable-state browser verification remain outstanding, and overview screenshots were not captured. No claim of comprehensive accessibility, full Diagnostics state coverage, or milestone completion is made.
