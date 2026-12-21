from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Protocol


class EditPlanValidationError(ValueError):
    pass


def _decimal(value, label):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise EditPlanValidationError(f'{label} must be a finite number.') from exc
    if not result.is_finite():
        raise EditPlanValidationError(f'{label} must be a finite number.')
    return result


def _freeze_plan_value(value):
    if isinstance(value, Mapping):
        return MappingProxyType({
            key: _freeze_plan_value(item) for key, item in value.items()
        })
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_plan_value(item) for item in value)
    return value


@dataclass(frozen=True)
class TranscriptSegment:
    start_seconds: Decimal
    end_seconds: Decimal
    text: str

    def __post_init__(self):
        start = _decimal(self.start_seconds, 'Transcript start')
        end = _decimal(self.end_seconds, 'Transcript end')
        object.__setattr__(self, 'start_seconds', start)
        object.__setattr__(self, 'end_seconds', end)
        if start < 0 or end <= start:
            raise EditPlanValidationError('Transcript timestamps must form a positive range.')
        if not isinstance(self.text, str) or not self.text.strip():
            raise EditPlanValidationError('Transcript text cannot be empty.')


@dataclass(frozen=True)
class ParameterRule:
    kind: str
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class PresetDefinition:
    preset_id: str | None
    label: str
    renderer: str
    description: str
    parameters: Mapping[str, ParameterRule]


PRESET_CATALOG = MappingProxyType({
    'transition.fade': PresetDefinition(
        preset_id='transition.fade',
        label='Fade through black',
        renderer='ffmpeg',
        description='A short fade between adjacent clips.',
        parameters=MappingProxyType({
            'duration_seconds': ParameterRule(
                kind='number',
                minimum=Decimal('0.25'),
                maximum=Decimal('2.00'),
            ),
        }),
    ),
    'overlay.lower_third': PresetDefinition(
        preset_id='overlay.lower_third',
        label='Lower third',
        renderer='remotion',
        description='A reusable title overlay for a speaker or segment.',
        parameters=MappingProxyType({
            'duration_seconds': ParameterRule(
                kind='number',
                minimum=Decimal('1.00'),
                maximum=Decimal('10.00'),
            ),
            'placement': ParameterRule(
                kind='choice',
                choices=('bottom-left', 'bottom-right'),
            ),
        }),
    ),
    'scene.essay_title': PresetDefinition(
        preset_id='scene.essay_title',
        label='Video essay title scene',
        renderer='hyperframes',
        description='A scene-based title composition for a later video-essay workflow.',
        parameters=MappingProxyType({
            'duration_seconds': ParameterRule(
                kind='number',
                minimum=Decimal('1.00'),
                maximum=Decimal('20.00'),
            ),
        }),
    ),
})


def validate_preset_configuration(preset_id, parameters):
    if not isinstance(preset_id, str) or not preset_id:
        raise EditPlanValidationError('A preset ID is required.')
    if not isinstance(parameters, Mapping) or any(
        not isinstance(name, str) for name in parameters
    ):
        raise EditPlanValidationError('Preset parameters must be a named object.')
    try:
        preset = PRESET_CATALOG[preset_id]
    except KeyError as exc:
        raise EditPlanValidationError(f'Unknown preset: {preset_id}.') from exc

    if set(parameters) != set(preset.parameters):
        raise EditPlanValidationError(
            f'Preset {preset_id} requires exactly these parameters: '
            f'{", ".join(sorted(preset.parameters))}.'
        )

    normalized = {}
    for name, rule in preset.parameters.items():
        value = parameters[name]
        if rule.kind == 'number':
            if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
                raise EditPlanValidationError(f'{name} must be numeric.')
            numeric_value = _decimal(value, name)
            if rule.minimum is not None and numeric_value < rule.minimum:
                raise EditPlanValidationError(f'{name} is below the allowed minimum.')
            if rule.maximum is not None and numeric_value > rule.maximum:
                raise EditPlanValidationError(f'{name} is above the allowed maximum.')
            normalized[name] = numeric_value
        elif rule.kind == 'choice':
            if not isinstance(value, str) or value not in rule.choices:
                raise EditPlanValidationError(
                    f'{name} must be one of: {", ".join(rule.choices)}.'
                )
            normalized[name] = value
        else:
            raise EditPlanValidationError(f'Unsupported parameter rule: {rule.kind}.')
    return normalized


class GraphicsRendererUnavailableError(RuntimeError):
    """The catalog entry is not an implemented graphics renderer."""


@dataclass(frozen=True)
class GraphicsPreset:
    preset_id: str
    parameters: Mapping[str, object]


