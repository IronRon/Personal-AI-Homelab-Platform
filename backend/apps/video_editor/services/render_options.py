"""Code-owned FFmpeg presets; no user-supplied filter expressions."""

from django.conf import settings

GRAPHICS_DISABLED_MESSAGE = (
    'External Remotion/HyperFrames graphics are disabled; choose None or an FFmpeg card.'
)


class ExternalGraphicsDisabled(ValueError):
    """Fixed, safe error for disabled optional external renderers."""


def require_external_graphics_enabled():
    if getattr(settings, 'VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED', False) is not True:
        raise ExternalGraphicsDisabled(GRAPHICS_DISABLED_MESSAGE)


def require_graphics_options_enabled(options):
    if any(item is not None for item in validate_graphics_options(options).values()):
        require_external_graphics_enabled()

DEFAULT_RENDER_OPTIONS = {
    'intro': 'none',
    'outro': 'none',
    'bumper_seconds': 2,
    'transition': 'none',
    'effect': 'none',
}
TRANSITION_DURATION_MS = {
    'none': 0,
    'fade_black': 250,
    'crossfade': 500,
}
MAX_CROSSFADE_CLIPS = 32


def validate_render_options(options):
    if options is None or options == {}:
        return DEFAULT_RENDER_OPTIONS.copy()
    if not isinstance(options, dict) or set(options) != set(DEFAULT_RENDER_OPTIONS):
        raise ValueError('Render options must contain exactly the supported preset fields.')
    if options['intro'] not in ('none', 'arcade') or options['outro'] not in ('none', 'arcade'):
        raise ValueError('Unsupported intro or outro template.')
    if type(options['bumper_seconds']) is not int or options['bumper_seconds'] not in (1, 2, 3):
        raise ValueError('Intro/outro duration must be 1, 2 or 3 seconds.')
    if options['transition'] not in ('none', 'fade_black', 'crossfade'):
        raise ValueError('Unsupported transition.')
    if options['effect'] not in ('none', 'vivid'):
        raise ValueError('Unsupported visual effect.')
    return dict(options)


def validate_graphics_options(options):
    """Validate the fixed renderer presets independently for the intro and outro."""
    if options is None:
        options = {
            'intro': {'preset_id': 'none', 'duration_seconds': 2},
            'outro': {'preset_id': 'none', 'duration_seconds': 2},
        }
    if not isinstance(options, dict) or set(options) != {'intro', 'outro'}:
        raise ValueError('Graphics options must contain exactly intro and outro.')
    allowed = {'intro': 'remotion.pulse', 'outro': 'hyperframes.arcade'}
    normalized = {}
    for slot, expected_preset in allowed.items():
        item = options[slot]
        if item is None:
            normalized[slot] = None
            continue
        if not isinstance(item, dict) or set(item) != {'preset_id', 'duration_seconds'}:
            raise ValueError(f'{slot.title()} graphics require a preset and duration.')
        preset_id = item['preset_id']
        seconds = item['duration_seconds']
        if preset_id not in ('none', expected_preset):
            raise ValueError(f'Unsupported {slot} graphics preset.')
        if type(seconds) is not int or seconds not in (1, 2, 3):
            raise ValueError('Renderer graphic duration must be 1, 2 or 3 seconds.')
        normalized[slot] = (
            None if preset_id == 'none'
            else {'preset_id': preset_id, 'duration_seconds': seconds}
        )
    return normalized
