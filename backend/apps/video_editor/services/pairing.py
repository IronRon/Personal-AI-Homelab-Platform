import re
from dataclasses import dataclass
from decimal import Decimal

from apps.video_editor.models import MediaAsset, VideoPairing

_ROLE_WORDS = {
    'gameplay', 'game', 'facecam', 'camera', 'cam', 'recording', 'capture',
    'video', 'screen', 'webcam',
}


def _name_tokens(asset):
    words = re.findall(r'[a-z0-9]+', asset.original_filename.casefold())
    return {word for word in words if word not in _ROLE_WORDS and len(word) > 1}


def _duration_distance(gameplay, facecam):
    if not gameplay.duration_seconds or not facecam.duration_seconds:
        return Decimal('1')
    longest = max(gameplay.duration_seconds, facecam.duration_seconds)
    return abs(gameplay.duration_seconds - facecam.duration_seconds) / longest


def _timestamp_overlap(gameplay, camera):
    if not (gameplay.recording_created_at and camera.recording_created_at
            and gameplay.duration_seconds and camera.duration_seconds):
        return None
    try:
        delta = camera.recording_created_at - gameplay.recording_created_at
        offset = Decimal(delta.days * 86400 + delta.seconds) + Decimal(delta.microseconds) / 1000000
        if abs(offset) > 43200:
            return None
        overlap = min(gameplay.duration_seconds, offset + camera.duration_seconds) - max(Decimal(0), offset)
        if overlap <= 0:
            return None
        score = overlap / min(gameplay.duration_seconds, camera.duration_seconds)
        return score, int(offset * 1000)
    except (TypeError, ValueError, ArithmeticError):
        return None


def suggest_facecam_pair(gameplay, candidates=None):
    """Suggest using untrusted embedded recording metadata, never file/import dates."""
    cameras = list(candidates if candidates is not None else
                   MediaAsset.objects.filter(project_id=gameplay.project_id, role=MediaAsset.FACECAM))
    if not cameras:
        return {
            'facecam_asset': None, 'confidence': VideoPairing.LOW,
            'rationale': 'No facecam is available. The suggested offset is 0 ms; verify sync manually.',
            'sync_offset_ms': 0,
        }

    game_tokens = _name_tokens(gameplay)
    ranked = []
    for camera in cameras:
        camera_tokens = _name_tokens(camera)
        union = game_tokens | camera_tokens
        name_score = Decimal(len(game_tokens & camera_tokens)) / len(union) if union else Decimal(0)
        distance = _duration_distance(gameplay, camera)
        timing = _timestamp_overlap(gameplay, camera)
        ranked.append((timing[0] if timing else Decimal(0), name_score, -distance, camera, timing))
    ranked.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3].pk))
    _, name_score, negative_distance, camera, timing = ranked[0]
    distance = -negative_distance

    if len(cameras) == 1:
        confidence = VideoPairing.MEDIUM
        rationale = 'Only available facecam; pairing is suggested by availability, not verified sync.'
    elif name_score >= Decimal('0.60') and distance <= Decimal('0.20'):
        confidence = VideoPairing.HIGH
        rationale = 'Filename tokens and recording durations are similar; sync still needs verification.'
    elif name_score >= Decimal('0.25') or distance <= Decimal('0.10'):
        confidence = VideoPairing.MEDIUM
        rationale = 'Filename or duration suggests a possible pair; verify the selection and sync.'
    else:
        confidence = VideoPairing.LOW
        rationale = 'Weak filename/duration match; choose the correct facecam and sync manually.'
    if timing:
        rationale += ' Embedded creation times overlap; timestamps may be inaccurate and require manual verification.'
    return {
        'facecam_asset': camera,
        'confidence': confidence,
        'rationale': rationale,
        'sync_offset_ms': timing[1] if timing else 0,
    }


def assess_pair_confidence(gameplay, facecam):
    if facecam is None:
        return VideoPairing.LOW
    cameras = MediaAsset.objects.filter(
        project_id=gameplay.project_id, role=MediaAsset.FACECAM,
    ).count()
    if cameras == 1:
        return VideoPairing.MEDIUM
    game_tokens = _name_tokens(gameplay)
    camera_tokens = _name_tokens(facecam)
    union = game_tokens | camera_tokens
    name_score = Decimal(len(game_tokens & camera_tokens)) / len(union) if union else Decimal(0)
    distance = _duration_distance(gameplay, facecam)
    if name_score >= Decimal('0.60') and distance <= Decimal('0.20'):
        return VideoPairing.HIGH
    if name_score >= Decimal('0.25') or distance <= Decimal('0.10'):
        return VideoPairing.MEDIUM
    return VideoPairing.LOW


@dataclass(frozen=True)
class EffectivePairing:
    facecam: MediaAsset | None
    offset_ms: int
    explicit: bool


def effective_pairing(gameplay, legacy_project=None):
    """Use a confirmed pair, otherwise preserve the project's legacy convention."""
    try:
        pairing = gameplay.facecam_pairing
    except VideoPairing.DoesNotExist:
        pairing = None
    if pairing is not None and pairing.confirmed:
        if not -43_200_000 <= pairing.sync_offset_ms <= 43_200_000:
            raise ValueError('Saved gameplay/facecam offset exceeds the twelve-hour bound.')
        if pairing.facecam_asset_id and (
            pairing.facecam_asset.project_id != gameplay.project_id
            or pairing.facecam_asset.role != MediaAsset.FACECAM
        ):
            raise ValueError('Saved facecam pairing is outside the gameplay project or has the wrong role.')
        return EffectivePairing(pairing.facecam_asset, pairing.sync_offset_ms, True)

    project = legacy_project or gameplay.project
    facecam = project.assets.filter(role=MediaAsset.FACECAM).order_by('-imported_at', '-pk').first()
    if not -43_200_000 <= project.facecam_sync_offset_ms <= 43_200_000:
        raise ValueError('Legacy project facecam offset exceeds the twelve-hour bound.')
    return EffectivePairing(facecam, project.facecam_sync_offset_ms, False)


def aligned_source_time(source_seconds, offset_ms):
    """Map a facecam-local source timestamp onto the gameplay source clock."""
    return Decimal(source_seconds) + Decimal(offset_ms) / Decimal(1000)
