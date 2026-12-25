import re
import uuid

from django import forms

from .diagnostics import COMPONENTS, EVENT_TYPES, SEVERITIES


class DiagnosticIDField(forms.CharField):
    def __init__(self, **kwargs):
        super().__init__(required=False, max_length=36, **kwargs)

    def to_python(self, value):
        value = super().to_python(value)
        if not value:
            return None
        if re.fullmatch(r'[1-9][0-9]{0,18}', value):
            number = int(value)
            if number <= 9223372036854775807:
                return number
        try:
            parsed = uuid.UUID(value)
            if str(parsed) == value:
                return value
        except ValueError:
            pass
        raise forms.ValidationError('Enter a positive ID or canonical UUID.')


class OffsetForm(forms.Form):
    offset = forms.IntegerField(required=False, min_value=0, max_value=1000,
                                initial=0, widget=forms.HiddenInput)


class DiagnosticFilterForm(OffsetForm):
    event_type = forms.ChoiceField(required=False, choices=[('', 'All')] +
                                   [(x, x) for x in sorted(EVENT_TYPES)])
    component = forms.ChoiceField(required=False, choices=[('', 'All')] +
                                  [(x, x) for x in sorted(COMPONENTS)])
    severity = forms.ChoiceField(required=False, choices=[('', 'All')] +
                                 [(x, x) for x in sorted(SEVERITIES)])
    project_id = DiagnosticIDField(label='Project ID')
    run_id = DiagnosticIDField(label='Run ID')
    job_id = DiagnosticIDField(label='Job ID')
    phase_id = DiagnosticIDField(label='Phase ID')
    since = forms.DateTimeField(required=False, help_text='Inclusive date and time, with optional UTC offset.')
    until = forms.DateTimeField(required=False, help_text='Inclusive date and time, with optional UTC offset.')

    def clean(self):
        data = super().clean()
        if data.get('since') and data.get('until') and data['since'] > data['until']:
            raise forms.ValidationError('The start time must not be after the end time.')
        return data
