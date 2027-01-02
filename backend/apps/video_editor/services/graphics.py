import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .render_options import require_external_graphics_enabled

GRAPHICS_ROOT = Path(__file__).resolve().parents[4] / 'graphics'
RENDER_TIMEOUT_SECONDS = 10 * 60
MAX_DIAGNOSTIC_CHARACTERS = 2000

_PRESET_SLOTS = {
    'remotion.pulse': 'intro',
    'hyperframes.arcade': 'outro',
}
_ACCENTS = {
    'remotion.pulse': '#36d7ff',
    'hyperframes.arcade': '#ff4b93',
}

# npm registry metadata for the exact versions pinned in graphics/*/package.json.
_CLI_PACKAGES = {
    'remotion': ('@remotion/cli', '4.0.550', 'remotion', 'remotion-cli.js'),
    'hyperframes': ('hyperframes', '0.10.46', 'hyperframes', 'bin/hyperframes.mjs'),
}


class GraphicsRenderError(RuntimeError):
    """A local graphics render could not be completed safely."""


def _diagnostic_text(value):
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    if not isinstance(value, str):
        return ''
    cleaned = ''.join(char for char in value if char.isprintable() or char in '\n\t')
    return cleaned[-MAX_DIAGNOSTIC_CHARACTERS:]


def _browser_path(environment_name, renderer):
    configured = os.environ.get(environment_name, '')
    path = Path(configured).expanduser() if configured else None
    if path is None or not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise GraphicsRenderError(
            f'{renderer} needs an explicitly configured, executable browser. '
            f'Set {environment_name} to an installed Chrome or Chromium executable.'
        )
    return str(path.resolve())


def _runtime_and_entrypoint(renderer, package_name):
    node = shutil.which('node')
    if (
        not node
        or not Path(node).is_file()
        or Path(node).suffix.lower() in ('.bat', '.cmd', '.ps1')
        or Path(node).resolve().suffix.lower() in ('.bat', '.cmd', '.ps1')
    ):
        requirement = 'Node.js 22.19 or newer' if renderer == 'HyperFrames' else 'Node.js'
        raise GraphicsRenderError(
            f'{requirement} is required for {renderer}; install Node.js locally '
            'and ensure the node executable (not a shell shim) is on PATH.'
        )

    package_root = (GRAPHICS_ROOT / package_name).resolve()
    node_modules = package_root / 'node_modules'
    name, version, bin_name, bin_path = _CLI_PACKAGES[package_name]
    installed_package = node_modules.joinpath(*name.split('/'))
    metadata_file = installed_package / 'package.json'
    entrypoint = installed_package.joinpath(*bin_path.split('/'))
    if not metadata_file.is_file() or not entrypoint.is_file():
        raise GraphicsRenderError(
            f'{renderer} package metadata or JavaScript CLI entry point is missing. '
            f'Install the pinned dependencies in graphics/{package_name}, then retry.'
        )

    resolved_modules = node_modules.resolve()
    resolved_package = installed_package.resolve()
    if (
        not resolved_package.is_relative_to(resolved_modules)
        or not metadata_file.resolve().is_relative_to(resolved_package)
        or not entrypoint.resolve().is_relative_to(resolved_package)
    ):
        raise GraphicsRenderError(
            f'{renderer} package metadata and CLI entry point must resolve '
            'inside their project node_modules package.'
        )
    try:
        metadata = json.loads(metadata_file.read_text(encoding='utf-8'))
        valid_metadata = (
            isinstance(metadata, dict)
            and metadata.get('name') == name
            and metadata.get('version') == version
            and isinstance(metadata.get('bin'), dict)
            and metadata['bin'].get(bin_name) == bin_path
        )
    except (OSError, UnicodeError, ValueError):
        valid_metadata = False
    if not valid_metadata:
        raise GraphicsRenderError(
            f'{renderer} installed package metadata does not match the verified '
            f'{name}@{version} CLI entry point; reinstall the pinned project dependencies.'
        )
    return str(Path(node).resolve()), str(entrypoint.resolve()), package_root


def _render_environment(renderer, node, package_root, temporary_home, browser):
    environment = {
        key: os.environ[key]
        for key in ('SystemRoot', 'WINDIR', 'SYSTEMDRIVE', 'PATHEXT', 'LANG', 'LC_ALL')
        if key in os.environ
    }
    node_directory = str(Path(node).parent)
    bin_directory = str(package_root / 'node_modules' / '.bin')
    environment['PATH'] = os.pathsep.join(filter(None, (
        bin_directory, node_directory, os.environ.get('PATH', '')
    )))
    environment['HOME'] = str(temporary_home)
    environment['USERPROFILE'] = str(temporary_home)
    for key, name in (
        ('APPDATA', 'appdata'),
        ('LOCALAPPDATA', 'localappdata'),
        ('XDG_CONFIG_HOME', 'config'),
        ('XDG_CACHE_HOME', 'cache'),
        ('TMPDIR', 'tmp'),
        ('TMP', 'tmp'),
        ('TEMP', 'tmp'),
    ):
        directory = temporary_home / name
        directory.mkdir(exist_ok=True)
        environment[key] = str(directory)
    environment['DO_NOT_TRACK'] = '1'

    if renderer == 'HyperFrames':
        environment.update({
            'HYPERFRAMES_BROWSER_PATH': browser,
            'HYPERFRAMES_NO_TELEMETRY': '1',
            'HYPERFRAMES_NO_UPDATE_CHECK': '1',
            'HYPERFRAMES_SKIP_SKILLS': '1',
            'CI': '1',
        })
    else:
        environment['REMOTION_BROWSER_PATH'] = browser
    return environment


