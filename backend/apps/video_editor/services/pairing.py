import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable, Literal

from apps.video_editor.models import MediaAsset, VideoPairing

_ROLE_WORDS = {
    'gameplay', 'game', 'facecam', 'camera', 'cam', 'recording', 'capture',
    'video', 'screen', 'webcam',
}

# These helpers are independent of the legacy suggestion/confidence heuristic below.
# They read only the supplied assets and embedded metadata, never the database or
# filesystem. Callers must supply the complete, project-scoped camera candidate set
# and resolve any camera assignments that conflict across gameplay recordings.


@dataclass(frozen=True)
class RoleSuggestion:
    role: Literal['gameplay', 'facecam'] | None
    reason: Literal['gameplay', 'camera', 'both', 'neither']
    requires_confirmation: bool


def suggest_filename_role(filename: str) -> RoleSuggestion:
    """Match literal substrings case-insensitively in a single filename, not a path."""
    if not isinstance(filename, str) or not filename or len(filename) > 255 or any(
        char in filename for char in ('/', '\\', '\0')
    ):
        return RoleSuggestion(None, 'neither', True)
    name = filename.casefold()
    gameplay, camera = 'gameplay' in name, 'camera' in name
    if gameplay and camera:
        return RoleSuggestion(None, 'both', True)
    if gameplay:
        return RoleSuggestion('gameplay', 'gameplay', False)
    if camera:
        return RoleSuggestion('facecam', 'camera', False)
    return RoleSuggestion(None, 'neither', True)


def _embedded_time(value):
    """Accept the same aware, bounded timestamps as the importer."""
    if not isinstance(value, datetime) or not 1970 <= value.year <= 2100:
        return None
    try:
        if value.utcoffset() is None:
            return None
        result = value.astimezone(timezone.utc)
        return result if 1970 <= result.year <= 2100 else None
    except (ValueError, OverflowError, TypeError):
        return None


def _embedded_duration(value):
    # Match the model's max_digits=12, decimal_places=3 bound. Do not coerce
    # floats, strings, booleans, NaNs, or arbitrarily precise external values.
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        return None
    value = Decimal(value)
    if not value.is_finite() or not Decimal(0) < value <= Decimal('999999999.999'):
        return None
    if value.as_tuple().exponent < -3:
        return None
    return value


def _seconds(delta):
    return Decimal(delta.days * 86400 + delta.seconds) + Decimal(delta.microseconds) / 1000000


@dataclass(frozen=True)
class ChronologyDecision:
    # On uncertainty this is the original input, NOT an approved chronology.
    assets: tuple[MediaAsset, ...]
    requires_confirmation: bool
    reason: str


def decide_gameplay_chronology(assets: Iterable[MediaAsset]) -> ChronologyDecision:
    """Order non-overlapping recordings by embedded start time; never use import time.

    Missing/invalid starts or durations, tied starts and overlapping intervals
    require confirmation. Metadata remains a hint even when ordering is possible.
    """
    original = tuple(assets)
    if not original:
        return ChronologyDecision(original, False, 'No gameplay recordings to order.')
    times = [_embedded_time(asset.recording_created_at) for asset in original]
    durations = [_embedded_duration(asset.duration_seconds) for asset in original]
    if any(value is None for value in times):
        return ChronologyDecision(original, True, 'Missing or invalid embedded recording timestamp; confirm order.')
    if any(value is None for value in durations):
        return ChronologyDecision(original, True, 'Missing or invalid duration; confirm order.')
    ordered = sorted(zip(times, durations, original), key=lambda entry: entry[0])
    for previous, current in zip(ordered, ordered[1:]):
        difference = _seconds(current[0] - previous[0])
        if difference == 0:
            return ChronologyDecision(original, True, 'Embedded recording timestamps are tied; confirm order.')
        if difference < previous[1]:
            return ChronologyDecision(original, True, 'Gameplay recording intervals overlap; confirm order.')
    return ChronologyDecision(
        tuple(entry[2] for entry in ordered), False,
        'Ordered by embedded timestamps and non-overlapping durations; metadata is not proof.',
    )


