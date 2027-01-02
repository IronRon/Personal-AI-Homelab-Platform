import hashlib
import os
import tempfile
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.video_editor.models import VideoJob
from .media import resolve_asset_path, storage_root
from .render_options import MAX_CROSSFADE_CLIPS, TRANSITION_DURATION_MS
from .render_snapshot import load_render_snapshot_for_worker
from .process_runner import ProcessCancelled, ProcessShutdownUnconfirmed, check_cancelled, mark_shutdown_pending, run_process

MAX_RENDER_COMMAND_SECONDS = 4 * 60 * 60
MAX_RENDER_CLIPS = 500
MAX_RENDER_DURATION_SECONDS = 4 * 60 * 60
MAX_GRAPHIC_ARTIFACT_BYTES = 128 * 1024 * 1024
RENDER_HASH_CHUNK_BYTES = 1024 * 1024
_cancel_check = ContextVar('video_render_cancel_check', default=None)
_unsupervised_graphics = ContextVar('video_render_unsupervised_graphics', default=None)


def _ffmpeg_path():
    import shutil
    configured = getattr(settings, 'FFMPEG_PATH', 'ffmpeg')
    found = shutil.which(str(configured)) if not Path(str(configured)).is_absolute() else str(configured)
    if not found or not Path(found).is_file():
        raise RuntimeError('FFmpeg was not found. Install FFmpeg and add it to PATH.')
    return found


def _run(command, timeout=MAX_RENDER_COMMAND_SECONDS):
    run_process(command, timeout=timeout, cancel_check=_cancel_check.get())


def _render_one_clip(
    ffmpeg, clip, facecam, offset_seconds, output_path, options=None,
    transition_seconds=0.25, fade_in=None, fade_out=None,
    fade_in_seconds=None, fade_out_seconds=None,
):
    gameplay_path = resolve_asset_path(clip.gameplay_asset)
    start = float(clip.start_seconds)
    end = float(clip.end_seconds)
    duration = end - start
    command = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-y', '-ss', f'{start:.3f}', '-i', str(gameplay_path)]

    if facecam:
        facecam_path = resolve_asset_path(facecam)
        facecam_seek = max(0.0, start - offset_seconds)
        facecam_delay = max(0.0, offset_seconds - start)
        command += ['-ss', f'{facecam_seek:.3f}', '-i', str(facecam_path)]
        delay_expr = f'PTS-STARTPTS+{facecam_delay:.3f}/TB'
        filters = (
            '[0:v]fps=30,scale=1920:1080:force_original_aspect_ratio=decrease,'
            'pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1[base];'
            f'[1:v]setpts={delay_expr},scale=480:-2[cam];'
            '[base][cam]overlay=W-w-32:H-h-32:eof_action=repeat[v]'
        )
    else:
        filters = '[0:v]fps=30,scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1[v]'

    video_label = '[v]'
    if options and (
        options['effect'] != 'none' or options['transition'] != 'none'
        or fade_in is not None or fade_out is not None
    ):
        visual_filters = ['setpts=PTS-STARTPTS']
        if options['effect'] == 'vivid':
            visual_filters.append('eq=contrast=1.05:saturation=1.20')
        if options['transition'] == 'fade_black' and fade_in is None and fade_out is None:
            visual_filters.extend((
                f'fade=t=in:st=0:d={transition_seconds:.3f}',
                f'fade=t=out:st={duration - transition_seconds:.3f}:d={transition_seconds:.3f}',
            ))
        else:
            if fade_in:
                seconds = transition_seconds if fade_in_seconds is None else fade_in_seconds
                visual_filters.append(f'fade=t=in:st=0:d={seconds:.3f}')
            if fade_out:
                seconds = transition_seconds if fade_out_seconds is None else fade_out_seconds
                visual_filters.append(f'fade=t=out:st={duration - seconds:.3f}:d={seconds:.3f}')
        filters += ';[v]' + ','.join(visual_filters) + '[styled]'
        video_label = '[styled]'

    if not clip.gameplay_asset.audio_codec:
        silent_audio_index = 2 if facecam else 1
        command += ['-f', 'lavfi', '-t', f'{duration:.3f}', '-i', 'anullsrc=channel_layout=stereo:sample_rate=48000']

    command += ['-t', f'{duration:.3f}', '-filter_complex', filters, '-map', video_label]
    if clip.gameplay_asset.audio_codec:
        command += ['-map', '0:a:0']
    else:
        command += ['-map', f'{silent_audio_index}:a:0']

    command += [
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
        '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-ac', '2', '-ar', '48000',
        '-movflags', '+faststart', str(output_path),
    ]
    _run(command)


