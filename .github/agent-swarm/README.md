# Copilot development swarm

A repository-level set of **development assistants**, not a new application runtime.
Use native Copilot custom agents and subagents; there is no scheduler service, SDK
dependency, MCP server, automatic model access, or background agent daemon here.

The default is **analysis only**. A user must approve a concrete implementation
scope before workers edit files or execute development commands.

## Repository analysis

Inspected on 2026-12-15, including the substantial existing uncommitted Video Editor
work. This inventory describes the working tree, not just the committed branch.

### Architecture and implemented features

| Area | Actual implementation | Main ownership |
| --- | --- | --- |
| Platform/Core | Django modular monolith; home page, root URL mounts, settings, ASGI/WSGI entry points | [Core](../../backend/apps/core/), [config](../../backend/config/) |
| Food | Catalogue, per-100 nutrition, consumption, recipes, meal-prep batches, purchases, separate estimated/actual cost history | [Food app](../../backend/apps/food/), [Food templates](../../backend/templates/food/) |
| Assistant/AI | Session chat/settings, local Ollama HTTP client, bounded Food read tools, server-validated pending writes with a separate confirmation step | [Assistant app](../../backend/apps/assistant/), [chat template](../../backend/templates/assistant/chat.html) |
| Video | Copy/hash-verified local imports, FFprobe, facecam offset, manual timestamp clips, polling jobs, FFmpeg exports, optional Whisper, SRT, source frames, audio cues, initial Ollama draft review | [Video app](../../backend/apps/video_editor/), [Video templates](../../backend/templates/video_editor/) |
| Experimental AI | Standalone local chat/memory scripts; not a separate deployed backend or a replacement for Assistant | [ai](../../ai/) |
| UI | Server-rendered HTML/Django templates with shared inline CSS and vanilla JavaScript; no SPA or frontend build pipeline | [base template](../../backend/templates/base.html), [templates](../../backend/templates/) |
| Persistence | SQLite, Django ORM/migrations, local filesystem media and generated artifacts | [settings](../../backend/config/settings.py), app migrations |

Languages are Python, HTML/Django templates, JavaScript, and CSS. The base manifest
pins Django 6.1.2, python-dotenv, asgiref, sqlparse, and tzdata; see the actual
[manifest](../../requirements.txt) rather than these notes for dependency changes.
That file is UTF-16 LE with CRLF: preserve its encoding. Optional
[transcription dependencies](../../requirements-transcription.txt) include
faster-whisper and PyAV below 19. FFmpeg and FFprobe are external executables.

The apps expose ordinary Django views/forms and JSON endpoints where needed, not
a separate REST framework/service layer. Assistant transport uses HTTP to Ollama;
the Video draft path restricts it to loopback and validates generated clip ranges.
The application still works manually without inference. Model weights, real-model
compatibility, and a working provider are not supplied by this agent configuration.

There are **no implemented Finance, Fitness, payments, custom account-management,
or inventory domains** to assign new agents to. Django auth/admin infrastructure
does not imply a custom user-management product. Redis, Celery, React, Remotion,
HyperFrames, a dedicated vector store, and a generic distributed swarm service
are not current application dependencies. Timeline preview/reordering and mixed
gameplay/facecam/effects audio remain separate proposed Video work.

### Relevant structure

```text
.
|-- .github/
|   |-- copilot-instructions.md              existing, unchanged
|   |-- agents/                             flat native agent discovery
|   |-- skills/                             existing skills, unchanged
|   `-- agent-swarm/                         this guide and shared rules
|-- .vscode/                                existing local editor/task setup
|-- ai/                                     standalone chat/memory prototype
|-- backend/
|   |-- manage.py
|   |-- config/                             settings, root URLs, ASGI/WSGI
|   |-- apps/
|   |   |-- core/
|   |   |-- food/                           models/forms/views/services/tests/migrations
|   |   |-- assistant/                      chat, provider, tools, permissions/tests
|   |   `-- video_editor/                   media/services/tests/migrations
|   |       `-- management/commands/        run_video_worker
|   |-- templates/                          base, core, food, assistant, video_editor
|   `-- *-INSTALL.txt                       existing Assistant installation notes
|-- docs/
|   |-- project-design.md
|   |-- development-log.md
|   `-- modules/                            Food specification/plan and Video design
|-- img/                                    existing Food showcase images
|-- requirements.txt
|-- requirements-transcription.txt
`-- README.md
```

