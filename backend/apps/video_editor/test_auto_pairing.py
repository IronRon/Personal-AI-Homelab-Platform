from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.test import SimpleTestCase

from .models import MediaAsset, VideoPairing
from .services.pairing import (
    aligned_source_time, decide_facecam_pair, decide_gameplay_chronology,
    suggest_facecam_pair, suggest_filename_role,
)


START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def asset(role=MediaAsset.GAMEPLAY, timestamp=START, duration=Decimal('100'), name='file.mp4'):
    return MediaAsset(project_id=1, role=role, original_filename=name,
                      recording_created_at=timestamp, duration_seconds=duration)


class FilenameRoleTests(SimpleTestCase):
    def test_literal_case_insensitive_substrings(self):
        for name, role, reason in (
            ('my-GAMEPLAY-video.mp4', 'gameplay', 'gameplay'),
            ('webCAMERA1.mp4', 'facecam', 'camera'),
            ('gameplay-CAMERA.mp4', None, 'both'),
            ('facecam.mp4', None, 'neither'),
            ('capture.mp4', None, 'neither'),
        ):
            with self.subTest(name=name):
                result = suggest_filename_role(name)
                self.assertEqual((result.role, result.reason), (role, reason))
                self.assertEqual(result.requires_confirmation, role is None)

    def test_untrusted_paths_and_non_filenames_do_not_assign(self):
        for name in ('gameplay/file.mp4', r'camera\file.mp4', 'gameplay\0.mp4',
                     'camera' * 43, '', None, 4):
            with self.subTest(name=name):
                self.assertTrue(suggest_filename_role(name).requires_confirmation)
                self.assertIsNone(suggest_filename_role(name).role)


class ChronologyTests(SimpleTestCase):
    def test_orders_embedded_times_not_import_times(self):
        early = asset()
        late = asset(timestamp=START + timedelta(seconds=100))
        early.imported_at = START + timedelta(days=20)
        late.imported_at = START - timedelta(days=20)
        decision = decide_gameplay_chronology([late, early])
        self.assertEqual(decision.assets, (early, late))
        self.assertFalse(decision.requires_confirmation)
        self.assertIn('not proof', decision.reason)

    def test_missing_invalid_tied_and_overlapping_pause_without_reordering(self):
        cases = (
            (asset(timestamp=None), 'timestamp'),
            (asset(timestamp=START.replace(tzinfo=None)), 'timestamp'),
            (asset(timestamp=datetime(1969, 1, 1, tzinfo=timezone.utc)), 'timestamp'),
            (asset(duration=None), 'duration'),
            (asset(duration=Decimal('NaN')), 'duration'),
            (asset(timestamp=START), 'tied'),
            (asset(timestamp=START + timedelta(seconds=99)), 'overlap'),
        )
        for other, reason in cases:
            with self.subTest(reason=reason, other=other):
                original = (other, asset())
                result = decide_gameplay_chronology(original)
                self.assertTrue(result.requires_confirmation)
                self.assertEqual(result.assets, original)
                self.assertIn(reason, result.reason.lower())

    def test_empty_and_single_missing_timestamp(self):
        self.assertFalse(decide_gameplay_chronology([]).requires_confirmation)
        self.assertTrue(decide_gameplay_chronology([asset(timestamp=None)]).requires_confirmation)

    def test_timezone_normalization_and_nested_overlap(self):
        zone = timezone(timedelta(hours=2))
        early = asset(timestamp=START.astimezone(zone), duration=Decimal('200'))
        late = asset(timestamp=START + timedelta(seconds=100), duration=Decimal('1'))
        self.assertTrue(decide_gameplay_chronology([late, early]).requires_confirmation)