@dataclass(frozen=True)
class PairingEvidence:
    camera: MediaAsset
    gameplay_timestamp: datetime | None
    camera_timestamp: datetime | None
    gameplay_duration_seconds: Decimal | None
    camera_duration_seconds: Decimal | None
    overlap_seconds: Decimal | None
    sync_offset_ms: int | None
    reason: str


@dataclass(frozen=True)
class PairingDecision:
    camera: MediaAsset | None
    evidence: tuple[PairingEvidence, ...]
    confidence: Literal['low', 'medium', 'high']
    requires_confirmation: bool
    reason: str


def _pair_evidence(gameplay, camera):
    game_time = _embedded_time(gameplay.recording_created_at)
    camera_time = _embedded_time(camera.recording_created_at)
    game_duration = _embedded_duration(gameplay.duration_seconds)
    camera_duration = _embedded_duration(camera.duration_seconds)
    values = (camera, game_time, camera_time, game_duration, camera_duration)
    if game_time is None or camera_time is None or game_duration is None or camera_duration is None:
        return PairingEvidence(*values, None, None, 'Missing or invalid embedded timestamp or duration.')
    offset = _seconds(camera_time - game_time)
    if abs(offset) > 43200:
        return PairingEvidence(*values, None, None, 'Embedded timestamp offset exceeds twelve hours.')
    overlap = max(Decimal(0), min(game_duration, offset + camera_duration) - max(Decimal(0), offset))
    # Existing code truncates toward zero. Flag sub-millisecond offsets instead of
    # silently treating their truncation as an exact automatic alignment.
    offset_ms = int(offset * 1000)
    return PairingEvidence(
        *values, overlap, offset_ms,
        'Embedded intervals overlap.' if overlap else 'Embedded intervals do not overlap.',
    )


def decide_facecam_pair(gameplay: MediaAsset, candidates: Iterable[MediaAsset]) -> PairingDecision:
    """Suggest a pair and expose every candidate's evidence, without DB access.

    Proceed only with exactly one supplied candidate, valid timestamps/durations,
    a whole-millisecond start offset of at most one second, durations within one
    second, and overlap covering at least 98% of the longer recording. All other
    cases require confirmation. Caller must supply the complete project candidate
    set and check cross-gameplay assignment conflicts. High confidence is only a
    metadata heuristic, never proof of pairing or synchronization.
    """
    cameras = tuple(candidates)
    if gameplay.project_id is None or gameplay.role != MediaAsset.GAMEPLAY:
        raise ValueError('Gameplay must have a project and gameplay role.')
    if any(camera.project_id != gameplay.project_id or camera.role != MediaAsset.FACECAM for camera in cameras):
        raise ValueError('Every camera must have the same project and facecam role.')
    evidence = tuple(_pair_evidence(gameplay, camera) for camera in cameras)
    possible = [item for item in evidence if item.overlap_seconds is not None and item.overlap_seconds > 0]
    if not possible:
        return PairingDecision(None, evidence, 'low', True, 'No overlapping candidate established; confirm pairing and alignment.')
    # A tie is not broken by filename, filesystem time, input order, or database ID.
    def rank(item):
        return (item.overlap_seconds / max(item.gameplay_duration_seconds, item.camera_duration_seconds),
                -abs(item.gameplay_duration_seconds - item.camera_duration_seconds),
                -abs(item.sync_offset_ms))
    best_rank = max(map(rank, possible))
    best = [item for item in possible if rank(item) == best_rank]
    if len(best) != 1:
        return PairingDecision(None, evidence, 'low', True, 'Equally supported candidates; confirm pairing and alignment.')
    item = best[0]
    exact_ms = _seconds(item.camera_timestamp - item.gameplay_timestamp) * 1000
    automatic = (
        len(cameras) == 1 and exact_ms == item.sync_offset_ms and abs(exact_ms) <= 1000
        and abs(item.gameplay_duration_seconds - item.camera_duration_seconds) <= 1
        and item.overlap_seconds / max(item.gameplay_duration_seconds, item.camera_duration_seconds) >= Decimal('0.98')
    )
    if automatic:
        return PairingDecision(item.camera, evidence, 'high', False,
                               'Unique close metadata match; metadata does not prove pairing or sync.')
    return PairingDecision(item.camera, evidence, 'medium', True,
                           'Possible metadata match; confirm pairing and alignment. Metadata does not prove sync.')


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
