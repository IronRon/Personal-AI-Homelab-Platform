"""Bounded snapshots of durable records, not a historical transition ledger.

Runs and job attempts are independent creation-time cohorts. Status is current
at query time, and awaiting_decision is not terminal. A retry is another job,
not another user run. No event retention or exactly-once claim is involved.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone as utc

from django.conf import settings
from django.utils import timezone

from apps.core.diagnostics import read_events
from apps.video_editor.models import VideoJob, VideoRun

DEFAULT_LOOKBACK_DAYS = 90
MAX_LOOKBACK_DAYS = 366
MAX_ROWS_PER_COHORT = 10_000
WORKER_EVENT_LIMIT = 200
WORKER_STALE_AFTER_SECONDS = 24 * 60 * 60
WORKER_EVENTS = frozenset({'worker.started', 'worker.completed', 'worker.failed'})


def _lookback():
    if not hasattr(settings, 'MONITORING_AGGREGATE_LOOKBACK_DAYS'):
        return DEFAULT_LOOKBACK_DAYS, 'default'
    value = settings.MONITORING_AGGREGATE_LOOKBACK_DAYS
    if type(value) is str and 1 <= len(value) <= 3 and value.isascii() and value.isdecimal():
        number = int(value)
        value = number if str(number) == value else None
    if type(value) is not int or not 1 <= value <= MAX_LOOKBACK_DAYS:
        return None, 'invalid'
    return value, 'configured'


def _cohort(model, start, snapshot):
    try:
        rows = list(model.objects.filter(created_at__gte=start, created_at__lte=snapshot)
                    .order_by('-created_at', '-pk')
                    .values_list('created_at', 'status', 'started_at', 'completed_at')
                    [:MAX_ROWS_PER_COHORT + 1])
        incomplete = len(rows) > MAX_ROWS_PER_COHORT
        allowed = {value for value, _ in model.STATUS_CHOICES}
        groups = defaultdict(lambda: [0, 0, 0.0])
        for created, status, started, completed in rows[:MAX_ROWS_PER_COHORT]:
            day = created.astimezone(utc.utc).date().isoformat()
            status = status if status in allowed else 'unknown'
            group = groups[(day, status)]
            group[0] += 1
            if (started is not None and completed is not None
                    and timezone.is_aware(started) and timezone.is_aware(completed)
                    and created <= started <= completed <= snapshot):
                group[1] += 1
                group[2] += (completed - started).total_seconds()
        return {
            'availability': 'incomplete' if incomplete else 'complete',
            'rows_examined': min(len(rows), MAX_ROWS_PER_COHORT),
            'groups': [
                {'utc_day': day, 'status': status, 'count': count,
                 'duration_sample_size': samples,
                 'mean_duration_seconds': total / samples if samples else None}
                for (day, status), (count, samples, total) in sorted(groups.items())
            ],
        }
    except Exception:
        return {'availability': 'unavailable', 'rows_examined': None, 'groups': []}


def aggregate_snapshot():
    """Return bounded aggregate DTO; no paths, payloads, IDs or provider calls.

    The UTC interval is inclusive [snapshot - lookback days, snapshot].
    Each cohort is queried independently; counts may be incomplete on cap or
    unavailable on error. Queries themselves are not bounded in execution time.
    Absent configuration defaults to 90 days; invalid configuration performs
    no database queries and returns unavailable cohorts instead of counts.
    This is system-wide data: callers must enforce their own authorization.
    Statuses reflect each query, not an atomic historical snapshot.
    """
    days, config = _lookback()
    snapshot = timezone.now().astimezone(utc.utc)
    start = snapshot - timedelta(days=days) if days is not None else None
    if start is None:
        runs = {'availability': 'unavailable', 'rows_examined': None, 'groups': []}
        jobs = {'availability': 'unavailable', 'rows_examined': None, 'groups': []}
        availability = 'unavailable'
    else:
        runs = _cohort(VideoRun, start, snapshot)
        jobs = _cohort(VideoJob, start, snapshot)
        states = {runs['availability'], jobs['availability']}
        availability = ('complete' if states == {'complete'} else
                        'unavailable' if states == {'unavailable'} else 'incomplete')
    return {
        'snapshot_at': snapshot.isoformat(),
        'start_at': start.isoformat() if start is not None else None,
        'lookback_days': days,
        'lookback_config': config,
        'max_lookback_days': MAX_LOOKBACK_DAYS,
        'max_rows_per_cohort': MAX_ROWS_PER_COHORT,
        'availability': availability,
        'runs': runs,
        'jobs': jobs,
    }


def worker_observation():
    """Return bounded last recorded activity, never worker presence or health.

    Only the newest 200 retained Video diagnostic events are examined. Rotation,
    disabled logging, failed writes, a busy stream or a changed clock may hide
    activity. A 24-hour age threshold labels an observation stale, not a worker.
    Callers must authorize access to this system-wide observation.
    """
    now = timezone.now().astimezone(utc.utc)
    dto = {
        'label': 'last recorded activity',
        'checked_at': now.isoformat(),
        'availability': 'unknown',
        'truncated': False,
        'event_type': None,
        'observed_at': None,
        'freshness': 'unknown',
        'stale_after_seconds': WORKER_STALE_AFTER_SECONDS,
    }
    try:
        result = read_events(component='video_editor', limit=WORKER_EVENT_LIMIT)
        if result['unavailable']:
            dto.update(availability='unavailable', truncated=None)
            return dto
        truncated = bool(result['truncated'] or result['next_offset'] is not None)
        dto['truncated'] = truncated
        for event in result['events']:
            if event.get('event_type') not in WORKER_EVENTS:
                continue
            timestamp = datetime.fromisoformat(event['timestamp'])
            if timestamp.utcoffset() is None:
                raise ValueError('Invalid event timestamp')
            timestamp = timestamp.astimezone(utc.utc)
            age = (now - timestamp).total_seconds()
            dto.update(
                event_type=event['event_type'], observed_at=timestamp.isoformat(),
                freshness=('unknown' if age < 0 else
                           'stale' if age > WORKER_STALE_AFTER_SECONDS else 'recent'),
            )
            break
        dto['availability'] = ('truncated' if truncated else
                               'available' if dto['event_type'] else 'unknown')
    except Exception:
        dto.update(availability='unavailable', truncated=None, event_type=None,
                   observed_at=None, freshness='unknown')
    return dto
