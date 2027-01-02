from django.contrib import admin

from .models import MediaAsset, VideoClip, VideoCreatePreparation, VideoJob, VideoProject


class MediaAssetInline(admin.TabularInline):
    model = MediaAsset
    extra = 0
    readonly_fields = ('original_filename', 'relative_path', 'file_size_bytes', 'sha256', 'duration_seconds')


@admin.register(VideoProject)
class VideoProjectAdmin(admin.ModelAdmin):
    list_display = ('name', 'editing_style', 'target_duration_seconds', 'created_at')
    inlines = (MediaAssetInline,)


@admin.register(VideoClip)
class VideoClipAdmin(admin.ModelAdmin):
    list_display = ('project', 'title', 'start_seconds', 'end_seconds', 'included', 'position')
    list_filter = ('included',)


@admin.register(VideoJob)
class VideoJobAdmin(admin.ModelAdmin):
    list_display = ('id', 'project', 'job_type', 'status', 'progress', 'created_at')
    list_filter = ('status', 'job_type')


@admin.register(VideoCreatePreparation)
class VideoCreatePreparationAdmin(admin.ModelAdmin):
    list_display = ('id', 'project', 'status', 'run', 'created_at')
    list_filter = ('status',)
    fields = ('id', 'project', 'idempotency_key', 'status', 'run', 'created_at', 'lock_device', 'lock_inode')
    readonly_fields = fields

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False
