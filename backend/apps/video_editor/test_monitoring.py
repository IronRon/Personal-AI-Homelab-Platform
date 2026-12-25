"""Synthetic cohort snapshots and bounded retained-event observations."""
from datetime import datetime, timedelta, timezone
import tempfile
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from apps.core.diagnostics import log_event
from .models import VideoJob, VideoProject, VideoRun, VideoRunPhase
from .services import monitoring


class MonitoringTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
        self.project = VideoProject.objects.create(name='secret /private/path')

    def test_cohorts_retries_utc_bounds_duration_and_privacy(self):
        created = self.now - timedelta(days=1)
        run = VideoRun.objects.create(project=self.project, idempotency_key='secret',
                                      created_at=created)
        VideoRun.objects.filter(pk=run.pk).update(status=VideoRun.AWAITING_DECISION)
        phase = VideoRunPhase.objects.create(run=run, name='draft', position=0)
        VideoJob.objects.create(project=self.project, phase=phase, status=VideoJob.FAILED,
                                created_at=created, started_at=created, completed_at=created + timedelta(seconds=5),
                                error_message='private prompt /private/path')
        VideoJob.objects.create(project=self.project, phase=phase, status=VideoJob.COMPLETED,
                                created_at=created, started_at=created + timedelta(seconds=10), completed_at=created)
        VideoJob.objects.create(project=self.project, status='not-real',
                                created_at=self.now - timedelta(days=90))
        VideoJob.objects.create(project=self.project, status=VideoJob.CANCELLED,
                                created_at=self.now - timedelta(days=90, microseconds=1))
        VideoJob.objects.create(project=self.project, status=VideoJob.CANCELLED,
                                created_at=self.now + timedelta(microseconds=1))
        with patch.object(monitoring.timezone, 'now', return_value=self.now):
            dto = monitoring.aggregate_snapshot()
        self.assertEqual(dto['runs']['rows_examined'], 1)
        self.assertEqual(dto['runs']['groups'][0]['status'], 'awaiting_decision')
        self.assertEqual(dto['jobs']['rows_examined'], 3)
        groups = {item['status']: item for item in dto['jobs']['groups']}
        self.assertEqual(groups['unknown']['count'], 1)
        self.assertEqual(groups['failed']['utc_day'], '2026-01-09')
        self.assertEqual(groups['failed']['duration_sample_size'], 1)
        self.assertEqual(groups['failed']['mean_duration_seconds'], 5)
        self.assertIsNone(groups['completed']['mean_duration_seconds'])
        self.assertNotIn('private', repr(dto))
        self.assertNotIn('secret', repr(dto))

    def test_cap_and_independent_query_failure(self):
        for _ in range(3):
            VideoJob.objects.create(project=self.project, status=VideoJob.COMPLETED)
        with patch.object(monitoring, 'MAX_ROWS_PER_COHORT', 2):
            dto = monitoring.aggregate_snapshot()
        self.assertEqual(dto['jobs']['availability'], 'incomplete')
        self.assertEqual(dto['jobs']['rows_examined'], 2)
        with patch.object(VideoRun.objects, 'filter', side_effect=RuntimeError('private')):
            dto = monitoring.aggregate_snapshot()
        self.assertEqual(dto['runs']['availability'], 'unavailable')
        self.assertEqual(dto['jobs']['availability'], 'complete')
        self.assertNotIn('private', repr(dto))

    def test_setting_contract(self):
        for value in (1, 366, '1', '30', '90', '366'):
            with self.subTest(value=value), override_settings(MONITORING_AGGREGATE_LOOKBACK_DAYS=value):
                dto = monitoring.aggregate_snapshot()
                self.assertEqual((dto['lookback_days'], dto['lookback_config']), (int(value), 'configured'))
                self.assertEqual(dto['availability'], 'complete')
        with patch.object(monitoring, 'settings', object()):
            dto = monitoring.aggregate_snapshot()
            self.assertEqual((dto['lookback_days'], dto['lookback_config']), (90, 'default'))

    def test_invalid_configuration_is_unavailable_without_queries(self):
        for value in (0, 367, True, False, None, 1.0, '0', '367', '01', ' 30', '30 ',
                      '+30', '-1', '1.0', 'a', '１２', '9' * 1000, ''):
            with self.subTest(value=value), override_settings(MONITORING_AGGREGATE_LOOKBACK_DAYS=value), \
                 patch.object(VideoRun.objects, 'filter') as runs, \
                 patch.object(VideoJob.objects, 'filter') as jobs:
                dto = monitoring.aggregate_snapshot()
                runs.assert_not_called()
                jobs.assert_not_called()
                self.assertEqual((dto['availability'], dto['lookback_config']), ('unavailable', 'invalid'))
                self.assertIsNone(dto['lookback_days'])
                self.assertIsNone(dto['start_at'])
                for cohort in ('runs', 'jobs'):
                    self.assertEqual(dto[cohort], {
                        'availability': 'unavailable', 'rows_examined': None, 'groups': [],
                    })


