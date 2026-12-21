import uuid
from decimal import Decimal
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone


class VideoProject(models.Model):
    HIGHLIGHTS = 'highlights'
    REVIEW_BOTH = 'both'
    REVIEW_MANUAL = 'manual'
    REVIEW_AUTOMATIC = 'automatic'
    REVIEW_CHOICES = (
        (REVIEW_BOTH, 'Manual approval and automatic selection'),
        (REVIEW_MANUAL, 'Manual approval'),
        (REVIEW_AUTOMATIC, 'Automatic selection'),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    editing_style = models.CharField(max_length=30, default=HIGHLIGHTS)
    review_mode = models.CharField(max_length=20, choices=REVIEW_CHOICES, default=REVIEW_BOTH)
    target_duration_seconds = models.PositiveIntegerField(default=1800)
    facecam_sync_offset_ms = models.IntegerField(default=0)
    workflow_revision = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-updated_at', '-created_at')

    def __str__(self):
        return self.name


class MediaAsset(models.Model):
    GAMEPLAY = 'gameplay'
    FACECAM = 'facecam'
    OTHER = 'other'
    ROLE_CHOICES = (
        (GAMEPLAY, 'Gameplay'),
        (FACECAM, 'Facecam'),
        (OTHER, 'Other'),
    )

    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, related_name='assets')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=GAMEPLAY)
    original_filename = models.CharField(max_length=255)
    relative_path = models.CharField(max_length=500, unique=True)
    file_size_bytes = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64)
    duration_seconds = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    frame_rate = models.CharField(max_length=30, blank=True)
    video_codec = models.CharField(max_length=80, blank=True)
    audio_codec = models.CharField(max_length=80, blank=True)
    recording_created_at = models.DateTimeField(null=True, blank=True)
    imported_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ('role', 'original_filename')

    @property
    def filename(self):
        return Path(self.original_filename).name

    def __str__(self):
        return f'{self.get_role_display()}: {self.original_filename}'


class VideoPairing(models.Model):
    """A user-confirmed gameplay/facecam relationship.

    Suggestions are not used to change legacy rendering behavior until confirmed.
    """

    LOW = 'low'
    MEDIUM = 'medium'
    HIGH = 'high'
    CONFIDENCE_CHOICES = (
        (LOW, 'Low'),
        (MEDIUM, 'Medium'),
        (HIGH, 'High'),
    )

    gameplay_asset = models.OneToOneField(
        MediaAsset, on_delete=models.CASCADE, related_name='facecam_pairing',
        limit_choices_to={'role': MediaAsset.GAMEPLAY},
    )
    facecam_asset = models.ForeignKey(
        MediaAsset, on_delete=models.CASCADE, null=True, blank=True,
        related_name='paired_gameplay_assets', limit_choices_to={'role': MediaAsset.FACECAM},
    )
    sync_offset_ms = models.IntegerField(
        default=0,
        validators=[MinValueValidator(-43_200_000), MaxValueValidator(43_200_000)],
    )
    confidence = models.CharField(max_length=10, choices=CONFIDENCE_CHOICES, default=LOW)
    rationale = models.CharField(max_length=255, blank=True)
    confirmed = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        errors = {}
        if self.gameplay_asset_id:
            gameplay = self.gameplay_asset
            if gameplay.role != MediaAsset.GAMEPLAY:
                errors['gameplay_asset'] = 'Pairing source must be a gameplay recording.'
            if self.facecam_asset_id and gameplay.project_id != self.facecam_asset.project_id:
                errors['facecam_asset'] = 'Pair recordings must belong to the same project.'
        if self.facecam_asset_id and self.facecam_asset.role != MediaAsset.FACECAM:
            errors['facecam_asset'] = 'Pair destination must be a facecam recording.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        if self.facecam_asset_id:
            return f'{self.gameplay_asset} ↔ {self.facecam_asset}'
        return f'{self.gameplay_asset} (no facecam)'


