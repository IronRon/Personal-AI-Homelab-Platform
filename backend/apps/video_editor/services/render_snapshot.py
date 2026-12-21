import hashlib
import json
import re
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError

from apps.video_editor.models import MediaAsset, VideoClip, VideoDraft
from .media import _sha256, resolve_asset_path
from .pairing import effective_pairing
from .render_options import (
    DEFAULT_RENDER_OPTIONS, MAX_CROSSFADE_CLIPS, TRANSITION_DURATION_MS,
    validate_graphics_options, validate_render_options,
)

MAX_RENDER_CLIPS = 500
MAX_RENDER_DURATION_SECONDS = 4 * 60 * 60


def snapshot_hash(snapshot):
    encoded = json.dumps(snapshot, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _asset_record(asset):
    if not re.fullmatch(r'[0-9a-f]{64}', asset.sha256 or '') or not asset.relative_path:
        raise ValidationError('A source recording is missing its verified storage path or SHA-256 hash.')
    return {
        'id': asset.pk, 'project_id': str(asset.project_id), 'role': asset.role,
        'original_filename': asset.original_filename, 'relative_path': asset.relative_path,
        'sha256': asset.sha256, 'audio_codec': asset.audio_codec,
        'video_codec': asset.video_codec,
        'duration_seconds': str(asset.duration_seconds) if asset.duration_seconds is not None else None,
    }


def _capture_targeted_styles(project, included_clips):
    clip_indexes = {clip.pk: index for index, clip in enumerate(included_clips)}
    targeted_effects = []
    targeted_transitions = []
    seen_effect_indexes = set()
    seen_boundary_indexes = set()
    drafts = VideoDraft.objects.filter(
        job__project=project, render_proposal_approved=True,
    ).prefetch_related('suggestions__applied_clip')
    for draft in drafts:
        proposal = draft.render_proposal
        if not isinstance(proposal, dict):
            raise ValidationError('An approved render proposal is missing its validated settings.')
        if set(proposal) == {'effect', 'transition', 'graphics'}:
            # Render proposals saved before targeted styles remain valid global-only plans.
            effects, transitions = [], []
        elif set(proposal) == {
            'effect', 'transition', 'graphics', 'targeted_effects', 'targeted_transitions',
        }:
            effects = proposal.get('targeted_effects')
            transitions = proposal.get('targeted_transitions')
        else:
            raise ValidationError('An approved render proposal has an unsupported structure.')
        if not isinstance(effects, list) or not isinstance(transitions, list):
            raise ValidationError('An approved render proposal has invalid targeted styles.')
        suggestions = list(draft.suggestions.all())
        by_position = {item.position: item for item in suggestions}

        for item in effects:
            if not isinstance(item, dict) or set(item) != {'suggestion_position', 'effect'}:
                raise ValidationError('An approved targeted effect is malformed.')
            position, effect = item['suggestion_position'], item['effect']
            if type(position) is not int or effect != 'vivid' or position not in by_position:
                raise ValidationError('An approved targeted effect references an invalid suggestion.')
            suggestion = by_position[position]
            clip = suggestion.applied_clip
            if clip is None or not clip.included:
                continue
            if clip.project_id != project.pk or clip.pk not in clip_indexes:
                raise ValidationError('An approved targeted effect references another project.')
            index = clip_indexes[clip.pk]
            if index in seen_effect_indexes:
                raise ValidationError('More than one approved effect targets the same rendered clip.')
            seen_effect_indexes.add(index)
            targeted_effects.append({'clip_index': index, 'effect': effect})

        for item in transitions:
            if not isinstance(item, dict) or set(item) != {
                'after_position', 'before_position', 'transition',
            }:
                raise ValidationError('An approved targeted transition is malformed.')
            after = item['after_position']
            before = item['before_position']
            transition = item['transition']
            if (
                type(after) is not int or type(before) is not int
                or before != after + 1
                or transition not in ('fade_black', 'crossfade')
                or after not in by_position or before not in by_position
            ):
                raise ValidationError('An approved targeted transition references an invalid boundary.')
            left = by_position[after].applied_clip
            right = by_position[before].applied_clip
            if left is None or right is None or not left.included or not right.included:
                # The proposal does not affect a boundary unless both suggested clips are in the edit.
                continue
            if (
                left.project_id != project.pk or right.project_id != project.pk
                or left.pk not in clip_indexes or right.pk not in clip_indexes
            ):
                raise ValidationError('An approved targeted transition references another project.')
            left_index, right_index = clip_indexes[left.pk], clip_indexes[right.pk]
            if right_index != left_index + 1:
                raise ValidationError(
                    'A targeted transition requires its two approved suggestions to be adjacent '
                    'in the included clip order.'
                )
            if left.duration_seconds < Decimal('0.5') or right.duration_seconds < Decimal('0.5'):
                raise ValidationError(
                    'A targeted transition requires both included clips to be at least 0.5 seconds.'
                )
            if left_index in seen_boundary_indexes:
                raise ValidationError('More than one approved transition targets the same clip boundary.')
            seen_boundary_indexes.add(left_index)
            targeted_transitions.append({
                'after_clip_index': left_index,
                'transition': transition,
                'duration_ms': TRANSITION_DURATION_MS[transition],
            })

    return (
        sorted(targeted_effects, key=lambda item: item['clip_index']),
        sorted(targeted_transitions, key=lambda item: item['after_clip_index']),
    )


def _validate_crossfade_runs(clips, options, targeted_transitions):
    boundaries = [options['transition']] * max(0, len(clips) - 1)
    for item in targeted_transitions:
        boundaries[item['after_clip_index']] = item['transition']
    run_length = 1
    for transition in boundaries:
        if transition == 'crossfade':
            run_length += 1
            if run_length > MAX_CROSSFADE_CLIPS:
                raise ValidationError(
                    f'Crossfade is bounded to {MAX_CROSSFADE_CLIPS} clips per connected section.'
                )
        else:
            run_length = 1


def capture_render_snapshot(project, options=None, graphics=None):
    options = validate_render_options(options)
    graphics_snapshot = validate_graphics_options(graphics)
    has_graphics = any(graphics_snapshot.values())
    if has_graphics and (
        (graphics_snapshot['intro'] and options['intro'] != 'none')
        or (graphics_snapshot['outro'] and options['outro'] != 'none')
    ):
        raise ValidationError('Choose either a renderer graphic or an FFmpeg card for each slot, not both.')
    clips = list(project.clips.filter(included=True).select_related('gameplay_asset').order_by('position', 'id'))
    if not clips:
        raise ValidationError('Add at least one included clip before rendering.')
    if len(clips) > MAX_RENDER_CLIPS:
        raise ValidationError(f'Rendering is bounded to {MAX_RENDER_CLIPS} clips per job.')
    items = []
    total = Decimal(0)
    for clip in clips:
        clip.full_clean()
        if not clip.gameplay_asset.video_codec or clip.gameplay_asset.duration_seconds is None:
            raise ValidationError('Each gameplay recording needs video and a known duration.')
        total += clip.duration_seconds
        if options['transition'] in ('fade_black', 'crossfade') and clip.duration_seconds < Decimal('0.5'):
            raise ValidationError('Clip transitions require every included clip to be at least 0.5 seconds.')
        pairing = effective_pairing(clip.gameplay_asset, project)
        if pairing.facecam and not pairing.facecam.video_codec:
            raise ValidationError('The selected facecam recording has no video stream.')
        items.append({
            'gameplay': _asset_record(clip.gameplay_asset),
            'facecam': _asset_record(pairing.facecam) if pairing.facecam else None,
            'offset_ms': pairing.offset_ms,
            'start_seconds': str(clip.start_seconds),
            'end_seconds': str(clip.end_seconds),
        })
    total += options['bumper_seconds'] * sum(
        options[key] != 'none' for key in ('intro', 'outro')
    )
    total += sum(
        item['duration_seconds'] for item in graphics_snapshot.values() if item is not None
    )
    if total > MAX_RENDER_DURATION_SECONDS:
        raise ValidationError('Rendering is bounded to four hours of included source footage per job.')
    if options['transition'] == 'crossfade' and len(items) < 2:
        raise ValidationError('Crossfade requires at least two included clips.')
    if options['transition'] == 'crossfade' and len(items) > MAX_CROSSFADE_CLIPS:
        raise ValidationError(
            f'Crossfade is bounded to {MAX_CROSSFADE_CLIPS} clips per render.'
        )
    targeted_effects, targeted_transitions = _capture_targeted_styles(project, clips)
    _validate_crossfade_runs(clips, options, targeted_transitions)
    snapshot = {'version': 2, 'project_id': str(project.pk), 'clips': items, 'options': options}
    if graphics is not None or options['transition'] != 'none':
        snapshot.update({
            'version': 3,
            'graphics': graphics_snapshot,
            'transition_duration_ms': TRANSITION_DURATION_MS[options['transition']],
        })
    if targeted_effects or targeted_transitions:
        snapshot.update({
            'version': 4,
            'graphics': graphics_snapshot,
            'transition_duration_ms': TRANSITION_DURATION_MS[options['transition']],
            'targeted_effects': targeted_effects,
            'targeted_transitions': targeted_transitions,
        })
    return snapshot


def _load_render_snapshot(job):
    snapshot = job.render_snapshot
    if snapshot is None:
        raise RuntimeError('Legacy render has no captured edit. Queue a new render after reviewing the edit.')
    try:
        if snapshot_hash(snapshot) != job.render_snapshot_hash:
            raise ValueError('snapshot checksum mismatch')
        version = snapshot.get('version')
        targeted_effects = []
        targeted_transitions = []
        if version == 1 and set(snapshot) == {'version', 'project_id', 'clips'}:
            options = validate_render_options(None)
            graphics = validate_graphics_options(None)
            transition_duration_ms = TRANSITION_DURATION_MS['none']
        elif version == 2 and set(snapshot) == {'version', 'project_id', 'clips', 'options'}:
            if not isinstance(snapshot['options'], dict) or set(snapshot['options']) != set(DEFAULT_RENDER_OPTIONS):
                raise ValueError('invalid render options')
            if snapshot['options']['transition'] == 'crossfade':
                raise ValueError('crossfade snapshots require version 3')
            options = validate_render_options(snapshot['options'])
            graphics = validate_graphics_options(None)
            transition_duration_ms = TRANSITION_DURATION_MS[options['transition']]
        elif version == 3 and set(snapshot) == {
            'version', 'project_id', 'clips', 'options', 'graphics', 'transition_duration_ms',
        }:
            if not isinstance(snapshot['options'], dict) or set(snapshot['options']) != set(DEFAULT_RENDER_OPTIONS):
                raise ValueError('invalid render options')
            options = validate_render_options(snapshot['options'])
            transition_duration_ms = snapshot['transition_duration_ms']
            if (
                type(transition_duration_ms) is not int
                or transition_duration_ms != TRANSITION_DURATION_MS[options['transition']]
            ):
                raise ValueError('invalid transition duration')
            graphics = validate_graphics_options(snapshot['graphics'])
            if any(graphics.values()) and (
                (graphics['intro'] and options['intro'] != 'none')
                or (graphics['outro'] and options['outro'] != 'none')
            ):
                raise ValueError('conflicting graphics and FFmpeg card selections')
        elif version == 4 and set(snapshot) == {
            'version', 'project_id', 'clips', 'options', 'graphics',
            'transition_duration_ms', 'targeted_effects', 'targeted_transitions',
        }:
            if not isinstance(snapshot['options'], dict) or set(snapshot['options']) != set(DEFAULT_RENDER_OPTIONS):
                raise ValueError('invalid render options')
            options = validate_render_options(snapshot['options'])
            transition_duration_ms = snapshot['transition_duration_ms']
            if (
                type(transition_duration_ms) is not int
                or transition_duration_ms != TRANSITION_DURATION_MS[options['transition']]
            ):
                raise ValueError('invalid transition duration')
            graphics = validate_graphics_options(snapshot['graphics'])
            if any(graphics.values()) and (
                (graphics['intro'] and options['intro'] != 'none')
                or (graphics['outro'] and options['outro'] != 'none')
            ):
                raise ValueError('conflicting graphics and FFmpeg card selections')
        else:
            raise ValueError('unsupported snapshot')
        if snapshot['project_id'] != str(job.project_id):
            raise ValueError('wrong project')
        items = snapshot['clips']
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_RENDER_CLIPS:
            raise ValueError('invalid clip count')
        checked_files = {}
        total = Decimal(0)

        def asset_from_record(data, role):
            keys = {'id', 'project_id', 'role', 'original_filename', 'relative_path',
                    'sha256', 'audio_codec', 'video_codec', 'duration_seconds'}
            if not isinstance(data, dict) or set(data) != keys:
                raise ValueError('invalid asset')
            if data['project_id'] != str(job.project_id) or data['role'] != role or not data['video_codec']:
                raise ValueError('invalid source role or project')
            if not isinstance(data['sha256'], str) or len(data['sha256']) != 64:
                raise ValueError('invalid source hash')
            asset = MediaAsset(**data)
            path = resolve_asset_path(asset)
            expected = data['sha256']
            if path not in checked_files:
                checked_files[path] = _sha256(path)
            if checked_files[path] != expected:
                raise ValueError('source content differs from captured recording')
            return asset

        result = []
        for item in items:
            if set(item) != {'gameplay', 'facecam', 'offset_ms', 'start_seconds', 'end_seconds'}:
                raise ValueError('invalid clip')
            gameplay = asset_from_record(item['gameplay'], MediaAsset.GAMEPLAY)
            facecam = asset_from_record(item['facecam'], MediaAsset.FACECAM) if item['facecam'] else None
            start, end = Decimal(item['start_seconds']), Decimal(item['end_seconds'])
            duration = Decimal(gameplay.duration_seconds)
            offset = item['offset_ms']
            if (not start.is_finite() or not end.is_finite() or not duration.is_finite()
                    or not 0 <= start < end <= duration
                    or type(offset) is not int or not -43_200_000 <= offset <= 43_200_000):
                raise ValueError('invalid source timestamps or offset')
            total += end - start
            if options['transition'] in ('fade_black', 'crossfade') and end - start < Decimal('0.5'):
                raise ValueError('clip transition requires clips of at least 0.5 seconds')
            result.append((VideoClip(project_id=job.project_id, gameplay_asset=gameplay,
                                     start_seconds=start, end_seconds=end), facecam, offset))
        total += options['bumper_seconds'] * sum(
            options[key] != 'none' for key in ('intro', 'outro')
        )
        total += sum(item['duration_seconds'] for item in graphics.values() if item is not None)
        if options['transition'] == 'crossfade' and len(result) < 2:
            raise ValueError('crossfade requires at least two clips')
        if options['transition'] == 'crossfade' and len(result) > MAX_CROSSFADE_CLIPS:
            raise ValueError('crossfade clip count exceeds limit')

        if version == 4:
            effect_items = snapshot['targeted_effects']
            transition_items = snapshot['targeted_transitions']
            if (
                not isinstance(effect_items, list) or len(effect_items) > len(result)
                or not isinstance(transition_items, list)
                or len(transition_items) > max(0, len(result) - 1)
            ):
                raise ValueError('invalid targeted style count')
            seen_effects = set()
            for item in effect_items:
                if (
                    not isinstance(item, dict) or set(item) != {'clip_index', 'effect'}
                    or type(item['clip_index']) is not int
                    or not 0 <= item['clip_index'] < len(result)
                    or item['effect'] != 'vivid'
                    or item['clip_index'] in seen_effects
                ):
                    raise ValueError('invalid targeted clip effect')
                seen_effects.add(item['clip_index'])
                targeted_effects.append(dict(item))
            seen_boundaries = set()
            for item in transition_items:
                if (
                    not isinstance(item, dict)
                    or set(item) != {'after_clip_index', 'transition', 'duration_ms'}
                    or type(item['after_clip_index']) is not int
                    or not 0 <= item['after_clip_index'] < len(result) - 1
                    or item['transition'] not in ('fade_black', 'crossfade')
                    or type(item['duration_ms']) is not int
                    or item['duration_ms'] != TRANSITION_DURATION_MS[item['transition']]
                    or item['after_clip_index'] in seen_boundaries
                ):
                    raise ValueError('invalid targeted boundary transition')
                seen_boundaries.add(item['after_clip_index'])
                left_duration = result[item['after_clip_index']][0].duration_seconds
                right_duration = result[item['after_clip_index'] + 1][0].duration_seconds
                if left_duration < Decimal('0.5') or right_duration < Decimal('0.5'):
                    raise ValueError('targeted transitions require adjacent clips of at least 0.5 seconds')
                targeted_transitions.append(dict(item))
            try:
                _validate_crossfade_runs(
                    [item[0] for item in result], options, targeted_transitions,
                )
            except ValidationError as exc:
                raise ValueError(str(exc)) from exc
        if total > MAX_RENDER_DURATION_SECONDS:
            raise ValueError('render duration exceeds limit')
        return (
            result, options, graphics, transition_duration_ms,
            targeted_effects, targeted_transitions, version,
        )
    except (ValueError, TypeError, KeyError, InvalidOperation, AttributeError) as exc:
        raise RuntimeError(f'Invalid render snapshot: {exc}') from exc


def load_render_snapshot(job):
    """Compatibility interface retained for callers that predate renderer graphics."""
    clips, options, *_ = _load_render_snapshot(job)
    return clips, options


def load_render_snapshot_with_graphics(job):
    clips, options, graphics, transition_duration_ms, *_ = _load_render_snapshot(job)
    return clips, options, graphics, transition_duration_ms


def load_render_snapshot_for_worker(job):
    return _load_render_snapshot(job)
