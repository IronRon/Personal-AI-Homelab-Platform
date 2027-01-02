import hashlib
import json
import math
import shutil
import struct
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from apps.core.owner_test_support import OwnerClient as Client, OwnerTestCase

from apps.assistant.services.ollama import OllamaChatResponse
from .models import (
    DraftSuggestion, MediaAsset, Transcript, TranscriptSegment, VideoClip, VideoDraft,
    VideoJob, VideoProject,
)
from .services.drafting import _finalize_render_proposal, parse_draft
from .forms import RenderOptionsForm
from .services.jobs import JobCancellationUnconfirmed, enqueue_draft, enqueue_render, run_next_job
from .services.media import probe_media
from .services.render import _normalize_graphic, _render_crossfade, render_job
from .services.render_options import validate_graphics_options, validate_render_options
from .services.render_snapshot import load_render_snapshot_with_graphics


OPTIONS = {
    'intro': 'none',
    'outro': 'none',
    'bumper_seconds': 2,
    'transition': 'none',
    'effect': 'none',
}
GRAPHICS = {
    'intro': {'preset_id': 'remotion.pulse', 'duration_seconds': 1},
    'outro': {'preset_id': 'hyperframes.arcade', 'duration_seconds': 3},
}
MODEL_PROPOSAL = {
    'effect': 'vivid',
    'transition': 'crossfade',
    'graphics': GRAPHICS,
    'targeted_effects': [],
    'targeted_transitions': [],
}