def _render_arcade_card(ffmpeg, output_path, seconds, outro=False):
    # All geometry and colors are code-owned constants; there is no user text or code.
    accent = '0xff4b93' if outro else '0x36d7ff'
    filters = (
        'drawbox=x=180:y=180:w=1560:h=720:color=0x202044:t=fill,'
        f'drawbox=x=200:y=200:w=1520:h=680:color={accent}:t=12,'
        f'drawbox=x=650:y=400:w=620:h=280:color={accent}:t=fill,'
        'drawbox=x=730:y=470:w=140:h=140:color=0x10102a:t=fill,'
        'drawbox=x=1050:y=470:w=140:h=140:color=0x10102a:t=fill,'
        'drawbox=x=910:y=570:w=100:h=55:color=0x10102a:t=fill,setsar=1'
    )
    _run([
        ffmpeg, '-hide_banner', '-loglevel', 'error', '-y',
        '-f', 'lavfi', '-i', f'color=c=0x10102a:s=1920x1080:r=30:d={seconds}',
        '-f', 'lavfi', '-t', str(seconds), '-i', 'anullsrc=channel_layout=stereo:sample_rate=48000',
        '-t', str(seconds), '-vf', filters, '-map', '0:v:0', '-map', '1:a:0',
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
        '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-ac', '2', '-ar', '48000',
        '-movflags', '+faststart', str(output_path),
    ])


def _render_graphic(*, preset_id, slot, duration_seconds, output_path):
    """Lazy adapter boundary; graphics.py owns renderer availability and CLI details."""
    from .graphics import render_graphic
    from .render_options import require_external_graphics_enabled

    require_external_graphics_enabled()
    # graphics.py is a separate, currently unsupervised Node/browser boundary.
    # Never acknowledge a job cancellation after entering it.
    state = _unsupervised_graphics.get()
    if state is not None:
        mark_shutdown_pending(uncertain=True)
        state[0] = True
    return render_graphic(
        preset_id=preset_id,
        slot=slot,
        duration_seconds=duration_seconds,
        output_path=output_path,
    )


def _normalize_graphic(ffmpeg, source_path, output_path, duration_seconds):
    source_path = Path(source_path).resolve()
    output_path = Path(output_path).resolve()
    _run([
        ffmpeg, '-hide_banner', '-loglevel', 'error', '-y',
        '-i', str(source_path),
        '-f', 'lavfi', '-t', str(duration_seconds), '-i',
        'anullsrc=channel_layout=stereo:sample_rate=48000',
        '-map', '0:v:0', '-map', '1:a:0',
        '-vf',
        'fps=30,scale=1920:1080:force_original_aspect_ratio=decrease,'
        'pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,'
        f'tpad=stop_mode=clone:stop_duration={duration_seconds},format=yuv420p',
        '-t', str(duration_seconds),
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
        '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-ac', '2', '-ar', '48000',
        '-movflags', '+faststart', str(output_path),
    ])
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise RuntimeError('The graphics adapter produced an empty normalized artifact.')
    if output_path.stat().st_size > MAX_GRAPHIC_ARTIFACT_BYTES:
        raise RuntimeError('The normalized graphics artifact exceeds its size limit.')