@dataclass(frozen=True)
class GraphicsComposition:
    """Catalog-only data for one renderer; not a render plan or an artifact."""

    renderer: str
    presets: Sequence[Mapping[str, object]]

    def __post_init__(self):
        if not isinstance(self.renderer, str) or self.renderer not in ('remotion', 'hyperframes'):
            raise EditPlanValidationError('Graphics renderer must be remotion or hyperframes.')
        if (
            not isinstance(self.presets, (list, tuple))
            or not 1 <= len(self.presets) <= 16
        ):
            raise EditPlanValidationError('A graphics composition requires 1 to 16 presets.')

        validated = []
        for item in self.presets:
            if not isinstance(item, Mapping) or set(item) != {'preset_id', 'parameters'}:
                raise EditPlanValidationError(
                    'Each graphics preset requires exactly preset_id and parameters.'
                )
            preset_id = item['preset_id']
            parameters = validate_preset_configuration(preset_id, item['parameters'])
            if PRESET_CATALOG[preset_id].renderer != self.renderer:
                raise EditPlanValidationError(
                    'All graphics presets must belong to the selected renderer.'
                )
            validated.append(GraphicsPreset(preset_id, MappingProxyType(parameters)))
        object.__setattr__(self, 'presets', tuple(validated))

    def require_available(self):
        """Fail closed until an actual, separately reviewed integration exists."""
        raise GraphicsRendererUnavailableError(
            f'{self.renderer} graphics rendering is not integrated; '
            'use the existing FFmpeg export without these catalog presets.'
        )


@dataclass(frozen=True)
class MediaSource:
    asset_id: int
    name: str
    duration_seconds: Decimal

    def __post_init__(self):
        duration = _decimal(self.duration_seconds, 'Source duration')
        object.__setattr__(self, 'duration_seconds', duration)
        if (
            isinstance(self.asset_id, bool)
            or not isinstance(self.asset_id, int)
            or self.asset_id < 1
        ):
            raise EditPlanValidationError('A source asset ID must be positive.')
        if not isinstance(self.name, str) or not self.name.strip():
            raise EditPlanValidationError('A source name is required.')
        if duration <= 0:
            raise EditPlanValidationError('A source must have a positive duration.')


@dataclass(frozen=True)
class EditSuggestion:
    suggestion_id: str
    source_asset_id: int
    title: str
    start_seconds: Decimal
    end_seconds: Decimal
    rationale: str
    preset_id: str
    preset_parameters: Mapping[str, object]

    def __post_init__(self):
        start = _decimal(self.start_seconds, 'Suggestion start')
        end = _decimal(self.end_seconds, 'Suggestion end')
        object.__setattr__(self, 'start_seconds', start)
        object.__setattr__(self, 'end_seconds', end)
        if self.preset_id is None:
            if self.preset_parameters != {}:
                raise EditPlanValidationError('A suggestion without a preset cannot have parameters.')
            object.__setattr__(self, 'preset_parameters', MappingProxyType({}))
        else:
            object.__setattr__(
                self,
                'preset_parameters',
                MappingProxyType(validate_preset_configuration(self.preset_id, self.preset_parameters)),
            )
        if (
            isinstance(self.source_asset_id, bool)
            or not isinstance(self.source_asset_id, int)
            or self.source_asset_id < 1
        ):
            raise EditPlanValidationError('A suggestion source ID must be positive.')
        if (
            not isinstance(self.suggestion_id, str)
            or not self.suggestion_id.strip()
            or not isinstance(self.title, str)
            or not self.title.strip()
            or len(self.title) > 160
        ):
            raise EditPlanValidationError('A suggestion needs an ID and title.')
        if not isinstance(self.rationale, str) or not self.rationale.strip():
            raise EditPlanValidationError('A suggestion needs a rationale.')
        if start < 0 or end <= start:
            raise EditPlanValidationError('Suggestion timestamps must form a positive range.')

    @property
    def preset(self):
        return PRESET_CATALOG[self.preset_id] if self.preset_id is not None else None


