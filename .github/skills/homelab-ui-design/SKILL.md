---
name: homelab-ui-design
description: 'Use automatically when planning, reviewing, or implementing a substantive page, dashboard, or interface design or redesign for the Personal AI Homelab Platform, including module-specific UI. Not needed for backend-only work or minor non-design fixes.'
argument-hint: 'Identify the exact page or route, requested scope, and whether implementation is approved.'
user-invocable: true
disable-model-invocation: false
---

# Homelab UI Design

Use the [UI design specification](../../../docs/UI_DESIGN_SPEC.md) as visual direction, not evidence that a feature or data source exists. Current source and tests override aspirational architecture. Default to analysis only; approval to investigate or design is not approval to edit.

## Ordered workflow

1. **Bound and inspect.** Confirm the exact page, route and requested scope; ask about material ambiguity. Trace its URL, Django views and forms, templates, inherited layout, CSS/static assets and vanilla JavaScript, data sources and relevant tests. Identify permissions, CSRF, form submissions, polling and other interactions. Do not assume a proposed module, API or dashboard exists.
2. **Map the evidence.** For each proposed widget, map the actual input, source, units, freshness, limitations and supported actions; distinguish unavailable, stale and unknown from zero or healthy. Never fabricate metrics, trends, connection status, service health, events or progress. An observation is not automatically proof of liveness. If required data or history is missing, label it unavailable or identify separately approved backend work; do not invent a contract.
3. **Extract direction.** Read the specification for constraints relevant to this page. Aim for original dark red/charcoal anti-magic atmosphere, technical/HUD precision and premium SaaS usability: disciplined hierarchy, spacing and reusable semantic color tokens. Use red as a restrained identity accent, not a universal status. Avoid generic neon, decorative grids, glyphs or hexagons, indiscriminate glow and glass. Use selected angular details, not angularity or animation on every component. Consult external references only when asked; translate them into design characteristics, never copy copyrighted artwork or assets.
4. **Propose before implementation.** Present a concise information hierarchy; desktop-first, full-width responsive grid; tokens and reusable components; charts mapped to real data, with labels, units and text alternatives; typography and shape; interactions, purposeful motion and accessibility; and a validation plan. Cover loading, empty, stale and error states. Identify affected files, ownership, trade-offs and open questions. Stop for explicit approval of the concrete implementation scope; never invent approval.
5. **Implement only if explicitly approved.** Reuse existing patterns with maintainable CSS, HTML and vanilla JavaScript, within assigned files. Preserve routes, permissions, CSRF, forms, polling, data bindings, backend contracts and existing data semantics. Visual-only work must not change backend functionality or redesign unrelated pages. Do not add dependencies, frameworks, chart or animation libraries, or fonts without user approval and licensing review.
6. **Validate and report honestly.** When available and approved, review the actual page in a browser and screenshots at wide desktop and laptop sizes, plus narrow/touch layouts and zoom; check overflow, browser console, keyboard and visible focus, contrast, text alternatives and statuses not conveyed by color alone. Check `prefers-reduced-motion`, loading/empty/stale/error states and relevant tests. Motion must communicate purpose, avoid flashing and not replay entrances on polling. When implementation is authorized, iterate to resolve identified visual and accessibility issues against the design specification, then revalidate the revised implementation. Report exact checks and results; explicitly mark browser, screenshot, accessibility or test checks unverified when unavailable. Never claim visual validation from source review alone.

## Role and handoff

For a swarm workflow, the existing `swarm-orchestrator` should load this skill automatically when the task matches, or read this file if the host does not expose it. The existing read-only `swarm-designer` proposes the design; after approval, one assigned coder implements with explicit file ownership. A tester/runner validates and a reviewer reviews the stable diff. Workers may not inherit a loaded skill: include its path and relevant instructions in each brief, and have workers load it or read this file before relevant work. If roles or tools are unavailable, disclose this and use an appropriate manual workflow.

**Example:** Select `swarm-orchestrator` and say: “Inspect the existing diagnostics overview and propose a redesign for that page only. Do not implement until I approve the scope.”
