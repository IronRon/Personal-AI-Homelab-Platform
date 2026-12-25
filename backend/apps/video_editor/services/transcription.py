from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.video_editor.models import Transcript, TranscriptSegment, VideoJob
from .edit_plans import TranscriptSegment as ValidatedSegment
from .media import resolve_asset_path
from .process_runner import check_cancelled

MAX_TRANSCRIPTION_DURATION_SECONDS = 4 * 60 * 60
MAX_TRANSCRIPT_SEGMENTS = 100000
MAX_TRANSCRIPT_TEXT_BYTES = 8 * 1024 * 1024
MAX_SEGMENT_TEXT_BYTES = 4096


def transcribe_recording(path, model_name, *, cancel_check=None,
                         max_segments=MAX_TRANSCRIPT_SEGMENTS):
    check_cancelled(cancel_check)
    if type(max_segments) is not int or not 1 <= max_segments <= MAX_TRANSCRIPT_SEGMENTS:
        raise ValueError('Invalid transcription evidence limit.')
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            'Local transcription is not installed. Install requirements-transcription.txt.'
        ) from exc

    model = WhisperModel(model_name, device='cpu', compute_type='int8', local_files_only=True)
    segments, info = model.transcribe(str(path), vad_filter=True)
    validated = []
    total_text_bytes = 0
    for segment in segments:
        check_cancelled(cancel_check)
        text = segment.text.strip()
        if not text:
            continue
        text_bytes = len(text.encode('utf-8'))
        if text_bytes > MAX_SEGMENT_TEXT_BYTES:
            raise RuntimeError('A transcription segment exceeds the text-size limit.')
        total_text_bytes += text_bytes
        if len(validated) >= max_segments or total_text_bytes > MAX_TRANSCRIPT_TEXT_BYTES:
            raise RuntimeError('Transcription exceeded its bounded segment or text-size limit.')
        validated.append(ValidatedSegment(
            start_seconds=Decimal(str(segment.start)).quantize(Decimal('0.001')),
            end_seconds=Decimal(str(segment.end)).quantize(Decimal('0.001')),
            text=text,
        ))
    check_cancelled(cancel_check)
    return info.language or '', validated


def transcribe_job(job_id):
    job = VideoJob.objects.select_related('asset', 'project').get(pk=job_id)
    asset = job.asset
    if asset is None or asset.project_id != job.project_id:
        raise RuntimeError('The transcription job has no valid project recording.')
    if not asset.audio_codec:
        raise RuntimeError('This recording has no audio stream to transcribe.')
    if asset.duration_seconds is None or asset.duration_seconds <= 0:
        raise RuntimeError('The recording has no known duration.')
    if asset.duration_seconds > MAX_TRANSCRIPTION_DURATION_SECONDS:
        raise RuntimeError('Transcription is bounded to recordings of four hours or less.')
    path = resolve_asset_path(asset)
    model_name = settings.VIDEO_EDITOR_WHISPER_MODEL
    job.message = 'Transcribing audio locally'
    job.save(update_fields=['message'])
    language, segments = transcribe_recording(path, model_name)
    if any(segment.end_seconds > asset.duration_seconds for segment in segments):
        raise RuntimeError('A transcript segment exceeds the recording duration.')

    with transaction.atomic():
        transcript, _ = Transcript.objects.update_or_create(
            asset=asset,
            defaults={'language': language, 'model_name': model_name, 'created_at': timezone.now()},
        )
        transcript.segments.all().delete()
        TranscriptSegment.objects.bulk_create([
            TranscriptSegment(
                transcript=transcript,
                start_seconds=segment.start_seconds,
                end_seconds=segment.end_seconds,
                text=segment.text,
            )
            for segment in segments
        ])
        job.status = VideoJob.COMPLETED
        job.progress = 100
        job.message = (
            f'Transcription completed: {len(segments)} segments.'
            if segments else 'Transcription completed; no speech was detected.'
        )
        job.completed_at = timezone.now()
        job.save(update_fields=['status', 'progress', 'message', 'completed_at'])


def _srt_timestamp(seconds):
    milliseconds = int(Decimal(seconds) * 1000)
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return f'{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}'


def transcript_to_srt(segments):
    return '\n'.join(
        f'{index}\n{_srt_timestamp(segment.start_seconds)} --> '
        f'{_srt_timestamp(segment.end_seconds)}\n'
        f'{" ".join(segment.text.splitlines()).strip()}\n'
        for index, segment in enumerate(segments, start=1)
    )
