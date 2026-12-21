from django import forms
from django.core.exceptions import ValidationError

from .models import MediaAsset, VideoClip, VideoPairing, VideoProject
from .services.render_options import validate_graphics_options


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
