"""FFmpeg-only run rendering core and a persisted, job-finalizing entry point.

Orchestration adapts its validated snapshot to these frozen DTOs; this is NOT a
persisted JSON schema. Positive camera offset means camera starts later in source
gameplay time. Gains are linear amplitude (0..4), not dB. All times are source
seconds with millisecond precision; concatenation produces edited-output time.

render_run_snapshot(snapshot, *, run_id, attempt, cancel_check=None, finalize=None)
returns RunRenderResult(output_relative_path, warnings). Optional finalize(result) must
COMMIT a cancellation-aware terminal CAS before returning, or raise; any failure
removes this attempt only. It must not defer commit to an outer transaction.
Without finalize this is a filesystem-only service, NOT a job acknowledgement of
completion. Future orchestration owns run/phase/job consistency and retries.
"""
import os
import re
import tempfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from apps.video_editor.models import MediaAsset, VideoJob, VideoRun, VideoRunPhase
from .media import _sha256, resolve_asset_path, storage_root
from .process_runner import ProcessCancelled, check_cancelled, run_process
from .render import (
    MAX_RENDER_CLIPS, MAX_RENDER_DURATION_SECONDS, _ffmpeg_path, _remove_owned_output,
    _finalize_job_output,
)

MAX_RUN_ARTIFACT_BYTES = 32 * 1024**3


@dataclass(frozen=True)
class RunSource:
    asset_id: int
    sha256: str


@dataclass(frozen=True)
class RunClip:
    gameplay_asset_id: int
    start_seconds: Decimal
    end_seconds: Decimal
    facecam_asset_id: int | None = None
    facecam_offset_ms: int = 0


@dataclass(frozen=True)
class RunRenderSnapshot:
    project_id: UUID
    sources: tuple[RunSource, ...]
    clips: tuple[RunClip, ...]
    gameplay_gain: Decimal = Decimal('1')
    camera_gain: Decimal = Decimal('1')


@dataclass(frozen=True)
class RunRenderResult:
    output_relative_path: str
    warnings: tuple[str, ...]


def _number(value, lower, upper, *, milliseconds=False):
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        raise ValueError('Expected a finite numeric render value.')
    try:
        value = Decimal(str(value))
        if (not value.is_finite() or not lower <= value <= upper
                or (milliseconds and value != value.quantize(Decimal('.001')))):
            raise ValueError('Render value is outside its bounds or precision.')
    except InvalidOperation as exc:
        raise ValueError('Invalid render value.') from exc
    return value


