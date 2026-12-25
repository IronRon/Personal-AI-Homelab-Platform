from django import forms
from django.core.exceptions import ValidationError
from decimal import Decimal
from uuid import uuid4

from .models import MediaAsset, VideoClip, VideoPairing, VideoProject
from .services.render_options import validate_graphics_options


class GuidedCreateForm(forms.Form):
    recordings = forms.MultipleChoiceField(widget=forms.CheckboxSelectMultiple, label='Recordings')
    target_seconds = forms.IntegerField(
        min_value=1, max_value=14400, label='Target duration (seconds)',
        help_text='A flexible aim, not a guaranteed length.',
    )
    idempotency_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)

    def __init__(self, *args, available_files=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['recordings'].choices = [
            (item['name'], f"{item['name']} ({item['size_label']})") for item in available_files
        ]

    def clean_recordings(self):
        names = self.cleaned_data['recordings']
        if len(names) > 48 or len(set(names)) != len(names):
            raise ValidationError('Select between one and 48 different recordings.')
        return names


class GuidedDecisionForm(forms.Form):
    revision = forms.IntegerField(min_value=0, max_value=9223372036854775807, widget=forms.HiddenInput)

    def __init__(self, *args, details, **kwargs):
        super().__init__(*args, **kwargs)
        self.details = details
        self.fields['revision'].initial = details['revision']
        self.rows = []
        if details['kind'] == 'roles':
            for role in details['roles']:
                index = role['selection_index']
                if role['requires_confirmation']:
                    name = f'role_{index}'
                    self.fields[name] = forms.ChoiceField(
                        label=f"Role for {details['filenames'][index]}",
                        choices=[('', 'Choose a role')] + [(value, value.title()) for value in details['answer_options']['role_values']],
                    )
                    self.rows.append((role, name))
        elif details['kind'] == 'sources':
            sources = {item['asset_id']: item for item in details['sources']}
            cameras = [('', 'No camera')] + [
                (str(pk), sources[pk]['filename']) for pk in details['answer_options']['facecam_asset_ids']
            ]
            order = details['chronology']['proposed_order']
            for pair in details['pairs']:
                pk = pair['gameplay_asset_id']
                position, camera, offset = f'order_{pk}', f'camera_{pk}', f'offset_{pk}'
                self.fields[position] = forms.IntegerField(
                    label='Chronological position', min_value=1, max_value=len(order), initial=order.index(pk) + 1,
                )
                self.fields[camera] = forms.ChoiceField(
                    label='Camera', choices=cameras, required=False,
                    initial=str(pair['facecam_asset_id']) if pair['facecam_asset_id'] is not None else '',
                )
                self.fields[offset] = forms.IntegerField(
                    label='Camera offset (milliseconds)', min_value=details['answer_options']['offset_ms_min'],
                    max_value=details['answer_options']['offset_ms_max'], initial=pair['offset_ms'],
                    help_text='Positive means the camera starts later. Use zero with no camera.',
                )
                self.rows.append((sources[pk], pair, position, camera, offset))

    def clean(self):
        cleaned = super().clean()
        if self.details['kind'] == 'sources':
            positions = [cleaned.get(row[2]) for row in self.rows]
            if None not in positions and len(set(positions)) != len(positions):
                raise ValidationError('Give each gameplay recording a different chronological position.')
            for _, _, _, camera, offset in self.rows:
                if camera in cleaned and offset in cleaned and not cleaned[camera] and cleaned[offset] != 0:
                    self.add_error(offset, 'Use zero when no camera is selected.')
        return cleaned

    def answer(self):
        if self.details['kind'] == 'roles':
            return {
                self.details['filenames'][role['selection_index']]: (
                    self.cleaned_data[f"role_{role['selection_index']}"]
                    if role['requires_confirmation'] else role['proposed_role']
                ) for role in self.details['roles']
            }
        order = sorted(self.rows, key=lambda row: self.cleaned_data[row[2]])
        return {
            'order': [row[0]['asset_id'] for row in order],
            'pairs': [
                {'gameplay_asset_id': row[0]['asset_id'],
                 'facecam_asset_id': int(self.cleaned_data[row[3]]) if self.cleaned_data[row[3]] else None,
                 'offset_ms': self.cleaned_data[row[4]]}
                for row in self.rows
            ],
        }

    def display_rows(self):
        if self.details['kind'] == 'roles':
            return [
                {'filename': self.details['filenames'][role['selection_index']], 'reason': role['reason'],
                 'field': self[name]} for role, name in self.rows
            ]
        return [
            {'source': source, 'pair': pair, 'position': self[position], 'camera': self[camera],
             'offset': self[offset]}
            for source, pair, position, camera, offset in self.rows
        ]


class GuidedTrackForm(forms.Form):
    revision = forms.IntegerField(min_value=0, max_value=9223372036854775807, widget=forms.HiddenInput)
    idempotency_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    gameplay_gain = forms.DecimalField(
        min_value=0, max_value=4, max_digits=7, decimal_places=6, label='Gameplay audio gain',
        help_text='Linear amplitude, 0 to 4; 1 is unchanged. Not decibels.',
    )
    camera_gain = forms.DecimalField(
        min_value=0, max_value=4, max_digits=7, decimal_places=6, label='Camera audio gain',
        help_text='Linear amplitude, 0 to 4; 1 is unchanged. Not decibels.',
    )

    def __init__(self, *args, controls, **kwargs):
        super().__init__(*args, **kwargs)
        self.controls = controls
        self.fields['revision'].initial = controls['revision']
        self.fields['gameplay_gain'].initial = controls['audio_levels']['gameplay']
        self.fields['camera_gain'].initial = controls['audio_levels']['camera']
        for track in controls['tracks']:
            index = track['clip_index']
            self.fields[f'include_{index}'] = forms.BooleanField(
                label='Include this clip', required=False, initial=track['included'],
            )
            for key, label in (('start', 'Start'), ('end', 'End')):
                self.fields[f'{key}_{index}'] = forms.DecimalField(
                    label=f'{label} (source seconds)', min_value=Decimal(track['trim_min_seconds']),
                    max_value=Decimal(track['trim_max_seconds']), max_digits=12, decimal_places=3,
                    initial=track[f'{key}_seconds'],
                    widget=forms.NumberInput(attrs={'step': '0.001'}),
                )

    def clean(self):
        cleaned = super().clean()
        for track in self.controls['tracks']:
            index = track['clip_index']
            start, end = cleaned.get(f'start_{index}'), cleaned.get(f'end_{index}')
            if start is not None and end is not None and end <= start:
                self.add_error(f'end_{index}', 'End must be after start.')
        if not any(cleaned.get(f"include_{track['clip_index']}") for track in self.controls['tracks']):
            raise ValidationError('Include at least one clip.')
        return cleaned

    def adjustments(self):
        return [
            {'clip_index': track['clip_index'], 'included': self.cleaned_data[f"include_{track['clip_index']}"],
             'start_seconds': str(self.cleaned_data[f"start_{track['clip_index']}"]),
             'end_seconds': str(self.cleaned_data[f"end_{track['clip_index']}"])}
            for track in self.controls['tracks']
        ]

    def display_rows(self):
        return [
            {'track': track, 'included': self[f"include_{track['clip_index']}"],
             'start': self[f"start_{track['clip_index']}"], 'end': self[f"end_{track['clip_index']}"]}
            for track in self.controls['tracks']
        ]


class VideoProjectForm(forms.ModelForm):
    class Meta:
        model = VideoProject
        fields = ('name', 'description', 'target_duration_seconds', 'review_mode')
        widgets = {
            'description': forms.Textarea(attrs={'rows': 3}),
            'target_duration_seconds': forms.NumberInput(attrs={'min': 1, 'step': 1}),
        }


class ImportAssetForm(forms.Form):
    inbox_filename = forms.ChoiceField(label='Recording in inbox')
    role = forms.ChoiceField(choices=MediaAsset.ROLE_CHOICES, initial=MediaAsset.GAMEPLAY)

    def __init__(self, *args, available_files=None, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [(item['name'], f"{item['name']} ({item['size_label']})") for item in (available_files or [])]
        self.fields['inbox_filename'].choices = choices
        if not choices:
            self.fields['inbox_filename'].choices = [('', 'No supported recordings found')]
            self.fields['inbox_filename'].disabled = True


class BatchImportAssetForm(forms.Form):
    inbox_filenames = forms.MultipleChoiceField(
        label='Recordings',
        widget=forms.CheckboxSelectMultiple,
        required=True,
    )
    role = forms.ChoiceField(choices=MediaAsset.ROLE_CHOICES, initial=MediaAsset.GAMEPLAY)

    def __init__(self, *args, available_files=None, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [
            (item['name'], f"{item['name']} ({item['size_label']})")
            for item in (available_files or [])
        ]
        self.fields['inbox_filenames'].choices = choices
        if not choices:
            self.fields['inbox_filenames'].disabled = True

    def clean_inbox_filenames(self):
        filenames = self.cleaned_data['inbox_filenames']
        if len(filenames) > 50:
            raise ValidationError('Import at most 50 recordings in one batch.')
        return filenames


class SyncOffsetForm(forms.Form):
    facecam_sync_offset_ms = forms.IntegerField(
        min_value=-43_200_000,
        max_value=43_200_000,
        label='Facecam offset (milliseconds)',
        help_text='Positive = facecam starts later than gameplay. Negative = facecam starts earlier.',
        widget=forms.NumberInput(attrs={'step': 10}),
    )


class FrameExtractionForm(forms.Form):
    interval_seconds = forms.IntegerField(
        min_value=1,
        max_value=2147483647,
        initial=10,
        label='Interval (seconds)',
        widget=forms.NumberInput(attrs={'min': 1, 'max': 2147483647, 'step': 1}),
    )


class AudioAnalysisForm(forms.Form):
    loud_threshold_db = forms.DecimalField(
        min_value=-100, max_value=0, max_digits=4, decimal_places=1, initial=-12,
        label='Loud peak threshold (dBFS)',
        widget=forms.NumberInput(attrs={'min': -100, 'max': 0, 'step': '0.1'}),
    )
    quiet_threshold_db = forms.DecimalField(
        min_value=-100, max_value=0, max_digits=4, decimal_places=1, initial=-40,
        label='Quiet RMS threshold (dBFS)',
        widget=forms.NumberInput(attrs={'min': -100, 'max': 0, 'step': '0.1'}),
    )

    def clean(self):
        cleaned = super().clean()
        loud = cleaned.get('loud_threshold_db')
        quiet = cleaned.get('quiet_threshold_db')
        if loud is not None and quiet is not None and quiet >= loud:
            self.add_error('quiet_threshold_db', 'The quiet threshold must be lower than the loud threshold.')
        return cleaned


class RenderOptionsForm(forms.Form):
    intro = forms.ChoiceField(
        required=False, label='Intro',
        choices=(('none', 'None'), ('arcade', 'Arcade geometry')),
    )
    outro = forms.ChoiceField(
        required=False, label='Outro',
        choices=(('none', 'None'), ('arcade', 'Arcade geometry')),
    )
    bumper_seconds = forms.TypedChoiceField(
        required=False, label='Intro/outro duration',
        choices=(('1', '1 second'), ('2', '2 seconds'), ('3', '3 seconds')),
        coerce=int, initial=2,
    )
    transition = forms.ChoiceField(
        required=False, label='Clip transition',
        choices=(
            ('none', 'None'),
            ('fade_black', 'Dip to black at clip boundaries'),
            ('crossfade', 'Crossfade adjacent clips (video and audio)'),
        ),
    )
    effect = forms.ChoiceField(
        required=False, label='Visual effect',
        choices=(('none', 'None'), ('vivid', 'Vivid color')),
    )
    intro_graphic = forms.ChoiceField(
        required=False, label='Renderer intro graphic',
        choices=(('none', 'None'), ('remotion.pulse', 'Remotion pulse')),
    )
    intro_graphic_seconds = forms.TypedChoiceField(
        required=False, label='Renderer intro duration',
        choices=(('1', '1 second'), ('2', '2 seconds'), ('3', '3 seconds')),
        coerce=int, initial=2,
    )
    outro_graphic = forms.ChoiceField(
        required=False, label='Renderer outro graphic',
        choices=(('none', 'None'), ('hyperframes.arcade', 'HyperFrames arcade')),
    )
    outro_graphic_seconds = forms.TypedChoiceField(
        required=False, label='Renderer outro duration',
        choices=(('1', '1 second'), ('2', '2 seconds'), ('3', '3 seconds')),
        coerce=int, initial=2,
    )

    def render_options(self):
        return {
            'intro': self.cleaned_data['intro'] or 'none',
            'outro': self.cleaned_data['outro'] or 'none',
            'bumper_seconds': self.cleaned_data['bumper_seconds'] or 2,
            'transition': self.cleaned_data['transition'] or 'none',
            'effect': self.cleaned_data['effect'] or 'none',
        }

    def clean(self):
        cleaned = super().clean()
        if (
            cleaned.get('intro', 'none') != 'none'
            and cleaned.get('intro_graphic', 'none') not in ('', 'none')
        ):
            self.add_error('intro_graphic', 'Choose either the FFmpeg intro card or renderer intro graphic.')
        if (
            cleaned.get('outro', 'none') != 'none'
            and cleaned.get('outro_graphic', 'none') not in ('', 'none')
        ):
            self.add_error('outro_graphic', 'Choose either the FFmpeg outro card or renderer outro graphic.')
        return cleaned

    def graphics_options(self):
        return validate_graphics_options({
            'intro': {
                'preset_id': self.cleaned_data.get('intro_graphic') or 'none',
                'duration_seconds': self.cleaned_data.get('intro_graphic_seconds') or 2,
            },
            'outro': {
                'preset_id': self.cleaned_data.get('outro_graphic') or 'none',
                'duration_seconds': self.cleaned_data.get('outro_graphic_seconds') or 2,
            },
        })


class DraftRequestForm(RenderOptionsForm):
    gameplay_asset = forms.ModelChoiceField(
        queryset=MediaAsset.objects.none(), label='Gameplay recording',
        widget=forms.Select(attrs={'id': 'id_ollama_draft_gameplay_asset'}),
    )
    include_vision = forms.BooleanField(
        required=False,
        label='Include extracted source frames (requires a vision-capable model)',
    )
    include_graphics = forms.BooleanField(
        required=False,
        label='Ask Ollama to propose bounded effects, transitions and optional intro/outro graphics',
        help_text='Unchecked by default. Graphics use fixed local templates; the model cannot provide code, commands or paths.',
    )
    auto_approve = forms.BooleanField(
        required=False,
        label='Explicitly approve all valid clips and the complete proposed render style, then queue a render',
        help_text='Unchecked by default. This one-request consent applies every valid clip and any bounded effect, transition or graphics proposal, then queues a render. It does not publish or upload. Project review mode alone never grants auto-approval.',
    )

    def __init__(self, *args, project=None, **kwargs):
        super().__init__(*args, **kwargs)
        if project is not None:
            self.fields['gameplay_asset'].queryset = project.assets.filter(role=MediaAsset.GAMEPLAY)


class VideoPairingForm(forms.ModelForm):
    sync_offset_ms = forms.IntegerField(
        min_value=-43_200_000,
        max_value=43_200_000,
        label='Facecam offset (milliseconds)',
        widget=forms.NumberInput(attrs={'step': 10}),
    )

    class Meta:
        model = VideoPairing
        fields = ('facecam_asset', 'sync_offset_ms')

    def __init__(self, *args, gameplay_asset=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.gameplay_asset = gameplay_asset
        project = gameplay_asset.project if gameplay_asset else None
        self.fields['facecam_asset'].queryset = (
            project.assets.filter(role=MediaAsset.FACECAM) if project
            else MediaAsset.objects.none()
        )
        self.fields['facecam_asset'].required = False

    def clean(self):
        cleaned = super().clean()
        camera = cleaned.get('facecam_asset')
        if camera and self.gameplay_asset and camera.project_id != self.gameplay_asset.project_id:
            self.add_error('facecam_asset', 'Choose a facecam from this project.')
        return cleaned


class VideoClipForm(forms.ModelForm):
    class Meta:
        model = VideoClip
        fields = ('gameplay_asset', 'title', 'start_seconds', 'end_seconds')
        widgets = {
            'start_seconds': forms.NumberInput(attrs={'min': 0, 'step': '0.001', 'placeholder': 'e.g. 125.5'}),
            'end_seconds': forms.NumberInput(attrs={'min': 0, 'step': '0.001', 'placeholder': 'e.g. 148.0'}),
        }

    def __init__(self, *args, project=None, hide_gameplay_asset=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project
        self.fields['gameplay_asset'].queryset = (
            MediaAsset.objects.filter(project=project, role=MediaAsset.GAMEPLAY) if project else MediaAsset.objects.none()
        )
        if hide_gameplay_asset:
            self.fields['gameplay_asset'].widget = forms.HiddenInput()

    def clean(self):
        cleaned = super().clean()
        start = cleaned.get('start_seconds')
        end = cleaned.get('end_seconds')
        asset = cleaned.get('gameplay_asset')
        if start is not None and end is not None and end <= start:
            self.add_error('end_seconds', 'End time must be later than start time.')
        if asset and end is not None and asset.duration_seconds is not None and end > asset.duration_seconds:
            self.add_error('end_seconds', 'End time exceeds the recording duration.')
        if asset and self.project and asset.project_id != self.project.pk:
            self.add_error('gameplay_asset', 'Select a gameplay recording from this project.')
        return cleaned
