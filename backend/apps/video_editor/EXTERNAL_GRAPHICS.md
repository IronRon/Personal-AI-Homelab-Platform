# Optional external graphics

Remotion and HyperFrames are disabled by default. Existing FFmpeg cards, exports,
and guided runs do not require them. Requests for external presets fail explicitly.
Previously queued requests using them fail before launching a renderer.

To opt in, set `VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=true` in the environment
of both the Django application and Video worker, then restart those processes.
An unset value or any value other than `true` leaves external graphics disabled.

**Opt-in is experimental and not safety-certified.** The Node/browser adapters
do not prove descendant shutdown; a completed CLI or cancellation does not prove
every browser process has exited. Use only if this risk is acceptable. Inspect
and reconcile uncertain jobs and processes before attempting further work; a
worker restart alone does not establish process shutdown.