def _assert_staging_artifact(path, staging_root):
    path = Path(path)
    root = Path(staging_root).resolve()
    if path.is_symlink():
        raise RuntimeError('A renderer artifact must not be a symbolic link.')
    resolved = path.resolve()
    if root not in resolved.parents or not resolved.is_file():
        raise RuntimeError('A renderer artifact is missing or outside its render staging directory.')
    return resolved


def _render_crossfade(
    ffmpeg, clip_segments, clip_durations, output_path, temp_dir, duration_seconds,
):
    duration_seconds = Decimal(str(duration_seconds))
    clip_durations = [Decimal(str(duration)) for duration in clip_durations]
    staging_root = Path(temp_dir).resolve()
    if any(staging_root not in Path(path).resolve().parents for path in clip_segments):
        raise RuntimeError('Crossfade inputs must remain inside the render staging directory.')
    if staging_root not in Path(output_path).resolve().parents:
        raise RuntimeError('Crossfade output must remain inside the render staging directory.')
    if len(clip_segments) < 2:
        raise RuntimeError('Crossfade requires at least two clips.')
    if len(clip_segments) > MAX_CROSSFADE_CLIPS:
        raise RuntimeError(
            f'Crossfade is bounded to {MAX_CROSSFADE_CLIPS} clips per render.'
        )
    if any(duration < duration_seconds for duration in clip_durations):
        raise RuntimeError('Crossfade requires every clip to be at least 0.5 seconds.')

    graph = []
    for index in range(len(clip_segments)):
        graph.append(
            f'[{index}:v]settb=AVTB,setpts=PTS-STARTPTS[v{index}]'
        )
        graph.append(
            f'[{index}:a]aresample=48000,'
            'aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,'
            f'asetpts=PTS-STARTPTS[a{index}]'
        )

    joined_duration = clip_durations[0]
    video_label, audio_label = 'v0', 'a0'
    for index in range(1, len(clip_segments)):
        next_video = f'vx{index}'
        next_audio = f'ax{index}'
        offset = joined_duration - duration_seconds
        graph.append(
            f'[{video_label}][v{index}]xfade=transition=fade:'
            f'duration={duration_seconds:.3f}:offset={offset:.3f}[{next_video}]'
        )
        graph.append(
            f'[{audio_label}][a{index}]acrossfade=d={duration_seconds:.3f}:'
            f'c1=tri:c2=tri[{next_audio}]'
        )
        joined_duration += clip_durations[index] - duration_seconds
        video_label, audio_label = next_video, next_audio

    filter_graph = ';'.join(graph)
    command = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-y']
    for segment in clip_segments:
        command.extend(['-i', str(segment)])
    command += [
        '-filter_complex', filter_graph,
        '-map', f'[{video_label}]', '-map', f'[{audio_label}]',
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
        '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-ac', '2', '-ar', '48000',
        '-movflags', '+faststart', str(output_path),
    ]
    _run(command)
    if not Path(output_path).is_file() or Path(output_path).stat().st_size == 0:
        raise RuntimeError('FFmpeg produced an empty crossfade segment.')


def _render_clip_groups(ffmpeg, clip_segments, clip_durations, boundary_modes, temp_dir):
    """Crossfade only connected, explicitly selected boundaries; leave other joins untouched."""
    groups = []
    start = 0
    group_number = 0
    while start < len(clip_segments):
        end = start
        while end < len(clip_segments) - 1 and boundary_modes[end] == 'crossfade':
            end += 1
        if end == start:
            groups.append(clip_segments[start])
        else:
            group_number += 1
            joined = Path(temp_dir) / f'targeted-crossfade-{group_number:03d}.mp4'
            _render_crossfade(
                ffmpeg, clip_segments[start:end + 1], clip_durations[start:end + 1],
                joined, temp_dir, Decimal('0.5'),
            )
            groups.append(joined)
        start = end + 1
    return groups