Ignored local databases, secrets, model caches, inbox footage and environments are
not part of this inventory and must not be copied/read by exploratory agents.
No project MCP manifest or CI/build pipeline was found in the non-ignored
repository configuration. The current host exposes GitHub/browser tools, but
those are host capabilities, not repository MCP servers to reproduce.

### Domain boundaries worth preserving

- **Food services:** `calculations.py`, `consumption.py`, `meal_prep.py`,
  `purchases.py`, `cost_history.py`. Preserve Decimal/unit checks, incomplete
  values as unknown, immutable historical nutrition/cost snapshots, and currency
  separation. Do not sum actual purchases and estimated consumption as if they
  were the same spending event.
- **Assistant services:** `ollama.py`, `agent.py`, `food_tools.py`,
  `food_write_tools.py`. Per-session permissions filter tools; writes produce
  validated proposals and require separate server-side confirmation. Model text
  is not permission or trusted executable input.
- **Video services:** `media.py`, `render.py`, `jobs.py`, `transcription.py`,
  `frames.py`, `audio_analysis.py`, `edit_plans.py`, `drafting.py`. Preserve source
  media, source/edit time distinctions, bounded outputs, project scoping and
  failure-preserving replacement. Real-model drafting is not automatically
  verified just because fake-provider tests exist.
- **Shared hotspots:** root settings/URLs, base template/CSS, manifests, app models,
  migration numbering, and large domain test files need one assigned writer.

### Testing and execution

Tests use Django `TestCase`/`SimpleTestCase` and standard unittest/mock patterns.
Relevant files are `backend/apps/core/tests.py`, `food/tests.py`,
`video_editor/tests.py`, and Assistant's `tests.py`, `test_agent.py`,
`test_food_tools.py`, `test_food_write_tools.py`, `test_views.py`.
The separate `ai/test_chat_with_memory.py` is a prototype test and is not included
implicitly in the Django app-test command. Do not run prototype scripts or
real-provider tests without first checking their side effects.

Use the existing environment and [project setup](../../README.md). From `backend/`:

```text
python manage.py test apps.video_editor apps.assistant
python manage.py test apps.food
python manage.py check
python manage.py makemigrations --check --dry-run
```

Replace `python` with `../.venv/bin/python` on macOS/Linux or
`..\.venv\Scripts\python.exe` on Windows when the environment is not activated.
Use more focused class/test selectors where appropriate. Configure any required
local environment values using the project setup, without printing secrets. `runserver` and
`run_video_worker` are explicit runtime operations, not validation prerequisites.
The worker can process pending media jobs and call a provider; never start it
without authorization. No Django suite was run just to add these Markdown
configurations.

## Agent catalog and discovery

All new definitions live directly under `.github/agents/` for the broadest native
discovery compatibility. Documentation is kept outside that directory so hosts
that also recognize plain `.md` agents do not mistake a README for an agent.

```text
.github/
|-- agents/
|   |-- product-discovery.agent.md              existing, unchanged
|   |-- implementation-documentation-sync.md     existing, unchanged
|   |-- swarm-orchestrator.agent.md
|   |-- swarm-researcher.agent.md
|   |-- swarm-planner.agent.md
|   |-- swarm-coder.agent.md
|   |-- swarm-tester.agent.md
|   |-- swarm-designer.agent.md
|   |-- swarm-critic.agent.md
|   |-- swarm-runner.agent.md
|   |-- swarm-reviewer.agent.md
|   |-- swarm-documentation.agent.md
|   |-- swarm-food.agent.md
|   |-- swarm-video.agent.md
|   `-- swarm-ai.agent.md
`-- agent-swarm/
    |-- README.md
    `-- shared-instructions.md