class WorkerObservationTests(SimpleTestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)

    def observe(self, *, events=(), truncated=False, unavailable=False, next_offset=None):
        response = {'events': list(events), 'truncated': truncated,
                    'unavailable': unavailable, 'next_offset': next_offset}
        with patch.object(monitoring.timezone, 'now', return_value=self.now), \
             patch.object(monitoring, 'read_events', return_value=response) as reader:
            dto = monitoring.worker_observation()
        reader.assert_called_once_with(component='video_editor', limit=200)
        self.assertEqual(dto['label'], 'last recorded activity')
        self.assertFalse(any(key in dto for key in ('healthy', 'dead', 'present', 'worker_alive')))
        return dto

    def test_empty_and_unavailable(self):
        empty = self.observe()
        self.assertEqual((empty['availability'], empty['freshness']), ('unknown', 'unknown'))
        self.assertIsNone(empty['observed_at'])
        unavailable = self.observe(unavailable=True)
        self.assertEqual(unavailable['availability'], 'unavailable')
        self.assertIsNone(unavailable['truncated'])
        with patch.object(monitoring, 'read_events', side_effect=RuntimeError('secret')):
            result = monitoring.worker_observation()
        self.assertEqual(result['availability'], 'unavailable')
        self.assertNotIn('secret', repr(result))

    def test_truncation_stale_recent_future_and_privacy(self):
        stale = (self.now - timedelta(days=2)).isoformat()
        events = [
            {'event_type': 'job.started', 'timestamp': self.now.isoformat()},
            {'event_type': 'worker.started', 'timestamp': stale, 'fields': {'secret': '/private/path'}},
            {'event_type': 'worker.completed', 'timestamp': self.now.isoformat()},
        ]
        dto = self.observe(events=events, truncated=True)
        self.assertEqual((dto['availability'], dto['freshness']), ('truncated', 'stale'))
        self.assertEqual((dto['event_type'], dto['observed_at']), ('worker.started', stale))
        self.assertNotIn('private', repr(dto))
        self.assertEqual(self.observe(next_offset=200)['availability'], 'truncated')
        recent = self.observe(events=[{'event_type': 'worker.failed', 'timestamp': self.now.isoformat()}])
        self.assertEqual((recent['availability'], recent['freshness']), ('available', 'recent'))
        future = self.observe(events=[{'event_type': 'worker.completed',
                                       'timestamp': (self.now + timedelta(seconds=1)).isoformat()}])
        self.assertEqual(future['freshness'], 'unknown')
        invalid = self.observe(events=[{'event_type': 'worker.started', 'timestamp': 'not-a-time'}])
        self.assertEqual(invalid['availability'], 'unavailable')

    def test_retained_core_event_reader(self):
        with tempfile.TemporaryDirectory(prefix='video-worker-observation-') as root, \
             override_settings(DIAGNOSTICS_DIR=root):
            self.assertTrue(log_event('worker.started', 'video_editor'))
            self.assertTrue(log_event('worker.completed', 'video_editor'))
            dto = monitoring.worker_observation()
        self.assertEqual(dto['event_type'], 'worker.completed')
        self.assertEqual(dto['availability'], 'available')
        self.assertEqual(dto['freshness'], 'recent')
