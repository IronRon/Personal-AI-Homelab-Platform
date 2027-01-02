import uuid
from decimal import Decimal
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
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
    AUTO_RUN = 'auto_run'
    RENDER = 'render'
    TRANSCRIBE = 'transcribe'
    EXTRACT_FRAMES = 'extract_frames'
    ANALYZE_AUDIO = 'analyze_audio'
    DRAFT = 'draft'
    JOB_TYPES = (
        (AUTO_RUN, 'Automated video run phase'),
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
    CANCELLED = 'cancelled'
    STATUS_CHOICES = (
        (QUEUED, 'Queued'),
        (RUNNING, 'Running'),
        (COMPLETED, 'Completed'),
        (FAILED, 'Failed'),
        (CANCELLED, 'Cancelled'),
    )

    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, related_name='jobs')
    phase = models.ForeignKey(
        'VideoRunPhase', on_delete=models.SET_NULL, related_name='jobs', null=True, blank=True,
    )
    asset = models.ForeignKey(
        MediaAsset, on_delete=models.CASCADE, related_name='jobs', null=True, blank=True,
    )
    job_type = models.CharField(max_length=30, choices=JOB_TYPES, default=RENDER)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=QUEUED)
    progress = models.PositiveSmallIntegerField(default=0, null=True, blank=True)
    message = models.CharField(max_length=500, blank=True)
    output_relative_path = models.CharField(max_length=500, blank=True)
    output_sha256 = models.CharField(max_length=64, null=True, blank=True)
    frame_interval_seconds = models.PositiveIntegerField(null=True, blank=True)
    audio_loud_threshold_db = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    audio_quiet_threshold_db = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    include_vision = models.BooleanField(default=False)
    include_graphics = models.BooleanField(default=False)
    auto_approve = models.BooleanField(default=False)
    draft_render_options = models.JSONField(default=dict, blank=True)
    draft_graphics_options = models.JSONField(default=dict, blank=True)
    consent_manifest = models.JSONField(null=True, blank=True)
    error_message = models.TextField(blank=True)
    render_snapshot = models.JSONField(null=True, blank=True)
    render_snapshot_hash = models.CharField(max_length=64, blank=True)
    render_snapshot_legacy = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    cancel_requested_at = models.DateTimeField(null=True, blank=True)
    worker_token = models.CharField(max_length=32, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    requires_retry_validation = models.BooleanField(default=False)

    class Meta:
        ordering = ('-created_at',)
        constraints = [
            models.UniqueConstraint(
                fields=('phase',),
                condition=Q(phase__isnull=False, status__in=('queued', 'running')),
                name='video_one_active_job_per_phase',
            ),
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
        if self.asset_id and not MediaAsset.objects.filter(
            pk=self.asset_id, project_id=self.project_id,
        ).exists():
            raise ValidationError('The job asset must belong to the same project.')
        if self.phase_id and not VideoRunPhase.objects.filter(
            pk=self.phase_id, run__project_id=self.project_id,
        ).exists():
            raise ValidationError('The job phase must belong to the same project.')
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).values(
                'render_snapshot', 'render_snapshot_hash', 'render_snapshot_legacy',
                'draft_render_options', 'draft_graphics_options', 'include_graphics',
                'consent_manifest',
                'status', 'cancel_requested_at',
                'worker_token', 'heartbeat_at', 'lease_expires_at',
            ).first()
            if previous and (
                self.draft_render_options != previous['draft_render_options']
                or self.draft_graphics_options != previous['draft_graphics_options']
            ):
                raise ValidationError('Draft render options are immutable once queued.')
            if previous and self.include_graphics != previous['include_graphics']:
                raise ValidationError('Draft graphics settings are immutable once queued.')
            if previous and self.consent_manifest != previous['consent_manifest']:
                raise ValidationError('A queued consent manifest is immutable.')
            if previous and previous['render_snapshot'] is not None:
                if (
                    self.render_snapshot != previous['render_snapshot']
                    or self.render_snapshot_hash != previous['render_snapshot_hash']
                    or self.render_snapshot_legacy != previous['render_snapshot_legacy']
                ):
                    raise ValidationError('A queued render snapshot is immutable once captured.')
            # Legacy handlers save their own terminal state. Make that write a CAS:
            # a cancellation accepted first must not be erased by a stale instance.
            fields = kwargs.get('update_fields')
            lease_fields = {'worker_token', 'heartbeat_at', 'lease_expires_at'}
            if previous and self.worker_token and self.worker_token != previous['worker_token']:
                raise JobTerminalStateConflict('This worker attempt no longer owns the job.')
            if fields is not None and set(fields) & lease_fields:
                raise JobTerminalStateConflict('Use worker lease services to change ownership or heartbeat.')
            if previous and fields is None:
                if self.worker_token != previous['worker_token']:
                    raise JobTerminalStateConflict('Worker ownership changed; refresh the job.')
                if self.cancel_requested_at != previous['cancel_requested_at']:
                    raise JobTerminalStateConflict('Use the cancellation service to change cancellation state.')
                # Full legacy saves must not roll back an independently renewed
                # heartbeat, including when native work retained an old instance.
                fields = [
                    field.name for field in self._meta.concrete_fields
                    if not field.primary_key and field.name not in lease_fields | {'cancel_requested_at'}
                ]
                kwargs['update_fields'] = fields
            if fields is not None and 'cancel_requested_at' in fields:
                raise JobTerminalStateConflict('Use the cancellation service to request cancellation.')
            writes_status = fields is None or 'status' in fields
            if (
                previous and previous['status'] != self.CANCELLED
                and self.status == self.CANCELLED and writes_status
            ):
                raise JobTerminalStateConflict('Cancellation must be acknowledged by the worker.')
            if (
                previous and (
                    previous['status'] == self.CANCELLED
                    or previous['cancel_requested_at'] is not None
                )
                and self.status != self.CANCELLED and writes_status
            ):
                raise JobTerminalStateConflict('A cancellation cannot be overwritten.')
            if (
                previous and previous['status'] in (self.QUEUED, self.RUNNING)
                and self.status in (self.QUEUED, self.RUNNING, self.COMPLETED, self.FAILED)
                and writes_status
            ):
                if self.cancel_requested_at is not None:
                    raise JobTerminalStateConflict('Use the cancellation service to request cancellation.')
                if fields is None:
                    fields = [field.name for field in self._meta.concrete_fields if not field.primary_key]
                values = {
                    self._meta.get_field(name).attname: getattr(self, self._meta.get_field(name).attname)
                    for name in fields
                }
                changed = type(self).objects.using(kwargs.get('using') or self._state.db).filter(
                    pk=self.pk, status=previous['status'], cancel_requested_at__isnull=True,
                ).update(**values)
                if not changed:
                    raise JobTerminalStateConflict('Job terminal state changed or cancellation was requested.')
                return
        super().save(*args, **kwargs)


class JobTerminalStateConflict(Exception):
    """A stale handler cannot publish a terminal state."""


class WorkflowStateConflict(Exception):
    """A workflow write was stale or bypassed a lifecycle transition."""


class GuardedWorkflowRecord(models.Model):
    """CAS metadata writes; lifecycle fields change only through services."""

    revision = models.PositiveBigIntegerField(default=0)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self._state.adding:
            if self.status != self.INITIAL_STATUS or self.revision != 0:
                raise WorkflowStateConflict('Create workflow records in their initial state.')
            if args or kwargs.get('force_update'):
                raise WorkflowStateConflict('New workflow records must be inserted.')
            # A fresh instance with an existing primary key must not UPDATE it.
            kwargs['force_insert'] = True
            return super().save(*args, **kwargs)
        if args or kwargs.get('force_insert') or kwargs.get('force_update'):
            raise WorkflowStateConflict('Use a guarded workflow write.')
        fields = kwargs.get('update_fields')
        if fields is not None and not fields:
            return
        using = kwargs.get('using') or self._state.db
        previous = type(self).objects.using(using).filter(pk=self.pk).values(
            'status', 'revision', *self.PROTECTED_FIELDS,
        ).first()
        if (
            previous is None or previous['revision'] != self.revision
            or previous['status'] in self.TERMINAL_STATUSES
            or previous['status'] != self.status
        ):
            raise WorkflowStateConflict('Workflow state changed or is terminal.')
        if fields is None:
            fields = [
                field.name for field in self._meta.concrete_fields
                if not field.primary_key and field.name not in self.PROTECTED_FIELDS
                and field.name not in ('status', 'revision')
            ]
            if any(
                getattr(self, self._meta.get_field(name).attname) != previous[name]
                for name in self.PROTECTED_FIELDS
            ):
                raise WorkflowStateConflict('Use lifecycle services for protected fields.')
        elif {self._meta.get_field(name).name for name in fields} & (
            set(self.PROTECTED_FIELDS) | {'status', 'revision'}
        ):
            raise WorkflowStateConflict('Use lifecycle services for protected fields.')
        values = {
            self._meta.get_field(name).attname: getattr(self, self._meta.get_field(name).attname)
            for name in fields
        }
        changed = type(self).objects.using(using).filter(
            pk=self.pk, status=previous['status'], revision=self.revision,
        ).update(**values, revision=F('revision') + 1)
        if not changed:
            raise WorkflowStateConflict('Workflow state changed during the write.')
        self.revision += 1


class VideoRun(GuardedWorkflowRecord):
    """Durable workflow envelope; snapshot contents require service validation."""

    QUEUED = 'queued'
    RUNNING = 'running'
    COMPLETED = 'completed'
    FAILED = 'failed'
    CANCELLED = 'cancelled'
    AWAITING_DECISION = 'awaiting_decision'
    STATUS_CHOICES = (
        (QUEUED, 'Queued'), (RUNNING, 'Running'), (COMPLETED, 'Completed'),
        (FAILED, 'Failed'), (CANCELLED, 'Cancelled'),
        (AWAITING_DECISION, 'Awaiting your decision'),
    )
    INITIAL_STATUS = QUEUED
    TERMINAL_STATUSES = (COMPLETED, FAILED, CANCELLED)
    PROTECTED_FIELDS = (
        'project', 'idempotency_key', 'started_at', 'completed_at', 'request', 'auto_authorized',
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, related_name='runs')
    idempotency_key = models.CharField(max_length=128)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=QUEUED)
    progress = models.PositiveSmallIntegerField(null=True, blank=True)
    input_snapshot = models.JSONField(default=list)
    request = models.JSONField(default=dict)
    decision = models.JSONField(default=dict)
    auto_authorized = models.BooleanField(default=False)
    pairing_snapshot = models.JSONField(default=list)
    clip_snapshot = models.JSONField(default=list)
    audio_levels = models.JSONField(default=dict)
    warnings = models.JSONField(default=list)
    safe_error = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('project', 'idempotency_key'), name='video_run_project_idempotency'),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            previous = type(self).objects.filter(pk=self.pk).values('auto_authorized', 'audio_levels').first()
            fields = kwargs.get('update_fields')
            if (previous and previous['auto_authorized'] and self.audio_levels != previous['audio_levels']
                    and (fields is None or 'audio_levels' in fields)):
                raise WorkflowStateConflict('Create an explicit track revision to change automatic-run audio levels.')
        return super().save(*args, **kwargs)