```

| Agent | Role | Declared tools |
| --- | --- | --- |
| [swarm-orchestrator](../agents/swarm-orchestrator.agent.md) | Scope, approval, dependency/file ownership, native delegation, consolidation | read, search, agent |
| [swarm-researcher](../agents/swarm-researcher.agent.md) | Read-only implementation discovery | read, search |
| [swarm-planner](../agents/swarm-planner.agent.md) | Minimal dependency-aware plan; no implementation | read, search |
| [swarm-coder](../agents/swarm-coder.agent.md) | Approved implementation; Core/shared integrations | read, search, edit, execute |
| [swarm-tester](../agents/swarm-tester.agent.md) | Test-gap analysis; approved focused test changes/execution | read, search, edit, execute |
| [swarm-designer](../agents/swarm-designer.agent.md) | Read-only UI/UX and accessibility proposal | read, search |
| [swarm-critic](../agents/swarm-critic.agent.md) | Independent challenge of design, assumptions, and completed work | read, search |
| [swarm-runner](../agents/swarm-runner.agent.md) | Approved execution/environment diagnosis; no source edits | read, search, execute |
| [swarm-reviewer](../agents/swarm-reviewer.agent.md) | Independent stable-diff review; no fixes | read, search |
| [swarm-documentation](../agents/swarm-documentation.agent.md) | Approved documentation-only updates | read, search, edit |
| [swarm-food](../agents/swarm-food.agent.md) | Food domain implementation/analysis | read, search, edit, execute |
| [swarm-video](../agents/swarm-video.agent.md) | Media workflow/domain implementation/analysis | read, search, edit, execute |
| [swarm-ai](../agents/swarm-ai.agent.md) | Assistant, Ollama transport and validated tools | read, search, edit, execute |

The three domain agents are alternatives to generic coding, not extra concurrent
owners. A standalone database/backend/auth agent adds little value to the current
small monolith, so those responsibilities stay with the assigned domain specialist
or coder and reviewer.

Every definition uses documented `name`, `description`, `tools`, and
`user-invocable` frontmatter. There are no model pins, custom server definitions,
agent allowlist fields, or host-specific handoff chains. Within the swarm, only the
orchestrator declares the delegation tool; swarm workers explicitly must not delegate.
The existing Implementation Documentation Sync agent is separate and unchanged.

A dedicated browser QA agent is deferred until its required browser tools are
verified in that custom-agent context. The orchestrator must distinguish actual
browser checks from source review and report unavailable checks.

On 2026-12-25, a fresh chat reported invoking `swarm-critic` for a read-only
handoff critique; a delegated `task` call was visible in its transcript. This
smoke check does not establish discovery or tool enforcement in other hosts.

### Browser capability probe — 2026-12-25

The parent SDK-backed session exposed integrated-browser tools named
`openBrowserPage`, `navigatePage`, `readPage`, `screenshotPage`, and
`runPlaywrightCode`. These runtime names do not establish canonical qualified
tool references for custom-agent frontmatter. Probes of `swarm-designer` and
`swarm-coder` reported no browser tools in their own tool interfaces. A future
browser QA agent must verify its own actual tools and capabilities; do not infer
its access from the parent session or enable arbitrary code execution by default.

The [VS Code browser tools](https://code.visualstudio.com/docs/agents/run/browser-tools)
are the first option to investigate. If they cannot satisfy the approved QA
workflow, evaluate [Playwright MCP](https://github.com/microsoft/playwright-mcp)
separately. This probe did not install Playwright or configure MCP; `node` and
`npx` were not found on the probing shell's PATH. Any installation or configuration
requires explicit approval. Use isolated browser profiles and synthetic application
data, and treat screenshots, traces, and browser state as potentially sensitive.

Read [shared instructions](shared-instructions.md) in every context. Existing
[Product Discovery](../agents/product-discovery.agent.md) remains the interview
agent; [Implementation Documentation Sync](../agents/implementation-documentation-sync.md)
remains its broader sync workflow. Existing `grill-me`, `implement-milestone` and
`development-log` skills are reused for their actual purposes, not duplicated.
Neither existing agents nor repository/editor instructions are overwritten.

## Workflow

1. Select the orchestrator and submit the goal with **analysis only** or a concrete
   approved implementation scope.
2. The orchestrator identifies module ownership and necessary evidence.
3. Independent implementation research, UI analysis and test-gap analysis may run
   concurrently. Planning waits for its prerequisite findings.
4. The orchestrator relays specialist questions and relevant evidence, then presents
   the responses and disagreements. For substantial proposals, use one independent
   critique and one revision by default; escalate unresolved decisions to the user.
   Additional rounds require material new evidence.
5. The orchestrator consolidates the findings and presents a minimal plan, exact
   writable files, tests, side effects, dependencies and risks.
6. **Stop for user approval.** Silence or approval to investigate is not approval
   to implement.
7. Assign a coder or domain specialist for each implementation task and one
   integration owner. Give test, documentation and shared files explicit owners.
8. Once relevant changes are stable, run approved focused tests/checks. The tester
   may add assigned tests; the runner handles separately owned environment work.
9. Request independent read-only review of the stable diff and actual validation
   evidence. Review may overlap a read-only test run, not ongoing edits.
10. Implementer fixes verified findings; rerun affected checks. Documentation then
   records what was actually implemented and verified.
11. Consolidate output, unresolved blockers and next steps. Never auto-commit,
    merge, push or automatically start the next milestone.

Throughout, maintain the conversation-level decision and integration record from
the [shared instructions](shared-instructions.md): scope and baseline, ownership,
dependencies, agreements and disagreements, integration, and verification.
Pass the relevant record entries into each worker's isolated context; do not create
a repository tracking file.

For analysis-only requests, finish after findings/plan. Do not "helpfully" write
source, tests, plans to disk, migrate a database, or start a server.

### Delegation brief

```text
Agent: swarm-video
Mode/approval: ANALYSIS ONLY; no edits or execution authorized
Goal: Determine the smallest safe gameplay/facecam audio-mixing slice.
Prerequisites/evidence: <approved requirements and known source paths>
Read scope: backend/apps/video_editor/services/render.py and relevant tests/design.
Writable paths: none
Excluded/shared paths: settings, base template, manifests, media, live database
Commands and side effects permitted: none
Acceptance: explain existing offset/audio behavior and required synthetic tests.
Return: file/line evidence, minimal proposal, dependencies, risks, questions.
Stop: return findings; do not delegate or start implementation.
```

For approved implementation, replace the mode and specify the user's actual
approval, owned paths, command permissions, inputs/outputs and stopping condition.
Pass shared instructions explicitly; do not assume context inheritance.
Each worker returns the standard handoff in the shared instructions. The
orchestrator mediates questions and responses; workers do not delegate or assume
direct peer messaging.

## Parallel work and worktrees

| Work | Can overlap? | Conditions |
| --- | --- | --- |
| Repository research + UI analysis + test-gap analysis | Yes, read-only | Independent questions and self-contained briefs |
| Planner + prerequisite research | No | Plan after evidence is available |
| Food implementation + Video implementation | Sometimes | Disjoint files, independently approved scope; no shared schema/template/settings or live resources |
| Video implementer + tester editing `video_editor/tests.py` | No | One owner for that file; sequence or explicitly reassign |
| Review + test execution | Sometimes | Stable diff, tests do not mutate source or shared runtime data |
| Shared-template/settings/migration changes | Serialize | One integrator; domain work waits for interface agreement |

Native subagents have separate contexts, not guaranteed separate checkouts.
Worktree isolation tools are exposed in this host, and Git reports the current
worktree, but **no new worktree was created or tested** for this configuration.
No writers were run concurrently during setup.

Before any worktree-based task, inspect the dirty baseline and agree on how the
necessary uncommitted and untracked changes will reach it. A worktree from HEAD
will omit this branch's current uncommitted Video features. Do not stash, commit,
copy secrets/data, or create a missing baseline implicitly. Separate worktrees
also need separate test databases/media paths and process ownership when relevant.
Use separate ports and other runtime resources, and do not run agents concurrently
against the same shared files or database. One integration owner coordinates
interface changes and reviews the combined result. Local commits or merges require
explicit user approval.
Use the host's supported worktree/session workflow with user approval; do not
assume an ordinary subagent automatically gets its own worktree.

## Verified capabilities and limits

Evidence collected during this setup, 2026-12-15:

| Capability | Evidence/status |
| --- | --- |
| Repository custom-agent format | Official docs confirm flat `.github/agents/*.agent.md` and the selected frontmatter/tool aliases. Existing custom agents are already available to this SDK-backed session. |
| Native delegated contexts | Verified: `task` launched separate read-only application-research and public-capability-research agents and returned independent results. |
| Parallel execution in this session | Verified: both agents were launched in the same independent batch and their execution intervals overlapped. This verifies this host, not every Copilot installation. |
| New agent picker loading/dispatch | Static validation only at creation. The running session's fixed agent catalog does not prove live hot-reload of new definitions. Complete the picker/named-agent smoke check below. |
| Tool restrictions | Declared through native tool aliases and repeated in prompts. Not an OS sandbox; some hosts can add inherited/default tools. Inspect actual tool access and keep host approval controls enabled. |
| Git worktrees | Git inventory and host isolation capability available; no concurrent writer integration or new isolated checkout tested. |
| Installed editor | VS Code app metadata reports 1.150.0. That alone does not establish a Copilot extension/harness version or enabled UI features. |
| Copilot CLI | `copilot` is not on PATH here; CLI `/fleet` and CLI custom-agent loading were not tested. No CLI was installed. |
| SDK Fleet Mode | Documented experimental feature; not invoked or integration-tested here. No application SDK dependency added. |

### Fleet Mode decision

**Not required or recommended for this setup.** Native prompt-driven delegation
already covers bounded parallel research and disjoint implementation work.
CLI `/fleet` is a host command, not a YAML field or a guaranteed VS Code Chat
command. SDK Fleet Mode is a programmatic experimental orchestration capability;
it would introduce version/runtime management that this Django project does not
need. Do not claim SDK Fleet is enabled because this conversation uses Copilot SDK.
Evaluate it only for a separately approved programmatic automation use case.

If a separately installed CLI/runtime supports `/fleet`, these agent files may be
reused after validating discovery and tools in that host. Do not enable automatic
execution or disable permissions to simulate a fleet.

## Invoking and validating the swarm

1. Open this repository root as the trusted VS Code workspace.
2. Start a **new Copilot Chat** and select `swarm-orchestrator` in the agent picker.
   The custom-agent configuration UI can show discovered files and errors. If the
   new files are absent, refresh/reopen the chat or reload the editor window.
   Verify Copilot support rather than changing editor settings automatically.
3. If this SDK-backed host keeps a fixed agent list until session start, start a
   fresh session after file creation. Some hosts accept `@swarm-orchestrator`;
   use that only if it resolves as an agent in that host, not as ordinary text.
4. Ask it to name/delegate to `swarm-researcher` and `swarm-designer` for independent
   read-only questions. Confirm separate delegated results and actual tool scope.
   If named dispatch is unavailable, select each helper manually, pass its brief,
   then return the results to the orchestrator. That fallback is sequential.
5. Confirm the plan stops for approval and no files/commands are changed/executed.
   Verify read-only agents lack write/execute tools in your host. If extra tools
   are inherited, rely on host permission controls and do not call the setup
   sandboxed.
6. Approve only the files and side effects you actually want. Use the existing
   Django environment; no additional packages or MCP setup is necessary.

Example prompt after selecting `swarm-orchestrator`:

```text
Analysis only: plan gameplay and facecam audio mixing for the Video Editor.
Use swarm-researcher to trace the render/offset implementation and
swarm-designer to examine the existing audio controls in parallel.
Ask swarm-tester for test-gap analysis only; no commands or edits.
After those findings, use swarm-planner to propose one minimal milestone,
with exact file ownership, synthetic-media tests and risks.
Do not implement, start workers, read my footage, or contact Ollama.
Present the consolidated plan and wait for my approval.
```

## Validation and sources

Configuration checks cover frontmatter fields/types, unique IDs, declared tool
scopes, shared-rule references, local documentation paths, whitespace, and
preservation of pre-existing non-ignored file hashes. These are not a claim that
every Copilot host enforces the same schema or live-loads new agents.

Setup results: PyYAML parsing and the above static checks passed for all twelve
agents and both supporting documents. All 129 pre-existing non-ignored files
retained their original hashes. The editor reported no diagnostics for the two
configuration directories, and `git diff --check` passed. No application tests,
live-model calls, worker launches, or new-agent picker/dispatch smoke checks were
performed for these configuration-only additions.

Official references consulted for compatibility:

- [VS Code custom agents](https://code.visualstudio.com/docs/agent-customization/custom-agents)
- [VS Code agent file reference](https://code.visualstudio.com/docs/agents/reference/custom-agent-file-reference)
- [VS Code subagents](https://code.visualstudio.com/docs/agents/run/subagents)
- [VS Code chat/worktree workflow](https://code.visualstudio.com/docs/agents/run/chat-view)
- [GitHub custom-agent configuration](https://docs.github.com/en/copilot/reference/custom-agents-configuration)
- [Copilot CLI agent setup](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/create-custom-agents-for-cli)
- [CLI parallel/fleet execution](https://docs.github.com/en/copilot/how-tos/copilot-cli/use-copilot-cli/speed-up-task-completion)
- [SDK Fleet Mode](https://docs.github.com/en/copilot/how-tos/copilot-sdk/features/fleet-mode)

Flat files and the common frontmatter avoid uncertain cross-host nested discovery,
host-specific `agents` allowlists, and handoff fields. Existing skills, editor
settings, custom agents, application behavior, dependencies and MCP configuration
are preserved.