def _render_file_version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _staged_output_checksum(path, cancel_check):
    """Hash only completed staging, with bounded reads and cancellation points."""
    digest = hashlib.sha256()
    # Staging is owned/writable; Windows FlushFileBuffers needs a writable handle.
    with Path(path).open('r+b') as source:
        before = os.fstat(source.fileno())
        while True:
            check_cancelled(cancel_check)
            chunk = source.read(RENDER_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
        # Flush media before the directory link and DB completion can be durable.
        os.fsync(source.fileno())
        after = os.fstat(source.fileno())
    check_cancelled(cancel_check)
    if _render_file_version(before) != _render_file_version(after):
        raise RuntimeError('Render staging changed while computing its checksum.')
    return digest.hexdigest(), after


def _sync_render_directory(path):
    # Python has no portable directory fsync on Windows; file fsync still applies.
    if os.name == 'posix':
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _finalize_job_output(job_id, staged_output, output, *, validate_locked=None,
                         message='Highlight video exported successfully.',
                         expected_project_id=None, cancel_check=None):
    """Serialize cancellation vs completion, with exclusive publication.

    CAS is the transaction's first DB operation (also serializes SQLite writers,
    where select_for_update alone is ineffective). A failed link/commit rolls
    back completion and removes only the artifact linked by this invocation.
    Must own the commit, not run inside a caller's production transaction.
    """
    check = cancel_check if cancel_check is not None else _cancel_check.get()
    output_sha256, staged_version = _staged_output_checksum(staged_output, check)
    published = False
    try:
        with transaction.atomic(durable=True):
            candidates = VideoJob.objects.filter(
                pk=job_id, status__in=(VideoJob.QUEUED, VideoJob.RUNNING),
                cancel_requested_at__isnull=True,
            )
            if expected_project_id is not None:
                candidates = candidates.filter(project_id=expected_project_id)
            changed = candidates.update(
                status=VideoJob.COMPLETED, progress=100,
                message=message,
                output_relative_path=output.relative_to(storage_root()).as_posix(),
                output_sha256=output_sha256,
                completed_at=timezone.now(),
            )
            if not changed:
                state = VideoJob.objects.filter(pk=job_id).values(
                    'status', 'cancel_requested_at',
                ).first()
                if state and (state['cancel_requested_at'] or state['status'] == VideoJob.CANCELLED):
                    raise ProcessCancelled()
                raise RuntimeError('Render job is no longer active; output was not published.')
            if validate_locked is not None:
                validate_locked()
            if _render_file_version(Path(staged_output).stat()) != _render_file_version(staged_version):
                raise RuntimeError('Render staging changed before publication.')
            os.link(staged_output, output)  # same-filesystem, atomic, no overwrite
            published = True
            if _render_file_version(output.stat()) != _render_file_version(staged_version):
                raise RuntimeError('Render artifact changed during publication.')
            _sync_render_directory(output.parent)
    except BaseException:
        if published:
            _remove_owned_output(staged_output, output)
        raise


def _remove_owned_output(staged, output):
    try:
        if os.path.samestat(Path(staged).stat(), Path(output).stat()):
            Path(output).unlink()
    except FileNotFoundError:
        pass


def render_job(job_id):
    # Lazy import: jobs imports this module while defining the shared contract.
    from .jobs import JobCancellationAcknowledged, JobCancellationUnconfirmed, cancellation_requested

    token = _cancel_check.set(lambda: cancellation_requested(job_id))
    unsafe = [False]
    graphics_token = _unsupervised_graphics.set(unsafe)
    try:
        try:
            check_cancelled(_cancel_check.get())
            _render_job(job_id)
        except Exception as exc:
            # _render_job's TemporaryDirectory has exited and _run has reaped.
            if isinstance(exc, ProcessShutdownUnconfirmed):
                raise
            if unsafe[0]:
                raise JobCancellationUnconfirmed(
                    'Cancellation pending: the graphics adapter cannot acknowledge '
                    'owned Node/browser shutdown. Operator verification is required.'
                ) from exc
            if isinstance(exc, ProcessCancelled):
                raise JobCancellationAcknowledged() from exc
            raise
    finally:
        _unsupervised_graphics.reset(graphics_token)
        _cancel_check.reset(token)


def _render_job(job_id):
    job = VideoJob.objects.select_related('project').get(pk=job_id)
    project = job.project
    (
        clips, options, graphics, transition_duration_ms,
        targeted_effects, targeted_transitions, snapshot_version,
    ) = load_render_snapshot_for_worker(job)
    from .render_options import require_graphics_options_enabled
    require_graphics_options_enabled(graphics)
    transition_seconds = transition_duration_ms / 1000
    targeted_effect_indexes = {
        item['clip_index'] for item in targeted_effects
    }
    targeted_transition_by_index = {
        item['after_clip_index']: item for item in targeted_transitions
    }
    boundary_modes = [options['transition']] * max(0, len(clips) - 1)
    if snapshot_version == 4:
        for index, item in targeted_transition_by_index.items():
            boundary_modes[index] = item['transition']
    ffmpeg = _ffmpeg_path()
    root = storage_root()
    project_root = root / 'projects' / str(project.pk)
    render_dir = project_root / 'renders'
    if root not in render_dir.resolve().parents:
        raise RuntimeError('Render output directory must remain inside managed storage.')
    render_dir.mkdir(parents=True, exist_ok=True)
    output = render_dir / f'highlights-{job.pk}.mp4'

    # renders/ may be a separate mount from project_root. Stage beneath the
    # destination directory so exclusive hard-link publication stays local.
    with tempfile.TemporaryDirectory(prefix='video-render-', dir=str(render_dir)) as temp_name:
        temp_dir = Path(temp_name)
        segments = []
        if graphics['intro']:
            graphic = graphics['intro']
            raw_path = temp_dir / 'renderer-intro.mp4'
            normalized_path = temp_dir / 'intro.mp4'
            _render_graphic(
                preset_id=graphic['preset_id'], slot='intro',
                duration_seconds=graphic['duration_seconds'], output_path=raw_path,
            )
            _assert_staging_artifact(raw_path, temp_dir)
            if raw_path.stat().st_size == 0:
                raise RuntimeError('The intro graphics adapter produced an empty artifact.')
            if raw_path.stat().st_size > MAX_GRAPHIC_ARTIFACT_BYTES:
                raise RuntimeError('The intro graphics artifact exceeds its size limit.')
            _normalize_graphic(ffmpeg, raw_path, normalized_path, graphic['duration_seconds'])
            _assert_staging_artifact(normalized_path, temp_dir)
            segments.append(normalized_path)
        if options['intro'] == 'arcade':
            segment = temp_dir / 'intro.mp4'
            _render_arcade_card(ffmpeg, segment, options['bumper_seconds'])
            segments.append(segment)
        clip_segments = []
        clip_durations = []
        for index, (clip, facecam, offset_ms) in enumerate(clips, start=1):
            segment = temp_dir / f'segment-{index:04d}.mp4'
            job.message = f'Rendering clip {index} of {len(clips)}'
            job.progress = int((index - 1) / len(clips) * 90)
            job.save(update_fields=['message', 'progress'])
            if snapshot_version == 4:
                clip_index = index - 1
                effect = (
                    'vivid'
                    if options['effect'] == 'vivid' or clip_index in targeted_effect_indexes
                    else 'none'
                )
                fade_in = (
                    (clip_index == 0 and options['transition'] == 'fade_black')
                    or (clip_index > 0 and boundary_modes[clip_index - 1] == 'fade_black')
                )
                fade_out = (
                    (clip_index == len(clips) - 1 and options['transition'] == 'fade_black')
                    or (
                        clip_index < len(clips) - 1
                        and boundary_modes[clip_index] == 'fade_black'
                    )
                )
                fade_in_ms = (
                    targeted_transition_by_index[clip_index - 1]['duration_ms']
                    if clip_index > 0
                    and clip_index - 1 in targeted_transition_by_index
                    and boundary_modes[clip_index - 1] == 'fade_black'
                    else transition_duration_ms
                )
                fade_out_ms = (
                    targeted_transition_by_index[clip_index]['duration_ms']
                    if clip_index in targeted_transition_by_index
                    and boundary_modes[clip_index] == 'fade_black'
                    else transition_duration_ms
                )
                _render_one_clip(
                    ffmpeg, clip, facecam, offset_ms / 1000.0, segment,
                    options={'effect': effect, 'transition': 'none'},
                    fade_in=fade_in, fade_out=fade_out,
                    fade_in_seconds=fade_in_ms / 1000 if fade_in else None,
                    fade_out_seconds=fade_out_ms / 1000 if fade_out else None,
                )
            elif options['effect'] == 'none' and options['transition'] == 'none':
                _render_one_clip(ffmpeg, clip, facecam, offset_ms / 1000.0, segment)
            else:
                render_kwargs = {'options': options}
                if options['transition'] == 'fade_black':
                    render_kwargs['transition_seconds'] = transition_seconds
                _render_one_clip(
                    ffmpeg, clip, facecam, offset_ms / 1000.0, segment, **render_kwargs,
                )
            clip_segments.append(segment)
            clip_durations.append(clip.duration_seconds)

        if snapshot_version == 4:
            segments.extend(_render_clip_groups(
                ffmpeg, clip_segments, clip_durations, boundary_modes, temp_dir,
            ))
        elif options['transition'] == 'crossfade':
            joined_clips = temp_dir / 'crossfaded-clips.mp4'
            _render_crossfade(
                ffmpeg, clip_segments, clip_durations, joined_clips, temp_dir,
                transition_seconds,
            )
            segments.append(joined_clips)
        else:
            segments.extend(clip_segments)

        if options['outro'] == 'arcade':
            segment = temp_dir / 'outro.mp4'
            _render_arcade_card(ffmpeg, segment, options['bumper_seconds'], outro=True)
            segments.append(segment)
        if graphics['outro']:
            graphic = graphics['outro']
            raw_path = temp_dir / 'renderer-outro.mp4'
            normalized_path = temp_dir / 'outro.mp4'
            _render_graphic(
                preset_id=graphic['preset_id'], slot='outro',
                duration_seconds=graphic['duration_seconds'], output_path=raw_path,
            )
            _assert_staging_artifact(raw_path, temp_dir)
            if raw_path.stat().st_size == 0:
                raise RuntimeError('The outro graphics adapter produced an empty artifact.')
            if raw_path.stat().st_size > MAX_GRAPHIC_ARTIFACT_BYTES:
                raise RuntimeError('The outro graphics artifact exceeds its size limit.')
            _normalize_graphic(ffmpeg, raw_path, normalized_path, graphic['duration_seconds'])
            _assert_staging_artifact(normalized_path, temp_dir)
            segments.append(normalized_path)

        concat_file = temp_dir / 'concat.txt'
        def concat_quote(path):
            return path.as_posix().replace('\\', '/').replace("'", "'\\''")
        concat_file.write_text(''.join(f"file '{concat_quote(p)}'\n" for p in segments), encoding='utf-8')
        job.message = 'Joining rendered clips'
        job.progress = 95
        job.save(update_fields=['message', 'progress'])
        staged_output = temp_dir / 'final.mp4'
        _run([
            ffmpeg, '-hide_banner', '-loglevel', 'error', '-y',
            '-f', 'concat', '-safe', '0', '-i', str(concat_file),
            '-c', 'copy', '-movflags', '+faststart', str(staged_output),
        ])
        if not staged_output.is_file() or staged_output.stat().st_size == 0:
            raise RuntimeError('FFmpeg produced an empty render.')
        _finalize_job_output(
            job.pk, staged_output, output, expected_project_id=job.project_id,
        )
