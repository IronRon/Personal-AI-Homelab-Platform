from dataclasses import FrozenInstanceError
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from .services.edit_plans import (
    EditPlanValidationError,
    GraphicsComposition,
    GraphicsRendererUnavailableError,
    PRESET_CATALOG,
    build_stub_edit_plan,
    validate_preset_configuration,
)


def lower_third():
    return {
        'preset_id': 'overlay.lower_third',
        'parameters': {'duration_seconds': 3, 'placement': 'bottom-left'},
    }


def essay_title():
    return {
        'preset_id': 'scene.essay_title',
        'parameters': {'duration_seconds': 5},
    }


class GraphicsBoundaryTests(TestCase):
    def test_multiple_presets_stay_within_one_renderer(self):
        composition = GraphicsComposition('remotion', [lower_third(), lower_third()])
        self.assertEqual(len(composition.presets), 2)
        with self.assertRaises(GraphicsRendererUnavailableError):
            composition.require_available()

    def test_composition_snapshots_immutable_normalized_catalog_data(self):
        preset = lower_third()
        presets = [preset]
        composition = GraphicsComposition('remotion', presets)
        preset['parameters']['duration_seconds'] = 8
        presets.clear()

        self.assertEqual(len(composition.presets), 1)
        self.assertEqual(composition.presets[0].parameters['duration_seconds'], Decimal('3'))
        with self.assertRaises(TypeError):
            composition.presets[0].parameters['placement'] = 'bottom-right'
        with self.assertRaises(FrozenInstanceError):
            composition.renderer = 'hyperframes'
        with self.assertRaises(FrozenInstanceError):
            composition.presets[0].preset_id = 'scene.essay_title'

    def test_both_catalog_renderers_fail_closed_without_side_effects(self):
        for renderer, preset in (('remotion', lower_third()), ('hyperframes', essay_title())):
            with self.subTest(renderer=renderer):
                composition = GraphicsComposition(renderer, [preset])
                with patch('subprocess.Popen') as process, patch('socket.socket') as network:
                    with self.assertRaisesRegex(
                        GraphicsRendererUnavailableError, 'not integrated.*FFmpeg'
                    ):
                        composition.require_available()
                    process.assert_not_called()
                    network.assert_not_called()

    def test_rejects_unknown_renderer_preset_and_mixed_renderers(self):
        invalid = (
            ('unknown', [lower_third()]),
            ('ffmpeg', [lower_third()]),
            ('remotion', [{'preset_id': 'unknown', 'parameters': {}}]),
            ('remotion', [lower_third(), essay_title()]),
            ('hyperframes', [essay_title(), lower_third()]),
            ('remotion', [{
                'preset_id': 'transition.fade',
                'parameters': {'duration_seconds': 1},
            }]),
        )
        for renderer, presets in invalid:
            with self.subTest(renderer=renderer, presets=presets):
                with self.assertRaises(EditPlanValidationError):
                    GraphicsComposition(renderer, presets)

    def test_rejects_malformed_or_extra_data(self):
        invalid = (
            None,
            [],
            'overlay.lower_third',
            [lower_third()] * 17,
            [None],
            [{'preset_id': 'overlay.lower_third'}],
            [{**lower_third(), 'command': 'run'}],
            [{'preset_id': 'overlay.lower_third', 'parameters': None}],
            [{'preset_id': 'overlay.lower_third', 'parameters': {
                'duration_seconds': 3, 'placement': 'bottom-left', 'html': '<script>',
            }}],
            [{'preset_id': 'overlay.lower_third', 'parameters': {
                'duration_seconds': 3, 'placement': '/tmp/overlay.js',
            }}],
            [{'preset_id': 'overlay.lower_third', 'parameters': {
                'duration_seconds': True, 'placement': 'bottom-left',
            }}],
            [{'preset_id': 'overlay.lower_third', 'parameters': {
                'duration_seconds': float('nan'), 'placement': 'bottom-left',
            }}],
            [{'preset_id': 'overlay.lower_third', 'parameters': {
                'duration_seconds': 11, 'placement': 'bottom-left',
            }}],
        )
        for presets in invalid:
            with self.subTest(presets=presets):
                with self.assertRaises(EditPlanValidationError):
                    GraphicsComposition('remotion', presets)
        with self.assertRaises(TypeError):
            GraphicsComposition('remotion', [lower_third()], command='run')

    def test_existing_catalog_and_synthetic_plan_remain_usable(self):
        self.assertEqual(
            validate_preset_configuration('transition.fade', {'duration_seconds': 1}),
            {'duration_seconds': Decimal('1')},
        )
        self.assertEqual(PRESET_CATALOG['overlay.lower_third'].renderer, 'remotion')
        self.assertEqual(PRESET_CATALOG['scene.essay_title'].renderer, 'hyperframes')
        plan = build_stub_edit_plan(
            SimpleNamespace(pk=1, original_filename='synthetic.mp4', duration_seconds=60),
            1800,
        )
        self.assertTrue(plan.is_stub)
        self.assertEqual(len(plan.suggestions), 2)
        self.assertEqual(plan.suggestions[0].preset_id, 'overlay.lower_third')
