from copy import copy
from uuid import UUID

from django.contrib import admin
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext as _

from .admin_forms import ManualAircheckConfigForm
from .manual.configuration import apply_admin_action
from .manual.protocol import actor_for
from .models import AircheckConfig, AircheckSession, ManualAircheckConfig, ManualRecordingLeg


class AircheckLabels(admin.ModelAdmin):
    def __init__(self, model, admin_site):
        super().__init__(model, admin_site)
        # Django uses these names for admin titles and breadcrumbs. Keep the
        # model's own options intact so this display change needs no migration.
        self.opts = copy(self.opts)
        self.opts.verbose_name, self.opts.verbose_name_plural = self.labels

    def get_changelist_instance(self, request):
        changelist = super().get_changelist_instance(request)
        changelist.opts = self.opts
        if changelist.is_popup:
            title = _("Select %s")
        elif self.has_change_permission(request):
            title = _("Select %s to change")
        else:
            title = _("Select %s to view")
        changelist.title = title % self.opts.verbose_name
        return changelist


@admin.register(AircheckConfig)
class AircheckConfigAdmin(AircheckLabels):
    labels = ("Legacy Aircheck configuration", "Legacy Aircheck configuration")
    fieldsets = [
        ("Format", {"fields": ["audio_format", "bitrate"]}),
        ("Storage", {"fields": ["output_directory", "filename_template"]}),
        ("Source", {
            "fields": ["effective_source"],
            "description": (
                "Legacy Aircheck records the same program feed used by the default "
                "Liquidsoap encoder group. There is no independent capture "
                "device selection."
            ),
        }),
    ]
    # AircheckConfig.source_device is a legacy column that nothing reads any
    # more. It is deliberately not an editable field: it is absent from the
    # fieldsets, so Django builds no form field for it and a forged POST value
    # cannot change the stored row.
    readonly_fields = ["effective_source"]

    @admin.display(description="Capture source")
    def effective_source(self, obj):
        # Lazy import: the canonical constant lives with the encoder-group
        # builder. aircheck.views already loads that module in every web
        # worker, so this adds no new dependency, and importing it here
        # opens no device and touches no encoder state.
        from encoders.services.encoder_manager import DEFAULT_INPUT_DEVICE

        return format_html(
            "<strong>{}</strong> \u2014 shared default encoder-group source",
            DEFAULT_INPUT_DEVICE,
        )

    def has_add_permission(self, request):
        return not AircheckConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = AircheckConfig.load()
        return HttpResponseRedirect(
            reverse("admin:aircheck_aircheckconfig_change", args=[obj.pk])
        )


@admin.register(AircheckSession)
class AircheckSessionAdmin(AircheckLabels):
    labels = ("Legacy Aircheck session", "Legacy Aircheck sessions")
    list_display = ["started_at", "ended_at", "audio_format", "bitrate",
                     "still_running", "size_bytes", "filename"]
    list_filter = ["audio_format", "still_running"]
    ordering = ["-started_at"]
    date_hierarchy = "started_at"
    readonly_fields = [
        "started_at", "ended_at", "filename", "audio_format", "bitrate",
        "source_device", "ffmpeg_pid", "still_running", "size_bytes", "exit_note",
    ]

    def has_add_permission(self, request):
        return False


@admin.register(ManualAircheckConfig)
class ManualAircheckConfigAdmin(AircheckLabels):
    labels = ("Aircheck configuration", "Aircheck configuration")
    form = ManualAircheckConfigForm
    fieldsets = [
        ("Enablement", {"fields": ("enabled",),
                        "description": "Disabling ends active or waiting intent and preserves its recorded source."}),
        ("Recording", {"fields": ("preset", "pre_roll", "post_roll"),
                       "description": "Preset and handles apply to the next recording. Continuations retain their accepted settings."}),
        ("Storage", {"fields": ("staging_directory", "staging_mount", "destination", "destination_mount"),
                     "description": "Path or mount changes require recorder service reconciliation. Storage reserve is enforced by the service."}),
        ("Library", {"fields": ("register_library", "library_category"),
                     "description": "Optional Library registration applies to the next recording. New Tracks require Ready-to-Air approval."}),
    ]

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not ManualAircheckConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.save(actor=actor_for(request.user))


@admin.register(ManualRecordingLeg)
class ManualRecordingLegAdmin(AircheckLabels):
    labels = ("Aircheck recording", "Aircheck recordings")
    list_display = ("recording", "ordinal", "started_at", "stop_time", "preset", "publication_file", "media_duration",
                    "disposition", "state", "library_state", "problem")
    list_filter = ("state", "recovered", "library_state")
    search_fields = ("recording__name", "publication__name")
    list_select_related = ("recording",)
    ordering = ("-started_at",)
    list_per_page = 50
    show_full_result_count = False
    actions = ("retry_finalization", "retry_library", "review_recovered")
    readonly_fields = tuple(field.name for field in ManualRecordingLeg._meta.fields) + (
        "stop_time", "preset", "publication_file", "media_duration", "disposition", "publication_directory")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_search_results(self, request, queryset, search_term):
        try:
            key = UUID(search_term)
        except ValueError:
            return super().get_search_results(request, queryset, search_term)
        return queryset.filter(Q(pk=key) | Q(recording_id=key)), False

    @admin.display(description="Stop")
    def stop_time(self, obj):
        from .manual.authority import instant

        cancelled = obj.recording.cancelled
        if cancelled.get("leg_id") != str(obj.pk):
            return None
        stamp = (cancelled.get("requested") or {}).get("utc_ns")
        return instant(stamp) if stamp else None

    @admin.display(description="Applied preset")
    def preset(self, obj):
        code = obj.manifest.get("configuration", {}).get("preset")
        return dict(ManualAircheckConfig.PRESETS).get(code, code)

    @admin.display(description="File")
    def publication_file(self, obj):
        return obj.publication.get("name") if obj.state == "published" else None

    @admin.display(description="Destination")
    def publication_directory(self, obj):
        return obj.recording.applied.get("destination", {}).get("path")

    @admin.display(description="Saved duration")
    def media_duration(self, obj):
        seconds = obj.publication.get("duration_seconds") if obj.state == "published" else None
        return f"{seconds:.2f} s" if seconds is not None else None

    @admin.display(description="Source disposition")
    def disposition(self, obj):
        if obj.recovered:
            return "Recovered / incomplete"
        return "Normal" if obj.state == "published" else "In progress"

    def queue_action(self, request, queryset, action):
        ids = list(queryset.order_by("pk").values_list("pk", flat=True)[:100])
        queued = apply_admin_action(ids, action)
        self.message_user(request, f"Queued {queued} eligible recording(s) for the Aircheck worker.")

    @admin.action(description="Retry finalization of failed or missing recordings", permissions=["change"])
    def retry_finalization(self, request, queryset):
        self.queue_action(request, queryset, "retry_finalization")

    @admin.action(description="Retry failed Library registration", permissions=["change"])
    def retry_library(self, request, queryset):
        self.queue_action(request, queryset, "retry_library")

    @admin.action(description="Approve reviewed recovered publications for Library registration", permissions=["change"])
    def review_recovered(self, request, queryset):
        self.queue_action(request, queryset, "review_recovered")
