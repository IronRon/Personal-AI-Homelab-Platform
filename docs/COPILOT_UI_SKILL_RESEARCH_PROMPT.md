# Copilot Agent Swarm Task --- Research and Create a Project UI Design Skill

You are working in the Personal AI Homelab Platform repository. The user
will provide `UI_DESIGN_SPEC.md` alongside this prompt.

## Objective

Research existing frontend/UI design skills and agent workflows,
understand their useful methods, and create one cohesive,
repository-specific UI design skill (and optionally a narrowly scoped
agent definition if the repository's existing agent architecture makes
that useful).

Do not copy another skill verbatim. Synthesize a practical design and
implementation workflow for this project, grounded in the supplied UI
specification.

## Design direction to preserve

The supplied `UI_DESIGN_SPEC.md` is the primary design authority:

-   Hybrid visual direction: Black Clover-inspired dark anti-magic
    atmosphere and angular shape language; JARVIS-like technical/HUD
    layout, rings, connectors and telemetry; premium SaaS usability and
    information hierarchy.
-   Black and deep charcoal foundations with anti-magic red as the main
    identity accent.
-   Emerald/green, amber, cyan, violet and red may be used for semantic
    or supporting data colours according to the spec.
-   Visually intense and cinematic, with future holographic and 3D
    effects, but practical and readable.
-   Desktop-first command-centre layout that uses available screen width
    intelligently.
-   Motion may include panels entering from sides/top, layered reveals,
    depth, radial indicators and data-flow effects, but must be
    purposeful and support reduced-motion preferences.
-   Do not copy copyrighted characters, logos, artwork, exact symbols or
    proprietary assets. Create original motifs inspired by broad visual
    characteristics.

## Phase 1 --- Inspect the repository and agent setup

1.  Inspect repository structure, existing Copilot instructions, agent
    definitions, skills, prompts, orchestration conventions and any
    existing UI/frontend-related skills.
2.  Identify the existing agent swarm orchestrator and how it expects
    agents/skills to be registered and invoked.
3.  Do not overwrite or duplicate existing project instructions.
4.  Report discovered conventions and proposed location for the new
    skill/agent before structural changes.

## Phase 2 --- Research existing skills

Research these candidates and directly relevant alternatives:

1.  Vercel `agent-skills` / `frontend-design`:
    https://github.com/vercel-labs/agent-skills
2.  Better Web UI: https://github.com/ibelick/better-web-ui
3.  UI Design Director:
    https://github.com/nextlevelbuilder/ui-ux-pro-max-skill Verify the
    actual repository identity and contents rather than relying on a
    display name from a previous discussion.
4.  Frontend Design Pro: https://github.com/anthropics/skills Search for
    relevant frontend design skills and verify whether the previously
    mentioned "Frontend Design Pro" is a distinct maintained project or
    a mistaken/ambiguous name. Do not assume it exists under this URL.

For each candidate: - Inspect actual source files, especially
`SKILL.md`, agent instructions, reference assets, scripts and
installation instructions. - Verify current maintenance signals, licence
and compatibility with this repository's Copilot environment. -
Understand its workflow and reusable principles. - Do not copy large
portions of third-party skill text or assets. - Do not install untrusted
scripts, execute arbitrary setup commands or add dependencies without
approval. - Do not treat GitHub stars or marketing claims as proof of
quality. - Clearly distinguish verified facts from your assessment.

You may identify additional high-quality projects if useful. If network
access is unavailable, state that clearly and use repository-local
evidence only; do not fabricate research findings.

## Phase 3 --- Synthesize the project-specific skill

Create a skill with a clear name such as `homelab-ui-design` in the
repository's established skill location.

The skill should define a repeatable workflow:

1.  Understand the user's design goal and exact page/scope.
2.  Inspect existing templates, routes, components, styles, data sources
    and interaction behaviour before designing.
3.  Extract actual requirements and constraints from
    `UI_DESIGN_SPEC.md`.
4.  Research visual references only when asked; translate references
    into concrete design characteristics rather than saying "make it
    look like X".
5.  Produce a concise design plan before implementation: information
    hierarchy, page grid and responsive behaviour, component inventory,
    colour and typography tokens, shape/surface treatment, charts and
    data mapping, motion and interaction behaviour, accessibility and
    reduced-motion handling.
6.  Verify every displayed metric is backed by an actual source.
7.  Implement reusable components and tokens while respecting existing
    architecture.
8.  Preserve backend contracts, permissions, routes, CSRF, forms and
    polling.
9.  Validate responsive layouts, accessibility, interactions, console
    output and relevant tests.
10. Review screenshots and iterate against the design specification.

Project-specific guardrails: - Do not create generic neon cyberpunk UI
or indiscriminately add glow, glass, grids, glyphs or hexagons. - Do not
make every component angular or animated. - Do not sacrifice readability
for sci-fi aesthetics. - Do not invent telemetry, activity or chart
history. - Do not redesign unrelated pages when given a one-page task. -
Do not add a new UI framework, charting library or animation dependency
without explaining trade-offs and obtaining approval. - Respect
reduced-motion settings. - Do not copy protected franchise artwork or
symbols. - Keep the desktop full-width layout practical and
responsive. - Do not change backend functionality during visual-only
work.

The skill should be concise enough for an agent to follow reliably, but
include useful checklists and concrete acceptance criteria. Link to
`UI_DESIGN_SPEC.md` rather than duplicating the whole specification.

## Phase 4 --- Agent or swarm integration

-   Prefer a reusable skill if the existing orchestrator can invoke
    skills directly.
-   Create a dedicated UI design agent only if the repository's agent
    architecture benefits from a separate role.
-   If an agent is created, define a clear role, inputs, outputs,
    boundaries and handoff format.
-   Explain how the orchestrator should use the UI design skill/agent
    alongside existing implementation, review and testing agents.
-   Avoid an unnecessarily large swarm or multiple overlapping UI
    agents.
-   Do not modify orchestrator behaviour globally unless required and
    explicitly explained.

## Phase 5 --- Validate and report

Validate skill/agent files for correct paths, formatting, references and
compatibility with the repository's Copilot setup.

Do not start implementing the dashboard redesign as part of this task.

## Deliverables

1.  New project-specific UI design skill.
2.  Optional UI design agent definition, only if justified by existing
    conventions.
3.  Minimal orchestrator registration/integration, if needed.
4.  Research summary comparing candidate skills, verified sources,
    licences and useful ideas adopted/rejected.
5.  Short usage guide showing how the orchestrator should invoke the new
    skill for a one-page redesign.
6.  List of files created or changed.

## Safety and change boundaries

-   Do not modify application templates, CSS, JavaScript, backend code
    or tests.
-   Do not install third-party packages or copy third-party assets.
-   Do not commit, push, stash, reset or otherwise alter Git history.
-   Preserve all existing local work.
-   If the repository is not clean, inspect and report the state before
    changing files.
-   If any source or skill is unavailable, report it rather than
    guessing.

Finish by explaining exactly how the user can invoke the new skill/agent
through the existing swarm orchestrator for the first limited page
redesign.
