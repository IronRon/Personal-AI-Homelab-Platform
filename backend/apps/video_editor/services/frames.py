import math
import shutil
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from apps.video_editor.models import VideoFrame, VideoJob
from .media import _executable, resolve_asset_path, storage_root
from .process_runner import run_process

MAX_FRAMES = 200
MAX_SAMPLED_FRAME_BYTES = 512 * 1024


def frame_timestamps(asset, interval_seconds):
    if not asset.video_codec:
        raise ValueError('This recording has no video stream.')
    if asset.duration_seconds is None or asset.duration_seconds <= 0:
        raise ValueError('This recording has no valid duration.')
    if not isinstance(interval_seconds, int) or isinstance(interval_seconds, bool) or interval_seconds < 1:
        raise ValueError('Enter an interval of at least one second.')
    count = math.ceil(asset.duration_seconds / interval_seconds)
    if count > MAX_FRAMES:
        raise ValueError(
            f'This interval would produce {count} frames; choose a larger interval '
            f'for a maximum of {MAX_FRAMES}.'
        )
    return [Decimal(index * interval_seconds) for index in range(count)]


def _extract_frame(ffmpeg, source, timestamp, output, *, cancel_check=None):
    command = [
        ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
        '-ss', str(timestamp), '-i', str(source), '-map', '0:v:0',
        '-frames:v', '1', '-vf', "scale=w='min(960,iw)':h=-2",
        '-q:v', '3', str(output),
    ]
    if cancel_check is not None:
        run_process(command, cancel_check=cancel_check, timeout=90)
    else:
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=90, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f'FFmpeg timed out extracting the frame at {timestamp}s.') from exc
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip()[-3000:] or f'FFmpeg failed at {timestamp}s.')
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError(f'No video frame was found at {timestamp}s.')


def extract_source_frame(asset, timestamp, output, *, cancel_check):
    """Cancellable single-frame API for a run-owned managed staging directory.

    The caller owns staging cleanup and commits no phase data until every
    requested frame has succeeded. No subprocess survives a cancellation.
    """
    root = storage_root()
    output = Path(output)
    if (output.resolve() != output or root not in output.parents
            or output.exists() or output.is_symlink()):
        raise ValueError('Sampled frame output must be new and inside managed storage.')
    if (not isinstance(timestamp, Decimal) or not timestamp.is_finite()
            or asset.duration_seconds is None or not 0 <= timestamp < asset.duration_seconds
            or not asset.video_codec):
        raise ValueError('Sampled frame needs a valid video source timestamp.')

    def monitor():
        if output.exists() and output.stat().st_size > MAX_SAMPLED_FRAME_BYTES:
            raise ValueError('Sampled frame exceeded its image-size limit.')
        return cancel_check() if cancel_check is not None else False

    _extract_frame(
        _executable('FFMPEG_PATH', 'ffmpeg'), resolve_asset_path(asset),
        timestamp, output, cancel_check=monitor,
    )


def _asset_frames_dir(asset):
    root = storage_root()
    expected = root / 'projects' / str(asset.project_id) / 'frames' / str(asset.pk)
    directory = expected.resolve()
    if directory != expected:
        raise RuntimeError('Frame storage must not contain symbolic links.')
    return directory


def _remove_old_frames(frames_dir, old_jobs, job_id, project_id):
    for old_job in old_jobs:
        old_dir = frames_dir / str(old_job)
        if old_dir.exists():
            try:
                shutil.rmtree(old_dir)
            except OSError as exc:
                from .jobs import diagnostic_event
                diagnostic_event('frames.cleanup_failed', project_id=project_id, job_id=job_id,
                                 fields={'outcome': 'failure'},
                                 exception=exc, severity='WARNING')
                VideoJob.objects.filter(pk=job_id).update(
                    message='Frames extracted, but old frame files could not be removed; check server logs.',
                )


def extract_frames_job(job_id):
    job = VideoJob.objects.select_related('asset', 'project').get(pk=job_id)
    asset = job.asset
    if asset is None or asset.project_id != job.project_id:
        raise RuntimeError('The frame job has no valid project recording.')
    timestamps = frame_timestamps(asset, job.frame_interval_seconds)
    source = resolve_asset_path(asset)
    ffmpeg = _executable('FFMPEG_PATH', 'ffmpeg')
    frames_dir = _asset_frames_dir(asset)
    frames_dir.mkdir(parents=True, exist_ok=True)
    output_dir = frames_dir / str(job.pk)
    if output_dir.exists():
        raise RuntimeError('The frame output directory already exists.')

    saved = False
    try:
        with tempfile.TemporaryDirectory(prefix='extract-', dir=frames_dir) as temporary:
            temporary_dir = Path(temporary)
            for index, timestamp in enumerate(timestamps, start=1):
                job.message = f'Extracting frame {index} of {len(timestamps)}'
                job.progress = 1 + (index - 1) * 90 // len(timestamps)
                job.save(update_fields=['message', 'progress'])
                _extract_frame(ffmpeg, source, timestamp, temporary_dir / f'{index:04d}.jpg')
            temporary_dir.rename(output_dir)

        with transaction.atomic():
            old_jobs = set(asset.frames.values_list('job_id', flat=True))
            asset.frames.all().delete()
            VideoFrame.objects.bulk_create([
                VideoFrame(
                    asset=asset, job=job, timestamp_seconds=timestamp,
                    relative_path=(output_dir / f'{index:04d}.jpg').relative_to(storage_root()).as_posix(),
                )
                for index, timestamp in enumerate(timestamps, start=1)
            ])
            job.status = VideoJob.COMPLETED
            job.progress = 100
            job.message = f'Extracted {len(timestamps)} source frames.'
            job.completed_at = timezone.now()
            job.save(update_fields=['status', 'progress', 'message', 'completed_at'])
        saved = True
        transaction.on_commit(lambda: _remove_old_frames(frames_dir, old_jobs, job.pk, job.project_id), robust=True)
    finally:
        if not saved and output_dir.exists():
            shutil.rmtree(output_dir)