class VideoClip(models.Model):
    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, related_name='clips')
    gameplay_asset = models.ForeignKey(
        MediaAsset,
        on_delete=models.PROTECT,
        related_name='clips',
        limit_choices_to={'role': MediaAsset.GAMEPLAY},
    )
    title = models.CharField(max_length=160, blank=True)
    start_seconds = models.DecimalField(max_digits=12, decimal_places=3, validators=[MinValueValidator(0)])
    end_seconds = models.DecimalField(max_digits=12, decimal_places=3, validators=[MinValueValidator(0)])
    position = models.PositiveIntegerField(default=0)
    included = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ('position', 'id')

    @property
    def duration_seconds(self):
        return self.end_seconds - self.start_seconds

    def clean(self):
        errors = {}
        if self.start_seconds is not None and self.end_seconds is not None:
            if self.end_seconds <= self.start_seconds:
                errors['end_seconds'] = 'End time must be later than start time.'
            if self.gameplay_asset_id and self.gameplay_asset.duration_seconds is not None:
                if self.end_seconds > self.gameplay_asset.duration_seconds:
                    errors['end_seconds'] = 'End time exceeds the gameplay recording duration.'
        if self.gameplay_asset_id and self.gameplay_asset.role != MediaAsset.GAMEPLAY:
            errors['gameplay_asset'] = 'Selected media asset must be a gameplay recording.'
        if self.gameplay_asset_id and self.project_id and self.gameplay_asset.project_id != self.project_id:
            errors['gameplay_asset'] = 'Select a gameplay recording belonging to this project.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.title or f'Clip {self.position + 1}'


class VideoJob(models.Model):
    RENDER = 'render'
    TRANSCRIBE = 'transcribe'
    EXTRACT_FRAMES = 'extract_frames'
    ANALYZE_AUDIO = 'analyze_audio'
    DRAFT = 'draft'
    JOB_TYPES = (
        (RENDER, 'Render highlight video'),
        (TRANSCRIBE, 'Transcribe recording'),
        (EXTRACT_FRAMES, 'Extract frames'),
        (ANALYZE_AUDIO, 'Analyze audio'),
        (DRAFT, 'Draft with Ollama'),
    )
    QUEUED = 'queued'
    RUNNING = 'running'
    COMPLETED = 'completed'
    FAILED = 'failed'
    STATUS_CHOICES = (
        (QUEUED, 'Queued'),
        (RUNNING, 'Running'),
        (COMPLETED, 'Completed'),
        (FAILED, 'Failed'),
    )

    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, related_name='jobs')
    asset = models.ForeignKey(
        MediaAsset, on_delete=models.CASCADE, related_name='jobs', null=True, blank=True,
    )
    job_type = models.CharField(max_length=30, choices=JOB_TYPES, default=RENDER)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=QUEUED)
    progress = models.PositiveSmallIntegerField(default=0)
    message = models.CharField(max_length=500, blank=True)
    output_relative_path = models.CharField(max_length=500, blank=True)
    frame_interval_seconds = models.PositiveIntegerField(null=True, blank=True)
    audio_loud_threshold_db = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    audio_quiet_threshold_db = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    include_vision = models.BooleanField(default=False)
    include_graphics = models.BooleanField(default=False)
    auto_approve = models.BooleanField(default=False)
    draft_render_options = models.JSONField(default=dict, blank=True)
    draft_graphics_options = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True)
    render_snapshot = models.JSONField(null=True, blank=True)
    render_snapshot_hash = models.CharField(max_length=64, blank=True)
    render_snapshot_legacy = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-created_at',)
        constraints = [
            # Partial unique indexes are supported by the project's SQLite and PostgreSQL backends.
            models.UniqueConstraint(
                fields=('project',),
                condition=Q(job_type='render', status__in=('queued', 'running')),
                name='video_one_active_render_per_project',
            ),
            models.UniqueConstraint(
                fields=('project',),
                condition=Q(job_type='draft', status__in=('queued', 'running')),
                name='video_one_active_draft_per_project',
            ),
        ]

    def __str__(self):
        return f'{self.get_job_type_display()} - {self.get_status_display()}'

    def save(self, *args, **kwargs):
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).values(
                'render_snapshot', 'render_snapshot_hash', 'render_snapshot_legacy',
                'draft_render_options', 'draft_graphics_options', 'include_graphics',
            ).first()
            if previous and (
                self.draft_render_options != previous['draft_render_options']
                or self.draft_graphics_options != previous['draft_graphics_options']
            ):
                raise ValidationError('Draft render options are immutable once queued.')
            if previous and self.include_graphics != previous['include_graphics']:
                raise ValidationError('Draft graphics settings are immutable once queued.')
            if previous and previous['render_snapshot'] is not None:
                if (
                    self.render_snapshot != previous['render_snapshot']
                    or self.render_snapshot_hash != previous['render_snapshot_hash']
                    or self.render_snapshot_legacy != previous['render_snapshot_legacy']
                ):
                    raise ValidationError('A queued render snapshot is immutable once captured.')
        super().save(*args, **kwargs)


