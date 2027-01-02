import contextlib
import datetime as dt
import io
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import threading
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from . import diagnostics as d
from . import diagnostic_retention as r


def _lease_child(directory, ready, release):
    lease = r._Lease(Path(directory))
    ready.set()
    release.wait(10)
    lease.close()


def _crash_publish(directory):
    # No dotenv, providers, databases or developer paths in the child.
    import dotenv
    dotenv.load_dotenv = lambda *a, **k: False
    from django.conf import settings
    settings.DIAGNOSTICS_DIR = directory
    settings.DIAGNOSTICS_MAX_BYTES = 4096
    settings.DIAGNOSTICS_BACKUP_COUNT = 5
    settings.DIAGNOSTICS_LOCK_WAIT_MS = 250
    settings.DIAGNOSTICS_RETENTION_ENABLED = True
    settings.DIAGNOSTICS_RETENTION_ROUTINE_HOURS = 24
    settings.DIAGNOSTICS_RETENTION_WARNING_HOURS = 72
    settings.DIAGNOSTICS_RETENTION_CRITICAL_HOURS = 168
    settings.DIAGNOSTICS_RETENTION_INTERVAL_SECONDS = 60
    settings.DIAGNOSTICS_RETENTION_TICK_BYTES = 65536
    replace = os.replace

    def crash(source, target):
        result = replace(source, target)
        if Path(target).name == 'original':
            os._exit(19)
        return result

    with mock.patch.object(r.os, 'replace', side_effect=crash):
        r.maintain_diagnostics_tick(dry_run=False)


