import subprocess
import sys
import tempfile
from array import array
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.video_editor.models import AudioAnalysis, AudioCue, VideoJob
from .media import _executable, resolve_asset_path
from .process_runner import check_cancelled, run_process

SAMPLE_RATE = 16000
CHANNELS = 2
WINDOW_BYTES = SAMPLE_RATE * CHANNELS * 2
MAX_CUES = 10000
MAX_ANALYSIS_DURATION_SECONDS = 4 * 60 * 60
MILLISECOND = Decimal('0.001')


def validate_thresholds(loud_db, quiet_db):
    if (
        not isinstance(loud_db, Decimal) or not loud_db.is_finite()
        or not isinstance(quiet_db, Decimal) or not quiet_db.is_finite()
        or not Decimal('-100') <= quiet_db < loud_db <= 0
    ):
        raise ValueError('Thresholds must be between -100 and 0 dBFS, with quiet lower than loud.')


def analyze_pcm(stream, duration, loud_db, quiet_db, *, cancel_check=None, quiet_min_seconds=2):
    validate_thresholds(loud_db, quiet_db)
    if duration is None or not duration.is_finite() or duration <= 0:
        raise ValueError('The recording has no valid duration.')
    if type(quiet_min_seconds) is not int or not 0 <= quiet_min_seconds <= 2:
        raise ValueError('Quiet range minimum must be zero, one or two seconds.')

    loud_amplitude = 32768 * 10 ** (float(loud_db) / 20)
    quiet_power = (32768 * 10 ** (float(quiet_db) / 20)) ** 2
    active = {}
    cues = []
    sample_frames = 0
    end = Decimal(0)

    def finish(kind, stop):
        start = active.pop(kind)
        if kind == AudioCue.QUIET and stop - start < quiet_min_seconds:
            return
        if len(cues) >= MAX_CUES:
            raise RuntimeError(f'Audio analysis exceeded the limit of {MAX_CUES} cues.')
        cues.append((kind, start, stop))

    while True:
        check_cancelled(cancel_check)
        chunk = stream.read(WINDOW_BYTES)
        if not chunk:
            break
        if len(chunk) % (CHANNELS * 2):
            raise RuntimeError('FFmpeg returned incomplete audio samples.')
        samples = array('h')
        samples.frombytes(chunk)
        if sys.byteorder != 'little':
            samples.byteswap()
        start = end
        sample_frames += len(samples) // CHANNELS
        end = min(duration, Decimal(sample_frames) / SAMPLE_RATE).quantize(MILLISECOND)
        if end <= start:
            continue
        peak = max(abs(sample) for sample in samples)
        mean_square = sum(sample * sample for sample in samples) / len(samples)
        matches = {
            AudioCue.LOUD: peak >= loud_amplitude,
            AudioCue.QUIET: mean_square <= quiet_power,
        }
        for kind, matched in matches.items():
            if matched and kind not in active:
                active[kind] = start
            elif not matched and kind in active:
                finish(kind, start)
    for kind in list(active):
        finish(kind, end)
    return sorted(cues, key=lambda cue: (cue[1], cue[0])), end


def analyze_recording(path, duration, loud_db, quiet_db, *, cancel_check=None, quiet_min_seconds=2):
    validate_thresholds(loud_db, quiet_db)
    if duration is None or duration <= 0 or duration > MAX_ANALYSIS_DURATION_SECONDS:
        raise ValueError('Audio analysis is bounded to recordings of four hours or less.')
    ffmpeg = _executable('FFMPEG_PATH', 'ffmpeg')
    command = [
        ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
        '-i', str(path), '-map', '0:a:0', '-vn', '-t', str(duration),
        '-af', 'aresample=async=1:first_pts=0', '-ac', str(CHANNELS),
        '-ar', str(SAMPLE_RATE), '-c:a', 'pcm_s16le',
        '-f', 's16le', 'pipe:1',
    ]
    if cancel_check is not None:
        # A regular bounded PCM file avoids a blocking pipe read preventing
        # cancellation. The supervisor owns, stops and reaps the decoder tree.
        with tempfile.TemporaryDirectory(prefix='video-audio-') as tmp:
            from pathlib import Path
            pcm = Path(tmp) / 'decoded.pcm'

            def monitor():
                if pcm.exists() and pcm.stat().st_size > int(duration + 1) * WINDOW_BYTES:
                    raise RuntimeError('Decoded audio exceeded its bounded size.')
                return cancel_check()

            run_process(command[:-1] + [str(pcm)], cancel_check=monitor)
            with pcm.open('rb') as stream:
                cues, analyzed = analyze_pcm(
                    stream, duration, loud_db, quiet_db, cancel_check=cancel_check,
                    quiet_min_seconds=quiet_min_seconds,
                )
            if analyzed <= 0 or duration - analyzed > Decimal('0.100'):
                raise RuntimeError('Audio decoding did not cover the full recording.')
            return cues, analyzed
    with tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=stderr)
        try:
            with process.stdout as stream:
                if quiet_min_seconds == 2:
                    cues, analyzed_duration = analyze_pcm(stream, duration, loud_db, quiet_db)
                else:
                    cues, analyzed_duration = analyze_pcm(
                        stream, duration, loud_db, quiet_db, quiet_min_seconds=quiet_min_seconds,
                    )
            returncode = process.wait()
            if returncode:
                stderr.seek(0)
                detail = stderr.read().decode('utf-8', errors='replace').strip()[-3000:]
                raise RuntimeError(detail or 'FFmpeg could not decode the recording audio.')
            if analyzed_duration <= 0:
                raise RuntimeError('No audio samples were decoded from this recording.')
            return cues, analyzed_duration
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


def analyze_audio_job(job_id):
    job = VideoJob.objects.select_related('asset', 'project').get(pk=job_id)
    asset = job.asset
    if asset is None or asset.project_id != job.project_id:
        raise RuntimeError('The audio analysis job has no valid project recording.')
    if not asset.audio_codec:
        raise RuntimeError('This recording has no audio stream to analyze.')
    if asset.duration_seconds is None or asset.duration_seconds <= 0:
        raise RuntimeError('This recording has no valid duration.')
    if asset.duration_seconds > MAX_ANALYSIS_DURATION_SECONDS:
        raise RuntimeError('Audio analysis is bounded to recordings of four hours or less.')
    validate_thresholds(job.audio_loud_threshold_db, job.audio_quiet_threshold_db)
    path = resolve_asset_path(asset)
    job.message = 'Analyzing audio locally'
    job.save(update_fields=['message'])
    cues, duration = analyze_recording(
        path, asset.duration_seconds, job.audio_loud_threshold_db, job.audio_quiet_threshold_db,
    )
    with transaction.atomic():
        analysis, _ = AudioAnalysis.objects.update_or_create(
            asset=asset,
            defaults={
                'loud_threshold_db': job.audio_loud_threshold_db,
                'quiet_threshold_db': job.audio_quiet_threshold_db,
                'duration_seconds': duration,
                'created_at': timezone.now(),
            },
        )
        analysis.cues.all().delete()
        AudioCue.objects.bulk_create([
            AudioCue(analysis=analysis, kind=kind, start_seconds=start, end_seconds=end)
            for kind, start, end in cues
        ])
        job.status = VideoJob.COMPLETED
        job.progress = 100
        job.message = f'Audio analysis completed: {len(cues)} cues.'
        job.completed_at = timezone.now()
        job.save(update_fields=['status', 'progress', 'message', 'completed_at'])