def _run(command, renderer, cwd, environment):
    require_external_graphics_enabled()
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=RENDER_TIMEOUT_SECONDS,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        diagnostic = _diagnostic_text(exc.stderr or exc.stdout)
        suffix = f' Details: {diagnostic}' if diagnostic else ''
        raise GraphicsRenderError(
            f'{renderer} exceeded the {RENDER_TIMEOUT_SECONDS}-second render limit.{suffix}'
        ) from exc
    except OSError as exc:
        raise GraphicsRenderError(
            f'Could not start Node.js for {renderer}: {exc.strerror or "OS error"}.'
        ) from exc

    if result.returncode:
        diagnostic = _diagnostic_text(result.stderr or result.stdout)
        suffix = f' Details: {diagnostic}' if diagnostic else ''
        raise GraphicsRenderError(
            f'{renderer} render failed with exit code {result.returncode}.{suffix}'
        )


def _validate_request(preset_id, slot, duration_seconds, output_path):
    if type(preset_id) is not str or preset_id not in _PRESET_SLOTS:
        raise ValueError('Graphics preset must be remotion.pulse or hyperframes.arcade.')
    if type(slot) is not str or slot != _PRESET_SLOTS[preset_id]:
        raise ValueError(f'{preset_id} is only supported in the {_PRESET_SLOTS[preset_id]} slot.')
    if (
        isinstance(duration_seconds, bool)
        or type(duration_seconds) is not int
        or not 1 <= duration_seconds <= 3
    ):
        raise ValueError('Graphics duration must be a whole number from 1 to 3 seconds.')
    if not isinstance(output_path, Path):
        raise TypeError('Graphics output_path must be a pathlib Path.')
    if output_path.suffix.lower() != '.mp4' or output_path.name in ('', '.', '..'):
        raise ValueError('Graphics output must be an MP4 file directly inside the staging directory.')

    staging_directory = output_path.parent
    try:
        resolved_staging = staging_directory.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError('Graphics staging directory must already exist.') from exc
    if (
        not resolved_staging.is_dir()
        or '..' in staging_directory.parts
    ):
        raise ValueError(
            'Graphics output must be a direct child of the pre-created staging directory.'
        )
    if output_path.is_dir() or output_path.is_symlink():
        raise ValueError('Graphics output must not be a directory or symbolic link.')
    return resolved_staging, resolved_staging / output_path.name


def render_graphic(*, preset_id: str, slot: str, duration_seconds: int, output_path: Path) -> None:
    """Render a fixed, silent graphics preset using its project-local Node CLI."""
    require_external_graphics_enabled()
    staging_directory, output_path = _validate_request(
        preset_id, slot, duration_seconds, output_path
    )
    if preset_id == 'remotion.pulse':
        renderer = 'Remotion'
        package_name = 'remotion'
    else:
        renderer = 'HyperFrames'
        package_name = 'hyperframes'

    node, entrypoint, package_root = _runtime_and_entrypoint(renderer, package_name)
    browser_variable = (
        'REMOTION_BROWSER_PATH'
        if preset_id == 'remotion.pulse'
        else 'HYPERFRAMES_BROWSER_PATH'
    )
    browser = _browser_path(browser_variable, renderer)
    if output_path.exists() and not output_path.is_file():
        raise ValueError('Graphics output path must be a file when it already exists.')

    with tempfile.TemporaryDirectory(
        prefix='.graphics-', dir=staging_directory
    ) as temporary_name:
        temporary_directory = Path(temporary_name)
        temporary_home = temporary_directory / 'home'
        temporary_home.mkdir()
        rendered_output = temporary_directory / 'rendered.mp4'
        properties_path = temporary_directory / 'properties.json'
        properties_path.write_text(
            json.dumps({'accent': _ACCENTS[preset_id]}, separators=(',', ':')),
            encoding='utf-8',
        )
        environment = _render_environment(
            renderer, node, package_root, temporary_home, browser
        )

        if preset_id == 'remotion.pulse':
            command = [
                node,
                entrypoint,
                'render',
                'src/index.tsx',
                'Pulse',
                str(rendered_output),
                f'--props={properties_path}',
                '--codec=h264',
                '--fps=30',
                f'--duration={duration_seconds * 30}',
                '--width=1920',
                '--height=1080',
                f'--browser-executable={browser}',
            ]
            cwd = package_root
        else:
            template_directory = (
                package_root / 'templates' / f'arcade-{duration_seconds}'
            )
            if not (template_directory / 'index.html').is_file():
                raise GraphicsRenderError(
                    'The code-owned HyperFrames composition template is missing.'
                )
            command = [
                node,
                entrypoint,
                'render',
                '--variables-file',
                str(properties_path),
                '--format',
                'mp4',
                '--codec',
                'h264',
                '--fps',
                '30',
                '--output',
                str(rendered_output),
            ]
            cwd = template_directory

        _run(command, renderer, cwd, environment)
        if (
            rendered_output.is_symlink()
            or not rendered_output.is_file()
            or rendered_output.stat().st_size == 0
        ):
            raise GraphicsRenderError(f'{renderer} did not produce a non-empty MP4 file.')

        os.replace(rendered_output, output_path)