@dataclass(frozen=True)
class EditPlan:
    source_asset_id: int
    source_name: str
    source_duration_seconds: Decimal
    target_duration_seconds: int
    transcript_segments: tuple[TranscriptSegment, ...]
    suggestions: tuple[EditSuggestion, ...]
    provider_name: str
    is_stub: bool = False
    render_proposal: Mapping[str, object] | None = None

    def __post_init__(self):
        duration = _decimal(self.source_duration_seconds, 'Source duration')
        object.__setattr__(self, 'source_duration_seconds', duration)
        if (
            isinstance(self.source_asset_id, bool)
            or not isinstance(self.source_asset_id, int)
            or self.source_asset_id < 1
            or duration <= 0
        ):
            raise EditPlanValidationError('The plan requires a valid source asset.')
        if (
            isinstance(self.target_duration_seconds, bool)
            or not isinstance(self.target_duration_seconds, int)
            or self.target_duration_seconds < 1
        ):
            raise EditPlanValidationError('The target duration must be positive.')
        if (
            not isinstance(self.source_name, str)
            or not self.source_name.strip()
            or not isinstance(self.provider_name, str)
            or not self.provider_name.strip()
        ):
            raise EditPlanValidationError('The plan requires a source name and provider name.')

        if (
            not isinstance(self.transcript_segments, Sequence)
            or isinstance(self.transcript_segments, (str, bytes))
            or not isinstance(self.suggestions, Sequence)
            or isinstance(self.suggestions, (str, bytes))
        ):
            raise EditPlanValidationError(
                'Plan transcripts and suggestions must be collections.'
            )
        try:
            transcript_segments = tuple(self.transcript_segments)
            suggestions = tuple(self.suggestions)
        except TypeError as exc:
            raise EditPlanValidationError(
                'Plan transcripts and suggestions must be collections.'
            ) from exc
        object.__setattr__(self, 'transcript_segments', transcript_segments)
        object.__setattr__(self, 'suggestions', suggestions)
        if self.render_proposal is not None:
            if not isinstance(self.render_proposal, Mapping):
                raise EditPlanValidationError('A render proposal must be a named object.')
            object.__setattr__(
                self, 'render_proposal', _freeze_plan_value(self.render_proposal),
            )
        if any(not isinstance(segment, TranscriptSegment) for segment in transcript_segments):
            raise EditPlanValidationError('Plan transcripts must be validated segments.')
        if any(not isinstance(item, EditSuggestion) for item in suggestions):
            raise EditPlanValidationError('Plan suggestions must be validated items.')

        for segment in transcript_segments:
            if segment.end_seconds > duration:
                raise EditPlanValidationError('A transcript segment exceeds the source duration.')

        suggestion_ids = set()
        for suggestion in self.suggestions:
            if suggestion.suggestion_id in suggestion_ids:
                raise EditPlanValidationError('Suggestion IDs must be unique within a plan.')
            suggestion_ids.add(suggestion.suggestion_id)
            if suggestion.source_asset_id != self.source_asset_id:
                raise EditPlanValidationError('A suggestion must belong to the plan source.')
            if suggestion.end_seconds > duration:
                raise EditPlanValidationError('A suggestion exceeds the source duration.')


class Transcriber(Protocol):
    def transcribe(self, source: MediaSource) -> tuple[TranscriptSegment, ...]:
        ...


class EditPlanner(Protocol):
    def propose(
        self,
        source: MediaSource,
        transcript_segments: Sequence[TranscriptSegment],
        target_duration_seconds: int,
    ) -> EditPlan:
        ...


class StubTranscriber:
    provider_name = 'Synthetic demo transcript'

    def transcribe(self, source: MediaSource) -> tuple[TranscriptSegment, ...]:
        duration = source.duration_seconds
        if duration < Decimal('2'):
            return ()

        fractions = (Decimal('0.20'), Decimal('0.72')) if duration >= 20 else (Decimal('0.45'),)
        segment_duration = min(Decimal('2.5'), duration / Decimal('8'))
        segments = []
        for index, fraction in enumerate(fractions, start=1):
            start = (duration * fraction).quantize(Decimal('0.001'))
            end = min(duration, start + segment_duration)
            if end > start:
                segments.append(TranscriptSegment(
                    start_seconds=start,
                    end_seconds=end,
                    text=f'Synthetic transcript segment {index}; not taken from the recording.',
                ))
        return tuple(segments)


class StubEditPlanner:
    provider_name = 'Deterministic demo planner'

    def propose(
        self,
        source: MediaSource,
        transcript_segments: Sequence[TranscriptSegment],
        target_duration_seconds: int,
    ) -> EditPlan:
        suggestions = []
        for index, segment in enumerate(transcript_segments, start=1):
            start = max(Decimal('0'), segment.start_seconds - Decimal('5'))
            end = min(source.duration_seconds, segment.end_seconds + Decimal('5'))
            if end <= start:
                continue
            suggestions.append(EditSuggestion(
                suggestion_id=f'demo-{index}',
                source_asset_id=source.asset_id,
                title=f'Demo highlight {index}',
                start_seconds=start,
                end_seconds=end,
                rationale='Synthetic suggestion to exercise the edit review flow.',
                preset_id='overlay.lower_third',
                preset_parameters={
                    'duration_seconds': Decimal('3.0'),
                    'placement': 'bottom-left',
                },
            ))
        return EditPlan(
            source_asset_id=source.asset_id,
            source_name=source.name,
            source_duration_seconds=source.duration_seconds,
            target_duration_seconds=target_duration_seconds,
            transcript_segments=tuple(transcript_segments),
            suggestions=tuple(suggestions),
            provider_name=self.provider_name,
            is_stub=True,
        )


def build_stub_edit_plan(asset, target_duration_seconds):
    if asset.duration_seconds is None:
        raise EditPlanValidationError('The selected recording has no known duration.')
    source = MediaSource(
        asset_id=asset.pk,
        name=asset.original_filename,
        duration_seconds=asset.duration_seconds,
    )
    transcriber = StubTranscriber()
    planner = StubEditPlanner()
    transcript_segments = transcriber.transcribe(source)
    if not transcript_segments:
        raise EditPlanValidationError(
            'The demo stub needs a recording of at least two seconds.'
        )
    return planner.propose(source, transcript_segments, target_duration_seconds)