class Transcript(models.Model):
    asset = models.OneToOneField(MediaAsset, on_delete=models.CASCADE, related_name='transcript')
    language = models.CharField(max_length=30, blank=True)
    model_name = models.CharField(max_length=255)
    created_at = models.DateTimeField(default=timezone.now)


class TranscriptSegment(models.Model):
    transcript = models.ForeignKey(Transcript, on_delete=models.CASCADE, related_name='segments')
    start_seconds = models.DecimalField(max_digits=12, decimal_places=3)
    end_seconds = models.DecimalField(max_digits=12, decimal_places=3)
    text = models.TextField()

    class Meta:
        ordering = ('start_seconds', 'id')


class VideoFrame(models.Model):
    asset = models.ForeignKey(MediaAsset, on_delete=models.CASCADE, related_name='frames')
    job = models.ForeignKey(VideoJob, on_delete=models.CASCADE, related_name='frames')
    timestamp_seconds = models.DecimalField(max_digits=12, decimal_places=3)
    relative_path = models.CharField(max_length=500, unique=True)

    class Meta:
        ordering = ('timestamp_seconds', 'id')


class AudioAnalysis(models.Model):
    asset = models.OneToOneField(MediaAsset, on_delete=models.CASCADE, related_name='audio_analysis')
    loud_threshold_db = models.DecimalField(max_digits=4, decimal_places=1)
    quiet_threshold_db = models.DecimalField(max_digits=4, decimal_places=1)
    duration_seconds = models.DecimalField(max_digits=12, decimal_places=3)
    created_at = models.DateTimeField(default=timezone.now)


class AudioCue(models.Model):
    LOUD = 'loud'
    QUIET = 'quiet'
    KINDS = ((LOUD, 'Loud peak'), (QUIET, 'Quiet section'))
    analysis = models.ForeignKey(AudioAnalysis, on_delete=models.CASCADE, related_name='cues')
    kind = models.CharField(max_length=10, choices=KINDS)
    start_seconds = models.DecimalField(max_digits=12, decimal_places=3)
    end_seconds = models.DecimalField(max_digits=12, decimal_places=3)

    class Meta:
        ordering = ('start_seconds', 'kind', 'id')


class VideoDraft(models.Model):
    job = models.OneToOneField(VideoJob, on_delete=models.CASCADE, related_name='draft')
    model_name = models.CharField(max_length=255)
    target_duration_seconds = models.PositiveIntegerField()
    facecam_asset = models.ForeignKey(
        MediaAsset, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='video_drafts',
    )
    facecam_sync_offset_ms = models.IntegerField()
    warnings = models.JSONField(default=list)
    render_proposal = models.JSONField(null=True, blank=True)
    render_proposal_approved = models.BooleanField(default=False)
    render_proposal_blocked_reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    @property
    def suggested_duration_seconds(self):
        return sum(
            (item.end_seconds - item.start_seconds for item in self.suggestions.all()),
            Decimal('0'),
        )


class DraftSuggestion(models.Model):
    draft = models.ForeignKey(VideoDraft, on_delete=models.CASCADE, related_name='suggestions')
    position = models.PositiveIntegerField()
    title = models.CharField(max_length=160)
    rationale = models.CharField(max_length=500)
    start_seconds = models.DecimalField(max_digits=12, decimal_places=3)
    end_seconds = models.DecimalField(max_digits=12, decimal_places=3)
    applied_clip = models.OneToOneField(
        VideoClip, on_delete=models.SET_NULL, null=True, blank=True, related_name='draft_suggestion',
    )

    class Meta:
        ordering = ('position', 'id')