class RetentionTests(SimpleTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='retention-test-')
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / 'diagnostics'
        self.override = override_settings(
            DIAGNOSTICS_DIR=self.directory, DIAGNOSTICS_MAX_BYTES=4096,
            DIAGNOSTICS_BACKUP_COUNT=5, DIAGNOSTICS_LOCK_WAIT_MS=250,
            DIAGNOSTICS_RETENTION_ENABLED=True,
            DIAGNOSTICS_RETENTION_ROUTINE_HOURS=24,
            DIAGNOSTICS_RETENTION_WARNING_HOURS=72,
            DIAGNOSTICS_RETENTION_CRITICAL_HOURS=168,
            DIAGNOSTICS_RETENTION_INTERVAL_SECONDS=60,
            DIAGNOSTICS_RETENTION_TICK_BYTES=65536,
        )
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.notice = mock.patch.object(d, '_terminal_warn')
        self.notice.start()
        self.addCleanup(self.notice.stop)
        self.addCleanup(self._close_states)
        self.now = dt.datetime(2026, 12, 25, tzinfo=dt.timezone.utc)
        d._warning_time = 0
        d.request_id_context.set(None)
        self.assertTrue(d.log_event('job.started', 'worker'))
        self.path = self.directory / d._NAME
        self.path.write_bytes(b'')

    def _close_states(self):
        for key, state in list(r._states.items()):
            if key[0] == str(self.directory):
                state.close()
                r._states.pop(key, None)
        r._cursors.pop((str(self.directory), True), None)
        r._cursors.pop((str(self.directory), False), None)

    def row(self, severity='INFO', hours=0, **extra):
        event = dict(timestamp=(self.now - dt.timedelta(hours=hours)).isoformat(),
                     event_type='job.failed', component='worker', severity=severity)
        event.update(extra)
        return json.dumps(event, separators=(',', ':')).encode('ascii') + b'\n'

    def run_ticks(self, dry_run=False, limit=100):
        for _ in range(limit):
            result = r.maintain_diagnostics_tick(dry_run=dry_run, now=self.now)
            if result['status'] != 'progress':
                return result
        self.fail('synthetic retention did not finish within bounded ticks')

    def test_utc_boundaries_and_all_severity_tiers(self):
        for severity, cutoff in [('DEBUG', 24), ('INFO', 24), ('WARNING', 72),
                                 ('ERROR', 72), ('CRITICAL', 168)]:
            with self.subTest(severity=severity):
                old = self.row(severity, cutoff)
                kept = self.row(severity, cutoff - 0.001)
                future = self.row(severity, -1)
                self.path.write_bytes(old + kept + future)
                result = self.run_ticks()
                self.assertEqual(result['status'], 'completed')
                self.assertEqual(result['records_examined'], 3)
                self.assertEqual(result['expired_committed'], 1)
                self.assertEqual(result['future_records'], 1)
                self.assertEqual(result['bytes_reclaimed_committed'], len(old))
                self.assertEqual(self.path.read_bytes(), kept + future)
                self.assertFalse(list(self.directory.glob('.rotation-*')))

    def test_default_dry_run_keeps_existing_records_byte_for_byte(self):
        original = self.row(hours=100) + self.row('CRITICAL', hours=100)
        self.path.write_bytes(original)
        names = {path.name for path in self.directory.iterdir()}
        result = r.maintain_diagnostics_tick(now=self.now)
        self.assertEqual(result['status'], 'completed')
        self.assertTrue(result['dry_run'])
        self.assertEqual(result['expired_candidates'], 1)
        self.assertEqual(result['expired_committed'], 0)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual({path.name for path in self.directory.iterdir()}, names)

    def test_no_namespace_transition_and_no_event_name_inference(self):
        original = self.row('INFO', 25) + self.row('ERROR', 25)
        self.path.write_bytes(original)
        result = self.run_ticks()
        self.assertEqual(result['expired_committed'], 1)
        self.assertEqual(self.path.read_bytes(), self.row('ERROR', 25))
        self.assertFalse(any('legacy' in path.name for path in self.directory.iterdir()))

    def test_opaque_unknown_oversized_duplicate_and_partial_bytes_preserved(self):
        opaque = [
            b'{broken-private-secret\n',
            self.row(hours=100, event_type='future.event'),
            self.row(hours=100, severity='private-secret'),
            self.row(hours=100, timestamp='2020-01-01T00:00:00'),
            self.row(hours=100, timestamp='2020-01-01T01:00:00+01:00'),
            self.row(hours=100, fields={'prompt': 'private-secret'}),
            b'{"severity":"INFO","severity":"CRITICAL"}\n',
            b'x' * 90000 + b'\n',
        ]
        partial = b'private-secret-partial'
        with override_settings(DIAGNOSTICS_MAX_BYTES=200000):
            self.path.write_bytes(self.row(hours=100) + b''.join(opaque) + partial)
            result = self.run_ticks()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['opaque_records'], len(opaque))
        self.assertEqual(result['trailing_fragments_preserved'], 1)
        self.assertEqual(result['expired_committed'], 1)
        self.assertEqual(self.path.read_bytes(), b''.join(opaque) + partial)
        self.assertNotIn('private-secret', json.dumps(result))

    def test_partial_tail_never_repaired_or_evicted(self):
        original = self.row() + b'private-secret'
        self.path.write_bytes(original)
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertFalse(d.log_event('job.completed', 'worker'))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIn(d._WARNING, stderr.getvalue())
        self.assertFalse(r.may_evict(self.directory, self.path))

    def test_size_rotation_can_expire_known_records_earlier(self):
        row = self.row('CRITICAL', 0)
        self.path.write_bytes(row * (4096 // len(row)))
        with override_settings(DIAGNOSTICS_BACKUP_COUNT=0):
            self.assertTrue(d.log_event('job.completed', 'worker'))
        self.assertNotIn(row, self.path.read_bytes())

    def test_size_rotation_preserves_opaque_oldest(self):
        self.path.write_bytes(self.row() * 25)
        oldest = self.directory / 'events.jsonl.1'
        oldest.write_bytes(b'private-secret\n')
        before = self.path.read_bytes()
        with override_settings(DIAGNOSTICS_BACKUP_COUNT=1), \
             contextlib.redirect_stderr(io.StringIO()):
            for _ in range(50):
                if not d.log_event('job.completed', 'worker'):
                    break
            else:
                self.fail('opaque oldest was evicted')
        self.assertEqual(oldest.read_bytes(), b'private-secret\n')
        self.assertTrue(self.path.read_bytes().startswith(before))
        self.assertFalse(list(self.directory.glob('.rotation-*')))

    def test_large_sealed_file_requires_matching_clean_certificate(self):
        row = self.row()
        with override_settings(DIAGNOSTICS_MAX_BYTES=200000):
            self.path.write_bytes(row * 700)
            self.assertGreater(self.path.stat().st_size, r._CHUNK)
            self.assertFalse(r.may_evict(self.directory, self.path))
            self.assertEqual(self.run_ticks()['status'], 'completed')
            self.assertTrue(r.may_evict(self.directory, self.path))
            with self.path.open('ab') as output:
                output.write(b'private-secret\n')
            self.assertFalse(r.may_evict(self.directory, self.path))

    def test_invalid_certificate_does_not_authorize_eviction(self):
        self.path.write_bytes(b'x' * (r._CHUNK + 1))
        (self.directory / r._CERT_NAME).write_text('{"secret":true}')
        self.assertFalse(r.may_evict(self.directory, self.path))

    def test_reduced_backup_settings_preserve_previous_backup_and_reads(self):
        backup = self.directory / 'events.jsonl.5'
        original = self.row('CRITICAL', 1)
        backup.write_bytes(original)
        with override_settings(DIAGNOSTICS_BACKUP_COUNT=1), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event('job.completed', 'worker'))
            self.assertEqual(d.read_events()['events'][0]['severity'], 'CRITICAL')
            result = self.run_ticks()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(backup.read_bytes(), original)

    def test_noncanonical_backup_is_preserved_and_blocks_maintenance(self):
        path = self.directory / 'events.jsonl.01'
        path.write_bytes(b'private-secret')
        self.assertEqual(self.run_ticks()['status'], 'failed')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event('job.started', 'worker'))
        self.assertEqual(path.read_bytes(), b'private-secret')

    def test_settings_validation_disabled_and_old_data_intact(self):
        original = self.row(hours=100)
        self.path.write_bytes(original)
        for setting, value in [
            ('DIAGNOSTICS_RETENTION_ENABLED', 'maybe'),
            ('DIAGNOSTICS_RETENTION_ROUTINE_HOURS', 0),
            ('DIAGNOSTICS_RETENTION_WARNING_HOURS', 721),
            ('DIAGNOSTICS_RETENTION_CRITICAL_HOURS', True),
            ('DIAGNOSTICS_RETENTION_INTERVAL_SECONDS', 9),
            ('DIAGNOSTICS_RETENTION_TICK_BYTES', 65535),
        ]:
            with self.subTest(setting=setting), override_settings(**{setting: value}):
                self.assertEqual(self.run_ticks()['status'], 'failed')
                self.assertIsNone(r.diagnostic_retention_interval())
                self.assertEqual(self.path.read_bytes(), original)
                self.assertTrue(d.log_event('job.started', 'worker'))
                self.path.write_bytes(original)
        with override_settings(DIAGNOSTICS_RETENTION_ENABLED=False):
            self.assertEqual(self.run_ticks()['status'], 'idle')
        with override_settings(DIAGNOSTICS_RETENTION_ROUTINE_HOURS=100):
            self.assertEqual(self.run_ticks()['status'], 'failed')
        self.assertEqual(self.path.read_bytes(), original)

    def test_empty_directory_and_absent_storage_create_nothing(self):
        self.path.unlink()
        (self.directory / '.events.lock').unlink()
        (self.directory / '.retention.lock').unlink(missing_ok=True)
        self.assertEqual(r.maintain_diagnostics_tick(dry_run=False)['status'], 'idle')
        self.assertEqual(list(self.directory.iterdir()), [])
        other = Path(self.temp.name) / 'absent'
        with override_settings(DIAGNOSTICS_DIR=other):
            self.assertEqual(r.maintain_diagnostics_tick(dry_run=False)['status'], 'idle')
        self.assertFalse(other.exists())

    def test_explicit_apply_initializes_missing_lock_only_for_existing_logs(self):
        original = self.row(hours=100) + self.row()
        self.path.write_bytes(original)
        (self.directory / '.events.lock').unlink()
        result = self.run_ticks()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(self.path.read_bytes(), self.row())
        self.assertTrue((self.directory / '.events.lock').exists())

    def test_rotation_and_unowned_work_artifacts_are_never_cleaned(self):
        for prefix in ('.rotation-', '.retention-work-'):
            artifact = self.directory / (prefix + 'unknown')
            artifact.mkdir()
            content = artifact / 'original'
            content.write_bytes(b'private-secret')
            result = self.run_ticks()
            self.assertIn(result['status'], {'blocked', 'failed'})
            self.assertEqual(content.read_bytes(), b'private-secret')
            self.assertEqual(self.run_ticks()['status'], result['status'])
            artifact.rename(Path(self.temp.name) / prefix)  # Synthetic operator recovery.

    def test_preparation_write_failure_preserves_source_and_work(self):
        original = self.row(hours=100) + self.row()
        self.path.write_bytes(original)
        with mock.patch.object(r._State, '_write', side_effect=OSError('private-secret')):
            result = self.run_ticks()
        self.assertEqual(result['status'], 'failed')
        self.assertIsNone(result['expired_committed'])
        self.assertEqual(self.path.read_bytes(), original)
        works = list(self.directory.glob('.retention-work-*'))
        self.assertEqual(len(works), 1)
        self.assertEqual(self.run_ticks()['status'], 'blocked')
        self.assertEqual(list(self.directory.glob('.retention-work-*')), works)
        self.assertNotIn('private-secret', json.dumps(result))

    def test_publication_rename_failures_restore_original(self):
        for failure_at in (1, 2, 3):
            with self.subTest(failure_at=failure_at):
                original = self.row(hours=100) + self.row()
                self.path.write_bytes(original)
                replace = os.replace
                calls = 0

                def fail_once(source, target):
                    nonlocal calls
                    calls += 1
                    if calls == failure_at:
                        raise OSError('private-secret')
                    return replace(source, target)

                with mock.patch.object(r.os, 'replace', side_effect=fail_once):
                    result = self.run_ticks()
                self.assertEqual(result['status'], 'failed')
                self.assertEqual(self.path.read_bytes(), original)
                # Failed first staging rename leaves known work untouched.
                for work in self.directory.glob('.retention-work-*'):
                    work.rename(Path(self.temp.name) / f'archived-{failure_at}')
                self.assertFalse(list(self.directory.glob('.rotation-*')))

    def test_rollback_failure_preserves_original_in_guarded_stage(self):
        original = self.row(hours=100) + self.row()
        self.path.write_bytes(original)
        replace = os.replace
        calls = 0

        def fail(source, target):
            nonlocal calls
            calls += 1
            if calls in (3, 4):
                raise OSError('private-secret')
            return replace(source, target)

        with mock.patch.object(r.os, 'replace', side_effect=fail):
            result = self.run_ticks()
        self.assertEqual(result['status'], 'failed')
        stage = next(self.directory.glob('.rotation-*'))
        self.assertEqual((stage / 'original').read_bytes(), original)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event('job.started', 'worker'))
            self.assertTrue(d.read_events()['unavailable'])
        self.assertEqual(self.run_ticks()['status'], 'failed')
        self.assertTrue(stage.exists())

    def test_cleanup_failure_reports_unknown_not_exact_deletion(self):
        original = self.row(hours=100) + self.row()
        self.path.write_bytes(original)
        unlink = Path.unlink

        def fail(path, *args, **kwargs):
            if path.name == 'original':
                raise OSError('private-secret')
            return unlink(path, *args, **kwargs)

        with mock.patch.object(Path, 'unlink', fail):
            result = self.run_ticks()
        self.assertEqual(result['status'], 'failed')
        self.assertIsNone(result['expired_committed'])
        stage = next(self.directory.glob('.rotation-*'))
        self.assertEqual((stage / 'original').read_bytes(), original)
        self.assertEqual(self.path.read_bytes(), self.row())

    def test_record_and_io_budgets_and_outside_event_lock(self):
        self.path.write_bytes(b'{}\n' * 5000)
        observations = []
        write = r._State._write

        def check(state, name, data, **kwargs):
            if name == 'replacement' and data:
                observations.append((len(data), d._thread_lock.locked()))
            return write(state, name, data, **kwargs)

        with mock.patch.object(r._State, '_write', check):
            result = r.maintain_diagnostics_tick(dry_run=False, now=self.now)
        self.assertEqual(result['status'], 'progress')
        self.assertLessEqual(result['records_examined'], 2000)
        self.assertLessEqual(result['bytes_examined'] + sum(size for size, _ in observations),
                             65536)
        self.assertTrue(all(not held for _, held in observations))
        self.assertEqual(self.run_ticks()['opaque_records'], 5000)
        self.assertEqual(self.path.read_bytes(), b'{}\n' * 5000)

    def test_concurrent_append_is_preserved_during_incremental_scan(self):
        old = self.row(hours=100)
        with override_settings(DIAGNOSTICS_MAX_BYTES=200000):
            self.path.write_bytes(old * 600)
            result = r.maintain_diagnostics_tick(dry_run=False, now=self.now)
            self.assertEqual(result['status'], 'progress')
            self.assertTrue(d.log_event('job.started', 'worker', job_id=7))
            result = self.run_ticks()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['expired_committed'], 600)
        self.assertEqual(json.loads(self.path.read_bytes())['job_id'], 7)

    def test_concurrent_rotation_defers_without_losing_preparation(self):
        old = self.row(hours=100)
        with override_settings(DIAGNOSTICS_MAX_BYTES=100000):
            self.path.write_bytes(old * 500)
            self.assertEqual(r.maintain_diagnostics_tick(dry_run=False, now=self.now)
                             ['status'], 'progress')
            with d._Locked(self.directory, 250, False):
                d._rotate(self.directory, 5, self.row())
            result = r.maintain_diagnostics_tick(dry_run=False, now=self.now)
            self.assertEqual(result['status'], 'deferred')
            self.assertEqual(result['error_category'], 'source_rotated')
            self.assertEqual((self.directory / 'events.jsonl.1').read_bytes(), old * 500)
            self.assertEqual(len(list(self.directory.glob('.retention-work-*'))), 1)
            result = self.run_ticks()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['expired_committed'], 500)
        self.assertEqual((self.directory / 'events.jsonl.1').read_bytes(), b'')
        self.assertEqual(self.path.read_bytes(), self.row())
        self.assertFalse(list(self.directory.glob('.retention-work-*')))

    def test_separate_process_preparation_lease_defers_without_new_work(self):
        context = multiprocessing.get_context('spawn')
        ready, release = context.Event(), context.Event()
        worker = context.Process(target=_lease_child, args=(str(self.directory), ready, release))
        worker.start()
        try:
            self.assertTrue(ready.wait(5))
            result = self.run_ticks()
            self.assertEqual(result['status'], 'deferred')
            self.assertFalse(list(self.directory.glob('.retention-work-*')))
        finally:
            release.set()
            worker.join(5)
        self.assertEqual(worker.exitcode, 0)

    def test_crash_after_moving_original_leaves_guarded_recovery_data(self):
        original = self.row(hours=100) + self.row()
        self.path.write_bytes(original)
        context = multiprocessing.get_context('spawn')
        worker = context.Process(target=_crash_publish, args=(str(self.directory),))
        worker.start()
        worker.join(5)
        self.assertEqual(worker.exitcode, 19)
        stage = next(self.directory.glob('.rotation-*'))
        self.assertEqual((stage / 'original').read_bytes(), original)
        self.assertEqual(self.run_ticks()['status'], 'failed')
        self.assertTrue(stage.exists())

    def test_source_replacement_during_finalization_is_not_overwritten(self):
        self.path.write_bytes(self.row(hours=100))
        fsync = os.fsync
        replacement = self.row('CRITICAL', 1)

        def change(fd):
            fsync(fd)
            other = self.directory / 'test-source'
            other.write_bytes(replacement)
            with d._Locked(self.directory, 250, False):
                os.replace(other, self.path)

        with mock.patch.object(r.os, 'fsync', side_effect=change):
            result = self.run_ticks()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(self.path.read_bytes(), replacement)
        self.assertEqual(len(list(self.directory.glob('.retention-work-*'))), 1)

    def test_command_defaults_dry_run_and_apply_is_explicit(self):
        self.path.write_bytes(self.row(hours=100))
        output = io.StringIO()
        call_command('maintain_diagnostics', stdout=output)
        result = json.loads(output.getvalue())
        self.assertTrue(result['dry_run'])
        self.assertEqual(self.path.read_bytes(), self.row(hours=100))
        output = io.StringIO()
        call_command('maintain_diagnostics', '--apply', '--max-ticks', '5', stdout=output)
        self.assertEqual(json.loads(output.getvalue())['expired_committed'], 1)
        self.assertEqual(self.path.read_bytes(), b'')
        with self.assertRaises(CommandError):
            call_command('maintain_diagnostics', '--max-ticks', '0')

    def test_worker_hook_is_explicit_daemon_and_configuration_gated(self):
        called = threading.Event()
        r._next_due.pop(str(self.directory), None)
        with mock.patch.object(r, 'maintain_diagnostics_tick',
                               side_effect=lambda **kwargs: (called.set() or {'status': 'idle'})):
            self.assertTrue(r.request_diagnostic_maintenance())
            self.assertTrue(called.wait(1))
            r._scheduler_thread.join(1)
            self.assertTrue(r._scheduler_thread.daemon)
            self.assertFalse(r.request_diagnostic_maintenance())
        with override_settings(DIAGNOSTICS_RETENTION_ENABLED=False):
            self.assertFalse(r.request_diagnostic_maintenance())
        self.assertEqual(self.path.read_bytes(), b'')

    def test_command_tick_limit_releases_only_owned_redundant_work(self):
        original = self.row(hours=100) * 600
        with override_settings(DIAGNOSTICS_MAX_BYTES=200000):
            self.path.write_bytes(original)
            output = io.StringIO()
            call_command('maintain_diagnostics', '--apply', '--max-ticks', '1', stdout=output)
            self.assertEqual(json.loads(output.getvalue())['status'], 'progress')
            self.assertEqual(self.path.read_bytes(), original)
            self.assertFalse(list(self.directory.glob('.retention-work-*')))
            self.assertEqual(self.run_ticks()['expired_committed'], 600)

    def test_abandoned_source_changed_preparation_is_preserved_on_release(self):
        original = self.row(hours=100) * 600
        with override_settings(DIAGNOSTICS_MAX_BYTES=200000):
            self.path.write_bytes(original)
            self.assertEqual(r.maintain_diagnostics_tick(dry_run=False, now=self.now)
                             ['status'], 'progress')
            other = self.directory / 'temporary-source'
            other.write_bytes(self.row())
            os.replace(other, self.path)
            self.assertFalse(r.release_diagnostic_preparation(dry_run=False))
        self.assertEqual(self.path.read_bytes(), self.row())
        self.assertEqual(len(list(self.directory.glob('.retention-work-*'))), 1)

    def test_bulk_write_and_fsync_failures_are_nonfatal_and_leave_original(self):
        original = self.row(hours=100) + self.row()
        self.path.write_bytes(original)
        with mock.patch.object(r.os, 'fsync', side_effect=OSError('private-secret')):
            result = self.run_ticks()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIsNone(result['expired_committed'])
        work = next(self.directory.glob('.retention-work-*'))
        work.rename(Path(self.temp.name) / 'archived-fsync')
        write = d._write_all

        def partial(fd, data):
            if data:
                os.write(fd, data[:3])
                raise OSError('private-secret')
            return write(fd, data)

        with mock.patch.object(d, '_write_all', side_effect=partial):
            result = self.run_ticks()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(len(list(self.directory.glob('.retention-work-*'))), 1)

    def test_failed_commit_marker_rolls_back_published_replacement(self):
        original = self.row(hours=100) + self.row()
        self.path.write_bytes(original)
        write = r._State._write

        def fail(state, name, data, **kwargs):
            if name == 'committed':
                raise OSError('private-secret')
            return write(state, name, data, **kwargs)

        with mock.patch.object(r._State, '_write', fail):
            result = self.run_ticks()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(list(self.directory.glob('.rotation-*')))

    def test_invalid_request_time_and_event_lock_contention_are_nonfatal(self):
        self.path.write_bytes(self.row(hours=100))
        self.assertEqual(r.maintain_diagnostics_tick(dry_run='apply')['status'], 'failed')
        self.assertEqual(r.maintain_diagnostics_tick(now=dt.datetime.now())['status'], 'failed')
        with mock.patch.object(d._Locked, '__enter__', side_effect=TimeoutError('private-secret')):
            result = r.maintain_diagnostics_tick(dry_run=False, now=self.now)
        self.assertEqual(result['status'], 'deferred')
        self.assertEqual(self.path.read_bytes(), self.row(hours=100))
        self.assertFalse(list(self.directory.glob('.retention-work-*')))

    def test_directory_scan_limit_and_large_file_are_preserved(self):
        original = self.row(hours=100)
        self.path.write_bytes(original)
        with mock.patch.object(r, '_SUPPORTED_FILE_BYTES', 1):
            result = self.run_ticks()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(self.path.read_bytes(), original)
        with mock.patch.object(d, '_SCAN_ENTRIES', 1):
            self.assertIn(self.run_ticks()['status'], {'failed', 'blocked'})
        self.assertEqual(self.path.read_bytes(), original)

    def test_changed_retention_config_preserves_in_progress_work(self):
        with override_settings(DIAGNOSTICS_MAX_BYTES=200000):
            original = self.row(hours=100) * 600
            self.path.write_bytes(original)
            self.assertEqual(r.maintain_diagnostics_tick(dry_run=False, now=self.now)
                             ['status'], 'progress')
            with override_settings(DIAGNOSTICS_RETENTION_ROUTINE_HOURS=48):
                result = self.run_ticks()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['error_category'], 'configuration_changed')
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(len(list(self.directory.glob('.retention-work-*'))), 1)

    def test_finalization_append_resumes_without_extra_scratch(self):
        original = self.row(hours=100)
        self.path.write_bytes(original)
        fsync = os.fsync
        appended = False

        def append(fd):
            nonlocal appended
            fsync(fd)
            if not appended:
                appended = True
                self.assertTrue(d.log_event('job.started', 'worker', job_id=19))

        with mock.patch.object(r.os, 'fsync', side_effect=append):
            first = r.maintain_diagnostics_tick(dry_run=False, now=self.now)
        self.assertEqual(first['status'], 'progress')
        self.assertEqual(len(list(self.directory.glob('.retention-work-*'))), 1)
        result = self.run_ticks()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['expired_committed'], 1)
        self.assertEqual(json.loads(self.path.read_bytes())['job_id'], 19)

    def test_command_bounded_cycle_includes_active_and_previous_backups(self):
        self.path.write_bytes(self.row(hours=100))
        (self.directory / 'events.jsonl.5').write_bytes(self.row(hours=100))
        (self.directory / 'events.jsonl.1').write_bytes(self.row('CRITICAL', 1))
        output = io.StringIO()
        with mock.patch(
            'apps.core.management.commands.maintain_diagnostics.maintain_diagnostics_tick',
            side_effect=lambda **kwargs: r.maintain_diagnostics_tick(now=self.now, **kwargs),
        ):
            call_command('maintain_diagnostics', '--apply', '--max-ticks', '10', stdout=output)
        results = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(sum(result['expired_committed'] or 0 for result in results), 2)
        self.assertFalse(results[-1]['remaining_work'])
        self.assertEqual(self.path.read_bytes(), b'')
        self.assertEqual((self.directory / 'events.jsonl.5').read_bytes(), b'')
        self.assertEqual((self.directory / 'events.jsonl.1').read_bytes(),
                         self.row('CRITICAL', 1))

    def test_actual_writer_thread_can_append_while_bulk_copy_runs(self):
        original = self.row(hours=100) * 600
        self.path.write_bytes(original)
        copied = threading.Event()
        errors = []

        def append():
            try:
                self.assertTrue(d.log_event('job.started', 'worker', job_id=29))
                copied.set()
            except Exception as exception:
                errors.append(exception)

        consume = r._State.consume
        started = False

        def during_copy(state, data, **kwargs):
            nonlocal started
            self.assertFalse(d._thread_lock.locked())
            if not started:
                started = True
                worker = threading.Thread(target=append, daemon=True)
                worker.start()
                self.assertTrue(copied.wait(1))
                worker.join(1)
                self.assertFalse(worker.is_alive())
            return consume(state, data, **kwargs)

        with override_settings(DIAGNOSTICS_MAX_BYTES=200000), \
             mock.patch.object(r._State, 'consume', during_copy):
            result = self.run_ticks()
        self.assertFalse(errors)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['expired_committed'], 600)
        self.assertEqual(json.loads(self.path.read_bytes())['job_id'], 29)

    def test_oversized_unterminated_fragment_survives_compaction(self):
        fragment = b'private-secret-' * 8000
        original = self.row(hours=100) + fragment
        with override_settings(DIAGNOSTICS_MAX_BYTES=200000):
            self.path.write_bytes(original)
            result = self.run_ticks()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['expired_committed'], 1)
        self.assertEqual(result['trailing_fragments_preserved'], 1)
        self.assertEqual(self.path.read_bytes(), fragment)
        self.assertNotIn('private-secret', json.dumps(result))

    def test_reduced_size_cap_stops_emission_without_truncating_existing_data(self):
        original = self.row('CRITICAL', 1) * 100
        self.path.write_bytes(original)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event('job.started', 'worker'))
        self.assertEqual(self.path.read_bytes(), original)
        result = self.run_ticks()
        self.assertEqual(result['status'], 'completed')
        self.assertTrue(result['cap_exceeded'])
        self.assertEqual(result['expired_committed'], 0)
        self.assertEqual(self.path.read_bytes(), original)
        backup = self.directory / 'events.jsonl.1'
        os.replace(self.path, backup)
        self.path.write_bytes(b'')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event('job.started', 'worker'))
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(self.path.read_bytes(), b'')