class VideoCreatePreparation(models.Model):
    """Durable one-attempt claim; uncertain attempts require operator handling."""

    PREPARING = 'preparing'
    COMMITTED = 'committed'
    FAILED = 'failed'
    NEEDS_ATTENTION = 'needs_attention'
    STATUS_CHOICES = (
        (PREPARING, 'Preparing'),
        (COMMITTED, 'Committed'),
        (FAILED, 'Failed before enqueue'),
        (NEEDS_ATTENTION, 'Needs operator attention'),
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, related_name='create_preparations')
    idempotency_key = models.CharField(max_length=128)
    caller_inputs = models.JSONField()
    request = models.JSONField()
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=PREPARING)
    lock_device = models.CharField(max_length=32)
    lock_inode = models.CharField(max_length=32)
    baseline_sha256 = models.CharField(max_length=64)
    manifest = models.JSONField(null=True, blank=True)
    imported_asset_ids = models.JSONField(default=list)
    imported_asset_hashes = models.JSONField(default=dict)
    run = models.OneToOneField(
        VideoRun, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='create_preparation',
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('project', 'idempotency_key'),
                                    name='video_create_preparation_key'),
        ]


class VideoRunPhase(GuardedWorkflowRecord):
    PENDING = 'pending'
    RUNNING = 'running'
    COMPLETED = 'completed'
    FAILED = 'failed'
    CANCELLED = 'cancelled'
    AWAITING_DECISION = 'awaiting_decision'
    STATUS_CHOICES = (
        (PENDING, 'Pending'), (RUNNING, 'Running'), (COMPLETED, 'Completed'),
        (FAILED, 'Failed'), (CANCELLED, 'Cancelled'),
        (AWAITING_DECISION, 'Awaiting your decision'),
    )
    INITIAL_STATUS = PENDING
    TERMINAL_STATUSES = (COMPLETED, FAILED, CANCELLED)
    PROTECTED_FIELDS = (
        'run', 'name', 'position', 'started_at', 'completed_at',
        'checkpoint', 'checkpoint_validated_at',
    )
    run = models.ForeignKey(VideoRun, on_delete=models.CASCADE, related_name='phases')
    name = models.CharField(max_length=80)
    position = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING)
    progress = models.PositiveSmallIntegerField(null=True, blank=True)
    checkpoint = models.JSONField(null=True, blank=True)
    checkpoint_validated_at = models.DateTimeField(null=True, blank=True)
    warnings = models.JSONField(default=list)
    safe_error = models.CharField(max_length=500, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('position', 'id')
        constraints = [
            models.UniqueConstraint(fields=('run', 'name'), name='video_phase_run_name'),
            models.UniqueConstraint(fields=('run', 'position'), name='video_phase_run_position'),
        ]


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
