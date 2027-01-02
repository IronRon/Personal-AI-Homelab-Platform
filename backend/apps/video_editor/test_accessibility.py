from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from apps.core.owner_test_support import OwnerTestCase

from .models import MediaAsset, VideoClip, VideoJob, VideoPairing, VideoProject


class VideoAccessibilityTests(OwnerTestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Accessible edits')
        self.gameplay = self.asset(MediaAsset.GAMEPLAY, 'synthetic-gameplay.mp4')

    def asset(self, role, name, audio_codec=''):
        return MediaAsset.objects.create(
            project=self.project,
            role=role,
            original_filename=name,
            relative_path=f'projects/{self.project.pk}/{name}',
            sha256='a' * 64,
            duration_seconds=Decimal('120.000'),
            video_codec='h264',
            audio_codec=audio_codec,
        )

    def test_project_creation_errors_keep_values_and_link_to_invalid_input(self):
        long_name = 'Preserved project name ' * 10
        response = self.client.post(reverse('video_project_create'), {
            'name': long_name,
            'description': 'Keep this description',
            'target_duration_seconds': '1800',
            'review_mode': VideoProject.REVIEW_MANUAL,
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, long_name)
        self.assertContains(response, 'Keep this description')
        self.assertContains(response, 'id="id_project_name"')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertContains(response, 'aria-describedby="id_project_name_errors"')
        self.assertContains(
            response,
            'href="#id_project_name">Name',
            html=False,
        )
        self.assertFalse(VideoProject.objects.filter(name=long_name).exists())

    def test_invalid_pairing_keeps_offset_and_associates_the_error(self):
        camera = self.asset(MediaAsset.FACECAM, 'synthetic-facecam.mp4')

        response = self.client.post(
            reverse('video_update_gameplay_pairing', args=[self.project.pk, self.gameplay.pk]),
            {'facecam_asset': camera.pk, 'sync_offset_ms': '50000000'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="50000000"')
        self.assertContains(response, f'id="id_pairing_{self.gameplay.pk}_sync_offset_ms"')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertContains(
            response,
            f'aria-describedby="id_pairing_{self.gameplay.pk}_sync_offset_ms_errors"',
        )
        self.assertFalse(VideoPairing.objects.filter(gameplay_asset=self.gameplay).exists())

    def test_invalid_add_and_edit_clip_values_are_retained_without_writing(self):
        add_response = self.client.post(
            reverse('video_add_clip', args=[self.project.pk]),
            {
                'gameplay_asset': self.gameplay.pk,
                'title': 'Invalid synthetic moment',
                'start_seconds': '25.5',
                'end_seconds': '25',
            },
        )

        self.assertEqual(add_response.status_code, 200)
        self.assertContains(add_response, 'Invalid synthetic moment')
        self.assertContains(add_response, 'value="25.5"')
        self.assertContains(add_response, 'aria-invalid="true"')
        self.assertEqual(VideoClip.objects.count(), 0)

        clip = VideoClip.objects.create(
            project=self.project, gameplay_asset=self.gameplay, title='Existing edit',
            start_seconds=10, end_seconds=20,
        )
        edit_response = self.client.post(
            reverse('video_edit_clip', args=[self.project.pk, clip.pk]),
            {
                'gameplay_asset': self.gameplay.pk,
                'title': 'Retained attempted title',
                'start_seconds': '14',
                'end_seconds': '13',
            },
        )

        self.assertEqual(edit_response.status_code, 200)
        self.assertContains(edit_response, 'Retained attempted title')
        self.assertContains(
            edit_response,
            f'aria-describedby="id_clip_{clip.pk}_end_seconds_errors"',
        )
        self.assertContains(edit_response, f'href="#id_clip_{clip.pk}_end_seconds"')
        clip.refresh_from_db()
        self.assertEqual((clip.title, clip.start_seconds, clip.end_seconds), (
            'Existing edit', Decimal('10'), Decimal('20'),
        ))

    def test_invalid_clip_edit_opens_disclosure_and_links_to_visible_error(self):
        clip = VideoClip.objects.create(
            project=self.project, gameplay_asset=self.gameplay, title='Closed disclosure',
            start_seconds=10, end_seconds=20,
        )

        response = self.client.post(
            reverse('video_edit_clip', args=[self.project.pk, clip.pk]),
            {
                'gameplay_asset': self.gameplay.pk,
                'title': 'Attempted title',
                'start_seconds': '18',
                'end_seconds': '17',
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<details open><summary>Edit clip 1: {clip.title}</summary>',
            html=False,
        )
        self.assertContains(response, f'href="#id_clip_{clip.pk}_end_seconds"')
        self.assertContains(response, f'id="id_clip_{clip.pk}_end_seconds_errors"')

    def test_foreign_clip_source_error_is_rendered_and_linked_without_changing_source(self):
        clip = VideoClip.objects.create(
            project=self.project, gameplay_asset=self.gameplay, title='Source remains locked',
            start_seconds=10, end_seconds=20,
        )
        foreign_project = VideoProject.objects.create(name='Other clip project')
        foreign_asset = MediaAsset.objects.create(
            project=foreign_project,
            role=MediaAsset.GAMEPLAY,
            original_filename='foreign-source.mp4',
            relative_path=f'projects/{foreign_project.pk}/foreign-source.mp4',
            sha256='c' * 64,
            duration_seconds=Decimal('90'),
            video_codec='h264',
        )

        response = self.client.post(
            reverse('video_edit_clip', args=[self.project.pk, clip.pk]),
            {
                'gameplay_asset': foreign_asset.pk,
                'title': 'Attempted source change',
                'start_seconds': '12',
                'end_seconds': '22',
            },
        )

        error_id = f'id_clip_{clip.pk}_gameplay_asset_errors'
        form_id = f'clip-edit-form-{clip.pk}'
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'type="hidden" name="gameplay_asset"')
        self.assertContains(response, f'<ul class="video-error" id="{error_id}" tabindex="-1">', html=False)
        self.assertContains(response, f'href="#{form_id}"')
        self.assertRegex(
            response.content.decode(),
            rf'<form id="{form_id}"[^>]*tabindex="-1" aria-describedby="{error_id}"',
        )
        self.assertContains(response, f'aria-describedby="{error_id}"')
        self.assertContains(response, 'Select a valid choice')
        clip.refresh_from_db()
        self.assertEqual((clip.gameplay_asset_id, clip.title, clip.start_seconds, clip.end_seconds), (
            self.gameplay.pk, 'Source remains locked', Decimal('10'), Decimal('20'),
        ))

    def test_invalid_ollama_form_retains_selections_and_has_associated_errors(self):
        response = self.client.post(
            reverse('video_generate_ollama_draft', args=[self.project.pk]),
            {
                'gameplay_asset': self.gameplay.pk,
                'include_vision': 'on',
                'auto_approve': 'on',
                'intro': 'arcade',
                'outro': 'none',
                'bumper_seconds': '3',
                'transition': 'none',
                'effect': 'not-a-preset',
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'<option value="{self.gameplay.pk}" selected>', html=False)
        self.assertRegex(
            response.content.decode(),
            r'<input[^>]*name="include_vision"[^>]*checked',
        )
        self.assertRegex(
            response.content.decode(),
            r'<input[^>]*name="auto_approve"[^>]*checked',
        )
        self.assertContains(response, '<option value="arcade" selected>', html=False)
        self.assertContains(response, '<option value="3" selected>', html=False)
        self.assertContains(response, 'id="id_draft_effect"')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertContains(response, 'aria-describedby="id_draft_effect_errors"')
        self.assertContains(response, 'href="#id_draft_effect"')
        self.assertContains(response, 'tabindex="-1" autofocus')
        self.assertFalse(VideoJob.objects.filter(project=self.project, job_type=VideoJob.DRAFT).exists())
        self.assertFalse(VideoClip.objects.exists())

    def test_foreign_draft_asset_error_links_to_actual_control_without_leaking_choice(self):
        foreign_project = VideoProject.objects.create(name='Other synthetic project')
        foreign_asset = MediaAsset.objects.create(
            project=foreign_project,
            role=MediaAsset.GAMEPLAY,
            original_filename='foreign-gameplay.mp4',
            relative_path=f'projects/{foreign_project.pk}/foreign-gameplay.mp4',
            sha256='b' * 64,
            duration_seconds=Decimal('90'),
            video_codec='h264',
        )

        response = self.client.post(
            reverse('video_generate_ollama_draft', args=[self.project.pk]),
            {'gameplay_asset': foreign_asset.pk, 'effect': 'unknown'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="id_ollama_draft_gameplay_asset"')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertContains(response, 'href="#id_ollama_draft_gameplay_asset"')
        self.assertRegex(
            response.content.decode(),
            r'aria-describedby="[^"]*id_draft_gameplay_asset_errors',
        )
        self.assertNotContains(response, 'foreign-gameplay.mp4')
        self.assertFalse(VideoJob.objects.filter(project=self.project, job_type=VideoJob.DRAFT).exists())

    def test_invalid_legacy_offset_retains_value_without_changing_project(self):
        self.project.facecam_sync_offset_ms = 250
        self.project.save(update_fields=['facecam_sync_offset_ms'])
        revision = self.project.workflow_revision

        response = self.client.post(
            reverse('video_update_sync', args=[self.project.pk]),
            {'facecam_sync_offset_ms': '50000000'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="50000000"')
        self.assertContains(response, 'id="id_sync_facecam_sync_offset_ms"')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertRegex(
            response.content.decode(),
            r'aria-describedby="[^"]*id_sync_facecam_sync_offset_ms_errors',
        )
        self.assertContains(response, 'href="#id_sync_facecam_sync_offset_ms"')
        self.assertContains(response, 'tabindex="-1" autofocus')
        self.project.refresh_from_db()
        self.assertEqual(self.project.facecam_sync_offset_ms, 250)
        self.assertEqual(self.project.workflow_revision, revision)

    def test_invalid_frame_interval_is_bound_to_the_project_asset_form(self):
        frame_asset = self.asset(MediaAsset.OTHER, 'synthetic-frame-source.mp4')

        response = self.client.post(
            reverse('video_extract_frames', args=[self.project.pk, frame_asset.pk]),
            {'interval_seconds': '0'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="0"')
        self.assertContains(response, f'id="id_frame_{self.gameplay.pk}_interval_seconds"')
        self.assertContains(response, f'id="id_frame_{frame_asset.pk}_interval_seconds"')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertContains(
            response,
            f'aria-describedby="id_frame_{frame_asset.pk}_interval_seconds_errors"',
        )
        self.assertContains(response, f'href="#id_frame_{frame_asset.pk}_interval_seconds"')
        self.assertContains(response, 'tabindex="-1" autofocus')
        self.assertFalse(VideoJob.objects.filter(
            project=self.project, asset=frame_asset, job_type=VideoJob.EXTRACT_FRAMES,
        ).exists())

    def test_frame_interval_over_frame_cap_is_a_bound_field_error(self):
        long_asset = self.asset(MediaAsset.OTHER, 'synthetic-long-source.mp4')
        long_asset.duration_seconds = Decimal('301')
        long_asset.save(update_fields=['duration_seconds'])

        response = self.client.post(
            reverse('video_extract_frames', args=[self.project.pk, long_asset.pk]),
            {'interval_seconds': '1'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="1"')
        self.assertContains(response, 'choose a larger interval', html=False)
        self.assertContains(
            response,
            f'aria-describedby="id_frame_{long_asset.pk}_interval_seconds_errors"',
        )
        self.assertContains(response, f'href="#id_frame_{long_asset.pk}_interval_seconds"')
        self.assertFalse(VideoJob.objects.filter(
            project=self.project, asset=long_asset, job_type=VideoJob.EXTRACT_FRAMES,
        ).exists())

    def test_invalid_render_options_retain_valid_choices_and_do_not_queue(self):
        VideoClip.objects.create(
            project=self.project, gameplay_asset=self.gameplay, title='Render test',
            start_seconds=1, end_seconds=5,
        )

        response = self.client.post(
            reverse('video_render_project', args=[self.project.pk]),
            {
                'intro': 'unknown',
                'outro': 'arcade',
                'bumper_seconds': '3',
                'transition': 'fade_black',
                'effect': 'vivid',
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<option value="arcade" selected>', html=False)
        self.assertContains(response, '<option value="3" selected>', html=False)
        self.assertContains(response, '<option value="fade_black" selected>', html=False)
        self.assertContains(response, '<option value="vivid" selected>', html=False)
        self.assertContains(response, 'id="id_render_intro"')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertContains(response, 'aria-describedby="id_render_intro_errors"')
        self.assertContains(response, 'href="#id_render_intro"')
        self.assertContains(response, 'tabindex="-1" autofocus')
        self.assertFalse(VideoJob.objects.filter(
            project=self.project, job_type=VideoJob.RENDER,
        ).exists())

    def test_invalid_audio_thresholds_are_retained_and_field_associated(self):
        audio_asset = self.asset(
            MediaAsset.GAMEPLAY, 'synthetic-audio-gameplay.mp4', audio_codec='aac',
        )

        response = self.client.post(
            reverse('video_analyze_audio', args=[self.project.pk, audio_asset.pk]),
            {'loud_threshold_db': '-30.0', 'quiet_threshold_db': '-20.0'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="-30.0"')
        self.assertContains(response, 'value="-20.0"')
        self.assertContains(response, 'The quiet threshold must be lower')
        self.assertContains(response, f'id="id_audio_{audio_asset.pk}_quiet_threshold_db"')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertContains(
            response,
            f'aria-describedby="id_audio_{audio_asset.pk}_quiet_threshold_db_errors"',
        )
        self.assertFalse(VideoJob.objects.filter(
            project=self.project, job_type=VideoJob.ANALYZE_AUDIO,
        ).exists())

    def test_clip_order_inclusion_and_job_failure_are_explicit(self):
        first = VideoClip.objects.create(
            project=self.project, gameplay_asset=self.gameplay, title='First moment',
            start_seconds=1, end_seconds=5, position=0, included=True,
        )
        second = VideoClip.objects.create(
            project=self.project, gameplay_asset=self.gameplay, title='Excluded moment',
            start_seconds=10, end_seconds=15, position=1, included=False,
        )
        VideoJob.objects.create(
            project=self.project, asset=self.gameplay, job_type=VideoJob.RENDER,
            status=VideoJob.FAILED, message='Render stopped', error_message='Synthetic failure',
        )

        response = self.client.get(reverse('video_project_detail', args=[self.project.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<ol class="video-clip-list" aria-label="Clips in export order">', html=False)
        self.assertContains(response, 'Included in export')
        self.assertContains(response, 'Excluded from export')
        self.assertContains(response, f'aria-label="Exclude clip 1: {first.title}"')
        self.assertContains(response, f'aria-label="Include clip 2: {second.title}"')
        self.assertLess(
            response.content.index(b'First moment'),
            response.content.index(b'Excluded moment'),
        )
        self.assertContains(response, 'Status: Failed. Render stopped')
        self.assertContains(response, (
            'role="alert">Failure: This video job failed. Check local tools, model setup, '
            'source availability and storage, then queue it again. '
            'An administrator can inspect private diagnostics.'
        ))
        self.assertNotContains(response, 'Synthetic failure')
        self.assertContains(response, 'refresh this page to see the latest status')
