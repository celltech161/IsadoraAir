from copy import copy
from uuid import UUID

from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext as _

from .admin_forms import ManualAircheckConfigForm
from .manual.configuration import apply_admin_action
from .manual.protocol import actor_for
from .manual.protocol import request as request_recorder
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


class _RetiredReadOnlyAdmin(AircheckLabels):
    """2.1-A: Legacy Aircheck is retired.  Its configuration and session rows are
    kept only as provenance, so the admin offers no add, change or delete (a
    forged POST is refused by the permission checks, not by field filtering)."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AircheckConfig)
class AircheckConfigAdmin(_RetiredReadOnlyAdmin):
    labels = ("Legacy Aircheck configuration (retired)", "Legacy Aircheck configuration (retired)")
    fieldsets = [
        ("Retired", {
            "fields": [],
            "description": (
                "Legacy Aircheck was retired in 2.1-A. This row is kept as a "
                "read-only record of how it was configured; nothing reads it. "
                "The independent recorder is configured under Manual Aircheck."
            ),
        }),
        ("Format", {"fields": ["audio_format", "bitrate"]}),
        ("Storage", {"fields": ["output_directory", "filename_template"]}),
        ("Historical source", {"fields": ["source_device"]}),
    ]
    readonly_fields = ["audio_format", "bitrate", "output_directory", "filename_template", "source_device"]


@admin.register(AircheckSession)
class AircheckSessionAdmin(_RetiredReadOnlyAdmin):
    labels = ("Legacy Aircheck session (retired)", "Legacy Aircheck sessions (retired)")
    list_display = ["started_at", "ended_at", "audio_format", "bitrate",
                     "still_running", "size_bytes", "filename"]
    list_filter = ["audio_format", "still_running"]
    ordering = ["-started_at"]
    date_hierarchy = "started_at"
    readonly_fields = [
        "started_at", "ended_at", "filename", "audio_format", "bitrate",
        "source_device", "ffmpeg_pid", "still_running", "size_bytes", "exit_note",
    ]


def recorder_enforcement(saved_minutes):
    """What the running recorder enforces, which may differ from what is saved."""
    try:
        status = request_recorder({"action": "status"}, timeout=.55)
    except (OSError, ValueError):
        return "The recorder did not answer, so enforcement of a maximum duration cannot be confirmed."
    limit = status.get("duration_limit")
    if not isinstance(limit, dict):
        return ("The running recorder does not enforce a maximum duration. "
                "Restart the recorder service to apply this setting.")
    configured = limit.get("configured_minutes")
    if saved_minutes is None:
        text = f"The running recorder applies {configured} minutes to a new recording."
    elif configured == saved_minutes:
        text = f"The running recorder applies the saved {configured} minutes to a new recording."
    else:
        text = (f"The running recorder still applies {configured} minutes; the saved {saved_minutes} minutes "
                "has not been applied.")
    if status.get("recording_id"):
        active = limit.get("active")
        text += (f" The recording in progress ends at {active['seconds'] // 60} minutes." if active
                 else " The recording in progress was accepted without a maximum duration.")
    return text


@admin.register(ManualAircheckConfig)
class ManualAircheckConfigAdmin(AircheckLabels):
    labels = ("Aircheck configuration", "Aircheck configuration")
    form = ManualAircheckConfigForm
    fieldsets = [
        ("Enablement", {"fields": ("enabled",),
                        "description": "Disabling ends active or waiting intent and preserves its recorded source."}),
        ("Recording", {"fields": ("preset", "pre_roll", "post_roll", "max_duration_minutes", "recorder_limit"),
                       "description": "Preset, handles and maximum duration apply to the next recording. "
                                      "A recording in progress and its continuations retain their accepted settings."}),
        ("Storage", {"fields": ("staging_directory", "staging_mount", "destination", "destination_mount"),
                     "description": "Path or mount changes require recorder service reconciliation. Storage reserve is enforced by the service."}),
        ("Library", {"fields": ("register_library", "library_category"),
                     "description": "Optional Library registration applies to the next recording. New Tracks require Ready-to-Air approval."}),
    ]

    readonly_fields = ("recorder_limit",)

    @admin.display(description="Running recorder")
    def recorder_limit(self, obj):
        return recorder_enforcement(obj.max_duration_minutes if obj and obj.pk else None)

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not ManualAircheckConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)

        class DisableGuard(form):
            """Corrections D7: disabling Aircheck ends the active or waiting recording, so while one is open
            it is allowed only to an account that could stop that recording itself (its own, without scheduled
            coverage) or that freshly holds the aircheck.stop_any override (audited)."""

            def clean(inner):
                data = super().clean()
                if data.get("enabled") is False:
                    problem, _override = disable_control(request.user)
                    if problem:
                        raise ValidationError(problem)
                return data

        return DisableGuard

    def save_model(self, request, obj, form, change):
        actor = actor_for(request.user)
        if obj.enabled:
            obj.save(actor=actor)
            return
        from .manual.authority import write_authority
        from .manual.views import audit_override

        with write_authority(durable=False):
            problem, override = disable_control(request.user)
            if problem:
                raise PermissionDenied(problem)
            obj.save(actor=actor)
            if override:
                root, refusal = override
                transaction.on_commit(lambda: audit_override(
                    request.user, "disable", root, refusal, "Aircheck disabled in Admin"))


def disable_control(user):
    """(problem, override) for disabling Aircheck now: problem is a refusal text or None; override is
    (open root, rule overridden) when the station override is what permits it."""
    from django.db import DatabaseError

    from .manual.authority import CONTROL_REFUSALS, control_refusal
    from .manual.views import may_override
    from .models import ManualRecording

    try:
        root = ManualRecording.objects.filter(open=True).first()
        if root is None:
            return None, None
        refusal = control_refusal(root, actor_for(user))
        if refusal is None:
            return None, None
        if may_override(user):
            return None, (root, refusal)
    except DatabaseError:
        return "Recording ownership cannot be confirmed right now, so Aircheck was not disabled.", None
    return (f"{CONTROL_REFUSALS[refusal]} Disabling Aircheck would end it, which needs the Aircheck station "
            "override.", None)


@admin.register(ManualRecordingLeg)
class ManualRecordingLegAdmin(AircheckLabels):
    labels = ("Aircheck recording", "Aircheck recordings")
    list_display = ("recording", "ordinal", "started_at", "stop_time", "preset", "publication_file", "media_duration",
                    "disposition", "state", "library_state", "problem", "issue_acknowledged")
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

    @admin.display(description="Acknowledged")
    def issue_acknowledged(self, obj):
        from .manual.acknowledge import statuses_of

        _leg, status = statuses_of([obj.pk]).get(str(obj.pk), (None, None))
        return f"by {status.acknowledged['by']}" if status and status.acknowledged else None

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
        queued = apply_admin_action(ids, action, user=request.user)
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
