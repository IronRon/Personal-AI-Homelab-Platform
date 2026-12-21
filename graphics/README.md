# Optional graphics renderers

These are separate local Node projects for two optional fixed graphics in the Video Editor. The regular Django/FFmpeg workflow does not require Node, npm, either renderer package, or a browser.

## What is implemented

- `remotion.pulse` is a fixed **intro** composition rendered by Remotion.
- `hyperframes.arcade` is a fixed **outro** template rendered by HyperFrames.
- Each accepts a whole duration from 1 to 3 seconds. The adapter supplies a fixed accent color; project/user/model content cannot provide composition text, templates, code, shell commands, or paths.
- The two renderers are separate and do not manipulate one composition. An FFmpeg card and a renderer graphic cannot both be selected in the same intro/outro slot. Either or both renderer paths may be selected when their separate slots are available.
- Their raw output is a temporary silent MP4. FFmpeg normalizes it to the final profile (1920×1080, 30 FPS, H.264/AAC with silence) and assembles it with gameplay clips.
- Missing/incompatible selected setup fails the render with an error; it never silently switches renderers or omits a requested graphic. A render without renderer graphics remains on the existing FFmpeg path.

This is not a general Remotion overlay or a HyperFrames essay-scene integration. The separate lower-third/essay-title entries in the validated catalog remain unavailable and fail closed. See the [Video Editor design](../docs/modules/video-editor-design.md) for proposal, review, snapshot and verification boundaries.

## Optional target-PC setup

Use only on a trusted PC after reviewing the dependencies and package terms. The Video worker needs the local Node executable on `PATH`, plus an explicitly configured, existing executable browser:

- Remotion requires `REMOTION_BROWSER_PATH`.
- HyperFrames requires Node.js **22.19 or newer** and `HYPERFRAMES_BROWSER_PATH`.

The HyperFrames Node minimum is suitable for both projects. The adapter does not download Node or a browser. Configure the variables for the same Windows account/session that starts the worker. Example PowerShell variables and the target-PC manual checklist are in the [Video Editor setup](../README.md#video-editor-windows-setup-and-manual-check).

Install dependencies separately from each project directory, and only after reviewing the local manifests, package lifecycle scripts, and licensing terms:

```powershell
cd graphics/remotion
npm install

cd ../hyperframes
npm install
```

These installs contact the npm registry, resolve dependencies, may run package lifecycle scripts, and create local install artifacts. The manifests pin direct versions (`@remotion/cli` and Remotion `4.0.550`; HyperFrames `0.10.46`), but this repository does not include lockfiles, so transitive dependencies are not locked here. No install or registry access is part of the Django setup. The adapter verifies the installed package name, version and CLI metadata before invoking it; a matching manifest alone does not establish that a render will work.

The worker calls the verified JavaScript entry point inside each project's `node_modules` using the local Node executable. It does not use `npx`, `.bin` command shims, a shell, or browser-download setup. Runtime/package/browser checks fail before rendering if setup is incomplete. Render calls are bounded by a ten-minute timeout, use a temporary home/config/cache area, and stage artifacts under the worker's render directory; diagnostics are bounded. These controls do not make third-party package installation risk-free.

The adapter constructs a restricted subprocess environment from required platform/locale variables, PATH (local package and Node directories plus system PATH), temporary home/config/cache/temp paths, the explicit browser, and renderer controls. It does not forward arbitrary parent variables, proxy settings, secrets, or Node injection settings such as `NODE_OPTIONS`. HyperFrames receives telemetry/update-check opt-outs, skills are skipped, and `DO_NOT_TRACK`/`CI` are set. Remotion runs with a temporary home and no license key is supplied by the adapter. These controls do not establish vendor licensing obligations or guarantee no other dependency network behavior. Review the current official [Remotion render CLI](https://www.remotion.dev/docs/cli/render) and [props](https://www.remotion.dev/docs/passing-props) documentation, and [HyperFrames CLI](https://hyperframes.heygen.com/packages/cli) and [variables](https://hyperframes.heygen.com/concepts/variables) documentation before optional use.

## Evidence and limits

Source and tests verify the allowlisted preset/slot/duration contract, pinned CLI metadata checks, explicit browser configuration, shell-free local invocation, staging/output checks, timeout/error handling, restricted subprocess environment (including omission of proxy/secret/`NODE_OPTIONS` inputs), telemetry controls, and FFmpeg normalization/assembly. Adapter command tests mock Node/browser processes; synthetic FFmpeg tests do not invoke the actual Remotion or HyperFrames templates. No actual output from either graphics renderer, Windows target-PC run, dependency install, licensing review, or end-to-end Ollama proposal has been verified here. See the [Video design's validation status](../docs/modules/video-editor-design.md#validation-evidence-and-limits).
