from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone

from apps.video_editor.models import VideoJob
from .audio_analysis import analyze_audio_job
from .drafting import draft_job
from .frames import extract_frames_job
from .render import render_job
from .render_snapshot import capture_render_snapshot, snapshot_hash
from .render_options import validate_graphics_options, validate_render_options
from .transcription import transcribe_job
from .workflow import lock_project


class QueueConflict(Exception):
    pass


def _queue_error(exc):
    if isinstance(exc, IntegrityError):
        return QueueConflict('A job of this type is already queued or running for this project.')
    if isinstance(exc, OperationalError) and any(word in str(exc).lower() for word in ('locked', 'busy')):
        return QueueConflict('The video project is busy; please retry.')
    return exc


def enqueue_render(project, options=None, graphics=None):
    try:
        with transaction.atomic():
            lock_project(project.pk)
            project.refresh_from_db()
            snapshot = capture_render_snapshot(project, options, graphics=graphics)
            return VideoJob.objects.create(
                project=project, job_type=VideoJob.RENDER,
                render_snapshot=snapshot, render_snapshot_hash=snapshot_hash(snapshot),
            )
    except (IntegrityError, OperationalError) as exc:
        raise _queue_error(exc) from exc


def enqueue_transcription(asset):
    return VideoJob.objects.create(
        project=asset.project, asset=asset, job_type=VideoJob.TRANSCRIBE,
    )


def enqueue_frame_extraction(asset, interval_seconds):
    return VideoJob.objects.create(
        project=asset.project, asset=asset, job_type=VideoJob.EXTRACT_FRAMES,
        frame_interval_seconds=interval_seconds,
    )


def enqueue_audio_analysis(asset, loud_threshold_db, quiet_threshold_db):
    return VideoJob.objects.create(
        project=asset.project, asset=asset, job_type=VideoJob.ANALYZE_AUDIO,
        audio_loud_threshold_db=loud_threshold_db, audio_quiet_threshold_db=quiet_threshold_db,
    )


def enqueue_draft(
    asset, include_vision=False, include_graphics=False, auto_approve=False,
    render_options=None, graphics_options=None,
):
    render_options = validate_render_options(render_options)
    graphics_options = validate_graphics_options(graphics_options)
    if any(
        graphics_options[slot] is not None and render_options[slot] != 'none'
        for slot in ('intro', 'outro')
    ):
        raise ValueError('Choose one graphics source per intro/outro slot.')
    try:
        with transaction.atomic():
            return VideoJob.objects.create(
                project=asset.project, asset=asset, job_type=VideoJob.DRAFT,
                include_vision=include_vision, include_graphics=include_graphics,
                auto_approve=auto_approve,
                draft_render_options=render_options,
                draft_graphics_options={
                    slot: (
                        item if item is not None
                        else {'preset_id': 'none', 'duration_seconds': 2}
                    )
                    for slot, item in graphics_options.items()
                },
            )
    except (IntegrityError, OperationalError) as exc:
        raise _queue_error(exc) from exc


def run_next_job():
    job = VideoJob.objects.filter(status=VideoJob.QUEUED).order_by('created_at', 'pk').first()
    if job is None:
        return False
    try:
        claimed = VideoJob.objects.filter(pk=job.pk, status=VideoJob.QUEUED).update(
            status=VideoJob.RUNNING, progress=1, message='Starting job', started_at=timezone.now(),
        )
    except OperationalError as exc:
        if any(word in str(exc).lower() for word in ('locked', 'busy')):
            return False
        raise
    if not claimed:
        return False
    job_id = job.pk

    try:
        if job.job_type == VideoJob.RENDER:
            render_job(job_id)
        elif job.job_type == VideoJob.TRANSCRIBE:
            transcribe_job(job_id)
        elif job.job_type == VideoJob.EXTRACT_FRAMES:
            extract_frames_job(job_id)
        elif job.job_type == VideoJob.ANALYZE_AUDIO:
            analyze_audio_job(job_id)
        elif job.job_type == VideoJob.DRAFT:
            draft_job(job_id)
        else:
            raise RuntimeError(f'Unsupported video job type: {job.job_type}')
    except Exception as exc:
        job = VideoJob.objects.get(pk=job_id)
        job.status = VideoJob.FAILED
        job.message = {
            VideoJob.TRANSCRIBE: 'Transcription failed.',
            VideoJob.EXTRACT_FRAMES: 'Frame extraction failed.',
            VideoJob.ANALYZE_AUDIO: 'Audio analysis failed.',
            VideoJob.DRAFT: 'Ollama draft failed.',
            VideoJob.RENDER: 'Render failed.',
        }.get(job.job_type, 'Video job failed.')
        job.error_message = str(exc)[:10000]
        job.completed_at = timezone.now()
        job.save(update_fields=['status', 'message', 'error_message', 'completed_at'])
    return True
