import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase as TestCase, override_settings

from .services import graphics


@override_settings(VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=True)
class GraphicsAdapterTests(TestCase):
    def setUp(self):
        self.root = (
            Path(__file__).resolve().parents[2]
            / f'.graphics-test-{uuid.uuid4().hex}'
        )
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.stage = self.root / 'worker-stage'
        self.stage.mkdir()
        self.browser = self.root / 'browser'
        self.browser.write_text('fake browser', encoding='utf-8')
        self.browser.chmod(0o755)
        self.packages = self.root / 'graphics'
        self.packages.mkdir()
        self.remotion = self._package('remotion')
        self.hyperframes = self._package('hyperframes')
        for duration in (1, 2, 3):
            template = (
                self.hyperframes / 'templates' / f'arcade-{duration}' / 'index.html'
            )
            template.parent.mkdir(parents=True)
            template.write_text('<html>fixed test template</html>', encoding='utf-8')
        self.node = self.root / 'node'
        self.node.write_text('fake node', encoding='utf-8')
        self.node.chmod(0o755)
        self.graphical_root_patch = patch.object(
            graphics, 'GRAPHICS_ROOT', self.packages
        )
        self.graphical_root_patch.start()
        self.addCleanup(self.graphical_root_patch.stop)

    def _package(self, package_name):
        package = self.packages / package_name
        name, version, bin_name, bin_path = graphics._CLI_PACKAGES[package_name]
        installed = package / 'node_modules' / name
        entrypoint = installed / bin_path
        entrypoint.parent.mkdir(parents=True)
        entrypoint.write_text('// fake local CLI', encoding='utf-8')
        (installed / 'package.json').write_text(json.dumps({
            'name': name, 'version': version, 'bin': {bin_name: bin_path},
        }), encoding='utf-8')
        return package

    def _environment(self, **values):
        environment = {
            'REMOTION_BROWSER_PATH': str(self.browser),
            'HYPERFRAMES_BROWSER_PATH': str(self.browser),
        }
        environment.update(values)
        return patch.dict(os.environ, environment, clear=False)

    def _fake_run(self, result=None, output=b'fake rendered bytes'):
        def run(command, **kwargs):
            if Path(command[1]).name == 'remotion-cli.js':
                rendered = Path(command[5])
            else:
                output_index = command.index('--output') + 1
                rendered = Path(command[output_index])
            rendered.write_bytes(output)
            return result or SimpleNamespace(returncode=0, stdout='', stderr='')

        return run

    def test_remotion_adapter_uses_local_cli_static_props_and_staging_output(self):
        captured = {}

        def run(command, **kwargs):
            captured.update(command=command, **kwargs)
            props_argument = next(item for item in command if item.startswith('--props='))
            props_path = Path(props_argument.split('=', 1)[1])
            self.assertTrue(props_path.is_relative_to(self.stage.resolve()))
            self.assertEqual(json.loads(props_path.read_text()), {'accent': '#36d7ff'})
            output = Path(command[5])
            self.assertTrue(output.is_relative_to(self.stage.resolve()))
            output.write_bytes(b'fake remotion mp4')
            return SimpleNamespace(returncode=0, stdout='', stderr='')

        destination = self.stage / 'intro.mp4'
        with self._environment(), patch.object(
            graphics.shutil, 'which', return_value=str(self.node)
        ), patch.object(graphics.subprocess, 'run', side_effect=run):
            graphics.render_graphic(
                preset_id='remotion.pulse',
                slot='intro',
                duration_seconds=2,
                output_path=destination,
            )

        command = captured['command']
        self.assertEqual(
            Path(command[0]), self.node.resolve(),
        )
        self.assertEqual(
            Path(command[1]),
            (self.remotion / 'node_modules/@remotion/cli/remotion-cli.js').resolve(),
        )
        self.assertEqual(command[2:5], ['render', 'src/index.tsx', 'Pulse'])
        self.assertIn('--duration=60', command)
        self.assertIn('--fps=30', command)
        self.assertIn('--codec=h264', command)
        self.assertIn(f'--browser-executable={self.browser.resolve()}', command)
        self.assertFalse(captured['shell'])
        self.assertEqual(captured['timeout'], graphics.RENDER_TIMEOUT_SECONDS)
        self.assertEqual(destination.read_bytes(), b'fake remotion mp4')
        self.assertEqual(list(self.stage.iterdir()), [destination])

    def test_hyperframes_adapter_uses_duration_specific_authored_template_and_opt_outs(self):
        captured = {}

        def run(command, **kwargs):
            captured.update(command=command, **kwargs)
            variables_path = Path(command[command.index('--variables-file') + 1])
            self.assertTrue(variables_path.is_relative_to(self.stage.resolve()))
            self.assertEqual(json.loads(variables_path.read_text()), {'accent': '#ff4b93'})
            Path(command[command.index('--output') + 1]).write_bytes(b'fake hyperframes mp4')
            return SimpleNamespace(returncode=0, stdout='', stderr='')

        destination = self.stage / 'outro.mp4'
        with self._environment(), patch.object(
            graphics.shutil, 'which', return_value=str(self.node)
        ), patch.object(graphics.subprocess, 'run', side_effect=run):
            graphics.render_graphic(
                preset_id='hyperframes.arcade',
                slot='outro',
                duration_seconds=3,
                output_path=destination,
            )

        command = captured['command']
        self.assertEqual(
            Path(command[0]), self.node.resolve(),
        )
        self.assertEqual(
            Path(command[1]),
            (self.hyperframes / 'node_modules/hyperframes/bin/hyperframes.mjs').resolve(),
        )
        self.assertEqual(command[2], 'render')
        self.assertEqual(
            Path(captured['cwd']),
            (self.hyperframes / 'templates/arcade-3').resolve(),
        )
        self.assertEqual(
            captured['env']['HYPERFRAMES_BROWSER_PATH'], str(self.browser.resolve())
        )
        self.assertEqual(captured['env']['HYPERFRAMES_NO_TELEMETRY'], '1')
        self.assertEqual(captured['env']['HYPERFRAMES_NO_UPDATE_CHECK'], '1')
        self.assertEqual(captured['env']['HYPERFRAMES_SKIP_SKILLS'], '1')
        self.assertEqual(captured['env']['DO_NOT_TRACK'], '1')
        self.assertEqual(captured['env']['CI'], '1')
        self.assertFalse(captured['shell'])
        self.assertEqual(destination.read_bytes(), b'fake hyperframes mp4')
        self.assertEqual(list(self.stage.iterdir()), [destination])

    def test_subprocess_environment_omits_secrets_proxies_and_node_injection(self):
        inherited = {
            'PATH': str(self.root / 'system-bin'),
            'SystemRoot': 'C:\\Windows',
            'WINDIR': 'C:\\Windows',
            'SYSTEMDRIVE': 'C:',
            'PATHEXT': '.COM;.EXE;.BAT;.CMD',
            'LANG': 'en_US.UTF-8',
            'LC_ALL': 'en_US.UTF-8',
            'TMP': 'untrusted-parent-temp',
            'TEMP': 'untrusted-parent-temp',
            'TMPDIR': 'untrusted-parent-temp',
            'UNRELATED_SECRET': 'synthetic-secret',
            'HTTP_PROXY': 'http://example.invalid:1234',
            'https_proxy': 'http://example.invalid:1234',
            'NODE_OPTIONS': '--require=untrusted.js',
            'REMOTION_BROWSER_PATH': str(self.browser),
            'HYPERFRAMES_BROWSER_PATH': str(self.browser),
            'HYPERFRAMES_NO_TELEMETRY': '0',
            'HYPERFRAMES_NO_UPDATE_CHECK': '0',
            'DO_NOT_TRACK': '0',
        }
        for package, preset, slot, browser_key in (
            (self.remotion, 'remotion.pulse', 'intro', 'REMOTION_BROWSER_PATH'),
            (self.hyperframes, 'hyperframes.arcade', 'outro', 'HYPERFRAMES_BROWSER_PATH'),
        ):
            with self.subTest(preset=preset):
                def run(command, **kwargs):
                    environment = kwargs['env']
                    for secret in ('UNRELATED_SECRET', 'HTTP_PROXY', 'https_proxy', 'NODE_OPTIONS'):
                        self.assertNotIn(secret, environment)
                    for key in ('SystemRoot', 'WINDIR', 'SYSTEMDRIVE', 'PATHEXT', 'LANG', 'LC_ALL'):
                        self.assertEqual(environment[key], inherited[key])
                    self.assertEqual(environment['PATH'].split(os.pathsep), [
                        str(package / 'node_modules/.bin'),
                        str(self.node.parent.resolve()),
                        inherited['PATH'],
                    ])
                    self.assertEqual(environment[browser_key], str(self.browser.resolve()))
                    self.assertEqual(environment['DO_NOT_TRACK'], '1')
                    home = Path(environment['HOME'])
                    self.assertTrue(home.is_relative_to(self.stage.resolve()))
                    self.assertEqual(environment['USERPROFILE'], str(home))
                    for key in ('APPDATA', 'LOCALAPPDATA', 'XDG_CONFIG_HOME',
                                'XDG_CACHE_HOME', 'TMP', 'TEMP', 'TMPDIR'):
                        directory = Path(environment[key])
                        self.assertTrue(directory.is_relative_to(home))
                        self.assertTrue(directory.is_dir())
                    if preset == 'hyperframes.arcade':
                        for key in ('HYPERFRAMES_NO_TELEMETRY', 'HYPERFRAMES_NO_UPDATE_CHECK',
                                    'HYPERFRAMES_SKIP_SKILLS', 'CI'):
                            self.assertEqual(environment[key], '1')
                    return self._fake_run()(command, **kwargs)

                with patch.dict(os.environ, inherited, clear=True), patch.object(
                    graphics.shutil, 'which', return_value=str(self.node)
                ), patch.object(graphics.subprocess, 'run', side_effect=run):
                    graphics.render_graphic(
                        preset_id=preset, slot=slot, duration_seconds=1,
                        output_path=self.stage / f'{slot}.mp4',
                    )

    def test_rejects_unknown_presets_slots_duration_types_and_escaping_paths(self):
        invalid_requests = (
            {'preset_id': 'unknown', 'slot': 'intro', 'duration_seconds': 1},
            {'preset_id': 'remotion.pulse', 'slot': 'outro', 'duration_seconds': 1},
            {'preset_id': 'hyperframes.arcade', 'slot': 'intro', 'duration_seconds': 1},
            {'preset_id': 'remotion.pulse', 'slot': 'intro', 'duration_seconds': True},
            {'preset_id': 'remotion.pulse', 'slot': 'intro', 'duration_seconds': 0},
            {'preset_id': 'remotion.pulse', 'slot': 'intro', 'duration_seconds': 4},
            {'preset_id': 'remotion.pulse', 'slot': 'intro', 'duration_seconds': 1.5},
        )
        for request in invalid_requests:
            with self.subTest(request=request), self.assertRaises(ValueError):
                graphics.render_graphic(
                    **request, output_path=self.stage / 'safe.mp4'
                )

        with self.assertRaises(ValueError):
            graphics.render_graphic(
                preset_id='remotion.pulse',
                slot='intro',
                duration_seconds=1,
                output_path=self.stage / '..' / 'escape.mp4',
            )
        with self.assertRaises(ValueError):
            graphics.render_graphic(
                preset_id='remotion.pulse',
                slot='intro',
                duration_seconds=1,
                output_path=self.stage / 'subdir' / 'escape.mp4',
            )

    def test_missing_node_package_or_explicit_browser_fails_before_subprocess(self):
        destination = self.stage / 'intro.mp4'
        with self._environment(), patch.object(
            graphics.shutil, 'which', return_value=None
        ), patch.object(graphics.subprocess, 'run') as run:
            with self.assertRaisesRegex(graphics.GraphicsRenderError, 'Node.js'):
                graphics.render_graphic(
                    preset_id='remotion.pulse',
                    slot='intro',
                    duration_seconds=1,
                    output_path=destination,
                )
            run.assert_not_called()

        node_shim = self.root / 'node.cmd'
        node_shim.write_text('fake shim', encoding='utf-8')
        with self._environment(), patch.object(
            graphics.shutil, 'which', return_value=str(node_shim)
        ), patch.object(graphics.subprocess, 'run') as run:
            with self.assertRaisesRegex(graphics.GraphicsRenderError, 'not a shell shim'):
                graphics.render_graphic(
                    preset_id='remotion.pulse', slot='intro',
                    duration_seconds=1, output_path=destination,
                )
            run.assert_not_called()

        with self._environment(REMOTION_BROWSER_PATH=''), patch.object(
            graphics.shutil, 'which', return_value=str(self.node)
        ), patch.object(graphics.subprocess, 'run') as run:
            with self.assertRaisesRegex(
                graphics.GraphicsRenderError, 'REMOTION_BROWSER_PATH'
            ):
                graphics.render_graphic(
                    preset_id='remotion.pulse',
                    slot='intro',
                    duration_seconds=1,
                    output_path=destination,
                )
            run.assert_not_called()

        (self.remotion / 'node_modules/@remotion/cli/remotion-cli.js').unlink()
        with self._environment(), patch.object(
            graphics.shutil, 'which', return_value=str(self.node)
        ), patch.object(graphics.subprocess, 'run') as run:
            with self.assertRaisesRegex(graphics.GraphicsRenderError, 'entry point is missing'):
                graphics.render_graphic(
                    preset_id='remotion.pulse',
                    slot='intro',
                    duration_seconds=1,
                    output_path=destination,
                )
            run.assert_not_called()

    def test_windows_shims_are_not_used_and_missing_entries_fail_closed(self):
        windows_node = self.root / 'Program Files' / 'nodejs' / 'node.exe'
        windows_node.parent.mkdir(parents=True)
        windows_node.write_bytes(b'fake executable')
        for package, preset, slot, entry in (
            (self.remotion, 'remotion.pulse', 'intro', '@remotion/cli/remotion-cli.js'),
            (self.hyperframes, 'hyperframes.arcade', 'outro', 'hyperframes/bin/hyperframes.mjs'),
        ):
            with self.subTest(preset=preset):
                bin_directory = package / 'node_modules/.bin'
                bin_directory.mkdir()
                (bin_directory / f'{preset.split(".")[0]}.cmd').write_text(
                    'this shim must not execute', encoding='utf-8'
                )
                destination = self.stage / f'{slot}.mp4'
                with self._environment(), patch.object(
                    graphics.shutil, 'which', return_value=str(windows_node)
                ), patch.object(
                    graphics.subprocess, 'run', side_effect=self._fake_run()
                ) as run:
                    graphics.render_graphic(
                        preset_id=preset, slot=slot, duration_seconds=1,
                        output_path=destination,
                    )
                    command = run.call_args.args[0]
                    self.assertEqual(command[:2], [
                        str(windows_node.resolve()),
                        str((package / 'node_modules' / entry).resolve()),
                    ])
                    self.assertEqual(command[2], 'render')
                    self.assertFalse(run.call_args.kwargs['shell'])
                    self.assertNotIn('.cmd', command[1])

                (package / 'node_modules' / entry).unlink()
                with self._environment(), patch.object(
                    graphics.shutil, 'which', return_value=str(windows_node)
                ), patch.object(graphics.subprocess, 'run') as run:
                    with self.assertRaisesRegex(
                        graphics.GraphicsRenderError, 'entry point is missing'
                    ):
                        graphics.render_graphic(
                            preset_id=preset, slot=slot, duration_seconds=1,
                            output_path=destination,
                        )
                    run.assert_not_called()

    def test_rejects_mismatched_metadata_or_escaped_entrypoint(self):
        package = self.hyperframes / 'node_modules/hyperframes'
        metadata_path = package / 'package.json'
        valid_metadata = metadata_path.read_text(encoding='utf-8')
        for changed in (
            {'name': 'hyperframes', 'version': '99', 'bin': {'hyperframes': 'bin/hyperframes.mjs'}},
            {'name': 'hyperframes', 'version': '0.10.46', 'bin': {'hyperframes': '../../evil.js'}},
            {'name': 'hyperframes', 'version': '0.10.46', 'bin': 'bin/hyperframes.mjs'},
            'not json',
        ):
            with self.subTest(changed=changed):
                metadata_path.write_text(
                    json.dumps(changed) if isinstance(changed, dict) else changed,
                    encoding='utf-8',
                )
                with self._environment(), patch.object(
                    graphics.shutil, 'which', return_value=str(self.node)
                ), patch.object(graphics.subprocess, 'run') as run:
                    with self.assertRaisesRegex(graphics.GraphicsRenderError, 'metadata does not match'):
                        graphics.render_graphic(
                            preset_id='hyperframes.arcade', slot='outro',
                            duration_seconds=1, output_path=self.stage / 'outro.mp4',
                        )
                    run.assert_not_called()
        metadata_path.write_text(valid_metadata, encoding='utf-8')
        metadata_path.unlink()
        with self._environment(), patch.object(
            graphics.shutil, 'which', return_value=str(self.node)
        ), patch.object(graphics.subprocess, 'run') as run:
            with self.assertRaisesRegex(graphics.GraphicsRenderError, 'metadata or JavaScript CLI entry point is missing'):
                graphics.render_graphic(
                    preset_id='hyperframes.arcade', slot='outro',
                    duration_seconds=1, output_path=self.stage / 'outro.mp4',
                )
            run.assert_not_called()
        metadata_path.write_text(valid_metadata, encoding='utf-8')
        entrypoint = package / 'bin/hyperframes.mjs'
        entrypoint.unlink()
        outside = self.root / 'outside.mjs'
        outside.write_text('// outside', encoding='utf-8')
        try:
            entrypoint.symlink_to(outside)
        except OSError:
            self.skipTest('Creating symlinks is unavailable')
        with self._environment(), patch.object(
            graphics.shutil, 'which', return_value=str(self.node)
        ), patch.object(graphics.subprocess, 'run') as run:
            with self.assertRaisesRegex(graphics.GraphicsRenderError, 'must resolve inside'):
                graphics.render_graphic(
                    preset_id='hyperframes.arcade', slot='outro',
                    duration_seconds=1, output_path=self.stage / 'outro.mp4',
                )
            run.assert_not_called()

    def test_failure_timeout_and_empty_output_preserve_existing_output_and_clean_staging(self):
        destination = self.stage / 'intro.mp4'
        destination.write_bytes(b'previous output')
        failed = SimpleNamespace(returncode=1, stdout='', stderr='renderer failed')
        for runner, message in (
            (self._fake_run(result=failed), 'exit code 1'),
            (self._fake_run(output=b''), 'non-empty MP4'),
        ):
            with self.subTest(message=message), self._environment(), patch.object(
                graphics.shutil, 'which', return_value=str(self.node)
            ), patch.object(graphics.subprocess, 'run', side_effect=runner):
                with self.assertRaisesRegex(graphics.GraphicsRenderError, message):
                    graphics.render_graphic(
                        preset_id='remotion.pulse',
                        slot='intro',
                        duration_seconds=1,
                        output_path=destination,
                    )
                self.assertEqual(destination.read_bytes(), b'previous output')
                self.assertEqual(list(self.stage.iterdir()), [destination])

        timeout = subprocess.TimeoutExpired('remotion', 1, stderr='stalled')
        with self._environment(), patch.object(
            graphics.shutil, 'which', return_value=str(self.node)
        ), patch.object(graphics.subprocess, 'run', side_effect=timeout):
            with self.assertRaisesRegex(graphics.GraphicsRenderError, 'render limit'):
                graphics.render_graphic(
                    preset_id='remotion.pulse',
                    slot='intro',
                    duration_seconds=1,
                    output_path=destination,
                )
        self.assertEqual(destination.read_bytes(), b'previous output')
        self.assertEqual(list(self.stage.iterdir()), [destination])

    def test_failure_diagnostics_are_bounded_and_not_a_shell_command(self):
        huge_diagnostic = 'x' * (graphics.MAX_DIAGNOSTIC_CHARACTERS + 100)
        failed = SimpleNamespace(returncode=3, stdout='', stderr=huge_diagnostic)
        with self._environment(), patch.object(
            graphics.shutil, 'which', return_value=str(self.node)
        ), patch.object(
            graphics.subprocess, 'run', side_effect=self._fake_run(result=failed)
        ) as run:
            with self.assertRaises(graphics.GraphicsRenderError) as raised:
                graphics.render_graphic(
                    preset_id='remotion.pulse',
                    slot='intro',
                    duration_seconds=1,
                    output_path=self.stage / 'intro.mp4',
                )
        self.assertLessEqual(len(str(raised.exception)), graphics.MAX_DIAGNOSTIC_CHARACTERS + 100)
        self.assertFalse(run.call_args.kwargs['shell'])