def _source_id(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValueError('Invalid source asset ID.')
    return value


def run_output_path(project_id, run_id, attempt):
    """Canonical project-contained unique attempt; does not create directories."""
    project_id, run_id = UUID(str(project_id)), UUID(str(run_id))
    if type(attempt) is not int or not 1 <= attempt <= 1_000_000:
        raise ValueError('Invalid render attempt.')
    root = storage_root()
    path = root / 'projects' / str(project_id) / 'runs' / str(run_id) / f'attempt-{attempt}.mp4'
    if root not in path.resolve().parents:
        raise ValueError('Run output must remain inside managed storage.')
    return path


def _resolve_snapshot(snapshot, cancel_check):
    """Revalidate DTO bounds, project ownership and captured source content."""
    if not isinstance(snapshot, RunRenderSnapshot):
        raise ValueError('Expected a RunRenderSnapshot DTO.')
    project_id = UUID(str(snapshot.project_id))
    if (not isinstance(snapshot.clips, tuple) or not 1 <= len(snapshot.clips) <= MAX_RENDER_CLIPS
            or not isinstance(snapshot.sources, tuple)
            or not 1 <= len(snapshot.sources) <= MAX_RENDER_CLIPS * 2):
        raise ValueError('Run source/clip count exceeds its bounds.')
    game_gain = _number(snapshot.gameplay_gain, 0, 4)
    camera_gain = _number(snapshot.camera_gain, 0, 4)
    records = {}
    for source in snapshot.sources:
        if not isinstance(source, RunSource):
            raise ValueError('Invalid captured source.')
        pk = _source_id(source.asset_id)
        if (pk in records or not isinstance(source.sha256, str)
                or not re.fullmatch('[0-9a-f]{64}', source.sha256)):
            raise ValueError('Invalid or duplicate captured source.')
        records[pk] = source

    intervals, used = [], set()
    total = Decimal(0)
    for clip in snapshot.clips:
        if not isinstance(clip, RunClip):
            raise ValueError('Invalid run clip.')
        game_id = _source_id(clip.gameplay_asset_id)
        camera_id = _source_id(clip.facecam_asset_id) if clip.facecam_asset_id is not None else None
        start = _number(clip.start_seconds, 0, MAX_RENDER_DURATION_SECONDS, milliseconds=True)
        end = _number(clip.end_seconds, 0, MAX_RENDER_DURATION_SECONDS, milliseconds=True)
        if (end <= start or type(clip.facecam_offset_ms) is not int
                or not -43_200_000 <= clip.facecam_offset_ms <= 43_200_000):
            raise ValueError('Invalid source interval or camera offset.')
        total += end - start
        used.add(game_id)
        if camera_id is not None:
            used.add(camera_id)
        intervals.append((clip, game_id, camera_id, start, end))
    if used != records.keys() or total > MAX_RENDER_DURATION_SECONDS:
        raise ValueError('Captured sources must match the bounded clip selection.')

    check_cancelled(cancel_check)
    assets = MediaAsset.objects.filter(project_id=project_id, pk__in=used).in_bulk()
    if assets.keys() != used:
        raise ValueError('A source does not belong to this project or is missing.')
    paths = {}
    for pk, asset in assets.items():
        check_cancelled(cancel_check)
        _number(asset.duration_seconds, Decimal('.001'), MAX_RENDER_DURATION_SECONDS)
        if not asset.video_codec or asset.sha256 != records[pk].sha256:
            raise ValueError('Captured source metadata changed or has no video.')
        path = resolve_asset_path(asset)
        if _sha256(path) != records[pk].sha256:
            raise ValueError('Captured source content changed.')
        paths[pk] = path
    for _, game_id, camera_id, _, end in intervals:
        if assets[game_id].role != MediaAsset.GAMEPLAY or end > assets[game_id].duration_seconds:
            raise ValueError('Invalid gameplay role or interval exceeds source duration.')
        if camera_id is not None and assets[camera_id].role != MediaAsset.FACECAM:
            raise ValueError('Invalid paired-camera role.')
    return intervals, assets, paths, game_gain, camera_gain


def _render_segment(ffmpeg, interval, assets, paths, gains, output, cancel_check):
    clip, game_id, camera_id, start, end = interval
    duration = end - start
    offset = Decimal(clip.facecam_offset_ms) / 1000
    game = assets[game_id]
    camera = assets[camera_id] if camera_id is not None else None
    warnings = []
    command = [
        ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-n',
        '-ss', f'{start:.3f}', '-t', f'{duration:.3f}', '-i', str(paths[game_id]),
    ]
    filters = [
        '[0:v:0]setpts=PTS-STARTPTS,fps=30,'
        'scale=1920:1080:force_original_aspect_ratio=decrease,'
        'pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1[base]',
    ]
    video = 'base'
    camera_overlap = Decimal(0)
    delay = Decimal(0)
    if camera:
        overlap_start = max(start, offset)
        overlap_end = min(end, offset + camera.duration_seconds)
        camera_overlap = max(Decimal(0), overlap_end - overlap_start)
        delay = overlap_start - start
        if camera_overlap > 0:
            seek = overlap_start - offset
            command += ['-ss', f'{seek:.3f}', '-t', f'{camera_overlap:.3f}', '-i', str(paths[camera_id])]
            filters += [
                f'[1:v:0]setpts=PTS-STARTPTS+{delay:.3f}/TB,'
                'scale=480:270:force_original_aspect_ratio=decrease,'
                'pad=480:270:(ow-iw)/2:(oh-ih)/2,setsar=1[cam]',
                '[base][cam]overlay=W-w-32:H-h-32:eof_action=pass:repeatlast=0[v]',
            ]
            video = 'v'
        else:
            warnings.append(f'Camera {camera_id} has no overlap with this source interval.')

    audio_labels = []
    for index, asset, gain, length, audio_delay in (
        (0, game, gains[0], duration, Decimal(0)),
        (1, camera, gains[1], camera_overlap, delay),
    ):
        if asset is None:
            continue
        if not asset.audio_codec:
            warnings.append(f'Source {asset.pk} has no audio stream; using available audio or silence.')
            continue
        if length <= 0:
            continue
        label = f'a{index}'
        filters.append(
            f'[{index}:a:0]atrim=duration={length:.3f},asetpts=PTS-STARTPTS,'
            'aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,'
            f'volume={gain:.6f},adelay={int(audio_delay * 1000)}:all=1,'
            f'apad,atrim=duration={duration:.3f}[{label}]'
        )
        audio_labels.append(f'[{label}]')
    if audio_labels:
        filters.append(
            ''.join(audio_labels)
            + f'amix=inputs={len(audio_labels)}:duration=longest:normalize=0,'
            # Leave AAC headroom; limiter auto-level MUST be disabled.
            'alimiter=limit=0.90:level=0:latency=1[a]'
        )
    else:
        filters.append(f'anullsrc=r=48000:cl=stereo,atrim=duration={duration:.3f}[a]')
        warnings.append('No overlapping source audio is available; this clip uses silence.')
    command += [
        '-filter_complex', ';'.join(filters), '-map', f'[{video}]', '-map', '[a]',
        '-t', f'{duration:.3f}', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
        '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-ac', '2', '-ar', '48000',
        '-movflags', '+faststart', str(output),
    ]
    run_process(command, cancel_check=cancel_check)
    return warnings


def render_run_snapshot(snapshot, *, run_id, attempt, cancel_check=None, finalize=None):
    """Render a validated DTO; publish one exclusive attempt, never overwrite.

    Cancellation raises jobs.JobCancellationAcknowledged only after process reap,
    staging cleanup, and removal of any unfinalized artifact. Caller supplies
    lambda: jobs.cancellation_requested(job.pk). finalize is described above.
    """
    try:
        return _render_run(snapshot, run_id, attempt, cancel_check, finalize)
    except ProcessCancelled as exc:
        from .jobs import JobCancellationAcknowledged
        raise JobCancellationAcknowledged() from exc


def render_video_run(run, job, *, snapshot_adapter, attempt, validate_consent_locked=None,
                     validate_consent_unlocked=None):
    """Persisted render-phase entry point, with no request/model-supplied paths.

    snapshot_adapter(fresh_persisted_run) -> RunRenderSnapshot must validate and
    adapt input_snapshot/pairing_snapshot/clip_snapshot/audio_levels. It is
    application code, NOT a provider callback. This service then independently
    enforces all DTO/media bounds. No persisted JSON schema is imposed here.

    Requires a RUNNING render job and its RUNNING phase/run in one project.
    Returns only after durable job completion and exclusive MP4 publication.
    Run/phase records are NOT completed: pipeline orchestration owns their
    revision-guarded transitions/checkpoints and persistence of result.warnings.
    Artifact storage is VideoJob.output_relative_path (VideoRun has no such field).
    Its staged-content output_sha256 is committed atomically with job completion.
    """
    from .jobs import JobCancellationAcknowledged, cancellation_requested

    if not isinstance(run, VideoRun) or not isinstance(job, VideoJob) or not run.pk or not job.pk:
        raise ValueError('Expected persisted VideoRun and VideoJob records.')
    persisted = VideoRun.objects.get(pk=run.pk)
    owned_job = VideoJob.objects.select_related('phase').get(pk=job.pk)
    if persisted.auto_authorized and (
        not callable(validate_consent_locked) or not callable(validate_consent_unlocked)
    ):
        raise ValueError('Automatic run rendering requires both consent and source rechecks.')
    if (persisted.project_id != owned_job.project_id
            or owned_job.job_type != VideoJob.RENDER
            or not owned_job.phase_id or owned_job.phase.run_id != persisted.pk):
        raise ValueError('The render job phase must belong to this run and project.')
    check = lambda: cancellation_requested(owned_job.pk)
    try:
        check_cancelled(check)
        if (persisted.status != VideoRun.RUNNING or owned_job.status != VideoJob.RUNNING
                or owned_job.phase.status != VideoRunPhase.RUNNING):
            raise ValueError('Run, phase and render job must be running.')
        # Keep a pristine revision to catch even a mutating adapter, and pass a
        # separate DB instance rather than mutable caller/request state.
        revision = persisted.revision
        phase_revision = owned_job.phase.revision
        snapshot = snapshot_adapter(VideoRun.objects.get(pk=persisted.pk))
        if not isinstance(snapshot, RunRenderSnapshot) or UUID(str(snapshot.project_id)) != persisted.project_id:
            raise ValueError('The adapted snapshot must belong to the run project.')

        def validate_locked():
            current = VideoRun.objects.select_for_update().get(pk=persisted.pk)
            phase = VideoRunPhase.objects.select_for_update().get(pk=owned_job.phase_id)
            current_job = VideoJob.objects.get(pk=owned_job.pk)
            if (current.status != VideoRun.RUNNING or current.revision != revision
                    or phase.status != VideoRunPhase.RUNNING or phase.revision != phase_revision
                    or phase.run_id != current.pk or current.project_id != owned_job.project_id
                    or current_job.phase_id != phase.pk or current_job.job_type != VideoJob.RENDER):
                raise RuntimeError('Run or phase changed during rendering; artifact was not published.')
            if validate_consent_locked is not None:
                validate_consent_locked(current)

        def publish(staged, output, result):
            if validate_consent_unlocked is not None:
                validate_consent_unlocked()
            _finalize_job_output(
                owned_job.pk, staged, output, validate_locked=validate_locked,
                message='Run video exported successfully.',
                expected_project_id=persisted.project_id,
                cancel_check=check,
            )

        return _render_run(snapshot, persisted.pk, attempt, check, None, publisher=publish)
    except ProcessCancelled as exc:
        raise JobCancellationAcknowledged() from exc


def _render_run(snapshot, run_id, attempt, cancel_check, finalize, *, publisher=None):
    intervals, assets, paths, game_gain, camera_gain = _resolve_snapshot(snapshot, cancel_check)
    output = run_output_path(snapshot.project_id, run_id, attempt)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() or output.is_symlink():
        raise FileExistsError('This run attempt already has an artifact; use a new attempt.')
    ffmpeg = _ffmpeg_path()
    warnings = []
    with tempfile.TemporaryDirectory(prefix='.render-', dir=output.parent) as tmp:
        staging = Path(tmp)

        def monitor():
            check_cancelled(cancel_check)
            # Segments plus final concat may coexist. Bound live staging as well
            # as the final artifact; a limit failure is NOT cancellation.
            if sum(p.stat().st_size for p in staging.glob('*.mp4')) > 2 * MAX_RUN_ARTIFACT_BYTES:
                raise RuntimeError('Run render staging exceeded its media size limit.')
            return False

        segments = []
        for index, interval in enumerate(intervals):
            monitor()
            segment = staging / f'segment-{index:04d}.mp4'
            warnings.extend(_render_segment(
                ffmpeg, interval, assets, paths, (game_gain, camera_gain), segment, monitor,
            ))
            segments.append(segment)
        # Only code-generated basenames enter the concat manifest.
        manifest = staging / 'concat.txt'
        manifest.write_text(''.join(f"file '{p.name}'\n" for p in segments), encoding='utf-8')
        staged = staging / 'output.mp4'
        run_process([
            ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-n',
            '-f', 'concat', '-safe', '1', '-i', str(manifest),
            '-c', 'copy', '-movflags', '+faststart', str(staged),
        ], cancel_check=monitor)
        if not staged.is_file() or not 0 < staged.stat().st_size <= MAX_RUN_ARTIFACT_BYTES:
            raise RuntimeError('Run renderer produced an empty or oversized artifact.')
        # Fail explicitly if a very short/damaged source yielded no video/audio
        # stream. This bounded local decode is supervised like every other child.
        run_process([
            ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-xerror',
            '-i', str(staged), '-map', '0:v:0', '-map', '0:a:0',
            '-t', '0.1', '-f', 'null', '-',
        ], cancel_check=monitor)
        result = RunRenderResult(
            output.relative_to(storage_root()).as_posix(), tuple(dict.fromkeys(warnings)),
        )
        check_cancelled(cancel_check)
        if publisher is not None:
            publisher(staged, output, result)
            return result
        published = False
        try:
            os.link(staged, output)
            published = True
            check_cancelled(cancel_check)
            if finalize is not None:
                finalize(result)
        except BaseException:
            if published:
                _remove_owned_output(staged, output)
            raise
        return result