class PairingDecisionTests(SimpleTestCase):
    def setUp(self):
        self.game = asset()
        self.camera = asset(MediaAsset.FACECAM)

    def decide(self, camera=None):
        return decide_facecam_pair(self.game, [self.camera if camera is None else camera])

    def test_high_confidence_criterion_and_offset_sign(self):
        self.camera.recording_created_at = START + timedelta(seconds=1)
        result = self.decide()
        self.assertEqual(result.camera, self.camera)
        self.assertEqual(result.confidence, 'high')
        self.assertFalse(result.requires_confirmation)
        self.assertIn('does not prove', result.reason)
        item = result.evidence[0]
        self.assertEqual(item.overlap_seconds, Decimal('99'))
        self.assertEqual(item.sync_offset_ms, 1000)
        self.assertEqual(aligned_source_time(Decimal('2'), item.sync_offset_ms), Decimal('3'))
        self.camera.recording_created_at = START - timedelta(seconds=1)
        self.assertEqual(self.decide().evidence[0].sync_offset_ms, -1000)

    def test_thresholds_and_submillisecond_offsets_pause(self):
        cases = (
            (timedelta(seconds=1, microseconds=1000), '100'),
            (timedelta(0), '98.999'),
            (timedelta(microseconds=1), '100'),
        )
        for delta, duration in cases:
            with self.subTest(delta=delta, duration=duration):
                self.camera.recording_created_at = START + delta
                self.camera.duration_seconds = Decimal(duration)
                self.assertTrue(self.decide().requires_confirmation)
        self.camera.recording_created_at = START - timedelta(seconds=1)
        self.camera.duration_seconds = Decimal('99')
        self.assertFalse(self.decide().requires_confirmation)
        self.assertEqual(self.decide().evidence[0].overlap_seconds, Decimal('98'))

    def test_missing_invalid_metadata_never_falls_back_to_import_time(self):
        for value in (None, Decimal('NaN'), Decimal('Infinity'), Decimal('-1'),
                      Decimal('0'), Decimal('1.0001'), Decimal('1000000000'),
                      '100', 100.0, True):
            with self.subTest(value=value):
                self.camera.duration_seconds = value
                self.camera.imported_at = self.game.imported_at
                decision = self.decide()
                self.assertTrue(decision.requires_confirmation)
                self.assertIsNone(decision.camera)
                self.assertIsNone(decision.evidence[0].sync_offset_ms)
        self.camera.duration_seconds = Decimal('100')
        for value in (None, START.replace(tzinfo=None), '2026-01-01', datetime(2101, 1, 1, tzinfo=timezone.utc)):
            self.camera.recording_created_at = value
            self.assertTrue(self.decide().requires_confirmation)
            self.assertIsNone(self.decide().evidence[0].camera_timestamp)

    def test_nonoverlap_and_twelve_hour_bound(self):
        self.camera.recording_created_at = START + timedelta(seconds=100)
        result = self.decide()
        self.assertIsNone(result.camera)
        self.assertEqual(result.evidence[0].overlap_seconds, 0)
        self.assertEqual(result.evidence[0].sync_offset_ms, 100000)
        self.camera.recording_created_at = START + timedelta(hours=12, microseconds=1)
        self.assertIsNone(self.decide().evidence[0].sync_offset_ms)
        self.assertIn('twelve hours', self.decide().evidence[0].reason)

    def test_all_candidates_shown_and_multiple_always_pause(self):
        worse = asset(MediaAsset.FACECAM, START + timedelta(seconds=5))
        result = decide_facecam_pair(self.game, [worse, self.camera])
        self.assertEqual(result.camera, self.camera)
        self.assertEqual(len(result.evidence), 2)
        self.assertTrue(result.requires_confirmation)
        tied = asset(MediaAsset.FACECAM)
        result = decide_facecam_pair(self.game, [tied, self.camera])
        self.assertIsNone(result.camera)
        self.assertTrue(result.requires_confirmation)
        self.assertIn('Equally', result.reason)
        self.assertTrue(decide_facecam_pair(self.game, []).requires_confirmation)

    def test_wrong_project_or_role_rejected_without_database_access(self):
        self.camera.project_id = 2
        with self.assertRaises(ValueError):
            self.decide()
        self.camera.project_id = 1
        self.camera.role = MediaAsset.GAMEPLAY
        with self.assertRaises(ValueError):
            self.decide()
        self.game.project_id = None
        with self.assertRaises(ValueError):
            decide_facecam_pair(self.game, [])

    def test_legacy_suggestion_keeps_its_own_confidence_and_offset(self):
        self.game.original_filename = 'session-07-gameplay.mp4'
        self.camera.original_filename = 'session-07-facecam.mp4'
        self.camera.pk = 1
        self.camera.recording_created_at = START + timedelta(seconds=2, milliseconds=500)
        other = asset(MediaAsset.FACECAM, timestamp=None, duration=Decimal('31'), name='unrelated-camera.mp4')
        other.pk = 2
        result = suggest_facecam_pair(self.game, [self.camera, other])
        self.assertIs(result['facecam_asset'], self.camera)
        self.assertEqual(result['confidence'], VideoPairing.HIGH)
        self.assertEqual(result['sync_offset_ms'], 2500)
        self.assertTrue(self.decide().requires_confirmation)
