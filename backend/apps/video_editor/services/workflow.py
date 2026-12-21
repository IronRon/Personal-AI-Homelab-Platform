from django.db.models import F, Max

from apps.video_editor.models import VideoProject


def lock_project(project_id):
    """Acquire a write lock, including on SQLite where select_for_update is a no-op."""
    updated = VideoProject.objects.filter(pk=project_id).update(
        workflow_revision=F('workflow_revision') + 1,
    )
    if not updated:
        raise VideoProject.DoesNotExist


def next_clip_position(project):
    highest = project.clips.aggregate(value=Max('position'))['value']
    return 0 if highest is None else highest + 1