@override_settings(VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=True)
class GraphicsWorkflowTests(OwnerTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.override = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root,
            VIDEO_EDITOR_INBOX=self.root / 'inbox',
        )
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.project = VideoProject.objects.create(name='Synthetic graphics workflow')
        self.asset = self.make_asset()

    def make_asset(self, duration='60'):
        relative = f'projects/{self.project.pk}/source/synthetic.mp4'
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        data = b'synthetic source bytes'
        path.write_bytes(data)
        asset = MediaAsset.objects.create(
            project=self.project,
            role=MediaAsset.GAMEPLAY,
            original_filename='synthetic.mp4',
            relative_path=relative,
            file_size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            duration_seconds=Decimal(duration),
            video_codec='h264',
            audio_codec='aac',
        )
        return asset

    def add_clip(self, start='1', end='5', position=0):
        return VideoClip.objects.create(
            project=self.project,
            gameplay_asset=self.asset,
            start_seconds=Decimal(start),
            end_seconds=Decimal(end),
            position=position,
        )

    def add_transcript(self, *ranges):
        transcript = Transcript.objects.create(asset=self.asset, model_name='fake')
        for start, end in ranges or (('1', '2'),):
            TranscriptSegment.objects.create(
                transcript=transcript,
                start_seconds=Decimal(start),
                end_seconds=Decimal(end),
                text='synthetic evidence',
            )
        return transcript

    def draft_response(self, suggestions=None, proposal=MODEL_PROPOSAL):
        return json.dumps({
            'suggestions': suggestions if suggestions is not None else [
                {
                    'title': 'First synthetic moment',
                    'start_seconds': 1,
                    'end_seconds': 3,
                    'rationale': 'Supported by synthetic evidence.',
                },
                {
                    'title': 'Second synthetic moment',
                    'start_seconds': 5,
                    'end_seconds': 7,
                    'rationale': 'Supported by synthetic evidence.',
                },
            ],
            'render_proposal': proposal,
        })

    def run_fake_draft(self, job, response=None):
        with patch('apps.video_editor.services.drafting.OllamaService') as service:
            service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
            service.return_value.chat_messages.return_value = OllamaChatResponse(
                content=response or self.draft_response(),
            )
            self.assertTrue(run_next_job())
            return service

    def test_graphics_and_transition_contracts_are_strict_and_bounded(self):
        self.assertEqual(validate_graphics_options(GRAPHICS), GRAPHICS)
        self.assertEqual(
            validate_graphics_options({
                'intro': {'preset_id': 'none', 'duration_seconds': 2},
                'outro': {'preset_id': 'none', 'duration_seconds': 2},
            }),
            {'intro': None, 'outro': None},
        )
        self.assertEqual(
            validate_render_options({**OPTIONS, 'transition': 'crossfade'})['transition'],
            'crossfade',
        )
        invalid = (
            {'intro': {'preset_id': 'hyperframes.arcade', 'duration_seconds': 1},
             'outro': None},
            {'intro': {'preset_id': 'remotion.pulse', 'duration_seconds': True}, 'outro': None},
            {'intro': {'preset_id': 'remotion.pulse', 'duration_seconds': 4}, 'outro': None},
            {'intro': {'preset_id': 'remotion.pulse', 'duration_seconds': 1, 'command': 'x'},
             'outro': None},
            {'intro': None, 'outro': {'preset_id': 'hyperframes.arcade', 'duration_seconds': 1},
             'path': '/tmp/unsafe'},
        )
        for item in invalid:
            with self.subTest(item=item), self.assertRaises(ValueError):
                validate_graphics_options(item)
        with self.assertRaises(ValueError):
            validate_graphics_options({})
        with self.assertRaises(ValueError):
            validate_render_options({**OPTIONS, 'transition': 'arbitrary'})
        with self.assertRaises(ValueError):
            validate_render_options({**OPTIONS, 'command': 'run'})
        conflicting_form = RenderOptionsForm({
            **OPTIONS,
            'intro': 'arcade',
            'intro_graphic': 'remotion.pulse',
            'intro_graphic_seconds': '1',
            'outro_graphic': 'none',
            'outro_graphic_seconds': '2',
        })
        self.assertFalse(conflicting_form.is_valid())
        self.assertIn('intro_graphic', conflicting_form.errors)

    def test_model_proposal_parser_accepts_only_fixed_templates_and_values(self):
        source = type('Source', (), {
            'pk': self.asset.pk,
            'original_filename': self.asset.original_filename,
            'duration_seconds': Decimal('60'),
        })()
        proposal = {
            'effect': 'vivid',
            'transition': 'crossfade',
            'graphics': {
                'intro': {'preset_id': 'remotion.pulse', 'duration_seconds': 2},
                'outro': {'preset_id': 'hyperframes.arcade', 'duration_seconds': 1},
            },
            'targeted_effects': [{'suggestion_index': 1, 'effect': 'vivid'}],
            'targeted_transitions': [],
        }
        content = json.dumps({
            'suggestions': [{
                'title': 'Moment',
                'start_seconds': 1,
                'end_seconds': 2,
                'rationale': 'Synthetic evidence.',
            }],
            'render_proposal': proposal,
        })
        plan = parse_draft(
            content, source, 60, (), 'fake',
            chunk_start=Decimal(0), chunk_end=Decimal(60), include_graphics=True,
        )
        self.assertEqual(plan.suggestions[0].start_seconds, Decimal('1.000'))
        self.assertEqual(plan.render_proposal['transition'], 'crossfade')
        self.assertEqual(
            plan.render_proposal['graphics']['intro'],
            {'preset_id': 'remotion.pulse', 'duration_seconds': 2},
        )
        self.assertEqual(
            [dict(item) for item in plan.render_proposal['targeted_effects']],
            [{'suggestion_id': 'draft-1', 'effect': 'vivid'}],
        )
        with self.assertRaises(TypeError):
            plan.render_proposal['graphics']['intro']['duration_seconds'] = 3

        invalid_proposals = (
            {**proposal, 'command': 'ffmpeg'},
            {**proposal, 'graphics': {
                'intro': {'preset_id': 'hyperframes.arcade', 'duration_seconds': 1},
                'outro': {'preset_id': 'none', 'duration_seconds': 1},
            }},
            {**proposal, 'graphics': {
                'intro': {'preset_id': 'remotion.pulse', 'duration_seconds': 4},
                'outro': {'preset_id': 'none', 'duration_seconds': 1},
            }},
        )
        for invalid_proposal in invalid_proposals:
            with self.subTest(proposal=invalid_proposal), self.assertRaises(ValueError):
                parse_draft(
                    json.dumps({
                        'suggestions': [],
                        'render_proposal': invalid_proposal,
                    }),
                    source, 60, (), 'fake', include_graphics=True,
                )
        with self.assertRaises(ValueError):
            parse_draft(
                json.dumps({
                    'suggestions': [{
                        'title': 'Outside', 'start_seconds': 60, 'end_seconds': 61,
                        'rationale': 'Invalid source range.',
                    }],
                    'render_proposal': proposal,
                }),
                source, 60, (), 'fake',
                chunk_start=Decimal(0), chunk_end=Decimal(60), include_graphics=True,
            )
        invalid_target = {
            **proposal,
            'targeted_effects': [{'suggestion_index': 2, 'effect': 'vivid'}],
        }
        with self.assertRaisesRegex(ValueError, 'current chunk'):
            parse_draft(
                json.dumps({
                    'suggestions': [{
                        'title': 'Moment', 'start_seconds': 1, 'end_seconds': 2,
                        'rationale': 'Synthetic evidence.',
                    }],
                    'render_proposal': invalid_target,
                }),
                source, 60, (), 'fake', include_graphics=True,
            )

    def test_targeted_boundary_must_remain_adjacent_after_source_ordering(self):
        source = type('Source', (), {
            'pk': self.asset.pk,
            'original_filename': self.asset.original_filename,
            'duration_seconds': Decimal('60'),
        })()
        proposal = {
            'effect': 'none',
            'transition': 'none',
            'graphics': {
                'intro': {'preset_id': 'none', 'duration_seconds': 2},
                'outro': {'preset_id': 'none', 'duration_seconds': 2},
            },
            'targeted_effects': [],
            'targeted_transitions': [{
                'after_suggestion_index': 1,
                'before_suggestion_index': 2,
                'transition': 'crossfade',
            }],
        }
        content = json.dumps({
            'suggestions': [
                {'title': 'A', 'start_seconds': 10, 'end_seconds': 12, 'rationale': 'Evidence.'},
                {'title': 'B', 'start_seconds': 30, 'end_seconds': 32, 'rationale': 'Evidence.'},
                {'title': 'C', 'start_seconds': 20, 'end_seconds': 22, 'rationale': 'Evidence.'},
            ],
            'render_proposal': proposal,
        })
        plan = parse_draft(content, source, 60, (), 'fake', include_graphics=True)
        ordered = tuple(sorted(
            plan.suggestions,
            key=lambda item: (item.start_seconds, item.end_seconds, item.suggestion_id),
        ))
        with self.assertRaisesRegex(ValueError, 'adjacent suggestions'):
            _finalize_render_proposal(
                {
                    'effect': plan.render_proposal['effect'],
                    'transition': plan.render_proposal['transition'],
                    'graphics': plan.render_proposal['graphics'],
                },
                plan.render_proposal['targeted_effects'],
                plan.render_proposal['targeted_transitions'],
                ordered,
            )

    def test_snapshot_v3_freezes_graphics_and_transition_and_rejects_conflicts(self):
        clip = self.add_clip()
        self.add_clip('5', '10', position=1)
        old_draft_job = VideoJob.objects.create(
            project=self.project, asset=self.asset, job_type=VideoJob.DRAFT,
            status=VideoJob.COMPLETED,
        )
        VideoDraft.objects.create(
            job=old_draft_job, model_name='legacy-fake', target_duration_seconds=60,
            facecam_sync_offset_ms=0, render_proposal={
                'effect': 'none', 'transition': 'none',
                'graphics': {'intro': None, 'outro': None},
            }, render_proposal_approved=True,
        )
        job = enqueue_render(
            self.project,
            options={**OPTIONS, 'transition': 'crossfade'},
            graphics=GRAPHICS,
        )
        self.assertEqual(job.render_snapshot['version'], 3)
        self.assertEqual(job.render_snapshot['transition_duration_ms'], 500)
        clips, options, graphics, transition_ms = load_render_snapshot_with_graphics(job)
        self.assertEqual(len(clips), 2)
        self.assertEqual(options['transition'], 'crossfade')
        self.assertEqual(graphics['intro'], GRAPHICS['intro'])
        self.assertEqual(transition_ms, 500)
        self.assertEqual(clip.start_seconds, Decimal('1.000'))

        job.render_snapshot['graphics']['intro']['duration_seconds'] = 2
        with self.assertRaises(ValidationError):
            job.save()

        with self.assertRaises(ValidationError):
            enqueue_render(
                self.project,
                options={**OPTIONS, 'intro': 'arcade'},
                graphics=GRAPHICS,
            )

    def test_crossfade_rejects_single_or_too_short_clips(self):
        self.add_clip('1', '1.4')
        with self.assertRaises(ValidationError):
            enqueue_render(self.project, options={**OPTIONS, 'transition': 'crossfade'})
        self.project.clips.all().delete()
        self.add_clip('1', '1.4')
        self.add_clip('5', '6', position=1)
        with self.assertRaises(ValidationError):
            enqueue_render(self.project, options={**OPTIONS, 'transition': 'crossfade'})

    def test_normalizer_uses_fixed_video_profile_and_silent_audio(self):
        source = self.root / 'renderer.mp4'
        source.write_bytes(b'fake renderer artifact')
        output = self.root / 'normalized.mp4'

        def fake_run(command, **kwargs):
            self.assertIn('1920:1080', command[command.index('-vf') + 1])
            self.assertIn('fps=30', command[command.index('-vf') + 1])
            self.assertIn('tpad=stop_mode=clone', command[command.index('-vf') + 1])
            self.assertIn('anullsrc=channel_layout=stereo:sample_rate=48000', command)
            self.assertIn('libx264', command)
            self.assertIn('aac', command)
            Path(command[-1]).write_bytes(b'normalized synthetic artifact')

        with patch('apps.video_editor.services.render._run', side_effect=fake_run):
            _normalize_graphic('ffmpeg', source, output, 2)
        self.assertEqual(output.read_bytes(), b'normalized synthetic artifact')

    def test_crossfade_assembly_blends_video_and_audio_using_bounded_inputs(self):
        temp = self.root / 'stage'
        temp.mkdir()
        first, second = temp / 'first.mp4', temp / 'second.mp4'
        first.write_bytes(b'first')
        second.write_bytes(b'second')
        output = temp / 'joined.mp4'

        def fake_run(command, **kwargs):
            graph = command[command.index('-filter_complex') + 1]
            self.assertIn('xfade=transition=fade:duration=0.500', graph)
            self.assertIn('acrossfade=d=0.500', graph)
            Path(command[-1]).write_bytes(b'joined synthetic artifact')

        with patch('apps.video_editor.services.render._run', side_effect=fake_run):
            _render_crossfade(
                'ffmpeg', [first, second], [Decimal('1'), Decimal('2')],
                output, temp, 0.5,
            )
        self.assertEqual(output.read_bytes(), b'joined synthetic artifact')
        with self.assertRaisesRegex(RuntimeError, 'at least two'):
            _render_crossfade('ffmpeg', [first], [Decimal('1')], output, temp, 0.5)

    def test_render_job_calls_two_adapters_separately_and_preserves_output_on_failure(self):
        self.add_clip()
        job = enqueue_render(self.project, graphics=GRAPHICS)
        calls = []

        def fake_graphic(*, preset_id, slot, duration_seconds, output_path):
            calls.append((preset_id, slot, duration_seconds))
            Path(output_path).write_bytes(f'{slot} synthetic graphic'.encode())

        def fake_normalize(ffmpeg, source, output, seconds):
            Path(output).write_bytes(Path(source).read_bytes() + b' normalized')

        def fake_clip(ffmpeg, clip, facecam, offset, output, **kwargs):
            Path(output).write_bytes(b'synthetic clip')

        def fake_run(command, **kwargs):
            Path(command[-1]).write_bytes(b'complete render')

        with patch('apps.video_editor.services.render._ffmpeg_path', return_value='ffmpeg'), \
                patch('apps.video_editor.services.graphics.render_graphic', side_effect=fake_graphic), \
                patch('apps.video_editor.services.render._normalize_graphic', side_effect=fake_normalize), \
                patch('apps.video_editor.services.render._render_one_clip', side_effect=fake_clip), \
                patch('apps.video_editor.services.render._run', side_effect=fake_run):
            render_job(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        self.assertEqual(calls, [
            ('remotion.pulse', 'intro', 1),
            ('hyperframes.arcade', 'outro', 3),
        ])
        final_output = self.root / job.output_relative_path
        self.assertEqual(final_output.read_bytes(), b'complete render')

        failed_job = enqueue_render(self.project, graphics=GRAPHICS)
        failed_output = (
            self.root / 'projects' / str(self.project.pk) / 'renders'
            / f'highlights-{failed_job.pk}.mp4'
        )
        failed_output.parent.mkdir(parents=True, exist_ok=True)
        failed_output.write_bytes(b'previous complete output')
        with patch('apps.video_editor.services.render._ffmpeg_path', return_value='ffmpeg'), \
                patch(
                    'apps.video_editor.services.graphics.render_graphic',
                    side_effect=RuntimeError('synthetic renderer failure'),
                ), patch('apps.video_editor.services.render._render_one_clip') as clip_render, \
                patch('apps.video_editor.services.render._run') as ffmpeg_run:
            with self.assertRaises(JobCancellationUnconfirmed) as caught:
                render_job(failed_job.pk)
            self.assertEqual(str(caught.exception.__cause__), 'synthetic renderer failure')
            clip_render.assert_not_called()
            ffmpeg_run.assert_not_called()
        self.assertEqual(failed_output.read_bytes(), b'previous complete output')

    def test_autoapproval_applies_targeted_fake_model_plan_and_renders_only_targets(self):
        self.add_transcript()
        job = enqueue_draft(
            self.asset, include_graphics=True, auto_approve=True,
        )
        proposal = {
            **MODEL_PROPOSAL,
            'effect': 'none',
            'transition': 'none',
            'targeted_effects': [{'suggestion_index': 2, 'effect': 'vivid'}],
            'targeted_transitions': [{
                'after_suggestion_index': 1, 'before_suggestion_index': 2,
                'transition': 'crossfade',
            }],
        }
        service = self.run_fake_draft(job, self.draft_response(proposal=proposal))
        job.refresh_from_db()
        draft = VideoDraft.objects.get(job=job)
        render = VideoJob.objects.get(job_type=VideoJob.RENDER)
        self.assertEqual(job.status, VideoJob.COMPLETED)
        self.assertEqual(self.project.clips.count(), 2)
        self.assertTrue(draft.render_proposal_approved)
        self.assertEqual(render.render_snapshot['version'], 4)
        self.assertEqual(render.render_snapshot['options']['effect'], 'none')
        self.assertEqual(render.render_snapshot['options']['transition'], 'none')
        self.assertEqual(
            render.render_snapshot['targeted_effects'],
            [{'clip_index': 1, 'effect': 'vivid'}],
        )
        self.assertEqual(
            render.render_snapshot['targeted_transitions'],
            [{'after_clip_index': 0, 'transition': 'crossfade', 'duration_ms': 500}],
        )
        render.render_snapshot['targeted_effects'][0]['clip_index'] = 0
        with self.assertRaises(ValidationError):
            render.save()
        render.refresh_from_db()
        self.assertEqual(
            render.render_snapshot['graphics']['intro']['preset_id'],
            'remotion.pulse',
        )
        self.assertEqual(
            render.render_snapshot['graphics']['outro']['preset_id'],
            'hyperframes.arcade',
        )
        self.assertEqual(service.return_value.chat_messages.call_count, 1)
        detail = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.context['targeted_effect_rows'][0]['suggestion'].title, 'Second synthetic moment')
        self.assertEqual(detail.context['targeted_transition_rows'][0]['transition'], 'crossfade')

        calls = []

        def fake_graphic(*, preset_id, slot, duration_seconds, output_path):
            Path(output_path).write_bytes(b'fake graphic')

        def fake_normalize(ffmpeg, source, output, seconds):
            Path(output).write_bytes(b'normalized graphic')

        def fake_clip(ffmpeg, clip, facecam, offset, output, **kwargs):
            calls.append((clip.title, kwargs.get('options'), kwargs.get('fade_in'), kwargs.get('fade_out')))
            Path(output).write_bytes(b'clip')

        crossfades = []

        def fake_crossfade(ffmpeg, inputs, durations, output, temp_dir, seconds):
            crossfades.append(len(inputs))
            Path(output).write_bytes(b'crossfaded clips')

        def fake_run(command, **kwargs):
            Path(command[-1]).write_bytes(b'final output')

        with patch('apps.video_editor.services.render._ffmpeg_path', return_value='ffmpeg'), \
                patch('apps.video_editor.services.graphics.render_graphic', side_effect=fake_graphic), \
                patch('apps.video_editor.services.render._normalize_graphic', side_effect=fake_normalize), \
                patch('apps.video_editor.services.render._render_one_clip', side_effect=fake_clip), \
                patch('apps.video_editor.services.render._render_crossfade', side_effect=fake_crossfade), \
                patch('apps.video_editor.services.render._run', side_effect=fake_run):
            render_job(render.pk)
        self.assertEqual([item[1]['effect'] for item in calls], ['none', 'vivid'])
        self.assertEqual(crossfades, [2])

    def test_incompatible_auto_crossfade_preserves_draft_without_partial_apply(self):
        self.add_transcript()
        job = enqueue_draft(self.asset, include_graphics=True, auto_approve=True)
        response = self.draft_response(suggestions=[{
            'title': 'Single valid moment', 'start_seconds': 1, 'end_seconds': 3,
            'rationale': 'Supported by synthetic evidence.',
        }])
        self.run_fake_draft(job, response)
        job.refresh_from_db()
        draft = VideoDraft.objects.get(job=job)
        suggestion = draft.suggestions.get()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        self.assertIn('at least two included clips', job.message)
        self.assertIn('no render was queued', job.message)
        self.assertFalse(draft.render_proposal_approved)
        self.assertTrue(draft.render_proposal_blocked_reason)
        self.assertIsNone(suggestion.applied_clip_id)
        self.assertEqual(self.project.clips.count(), 0)
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())
        self.client.post(reverse(
            'video_approve_draft_render_proposal', args=[self.project.pk, draft.pk],
        ))
        draft.refresh_from_db()
        self.assertFalse(draft.render_proposal_approved)

    def test_short_clip_auto_crossfade_preserves_all_suggestions_for_review(self):
        self.add_transcript()
        job = enqueue_draft(self.asset, include_graphics=True, auto_approve=True)
        response = self.draft_response(suggestions=[
            {
                'title': 'Too short for transition', 'start_seconds': 1, 'end_seconds': 1.4,
                'rationale': 'Synthetic evidence.',
            },
            {
                'title': 'Long enough', 'start_seconds': 5, 'end_seconds': 7,
                'rationale': 'Synthetic evidence.',
            },
        ])
        self.run_fake_draft(job, response)
        job.refresh_from_db()
        draft = VideoDraft.objects.get(job=job)
        self.assertEqual(draft.suggestions.count(), 2)
        self.assertIn('at least 0.5 seconds', job.message)
        self.assertFalse(draft.render_proposal_approved)
        self.assertEqual(self.project.clips.count(), 0)
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())

    def test_short_targeted_boundary_blocks_autoapproval_without_dropping_plan(self):
        self.add_transcript()
        job = enqueue_draft(self.asset, include_graphics=True, auto_approve=True)
        proposal = {
            **MODEL_PROPOSAL,
            'transition': 'none',
            'targeted_transitions': [{
                'after_suggestion_index': 1, 'before_suggestion_index': 2,
                'transition': 'crossfade',
            }],
        }
        response = self.draft_response(
            suggestions=[
                {
                    'title': 'Short but valid clip', 'start_seconds': 1, 'end_seconds': 1.4,
                    'rationale': 'Synthetic evidence.',
                },
                {
                    'title': 'Valid neighboring clip', 'start_seconds': 5, 'end_seconds': 7,
                    'rationale': 'Synthetic evidence.',
                },
            ],
            proposal=proposal,
        )
        self.run_fake_draft(job, response)
        job.refresh_from_db()
        draft = VideoDraft.objects.get(job=job)
        self.assertEqual(draft.suggestions.count(), 2)
        self.assertIn('targeted transition needs both referenced clips', draft.render_proposal_blocked_reason)
        self.assertFalse(draft.render_proposal_approved)
        self.assertEqual(self.project.clips.count(), 0)
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())

    def test_manual_proposal_requires_review_and_does_not_queue_render(self):
        self.add_transcript()
        job = enqueue_draft(self.asset, include_graphics=True)
        self.run_fake_draft(job)
        draft = VideoDraft.objects.get(job=job)
        self.assertFalse(draft.render_proposal_approved)
        self.assertEqual(self.project.clips.count(), 0)
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())

        response = self.client.post(reverse(
            'video_approve_draft_render_proposal', args=[self.project.pk, draft.pk],
        ))
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertTrue(draft.render_proposal_approved)
        detail = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.context['render_form']['intro_graphic'].value(), 'remotion.pulse')
        self.assertEqual(detail.context['render_form']['outro_graphic'].value(), 'hyperframes.arcade')
        self.assertEqual(len(detail.context['targeted_effect_rows']), 0)
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())

    def test_revoke_approved_transition_after_reorder_unblocks_future_export(self):
        self.add_transcript()
        older_job = VideoJob.objects.create(
            project=self.project, asset=self.asset, job_type=VideoJob.DRAFT,
            status=VideoJob.COMPLETED,
        )
        older_draft = VideoDraft.objects.create(
            job=older_job, model_name='older-fake', target_duration_seconds=60,
            facecam_sync_offset_ms=0, render_proposal={
                'effect': 'none', 'transition': 'none',
                'graphics': {'intro': None, 'outro': None},
            }, render_proposal_approved=True,
        )
        job = enqueue_draft(self.asset, include_graphics=True)
        proposal = {
            **MODEL_PROPOSAL,
            'effect': 'none',
            'transition': 'none',
            'targeted_transitions': [{
                'after_suggestion_index': 1,
                'before_suggestion_index': 2,
                'transition': 'crossfade',
            }],
        }
        self.run_fake_draft(job, self.draft_response(proposal=proposal))
        draft = VideoDraft.objects.get(job=job)
        approve_url = reverse(
            'video_approve_draft_render_proposal', args=[self.project.pk, draft.pk],
        )
        self.assertEqual(self.client.post(approve_url).status_code, 302)
        draft.refresh_from_db()
        self.assertTrue(draft.render_proposal_approved)
        detail = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertContains(detail, 'Revoke render-style approval')
        self.assertContains(detail, 'restore adjacency or revoke this proposal’s approval')
        self.assertContains(detail, 'csrfmiddlewaretoken')

        suggestions = list(draft.suggestions.order_by('position'))
        for suggestion in suggestions:
            response = self.client.post(reverse(
                'video_add_draft_suggestion', args=[self.project.pk, suggestion.pk],
            ))
            self.assertEqual(response.status_code, 302)
        first, second = list(self.project.clips.order_by('position'))

        queued_snapshot = enqueue_render(self.project, options=OPTIONS)
        frozen_snapshot = json.loads(json.dumps(queued_snapshot.render_snapshot))
        frozen_hash = queued_snapshot.render_snapshot_hash
        self.assertEqual(
            frozen_snapshot['targeted_transitions'],
            [{'after_clip_index': 0, 'transition': 'crossfade', 'duration_ms': 500}],
        )

        third = self.add_clip('9', '12', position=2)
        moved = self.client.post(reverse(
            'video_move_clip', args=[self.project.pk, second.pk, 'down'],
        ))
        self.assertEqual(moved.status_code, 302)
        self.assertEqual(
            list(self.project.clips.order_by('position').values_list('pk', flat=True)),
            [first.pk, third.pk, second.pk],
        )
        with self.assertRaisesRegex(ValidationError, 'adjacent in the included clip order'):
            enqueue_render(self.project, options=OPTIONS)
        self.assertEqual(VideoJob.objects.filter(job_type=VideoJob.RENDER).count(), 1)

        other_project = VideoProject.objects.create(name='Different project')
        wrong_scope = self.client.post(reverse(
            'video_revoke_draft_render_proposal', args=[other_project.pk, draft.pk],
        ))
        self.assertEqual(wrong_scope.status_code, 404)
        draft.refresh_from_db()
        self.assertTrue(draft.render_proposal_approved)

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_response = csrf_client.post(reverse(
            'video_revoke_draft_render_proposal', args=[self.project.pk, draft.pk],
        ))
        self.assertEqual(csrf_response.status_code, 403)
        draft.refresh_from_db()
        self.assertTrue(draft.render_proposal_approved)

        revoke_url = reverse(
            'video_revoke_draft_render_proposal', args=[self.project.pk, draft.pk],
        )
        self.assertEqual(self.client.post(revoke_url).status_code, 302)
        draft.refresh_from_db()
        self.assertFalse(draft.render_proposal_approved)
        self.assertEqual(draft.suggestions.count(), 2)
        self.assertEqual(self.project.clips.count(), 3)
        detail = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertNotContains(detail, 'Revoke render-style approval')
        self.assertContains(detail, 'Manual render-form choices remain available.')
        self.assertIn(older_draft, detail.context['approved_render_proposals'])
        older_draft.refresh_from_db()
        self.assertTrue(older_draft.render_proposal_approved)

        queued_snapshot.refresh_from_db()
        self.assertEqual(queued_snapshot.render_snapshot, frozen_snapshot)
        self.assertEqual(queued_snapshot.render_snapshot_hash, frozen_hash)
        queued_snapshot.status = VideoJob.COMPLETED
        queued_snapshot.save(update_fields=['status'])

        future_render = enqueue_render(
            self.project, options={**OPTIONS, 'effect': 'vivid'},
        )
        self.assertEqual(future_render.render_snapshot['options']['effect'], 'vivid')
        self.assertNotIn('targeted_effects', future_render.render_snapshot)
        self.assertNotIn('targeted_transitions', future_render.render_snapshot)

    def test_late_invalid_chunk_rolls_back_model_clips_proposal_and_render(self):
        self.asset.duration_seconds = Decimal('600')
        self.asset.save(update_fields=['duration_seconds'])
        self.add_transcript(('1', '2'), ('301', '302'))
        job = enqueue_draft(self.asset, include_graphics=True, auto_approve=True)
        valid_first = self.draft_response(suggestions=[{
            'title': 'First', 'start_seconds': 1, 'end_seconds': 2,
            'rationale': 'Evidence.',
        }])
        invalid_second = json.dumps({
            'suggestions': [{
                'title': 'Second-chunk suggestion', 'start_seconds': 301, 'end_seconds': 302,
                'rationale': 'Synthetic evidence.',
            }],
            'targeted_effects': [{'suggestion_index': 2, 'effect': 'vivid'}],
            'targeted_transitions': [],
        })
        with patch('apps.video_editor.services.drafting.OllamaService') as service:
            service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
            service.return_value.chat_messages.side_effect = [
                OllamaChatResponse(content=valid_first),
                OllamaChatResponse(content=invalid_second),
            ]
            self.assertTrue(run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertFalse(VideoDraft.objects.exists())
        self.assertFalse(DraftSuggestion.objects.exists())
        self.assertFalse(self.project.clips.exists())
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())


@skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/FFprobe are unavailable')
class SyntheticFFmpegGraphicsAssemblyTests(TestCase):
    def test_generated_segments_normalize_and_crossfade_with_silent_graphics_audio(self):
        ffmpeg = shutil.which('ffmpeg')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / 'stage'
            stage.mkdir()
            generated = []
            for index, color in enumerate(('0x204060', '0x804020')):
                source = stage / f'source-{index}.mp4'
                subprocess.run([
                    ffmpeg, '-hide_banner', '-loglevel', 'error', '-y',
                    '-f', 'lavfi', '-i', f'color=c={color}:s=64x64:r=30:d=1',
                    '-f', 'lavfi', '-i', f'sine=frequency={440 + index * 100}:duration=1',
                    '-shortest', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
                    '-c:a', 'aac', str(source),
                ], check=True, capture_output=True, timeout=60)
                generated.append(source)

            normalized = stage / 'silent-graphic.mp4'
            _normalize_graphic(ffmpeg, generated[0], normalized, 2)
            normalized_meta = probe_media(normalized)
            self.assertEqual((normalized_meta['width'], normalized_meta['height']), (1920, 1080))
            self.assertTrue(normalized_meta['audio_codec'])
            self.assertAlmostEqual(float(normalized_meta['duration_seconds']), 2, delta=0.15)
            decoded_audio = subprocess.run([
                ffmpeg, '-v', 'error', '-i', str(normalized), '-map', '0:a:0',
                '-ac', '1', '-ar', '8000', '-f', 'f32le', '-',
            ], check=True, capture_output=True, timeout=60).stdout
            sample_count = len(decoded_audio) // 4
            samples = struct.unpack(
                f'<{sample_count}f', decoded_audio[:sample_count * 4],
            )
            self.assertLess(math.sqrt(sum(sample * sample for sample in samples) / len(samples)), 0.001)

            clip_inputs = []
            for index, source in enumerate(generated):
                clip_input = stage / f'clip-{index}.mp4'
                _normalize_graphic(ffmpeg, source, clip_input, 1)
                clip_inputs.append(clip_input)
            joined = stage / 'crossfaded-clips.mp4'
            _render_crossfade(
                ffmpeg, clip_inputs, [Decimal('1'), Decimal('1')],
                joined, stage, 0.5,
            )
            joined_meta = probe_media(joined)
            self.assertEqual((joined_meta['width'], joined_meta['height']), (1920, 1080))
            self.assertTrue(joined_meta['video_codec'])
            self.assertTrue(joined_meta['audio_codec'])
            self.assertAlmostEqual(float(joined_meta['duration_seconds']), 1.5, delta=0.2)
            subprocess.run(
                [ffmpeg, '-v', 'error', '-i', str(joined), '-f', 'null', '-'],
                check=True, capture_output=True, timeout=60,
            )
